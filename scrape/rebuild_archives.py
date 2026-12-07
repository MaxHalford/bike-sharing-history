# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "duckdb>=1.4",
#   "google-cloud-storage>=3.0",
# ]
# ///
"""Build monthly Parquet archives from a city branch's Git history.

For bounded runner disk usage, each monthly file can be uploaded and removed
before the next month is built.
"""

import argparse
import calendar
import datetime as dt
import json
import os
import pathlib
import subprocess
import tempfile
from collections.abc import Sequence

import duckdb
import utils
from export_history import (
    CANONICAL_STATION_COLUMNS,
    LEGACY_STATION_COLUMNS,
    STATION_SCHEMA_VERSION,
    STATION_UPGRADE_PREFIX,
    export_history,
    write_empty_parquet,
)
from google.api_core.exceptions import NotFound
from google.cloud import storage

STATION_BUCKET = "bike-sharing-history"
WEATHER_BUCKET = "weather-forecast-history"


def git_paths(repo: pathlib.Path, ref: str) -> list[str]:
    output = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "core.quotePath=false",
            "log",
            ref,
            "--name-only",
            "--format=",
            "--",
            "data/stations",
            "data/weather",
        ],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout
    paths = set()
    for path in output.splitlines():
        parts = pathlib.PurePosixPath(path).parts
        is_station = (
            len(parts) == 4
            and parts[:2] == ("data", "stations")
            and parts[3].endswith(".geojson")
        )
        is_weather = (
            len(parts) == 3
            and parts[:2] == ("data", "weather")
            and parts[2].endswith(".json")
        )
        if is_station or is_weather:
            paths.add(path)
    return sorted(paths)


def local_directory(root: pathlib.Path, source_path: str) -> pathlib.Path:
    parts = pathlib.PurePosixPath(source_path).parts
    if parts[1] == "stations":
        return root / "stations" / parts[2] / pathlib.PurePosixPath(parts[3]).stem
    return root / "weather" / pathlib.PurePosixPath(parts[2]).stem


def object_name(source_path: str, year: int, month: int) -> tuple[str, str]:
    parts = pathlib.PurePosixPath(source_path).parts
    month_name = calendar.month_abbr[month]
    if parts[1] == "stations":
        city = utils.canonical_city_slug(parts[2])
        provider = pathlib.PurePosixPath(parts[3]).stem
        return STATION_BUCKET, f"{city}/{provider}/{year}/{month_name}.parquet"
    city = utils.canonical_city_slug(pathlib.PurePosixPath(parts[2]).stem)
    return WEATHER_BUCKET, f"{city}/{year}/{month_name}.parquet"


def validate_replacement(previous: pathlib.Path, replacement: pathlib.Path) -> None:
    """Reject an upgrade that would remove rows from a published snapshot."""
    with duckdb.connect() as con:
        missing = con.execute(
            """
            WITH old AS (
                SELECT git_commit, count(*) AS rows FROM read_parquet(?) GROUP BY git_commit
            ), new AS (
                SELECT git_commit, count(*) AS rows FROM read_parquet(?) GROUP BY git_commit
            )
            SELECT old.git_commit, old.rows, coalesce(new.rows, 0)
            FROM old LEFT JOIN new USING (git_commit)
            WHERE old.rows > coalesce(new.rows, 0)
            LIMIT 1
            """,
            [str(previous), str(replacement)],
        ).fetchone()
    if missing:
        commit, old_rows, new_rows = missing
        raise ValueError(f"Snapshot {commit} would lose rows ({old_rows} to {new_rows})")


class Uploader:
    def __init__(self, force: bool, station_prefix: str, stage_stations: bool):
        info = json.loads(os.environ["GCP_SERVICE_ACCOUNT_JSON"], strict=False)
        self.client = storage.Client.from_service_account_info(info)
        self.force = force
        self.station_prefix = STATION_UPGRADE_PREFIX if stage_stations else station_prefix
        self.stage_stations = stage_stations
        self.source_path = ""

    def archive_blob(self, bucket: storage.Bucket, name: str) -> storage.Blob:
        blob = bucket.blob(name)
        try:
            blob.reload()
        except NotFound:
            pass
        return blob

    def archives(self, year: int, month: int) -> tuple[storage.Blob, storage.Blob | None]:
        bucket_name, name = object_name(self.source_path, year, month)
        bucket = self.client.bucket(bucket_name)
        existing = self.archive_blob(bucket, name) if self.stage_stations else None
        destination = (
            f"{self.station_prefix}/{name}"
            if bucket_name == STATION_BUCKET and self.station_prefix
            else name
        )
        return self.archive_blob(bucket, destination), existing

    def can_write(self, blob: storage.Blob, existing: storage.Blob | None) -> bool:
        if existing is None:
            return self.force or blob.generation is None
        metadata = blob.metadata or {}
        return existing.generation is not None and (
            metadata.get("schema_version") != STATION_SCHEMA_VERSION
            or metadata.get("source_generation") != str(existing.generation)
        )

    def should_export(self, year: int, month: int) -> bool:
        blob, existing = self.archives(year, month)
        if existing is not None and (existing.metadata or {}).get("source_path") != self.source_path:
            return False
        if self.can_write(blob, existing):
            return True
        print(f"Skipped existing gs://{blob.bucket.name}/{blob.name}")
        return False

    def upload(self, parquet_file: pathlib.Path, year: int, month: int) -> None:
        blob, existing = self.archives(year, month)
        if not self.can_write(blob, existing):
            print(f"Skipped existing gs://{blob.bucket.name}/{blob.name}")
            return
        schema_version = (
            STATION_SCHEMA_VERSION
            if blob.bucket.name == STATION_BUCKET and self.station_prefix
            else "2"
        )
        metadata = {"schema_version": schema_version, "source_path": self.source_path}
        if existing is not None:
            with tempfile.TemporaryDirectory(dir=parquet_file.parent) as temp:
                previous = pathlib.Path(temp) / "previous.parquet"
                existing.download_to_filename(previous, if_generation_match=existing.generation)
                validate_replacement(previous, parquet_file)
            metadata["source_generation"] = str(existing.generation)
        blob.metadata = metadata
        blob.upload_from_filename(
            str(parquet_file), timeout=60 * 10, if_generation_match=blob.generation or 0
        )
        print(f"Uploaded gs://{blob.bucket.name}/{blob.name}")


def stage_detached_stations(uploader: Uploader, output_dir: pathlib.Path, remote: str) -> None:
    """Rebuild legacy files whose original commits are outside the city branch."""
    for existing in uploader.client.list_blobs(STATION_BUCKET):
        parts = pathlib.PurePosixPath(existing.name).parts
        if len(parts) != 4 or not existing.name.endswith(".parquet"):
            continue
        if (existing.metadata or {}).get("source_path"):
            continue
        city, provider, year, filename = parts
        month = list(calendar.month_abbr).index(pathlib.Path(filename).stem)
        since = dt.date(int(year), month, 1)
        until = dt.date(since.year + (month == 12), month % 12 + 1, 1)
        uploader.source_path = f"data/stations/{city}/{provider}.geojson"
        destination, _ = uploader.archives(since.year, month)
        if not uploader.can_write(destination, existing):
            continue

        with tempfile.TemporaryDirectory(dir=output_dir) as work, duckdb.connect() as con:
            root = pathlib.Path(work)
            previous = root / "published.parquet"
            existing.download_to_filename(previous, if_generation_match=existing.generation)
            tips = con.execute(
                "SELECT source_path, arg_max(git_commit, committed_at_utc) "
                "FROM read_parquet(?) GROUP BY source_path",
                [str(previous)],
            ).fetchall()
            repo = root / "history"
            subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
            files = []
            for index, (source_path, tip) in enumerate(tips):
                subprocess.run(
                    ["git", "fetch", "--quiet", "--no-tags", f"--shallow-since={since}", remote, tip],
                    cwd=repo,
                    check=True,
                )
                part = root / str(index)
                export_history(
                    repo=repo,
                    ref="FETCH_HEAD",
                    source_path=source_path,
                    output_dir=part,
                    since=since.isoformat(),
                    until=until.isoformat(),
                    force=False,
                )
                files.append(str(part / year / filename))

            replacement = root / "staged.parquet"
            if files:
                con.execute(
                    "COPY (SELECT * FROM read_parquet(?) ORDER BY committed_at_utc) "
                    "TO ? (FORMAT PARQUET, COMPRESSION ZSTD)",
                    [files, str(replacement)],
                )
            else:
                write_empty_parquet(replacement, CANONICAL_STATION_COLUMNS)
            uploader.upload(replacement, since.year, month)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=pathlib.Path, default=pathlib.Path("."))
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--output-dir", type=pathlib.Path, required=True)
    parser.add_argument("--path", action="append", dest="paths")
    parser.add_argument("--since", help="Inclusive ISO-8601 UTC start time")
    parser.add_argument("--until", help="Exclusive ISO-8601 UTC end time")
    parser.add_argument("--upload", action="store_true")
    parser.add_argument(
        "--delete-after-upload",
        action="store_true",
        help="Bound local disk use by deleting each successfully uploaded month",
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--stage-stations",
        action="store_true",
        help="Stage a new copy of each published station archive",
    )
    parser.add_argument("--station-prefix", choices=("", STATION_UPGRADE_PREFIX), default="")
    parser.add_argument("--stage-detached-stations", action="store_true")
    args = parser.parse_args()
    if args.stage_stations and (not args.upload or args.force or args.station_prefix):
        parser.error("--stage-stations requires --upload and uses its own destination")
    if args.stage_detached_stations and not args.stage_stations:
        parser.error("--stage-detached-stations requires --stage-stations")

    repo = args.repo.resolve()
    output_dir = args.output_dir.resolve()
    uploader = (
        Uploader(args.force, args.station_prefix, args.stage_stations) if args.upload else None
    )
    if args.stage_detached_stations:
        output_dir.mkdir(parents=True, exist_ok=True)
        remote = subprocess.check_output(
            ["git", "remote", "get-url", "origin"], cwd=repo, text=True
        ).strip()
        stage_detached_stations(uploader, output_dir, remote)
        return

    available_paths = git_paths(repo, args.ref)
    paths: Sequence[str] = args.paths or available_paths
    unknown = sorted(set(paths) - set(available_paths))
    if unknown:
        raise ValueError(f"Paths not found in {args.ref}: {', '.join(unknown)}")

    if args.stage_stations:
        paths = [path for path in paths if path.startswith("data/stations/")]

    station_columns = (
        LEGACY_STATION_COLUMNS
        if uploader and not uploader.station_prefix
        else CANONICAL_STATION_COLUMNS
    )

    for index, source_path in enumerate(paths, start=1):
        print(f"[{index}/{len(paths)}] Rebuilding {source_path}")
        if uploader:
            uploader.source_path = source_path
        export_history(
            repo=repo,
            ref=args.ref,
            source_path=source_path,
            output_dir=local_directory(output_dir, source_path),
            since=args.since,
            until=args.until,
            force=args.force,
            on_parquet=uploader.upload if uploader else None,
            delete_after_callback=args.delete_after_upload,
            include_month=uploader.should_export if uploader else None,
            station_columns=station_columns,
        )


if __name__ == "__main__":
    main()

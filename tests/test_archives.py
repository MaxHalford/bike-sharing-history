import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import duckdb

ROOT = pathlib.Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scrape"))

import rebuild_archives
import update_archive_summary


class ArchivePathsTest(unittest.TestCase):
    def test_git_paths_preserves_non_ascii_names(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = pathlib.Path(temporary) / "repo"
            station = repo / "data/stations/mława/mławskie-rowery-miejskie.geojson"
            weather = repo / "data/weather/mława.json"
            station.parent.mkdir(parents=True)
            weather.parent.mkdir(parents=True)
            station.write_text("{}")
            weather.write_text("{}")
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "commit",
                    "-m",
                    "Add data",
                ],
                cwd=repo,
                check=True,
                capture_output=True,
            )

            paths = rebuild_archives.git_paths(repo, "HEAD")

        self.assertEqual(
            paths,
            [
                "data/stations/mława/mławskie-rowery-miejskie.geojson",
                "data/weather/mława.json",
            ],
        )

    def test_station_and_weather_use_canonical_bucket_paths(self) -> None:
        self.assertEqual(
            rebuild_archives.object_name(
                "data/stations/mexico-city/ecobici.geojson", 2025, 10
            ),
            ("bike-sharing-history", "mexico-city/ecobici/2025/Oct.parquet"),
        )
        self.assertEqual(
            rebuild_archives.object_name("data/weather/mexico-city.json", 2025, 10),
            ("weather-forecast-history", "mexico-city/2025/Oct.parquet"),
        )

    def test_historical_city_names_use_current_bucket_paths(self) -> None:
        self.assertEqual(
            rebuild_archives.object_name(
                "data/stations/bruxelles/jcdecaux.geojson", 2023, 8
            ),
            ("bike-sharing-history", "brussels/jcdecaux/2023/Aug.parquet"),
        )
        self.assertEqual(
            rebuild_archives.object_name("data/weather/seville.json", 2023, 7),
            ("weather-forecast-history", "sevilla/2023/Jul.parquet"),
        )


class ArchiveUpgradeTest(unittest.TestCase):
    def test_recovery_keeps_the_published_commit_for_an_unchanged_file(self) -> None:
        with tempfile.TemporaryDirectory() as work, duckdb.connect() as con:
            root = pathlib.Path(work)
            repo = root / "remote"
            source_path = "data/stations/example/provider.geojson"
            snapshot = repo / source_path
            snapshot.parent.mkdir(parents=True)
            snapshot.write_text('{"features": [{"properties": {"station_id": "001"}}]}')
            subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            identity = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com"]
            subprocess.run([*identity, "commit", "--quiet", "-m", "Add snapshot"], cwd=repo, check=True)
            subprocess.run(
                [*identity, "commit", "--quiet", "--allow-empty", "-m", "Record observation"],
                cwd=repo,
                check=True,
            )
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            observed = dt.datetime.fromisoformat("2026-08-01T10:00:00+00:00")
            archive = root / "Aug.parquet"
            rebuild_archives.rebuild_recorded_snapshots(
                [(commit, source_path, observed, 1)], archive, str(repo), observed.date()
            )
            row = con.execute(
                "SELECT git_commit, station_id, committed_at_utc FROM read_parquet(?)",
                [str(archive)],
            ).fetchone()
        self.assertEqual(row, (commit, "001", observed))

    def test_upgrade_verifies_the_published_file_and_only_writes_staged_object(self) -> None:
        published = mock.Mock(
            generation=41,
            metadata={"schema_version": "2", "source_path": "data/stations/example/provider.geojson"},
        )
        name = "example/provider/2026/Nov.parquet"
        staged = mock.Mock(generation=None, metadata=None)
        staged.bucket.name = rebuild_archives.STATION_BUCKET
        staged.name = f"stations-v3/{name}"
        client = mock.Mock()
        client.bucket.return_value.blob.side_effect = {
            name: published,
            staged.name: staged,
        }.__getitem__
        with (
            mock.patch.dict(os.environ, {"GCP_SERVICE_ACCOUNT_JSON": "{}"}),
            mock.patch.object(
                rebuild_archives.storage.Client, "from_service_account_info", return_value=client
            ),
            mock.patch.object(rebuild_archives, "validate_replacement") as validate,
            tempfile.TemporaryDirectory() as work,
        ):
            uploader = rebuild_archives.Uploader(force=False, station_prefix="", stage_stations=True)
            uploader.source_path = "data/stations/example/provider.geojson"
            replacement = pathlib.Path(work) / "Nov.parquet"
            self.assertTrue(uploader.should_export(2026, 11))
            uploader.upload(replacement, 2026, 11)
            previous = published.download_to_filename.call_args.args[0]
            published.download_to_filename.assert_called_once_with(previous, if_generation_match=41)
            validate.assert_called_once_with(previous, replacement)
            staged.upload_from_filename.assert_called_once_with(
                str(replacement), timeout=600, if_generation_match=0
            )
            published.upload_from_filename.assert_not_called()
            self.assertEqual(staged.metadata["source_generation"], "41")
            self.assertFalse(uploader.should_export(2026, 11))

    def test_verification_rejects_missing_stale_or_mixed_files(self) -> None:
        name = "example/provider/2026/Nov.parquet"
        previous = {"name": name, "generation": "41"}
        staged = {
            "name": f"stations-v3/{name}",
            "metadata": {"schema_version": "3", "source_generation": "41"},
        }
        for copies in (
            [],
            [{**staged, "metadata": {"schema_version": "3", "source_generation": "40"}}],
            [{**staged, "metadata": {"schema_version": "2", "source_generation": "41"}}],
        ):
            with (
                mock.patch.object(update_archive_summary, "list_objects", side_effect=[[previous], copies]),
                self.assertRaisesRegex(ValueError, "upgrade is incomplete"),
            ):
                update_archive_summary.verify_station_upgrade(check_generation=True)
        with mock.patch.object(update_archive_summary, "list_objects", side_effect=[[previous], [staged]]):
            update_archive_summary.verify_station_upgrade(check_generation=True)

    def test_upgrade_checks_each_published_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as work, duckdb.connect() as con:
            previous = pathlib.Path(work) / "old.parquet"
            replacement = pathlib.Path(work) / "new.parquet"
            con.execute(
                "COPY (SELECT unnest(?) AS git_commit) TO ? (FORMAT PARQUET)",
                [["a", "a", "b"], str(previous)],
            )
            con.execute(
                "COPY (SELECT unnest(?) AS git_commit) TO ? (FORMAT PARQUET)",
                [["a", "b", "b"], str(replacement)],
            )
            with self.assertRaisesRegex(ValueError, "Snapshot a would lose rows"):
                rebuild_archives.validate_replacement(previous, replacement)
            con.execute(
                "COPY (SELECT unnest(?) AS git_commit) TO ? (FORMAT PARQUET)",
                [["a", "a", "b", "c"], str(replacement)],
            )
            rebuild_archives.validate_replacement(previous, replacement)


class ArchiveSummaryTest(unittest.TestCase):
    def test_readme_stays_below_github_rendering_limit(self) -> None:
        self.assertLess((ROOT / "README.md").stat().st_size, 500 * 1024)

    def test_update_output_replaces_only_the_generated_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = pathlib.Path(temporary) / "ARCHIVES.md"
            output.write_text(
                "before\n"
                f"{update_archive_summary.START_MARKER}\n\n"
                "old summary\n\n"
                f"{update_archive_summary.END_MARKER}\n"
                "after\n"
            )

            update_archive_summary.update_output(output, "new summary")

            self.assertEqual(
                output.read_text(),
                "before\n"
                f"{update_archive_summary.START_MARKER}\n\n"
                "new summary\n\n"
                f"{update_archive_summary.END_MARKER}\n"
                "after\n",
            )

    def test_current_system_without_an_archive_is_still_listed(self) -> None:
        archive = update_archive_summary.Archive(
            city="old-city",
            provider="old-provider",
            month="2026-08",
            row_count=123,
            url="https://example.test/archive.parquet",
        )
        with mock.patch.object(
            update_archive_summary,
            "system_names",
            return_value={("new-city", "new-provider"): "New City — New Provider"},
        ):
            table = update_archive_summary.render_table([archive])

        self.assertIn("#### Current systems", table)
        self.assertIn("#### Historical systems", table)
        self.assertEqual(table.count("| System | 2026-08 |"), 2)
        self.assertIn("| New City — New Provider | — |", table)
        self.assertIn("| Old City — Old Provider |", table)
        self.assertIn("[123](https://example.test/archive.parquet)", table)

    def test_historical_names_reuse_current_slug_spelling(self) -> None:
        names = {("creteil", "jcdecaux"): "Créteil — JCDecaux"}

        self.assertEqual(
            update_archive_summary.display_name("creteil", "jcdecaux-old", names),
            "Créteil — Jcdecaux Old",
        )
        self.assertEqual(
            update_archive_summary.display_name("old-city", "jcdecaux", names),
            "Old City — JCDecaux",
        )


if __name__ == "__main__":
    unittest.main()
import datetime as dt

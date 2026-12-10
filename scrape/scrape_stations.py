import argparse
import concurrent.futures
import datetime as dt
import json
import logging
import os
import pathlib
import tempfile

import requests
import utils
from systems import systems

logger = logging.getLogger(__name__)

PAUSE_THRESHOLD = 6
PAUSE_AFTER = dt.timedelta(hours=12)
MAX_UNAVAILABLE_GAP = dt.timedelta(hours=1)
PROBE_INTERVAL = dt.timedelta(hours=6)
_UNAVAILABLE_HTTP_STATUSES = {404, 410}


class StationSnapshotError(ValueError):
    pass


class EmptyStationFeedError(StationSnapshotError):
    pass


class MalformedStationFeedError(StationSnapshotError):
    pass


def _timestamp(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed


def _http_status(exc: Exception) -> int | None:
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return exc.response.status_code
    return None


def _is_unavailable(system, exc: Exception) -> bool:
    return _http_status(exc) in _UNAVAILABLE_HTTP_STATUSES or (
        system.empty_feed_means_unavailable and isinstance(exc, EmptyStationFeedError)
    )


def validate_station_snapshot(data: object) -> None:
    if not isinstance(data, dict):
        raise MalformedStationFeedError("Station feed is not a GeoJSON object")
    if data.get("type") != "FeatureCollection":
        raise MalformedStationFeedError("Station feed is not a FeatureCollection")
    features = data.get("features")
    if not isinstance(features, list):
        raise MalformedStationFeedError("Station feed features are not a list")
    if not features:
        raise EmptyStationFeedError("Station feed contains no stations")


def write_json_atomic(path: pathlib.Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
        text=True,
    )
    temporary_path = pathlib.Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w") as temporary_file:
            json.dump(data, temporary_file, sort_keys=True, indent=4)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def select_scrape_mode(
    system,
    previous: dict | None,
    now: dt.datetime,
) -> str:
    if not system.seasonal:
        return "normal"
    if previous:
        if previous.get("lifecycle") == "active":
            return "normal"
        if previous.get("lifecycle") == "paused":
            next_probe_at = _timestamp(previous.get("next_probe_at"))
            return "skipped" if next_probe_at and next_probe_at > now else "probe"
    return "probe" if system.initially_paused else "normal"


def scrape_parse_save(
    scrape,
    save_to,
    *,
    max_attempts: int = 5,
    now: dt.datetime | None = None,
):
    started_at = now or dt.datetime.now(dt.UTC)
    attempts = 0

    def record_attempt(attempt):
        nonlocal attempts
        attempts = attempt

    def scrape_and_validate():
        raw_data = scrape()
        validate_station_snapshot(raw_data)
        return raw_data

    try:
        raw_data = utils.exponential_backoff_retry(
            scrape_and_validate,
            max_attempts=max_attempts,
            on_attempt=record_attempt,
        )
        write_json_atomic(save_to, raw_data)
    except Exception as exc:  # noqa: BLE001 - scraper implementations are arbitrary
        finished_at = now or dt.datetime.now(dt.UTC)
        result = {
            "status": "error",
            "attempts": attempts,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "error_type": type(exc).__name__,
        }
        if (http_status := _http_status(exc)) is not None:
            result["http_status"] = http_status
        return result, exc
    finished_at = now or dt.datetime.now(dt.UTC)
    return {
        "status": "ok",
        "attempts": attempts,
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
    }, None


def apply_lifecycle(
    *,
    system,
    previous: dict | None,
    result: dict,
    exc: Exception | None,
    scrape_mode: str,
    now: dt.datetime,
) -> dict:
    previous = previous or {}
    result["scrape_mode"] = scrape_mode

    if exc is None:
        result["lifecycle"] = "active"
        result["consecutive_unavailable"] = 0
        result["last_success_at"] = result["finished_at"]
        if scrape_mode == "probe":
            result["reactivated_at"] = result["finished_at"]
            result["last_probe_at"] = result["finished_at"]
        return result

    if not system.seasonal:
        result["lifecycle"] = "active"
        return result

    if scrape_mode == "probe":
        result["last_probe_at"] = result["finished_at"]
        result["next_probe_at"] = (now + PROBE_INTERVAL).isoformat()
        result["lifecycle"] = "paused"
        result["paused_at"] = previous.get("paused_at", result["finished_at"])
        if _is_unavailable(system, exc):
            result["status"] = "paused"
            result["error_kind"] = "unavailable"
            result["consecutive_unavailable"] = (
                previous.get("consecutive_unavailable", 0) + 1
            )
            if previous.get("unavailable_since_at"):
                result["unavailable_since_at"] = previous["unavailable_since_at"]
            result["last_unavailable_at"] = result["finished_at"]
        else:
            result["consecutive_unavailable"] = previous.get(
                "consecutive_unavailable", 0
            )
        if previous.get("last_success_at"):
            result["last_success_at"] = previous["last_success_at"]
        return result

    if _is_unavailable(system, exc):
        finished_at = _timestamp(result["finished_at"]) or now
        last_unavailable_at = _timestamp(previous.get("last_unavailable_at"))
        unavailable_since = _timestamp(previous.get("unavailable_since_at"))
        continues_window = (
            last_unavailable_at is not None
            and dt.timedelta(0) <= finished_at - last_unavailable_at
            <= MAX_UNAVAILABLE_GAP
            and unavailable_since is not None
        )
        if continues_window:
            unavailable = previous.get("consecutive_unavailable", 0) + 1
        else:
            unavailable = 1
            unavailable_since = finished_at
        result["error_kind"] = "unavailable"
        result["consecutive_unavailable"] = unavailable
        result["unavailable_since_at"] = unavailable_since.isoformat()
        result["last_unavailable_at"] = finished_at.isoformat()
        if (
            unavailable >= PAUSE_THRESHOLD
            and finished_at - unavailable_since >= PAUSE_AFTER
        ):
            result["status"] = "paused"
            result["lifecycle"] = "paused"
            result["paused_at"] = result["finished_at"]
            result["next_probe_at"] = (now + PROBE_INTERVAL).isoformat()
        else:
            result["lifecycle"] = "active"
    else:
        result["lifecycle"] = "active"
        result["consecutive_unavailable"] = 0
    if previous.get("last_success_at"):
        result["last_success_at"] = previous["last_success_at"]
    return result


def main(
    city_slug: str | None = None,
    data_root: pathlib.Path = pathlib.Path("."),
    *,
    previous_by_source_id: dict[str, dict] | None = None,
    now: dt.datetime | None = None,
):
    fixed_now = now
    now = now or dt.datetime.now(dt.UTC)
    previous_by_source_id = previous_by_source_id or {}
    selected_systems = [
        system
        for system in systems
        if city_slug is None or utils.slugify(system.city) == city_slug
    ]
    if city_slug is not None and not selected_systems:
        raise ValueError(f"Unknown city slug: {city_slug}")

    decisions = {
        system.source_id: select_scrape_mode(
            system,
            previous_by_source_id.get(system.source_id),
            now,
        )
        for system in selected_systems
    }
    attempted_systems = [
        system
        for system in selected_systems
        if decisions[system.source_id] != "skipped"
    ]
    attempted_cities = {utils.slugify(system.city) for system in attempted_systems}

    run_started_at = now
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        future_to_system = {
            executor.submit(
                scrape_parse_save,
                scrape=system.scrape,
                save_to=data_root
                / "data/stations"
                / utils.slugify(system.city)
                / f"{utils.slugify(system.provider)}.geojson",
                max_attempts=(
                    1
                    if decisions[system.source_id] == "probe"
                    or (
                        system.seasonal
                        and previous_by_source_id.get(system.source_id, {}).get(
                            "error_kind"
                        )
                        == "unavailable"
                    )
                    else 5
                ),
                now=fixed_now,
            ): system
            for system in attempted_systems
        }

        results_by_city = {}
        for system in selected_systems:
            result_city_slug = utils.slugify(system.city)
            if (
                decisions[system.source_id] == "skipped"
                and result_city_slug in attempted_cities
                and system.source_id in previous_by_source_id
            ):
                preserved = dict(previous_by_source_id[system.source_id])
                preserved["scrape_mode"] = "skipped"
                results_by_city.setdefault(result_city_slug, []).append(preserved)

        n_exceptions = 0
        n_succeeded = 0
        n_paused = len(selected_systems) - len(attempted_systems)
        for future in concurrent.futures.as_completed(future_to_system):
            system = future_to_system[future]
            result, exc = future.result()
            result = apply_lifecycle(
                system=system,
                previous=previous_by_source_id.get(system.source_id),
                result=result,
                exc=exc,
                scrape_mode=decisions[system.source_id],
                now=now,
            )
            result["provider"] = system.provider
            result["provider_slug"] = utils.slugify(system.provider)
            result["source_id"] = system.source_id
            result["gbfs_system_id"] = system.gbfs_system_id
            results_by_city.setdefault(utils.slugify(system.city), []).append(result)
            if exc is not None and result["status"] != "paused":
                logger.error(
                    f"❌ {system.provider} @ {system.city} {type(exc).__name__}"
                )
                n_exceptions += 1
            elif result["status"] == "paused":
                n_paused += 1
            else:
                n_succeeded += 1

        run_finished_at = fixed_now or dt.datetime.now(dt.UTC)
        for result_city_slug, results in results_by_city.items():
            metadata_file = (
                data_root / "data/scrapes/stations" / f"{result_city_slug}.json"
            )
            write_json_atomic(
                metadata_file,
                {
                    "run_started_at": run_started_at.isoformat(),
                    "run_finished_at": run_finished_at.isoformat(),
                    "systems": sorted(
                        results, key=lambda result: result["provider"]
                    ),
                },
            )
        logger.info(
            "Station scrape finished: %s succeeded, %s failed, %s paused",
            n_succeeded,
            n_exceptions,
            n_paused,
        )
        if n_exceptions > 5:
            logger.error(
                f"🚨 {n_exceptions:,d} exceptions out of {len(attempted_systems):,d}"
            )
        elif n_exceptions:
            logger.warning(
                f"⚠️ {n_exceptions:,d} exceptions out of {len(attempted_systems):,d}"
            )
    return attempted_cities


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--city-slug", help="City slug to scrape (optional)")
    parser.add_argument(
        "--data-root",
        type=pathlib.Path,
        default=pathlib.Path("."),
        help="Directory under which data/ is written",
    )
    args = parser.parse_args()
    main(args.city_slug, args.data_root)

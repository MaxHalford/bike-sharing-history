import datetime as dt
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import requests

ROOT = pathlib.Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scrape"))

import scrape_stations
from systems import System

NOW = dt.datetime(2026, 12, 8, 18, 0, tzinfo=dt.UTC)


def station_data() -> dict:
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [14.0, 50.0]},
                "properties": {"station_id": "1"},
            }
        ],
    }


def http_error(status_code: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(response=response)


def seasonal_system(scrape, *, empty_feed_means_unavailable=False) -> System:
    return System(
        provider="Seasonal Bikes",
        city="Example City",
        country="🏳️",
        latitude=50.0,
        longitude=14.0,
        scrape=scrape,
        gbfs_system_id="seasonal_example",
        source_id="gbfs:seasonal_example",
        seasonal=True,
        initially_paused=True,
        empty_feed_means_unavailable=empty_feed_means_unavailable,
    )


class SeasonalScrapeTest(unittest.TestCase):
    def test_atomic_json_write_preserves_existing_file_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = pathlib.Path(temporary) / "snapshot.geojson"
            path.write_text(json.dumps({"last_good": True}))
            with (
                mock.patch.object(
                    scrape_stations.json,
                    "dump",
                    side_effect=RuntimeError("interrupted"),
                ),
                self.assertRaisesRegex(RuntimeError, "interrupted"),
            ):
                scrape_stations.write_json_atomic(path, station_data())

            self.assertEqual(json.loads(path.read_text()), {"last_good": True})
            self.assertEqual(list(path.parent.glob(".snapshot.geojson.*.tmp")), [])

    def test_initially_paused_system_runs_one_probe_and_stays_paused_on_404(
        self,
    ) -> None:
        scrape = mock.Mock(side_effect=http_error(404))
        system = seasonal_system(scrape)

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id={},
                now=NOW,
            )

            station_file_exists = (
                root / "data/stations/example-city/seasonal-bikes.geojson"
            ).exists()
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(scrape.call_count, 1)
        self.assertFalse(station_file_exists)
        self.assertEqual(metadata["status"], "paused")
        self.assertEqual(metadata["scrape_mode"], "probe")
        self.assertEqual(metadata["lifecycle"], "paused")
        self.assertEqual(metadata["http_status"], 404)
        self.assertEqual(metadata["consecutive_unavailable"], 1)
        self.assertEqual(
            metadata["next_probe_at"],
            (NOW + dt.timedelta(hours=6)).isoformat(),
        )

    def test_paused_system_is_not_called_before_next_probe(self) -> None:
        scrape = mock.Mock(return_value=station_data())
        system = seasonal_system(scrape)
        previous = {
            system.source_id: {
                "provider": system.provider,
                "provider_slug": "seasonal-bikes",
                "source_id": system.source_id,
                "gbfs_system_id": system.gbfs_system_id,
                "status": "paused",
                "scrape_mode": "probe",
                "lifecycle": "paused",
                "next_probe_at": (NOW + dt.timedelta(hours=1)).isoformat(),
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
        ):
            root = pathlib.Path(temporary)
            attempted = scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            metadata_exists = (
                root / "data/scrapes/stations/example-city.json"
            ).exists()

        scrape.assert_not_called()
        self.assertEqual(attempted, set())
        self.assertFalse(metadata_exists)

    def test_successful_probe_writes_snapshot_and_reactivates_system(self) -> None:
        scrape = mock.Mock(return_value=station_data())
        system = seasonal_system(scrape)
        previous = {
            system.source_id: {
                "provider": system.provider,
                "provider_slug": "seasonal-bikes",
                "source_id": system.source_id,
                "gbfs_system_id": system.gbfs_system_id,
                "status": "paused",
                "scrape_mode": "probe",
                "lifecycle": "paused",
                "next_probe_at": NOW.isoformat(),
                "paused_at": (NOW - dt.timedelta(days=30)).isoformat(),
                "consecutive_unavailable": 20,
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            snapshot = json.loads(
                (root / "data/stations/example-city/seasonal-bikes.geojson").read_text()
            )
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        scrape.assert_called_once_with()
        self.assertEqual(snapshot, station_data())
        self.assertEqual(metadata["status"], "ok")
        self.assertEqual(metadata["scrape_mode"], "probe")
        self.assertEqual(metadata["lifecycle"], "active")
        self.assertEqual(metadata["consecutive_unavailable"], 0)
        self.assertEqual(metadata["reactivated_at"], NOW.isoformat())
        self.assertNotIn("next_probe_at", metadata)

    def test_unavailable_count_without_timestamps_starts_a_new_window(self) -> None:
        scrape = mock.Mock(side_effect=http_error(404))
        system = seasonal_system(scrape)
        previous = {
            system.source_id: {
                "source_id": system.source_id,
                "lifecycle": "active",
                "consecutive_unavailable": 2,
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
            mock.patch.object(scrape_stations.utils.time, "sleep"),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(metadata["status"], "error")
        self.assertEqual(metadata["http_status"], 404)
        self.assertEqual(metadata["lifecycle"], "active")
        self.assertEqual(metadata["consecutive_unavailable"], 1)
        self.assertEqual(metadata["unavailable_since_at"], NOW.isoformat())
        self.assertEqual(metadata["last_unavailable_at"], NOW.isoformat())

    def test_many_404s_for_less_than_12_hours_remain_active(self) -> None:
        scrape = mock.Mock(side_effect=http_error(404))
        system = seasonal_system(scrape)
        unavailable_since = NOW - dt.timedelta(hours=11, minutes=59)
        previous = {
            system.source_id: {
                "source_id": system.source_id,
                "lifecycle": "active",
                "error_kind": "unavailable",
                "consecutive_unavailable": 200,
                "unavailable_since_at": unavailable_since.isoformat(),
                "last_unavailable_at": (NOW - dt.timedelta(minutes=10)).isoformat(),
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
            mock.patch.object(scrape_stations.utils.time, "sleep"),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(metadata["status"], "error")
        self.assertEqual(metadata["lifecycle"], "active")
        self.assertEqual(metadata["consecutive_unavailable"], 201)
        self.assertEqual(metadata["unavailable_since_at"], unavailable_since.isoformat())

    def test_long_gap_between_404s_starts_a_new_window(self) -> None:
        scrape = mock.Mock(side_effect=http_error(404))
        system = seasonal_system(scrape)
        previous = {
            system.source_id: {
                "source_id": system.source_id,
                "lifecycle": "active",
                "consecutive_unavailable": 143,
                "unavailable_since_at": (NOW - dt.timedelta(days=2)).isoformat(),
                "last_unavailable_at": (NOW - dt.timedelta(hours=2)).isoformat(),
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
            mock.patch.object(scrape_stations.utils.time, "sleep"),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(metadata["status"], "error")
        self.assertEqual(metadata["lifecycle"], "active")
        self.assertEqual(metadata["consecutive_unavailable"], 1)
        self.assertEqual(metadata["unavailable_since_at"], NOW.isoformat())
        self.assertEqual(metadata["last_unavailable_at"], NOW.isoformat())

    def test_404s_pause_only_after_12_continuous_hours(self) -> None:
        scrape = mock.Mock(side_effect=http_error(404))
        system = seasonal_system(scrape)
        unavailable_since = NOW - dt.timedelta(hours=12)
        previous = {
            system.source_id: {
                "provider": system.provider,
                "provider_slug": "seasonal-bikes",
                "source_id": system.source_id,
                "gbfs_system_id": system.gbfs_system_id,
                "status": "error",
                "scrape_mode": "normal",
                "lifecycle": "active",
                "error_kind": "unavailable",
                "consecutive_unavailable": 143,
                "unavailable_since_at": unavailable_since.isoformat(),
                "last_unavailable_at": (NOW - dt.timedelta(minutes=10)).isoformat(),
                "last_success_at": (NOW - dt.timedelta(days=2)).isoformat(),
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
            mock.patch.object(scrape_stations.utils.time, "sleep"),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(scrape.call_count, 1)
        self.assertEqual(metadata["status"], "paused")
        self.assertEqual(metadata["scrape_mode"], "normal")
        self.assertEqual(metadata["lifecycle"], "paused")
        self.assertEqual(metadata["consecutive_unavailable"], 144)
        self.assertEqual(metadata["unavailable_since_at"], unavailable_since.isoformat())
        self.assertEqual(
            metadata["last_success_at"],
            (NOW - dt.timedelta(days=2)).isoformat(),
        )

    def test_server_error_does_not_trigger_seasonal_pause(self) -> None:
        scrape = mock.Mock(side_effect=http_error(500))
        system = seasonal_system(scrape)
        previous = {
            system.source_id: {
                "source_id": system.source_id,
                "lifecycle": "active",
                "consecutive_unavailable": 2,
                "unavailable_since_at": (NOW - dt.timedelta(hours=1)).isoformat(),
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
            mock.patch.object(scrape_stations.utils.time, "sleep"),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(metadata["status"], "error")
        self.assertEqual(metadata["http_status"], 500)
        self.assertEqual(metadata["lifecycle"], "active")
        self.assertEqual(metadata["consecutive_unavailable"], 0)
        self.assertNotIn("unavailable_since_at", metadata)

    def test_malformed_payload_does_not_trigger_seasonal_pause(self) -> None:
        scrape = mock.Mock(return_value={"not": "geojson"})
        system = seasonal_system(scrape)
        previous = {
            system.source_id: {
                "source_id": system.source_id,
                "lifecycle": "active",
                "consecutive_unavailable": 2,
                "unavailable_since_at": (NOW - dt.timedelta(hours=1)).isoformat(),
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
            mock.patch.object(scrape_stations.utils.time, "sleep"),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(metadata["status"], "error")
        self.assertEqual(metadata["error_type"], "MalformedStationFeedError")
        self.assertEqual(metadata["lifecycle"], "active")
        self.assertEqual(metadata["consecutive_unavailable"], 0)
        self.assertNotIn("error_kind", metadata)
        self.assertNotIn("unavailable_since_at", metadata)

    def test_malformed_probe_remains_a_visible_error_while_paused(self) -> None:
        scrape = mock.Mock(return_value={"type": "FeatureCollection", "features": {}})
        system = seasonal_system(scrape)
        previous = {
            system.source_id: {
                "source_id": system.source_id,
                "lifecycle": "paused",
                "next_probe_at": NOW.isoformat(),
                "consecutive_unavailable": 7,
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(metadata["status"], "error")
        self.assertEqual(metadata["error_type"], "MalformedStationFeedError")
        self.assertEqual(metadata["scrape_mode"], "probe")
        self.assertEqual(metadata["lifecycle"], "paused")
        self.assertEqual(metadata["consecutive_unavailable"], 7)
        self.assertNotIn("error_kind", metadata)

    def test_http_410_counts_as_seasonal_unavailability(self) -> None:
        scrape = mock.Mock(side_effect=http_error(410))
        system = seasonal_system(scrape)
        unavailable_since = NOW - dt.timedelta(hours=12)
        previous = {
            system.source_id: {
                "source_id": system.source_id,
                "lifecycle": "active",
                "error_kind": "unavailable",
                "consecutive_unavailable": 143,
                "unavailable_since_at": unavailable_since.isoformat(),
                "last_unavailable_at": (NOW - dt.timedelta(minutes=10)).isoformat(),
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
            mock.patch.object(scrape_stations.utils.time, "sleep"),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(scrape.call_count, 1)
        self.assertEqual(metadata["status"], "paused")
        self.assertEqual(metadata["http_status"], 410)
        self.assertEqual(metadata["consecutive_unavailable"], 144)
        self.assertEqual(metadata["unavailable_since_at"], unavailable_since.isoformat())

    def test_documented_seasonal_empty_feed_can_pause(self) -> None:
        scrape = mock.Mock(return_value={"type": "FeatureCollection", "features": []})
        system = seasonal_system(scrape, empty_feed_means_unavailable=True)
        unavailable_since = NOW - dt.timedelta(hours=12)
        previous = {
            system.source_id: {
                "source_id": system.source_id,
                "lifecycle": "active",
                "error_kind": "unavailable",
                "consecutive_unavailable": 71,
                "unavailable_since_at": unavailable_since.isoformat(),
                "last_unavailable_at": (NOW - dt.timedelta(minutes=10)).isoformat(),
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(scrape.call_count, 1)
        self.assertEqual(metadata["status"], "paused")
        self.assertEqual(metadata["error_type"], "EmptyStationFeedError")
        self.assertEqual(metadata["error_kind"], "unavailable")
        self.assertEqual(metadata["consecutive_unavailable"], 72)
        self.assertEqual(metadata["unavailable_since_at"], unavailable_since.isoformat())

    def test_empty_feed_does_not_overwrite_last_good_snapshot(self) -> None:
        scrape = mock.Mock(return_value={"type": "FeatureCollection", "features": []})
        system = seasonal_system(scrape)
        previous = {
            system.source_id: {
                "source_id": system.source_id,
                "lifecycle": "active",
                "consecutive_unavailable": 0,
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [system]),
            mock.patch.object(scrape_stations.utils.time, "sleep"),
        ):
            root = pathlib.Path(temporary)
            snapshot_path = root / "data/stations/example-city/seasonal-bikes.geojson"
            snapshot_path.parent.mkdir(parents=True)
            snapshot_path.write_text(json.dumps(station_data()))
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            snapshot = json.loads(snapshot_path.read_text())
            metadata = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"][0]

        self.assertEqual(snapshot, station_data())
        self.assertEqual(metadata["status"], "error")
        self.assertEqual(metadata["error_type"], "EmptyStationFeedError")
        self.assertEqual(metadata["lifecycle"], "active")
        self.assertEqual(metadata["consecutive_unavailable"], 0)
        self.assertNotIn("error_kind", metadata)

    def test_reactivated_system_uses_normal_mode_on_the_next_run(self) -> None:
        system = seasonal_system(mock.Mock())

        mode = scrape_stations.select_scrape_mode(
            system,
            {"lifecycle": "active", "status": "ok"},
            NOW + dt.timedelta(minutes=10),
        )

        self.assertEqual(mode, "normal")

    def test_mixed_city_preserves_skipped_seasonal_metadata(self) -> None:
        paused_scrape = mock.Mock()
        seasonal = seasonal_system(paused_scrape)
        active_scrape = mock.Mock(return_value=station_data())
        active = System(
            provider="Always On Bikes",
            city="Example City",
            country="🏳️",
            latitude=50.0,
            longitude=14.0,
            scrape=active_scrape,
            gbfs_system_id="always_on",
            source_id="gbfs:always_on",
        )
        next_probe_at = (NOW + dt.timedelta(hours=1)).isoformat()
        previous = {
            seasonal.source_id: {
                "provider": seasonal.provider,
                "provider_slug": "seasonal-bikes",
                "source_id": seasonal.source_id,
                "gbfs_system_id": seasonal.gbfs_system_id,
                "status": "paused",
                "scrape_mode": "probe",
                "lifecycle": "paused",
                "next_probe_at": next_probe_at,
            }
        }

        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(scrape_stations, "systems", [seasonal, active]),
        ):
            root = pathlib.Path(temporary)
            scrape_stations.main(
                data_root=root,
                previous_by_source_id=previous,
                now=NOW,
            )
            rows = json.loads(
                (root / "data/scrapes/stations/example-city.json").read_text()
            )["systems"]

        paused_scrape.assert_not_called()
        active_scrape.assert_called_once_with()
        by_source = {row["source_id"]: row for row in rows}
        self.assertEqual(by_source[seasonal.source_id]["status"], "paused")
        self.assertEqual(by_source[seasonal.source_id]["scrape_mode"], "skipped")
        self.assertEqual(by_source[seasonal.source_id]["next_probe_at"], next_probe_at)
        self.assertEqual(by_source[active.source_id]["status"], "ok")


if __name__ == "__main__":
    unittest.main()

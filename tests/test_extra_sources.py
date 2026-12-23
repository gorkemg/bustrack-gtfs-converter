from __future__ import annotations

import csv
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import convert, extra_sources
from scripts.extra_sources import ExtraSource

REGION = (-72.95, 41.98, -72.35, 42.75)


def write(folder: Path, name: str, rows: list[list[str]]) -> None:
    with (folder / f"{name}.txt").open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, lineterminator="\n").writerows(rows)


def read(folder: Path, name: str) -> list[dict[str, str]]:
    with (folder / f"{name}.txt").open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def make_primary(folder: Path) -> None:
    write(folder, "agency", [
        ["agency_id", "agency_name", "agency_url", "agency_timezone"],
        ["PVTA", "PVTA", "https://pvta.example", "America/New_York"],
    ])
    write(folder, "stops", [
        ["stop_id", "stop_name", "stop_lat", "stop_lon", "zone_id", "parent_station"],
        ["1", "Haigis Mall", "42.3866", "-72.5263", "", ""],
        ["2", "North Amherst", "42.4100", "-72.5300", "", ""],
    ])
    write(folder, "routes", [
        ["route_id", "route_short_name", "route_long_name", "route_type", "route_color", "network_id", "route_sort_order", "agency_id"],
        ["30", "30", "North Amherst", "3", "FBB033", "UM", "22", "PVTA"],
        ["B43", "B43", "Northampton", "3", "", "PV", "40", "PVTA"],
    ])
    write(folder, "trips", [
        ["route_id", "service_id", "trip_id", "trip_headsign", "shape_id"],
        ["30", "WK", "t1", "North Amherst", "s1"],
    ])
    write(folder, "stop_times", [
        ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "timepoint"],
        ["t1", "08:00:00", "08:00:00", "1", "1", "1"],
        ["t1", "08:10:00", "08:10:00", "2", "2", "1"],
    ])
    write(folder, "calendar", [
        ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "start_date", "end_date"],
        ["WK", "1", "1", "1", "1", "1", "0", "0", "20261201", "20270301"],
    ])
    write(folder, "shapes", [
        ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
        ["s1", "42.38", "-72.52", "1"],
    ])
    write(folder, "feed_info", [
        ["feed_publisher_name", "feed_publisher_url", "feed_lang", "feed_start_date", "feed_end_date"],
        ["PVTA", "https://pvta.example", "EN", "20261201", "20270301"],
    ])


def make_amtrak(folder: Path, timezone: str = "America/New_York") -> None:
    # No agency_id anywhere (valid for a single-agency feed), a Thruway bus, a train that only runs
    # far away, and a train calling at Springfield whose trip must stay complete.
    write(folder, "agency", [
        ["agency_name", "agency_url", "agency_timezone"],
        ["Amtrak", "https://amtrak.example", timezone],
    ])
    write(folder, "stops", [
        ["stop_id", "stop_name", "stop_lat", "stop_lon", "zone_id", "parent_station", "stop_timezone"],
        ["SPG", "SPRINGFIELD UNION STA", "42.1060", "-72.5930", "Z1", "", ""],
        ["NHV", "New Haven", "41.2980", "-72.9260", "", "", ""],
        ["BOS", "Boston", "42.3520", "-71.0550", "", "", ""],
        ["WAS", "Washington", "38.8970", "-77.0060", "", "", ""],
        ["1", "Clashing stop id", "40.0", "-75.0", "", "", ""],
    ])
    write(folder, "routes", [
        ["route_id", "route_short_name", "route_long_name", "route_type", "route_color"],
        ["50", "", "Vermonter", "2", ""],
        ["60", "", "Northeast Regional", "2", ""],
        ["70", "", "Acela", "2", ""],
        ["80", "", "Amtrak Thruway", "3", ""],
    ])
    write(folder, "trips", [
        ["route_id", "service_id", "trip_id", "trip_headsign", "shape_id", "block_id"],
        ["50", "D1", "55", "Washington", "sh50", "b1"],
        ["60", "D1", "460", "Springfield", "", ""],
        ["70", "D2", "2150", "Boston", "sh70", ""],
        ["80", "D1", "9001", "Springfield", "", ""],
    ])
    write(folder, "stop_times", [
        ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"],
        ["55", "9:00:00", "9:05:00", "SPG", "1"],
        ["55", "10:30:00", "10:31:00", "NHV", "2"],
        ["55", "16:00:00", "16:00:00", "WAS", "3"],
        ["460", "07:00:00", "07:00:00", "NHV", "1"],
        ["460", "08:20:00", "08:20:00", "SPG", "2"],
        ["2150", "06:00:00", "06:00:00", "WAS", "1"],
        ["2150", "12:00:00", "12:00:00", "BOS", "2"],
        ["9001", "07:00:00", "07:00:00", "BOS", "1"],
        ["9001", "09:00:00", "09:00:00", "SPG", "2"],
    ])
    write(folder, "calendar", [
        ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "start_date", "end_date"],
        ["D1", "1", "1", "1", "1", "1", "1", "1", "20261201", "20270501"],
        ["D2", "1", "1", "1", "1", "1", "0", "0", "20261201", "20270501"],
    ])
    write(folder, "shapes", [
        ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
        ["sh50", "42.10", "-72.59", "1"],
        ["sh50", "38.89", "-77.00", "2"],
        ["sh70", "38.89", "-77.00", "1"],
    ])
    write(folder, "transfers", [["from_stop_id", "to_stop_id", "transfer_type"], ["SPG", "NHV", "2"]])


AMTRAK = ExtraSource(
    id="amtrak",
    url="https://amtrak.example/GTFS.zip",
    bbox=REGION,
    route_types=frozenset({2}),
    route_short_names={"Vermonter": "VT"},
)


class ParseExtraSourcesTests(unittest.TestCase):
    def test_repository_config_is_valid(self) -> None:
        agencies = convert.load_agencies_config(convert.get_agencies_config_path())
        pvta = convert.resolve_agency_config(agencies, "pvta")
        sources = extra_sources.parse_extra_sources(pvta)
        self.assertEqual([source.id for source in sources], ["amtrak", "ctrail"])
        self.assertTrue(all(source.url.startswith("https://") for source in sources))
        self.assertEqual(extra_sources.parse_extra_sources(convert.resolve_agency_config(agencies, "uta")), [])

    def test_rejects_invalid_entries(self) -> None:
        good = {"id": "amtrak", "url": "https://a.example/g.zip", "bbox": list(REGION)}
        for broken in (
            {**good, "url": "http://a.example/g.zip"},
            {**good, "id": "Amtrak!"},
            {**good, "bbox": [1, 2, 0, 3]},
            {**good, "bbox": [1, 2]},
        ):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                extra_sources.parse_extra_sources({"extra_sources": [broken]})
        with self.assertRaises(ValueError):
            extra_sources.parse_extra_sources({"extra_sources": [good, good]})


class MergeTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.primary = Path(temp.name) / "pvta"
        self.source = Path(temp.name) / "amtrak"
        self.primary.mkdir()
        self.source.mkdir()
        make_primary(self.primary)
        make_amtrak(self.source)

    def test_keeps_complete_regional_rail_trips_with_prefixed_ids(self) -> None:
        extra_sources.merge_extra_source(self.primary, self.source, AMTRAK)

        trips = {row["trip_id"]: row for row in read(self.primary, "trips")}
        self.assertEqual(set(trips), {"t1", "amtrak-55", "amtrak-460"})  # far-away Acela and Thruway bus dropped
        self.assertEqual(trips["amtrak-55"]["route_id"], "amtrak-50")
        self.assertEqual(trips["amtrak-55"]["service_id"], "amtrak-D1")
        self.assertEqual(trips["amtrak-55"]["shape_id"], "amtrak-sh50")

        stop_times = [row for row in read(self.primary, "stop_times") if row["trip_id"] == "amtrak-55"]
        self.assertEqual([row["stop_id"] for row in stop_times], ["amtrak-SPG", "amtrak-NHV", "amtrak-WAS"])
        self.assertEqual({row["timepoint"] for row in stop_times}, {""})
        self.assertEqual(stop_times[0]["arrival_time"], "09:00:00")  # zero padded for text comparison
        self.assertEqual(stop_times[0]["departure_time"], "09:05:00")

        stops = {row["stop_id"]: row for row in read(self.primary, "stops")}
        self.assertEqual(set(stops), {"1", "2", "amtrak-SPG", "amtrak-NHV", "amtrak-WAS"})
        self.assertEqual(stops["1"]["stop_name"], "Haigis Mall")  # clashing source id stays separate
        self.assertEqual(stops["amtrak-SPG"]["zone_id"], "")
        self.assertEqual(stops["amtrak-SPG"]["stop_name"], "Springfield Union Sta")
        self.assertEqual(stops["amtrak-NHV"]["stop_name"], "New Haven")

        self.assertEqual({row["service_id"] for row in read(self.primary, "calendar")}, {"WK", "amtrak-D1"})
        self.assertEqual({row["shape_id"] for row in read(self.primary, "shapes")}, {"s1", "amtrak-sh50"})
        self.assertNotIn("amtrak", (self.primary / "agency.txt").read_text().split("\n")[1])

    def test_routes_get_agency_short_name_and_trailing_sort_order(self) -> None:
        extra_sources.merge_extra_source(self.primary, self.source, AMTRAK)

        routes = {row["route_id"]: row for row in read(self.primary, "routes")}
        self.assertEqual(set(routes), {"30", "B43", "amtrak-50", "amtrak-60"})
        self.assertEqual(routes["amtrak-50"]["route_short_name"], "VT")
        self.assertEqual(routes["amtrak-60"]["route_short_name"], "NR")
        self.assertEqual(routes["amtrak-50"]["agency_id"], "amtrak-amtrak")
        self.assertEqual(routes["amtrak-50"]["network_id"], "")
        self.assertEqual(routes["30"]["network_id"], "UM")
        self.assertEqual(sorted(int(routes[r]["route_sort_order"]) for r in ("amtrak-50", "amtrak-60")), [41, 42])

        agencies = {row["agency_id"]: row for row in read(self.primary, "agency")}
        self.assertEqual(set(agencies), {"PVTA", "amtrak-amtrak"})
        self.assertEqual(read(self.primary, "agency")[0]["agency_id"], "PVTA")  # primary agency stays first

    def test_primary_header_and_absent_tables_are_untouched(self) -> None:
        before = {name: (self.primary / f"{name}.txt").read_text().split("\n")[0] for name in extra_sources.MERGED_TABLES if (self.primary / f"{name}.txt").exists()}
        extra_sources.merge_extra_source(self.primary, self.source, AMTRAK)
        after = {name: (self.primary / f"{name}.txt").read_text().split("\n")[0] for name in before}
        self.assertEqual(before, after)
        self.assertFalse((self.primary / "transfers.txt").exists())
        self.assertFalse((self.primary / "calendar_dates.txt").exists())
        self.assertEqual(read(self.primary, "feed_info")[0]["feed_end_date"], "20270301")

    def test_rejects_other_time_zone(self) -> None:
        make_amtrak(self.source, timezone="America/Chicago")
        with self.assertRaises(ValueError):
            extra_sources.merge_extra_source(self.primary, self.source, AMTRAK)
        self.assertEqual(len(read(self.primary, "trips")), 1)

    def test_no_regional_trips_merges_nothing(self) -> None:
        far = ExtraSource(id="amtrak", url=AMTRAK.url, bbox=(-80.0, 30.0, -79.0, 31.0))
        self.assertEqual(extra_sources.merge_extra_source(self.primary, self.source, far), {})
        self.assertEqual(len(read(self.primary, "routes")), 2)

    def test_merged_feed_converts_to_sqlite(self) -> None:
        extra_sources.merge_extra_source(self.primary, self.source, AMTRAK)
        files = convert.discover_gtfs_files(self.primary)
        database = self.primary.parent / "pvta.sqlite"
        connection = convert.connect_sqlite(database)
        try:
            convert.create_gtfs_tables(connection, files)
            convert.import_gtfs_data(connection, files)
            convert.build_canonical_routes(connection)
            convert.build_canonical_stop_counterparts(connection)
            convert.build_transfer_tables(connection, convert.TransferConfig())
            convert.build_station_tables(connection, convert.StationConfig())
            convert.build_street_anchor_table(connection, None, "")
            rail = connection.execute("SELECT COUNT(*) FROM routes WHERE route_type = 2").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(rail, 2)
        tables, _ = convert.validate_database(database, self.primary)
        self.assertGreater(tables, 0)


class SimplifyShapesTests(unittest.TestCase):
    def test_straight_points_collapse_and_corners_stay(self) -> None:
        # 101 points on a straight line north, then a 90 degree turn east.
        rows = [{"shape_id": "s", "shape_pt_lat": f"{42 + i * 0.0001:.6f}", "shape_pt_lon": "-72.5", "shape_pt_sequence": str(i)} for i in range(101)]
        rows += [{"shape_id": "s", "shape_pt_lat": "42.010000", "shape_pt_lon": f"{-72.5 + i * 0.0001:.6f}", "shape_pt_sequence": str(100 + i)} for i in range(1, 51)]
        kept = extra_sources.simplify_shapes(list(reversed(rows)), 10.0)
        self.assertEqual([row["shape_pt_sequence"] for row in kept], ["0", "100", "150"])
        self.assertEqual(len(extra_sources.simplify_shapes(rows, 0)), len(rows))

    def test_wiggle_above_tolerance_is_kept(self) -> None:
        rows = [
            {"shape_id": "s", "shape_pt_lat": "42.0", "shape_pt_lon": "-72.5", "shape_pt_sequence": "1"},
            {"shape_id": "s", "shape_pt_lat": "42.005", "shape_pt_lon": "-72.4995", "shape_pt_sequence": "2"},  # ~41 m off
            {"shape_id": "s", "shape_pt_lat": "42.01", "shape_pt_lon": "-72.5", "shape_pt_sequence": "3"},
        ]
        self.assertEqual(len(extra_sources.simplify_shapes(rows, 10.0)), 3)
        self.assertEqual(len(extra_sources.simplify_shapes(rows, 100.0)), 2)


class VariantBuildTests(unittest.TestCase):
    def test_primary_pack_stays_plain_and_variant_gets_the_rail(self) -> None:
        config = [{
            "id": "pvta",
            "url": "https://pvta.example/gtfs.zip",
            "variant": {"name": "rail", "requires": ["rail"]},
            "extra_sources": [{"id": "amtrak", "url": "https://amtrak.example/GTFS.zip", "bbox": list(REGION), "route_types": [2]}],
        }]

        def fake_download(url: str, target: Path) -> None:
            target.mkdir(parents=True, exist_ok=True)
            (make_amtrak if "amtrak" in url else make_primary)(target)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            argv = ["convert.py", "--agency", "pvta", "--force-update", "--cleanup-extracted"]
            with patch("sys.argv", argv), \
                    patch("scripts.convert.get_repo_root", return_value=root), \
                    patch("scripts.convert.load_agencies_config", return_value=config), \
                    patch("scripts.convert.download_and_extract_zip", side_effect=fake_download), \
                    patch("scripts.convert.fetch_combined_source_metadata", return_value={"source_etag": "primary=p;amtrak=a", "source_last_modified": ""}), \
                    patch("scripts.convert.build_provider_route_rt_id_records", return_value=[]):
                self.assertEqual(convert.main(), 0)

            data = root / "data"
            self.assertEqual(
                sorted(path.name for path in data.iterdir()),
                ["pvta.gtfs.zip", "pvta.rail.gtfs.zip", "pvta.rail.sqlite", "pvta.rail.sqlite.zip",
                 "pvta.release-notes.md", "pvta.sqlite", "pvta.sqlite.zip", "release_cache.json"],
            )

            def query(name: str, sql: str):
                connection = sqlite3.connect(data / name)
                try:
                    return connection.execute(sql).fetchall()
                finally:
                    connection.close()

            self.assertEqual(query("pvta.sqlite", "SELECT COUNT(*) FROM routes WHERE route_type = 2"), [(0,)])
            self.assertEqual(query("pvta.rail.sqlite", "SELECT COUNT(*) FROM routes WHERE route_type = 2"), [(2,)])
            self.assertEqual(query("pvta.sqlite", "SELECT value FROM app_metadata WHERE key = 'variant_requires'"), [])
            self.assertEqual(query("pvta.rail.sqlite", "SELECT value FROM app_metadata WHERE key = 'variant_requires'"), [("rail",)])
            self.assertEqual(
                query("pvta.rail.sqlite", "SELECT value FROM app_metadata WHERE key = 'agency_id'"), [("pvta",)]
            )
            self.assertIn("primary=p;amtrak=a", (data / "pvta.release-notes.md").read_text())


class CompositeMetadataTests(unittest.TestCase):
    def test_any_source_change_changes_the_etag(self) -> None:
        primary = {"source_last_modified": "Tue, 01 Dec 2026 00:00:00 GMT", "source_etag": "p1"}
        base = extra_sources.composite_source_metadata(primary, [("amtrak", {"source_etag": "a1"}), ("ctrail", None)])
        self.assertEqual(base["source_etag"], "primary=p1;amtrak=a1;ctrail=unavailable")
        self.assertEqual(base["source_last_modified"], primary["source_last_modified"])
        changed = extra_sources.composite_source_metadata(primary, [("amtrak", {"source_etag": "a2"}), ("ctrail", None)])
        self.assertTrue(convert.compare_source_metadata(changed, base)[0])
        self.assertFalse(convert.compare_source_metadata(base, base)[0])
        self.assertIs(extra_sources.composite_source_metadata(primary, []), primary)

    def test_optional_source_failure_is_tolerated_required_is_not(self) -> None:
        def fake(url: str) -> dict[str, str]:
            if "amtrak" in url:
                raise ValueError("down")
            return {"source_last_modified": "", "source_etag": "p1"}

        with patch("scripts.convert.fetch_source_metadata", side_effect=fake):
            metadata = convert.fetch_combined_source_metadata("https://pvta.example/g.zip", [AMTRAK])
            self.assertEqual(metadata["source_etag"], "primary=p1;amtrak=unavailable")
            required = ExtraSource(id="amtrak", url=AMTRAK.url, bbox=REGION, required=True)
            with self.assertRaises(ValueError):
                convert.fetch_combined_source_metadata("https://pvta.example/g.zip", [required])

    def test_failed_optional_download_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            primary = Path(temp) / "pvta"
            primary.mkdir()
            make_primary(primary)
            with patch("scripts.convert.download_and_extract_zip", side_effect=ValueError("offline")):
                convert.merge_extra_sources(primary, [AMTRAK])
                required = ExtraSource(id="amtrak", url=AMTRAK.url, bbox=REGION, required=True)
                with self.assertRaises(ValueError):
                    convert.merge_extra_sources(primary, [required])
            self.assertEqual(len(read(primary, "trips")), 1)
            self.assertEqual(sorted(p.name for p in Path(temp).iterdir()), ["pvta"])


if __name__ == "__main__":
    unittest.main()

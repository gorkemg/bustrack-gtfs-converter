"""Schema 1.7: stop_street_anchors (closest drivable OSM street per stop)."""

from __future__ import annotations

import json
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts import street_anchors as sa
from scripts.validate_release import validate_street_anchors

LAT0, LON0 = 42.3880, -72.5290  # near Haigis Mall, UMass Amherst
M_LAT = 1 / 111_320.0
M_LON = 1 / (111_320.0 * math.cos(math.radians(LAT0)))


def at(north_m: float, east_m: float) -> tuple[float, float]:
    """(lat, lon) north_m / east_m metres from the reference point."""
    return LAT0 + north_m * M_LAT, LON0 + east_m * M_LON


def way(points_m: list[tuple[float, float]], **tags: str) -> dict:
    coordinates = [[lon, lat] for lat, lon in (at(n, e) for n, e in points_m)]
    return {"type": "Feature", "geometry": {"type": "LineString", "coordinates": coordinates}, "properties": tags}


def make_db(stops: list[tuple]) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE stops (stop_id TEXT, stop_lat REAL, stop_lon REAL, location_type INTEGER)")
    db.executemany("INSERT INTO stops VALUES (?, ?, ?, ?)", stops)
    db.execute("CREATE TABLE app_metadata (key TEXT PRIMARY KEY, value TEXT)")
    return db


def stop(stop_id: str, north_m: float, east_m: float, location_type: int | None = 0) -> tuple:
    return (stop_id, *at(north_m, east_m), location_type)


# A north-south street 20 m east of the reference point.
STREET = way([(-200, 20), (200, 20)], highway="residential", name="Presidents Drive")


class DrivableTests(unittest.TestCase):
    def test_street_classes(self) -> None:
        for highway in ("residential", "service", "tertiary", "primary_link", "living_street", "unclassified"):
            self.assertTrue(sa.is_drivable({"highway": highway}), highway)
        for highway in ("footway", "path", "cycleway", "pedestrian", "busway", "motorway", "steps", "construction", None):
            self.assertFalse(sa.is_drivable({"highway": highway}), highway)

    def test_service_parking_and_tunnels_are_not_streets(self) -> None:
        self.assertFalse(sa.is_drivable({"highway": "service", "service": "parking_aisle"}))
        self.assertFalse(sa.is_drivable({"highway": "service", "service": "driveway"}))
        self.assertTrue(sa.is_drivable({"highway": "service", "service": "alley"}))
        self.assertFalse(sa.is_drivable({"highway": "primary", "tunnel": "yes"}))
        self.assertTrue(sa.is_drivable({"highway": "primary", "tunnel": "no", "bridge": "yes"}))
        self.assertFalse(sa.is_drivable({"highway": "service", "area": "yes"}))

    def test_access_most_specific_mode_wins(self) -> None:
        self.assertFalse(sa.is_drivable({"highway": "service", "access": "no", "bus": "yes"}))
        self.assertFalse(sa.is_drivable({"highway": "service", "motor_vehicle": "no"}))
        self.assertTrue(sa.is_drivable({"highway": "service", "access": "no", "motorcar": "yes"}))
        # Campus roads are often private; Apple records some of them.
        self.assertTrue(sa.is_drivable({"highway": "service", "access": "private"}))
        self.assertTrue(sa.is_drivable({"highway": "residential", "access": "destination"}))


class AnchorTests(unittest.TestCase):
    def test_stop_at_curb_snaps_to_street_centre_line(self) -> None:
        index = sa.RoadIndex(sa.roads_from_features([STREET]))
        lat, lon, distance, highway = index.nearest(*at(5, 0))
        self.assertAlmostEqual(distance, 20.0, delta=0.1)
        self.assertEqual(highway, "residential")
        self.assertAlmostEqual(lat, at(5, 20)[0], places=7)
        self.assertAlmostEqual(lon, at(5, 20)[1], places=6)

    def test_nearest_of_several_roads_and_endpoint_clamp(self) -> None:
        roads = list(sa.roads_from_features([
            STREET,
            way([(10, -12), (10, -100)], highway="service"),  # ends 12 m west, at its endpoint
            way([(0, 5), (0, 50)], highway="footway"),  # closer, but not drivable
        ]))
        _, lon, distance, highway = sa.RoadIndex(roads).nearest(*at(0, 0))
        self.assertEqual(highway, "service")
        self.assertAlmostEqual(distance, math.hypot(10, 12), delta=0.1)
        self.assertAlmostEqual(lon, at(0, -12)[1], places=6)

    def test_nothing_within_limit(self) -> None:
        index = sa.RoadIndex(sa.roads_from_features([way([(-100, 45), (100, 45)], highway="primary")]))
        self.assertIsNone(index.nearest(*at(0, 0)))
        self.assertIsNotNone(index.nearest(*at(0, 0), max_distance_m=50))

    def test_long_segment_spanning_many_cells(self) -> None:
        # One 2 km segment: the stop's cells only overlap the middle of it.
        index = sa.RoadIndex(sa.roads_from_features([way([(-1000, -1000), (1000, 1000)], highway="trunk")]))
        _, _, distance, _ = index.nearest(*at(10, -10))
        self.assertAlmostEqual(distance, math.hypot(10, 10), delta=0.2)

    def test_polygon_and_multilinestring_geometries(self) -> None:
        ring = [[lon, lat] for lat, lon in (at(n, e) for n, e in [(-30, -30), (-30, 30), (30, 30), (30, -30), (-30, -30)])]
        features = [
            {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [ring]}, "properties": {"highway": "residential"}},
            {"type": "Feature", "geometry": {"type": "MultiLineString", "coordinates": [ring[:2], ring[2:4]]},
             "properties": {"highway": "service"}},
            {"type": "Feature", "geometry": {"type": "Point", "coordinates": ring[0]}, "properties": {"highway": "residential"}},
        ]
        roads = list(sa.roads_from_features(features))
        self.assertEqual(len(roads), 3)
        self.assertAlmostEqual(sa.RoadIndex(roads).nearest(*at(0, 25))[2], 5.0, delta=0.1)

    def test_index_near_stops_keeps_only_reachable_segments_and_same_answers(self) -> None:
        roads = list(sa.roads_from_features([
            STREET,
            way([(0, 2000), (10, 2000)], highway="primary"),  # 2 km away from every stop
            way([(-1000, -1000), (1000, 1000)], highway="trunk"),  # long, passes the stop
        ]))
        stops = [at(0, 0), at(5, 15)]
        near = sa.RoadIndex(roads, near=sa.cells_near(stops))
        self.assertEqual(near.segments, 2)
        full = sa.RoadIndex(roads)
        for lat, lon in stops:
            self.assertEqual(near.nearest(lat, lon), full.nearest(lat, lon))

    def test_osmium_filter_lists_the_drivable_classes(self) -> None:
        expression = sa.osmium_filter()
        self.assertTrue(expression.startswith("w/highway="))
        self.assertEqual(set(expression.removeprefix("w/highway=").split(",")), sa.DRIVABLE_HIGHWAYS)

    def test_load_roads_reads_osmium_geojsonseq(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "roads.geojsonseq"
            path.write_text("\x1e" + json.dumps(STREET) + "\n\n" + json.dumps(way([(0, 0), (1, 1)], highway="footway")) + "\n",
                            encoding="utf-8")
            roads = list(sa.load_roads(path))
        self.assertEqual([road.highway for road in roads], ["residential"])


class TableTests(unittest.TestCase):
    def build(self, roads: list[dict] | None) -> sqlite3.Connection:
        db = make_db([
            stop("curb", 0, 0),
            stop("station", 30, 0, 1),
            stop("no-type", -30, 0, None),
            stop("entrance", 0, 5, 2),
            stop("far", 0, -60),
            ("no-coords", None, None, 0),
        ])
        counts = sa.build_street_anchors(db, None if roads is None else sa.roads_from_features(roads), "2026-12-20T00:00:00Z")
        self.counts = counts
        return db

    def test_rows_for_stops_and_stations_within_reach(self) -> None:
        db = self.build([STREET])
        rows = {row[0]: row for row in db.execute(f"SELECT * FROM {sa.TABLE}")}
        self.assertEqual(set(rows), {"curb", "station", "no-type"})
        self.assertEqual(rows["curb"][3], 20.0)
        self.assertEqual(rows["curb"][4], "residential")
        self.assertEqual(self.counts, {"stops": 4, "anchors": 3, "manual": 0, "segments": 1, "missing": ["far"],
                                       "override_problems": []})
        metadata = dict(db.execute("SELECT key, value FROM app_metadata"))
        self.assertEqual(metadata["street_anchors_license"], "ODbL-1.0")
        self.assertEqual(metadata["street_anchors_attribution"], "© OpenStreetMap contributors")
        self.assertEqual(metadata["street_anchors_osm_timestamp"], "2026-12-20T00:00:00Z")
        validate_street_anchors(db, "1.7")

    def test_without_osm_the_table_exists_and_is_empty(self) -> None:
        db = self.build(None)
        self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {sa.TABLE}").fetchone()[0], 0)
        self.assertNotIn("street_anchors_license", dict(db.execute("SELECT key, value FROM app_metadata")))
        validate_street_anchors(db, "1.7")

    def test_rebuild_replaces_rows(self) -> None:
        db = self.build([STREET])
        sa.build_street_anchors(db, sa.roads_from_features([way([(-200, 3), (200, 3)], highway="service")]))
        self.assertEqual(db.execute(f"SELECT distance_m, highway FROM {sa.TABLE} WHERE stop_id = 'curb'").fetchone(), (3.0, "service"))


class OverrideTests(unittest.TestCase):
    PAYLOAD = {"pvta": [{"stop_id": "far", "lat": at(0, -70)[0], "lon": at(0, -70)[1], "source": "local",
                         "note": "access road in front of the entrance"}]}

    def test_parse_validates_entries(self) -> None:
        overrides = sa.parse_overrides(self.PAYLOAD, "pvta")
        self.assertEqual([o.stop_id for o in overrides], ["far"])
        self.assertEqual(sa.parse_overrides(self.PAYLOAD, "uta"), [])
        entry = self.PAYLOAD["pvta"][0]
        bad = {
            "apple source": {**entry, "source": "apple"},
            "no source": {k: v for k, v in entry.items() if k != "source"},
            "no stop id": {**entry, "stop_id": ""},
            "text lat": {**entry, "lat": "north"},
            "outside wgs84": {**entry, "lat": 95.0},
        }
        for label, value in bad.items():
            with self.subTest(label), self.assertRaises(ValueError):
                sa.parse_overrides({"pvta": [value]}, "pvta")
        with self.assertRaises(ValueError):
            sa.parse_overrides({"pvta": [entry, entry]}, "pvta")
        with self.assertRaises(ValueError):
            sa.parse_overrides([], "pvta")

    def test_load_overrides_missing_file_is_empty(self) -> None:
        self.assertEqual(sa.load_overrides(Path("/nonexistent/overrides.json"), "pvta"), [])

    def test_override_adds_or_replaces_anchor_and_reports_problems(self) -> None:
        db = make_db([stop("far", 0, 0), stop("curb", 0, 100), stop("gone-far", 0, 300)])
        overrides = sa.parse_overrides({"pvta": [
            *self.PAYLOAD["pvta"],
            {"stop_id": "curb", "lat": at(0, 100)[0] + 10 * M_LAT, "lon": at(0, 100)[1], "source": "osm"},
            {"stop_id": "ghost", "lat": LAT0, "lon": LON0, "source": "aerial"},
            {"stop_id": "gone-far", "lat": at(0, 150)[0], "lon": at(0, 150)[1], "source": "osm"},
        ]}, "pvta")
        street = way([(-200, 120), (200, 120)], highway="residential")
        counts = sa.build_street_anchors(db, sa.roads_from_features([street]), "", overrides)
        rows = {row[0]: row for row in db.execute(f"SELECT * FROM {sa.TABLE}")}
        self.assertEqual(rows["far"][3:], (70.0, "manual"))  # no street near the given point: used as given
        # The real stop is 10 m north; snapped to the street 20 m east of it, replacing the computed anchor.
        self.assertEqual(rows["curb"][4], "manual")
        self.assertAlmostEqual(rows["curb"][3], math.hypot(10, 20), delta=0.2)
        self.assertAlmostEqual(rows["curb"][1], at(10, 120)[0], places=6)
        self.assertEqual(counts["manual"], 2)
        self.assertEqual(counts["missing"], ["gone-far"])
        self.assertEqual(len(counts["override_problems"]), 2)
        validate_street_anchors(db, "1.7")

    def test_manual_rows_alone_need_no_odbl_notice(self) -> None:
        db = make_db([stop("far", 0, 0)])
        sa.build_street_anchors(db, None, "", sa.parse_overrides(self.PAYLOAD, "pvta"))
        self.assertNotIn("street_anchors_license", dict(db.execute("SELECT key, value FROM app_metadata")))
        validate_street_anchors(db, "1.7")

    def test_validation_limits_manual_rows_to_100_m(self) -> None:
        db = make_db([stop("a", 0, 0)])
        sa.build_street_anchors(db, None)
        db.execute(f"INSERT INTO {sa.TABLE} VALUES (?, ?, ?, ?, ?)", ("a", *at(0, 120), 120.0, "manual"))
        with self.assertRaises(ValueError):
            validate_street_anchors(db, "1.7")


class ValidationTests(unittest.TestCase):
    def test_older_schema_without_table_passes_and_17_requires_it(self) -> None:
        db = make_db([stop("a", 0, 0)])
        validate_street_anchors(db, "1.6")
        with self.assertRaises(ValueError):
            validate_street_anchors(db, "1.7")

    def test_rejects_bad_rows(self) -> None:
        cases = {
            "unknown stop": ("ghost", *at(0, 20), 20.0, "residential"),
            "too far": ("a", *at(0, 20), 41.0, "residential"),
            "anchor far away": ("a", *at(0, 500), 20.0, "residential"),
            "no highway": ("a", *at(0, 20), 20.0, " "),
        }
        for label, row in cases.items():
            with self.subTest(label):
                db = make_db([stop("a", 0, 0)])
                sa.build_street_anchors(db, None)
                db.execute(f"INSERT INTO {sa.TABLE} VALUES (?, ?, ?, ?, ?)", row)
                db.executemany("INSERT INTO app_metadata VALUES (?, ?)", [("street_anchors_license", "ODbL-1.0"),
                                                                         ("street_anchors_attribution", sa.ATTRIBUTION)])
                with self.assertRaises(ValueError):
                    validate_street_anchors(db, "1.7")

    def test_rows_need_the_odbl_notice(self) -> None:
        db = make_db([stop("a", 0, 0)])
        sa.build_street_anchors(db, None)
        db.execute(f"INSERT INTO {sa.TABLE} VALUES (?, ?, ?, ?, ?)", ("a", *at(0, 20), 20.0, "residential"))
        with self.assertRaisesRegex(ValueError, "ODbL"):
            validate_street_anchors(db, "1.7")


if __name__ == "__main__":
    unittest.main()


class RepositoryConfigTests(unittest.TestCase):
    def test_committed_overrides_parse_for_every_agency(self) -> None:
        root = Path(__file__).resolve().parent.parent
        path = root / "config" / "street_anchor_overrides.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        agencies = [entry["id"] for entry in json.loads((root / "config" / "agencies.json").read_text(encoding="utf-8"))]
        self.assertLessEqual(set(payload), set(agencies))
        for agency in agencies:
            sa.load_overrides(path, agency)


class SummaryTests(unittest.TestCase):
    def test_summary_lists_stops_without_anchor(self) -> None:
        import os
        from unittest import mock

        from scripts import convert

        db = make_db([stop("curb", 0, 0), stop("far", 0, -60)])
        db.execute("ALTER TABLE stops ADD COLUMN stop_name TEXT")
        db.execute("UPDATE stops SET stop_name = 'Fine Arts Center' WHERE stop_id = 'far'")
        counts = sa.build_street_anchors(db, sa.roads_from_features([STREET]))
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary.md"
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
                convert.write_street_anchor_summary(db, "pvta", counts)
            text = summary.read_text(encoding="utf-8")
        self.assertIn("1 of 2 stops have a street anchor (0 manual); 1 have none.", text)
        self.assertIn("- `far` Fine Arts Center", text)

"""Schema 1.6: route pattern tables (route_patterns, route_pattern_stops, trip_patterns, shape_simplified)."""

from __future__ import annotations

import sqlite3
import unittest

from scripts import route_patterns as rp
from scripts.validate_release import validate_patterns


def make_db(trips: list[tuple[str, str, int, str, str | None, list[str]]], shapes: dict[str, list[tuple[float, float]]] | None = None) -> sqlite3.Connection:
    """trips: (trip_id, route_id, direction_id, headsign, shape_id, stop_ids)."""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE stops (stop_id TEXT)")
    db.execute("CREATE TABLE trips (trip_id TEXT, route_id TEXT, direction_id INTEGER, trip_headsign TEXT, shape_id TEXT)")
    db.execute("CREATE TABLE stop_times (trip_id TEXT, stop_id TEXT, stop_sequence INTEGER)")
    stops = set()
    for trip_id, route_id, direction_id, headsign, shape_id, stop_ids in trips:
        db.execute("INSERT INTO trips VALUES (?, ?, ?, ?, ?)", (trip_id, route_id, direction_id, headsign, shape_id))
        # Sequences deliberately not starting at 0 and with gaps, like real feeds.
        for index, stop_id in enumerate(stop_ids):
            db.execute("INSERT INTO stop_times VALUES (?, ?, ?)", (trip_id, stop_id, 10 + index * 5))
            stops.add(stop_id)
    db.executemany("INSERT INTO stops VALUES (?)", [(stop_id,) for stop_id in sorted(stops)])
    if shapes is not None:
        db.execute("CREATE TABLE shapes (shape_id TEXT, shape_pt_lat REAL, shape_pt_lon REAL, shape_pt_sequence INTEGER)")
        for shape_id, points in shapes.items():
            # Inserted in reverse so the builder must sort by shape_pt_sequence.
            for sequence, (lat, lon) in reversed(list(enumerate(points))):
                db.execute("INSERT INTO shapes VALUES (?, ?, ?, ?)", (shape_id, lat, lon, sequence + 1))
    return db


def rows(db: sqlite3.Connection, query: str) -> list[tuple]:
    return db.execute(query).fetchall()


FULL = ["A", "B", "C", "D"]
SHORT = ["A", "B", "C"]


class PatternTests(unittest.TestCase):
    def test_short_turn_becomes_its_own_pattern_with_terminal(self) -> None:
        db = make_db([
            ("t1", "30", 0, "Hampshire Mall", "s1", FULL),
            ("t2", "30", 0, "Hampshire Mall", "s1", FULL),
            ("t3", "30", 0, "Haigis Mall", "s1", SHORT),
        ])
        counts = rp.build_route_patterns(db)
        self.assertEqual(counts["patterns"], 2)
        patterns = rows(db, "SELECT terminal_stop_id, stop_count, trip_count, headsign, is_primary FROM route_patterns ORDER BY trip_count DESC")
        self.assertEqual(patterns, [("D", 4, 2, "Hampshire Mall", 1), ("C", 3, 1, "Haigis Mall", 0)])
        short_id = db.execute("SELECT pattern_id FROM trip_patterns WHERE trip_id = 't3'").fetchone()[0]
        self.assertEqual([r[0] for r in rows(db, f"SELECT stop_id FROM route_pattern_stops WHERE pattern_id = '{short_id}' ORDER BY stop_sequence")], SHORT)
        validate_patterns(db, "1.6")

    def test_same_stops_with_two_shapes_are_two_patterns(self) -> None:
        db = make_db([
            ("t1", "R44", 1, "X", "a", FULL),
            ("t2", "R44", 1, "X", "b", FULL),
        ])
        rp.build_route_patterns(db)
        self.assertEqual(rows(db, "SELECT shape_id FROM route_patterns ORDER BY shape_id"), [("a",), ("b",)])
        # One primary per direction; the tie goes to the smaller pattern_id.
        primaries = rows(db, "SELECT pattern_id FROM route_patterns WHERE is_primary = 1")
        self.assertEqual(primaries, [min(rows(db, "SELECT pattern_id FROM route_patterns"))])

    def test_one_primary_per_route_and_direction(self) -> None:
        db = make_db([
            ("t1", "30", 0, "", None, FULL),
            ("t2", "30", 1, "", None, list(reversed(FULL))),
            ("t3", "31", 0, "", None, SHORT),
        ])
        rp.build_route_patterns(db)
        self.assertEqual(
            rows(db, "SELECT route_id, direction_id, SUM(is_primary) FROM route_patterns GROUP BY route_id, direction_id ORDER BY 1, 2"),
            [("30", 0, 1), ("30", 1, 1), ("31", 0, 1)],
        )
        self.assertEqual(rows(db, "SELECT COUNT(*) FROM route_patterns WHERE shape_id IS NULL"), [(3,)])

    def test_pattern_id_is_stable(self) -> None:
        first = rp.pattern_id_for("30", 0, FULL, "s1")
        self.assertEqual(first, rp.pattern_id_for("30", 0, list(FULL), "s1"))
        self.assertTrue(first.startswith("30:0:"))
        self.assertNotEqual(first, rp.pattern_id_for("30", 0, FULL, "s2"))
        self.assertNotEqual(first, rp.pattern_id_for("30", 0, SHORT, "s1"))
        self.assertNotEqual(rp.pattern_id_for("30", 0, FULL, None), rp.pattern_id_for("30", 0, FULL, ""+"x"))

    def test_feed_without_shape_or_direction_columns(self) -> None:
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE stops (stop_id TEXT)")
        db.executemany("INSERT INTO stops VALUES (?)", [("A",), ("B",)])
        db.execute("CREATE TABLE trips (trip_id TEXT, route_id TEXT)")
        db.execute("INSERT INTO trips VALUES ('t1', 'X')")
        db.execute("CREATE TABLE stop_times (trip_id TEXT, stop_id TEXT, stop_sequence INTEGER)")
        db.executemany("INSERT INTO stop_times VALUES (?, ?, ?)", [("t1", "A", 1), ("t1", "B", 2)])
        counts = rp.build_route_patterns(db)
        self.assertEqual((counts["patterns"], counts["shapes"]), (1, 0))
        self.assertEqual(rows(db, "SELECT direction_id, shape_id, headsign, is_primary FROM route_patterns"), [(0, None, "", 1)])
        validate_patterns(db, "1.6")


class ShapeTests(unittest.TestCase):
    def test_polyline_matches_google_reference(self) -> None:
        # Reference example from Google's polyline algorithm documentation.
        points = [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
        self.assertEqual(rp.encode_polyline(points), "_p~iF~ps|U_ulLnnqC_mqNvxq`@")
        self.assertEqual(rp.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@"), points)

    def test_simplified_shape_drops_collinear_points_and_keeps_order(self) -> None:
        straight = [(42.0 + i * 0.0001, -72.5) for i in range(20)]
        corner = straight + [(42.0019, -72.5 + i * 0.0001) for i in range(1, 10)]
        db = make_db([("t1", "30", 0, "", "s1", FULL)], shapes={"s1": corner, "unused": straight})
        counts = rp.build_route_patterns(db)
        self.assertEqual(counts["shapes"], 1)
        shape_id, tolerance, point_count, polyline = db.execute("SELECT * FROM shape_simplified").fetchone()
        self.assertEqual((shape_id, tolerance), ("s1", 5.0))
        decoded = rp.decode_polyline(polyline)
        self.assertEqual(point_count, len(decoded))
        self.assertEqual(len(decoded), 3)  # start, corner, end
        self.assertEqual(decoded[0], (42.0, -72.5))
        self.assertEqual(decoded[-1], (42.0019, -72.4991))

    def test_missing_shapes_table_yields_no_rows(self) -> None:
        db = make_db([("t1", "30", 0, "", "s1", FULL)])
        self.assertEqual(rp.build_route_patterns(db)["shapes"], 0)
        validate_patterns(db, "1.6")


class ValidationTests(unittest.TestCase):
    def test_older_packs_without_tables_pass(self) -> None:
        validate_patterns(make_db([("t1", "30", 0, "", None, FULL)]), "1.5")

    def test_1_6_requires_tables(self) -> None:
        with self.assertRaises(ValueError):
            validate_patterns(make_db([("t1", "30", 0, "", None, FULL)]), "1.6")

    def test_detects_two_primaries_and_missing_trip(self) -> None:
        db = make_db([("t1", "30", 0, "", None, FULL), ("t2", "30", 0, "", None, SHORT)])
        rp.build_route_patterns(db)
        db.execute("UPDATE route_patterns SET is_primary = 1")
        with self.assertRaisesRegex(ValueError, "primary"):
            validate_patterns(db, "1.6")
        rp.build_route_patterns(db)
        db.execute("DELETE FROM trip_patterns WHERE trip_id = 't2'")
        with self.assertRaisesRegex(ValueError, "without a pattern|wrong trip count"):
            validate_patterns(db, "1.6")


if __name__ == "__main__":
    unittest.main()

"""Schema 1.4: transfer tables (stop_lines, stop_transfers, canonical_route_transfers)."""

from __future__ import annotations

import sqlite3
import unittest
from datetime import date

from scripts import stop_transfers as st
from scripts.validate_release import validate_transfers

# ~111 m per 0.001 degree of latitude.
M = 0.001 / 111.2


def lat(meters: float) -> float:
    return 42.0 + meters * M


class ConfigTests(unittest.TestCase):
    def test_defaults_without_block(self) -> None:
        config = st.parse_transfer_config({"id": "uta"})
        self.assertEqual((config.bus_radius_m, config.rail_radius_m, config.min_departures_per_week), (150, 400, 5))

    def test_rejects_unknown_keys_bad_radii_and_pattern_without_group(self) -> None:
        for block in (
            {"radius": 100},
            {"bus_radius_m": 500, "rail_radius_m": 400},
            {"rail_radius_m": 900},
            {"family_pattern": "E$"},
            {"exclude_routes": ["("]},
        ):
            with self.subTest(block=block), self.assertRaises(ValueError):
                st.parse_transfer_config({"transfers": block})

    def test_family_key_folds_variants(self) -> None:
        import re

        pattern = re.compile(r"^(.*\d)(E|NS)$")
        self.assertEqual(st.family_key("B43E", "943", pattern), "B43")
        self.assertEqual(st.family_key("38NS", "938", pattern), "38")
        self.assertEqual(st.family_key("NE", "NE60", pattern), "NE")  # no digit: a line of its own
        self.assertEqual(st.family_key("", "X1", pattern), "X1")

    def test_rail_types(self) -> None:
        self.assertTrue(all(st.is_rail(kind) for kind in (0, 1, 2, 12, 101, 401, 900)))
        self.assertFalse(any(st.is_rail(kind) for kind in (3, 4, 700, None)))


class CalendarTests(unittest.TestCase):
    def test_service_mask_applies_rules_and_exceptions(self) -> None:
        week = [date(2026, 12, 14 + offset) for offset in range(7)]  # Monday..Sunday
        rules = {"wk": ((True,) * 5 + (False, False), date(2026, 12, 1), date(2026, 12, 31))}
        exceptions = {date(2026, 12, 15): {"wk": 2}, date(2026, 12, 19): {"sat": 1}}
        self.assertEqual(st.service_mask("wk", week, rules, exceptions), 0b11101)
        self.assertEqual(st.service_mask("sat", week, rules, exceptions), 0b100000)

    def test_reference_week_skips_a_holiday_week(self) -> None:
        # Feed starts in a holiday week where the weekday service only runs on Friday.
        rules = {"wk": ((True,) * 5 + (False, False), date(2026, 12, 21), date(2027, 3, 1))}
        exceptions = {date(2026, 12, 21 + offset): {"wk": 2} for offset in range(4)}
        week = st.choose_reference_week(date(2026, 12, 21), {"wk": 10}, rules, exceptions)
        self.assertEqual(week[0], date(2026, 12, 28))


class RouteTransferTests(unittest.TestCase):
    ROUTES = {
        "own": ("B43", 3),
        "own-x": ("B43E", 3),
        "a": ("31", 3),
        "b": ("39", 3),
        "t": ("T4", 3),
        "rail": ("VF", 2),
        "few": ("904", 3),
    }
    CONFIG = st.TransferConfig(family_pattern=r"^(.*\d)(E|NS)$", exclude_routes=(r"T\d+",))

    def rows(self, sequence, departures, neighbours=None):
        result = st.compute_route_transfers(sequence, "own", self.ROUTES, departures, neighbours or {}, self.CONFIG)
        return {(stop, route): (via, walk, role, rank) for stop, route, via, walk, role, rank in result}

    def test_best_stop_in_a_run_gets_the_highlight(self) -> None:
        departures = {"s1": {"a": 50}, "s2": {"a": 50}, "s3": {"a": 50}}
        neighbours = {"s1": [("n1", 120)]}
        rows = self.rows(["s1", "s2", "s3"], departures, neighbours)
        self.assertEqual(rows[("s1", "a")][2], "best")  # same stop, earliest
        self.assertEqual([rows[(stop, "a")][2] for stop in ("s2", "s3")], ["along", "along"])

    def test_shorter_walk_later_in_the_run_wins(self) -> None:
        departures = {"n1": {"rail": 14}, "n2": {"rail": 14}}
        neighbours = {"s1": [("n1", 300)], "s2": [("n2", 60)]}
        rows = self.rows(["s1", "s2"], departures, neighbours)
        self.assertEqual(rows[("s1", "rail")][2], "along")
        self.assertEqual(rows[("s2", "rail")][:3], ("n2", 60, "best"))

    def test_a_gap_starts_a_new_run(self) -> None:
        departures = {"s1": {"a": 50}, "s3": {"a": 50}}
        rows = self.rows(["s1", "s2", "s3"], departures)
        self.assertEqual((rows[("s1", "a")][2], rows[("s3", "a")][2]), ("best", "best"))

    def test_family_helpers_terminating_and_rare_lines(self) -> None:
        departures = {"s1": {"own": 90, "own-x": 40, "t": 5, "b": 0, "few": 3, "a": 20}}
        rows = self.rows(["s1"], departures)
        self.assertEqual(sorted(route for _, route in rows), ["a", "few"])
        self.assertEqual(rows[("s1", "few")][2], "rare")

    def test_order_is_rail_then_walk_then_name(self) -> None:
        departures = {"s1": {"b": 20, "a": 20}, "n1": {"rail": 20}}
        rows = self.rows(["s1"], departures, {"s1": [("n1", 200)]})
        ranked = sorted(rows.items(), key=lambda item: item[1][3])
        self.assertEqual([route for (_, route), _ in ranked], ["rail", "a", "b"])


class StopTransferPairTests(unittest.TestCase):
    def test_radii_parent_station_and_gtfs_transfers(self) -> None:
        stops = {
            "a": (lat(0), -72.5, ""),
            "b": (lat(140), -72.5, ""),        # bus neighbour
            "c": (lat(300), -72.5, ""),        # too far for buses
            "rail": (lat(-350), -72.5, ""),    # rail station, inside rail radius of a
            "bay1": (lat(2000), -72.5, "hub"),
            "bay2": (lat(2600), -72.5, "hub"),  # same station, far apart
            "x": (lat(5000), -72.5, ""),
            "y": (lat(5100), -72.5, ""),
        }
        served = set(stops)
        transfers = [("x", "y", 3, None), ("a", "c", 2, 180), ("x", "x", 0, None)]
        pairs = st.compute_stop_transfers(stops, served, {"rail"}, st.TransferConfig(), transfers)
        self.assertEqual(pairs[("a", "b")][3], "nearby")
        self.assertNotIn(("b", "c"), pairs)
        self.assertEqual(pairs[("a", "rail")][3], "rail_hub")
        self.assertNotIn(("b", "rail"), pairs)  # 490 m
        self.assertEqual(pairs[("bay1", "bay2")][3], "parent_station")
        self.assertNotIn(("x", "y"), pairs)  # transfer_type 3
        self.assertEqual(pairs[("a", "c")][3:], ["gtfs_transfer", 180])
        distance, walk_m, walk_secs = pairs[("a", "b")][:3]
        self.assertAlmostEqual(distance, 140, delta=2)
        self.assertEqual(walk_m, round(distance * 1.3))
        self.assertEqual(walk_secs, round(walk_m / 1.2))


class BuildTests(unittest.TestCase):
    def make_database(self) -> sqlite3.Connection:
        db = sqlite3.connect(":memory:")
        db.executescript(
            """
            CREATE TABLE app_metadata (key TEXT, value TEXT);
            INSERT INTO app_metadata VALUES ('feed_start_date', '20261214');
            CREATE TABLE routes (route_id TEXT, route_short_name TEXT, route_type TEXT);
            INSERT INTO routes VALUES ('own', '1', '3'), ('other', '2', '3'), ('train', 'R', '2');
            CREATE TABLE stops (stop_id TEXT, stop_lat TEXT, stop_lon TEXT, parent_station TEXT);
            CREATE TABLE calendar (service_id TEXT, monday TEXT, tuesday TEXT, wednesday TEXT, thursday TEXT,
                friday TEXT, saturday TEXT, sunday TEXT, start_date TEXT, end_date TEXT);
            INSERT INTO calendar VALUES ('wk', '1', '1', '1', '1', '1', '0', '0', '20261201', '20270301');
            CREATE TABLE trips (route_id TEXT, service_id TEXT, trip_id TEXT, direction_id TEXT);
            INSERT INTO trips VALUES ('own', 'wk', 'o1', '0'), ('other', 'wk', 'x1', '0'), ('train', 'wk', 'r1', '1');
            CREATE TABLE stop_times (trip_id TEXT, stop_id TEXT, stop_sequence INTEGER, pickup_type TEXT,
                departure_secs INTEGER);
            INSERT INTO stop_times VALUES
                ('o1', 's1', 1, '0', 3600), ('o1', 's2', 2, '0', 3700), ('o1', 's3', 3, '0', 3800),
                ('x1', 's2', 1, '0', 3650), ('x1', 's9', 2, '1', 3750), ('x1', 's8', 3, '0', 3900),
                ('r1', 'stn', 1, '0', 4000), ('r1', 'far', 2, '0', 9000);
            CREATE TABLE canonical_route_stops (route_id TEXT, direction_id INTEGER, stop_id TEXT,
                superset_sequence INTEGER, progress_ratio REAL);
            INSERT INTO canonical_route_stops VALUES ('own', 0, 's1', 0, 0), ('own', 0, 's2', 1, 0.5), ('own', 0, 's3', 2, 1);
            """
        )
        db.executemany(
            "INSERT INTO stops VALUES (?, ?, ?, '')",
            [("s1", lat(0), -72.5), ("s2", lat(1000), -72.5), ("s3", lat(2000), -72.5), ("s9", lat(1100), -72.5),
             ("s8", lat(9000), -72.5), ("stn", lat(2300), -72.5), ("far", lat(90000), -72.5)],
        )
        return db

    def test_build_fills_all_tables(self) -> None:
        db = self.make_database()
        counts = st.build_stop_transfers(db, st.TransferConfig())
        self.assertEqual(counts["reference_week"], "2026-12-14")

        lines = {row[:3]: row[3:] for row in db.execute("SELECT * FROM stop_lines")}
        self.assertEqual(lines[("s2", "other", 0)], (5, 0b11111, 3650, 3650))
        self.assertEqual(lines[("s3", "own", 0)][0], 0)          # trip ends here: no boarding
        self.assertEqual(lines[("s9", "other", 0)][0], 0)        # pickup_type 1
        self.assertEqual(lines[("stn", "train", 1)][0], 5)

        pairs = {row[:2]: row for row in db.execute("SELECT * FROM stop_transfers")}
        self.assertEqual(pairs[("s3", "stn")][6], "rail_hub")
        self.assertEqual(pairs[("s3", "stn")][5], "estimate")

        route = list(db.execute(
            "SELECT stop_id, transfer_route_id, via_stop_id, role FROM canonical_route_transfers ORDER BY stop_id"
        ))
        self.assertEqual(route, [("s2", "other", "s2", "best"), ("s3", "train", "stn", "best")])
        validate_transfers(db, "1.4")

    def test_validation_rejects_broken_rows(self) -> None:
        db = self.make_database()
        st.build_stop_transfers(db, st.TransferConfig())
        db.execute("INSERT INTO stop_transfers VALUES ('s1', 's1', 0, 0, 0, 'estimate', 'nearby', NULL)")
        with self.assertRaises(ValueError):
            validate_transfers(db, "1.4")

    def test_validation_needs_tables_from_1_4(self) -> None:
        db = self.make_database()
        validate_transfers(db, "1.3")
        with self.assertRaises(ValueError):
            validate_transfers(db, "1.4")


if __name__ == "__main__":
    unittest.main()

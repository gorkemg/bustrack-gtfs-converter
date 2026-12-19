"""Schema 1.5: station tables (station_groups, station_group_members)."""

from __future__ import annotations

import sqlite3
import unittest

from scripts import station_groups as sg
from scripts.validate_release import validate_stations

M = 0.001 / 111.2  # degrees of latitude per metre


def make_db(stops: list[tuple], served: list[str], headsigns: dict[str, str] | None = None) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE stops (stop_id TEXT, stop_name TEXT, stop_lat REAL, stop_lon REAL, "
        "location_type INTEGER, parent_station TEXT, platform_code TEXT)"
    )
    db.executemany("INSERT INTO stops VALUES (?, ?, ?, ?, ?, ?, ?)", stops)
    db.execute("CREATE TABLE trips (trip_id TEXT, trip_headsign TEXT)")
    db.execute("CREATE TABLE stop_times (trip_id TEXT, stop_id TEXT)")
    for index, stop_id in enumerate(served):
        trip_id = f"t{index}"
        db.execute("INSERT INTO trips VALUES (?, ?)", (trip_id, (headsigns or {}).get(stop_id, "")))
        db.execute("INSERT INTO stop_times VALUES (?, ?)", (trip_id, stop_id))
    return db


def stop(stop_id: str, name: str, metres: float, location_type: int = 0, parent: str = "", platform: str = "") -> tuple:
    return (stop_id, name, 42.0 + metres * M, -72.6, location_type, parent, platform)


class ConfigTests(unittest.TestCase):
    def test_defaults_and_validation(self) -> None:
        self.assertEqual(sg.parse_station_config({"id": "pvta"}), sg.StationConfig())
        config = sg.parse_station_config({"stations": {"infer": True, "deny": ["Vista Station"]}})
        self.assertTrue(config.infer)
        self.assertEqual(config.deny, ("vista station",))
        for block in ({"radius": 1}, {"link_m": 400, "max_span_m": 300}, {"max_span_m": 5000}, {"deny": "x"}, []):
            with self.subTest(block=block), self.assertRaises(ValueError):
                sg.parse_station_config({"stations": block})


class NameTests(unittest.TestCase):
    def test_split_and_hub_base(self) -> None:
        self.assertEqual(sg.split_name("Ogden Central Station (Bay C)"), ("Ogden Central Station", "Bay C"))
        self.assertEqual(sg.split_name("HTC Bay 7"), ("HTC", "Bay 7"))
        self.assertEqual(sg.hub_base("Ogden Central Station (Bay C)"), "Ogden Central Station")
        self.assertEqual(sg.hub_base("Olympus Cove P+R (Bay D)"), "Olympus Cove P+R")
        # Street names that merely contain a keyword are not hubs.
        self.assertIsNone(sg.hub_base("Vista Station Blvd / Cephus Rd (SB)"))
        self.assertIsNone(sg.hub_base("State St / Central Pointe Pl (NB)"))

    def test_member_labels(self) -> None:
        self.assertEqual(sg.member_label("Union Station Bay 7", "Springfield Union Station", "7"), "Bay 7")
        self.assertEqual(sg.member_label("Academy of Music (E)", "Academy of Music", ""), "E")
        self.assertEqual(sg.member_label("Main / Masonic (W)", "Academy of Music", ""), "Main / Masonic (W)")
        self.assertEqual(sg.member_label("High Point", "High Point", ""), "")
        self.assertEqual(sg.member_label("Provo Central Station", "Provo Central Station", "3"), "Bay 3")


class BuildTests(unittest.TestCase):
    def test_gtfs_parent_becomes_pair_with_labels(self) -> None:
        db = make_db(
            [
                stop("place_AcaMus", "Academy of Music", 0, location_type=1),
                stop("261", "Academy of Music (E)", 30, parent="place_AcaMus"),
                stop("260", "Main / Masonic (W)", 35, parent="place_AcaMus"),
            ],
            served=["261", "260"],
        )
        counts = sg.build_station_groups(db, sg.StationConfig())
        self.assertEqual(counts, {"gtfs": 1, "inferred": 0, "members": 2})
        self.assertEqual(
            db.execute("SELECT station_id, station_name, kind, source, member_count FROM station_groups").fetchall(),
            [("place_AcaMus", "Academy of Music", "pair", "gtfs", 2)],
        )
        labels = dict(db.execute("SELECT stop_id, label FROM station_group_members"))
        self.assertEqual(labels, {"261": "E", "260": "Main / Masonic (W)"})
        validate_stations(db, "1.5")

    def test_same_named_platforms_fall_back_to_headsign(self) -> None:
        db = make_db(
            [
                stop("110012", "High Point", 0, location_type=1),
                stop("2890", "High Point", 10, parent="110012"),
                stop("2891", "High Point", 20, parent="110012"),
            ],
            served=["2890", "2891"],
            headsigns={"2890": "East Towne", "2891": "Junction Rd"},
        )
        sg.build_station_groups(db, sg.StationConfig())
        labels = dict(db.execute("SELECT stop_id, label FROM station_group_members"))
        self.assertEqual(labels, {"2890": "\u2192 East Towne", "2891": "\u2192 Junction Rd"})

    def test_hub_sorted_naturally_and_unserved_children_skipped(self) -> None:
        stops = [stop("place_UnSta", "Springfield Union Station", 0, location_type=1)]
        stops += [stop(f"51{n:02d}", f"Union Station Bay {n}", n * 5, parent="place_UnSta", platform=str(n)) for n in (10, 2, 1)]
        stops.append(stop("5199", "Union Station Bay 99", 5, parent="place_UnSta"))
        db = make_db(stops, served=["5110", "5102", "5101"])
        sg.build_station_groups(db, sg.StationConfig())
        rows = db.execute("SELECT label FROM station_group_members ORDER BY sort_order").fetchall()
        self.assertEqual([row[0] for row in rows], ["Bay 1", "Bay 2", "Bay 10"])
        self.assertEqual(db.execute("SELECT kind FROM station_groups").fetchone()[0], "hub")

    def test_inference_is_opt_in_respects_span_and_deny(self) -> None:
        stops = [
            stop("a", "Ogden Central Station (Bay A)", 0),
            stop("b", "Ogden Central Station (Bay B)", 100),
            stop("c", "Ogden Central Station (Bay C)", 200),
            stop("far1", "Lehi Station (Bay A)", 5000),
            stop("far2", "Lehi Station (Bay B)", 5400),  # 400 m away: no link
            stop("d1", "Denied Station (NB)", 8000),
            stop("d2", "Denied Station (SB)", 8020),
        ]
        served = [item[0] for item in stops]
        db = make_db(stops, served)
        self.assertEqual(sg.build_station_groups(db, sg.StationConfig())["inferred"], 0)
        counts = sg.build_station_groups(db, sg.StationConfig(infer=True, deny=("denied station",)))
        self.assertEqual(counts["inferred"], 1)
        self.assertEqual(
            db.execute("SELECT station_id, station_name, kind, source FROM station_groups").fetchone(),
            ("station:ogden-central-station", "Ogden Central Station", "hub", "inferred"),
        )
        validate_stations(db, "1.5")

    def test_inference_drops_chains_wider_than_max_span(self) -> None:
        stops = [stop(str(n), f"Long Station (Bay {n})", n * 140) for n in range(4)]  # chain spans 420 m
        db = make_db(stops, [item[0] for item in stops])
        self.assertEqual(sg.build_station_groups(db, sg.StationConfig(infer=True))["inferred"], 0)


class ValidationTests(unittest.TestCase):
    def test_old_schemas_without_tables_pass_and_bad_rows_fail(self) -> None:
        db = make_db([stop("x", "X", 0)], ["x"])
        validate_stations(db, "1.4")
        with self.assertRaises(ValueError):
            validate_stations(db, "1.5")
        sg.create_station_tables(db)
        db.execute("INSERT INTO station_groups VALUES ('s', 'S', 42, -72, 'pair', 'gtfs', 2)")
        db.execute("INSERT INTO station_group_members VALUES ('s', 'x', 'A', 0)")
        db.execute("INSERT INTO station_group_members VALUES ('s', 'missing', 'B', 1)")
        with self.assertRaises(ValueError):
            validate_stations(db, "1.5")


if __name__ == "__main__":
    unittest.main()

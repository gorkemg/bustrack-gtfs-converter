"""Schema 1.3: integer seconds next to the GTFS time text columns.

These tests are meant to stay green before and after apps switch to the new
columns: the legacy text queries must return exactly what they returned on a
schema 1.2 pack, and the new integer queries must agree with them.
"""
import sqlite3
import unittest

from scripts import convert

# Unpadded and >24 h values on purpose: the pack must cope even if a feed
# slips past normalization.
STOP_TIMES = [
    ("T1", "05:30:00", "05:31:00", "S1", 1),
    ("T1", "05:40:00", "05:40:00", "S2", 2),
    ("T2", "10:00:00", "10:00:00", "S1", 1),
    ("T3", "23:50:00", "23:55:00", "S1", 1),
    ("T3", "24:20:00", "24:20:00", "S2", 2),
    ("T4", "25:10:00", "", "S1", 1),
    ("T5", "9:05:00", "9:05:00", "S1", 1),
    ("T6", "104:00:00", "104:00:00", "S3", 1),
    ("T7", None, None, "S3", 2),
]


def build_pack(with_seconds: bool) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE stop_times (trip_id TEXT, arrival_time TEXT, departure_time TEXT, stop_id TEXT, stop_sequence INTEGER)"
    )
    connection.executemany("INSERT INTO stop_times VALUES (?, ?, ?, ?, ?)", STOP_TIMES)
    connection.execute("CREATE TABLE trips (trip_id TEXT, route_id TEXT, service_id TEXT, trip_headsign TEXT)")
    connection.executemany(
        "INSERT INTO trips VALUES (?, 'R1', 'S', 'Downtown')", [(row[0],) for row in STOP_TIMES]
    )
    if with_seconds:
        convert.add_time_seconds_columns(connection)
    return connection


def by_name(connection: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    cursor = connection.execute(sql, params)
    names = [description[0] for description in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


# Queries copied from today's clients. They read columns by name and compare
# times as text; adding columns must not change their result.
LEGACY_QUERIES = {
    # iOS 1.4 GTFSManager.m (FMDB stringForColumn:)
    "ios_upcoming": (
        "SELECT * FROM stop_times WHERE stop_times.trip_id IN ('T1','T2','T3','T5') "
        "AND stop_times.arrival_time > ? AND stop_times.arrival_time <= ? "
        "ORDER BY stop_times.trip_id, stop_times.arrival_time ASC",
        ("05:00:00", "12:00:00"),
    ),
    # iOS 1.4 GTFSManager.m: SELECT * over a join
    "ios_join": (
        "SELECT * FROM trips INNER JOIN stop_times ON trips.trip_id = stop_times.trip_id "
        "WHERE stop_times.stop_id = ? ORDER BY stop_times.trip_id",
        ("S1",),
    ),
    # backend internal/staticdata/stopboard.go previous-day rows
    "backend_previous_day": (
        "SELECT trip_id, departure_time, arrival_time FROM stop_times st "
        "WHERE (st.departure_time >= '24:00:00' OR (COALESCE(st.departure_time, '') = '' "
        "AND st.arrival_time >= '24:00:00')) ORDER BY st.departure_time, st.stop_sequence, st.trip_id",
        (),
    ),
    # duo GTFSTripsFetcher (GRDB, st.*)
    "duo_trip": ("SELECT st.* FROM stop_times st WHERE st.trip_id = ? ORDER BY st.stop_sequence", ("T3",)),
}
LEGACY_COLUMNS = {"trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "route_id", "service_id", "trip_headsign"}


class TimeSecondsTests(unittest.TestCase):
    def test_parser(self):
        self.assertEqual(convert.gtfs_time_seconds("05:30:00"), 19800)
        self.assertEqual(convert.gtfs_time_seconds("5:30:00"), 19800)
        self.assertEqual(convert.gtfs_time_seconds("25:10:00"), 90600)
        self.assertEqual(convert.gtfs_time_seconds("104:00:00"), 374400)
        self.assertEqual(convert.gtfs_time_seconds(" 4:15:00"), 15300)
        for invalid in (None, "", "4:5:00", "abc", "10:61:00"):
            self.assertIsNone(convert.gtfs_time_seconds(invalid), invalid)

    def test_columns_match_the_parser_row_by_row(self):
        connection = build_pack(with_seconds=True)
        rows = connection.execute(
            "SELECT arrival_time, arrival_secs, departure_time, departure_secs FROM stop_times"
        ).fetchall()
        for arrival, arrival_secs, departure, departure_secs in rows:
            self.assertEqual(arrival_secs, convert.gtfs_time_seconds(arrival), arrival)
            self.assertEqual(departure_secs, convert.gtfs_time_seconds(departure), departure)
        convert.check_time_seconds_columns(connection)

    def test_index_and_idempotence(self):
        connection = build_pack(with_seconds=True)
        self.assertEqual(convert.add_time_seconds_columns(connection), 2)
        indexes = {row[1] for row in connection.execute("PRAGMA index_list('stop_times')")}
        self.assertIn("idx_stop_times_stop_id_departure_secs", indexes)

    def test_check_passes_on_schema_1_2_and_catches_drift(self):
        convert.check_time_seconds_columns(build_pack(with_seconds=False))
        connection = build_pack(with_seconds=True)
        connection.execute("UPDATE stop_times SET departure_secs = departure_secs + 60 WHERE trip_id = 'T2'")
        with self.assertRaises(ValueError):
            convert.check_time_seconds_columns(connection)

    def test_legacy_queries_return_the_same_rows(self):
        old, new = build_pack(with_seconds=False), build_pack(with_seconds=True)
        for name, (sql, params) in LEGACY_QUERIES.items():
            with self.subTest(name):
                old_rows = by_name(old, sql, params)
                new_rows = [
                    {key: value for key, value in row.items() if key in LEGACY_COLUMNS}
                    for row in by_name(new, sql, params)
                ]
                self.assertEqual(new_rows, old_rows)
                self.assertTrue(old_rows, "query must return rows to prove anything")

    def test_new_columns_do_not_shadow_legacy_names(self):
        new_columns = {seconds for _, seconds in convert.TIME_SECONDS_COLUMNS}
        self.assertFalse(new_columns & LEGACY_COLUMNS)

    def test_integer_order_is_the_correct_service_day_order(self):
        connection = build_pack(with_seconds=True)
        by_secs = [row[0] for row in connection.execute(
            "SELECT departure_time FROM stop_times WHERE stop_id = 'S1' AND departure_secs IS NOT NULL ORDER BY departure_secs"
        )]
        self.assertEqual(by_secs, ["05:31:00", "9:05:00", "10:00:00", "23:55:00"])
        previous_day = [row[0] for row in connection.execute(
            "SELECT trip_id FROM stop_times WHERE COALESCE(departure_secs, arrival_secs) >= 86400 ORDER BY trip_id"
        )]
        # Text comparison would also pick "5:30:00" and "9:05:00"; integers do not.
        self.assertEqual(previous_day, ["T3", "T4", "T6"])


if __name__ == "__main__":
    unittest.main()

import sqlite3
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

from scripts import feed_activation as fa

DEC = fa.FeedWindow(date(2026, 12, 6), date(2027, 4, 10), "America/Denver")
AUG = fa.FeedWindow(date(2026, 8, 16), date(2026, 12, 5), "America/Denver")


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


class DecideTests(unittest.TestCase):
    def test_future_feed_is_staged_while_current_covers_today(self):
        self.assertEqual(fa.decide(DEC, AUG, utc(2026, 11, 25, 14))[0], "stage")

    def test_feed_in_service_is_published(self):
        self.assertEqual(fa.decide(AUG, None, utc(2026, 11, 25, 14)), ("publish", "new_feed_in_service"))

    def test_future_feed_is_published_when_nothing_to_protect(self):
        self.assertEqual(fa.decide(DEC, None, utc(2026, 11, 25))[1], "no_current_feed")
        expired = fa.FeedWindow(date(2026, 8, 16), date(2026, 11, 20), "America/Denver")
        self.assertEqual(fa.decide(DEC, expired, utc(2026, 11, 25))[1], "current_feed_not_in_service")

    def test_service_day_uses_agency_time_zone(self):
        # 2026-12-06 05:30 UTC is still 2026-12-05 22:30 in Denver: stage, not publish.
        self.assertEqual(fa.decide(DEC, AUG, utc(2026, 12, 6, 5, 30))[0], "stage")
        self.assertEqual(fa.decide(DEC, AUG, utc(2026, 12, 6, 7, 30))[0], "publish")

    def test_unknown_time_zone_falls_back_to_utc(self):
        odd = fa.FeedWindow(date(2026, 12, 6), date(2027, 1, 1), "Mars/Olympus")
        self.assertEqual(fa.service_day(utc(2026, 12, 6, 1), odd.timezone), date(2026, 12, 6))

    def test_is_due_on_first_service_day(self):
        self.assertFalse(fa.is_due(DEC, utc(2026, 12, 6, 6, 59)))
        self.assertTrue(fa.is_due(DEC, utc(2026, 12, 6, 7, 0)))

    def test_parse_gtfs_date_rejects_garbage(self):
        with self.assertRaises(ValueError):
            fa.parse_gtfs_date("2026-12-06")


class ReadFeedWindowTests(unittest.TestCase):
    def test_reads_app_metadata_and_agency_time_zone(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "uta.sqlite"
            connection = sqlite3.connect(db)
            connection.execute("CREATE TABLE app_metadata (key TEXT, value TEXT)")
            connection.executemany("INSERT INTO app_metadata VALUES (?, ?)",
                                   [("feed_start_date", "20261206"), ("feed_end_date", "20270410")])
            connection.execute("CREATE TABLE agency (agency_id TEXT, agency_timezone TEXT)")
            connection.execute("INSERT INTO agency VALUES ('1', 'America/Denver')")
            connection.commit()
            connection.close()
            archive = Path(tmp) / "uta.sqlite.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.write(db, "uta.sqlite")
            self.assertEqual(fa.read_feed_window(archive), DEC)


if __name__ == "__main__":
    unittest.main()

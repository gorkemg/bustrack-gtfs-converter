"""Mirrors (`fallback_urls`) and time zone aliases, both introduced for Madison Metro."""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from scripts import convert, feed_activation

PRIMARY = "https://agency.test/feed.zip"
MIRROR = "https://mirror.test/feed.zip"
FILES = {
    "agency.txt": "agency_id,agency_name,agency_url,agency_timezone\nM,Metro,https://m.test,US/Central\n",
    "stops.txt": "stop_id,stop_name,stop_lat,stop_lon,stop_timezone\n1,A,43.07,-89.40,US/Central\n2,B,43.08,-89.40,\n",
    "routes.txt": "route_id,route_short_name,route_type\nR1,A,3\n",
    "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                    "S1,1,1,1,1,1,0,0,20261206,20270306\n",
    "fare_attributes.txt": "fare_id,price,currency_type,payment_method,transfers\nF1,2.00,USD,0,\n",
    "trips.txt": "route_id,service_id,trip_id,trip_headsign,shape_id\nR1,S1,T1,East,SH1\n",
    "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
                      "T1,08:00:00,08:00:00,1,1\nT1,08:05:00,08:05:00,2,2\n",
}


class FeedMirrorTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "madison.sqlite"
        self.status = self.root / "status"
        self.requested: list[str] = []

    def run_converter(self, *extra: str, down: set[str], published: dict | None = None,
                      config: dict | None = None) -> int:
        def download(url: str, target: Path) -> None:
            self.requested.append(url)
            if url in down:
                raise ValueError(f"{url} is down")
            target.mkdir(parents=True, exist_ok=True)
            for name, text in FILES.items():
                (target / name).write_text(text, encoding="utf-8")
            (target / "terms_of_use.txt").write_bytes(b"The \x93Data\x94, as is\nno table")

        entry = {"id": "madison", "url": PRIMARY, "fallback_urls": [MIRROR]} if config is None else config
        with patch.object(convert, "load_agencies_config", return_value=[entry]), \
                patch.object(convert, "resolve_input_path", return_value=self.root / "madison"), \
                patch.object(convert, "needs_update", side_effect=URLError("down")), \
                patch.object(convert, "fetch_release_source_metadata_from_github", return_value=published), \
                patch.object(convert, "download_and_extract_zip", side_effect=download), \
                patch("sys.argv", ["convert.py", "--agency", "madison", "--output", str(self.output),
                                   "--status-file", str(self.status), *extra]), \
                redirect_stdout(io.StringIO()):
            return convert.main()

    def test_published_release_stays_when_the_server_is_down(self) -> None:
        self.assertEqual(self.run_converter(down={PRIMARY}, published={"source_etag": "x"}), 0)
        self.assertEqual(self.status.read_text(encoding="utf-8"), "unchanged\n")
        self.assertEqual(self.requested, [PRIMARY])
        self.assertFalse(self.output.exists())

    def test_first_release_and_forced_builds_use_the_mirror(self) -> None:
        for extra, published in (((), None), (("--force-update",), {"source_etag": "x"})):
            with self.subTest(extra=extra):
                self.requested.clear()
                self.assertEqual(self.run_converter(*extra, down={PRIMARY}, published=published), 0)
                self.assertEqual(self.requested, [PRIMARY, MIRROR])
                self.assertEqual(self.status.read_text(encoding="utf-8"), "generated\n")
                notes = self.output.with_suffix(".release-notes.md").read_text(encoding="utf-8")
                self.assertEqual(convert.parse_release_metadata_from_body(notes),
                                 {"source_last_modified": "", "source_etag": ""})

    def test_fails_when_every_source_is_down_or_no_mirror_is_configured(self) -> None:
        self.assertEqual(self.run_converter(down={PRIMARY, MIRROR}), 1)
        self.assertEqual(self.run_converter(down={PRIMARY}, published={"source_etag": "x"},
                                            config={"id": "madison", "url": PRIMARY}), 1)
        self.assertFalse(self.status.exists())

    def test_an_unknown_release_state_counts_as_published(self) -> None:
        with patch.object(convert, "fetch_release_source_metadata_from_github", side_effect=URLError("api down")):
            self.assertTrue(convert.has_published_release("madison"))

    def test_mirrors_must_be_https(self) -> None:
        for bad in ("https://x.test/a.zip", ["http://x.test/a.zip"], [1]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                convert.parse_fallback_urls({"fallback_urls": bad})

    def test_madison_feed_quirks_are_handled_in_both_outputs(self) -> None:
        self.assertEqual(self.run_converter(down=set()), 0)
        connection = sqlite3.connect(self.output)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("SELECT agency_timezone FROM agency").fetchall(), [("America/Chicago",)])
        self.assertEqual(connection.execute("SELECT stop_timezone FROM stops ORDER BY stop_id").fetchall(),
                         [("America/Chicago",), (None,)])
        self.assertEqual(connection.execute("SELECT currency_type FROM fare_attributes").fetchall(), [("USD",)])
        with zipfile.ZipFile(self.output.with_suffix(".gtfs.zip")) as archive:
            self.assertNotIn("terms_of_use.txt", archive.namelist())
            self.assertIn("America/Chicago", archive.read("agency.txt").decode("utf-8"))
            self.assertNotIn("US/Central", archive.read("stops.txt").decode("utf-8"))
        self.assertEqual(feed_activation.read_feed_window(self.output.with_suffix(".sqlite.zip")).timezone,
                         "America/Chicago")
        self.assertEqual(convert.normalize_gtfs_timezone("America/Denver"), "America/Denver")

    def test_madison_is_configured_with_a_mirror(self) -> None:
        agencies = json.loads(convert.get_agencies_config_path().read_text(encoding="utf-8"))
        madison = convert.resolve_agency_config(agencies, "madison")
        self.assertEqual(len(convert.parse_fallback_urls(madison)), 1)


if __name__ == "__main__":
    unittest.main()

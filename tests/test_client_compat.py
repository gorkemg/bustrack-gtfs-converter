"""Backward-compatibility checker (scripts/client_compat.py)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts import client_compat as cc

BASE_SCHEMA = """
CREATE TABLE app_metadata (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE stops (stop_id TEXT PRIMARY KEY, stop_name TEXT, stop_lat REAL, stop_lon REAL);
CREATE TABLE stop_times (trip_id TEXT, stop_id TEXT, arrival_time TEXT, departure_time TEXT, stop_sequence INTEGER);
"""

CONTRACT = {
    "client": "ios-test",
    "ref": "test",
    "schema_check": {"accepted_majors": ["1"]},
    "statements": [
        {"source": "A.m:1", "sql": "SELECT * FROM stops WHERE stop_id = ?"},
        {"source": "A.m:2", "sql": "SELECT stop_id, departure_time FROM stop_times WHERE departure_time >= '1' ORDER BY departure_time"},
        {"source": "A.m:3", "sql": "SELECT * FROM table_that_never_existed"},
    ],
}


class ExtractTests(unittest.TestCase):
    def sql(self, source: str) -> list[str]:
        return [sql for _, sql in cc.extract_sql(source)]

    def test_objc_format_string_and_adjacent_literals(self):
        source = 'NSString *q = [NSString stringWithFormat:@"SELECT * FROM stop_times "\n  @"WHERE stop_id = \'%@\' AND arrival_time >= \'%@\'", a, b];'
        self.assertEqual(self.sql(source), ["SELECT * FROM stop_times WHERE stop_id = '1' AND arrival_time >= '1'"])

    def test_swift_multiline_with_interpolation(self):
        source = 'let sql = """\n    SELECT stop_id FROM stops\n    WHERE stop_id IN (\\(ids.joined()))\n    """'
        self.assertEqual(self.sql(source), ["SELECT stop_id FROM stops WHERE stop_id IN (1)"])

    def test_kotlin_template_and_java_concatenation(self):
        kotlin = 'val q = "SELECT route_id FROM routes WHERE route_id = \'$routeId\'"'
        self.assertEqual(self.sql(kotlin), ["SELECT route_id FROM routes WHERE route_id = '1'"])
        java = 'String q = "SELECT * FROM trips WHERE trip_id = " + tripId + " LIMIT 1";'
        self.assertEqual(self.sql(java), ["SELECT * FROM trips WHERE trip_id = 1 LIMIT 1"])

    def test_non_sql_literals_and_comments_are_ignored(self):
        source = 'let a = "Select a stop from the list"\n// let b = "SELECT * FROM stops"\n'
        self.assertEqual(self.sql(source), [])


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def pack(self, name: str, version: str = "1.3", schema: str = BASE_SCHEMA, time: str = "05:30:00") -> Path:
        path = Path(self.tmp.name) / f"{name}.sqlite"
        with sqlite3.connect(path) as db:
            db.executescript(schema)
            db.execute("INSERT INTO app_metadata VALUES ('schema_version', ?)", (version,))
            db.execute("INSERT INTO stops VALUES ('1', 'A', 42.0, -72.0)")
            db.executemany("INSERT INTO stop_times VALUES ('t', '1', ?, ?, ?)", [(time, time, i) for i in range(50)])
        return path

    def run_check(self, candidate: Path, **kwargs) -> dict:
        return cc.check(self.pack("baseline"), candidate, [CONTRACT], **kwargs)

    def test_additive_minor_bump_passes(self):
        schema = BASE_SCHEMA + "CREATE TABLE stop_lines (stop_id TEXT, route_id TEXT);"
        report = self.run_check(self.pack("candidate", "1.4", schema))
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["warnings"], [])
        self.assertTrue(any("tables added: stop_lines" in line for line in report["info"]))
        self.assertTrue(any("2 statements replayed, 1 unresolved" in line for line in report["info"]))

    def test_major_bump_is_rejected(self):
        report = self.run_check(self.pack("candidate", "2.0"))
        self.assertTrue(any("rejects schema_version '2.0'" in error for error in report["errors"]))

    def test_removed_column_breaks_statements(self):
        schema = BASE_SCHEMA.replace("departure_time TEXT, ", "")
        report = self.run_check(self._without_departure(schema))
        self.assertTrue(any("column stop_times.departure_time removed" in error for error in report["errors"]))
        self.assertTrue(any("A.m:2" in error for error in report["errors"]))

    def _without_departure(self, schema: str) -> Path:
        path = Path(self.tmp.name) / "no-departure.sqlite"
        with sqlite3.connect(path) as db:
            db.executescript(schema)
            db.execute("INSERT INTO app_metadata VALUES ('schema_version', '1.4')")
        return path

    def test_type_change_is_an_error(self):
        schema = BASE_SCHEMA.replace("stop_lat REAL", "stop_lat TEXT")
        report = self.run_check(self.pack("candidate", "1.4", schema))
        self.assertTrue(any("stops.stop_lat type REAL -> TEXT" in error for error in report["errors"]))

    def test_time_format_drift_is_a_warning(self):
        report = self.run_check(self.pack("candidate", "1.4", time="5:30:00"))
        self.assertEqual(report["errors"], [])
        self.assertTrue(any("format drift stop_times.departure_time" in warning for warning in report["warnings"]))

    def test_cli_exit_codes(self):
        contracts = Path(self.tmp.name) / "contracts"
        contracts.mkdir()
        (contracts / "ios-test.json").write_text(json.dumps(CONTRACT), encoding="utf-8")
        baseline = self.pack("baseline")
        ok = cc.main(["check", str(baseline), str(self.pack("ok", "1.4")), "--contracts", str(contracts)])
        drift = self.pack("drift", "1.4", time="5:30:00")
        warn = cc.main(["check", str(baseline), str(drift), "--contracts", str(contracts)])
        strict = cc.main(["check", str(baseline), str(drift), "--contracts", str(contracts), "--strict"])
        self.assertEqual((ok, warn, strict), (0, 0, 1))

    def test_release_zip_is_accepted(self):
        import zipfile
        pack = self.pack("zipped", "1.4")
        archive = Path(self.tmp.name) / "zipped.sqlite.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.write(pack, "pvta.sqlite")
        opened = cc.open_pack(archive, Path(self.tmp.name) / "unzip")
        self.assertEqual(opened.name, "pvta.sqlite")
        self.assertEqual(cc.open_pack(pack, Path(self.tmp.name) / "unused"), pack)


class ContractLocationTests(unittest.TestCase):
    def test_contracts_are_never_stored_in_this_public_repository(self):
        self.assertFalse((cc.REPO_ROOT / "tests" / "client_contracts").exists())
        self.assertFalse(cc.CONTRACTS_DIR.resolve().is_relative_to(cc.REPO_ROOT.resolve()))

    def test_missing_contracts_directory_is_a_clear_error(self):
        with tempfile.TemporaryDirectory() as empty, self.assertRaises(SystemExit) as raised:
            cc.load_contracts(Path(empty))
        self.assertIn("bustrack-ops", str(raised.exception))


if __name__ == "__main__":
    unittest.main()

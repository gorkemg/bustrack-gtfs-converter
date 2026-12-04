import io
import json
import math
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from scripts import streets_pack as sp

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 4, 5, 40, tzinfo=timezone.utc)
AMHERST = (42.3757, -72.5197)
NORTHAMPTON = (42.3188, -72.6312)


def rings(poly: str) -> list[tuple[float, float, float, float]]:
    """(west, south, east, north) of every rectangle in a stop_buffer_poly text."""
    out, points = [], []
    for line in poly.splitlines()[1:]:
        parts = line.split()
        if len(parts) == 2:
            points.append((float(parts[0]), float(parts[1])))
        elif line == "END" and points:
            lons, lats = [p[0] for p in points], [p[1] for p in points]
            out.append((min(lons), min(lats), max(lons), max(lats)))
            points = []
    return out


def inside(poly: str, lat: float, lon: float) -> bool:
    return any(w <= lon <= e and s <= lat <= n for w, s, e, n in rings(poly))


def offset(point: tuple[float, float], north_m: float, east_m: float) -> tuple[float, float]:
    lat, lon = point
    return lat + north_m / 111_320.0, lon + east_m / (111_320.0 * math.cos(math.radians(lat)))


def gtfs(rows: list[str]) -> Path:
    path = Path(tempfile.mkdtemp()) / "feed.gtfs.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("stops.txt", "\n".join(["stop_id,stop_name,stop_lat,stop_lon,location_type", *rows]) + "\n")
    return path


class StreetsPackTests(unittest.TestCase):
    def test_buffer_covers_every_stop_and_its_walk_radius_only(self) -> None:
        poly = sp.stop_buffer_poly([AMHERST, NORTHAMPTON])
        self.assertTrue(poly.startswith("stopbuffer\n1\n") and poly.endswith("END\nEND\n"))
        for stop in (AMHERST, NORTHAMPTON):
            self.assertTrue(inside(poly, *stop))
            for north, east in ((1400, 0), (0, -1400), (-990, 990)):
                self.assertTrue(inside(poly, *offset(stop, north, east)), (stop, north, east))
            self.assertFalse(inside(poly, *offset(stop, 2100, 0)))
        midway = ((AMHERST[0] + NORTHAMPTON[0]) / 2, (AMHERST[1] + NORTHAMPTON[1]) / 2)
        self.assertFalse(inside(poly, *midway))

    def test_buffer_merges_row_runs(self) -> None:
        cells, _, _ = sp.buffer_cells([AMHERST])
        poly_rings = rings(sp.stop_buffer_poly([AMHERST]))
        rows = {row for row, _ in cells}
        self.assertEqual(len(poly_rings), len(rows))  # one convex blob: one rectangle per row

    def test_reads_stops_and_skips_rows_without_coordinates(self) -> None:
        path = gtfs(["A,Alpha,42.38,-72.52,0", "S,Station,42.39,-72.53,1", "X,Broken,,,0", "Z,Null,0,0,0"])
        self.assertEqual(sp.read_stops(path), [(42.38, -72.52), (42.39, -72.53)])
        with self.assertRaises(ValueError):
            sp.read_stops(gtfs(["X,Broken,,,0"]))

    def test_config_imports_streets_only(self) -> None:
        config = sp.streets_config()
        self.assertIn('osm: "streets.osm.pbf"', config)
        self.assertIn("street_routing: true", config)
        self.assertIn("geocoding: false", config)
        self.assertNotIn("timetable", config)

    def test_describe_names_the_pack_by_content_and_credits_osm(self) -> None:
        pack = Path(tempfile.mkdtemp()) / "pvta.tar.xz"
        pack.write_bytes(b"streets")
        manifest, name = sp.describe("pvta", pack, "https://github.com/o/r/releases/download/pvta-prerelease/",
                                     "2.11.4", 23_000_000, "2026-12-01T10:00:00Z", NOW)
        digest = sp.sha256_of(pack)
        self.assertEqual(name, f"pvta-streets-20261204-{digest[:8]}.tar.xz")
        self.assertRegex(name, sp.pack_pattern("pvta"))
        self.assertEqual(manifest["format"], "osr@motis-2.11.4")
        self.assertEqual(manifest["license"], "ODbL-1.0")
        self.assertEqual(manifest["attribution"], "© OpenStreetMap contributors")
        self.assertEqual(manifest["asset"], {
            "name": name, "url": f"https://github.com/o/r/releases/download/pvta-prerelease/{name}",
            "sha256": digest, "size": 7})
        self.assertEqual((manifest["unpacked_size"], manifest["osm_timestamp"]), (23_000_000, "2026-12-01T10:00:00Z"))
        self.assertEqual(manifest["generated_at"], "2026-12-04T05:40:00Z")

    def test_prune_drops_only_older_packs_of_the_agency(self) -> None:
        keep = "uta-streets-20261204-abcdef12.tar.xz"
        names = [keep, "uta-streets-20261127-12345678.tar.xz", "pvta-streets-20261127-12345678.tar.xz",
                 "uta-20261206-38c5678a.gtfs.zip", "feeds.json", "streets.json", "uta.sqlite.zip"]
        self.assertEqual(sp.stale("uta", names, keep), ["uta-streets-20261127-12345678.tar.xz"])

    def test_cli_describe_and_prune_round_trip(self) -> None:
        work = Path(tempfile.mkdtemp())
        pack = work / "uta.tar.xz"
        pack.write_bytes(b"pack")
        out = work / "out"
        stdout = io.StringIO()
        from contextlib import redirect_stdout
        with redirect_stdout(stdout):
            sp.main(["describe", "--agency", "uta", "--pack", str(pack), "--base-url", "https://x.test/uta",
                     "--motis-version", "2.11.4", "--unpacked-size", "5", "--out-dir", str(out)])
        name = stdout.getvalue().strip().removeprefix("asset=")
        self.assertTrue((out / name).is_file())
        manifest = json.loads((out / "streets.json").read_text(encoding="utf-8"))
        self.assertNotIn("osm_timestamp", manifest)
        (work / "names").write_text(f"{name}\nuta-streets-20200101-00000000.tar.xz\n", encoding="utf-8")
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            sp.main(["prune", "--manifest", str(out / "streets.json"), "--assets", str(work / "names")])
        self.assertEqual(stdout.getvalue().split(), ["uta-streets-20200101-00000000.tar.xz"])

    def test_workflow_publishes_street_packs_after_the_server_dataset(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "motis-data.yml").read_text(encoding="utf-8")
        self.assertLess(workflow.index("name: Publish Beta Prerelease"), workflow.index("name: Build Street Packs"))
        self.assertLess(workflow.index("name: Build Street Packs"), workflow.index("name: Publish Street Packs"))
        self.assertIn('scripts/publish_streets.sh "${agency}${suffix}" "$agency"', workflow)
        self.assertIn("--format ustar", workflow)
        self.assertIn("for manifest in streets.json places.json", workflow)  # first run builds even when feeds are unchanged


if __name__ == "__main__":
    unittest.main()

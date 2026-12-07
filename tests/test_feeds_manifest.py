import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from scripts import feeds_manifest as fm

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://github.com/gorkemg/bustrack-gtfs-converter/releases/download/uta"
NOW = datetime(2026, 12, 3, 5, 12, tzinfo=timezone.utc)


def feed(feed_id: str, valid_from: str = "2026-08-16") -> dict:
    return {
        "id": feed_id,
        "valid_from": valid_from,
        "valid_to": "2026-12-05",
        "feed_version": "",
        "assets": {kind: {"name": f"{feed_id}.{kind}.zip", "url": f"{BASE}/{feed_id}.{kind}.zip", "sha256": "0" * 64,
                          "size": 1} for kind in fm.ASSET_KINDS},
    }


AUG = feed("uta-20260816-595a1659")
DEC = feed("uta-20261206-38c5678a", "2026-12-06")
APR = feed("uta-20270411-0badf00d", "2027-04-11")


def channels(manifest: dict) -> dict[str, str]:
    return {entry["channel"]: entry["id"] for entry in manifest["feeds"]}


def build_feed(tmp: Path, start: str, end: str, gtfs_text: str = "v1") -> tuple[Path, Path]:
    db = tmp / "uta.sqlite"
    db.unlink(missing_ok=True)
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE app_metadata (key TEXT, value TEXT)")
    connection.executemany("INSERT INTO app_metadata VALUES (?, ?)",
                           [("feed_start_date", start), ("feed_end_date", end), ("schema_version", "1.2")])
    connection.execute("CREATE TABLE agency (agency_id TEXT, agency_timezone TEXT)")
    connection.execute("INSERT INTO agency VALUES ('1', 'America/Denver')")
    connection.commit()
    connection.close()
    sqlite_zip = tmp / "uta.sqlite.zip"
    with zipfile.ZipFile(sqlite_zip, "w") as archive:
        archive.write(db, "uta.sqlite")
    gtfs_zip = tmp / "uta.gtfs.zip"
    with zipfile.ZipFile(gtfs_zip, "w") as archive:
        archive.writestr("feed_info.txt", f"feed_publisher_name,feed_version\nUTA,{gtfs_text}\n")
        archive.writestr("stops.txt", "stop_id\n1\n")
    return sqlite_zip, gtfs_zip


def add_variant(sqlite_zip: Path, gtfs_zip: Path, name: str = "rail", requires: str = "rail") -> tuple[Path, Path]:
    """Copy a built feed as `{agency}.{name}.*.zip` with app_metadata.variant_requires and one extra stop."""
    tmp = sqlite_zip.parent
    stem = sqlite_zip.name.removesuffix(".sqlite.zip")
    db = tmp / f"{stem}.{name}.sqlite"
    with zipfile.ZipFile(sqlite_zip) as archive:
        db.write_bytes(archive.read(f"{stem}.sqlite"))
    connection = sqlite3.connect(db)
    connection.execute("INSERT INTO app_metadata VALUES ('variant_requires', ?)", (requires,))
    connection.commit()
    connection.close()
    variant_sqlite = tmp / f"{stem}.{name}.sqlite.zip"
    with zipfile.ZipFile(variant_sqlite, "w") as archive:
        archive.write(db, f"{stem}.{name}.sqlite")
    variant_gtfs = tmp / f"{stem}.{name}.gtfs.zip"
    with zipfile.ZipFile(gtfs_zip) as source, zipfile.ZipFile(variant_gtfs, "w") as archive:
        for item in source.namelist():
            archive.writestr(item, source.read(item))
        archive.writestr("routes.txt", "route_id,route_type\namtrak-90,2\n")
    return variant_sqlite, variant_gtfs


class VariantTests(unittest.TestCase):
    def test_variant_is_listed_next_to_primary_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_zip, gtfs_zip = build_feed(Path(tmp), "20261206", "20270410")
            self.assertEqual(fm.find_variants(sqlite_zip, gtfs_zip), [])
            add_variant(sqlite_zip, gtfs_zip)
            variants = fm.find_variants(sqlite_zip, gtfs_zip)
            self.assertEqual([requires for requires, _, _ in variants], [["rail"]])
            entry, uploads = fm.describe("uta", sqlite_zip, gtfs_zip, BASE, variants)
            plain, _ = fm.describe("uta", sqlite_zip, gtfs_zip, BASE)
        self.assertEqual(entry["id"], plain["id"])  # the feed id stays the primary GTFS digest
        self.assertEqual(entry["assets"], plain["assets"])
        self.assertNotIn("variants", plain)
        variant = entry["variants"][0]
        self.assertEqual(variant["requires"], ["rail"])
        self.assertEqual(variant["assets"]["sqlite"]["schema_version"], "1.2")
        self.assertNotEqual(variant["assets"]["sqlite"]["sha256"], entry["assets"]["sqlite"]["sha256"])
        self.assertEqual(len(uploads), 4)
        for asset in (*entry["assets"].values(), *variant["assets"].values()):
            self.assertRegex(asset["name"], fm.asset_pattern("uta"))

    def test_variant_without_capabilities_or_gtfs_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_zip, gtfs_zip = build_feed(Path(tmp), "20261206", "20270410")
            _, variant_gtfs = add_variant(sqlite_zip, gtfs_zip, requires="")
            with self.assertRaises(ValueError):
                fm.find_variants(sqlite_zip, gtfs_zip)
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_zip, gtfs_zip = build_feed(Path(tmp), "20261206", "20270410")
            _, variant_gtfs = add_variant(sqlite_zip, gtfs_zip)
            variant_gtfs.unlink()
            with self.assertRaises(ValueError):
                fm.find_variants(sqlite_zip, gtfs_zip)

    def test_prune_keeps_variant_assets(self):
        variant_feed = {**DEC, "variants": [{"requires": ["rail"], "assets": {
            "sqlite": {"name": "uta-20261206-aaaaaaaa.sqlite.zip"}, "gtfs": {"name": "uta-20261206-bbbbbbbb.gtfs.zip"}}}]}
        manifest = fm.apply(fm.empty_manifest("uta", "America/Denver"), variant_feed, "current", NOW)
        names = ["uta-20261206-aaaaaaaa.sqlite.zip", "uta-20261206-bbbbbbbb.gtfs.zip", "uta-20261206-cccccccc.sqlite.zip",
                 f"{DEC['id']}.sqlite.zip", f"{DEC['id']}.gtfs.zip"]
        self.assertEqual(fm.prune(manifest, names), ["uta-20261206-cccccccc.sqlite.zip"])
        promoted = fm.apply(manifest, APR, "current", NOW)
        self.assertEqual(promoted["feeds"][0]["variants"], variant_feed["variants"])  # previous keeps its variant


class ApplyTests(unittest.TestCase):
    def test_first_publish_starts_the_manifest(self):
        manifest = fm.apply(fm.empty_manifest("uta", "America/Denver"), AUG, "current", NOW)
        self.assertEqual(channels(manifest), {"current": AUG["id"]})
        self.assertEqual(manifest["generated_at"], "2026-12-03T05:12:00Z")
        self.assertEqual(manifest["schema_version"], 1)

    def test_staging_adds_next_and_replaces_an_older_next(self):
        manifest = fm.apply(fm.empty_manifest("uta", "America/Denver"), AUG, "current", NOW)
        manifest = fm.apply(manifest, APR, "next", NOW)
        manifest = fm.apply(manifest, DEC, "next", NOW)
        self.assertEqual(channels(manifest), {"current": AUG["id"], "next": DEC["id"]})
        self.assertEqual([entry["channel"] for entry in manifest["feeds"]], ["current", "next"])

    def test_promotion_moves_next_to_current_and_current_to_previous(self):
        manifest = fm.apply(fm.apply(fm.empty_manifest("uta", "America/Denver"), AUG, "current", NOW), DEC, "next", NOW)
        manifest = fm.apply(manifest, DEC, "current", NOW)
        self.assertEqual(channels(manifest), {"previous": AUG["id"], "current": DEC["id"]})

    def test_publishing_a_new_current_drops_a_staged_next(self):
        manifest = fm.apply(fm.apply(fm.empty_manifest("uta", "America/Denver"), AUG, "current", NOW), APR, "next", NOW)
        manifest = fm.apply(manifest, DEC, "current", NOW)
        self.assertEqual(channels(manifest), {"previous": AUG["id"], "current": DEC["id"]})

    def test_republishing_the_same_feed_keeps_previous(self):
        manifest = fm.apply(fm.apply(fm.empty_manifest("uta", "America/Denver"), AUG, "current", NOW), DEC, "current", NOW)
        rebuilt = {**DEC, "assets": {**DEC["assets"], "sqlite": {**DEC["assets"]["sqlite"], "name": "rebuilt"}}}
        manifest = fm.apply(manifest, rebuilt, "current", NOW)
        self.assertEqual(channels(manifest), {"previous": AUG["id"], "current": DEC["id"]})
        self.assertEqual(manifest["feeds"][1]["assets"]["sqlite"]["name"], "rebuilt")

    def test_staging_the_current_feed_is_ignored(self):
        manifest = fm.apply(fm.empty_manifest("uta", "America/Denver"), AUG, "current", NOW)
        self.assertEqual(channels(fm.apply(manifest, AUG, "next", NOW)), {"current": AUG["id"]})

    def test_rollback_restores_previous_and_keeps_next(self):
        manifest = fm.apply(fm.apply(fm.empty_manifest("uta", "America/Denver"), AUG, "current", NOW), DEC, "current", NOW)
        manifest = fm.apply(manifest, APR, "next", NOW)
        self.assertEqual(channels(fm.rollback(manifest, NOW)), {"current": AUG["id"], "next": APR["id"]})
        with self.assertRaises(ValueError):
            fm.rollback(fm.apply(fm.empty_manifest("uta", "America/Denver"), AUG, "current", NOW), NOW)

    def test_prune_only_touches_unlisted_content_addressed_assets(self):
        manifest = fm.apply(fm.apply(fm.empty_manifest("uta", "America/Denver"), AUG, "current", NOW), DEC, "current", NOW)
        manifest = fm.apply(manifest, APR, "current", NOW)  # AUG drops out
        release = ["uta.sqlite.zip", "uta.gtfs.zip", "feeds.json", "uta-previous.sqlite.zip", "pvta-20260816-595a1659.gtfs.zip",
                   f"{AUG['id']}.sqlite.zip", f"{AUG['id']}.gtfs.zip", f"{DEC['id']}.gtfs.zip", f"{APR['id']}.gtfs.zip"]
        self.assertEqual(fm.prune(manifest, release), [f"{AUG['id']}.gtfs.zip", f"{AUG['id']}.sqlite.zip"])


class DescribeTests(unittest.TestCase):
    def test_entry_is_content_addressed_and_reads_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_zip, gtfs_zip = build_feed(Path(tmp), "20261206", "20270410", "2026 DEC")
            entry, uploads = fm.describe("uta", sqlite_zip, gtfs_zip, BASE)
            gtfs_sha = fm.sha256_of(gtfs_zip)
            self.assertEqual(entry["id"], f"uta-20261206-{gtfs_sha[:8]}")
            self.assertEqual((entry["valid_from"], entry["valid_to"]), ("2026-12-06", "2027-04-10"))
            self.assertEqual(entry["feed_version"], "2026 DEC")
            self.assertEqual(entry["assets"]["gtfs"]["name"], f"uta-20261206-{gtfs_sha[:8]}.gtfs.zip")
            self.assertEqual(entry["assets"]["gtfs"]["url"], f"{BASE}/uta-20261206-{gtfs_sha[:8]}.gtfs.zip")
            self.assertEqual(entry["assets"]["gtfs"]["size"], gtfs_zip.stat().st_size)
            self.assertEqual(entry["assets"]["sqlite"]["schema_version"], "1.2")
            self.assertTrue(entry["assets"]["sqlite"]["name"].endswith(f"{fm.sha256_of(sqlite_zip)[:8]}.sqlite.zip"))
            self.assertEqual([name for _, name in uploads], [entry["assets"]["sqlite"]["name"], entry["assets"]["gtfs"]["name"]])
            for name in (entry["assets"]["sqlite"]["name"], entry["assets"]["gtfs"]["name"]):
                self.assertRegex(name, fm.asset_pattern("uta"))


class CommandLineTests(unittest.TestCase):
    def run_cli(self, *args: str) -> str:
        return subprocess.run([sys.executable, str(ROOT / "scripts" / "feeds_manifest.py"), *args],
                              check=True, capture_output=True, text=True, cwd=ROOT).stdout

    def test_publish_stage_promote_and_prune_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            aug_dir, dec_dir, out = tmp / "aug", tmp / "dec", tmp / "out"
            aug_dir.mkdir()
            dec_dir.mkdir()
            aug = build_feed(aug_dir, "20260816", "20261205", "aug")
            dec = build_feed(dec_dir, "20261206", "20270410", "dec")

            first = self.run_cli("publish", "--agency", "uta", "--channel", "current", "--sqlite", str(aug[0]),
                                 "--gtfs", str(aug[1]), "--base-url", BASE + "/", "--out-dir", str(out / "1"))
            self.assertIn("feed_id=uta-20260816-", first)
            self.run_cli("publish", "--agency", "uta", "--channel", "next", "--sqlite", str(dec[0]), "--gtfs", str(dec[1]),
                         "--base-url", BASE, "--manifest", str(out / "1" / "feeds.json"), "--out-dir", str(out / "2"))
            self.run_cli("publish", "--agency", "uta", "--channel", "current", "--sqlite", str(dec[0]), "--gtfs", str(dec[1]),
                         "--base-url", BASE, "--manifest", str(out / "2" / "feeds.json"), "--out-dir", str(out / "3"))
            manifest = json.loads((out / "3" / "feeds.json").read_text(encoding="utf-8"))
            self.assertEqual([entry["channel"] for entry in manifest["feeds"]], ["previous", "current"])
            self.assertEqual(manifest["timezone"], "America/Denver")
            self.assertTrue(manifest["feeds"][1]["assets"]["gtfs"]["url"].startswith(BASE + "/uta-20261206-"))
            uploaded = sorted(path.name for path in (out / "3").iterdir())
            self.assertEqual(len(uploaded), 3)  # feeds.json + both renamed assets

            rolled = tmp / "rolled.json"
            self.run_cli("rollback", "--manifest", str(out / "3" / "feeds.json"), "--out", str(rolled))
            rolled_manifest = json.loads(rolled.read_text(encoding="utf-8"))
            self.assertEqual([entry["channel"] for entry in rolled_manifest["feeds"]], ["current"])

            listing = tmp / "assets.txt"
            names = sorted(path.name for path in (out / "1").iterdir() if path.name != "feeds.json")
            listing.write_text("\n".join(names + ["uta.sqlite.zip", "feeds.json"]) + "\n", encoding="utf-8")
            self.assertEqual(self.run_cli("prune", "--manifest", str(rolled), "--assets", str(listing)), "")
            self.assertEqual(self.run_cli("prune", "--manifest", str(out / "3" / "feeds.json"), "--assets", str(listing)), "")
            dec_only = json.loads((out / "3" / "feeds.json").read_text(encoding="utf-8"))
            dec_only["feeds"] = [entry for entry in dec_only["feeds"] if entry["channel"] == "current"]
            (tmp / "dec_only.json").write_text(json.dumps(dec_only), encoding="utf-8")
            self.assertEqual(self.run_cli("prune", "--manifest", str(tmp / "dec_only.json"), "--assets", str(listing)).split(),
                             names)

    def test_manifest_of_another_agency_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = Path(tmp) / "feeds.json"
            other.write_text(json.dumps(fm.empty_manifest("pvta", "America/New_York")), encoding="utf-8")
            with self.assertRaises(ValueError):
                fm.load_manifest(other, "uta", "America/Denver")


FAKE_GH = """#!/usr/bin/env python3
# Minimal stand-in for the gh release subcommands publish_manifest.sh uses; a release is a folder.
import os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
assert args[0] == "release", args
command, tag, rest = args[1], args[2], args[3:]
release = Path(os.environ["FAKE_RELEASES"]) / tag
def opt(name):
    return [rest[i + 1] for i, value in enumerate(rest) if value == name]
if command == "view":
    if not release.is_dir():
        sys.exit(1)
    print("\\n".join(sorted(p.name for p in release.iterdir())))
elif command == "download":
    found = False
    for pattern in opt("--pattern"):
        if (release / pattern).is_file():
            shutil.copy(release / pattern, Path(opt("--dir")[0]) / pattern)
            found = True
    sys.exit(0 if found else 1)
elif command == "upload":
    shutil.copy(rest[0], release / Path(rest[0]).name)
elif command == "delete-asset":
    (release / rest[0]).unlink()
else:
    sys.exit(f"unsupported: {args}")
"""


class PublishScriptTests(unittest.TestCase):
    """scripts/publish_manifest.sh against a fake gh: upload order, bootstrap, promotion, prune, rollback."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.releases = root / "releases"
        (self.releases / "uta").mkdir(parents=True)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH, encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "FAKE_RELEASES": str(self.releases), "REPO": "gorkemg/bustrack-gtfs-converter", "GH_TOKEN": "x"}
        self.aug_dir, self.dec_dir = root / "aug", root / "dec"
        self.aug_dir.mkdir()
        self.dec_dir.mkdir()
        self.aug = build_feed(self.aug_dir, "20260816", "20261205", "aug")
        self.dec = build_feed(self.dec_dir, "20261206", "20270410", "dec")
        # The production release as it stands today: only the fixed legacy assets.
        for path in self.aug:
            (self.releases / "uta" / path.name).write_bytes(path.read_bytes())

    def tearDown(self):
        self.tmp.cleanup()

    def script(self, *args: str) -> None:
        subprocess.run(["bash", str(ROOT / "scripts" / "publish_manifest.sh"), "uta", "uta", *args],
                       check=True, capture_output=True, text=True, env=self.env)

    def manifest(self) -> dict:
        return json.loads((self.releases / "uta" / "feeds.json").read_text(encoding="utf-8"))

    def assert_listed_files_exist(self):
        for entry in self.manifest()["feeds"]:
            for asset in entry["assets"].values():
                self.assertTrue((self.releases / "uta" / asset["name"]).is_file(), asset["name"])

    def test_publish_uploads_variant_files_and_lists_them(self):
        add_variant(*self.dec)
        self.script("current", str(self.dec[0]), str(self.dec[1]))
        current = self.manifest()["feeds"][-1]
        self.assertEqual(current["variants"][0]["requires"], ["rail"])
        for asset in (*current["assets"].values(), *current["variants"][0]["assets"].values()):
            self.assertTrue((self.releases / "uta" / asset["name"]).is_file(), asset["name"])
        self.assertFalse((self.releases / "uta" / "uta.rail.sqlite.zip").exists())  # fixed assets are untouched

    def test_stage_bootstraps_current_then_promotion_and_rollback(self):
        self.script("next", str(self.dec[0]), str(self.dec[1]))
        self.assertEqual([e["channel"] for e in self.manifest()["feeds"]], ["current", "next"])
        self.assertTrue(self.manifest()["feeds"][0]["id"].startswith("uta-20260816-"))
        self.assert_listed_files_exist()

        self.script("current", str(self.dec[0]), str(self.dec[1]))
        self.assertEqual([e["channel"] for e in self.manifest()["feeds"]], ["previous", "current"])
        self.assert_listed_files_exist()
        names = sorted(p.name for p in (self.releases / "uta").iterdir())
        self.assertEqual(len(names), 7)  # 2 legacy + feeds.json + 2 feeds x 2 assets
        self.assertIn("uta.sqlite.zip", names)

        self.script("rollback")
        self.assertEqual([e["channel"] for e in self.manifest()["feeds"]], ["current"])
        self.assertTrue(self.manifest()["feeds"][0]["id"].startswith("uta-20260816-"))
        self.assert_listed_files_exist()

        # The next publish prunes what the manifest dropped.
        self.script("current", str(self.dec[0]), str(self.dec[1]))
        self.assert_listed_files_exist()
        content_addressed = [p.name for p in (self.releases / "uta").iterdir() if fm.asset_pattern("uta").match(p.name)]
        self.assertEqual(len(content_addressed), 4)

    def test_rollback_without_manifest_is_a_no_op(self):
        self.script("rollback")
        self.assertFalse((self.releases / "uta" / "feeds.json").exists())


if __name__ == "__main__":
    unittest.main()

"""Maintain `feeds.json`, the per-agency manifest of every feed a client should know about.

Apps with on-device routing read this small file instead of the fixed `{agency}.sqlite.zip` URL, download feeds
ahead of time and switch locally by service day. The fixed assets stay untouched for older apps.

Layout (all files of one channel live in one release, so URLs survive a promotion):
- production: release `{agency}` holds `feeds.json` and every listed feed;
- beta:       release `{agency}-prerelease` does the same for beta builds.

Every listed file has an immutable, content-addressed name `{agency}-{valid_from}-{sha8}.{sqlite|gtfs}.zip`
(sha8 = first 8 hex digits of that file's own sha256). A feed's id uses the GTFS archive's digest, because the
GTFS input decides routing; the SQLite build carries a build timestamp and changes on every run.

Channels: at most one `previous`, one `current` and one `next` (a future-dated feed staged by
gtfs-sync-release.yml, see feed_activation.py). Rules, applied by `apply`:
- publishing a new current turns the old current into previous and drops any staged next (the workflow deletes
  `{agency}-next` on publish; a promotion publishes the next feed itself);
- staging a next replaces the previous next;
- rollback makes previous current again and keeps next.

Variants: a feed may carry `variants: [{requires: [...], assets: {sqlite, gtfs}}]`, builds of the same feed with
extra sources merged (for example `rail` for Amtrak + CTrail in pvta). `publish` picks them up from files next to
the primary ones (`{agency}.{name}.sqlite.zip`, `{agency}.{name}.gtfs.zip`). Apps that do not know the key keep
using `assets`; an app takes the variant whose `requires` it fully supports, otherwise `assets`.

Publishing order in the workflows: upload the new files, then replace feeds.json, then delete files the manifest no
longer lists (`prune`). So the manifest never points at a missing file.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

try:  # `python scripts/feeds_manifest.py` (workflows) and `from scripts import feeds_manifest` (tests)
    from feed_activation import read_feed_window
except ModuleNotFoundError:  # pragma: no cover
    from scripts.feed_activation import read_feed_window

SCHEMA_VERSION = 1
CHANNELS = ("previous", "current", "next")
ASSET_KINDS = ("sqlite", "gtfs")


def asset_pattern(agency: str) -> re.Pattern[str]:
    """Names this script owns inside a release; nothing else is ever pruned."""
    return re.compile(rf"^{re.escape(agency)}-\d{{8}}-[0-9a-f]{{8}}\.(sqlite|gtfs)\.zip$")


@dataclass(frozen=True)
class LocalAsset:
    kind: str
    path: Path
    sha256: str
    size: int


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_sqlite_schema(sqlite_zip: Path) -> str:
    """app_metadata.schema_version of the release database (empty when absent)."""
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(sqlite_zip) as archive:
        names = [name for name in archive.namelist() if name.endswith((".sqlite", ".db"))]
        if len(names) != 1:
            raise ValueError(f"{sqlite_zip} must contain exactly one SQLite database, found {names}")
        target = Path(tmp) / "feed.sqlite"
        target.write_bytes(archive.read(names[0]))
        connection = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        try:
            row = connection.execute("SELECT value FROM app_metadata WHERE key = 'schema_version'").fetchone()
        finally:
            connection.close()
    return str(row[0]) if row and row[0] is not None else ""


def read_feed_version(gtfs_zip: Path) -> str:
    """feed_info.feed_version of the normalized GTFS archive (empty when absent)."""
    with zipfile.ZipFile(gtfs_zip) as archive:
        if "feed_info.txt" not in archive.namelist():
            return ""
        text = archive.read("feed_info.txt").decode("utf-8-sig", errors="replace")
    for row in csv.DictReader(io.StringIO(text)):
        return (row.get("feed_version") or "").strip()
    return ""


def read_sqlite_metadata(sqlite_zip: Path, key: str) -> str:
    """One app_metadata value of the release database (empty when absent)."""
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(sqlite_zip) as archive:
        names = [name for name in archive.namelist() if name.endswith((".sqlite", ".db"))]
        if len(names) != 1:
            raise ValueError(f"{sqlite_zip} must contain exactly one SQLite database, found {names}")
        target = Path(tmp) / "feed.sqlite"
        target.write_bytes(archive.read(names[0]))
        connection = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        try:
            row = connection.execute("SELECT value FROM app_metadata WHERE key = ?", (key,)).fetchone()
        finally:
            connection.close()
    return str(row[0]) if row and row[0] is not None else ""


def find_variants(sqlite_zip: Path, gtfs_zip: Path) -> list[tuple[list[str], Path, Path]]:
    """Variant builds next to a feed: `{agency}.{name}.sqlite.zip` + `{agency}.{name}.gtfs.zip`.

    A variant is the same feed with extra sources merged (scripts/extra_sources.py). Its capabilities come from
    app_metadata.variant_requires, so the files describe themselves wherever a workflow downloads them.
    """
    stem = sqlite_zip.name.removesuffix(".sqlite.zip")
    variants: list[tuple[list[str], Path, Path]] = []
    for candidate in sorted(sqlite_zip.parent.glob(f"{stem}.*.sqlite.zip")):
        name = candidate.name.removeprefix(f"{stem}.").removesuffix(".sqlite.zip")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            continue
        variant_gtfs = gtfs_zip.parent / f"{stem}.{name}.gtfs.zip"
        requires = [item for item in read_sqlite_metadata(candidate, "variant_requires").split(",") if item]
        if not variant_gtfs.is_file() or not requires:
            raise ValueError(f"variant {candidate.name} needs {variant_gtfs.name} and app_metadata.variant_requires")
        variants.append((sorted(requires), candidate, variant_gtfs))
    return variants


def describe_assets(
    agency: str, valid_from: str, sqlite_zip: Path, gtfs_zip: Path, base_url: str
) -> tuple[dict, list[tuple[Path, str]], dict[str, str]]:
    assets: dict[str, dict] = {}
    uploads: list[tuple[Path, str]] = []
    digests: dict[str, str] = {}
    for kind, path in (("sqlite", sqlite_zip), ("gtfs", gtfs_zip)):
        digest = sha256_of(path)
        digests[kind] = digest
        name = f"{agency}-{valid_from}-{digest[:8]}.{kind}.zip"
        assets[kind] = {"name": name, "url": f"{base_url}/{name}", "sha256": digest, "size": path.stat().st_size}
        uploads.append((path, name))
    schema = read_sqlite_schema(sqlite_zip)
    if schema:
        assets["sqlite"]["schema_version"] = schema
    return assets, uploads, digests


def describe(
    agency: str,
    sqlite_zip: Path,
    gtfs_zip: Path,
    base_url: str,
    variants: list[tuple[list[str], Path, Path]] | None = None,
) -> tuple[dict, list[tuple[Path, str]]]:
    """Return the manifest entry for a built feed and the (source, content-addressed name) pairs to upload.

    `variants` (requires, sqlite, gtfs) become `feeds[].variants`: older apps ignore the key and keep using
    `assets`; an app picks the variant whose `requires` it fully supports. The feed id stays the primary GTFS digest.
    """
    window = read_feed_window(sqlite_zip)
    valid_from = f"{window.start:%Y%m%d}"
    assets, uploads, digests = describe_assets(agency, valid_from, sqlite_zip, gtfs_zip, base_url)
    entry = {
        "id": f"{agency}-{valid_from}-{digests['gtfs'][:8]}",
        "valid_from": window.start.isoformat(),
        "valid_to": window.end.isoformat(),
        "feed_version": read_feed_version(gtfs_zip),
        "assets": assets,
    }
    if variants:
        entry["variants"] = []
        for requires, variant_sqlite, variant_gtfs in variants:
            variant_window = read_feed_window(variant_sqlite)
            if (variant_window.start, variant_window.end) != (window.start, window.end):
                raise ValueError(f"variant {variant_sqlite.name} has another service window than {sqlite_zip.name}")
            variant_assets, variant_uploads, _ = describe_assets(agency, valid_from, variant_sqlite, variant_gtfs, base_url)
            entry["variants"].append({"requires": requires, "assets": variant_assets})
            uploads.extend(variant_uploads)
    return entry, uploads


def empty_manifest(agency: str, tz_name: str) -> dict:
    return {"schema_version": SCHEMA_VERSION, "agency": agency, "timezone": tz_name, "generated_at": "", "feeds": []}


def by_channel(manifest: dict) -> dict[str, dict]:
    return {feed["channel"]: feed for feed in manifest.get("feeds", []) if feed.get("channel") in CHANNELS}


def with_feeds(manifest: dict, channels: dict[str, dict], now: datetime) -> dict:
    result = dict(manifest)
    result["schema_version"] = SCHEMA_VERSION
    result["generated_at"] = now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    result["feeds"] = [{**channels[name], "channel": name} for name in CHANNELS if name in channels]
    return result


def apply(manifest: dict, entry: dict, channel: str, now: datetime) -> dict:
    """Add a feed as `current` or `next`, following the channel rules in the module docstring."""
    if channel not in ("current", "next"):
        raise ValueError(f"cannot publish to channel {channel!r}")
    channels = {name: {k: v for k, v in feed.items() if k != "channel"} for name, feed in by_channel(manifest).items()}
    if channel == "current":
        current = channels.get("current")
        if current is not None and current["id"] != entry["id"]:
            channels["previous"] = current
        channels["current"] = entry
        channels.pop("next", None)
    else:
        if channels.get("current", {}).get("id") == entry["id"]:
            return with_feeds(manifest, channels, now)
        channels["next"] = entry
    return with_feeds(manifest, channels, now)


def rollback(manifest: dict, now: datetime) -> dict:
    channels = {name: {k: v for k, v in feed.items() if k != "channel"} for name, feed in by_channel(manifest).items()}
    if "previous" not in channels:
        raise ValueError("manifest has no previous feed to roll back to")
    channels["current"] = channels.pop("previous")
    return with_feeds(manifest, channels, now)


def referenced_names(manifest: dict) -> set[str]:
    names = set()
    for feed in manifest.get("feeds", []):
        names.update(asset["name"] for asset in feed.get("assets", {}).values())
        for variant in feed.get("variants", []):
            names.update(asset["name"] for asset in variant.get("assets", {}).values())
    return names


def prune(manifest: dict, release_assets: list[str]) -> list[str]:
    """Content-addressed assets of this agency that the manifest no longer lists."""
    pattern = asset_pattern(manifest["agency"])
    keep = referenced_names(manifest)
    return sorted(name for name in release_assets if pattern.match(name) and name not in keep)


def load_manifest(path: Path | None, agency: str, tz_name: str) -> dict:
    if path is not None and path.is_file() and path.stat().st_size > 0:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if manifest.get("agency") != agency:
            raise ValueError(f"{path} belongs to {manifest.get('agency')!r}, not {agency!r}")
        if int(manifest.get("schema_version", 0)) > SCHEMA_VERSION:
            raise ValueError(f"{path} has a newer schema_version than this script writes")
        return manifest
    return empty_manifest(agency, tz_name)


def write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    publish_cmd = sub.add_parser("publish", help="add a built feed as current or next")
    publish_cmd.add_argument("--agency", required=True)
    publish_cmd.add_argument("--channel", choices=("current", "next"), required=True)
    publish_cmd.add_argument("--sqlite", type=Path, required=True)
    publish_cmd.add_argument("--gtfs", type=Path, required=True)
    publish_cmd.add_argument("--base-url", required=True, help="https://github.com/{repo}/releases/download/{tag}")
    publish_cmd.add_argument("--manifest", type=Path, help="current feeds.json (missing or empty: start fresh)")
    publish_cmd.add_argument("--out-dir", type=Path, required=True, help="receives feeds.json and the renamed assets")

    rollback_cmd = sub.add_parser("rollback", help="make the previous feed current again")
    rollback_cmd.add_argument("--manifest", type=Path, required=True)
    rollback_cmd.add_argument("--out", type=Path, required=True)

    prune_cmd = sub.add_parser("prune", help="print release assets the manifest no longer lists")
    prune_cmd.add_argument("--manifest", type=Path, required=True)
    prune_cmd.add_argument("--assets", type=Path, required=True, help="one asset name per line")

    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)

    if args.command == "publish":
        window = read_feed_window(args.sqlite)
        manifest = load_manifest(args.manifest, args.agency, window.timezone)
        manifest["timezone"] = window.timezone
        entry, uploads = describe(
            args.agency, args.sqlite, args.gtfs, args.base_url.rstrip("/"), find_variants(args.sqlite, args.gtfs)
        )
        updated = apply(manifest, entry, args.channel, now)
        args.out_dir.mkdir(parents=True, exist_ok=True)
        for source, name in uploads:
            shutil.copyfile(source, args.out_dir / name)
        write_json(args.out_dir / "feeds.json", updated)
        print(f"feed_id={entry['id']}")
        print(f"assets={' '.join(name for _, name in uploads)}")
    elif args.command == "rollback":
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        write_json(args.out, rollback(manifest, now))
    else:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        names = [line.strip() for line in args.assets.read_text(encoding="utf-8").splitlines() if line.strip()]
        for name in prune(manifest, names):
            print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())

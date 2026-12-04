"""Street packs: the OSM walking graph of one agency for on-device routing.

Apps with on-device routing walk to and from stops on the same street network
as the server. The pack is the osr graph that MOTIS builds (`motis import`
with only `osm` and `street_routing`), cut to a buffer around the agency's
stops to keep the download small, plus the ODbL notice:

    {agency}-streets-{yyyymmdd}-{sha8}.tar.xz
      COPYRIGHT.txt
      osr/...

`streets.json` describes the current pack and lives next to `feeds.json` in
the agency's release (`{agency}` for production, `{agency}-prerelease` for
beta). It has its own lifecycle (the street network is rebuilt weekly by
motis-data.yml), so it never touches `feeds.json`. Publishing order: upload
the pack, replace `streets.json`, delete packs it no longer lists.

`format` is `osr@motis-{version}`: the osr files are binary layouts of the
osr/cista versions that MOTIS release pins. Apps read only formats they know
and otherwise keep their own walk fallback.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import re
import shutil
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
# Walks to a stop are at most 15 min (MOTIS maxPreTransitTime) at 1.2 m/s, about
# 1.1 km crow-fly; 1.5 km leaves room for detours. Results match the uncut graph.
DEFAULT_RADIUS_M = 1500.0
CELL_M = 250.0
LICENSE = "ODbL-1.0"
ATTRIBUTION = "© OpenStreetMap contributors"
COPYRIGHT = (
    "Contains information from OpenStreetMap, which is made available here under the\n"
    "Open Database License (ODbL): https://opendatacommons.org/licenses/odbl/1-0/\n"
    "© OpenStreetMap contributors, https://www.openstreetmap.org/copyright\n"
)


def pack_pattern(agency: str) -> re.Pattern[str]:
    """Names this script owns inside a release; nothing else is ever pruned."""
    return re.compile(rf"^{re.escape(agency)}-streets-\d{{8}}-[0-9a-f]{{8}}\.tar\.xz$")


def read_stops(gtfs_zip: Path) -> list[tuple[float, float]]:
    """Coordinates of every stop, station and entrance in the feed."""
    with zipfile.ZipFile(gtfs_zip) as archive:
        text = archive.read("stops.txt").decode("utf-8-sig", errors="replace")
    stops = []
    for row in csv.DictReader(io.StringIO(text)):
        try:
            lat, lon = float(row["stop_lat"]), float(row["stop_lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if -90 <= lat <= 90 and -180 <= lon <= 180 and (lat, lon) != (0.0, 0.0):
            stops.append((lat, lon))
    if not stops:
        raise ValueError(f"{gtfs_zip} has no stops with coordinates")
    return stops


def buffer_cells(stops: list[tuple[float, float]], radius_m: float = DEFAULT_RADIUS_M,
                 cell_m: float = CELL_M) -> tuple[set[tuple[int, int]], float, float]:
    """Grid cells (row, column) that come within `radius_m` of a stop, with the cell size in degrees."""
    lat0 = sum(lat for lat, _ in stops) / len(stops)
    dlat = cell_m / 111_320.0
    dlon = cell_m / (111_320.0 * math.cos(math.radians(lat0)))
    reach = int(math.ceil(radius_m / cell_m)) + 1
    cells: set[tuple[int, int]] = set()
    for lat, lon in stops:
        row, col = math.floor(lat / dlat), math.floor(lon / dlon)
        metres_per_lon = 111_320.0 * math.cos(math.radians(lat))
        for dr in range(-reach, reach + 1):
            for dc in range(-reach, reach + 1):
                r, c = row + dr, col + dc
                nearest_lat = min(max(lat, r * dlat), (r + 1) * dlat)
                nearest_lon = min(max(lon, c * dlon), (c + 1) * dlon)
                dy = (nearest_lat - lat) * 111_320.0
                dx = (nearest_lon - lon) * metres_per_lon
                if dx * dx + dy * dy <= radius_m * radius_m:
                    cells.add((r, c))
    return cells, dlat, dlon


def stop_buffer_poly(stops: list[tuple[float, float]], radius_m: float = DEFAULT_RADIUS_M,
                     cell_m: float = CELL_M) -> str:
    """osmium .poly text: the buffer cells merged into one rectangle per row run."""
    cells, dlat, dlon = buffer_cells(stops, radius_m, cell_m)
    rows: dict[int, list[int]] = {}
    for r, c in cells:
        rows.setdefault(r, []).append(c)
    lines = ["stopbuffer"]
    ring = 0
    for r in sorted(rows):
        cols = sorted(rows[r])
        start = previous = cols[0]
        for c in cols[1:] + [None]:
            if c is not None and c == previous + 1:
                previous = c
                continue
            ring += 1
            south, north = r * dlat, (r + 1) * dlat
            west, east = start * dlon, (previous + 1) * dlon
            lines.append(str(ring))
            for lon, lat in ((west, south), (east, south), (east, north), (west, north), (west, south)):
                lines.append(f"   {lon:.7f}   {lat:.7f}")
            lines.append("END")
            if c is not None:
                start = previous = c
    lines.append("END")
    return "\n".join(lines) + "\n"


def streets_config(osm_file: str = "streets.osm.pbf") -> str:
    """MOTIS config.yml that imports only the street graph."""
    return "\n".join([
        f"osm: {json.dumps(osm_file)}",
        "street_routing: true",
        "geocoding: false",
        "reverse_geocoding: false",
        "",
    ])


def pack_format(motis_version: str) -> str:
    return f"osr@motis-{motis_version}"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def describe(agency: str, pack: Path, base_url: str, motis_version: str, unpacked_size: int,
             osm_timestamp: str, now: datetime) -> tuple[dict, str]:
    """Return streets.json and the content-addressed asset name of `pack`."""
    digest = sha256_of(pack)
    name = f"{agency}-streets-{now.astimezone(timezone.utc):%Y%m%d}-{digest[:8]}.tar.xz"
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "agency": agency,
        "format": pack_format(motis_version),
        "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "license": LICENSE,
        "attribution": ATTRIBUTION,
        "asset": {"name": name, "url": f"{base_url.rstrip('/')}/{name}", "sha256": digest, "size": pack.stat().st_size},
        "unpacked_size": unpacked_size,
    }
    if osm_timestamp:
        manifest["osm_timestamp"] = osm_timestamp
    return manifest, name


def stale(agency: str, release_assets: list[str], keep: str) -> list[str]:
    """Packs of this agency in the release that streets.json no longer lists."""
    pattern = pack_pattern(agency)
    return sorted(name for name in release_assets if pattern.match(name) and name != keep)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    poly = sub.add_parser("poly", help="write the osmium clip polygon around the feed's stops")
    poly.add_argument("--gtfs", type=Path, required=True)
    poly.add_argument("--radius", type=float, default=DEFAULT_RADIUS_M)
    poly.add_argument("--out", type=Path, required=True)

    config = sub.add_parser("config", help="write the street-only MOTIS config.yml")
    config.add_argument("--osm", default="streets.osm.pbf")
    config.add_argument("--out", type=Path, required=True)

    copyright_cmd = sub.add_parser("copyright", help="write COPYRIGHT.txt")
    copyright_cmd.add_argument("--out", type=Path, required=True)

    describe_cmd = sub.add_parser("describe", help="write streets.json and the renamed pack")
    describe_cmd.add_argument("--agency", required=True)
    describe_cmd.add_argument("--pack", type=Path, required=True)
    describe_cmd.add_argument("--base-url", required=True, help="https://github.com/{repo}/releases/download/{tag}")
    describe_cmd.add_argument("--motis-version", required=True)
    describe_cmd.add_argument("--unpacked-size", type=int, required=True)
    describe_cmd.add_argument("--osm-timestamp", default="")
    describe_cmd.add_argument("--out-dir", type=Path, required=True)

    prune = sub.add_parser("prune", help="print packs streets.json no longer lists")
    prune.add_argument("--manifest", type=Path, required=True)
    prune.add_argument("--assets", type=Path, required=True, help="one asset name per line")

    args = parser.parse_args(argv)
    if args.command == "poly":
        stops = read_stops(args.gtfs)
        args.out.write_text(stop_buffer_poly(stops, args.radius), encoding="utf-8")
        print(f"stops={len(stops)}")
    elif args.command == "config":
        args.out.write_text(streets_config(args.osm), encoding="utf-8")
    elif args.command == "copyright":
        args.out.write_text(COPYRIGHT, encoding="utf-8")
    elif args.command == "describe":
        manifest, name = describe(args.agency, args.pack, args.base_url, args.motis_version, args.unpacked_size,
                                  args.osm_timestamp, datetime.now(timezone.utc))
        args.out_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(args.pack, args.out_dir / name)
        (args.out_dir / "streets.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                                                   encoding="utf-8")
        print(f"asset={name}")
    else:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        names = [line.strip() for line in args.assets.read_text(encoding="utf-8").splitlines() if line.strip()]
        for name in stale(manifest["agency"], names, manifest["asset"]["name"]):
            print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())

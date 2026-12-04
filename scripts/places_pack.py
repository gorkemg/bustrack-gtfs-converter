"""Places packs: the agency's addresses, streets and named places for offline search.

Apps search places with MapKit while online and with this pack when the network
is missing or MapKit throttles. The pack is a SQLite database (FTS5) built from
the same OSM clip as the street pack (1.5 km around the agency's stops), plus
the ODbL notice:

    {agency}-places-{yyyymmdd}-{sha8}.tar.xz
      COPYRIGHT.txt
      places.sqlite

`places.json` describes the current pack next to `streets.json` and
`feeds.json` in the agency release, with the same lifecycle as the street
pack: upload the pack, replace `places.json`, delete packs it no longer lists.

Schema (`format` places-v1; apps read only formats they know):

    meta(key TEXT PRIMARY KEY, value TEXT)    schema, agency, generated_at, osm_timestamp
    abbreviation(short TEXT PRIMARY KEY, long TEXT)
    entry(id INTEGER PRIMARY KEY, kind INTEGER, name TEXT, detail TEXT,
          lat INTEGER, lon INTEGER, weight REAL, search TEXT, area TEXT)
    entry_fts USING fts5(search, area, content='entry', content_rowid='id')
    housenumber(street INTEGER, number TEXT, lat INTEGER, lon INTEGER, cell INTEGER,
                PRIMARY KEY(number, street)) WITHOUT ROWID
    INDEX housenumber_cell ON housenumber(cell)

kind: 1 street, 2 point of interest, 3 place (city, town, neighbourhood).
lat/lon: microdegrees. `name` and `detail` are for display (detail is the
city, or "address, city" for a point of interest). `search` and `area` are the
canonical forms of name and city: lower case, apostrophes dropped, every token
replaced by its long form from `abbreviation` (St -> street, N -> north), so
the app canonicalizes a query with the same table and both sides agree.
`weight` (0..1) ranks prominent places (universities, hospitals, stations)
above shops. House numbers belong to a street entry and are keyed by number
first, so "12 main" reads only the streets that have a 12; `cell` is
floor(lat / 1000) * 1000000 + floor(lon / 1000) (about 100 m) for reverse
geocoding. Cities come from `addr:city`, else the municipal boundary
(admin_level 8) that contains the point, else the nearest town node.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    from scripts.streets_pack import ATTRIBUTION, COPYRIGHT, LICENSE, sha256_of
except ImportError:  # run as `python scripts/places_pack.py`
    from streets_pack import ATTRIBUTION, COPYRIGHT, LICENSE, sha256_of

SCHEMA_VERSION = 1
FORMAT = "places-v1"
KIND_STREET, KIND_POI, KIND_PLACE = 1, 2, 3

ABBREVIATIONS = {
    "st": "street", "str": "street", "ave": "avenue", "av": "avenue", "rd": "road", "dr": "drive",
    "blvd": "boulevard", "ln": "lane", "ct": "court", "pl": "place", "pkwy": "parkway", "hwy": "highway",
    "cir": "circle", "ter": "terrace", "sq": "square", "trl": "trail", "cv": "cove", "aly": "alley",
    "expy": "expressway", "fwy": "freeway", "ext": "extension", "hts": "heights", "jct": "junction",
    "n": "north", "s": "south", "e": "east", "w": "west",
    "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest",
    "mt": "mount", "ft": "fort", "univ": "university", "ctr": "center", "centre": "center",
    "hosp": "hospital", "sta": "station", "&": "and",
}

POI_KEYS = ("amenity", "shop", "tourism", "leisure", "office", "healthcare", "craft", "historic",
            "railway", "aeroway", "building", "sport", "club", "man_made", "emergency")
# Things the app already knows (stops) or nobody searches for by name.
SKIP = {("highway", "bus_stop"), ("public_transport", "platform"), ("public_transport", "stop_position"),
        ("amenity", "parking_space"), ("amenity", "bench"), ("amenity", "waste_basket")}
PROMINENT = {("amenity", "university"): 1.0, ("amenity", "college"): 0.9, ("amenity", "hospital"): 0.9,
             ("aeroway", "aerodrome"): 1.0, ("railway", "station"): 0.8, ("shop", "mall"): 0.8,
             ("tourism", "attraction"): 0.7, ("tourism", "museum"): 0.7, ("leisure", "park"): 0.6,
             ("leisure", "stadium"): 0.7, ("amenity", "library"): 0.6, ("amenity", "townhall"): 0.6,
             ("building", "university"): 0.5, ("amenity", "school"): 0.5, ("tourism", "zoo"): 0.8,
             ("leisure", "sports_centre"): 0.5, ("shop", "supermarket"): 0.4}
PLACES = {"city": 1.0, "town": 0.9, "village": 0.7, "suburb": 0.6, "quarter": 0.5, "neighbourhood": 0.5,
          "hamlet": 0.4, "locality": 0.2}
TOWN_PLACES = {"city", "town", "village", "hamlet"}
# Named ways that are not streets anyone gives as an address or destination.
NOT_STREETS = {"footway", "path", "cycleway", "steps", "bridleway", "corridor", "platform", "bus_stop",
               "elevator", "proposed", "construction", "raceway", "abandoned", "razed"}


def canonical(text: str | None) -> str:
    """Lower case, apostrophes dropped, abbreviations expanded: 'Smith's N Main St.' -> 'smiths north main street'."""
    if not text:
        return ""
    text = re.sub(r"['’`]", "", text.lower())
    tokens = re.findall(r"\w+|&", text)
    return " ".join(ABBREVIATIONS.get(t, t) for t in tokens)


def micro(value: float) -> int:
    return int(round(value * 1_000_000))


def cell(lat: int, lon: int) -> int:
    return (lat // 1000) * 1_000_000 + (lon // 1000)


def housenumbers(value: str) -> list[str]:
    """'23;25' -> ['23', '25']; '12 A' -> ['12a']; '1-3' -> ['1-3', '1']."""
    out: list[str] = []
    for part in re.split(r"[;,]", value):
        number = re.sub(r"\s+", "", part.strip().lower())
        if not number:
            continue
        out.append(number)
        first = re.match(r"^(\d+[a-z]?)[-/]\d", number)
        if first:
            out.append(first.group(1))
    return list(dict.fromkeys(out))


def points(geometry: dict) -> list[list[float]]:
    found: list[list[float]] = []

    def walk(node: list) -> None:
        if node and isinstance(node[0], (int, float)):
            found.append(node)
        else:
            for child in node:
                walk(child)

    walk(geometry["coordinates"])
    return found


def representative(geometry: dict) -> tuple[float, float]:
    """(lat, lon): the point itself, the middle vertex of a line, the vertex mean of an area."""
    kind = geometry["type"]
    if kind == "Point":
        lon, lat = geometry["coordinates"][:2]
        return lat, lon
    pts = points(geometry)
    if kind in ("LineString", "MultiLineString"):
        lon, lat = pts[len(pts) // 2][:2]
        return lat, lon
    return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)


class Boundaries:
    """Point-in-polygon for municipal boundaries, with edges bucketed by latitude band."""

    BAND = 0.01

    def __init__(self) -> None:
        self.items: list[tuple[str, tuple[float, float, float, float], dict[int, list[tuple]]]] = []
        self.cache: dict[tuple[int, int], str | None] = {}

    def add(self, name: str, geometry: dict) -> None:
        polygons = geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]
        bands: dict[int, list[tuple]] = {}
        west = south = math.inf
        east = north = -math.inf
        for polygon in polygons:
            for ring in polygon:
                for (x1, y1, *_), (x2, y2, *_) in zip(ring, ring[1:]):
                    west, east = min(west, x1, x2), max(east, x1, x2)
                    south, north = min(south, y1, y2), max(north, y1, y2)
                    if y1 == y2:
                        continue
                    for band in range(math.floor(min(y1, y2) / self.BAND), math.floor(max(y1, y2) / self.BAND) + 1):
                        bands.setdefault(band, []).append((x1, y1, x2, y2))
        if bands:
            self.items.append((name, (west, south, east, north), bands))

    def city(self, lat: float, lon: float) -> str | None:
        key = (math.floor(lat / 0.002), math.floor(lon / 0.002))  # ~200 m: one lookup per cell
        if key not in self.cache:
            cy, cx = (key[0] + 0.5) * 0.002, (key[1] + 0.5) * 0.002
            self.cache[key] = self._contains(cy, cx)
        return self.cache[key]

    def _contains(self, lat: float, lon: float) -> str | None:
        for name, (west, south, east, north), bands in self.items:
            if not (west <= lon <= east and south <= lat <= north):
                continue
            inside = False
            for x1, y1, x2, y2 in bands.get(math.floor(lat / self.BAND), ()):
                if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
                    inside = not inside
            if inside:
                return name
        return None


def read_features(path: Path):
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.lstrip("\x1e").strip()
            if line:
                feature = json.loads(line)
                if feature.get("geometry"):
                    yield feature["properties"] or {}, feature["geometry"]


def poi_weight(tags: dict) -> float | None:
    """None when the feature is not a searchable point of interest."""
    if any((k, tags.get(k)) in SKIP for k in tags):
        return None
    if not any(k in tags for k in POI_KEYS):
        return None
    return max((w for (k, v), w in PROMINENT.items() if tags.get(k) == v), default=0.2)


def build(features: Path, boundaries_path: Path | None, out: Path, agency: str, osm_timestamp: str,
          now: datetime) -> dict:
    bounds = Boundaries()
    if boundaries_path:
        for tags, geometry in read_features(boundaries_path):
            if tags.get("boundary") == "administrative" and tags.get("admin_level") == "8" and tags.get("name") \
                    and geometry["type"] in ("Polygon", "MultiPolygon"):
                bounds.add(tags["name"], geometry)

    places, towns, streets, addresses, pois = [], [], {}, [], []
    for tags, geometry in read_features(features):
        lat, lon = representative(geometry)
        name = tags.get("name")
        if tags.get("place") in PLACES and name:
            places.append((name, lat, lon, PLACES[tags["place"]]))
            if tags["place"] in TOWN_PLACES:
                towns.append((name, lat, lon))
            continue
        if tags.get("highway") and tags["highway"] not in NOT_STREETS and name \
                and geometry["type"] in ("LineString", "MultiLineString"):
            streets.setdefault(name, []).append((lat, lon))
            continue
        street = tags.get("addr:street") or tags.get("addr:place")
        if tags.get("addr:housenumber") and street:
            addresses.append((tags["addr:housenumber"], street, tags.get("addr:city"), lat, lon))
        weight = poi_weight(tags) if name else None
        if weight is not None:
            label = f'{tags["addr:housenumber"]} {street}' if tags.get("addr:housenumber") and street else None
            pois.append((name, label, tags.get("addr:city"), lat, lon, weight))

    town_grid: dict[tuple[int, int], list[tuple[str, float, float]]] = {}
    for town in towns:
        town_grid.setdefault((math.floor(town[1] / 0.1), math.floor(town[2] / 0.1)), []).append(town)

    def nearest_town(lat: float, lon: float) -> str | None:
        gy, gx = math.floor(lat / 0.1), math.floor(lon / 0.1)
        best, best_d = None, 0.05 ** 2  # ~5 km
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for name, tlat, tlon in town_grid.get((gy + dy, gx + dx), ()):
                    d = (tlat - lat) ** 2 + ((tlon - lon) * math.cos(math.radians(lat))) ** 2
                    if d < best_d:
                        best, best_d = name, d
        return best

    city_sources = {"addr:city": 0, "boundary": 0, "nearest_town": 0, "none": 0}

    def city_of(lat: float, lon: float, tagged: str | None) -> str | None:
        if tagged:
            city_sources["addr:city"] += 1
            return tagged
        found = bounds.city(lat, lon)
        if found:
            city_sources["boundary"] += 1
            return found
        found = nearest_town(lat, lon)
        city_sources["nearest_town" if found else "none"] += 1
        return found

    out.unlink(missing_ok=True)
    db = sqlite3.connect(out)
    db.executescript("""
        PRAGMA page_size = 4096;
        PRAGMA journal_mode = OFF;
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE abbreviation(short TEXT PRIMARY KEY, long TEXT) WITHOUT ROWID;
        CREATE TABLE entry(id INTEGER PRIMARY KEY, kind INTEGER, name TEXT, detail TEXT,
                           lat INTEGER, lon INTEGER, weight REAL, search TEXT, area TEXT);
        CREATE TABLE housenumber(street INTEGER, number TEXT, lat INTEGER, lon INTEGER, cell INTEGER,
                                 PRIMARY KEY(number, street)) WITHOUT ROWID;
    """)
    meta = {"schema": str(SCHEMA_VERSION), "format": FORMAT, "agency": agency,
            "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
    if osm_timestamp:
        meta["osm_timestamp"] = osm_timestamp
    db.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
    db.executemany("INSERT INTO abbreviation VALUES (?, ?)", sorted(ABBREVIATIONS.items()))

    def insert(kind: int, name: str, detail: str | None, city: str | None, lat: float, lon: float,
               weight: float) -> int:
        cursor = db.execute(
            "INSERT INTO entry(kind, name, detail, lat, lon, weight, search, area) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, name, detail, micro(lat), micro(lon), weight, canonical(name), canonical(city)))
        return cursor.lastrowid

    for name, lat, lon, weight in places:
        city = bounds.city(lat, lon)
        insert(KIND_PLACE, name, city if city != name else None, city if city != name else None, lat, lon, weight)

    # One street entry per name and city, at the segment closest to the mean of its segments.
    street_ids: dict[tuple[str, str | None], int] = {}
    by_city: dict[tuple[str, str | None], list[tuple[float, float]]] = {}
    for name, segments in streets.items():
        for lat, lon in segments:
            by_city.setdefault((name, city_of(lat, lon, None)), []).append((lat, lon))
    for (name, city), segments in by_city.items():
        mlat = sum(s[0] for s in segments) / len(segments)
        mlon = sum(s[1] for s in segments) / len(segments)
        lat, lon = min(segments, key=lambda s: (s[0] - mlat) ** 2 + (s[1] - mlon) ** 2)
        street_ids[(canonical(name), canonical(city))] = insert(KIND_STREET, name, city, city, lat, lon, 0.3)

    numbers = 0
    for number, street, tagged_city, lat, lon in addresses:
        city = city_of(lat, lon, tagged_city)
        key = (canonical(street), canonical(city))
        street_id = street_ids.get(key)
        if street_id is None:  # addressed but the street is outside the clip or unnamed there
            street_id = street_ids[key] = insert(KIND_STREET, street, city, city, lat, lon, 0.3)
        for value in housenumbers(number):
            numbers += db.execute("INSERT OR IGNORE INTO housenumber VALUES (?, ?, ?, ?, ?)",
                                  (street_id, value, micro(lat), micro(lon), cell(micro(lat), micro(lon)))).rowcount

    for name, label, tagged_city, lat, lon, weight in pois:
        city = city_of(lat, lon, tagged_city)
        detail = ", ".join(x for x in (label, city) if x) or None
        insert(KIND_POI, name, detail, city, lat, lon, weight)

    db.executescript("""
        CREATE INDEX housenumber_cell ON housenumber(cell);
        CREATE VIRTUAL TABLE entry_fts USING fts5(search, area, content='entry', content_rowid='id',
                                                  tokenize='unicode61 remove_diacritics 2', detail=column);
        INSERT INTO entry_fts(rowid, search, area) SELECT id, search, area FROM entry;
        INSERT INTO entry_fts(entry_fts) VALUES('optimize');
    """)
    db.commit()
    db.execute("VACUUM")
    kinds = dict(db.execute("SELECT kind, count(*) FROM entry GROUP BY kind").fetchall())
    db.close()
    return {"streets": kinds.get(KIND_STREET, 0), "pois": kinds.get(KIND_POI, 0), "places": kinds.get(KIND_PLACE, 0),
            "housenumbers": numbers, "boundaries": len(bounds.items), "city_sources": city_sources}


def pack_pattern(agency: str) -> re.Pattern[str]:
    """Names this script owns inside a release; nothing else is ever pruned."""
    return re.compile(rf"^{re.escape(agency)}-places-\d{{8}}-[0-9a-f]{{8}}\.tar\.xz$")


def describe(agency: str, pack: Path, base_url: str, unpacked_size: int, osm_timestamp: str,
             now: datetime) -> tuple[dict, str]:
    """Return places.json and the content-addressed asset name of `pack`."""
    digest = sha256_of(pack)
    name = f"{agency}-places-{now.astimezone(timezone.utc):%Y%m%d}-{digest[:8]}.tar.xz"
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "agency": agency,
        "format": FORMAT,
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
    """Packs of this agency in the release that places.json no longer lists."""
    pattern = pack_pattern(agency)
    return sorted(name for name in release_assets if pattern.match(name) and name != keep)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    build_cmd = sub.add_parser("build", help="write places.sqlite from osmium geojsonseq exports")
    build_cmd.add_argument("--agency", required=True)
    build_cmd.add_argument("--features", type=Path, required=True, help="addresses, streets, places, POIs")
    build_cmd.add_argument("--boundaries", type=Path, help="boundary=administrative polygons")
    build_cmd.add_argument("--osm-timestamp", default="")
    build_cmd.add_argument("--out", type=Path, required=True)

    copyright_cmd = sub.add_parser("copyright", help="write COPYRIGHT.txt")
    copyright_cmd.add_argument("--out", type=Path, required=True)

    describe_cmd = sub.add_parser("describe", help="write places.json and the renamed pack")
    describe_cmd.add_argument("--agency", required=True)
    describe_cmd.add_argument("--pack", type=Path, required=True)
    describe_cmd.add_argument("--base-url", required=True, help="https://github.com/{repo}/releases/download/{tag}")
    describe_cmd.add_argument("--unpacked-size", type=int, required=True)
    describe_cmd.add_argument("--osm-timestamp", default="")
    describe_cmd.add_argument("--out-dir", type=Path, required=True)

    prune = sub.add_parser("prune", help="print packs places.json no longer lists")
    prune.add_argument("--manifest", type=Path, required=True)
    prune.add_argument("--assets", type=Path, required=True, help="one asset name per line")

    args = parser.parse_args(argv)
    if args.command == "build":
        stats = build(args.features, args.boundaries, args.out, args.agency, args.osm_timestamp,
                      datetime.now(timezone.utc))
        print(json.dumps(stats))
    elif args.command == "copyright":
        args.out.write_text(COPYRIGHT, encoding="utf-8")
    elif args.command == "describe":
        manifest, name = describe(args.agency, args.pack, args.base_url, args.unpacked_size, args.osm_timestamp,
                                  datetime.now(timezone.utc))
        args.out_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(args.pack, args.out_dir / name)
        (args.out_dir / "places.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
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

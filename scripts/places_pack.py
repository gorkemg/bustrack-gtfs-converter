"""Places packs: the agency's addresses, streets and named places for offline search.

Apps search places with MapKit while online and with this pack when the network
is missing or MapKit throttles. The pack is a SQLite database (FTS5) built from
the agency's whole OSM clip (its bounding box, wider than the street pack's
1.5 km around stops, so destinations like a theme park out of walking range
are found too), plus the ODbL notice:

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
city, or "address, city" for a point of interest). `search` is the canonical
form of the name: lower case, apostrophes dropped, every token replaced by its
long form from `abbreviation` (St -> street, N -> north), so the app
canonicalizes a query with the same table and both sides agree. `area` holds,
in the same form, the words that may accompany the name without being part of
it: the city, the named campus, hospital, mall or airport around a point of
interest, its category ("hospital", "airport", "grocery") and postcodes. Apps
match query words against both columns but measure how much of the name a
query covers with `search` alone. Other names (`alt_name`, `short_name`,
`official_name`, `loc_name`, an airport's IATA code, a road's route number)
get rows of their own with the same `name`, `detail` and position, so "UMass"
covers "University of Massachusetts Amherst" fully; apps show such a row by
its `name` and drop it as a duplicate of the main row.
`weight` (0..1) ranks prominent places (universities, hospitals, stations)
above shops. House numbers belong to a street entry and are keyed by number
first, so "12 main" reads only the streets that have a 12; `cell` is
floor(lat / 1000) * 1000000 + floor(lon / 1000) (about 100 m) for reverse
geocoding.

With a campus file (scripts/campus_buildings.py; meta `campus_schema` 1, plus `campus_crowd` 1 and
`campus_access` 1 for the entrance columns `crowd` and `access`, which readers that do not know them
simply never select) the pack adds, without changing anything above, so apps that do not know them keep working:

    building(id TEXT PRIMARY KEY, campus, campus_name, name, codes, lat, lon, status, osm, source, checked)
    entrance(building, seq, lat, lon, kind, name, level, routable, connected, verified, wheelchair,
             osm, source, checked, note, crowd, access, PRIMARY KEY(building, seq))
    entry_building(entry INTEGER PRIMARY KEY, building)

Every `entry` row of a campus building (curated, or taken from OSM for a campus with `osm_area`; its
name, codes and aliases) maps to the building's stable id; OSM's own rows for it are folded in, not written twice. Entrances are ordered best
first (routable, main, connected); `status` is checked, mapped or missing.

Cities come from `addr:city`, else the municipal boundary
(admin_level 8) that contains the point, else the nearest town node.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
import shutil
import sqlite3
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

try:
    from scripts import campus_buildings as campus_mod
    from scripts.address_points import SOURCES as ADDRESS_SOURCES
    from scripts.streets_pack import ATTRIBUTION, COPYRIGHT, LICENSE, sha256_of
except ImportError:  # run as `python scripts/places_pack.py`
    import campus_buildings as campus_mod
    from address_points import SOURCES as ADDRESS_SOURCES
    from streets_pack import ATTRIBUTION, COPYRIGHT, LICENSE, sha256_of

SCHEMA_VERSION = 1
CAMPUS_SCHEMA_VERSION = 1  # building/entrance/entry_building tables; absent in packs without a campus file
CAMPUS_CROWD_VERSION = 1  # meta campus_crowd: entrance.crowd exists (an additive column, schema stays 1)
CAMPUS_ACCESS_VERSION = 1  # meta campus_access: entrance.access exists (additive as well)
CAMPUS_BUILDING_WEIGHT = 0.6
OUTSIDE_CORE_WEIGHT = 0.5  # weight factor for entries beyond the routing area (see build)
POINT_DUPLICATE_DEGREES = 0.0015  # ~170 m: an address point this close to OSM's same number and street is that house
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
             ("tourism", "attraction"): 0.7, ("tourism", "theme_park"): 0.8, ("tourism", "museum"): 0.7, ("leisure", "park"): 0.6,
             ("leisure", "stadium"): 0.7, ("amenity", "library"): 0.6, ("amenity", "townhall"): 0.6,
             ("building", "university"): 0.5, ("amenity", "school"): 0.5, ("tourism", "zoo"): 0.8,
             ("leisure", "sports_centre"): 0.5, ("shop", "supermarket"): 0.4}
PLACES = {"city": 1.0, "town": 0.9, "village": 0.7, "suburb": 0.6, "quarter": 0.5, "neighbourhood": 0.5,
          "hamlet": 0.4, "locality": 0.2}
TOWN_PLACES = {"city", "town", "village", "hamlet"}
ALIAS_KEYS = ("alt_name", "short_name", "official_name", "loc_name", "name:en", "iata")
# Named areas whose name belongs to everything inside ("Campus Center" lies in "UMass Amherst").
CONTAINERS = {("amenity", "university"), ("amenity", "college"), ("amenity", "hospital"), ("shop", "mall"),
              ("aeroway", "aerodrome"), ("tourism", "theme_park"), ("tourism", "zoo"), ("landuse", "retail")}
# Category words searchers add to a name ("fashion place mall", "baystate hospital", "slc airport").
CATEGORIES = {
    ("amenity", "university"): "university", ("amenity", "college"): "college", ("amenity", "school"): "school",
    ("amenity", "hospital"): "hospital", ("amenity", "clinic"): "clinic", ("amenity", "pharmacy"): "pharmacy",
    ("amenity", "library"): "library", ("amenity", "townhall"): "town hall", ("amenity", "police"): "police",
    ("amenity", "fire_station"): "fire station", ("amenity", "post_office"): "post office",
    ("amenity", "bank"): "bank", ("amenity", "cafe"): "cafe coffee", ("amenity", "restaurant"): "restaurant",
    ("amenity", "fast_food"): "fast food restaurant", ("amenity", "bar"): "bar", ("amenity", "pub"): "pub bar",
    ("amenity", "fuel"): "gas station", ("amenity", "cinema"): "cinema movie theater",
    ("amenity", "theatre"): "theater", ("amenity", "place_of_worship"): "church",
    ("amenity", "parking"): "parking", ("amenity", "bus_station"): "bus station",
    ("shop", "mall"): "mall", ("shop", "supermarket"): "supermarket grocery", ("shop", "convenience"): "convenience store",
    ("shop", "department_store"): "department store", ("landuse", "retail"): "mall shopping",
    ("aeroway", "aerodrome"): "airport", ("railway", "station"): "station", ("public_transport", "station"): "station",
    ("tourism", "hotel"): "hotel", ("tourism", "motel"): "motel hotel", ("tourism", "museum"): "museum",
    ("tourism", "theme_park"): "theme park amusement park", ("tourism", "zoo"): "zoo",
    ("leisure", "park"): "park", ("leisure", "stadium"): "stadium", ("leisure", "golf_course"): "golf course",
    ("leisure", "sports_centre"): "gym sports center", ("leisure", "fitness_centre"): "gym fitness",
}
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


STREET_TYPE_WORDS = {"street", "avenue", "road", "drive", "boulevard", "lane", "court", "place", "parkway", "highway",
                     "circle", "terrace", "square", "trail", "cove", "alley", "way", "loop", "row", "run", "plaza"}
DIRECTIONS = ("north", "south", "east", "west", "northeast", "northwest", "southeast", "southwest")


def split_direction(search: str) -> tuple[str, str]:
    """('west', 'zaffre hills lane') for 'west zaffre hills lane'; ('', name) without a leading direction.
    A lone direction ("North Street" is 'north street') stays the name."""
    first, _, rest = search.partition(" ")
    if first in DIRECTIONS and rest and rest not in STREET_TYPE_WORDS:
        return first, rest
    return "", search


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
        return next(self._containing(lat, lon), None)

    def all_containing(self, lat: float, lon: float) -> list[str]:
        return list(dict.fromkeys(self._containing(lat, lon)))

    def _containing(self, lat: float, lon: float):
        for name, (west, south, east, north), bands in self.items:
            if not (west <= lon <= east and south <= lat <= north):
                continue
            inside = False
            for x1, y1, x2, y2 in bands.get(math.floor(lat / self.BAND), ()):
                if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
                    inside = not inside
            if inside:
                yield name


def read_features(path: Path, with_id: bool = False):
    """(tags, geometry) per feature; (id, tags, geometry) with `with_id` (osmium's
    `--add-unique-id=type_id`: "w123", None without it)."""
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.lstrip("\x1e").strip()
            if line:
                feature = json.loads(line)
                if feature.get("geometry"):
                    if with_id:
                        yield feature.get("id"), feature["properties"] or {}, feature["geometry"]
                    else:
                        yield feature["properties"] or {}, feature["geometry"]


def poi_weight(tags: dict) -> float | None:
    """None when the feature is not a searchable point of interest. A Wikidata item makes any named
    feature one (a mall mapped only as `landuse=retail`) and marks it as known."""
    if any((k, tags.get(k)) in SKIP for k in tags):
        return None
    known = 0.6 if tags.get("wikidata") else None
    if not any(k in tags for k in POI_KEYS) and known is None:
        return None
    return max((w for (k, v), w in PROMINENT.items() if tags.get(k) == v), default=known or 0.2)


def names(tags: dict, *keys: str) -> list[str]:
    """Values of `keys`, `;`-lists split, without the main name."""
    found = [v.strip() for k in keys for v in (tags.get(k) or "").split(";")]
    return list(dict.fromkeys(v for v in found if v and v != tags.get("name")))


def route_names(ref: str | None) -> list[str]:
    """'MA 9;US 202' -> ['route 9', 'route 202', 'ma 9', 'us 202']: how people name numbered roads."""
    refs = [r.strip() for r in (ref or "").split(";") if r.strip()]
    numbers = [m.group(1) for r in refs if (m := re.search(r"(\d+[a-z]?)$", r.lower()))]
    return list(dict.fromkeys([f"route {n}" for n in numbers] + [r.lower() for r in refs]))


def categories(tags: dict) -> list[str]:
    return list(dict.fromkeys(w for (k, v), w in CATEGORIES.items() if tags.get(k) == v))


def area_words(*parts) -> str:
    """Canonical words of all parts, each once, in order."""
    words: list[str] = []
    for part in parts:
        for value in part if isinstance(part, (list, tuple, set)) else [part]:
            words.extend(canonical(value).split())
    return " ".join(dict.fromkeys(words))


class Containers:
    """Named campuses, hospitals, malls and airports, for the points inside them."""

    def __init__(self) -> None:
        self.areas = Boundaries()

    def add(self, tags: dict, geometry: dict) -> None:
        if geometry["type"] in ("Polygon", "MultiPolygon") and tags.get("name") \
                and any((k, tags.get(k)) in CONTAINERS for k in tags):
            if tags.get("landuse") == "retail" and not tags.get("wikidata"):
                return  # every strip of shops is landuse=retail; only known ones name their insides
            self.areas.add(" ; ".join([tags["name"], *names(tags, "short_name", "alt_name")]), geometry)

    def around(self, lat: float, lon: float, own: str) -> list[str]:
        return [part for label in self.areas.all_containing(lat, lon)
                for part in label.split(" ; ") if label.split(" ; ")[0] != own]


def build(features: Path, boundaries_path: Path | None, out: Path, agency: str, osm_timestamp: str,
          now: datetime, address_points: Path | None = None, address_source: str | None = None,
          core_bbox: list[float] | None = None, campus: Path | None = None,
          campus_crowd: list[Path] | None = None) -> dict:
    """`address_points` (scripts/address_points.py) add the house numbers OSM lacks: they come after
    OSM's own, so a number OSM has on a street keeps OSM's position, and take their city from the
    boundaries like every untagged address. Entries outside `core_bbox` (the routing area, where
    `places_bbox` reaches further to intercity stops) weigh less, so "umass campus center" stays in
    Amherst and does not turn into Worcester's UMass Memorial campuses.

    `campus` (config/campus/{agency}.json, scripts/campus_buildings.py) turns curated buildings into
    one entry each, with a stable id, their codes as aliases and their OSM entrances; OSM's own
    entries for the same building are folded into it, so "LGRT" no longer lists the tower twice.
    `campus_crowd` are saved `GET /v1/campus/entrances` answers with the riders' verdict per door."""
    bounds = Boundaries()
    if boundaries_path:
        for tags, geometry in read_features(boundaries_path):
            if tags.get("boundary") == "administrative" and tags.get("admin_level") == "8" and tags.get("name") \
                    and geometry["type"] in ("Polygon", "MultiPolygon"):
                bounds.add(tags["name"], geometry)

    containers = Containers()
    for tags, geometry in read_features(features):
        containers.add(tags, geometry)

    buildings = campus_mod.load_config(campus) if campus else []
    campuses = campus_mod.load_campuses(campus) if campus else []
    if buildings or campuses:
        campus_mod.resolve(buildings, read_features(features, with_id=True), now.date(), campuses)
    crowd_applied = campus_mod.apply_crowd(buildings, campus_mod.load_crowd(campus_crowd or [])) if buildings else 0
    building_names = {}
    for b in buildings:
        for label in b.names():
            building_names.setdefault(canonical(label), []).append(b)
    folded: dict[str, list[tuple[float, list[str]]]] = {}  # building id -> (weight, aliases) of OSM entries

    def building_of(name: str, lat: float, lon: float):
        return next((b for b in building_names.get(canonical(name), ())
                     if campus_mod.meters(lat, lon, b.lat, b.lon) <= campus_mod.MATCH_METERS), None)

    places, towns, streets, addresses, pois = [], [], {}, [], []
    for tags, geometry in read_features(features):
        lat, lon = representative(geometry)
        name = tags.get("name")
        if tags.get("place") in PLACES and name:
            places.append((name, lat, lon, PLACES[tags["place"]], names(tags, *ALIAS_KEYS)))
            if tags["place"] in TOWN_PLACES:
                towns.append((name, lat, lon))
            continue
        if tags.get("highway") and tags["highway"] not in NOT_STREETS and name \
                and geometry["type"] in ("LineString", "MultiLineString"):
            streets.setdefault(name, []).append((lat, lon, names(tags, "alt_name") + route_names(tags.get("ref"))))
            continue
        street = tags.get("addr:street") or tags.get("addr:place")
        if tags.get("addr:housenumber") and street:
            addresses.append((tags["addr:housenumber"], street, tags.get("addr:city"), tags.get("addr:postcode"), lat, lon))
        weight = poi_weight(tags) if name else None
        if weight is not None and buildings and (b := building_of(name, lat, lon)):
            folded.setdefault(b.id, []).append((weight, [name, *names(tags, *ALIAS_KEYS)]))
            continue
        if weight is not None:
            label = f'{tags["addr:housenumber"]} {street}' if tags.get("addr:housenumber") and street else None
            extra = containers.around(lat, lon, name) + categories(tags) + [tags.get("addr:postcode") or ""]
            pois.append((name, label, tags.get("addr:city"), lat, lon, weight, extra, names(tags, *ALIAS_KEYS)))
    osm_addresses = len(addresses)
    if address_points:
        for tags, geometry in read_features(address_points):
            if tags.get("addr:housenumber") and tags.get("addr:street") and geometry["type"] == "Point":
                lon, lat = geometry["coordinates"][:2]
                addresses.append((tags["addr:housenumber"], tags["addr:street"], None, tags.get("addr:postcode"),
                                  lat, lon))
    points_used = len(addresses) > osm_addresses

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
    if points_used and address_source:
        meta["address_source"] = address_source
    db.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
    db.executemany("INSERT INTO abbreviation VALUES (?, ?)", sorted(ABBREVIATIONS.items()))

    aliases_written = 0

    def insert(kind: int, name: str, detail: str | None, city: str | None, lat: float, lon: float,
               weight: float, extra: list[str] = (), aliases: list[str] = ()) -> int:
        nonlocal aliases_written
        if core_bbox and not (core_bbox[0] <= lon <= core_bbox[2] and core_bbox[1] <= lat <= core_bbox[3]):
            weight *= OUTSIDE_CORE_WEIGHT
        area = area_words(city, extra)
        row = (kind, name, detail, micro(lat), micro(lon), weight)
        sql = "INSERT INTO entry(kind, name, detail, lat, lon, weight, search, area) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        main = db.execute(sql, (*row, canonical(name), area)).lastrowid
        for alias in dict.fromkeys(canonical(a) for a in aliases):
            if alias and alias != canonical(name):
                db.execute(sql, (*row, alias, area))
                aliases_written += 1
        return main

    for name, lat, lon, weight, aliases in places:
        city = bounds.city(lat, lon)
        insert(KIND_PLACE, name, city if city != name else None, city if city != name else None, lat, lon, weight,
               aliases=aliases)

    # Addresses first: their postcodes go into the street entries' `area`.
    located = [(number, street, city_of(lat, lon, tagged_city), postcode, lat, lon)
               for number, street, tagged_city, postcode, lat, lon in addresses]
    postcodes: dict[tuple[str, str], set[str]] = {}
    for _, street, city, postcode, _, _ in located:
        if postcode:
            postcodes.setdefault((canonical(street), canonical(city)), set()).add(postcode.strip()[:5])
    town_points = {canonical(name): (lat, lon) for name, lat, lon in towns}

    # One street entry per name and city: the segment nearest the town's centre (where a searcher
    # most likely means, "Main Street, Northampton" is downtown), else nearest the mean of its segments.
    street_ids: dict[tuple[str, str | None], int] = {}
    by_city: dict[tuple[str, str | None], list[tuple[float, float]]] = {}
    street_aliases: dict[tuple[str, str | None], list[str]] = {}
    for name, segments in streets.items():
        for lat, lon, aliases in segments:
            key = (name, city_of(lat, lon, None))
            by_city.setdefault(key, []).append((lat, lon))
            street_aliases.setdefault(key, []).extend(aliases)
    for (name, city), segments in by_city.items():
        mlat, mlon = town_points.get(canonical(city)) or (sum(s[0] for s in segments) / len(segments),
                                                           sum(s[1] for s in segments) / len(segments))
        lat, lon = min(segments, key=lambda s: (s[0] - mlat) ** 2 + (s[1] - mlon) ** 2)
        key = (canonical(name), canonical(city))
        street_ids[key] = insert(KIND_STREET, name, city, city, lat, lon, 0.3, sorted(postcodes.get(key, ())),
                                 street_aliases[(name, city)])

    # A point is OSM's house when OSM has its number on a street of that name nearby, whatever city
    # each names: OSM's addr:city is often the postal village ("Florence"), the boundaries name the
    # town ("Northampton"). Utah's points put the grid direction before every name ("W Zaffre Hills
    # Ln") where OSM mostly has none, so a direction only one side has does not tell houses apart.
    osm_numbers: dict[tuple[str, str], list[tuple[float, float, bool]]] = {}
    for number, street, _, _, lat, lon in located[:osm_addresses]:
        direction, core = split_direction(canonical(street))
        for value in housenumbers(number):
            osm_numbers.setdefault((core, value.lower()), []).append((lat, lon, direction))
    undirected = {(split_direction(search)[1], city_key): street_id
                  for (search, city_key), street_id in street_ids.items() if not split_direction(search)[0]}

    def known_nearby(street: str, value: str, lat: float, lon: float) -> bool:
        direction, core = split_direction(canonical(street))
        scale = math.cos(math.radians(lat))
        return any((olat - lat) ** 2 + ((olon - lon) * scale) ** 2 < POINT_DUPLICATE_DEGREES ** 2
                   and (odirection == direction or not odirection or not direction)
                   for olat, olon, odirection in osm_numbers.get((core, value.lower()), ()))

    numbers, point_numbers, point_streets, point_duplicates = 0, 0, 0, 0
    directions: dict[int, set[str]] = {}  # street entry -> grid directions its points add to `area`
    for index, (number, street, city, _, lat, lon) in enumerate(located):
        from_points = index >= osm_addresses
        key = (canonical(street), canonical(city))
        street_id = street_ids.get(key)
        if from_points:
            values = [v for v in housenumbers(number) if not known_nearby(street, v, lat, lon)]
            point_duplicates += len(housenumbers(number)) - len(values)
            if not values:
                continue
            direction, core = split_direction(key[0])
            if street_id is None and direction and (core, key[1]) in undirected:
                street_id = undirected[(core, key[1])]  # "W Zaffre Hills Ln" is OSM's "Zaffre Hills Lane"
                directions.setdefault(street_id, set()).add(direction)
        if street_id is None:  # addressed but the street is outside the clip or unnamed there
            street_id = street_ids[key] = insert(KIND_STREET, street, city, city, lat, lon, 0.3,
                                                 sorted(postcodes.get(key, ())))
            point_streets += from_points
        for value in (values if from_points else housenumbers(number)):
            added = db.execute("INSERT OR IGNORE INTO housenumber VALUES (?, ?, ?, ?, ?)",
                               (street_id, value, micro(lat), micro(lon), cell(micro(lat), micro(lon)))).rowcount
            numbers += added
            point_numbers += added if from_points else 0
    for street_id, words in directions.items():  # "1450 w zaffre hills ln" then matches every word
        db.execute("""UPDATE entry SET area = trim(coalesce(area, '') || ' ' || ?)
                      WHERE kind = ? AND (name, detail) IS (SELECT name, detail FROM entry WHERE id = ?)""",
                   (" ".join(sorted(words)), KIND_STREET, street_id))

    for name, label, tagged_city, lat, lon, weight, extra, aliases in pois:
        city = city_of(lat, lon, tagged_city)
        detail = ", ".join(x for x in (label, city) if x) or None
        insert(KIND_POI, name, detail, city, lat, lon, weight, extra, aliases)

    if buildings:
        db.executescript("""
            CREATE TABLE building(id TEXT PRIMARY KEY, campus TEXT, campus_name TEXT, name TEXT, codes TEXT,
                                  lat INTEGER, lon INTEGER, status TEXT, osm TEXT, source TEXT, checked TEXT)
                                  WITHOUT ROWID;
            CREATE TABLE entrance(building TEXT, seq INTEGER, lat INTEGER, lon INTEGER, kind TEXT, name TEXT,
                                  level TEXT, routable INTEGER, connected INTEGER, verified TEXT, wheelchair TEXT,
                                  osm TEXT, source TEXT, checked TEXT, note TEXT, crowd TEXT, access TEXT,
                                  PRIMARY KEY(building, seq)) WITHOUT ROWID;
            CREATE TABLE entry_building(entry INTEGER PRIMARY KEY, building TEXT);
        """)
        db.execute("INSERT INTO meta VALUES ('campus_schema', ?)", (str(CAMPUS_SCHEMA_VERSION),))
        db.execute("INSERT INTO meta VALUES ('campus_crowd', ?)", (str(CAMPUS_CROWD_VERSION),))
        db.execute("INSERT INTO meta VALUES ('campus_access', ?)", (str(CAMPUS_ACCESS_VERSION),))
    for b in buildings:
        city = city_of(b.lat, b.lon, None)
        detail = ", ".join(x for x in (b.address, city) if x) or None
        found = folded.get(b.id, [])
        # A building only OSM knows keeps the weight and category words it had as a plain place.
        weight = max([poi_weight(b.tags) or 0.2 if b.tags else CAMPUS_BUILDING_WEIGHT, *(w for w, _ in found)])
        extra = [b.campus_name, *containers.around(b.lat, b.lon, b.name), "building", *categories(b.tags),
                 b.tags.get("addr:postcode") or ""]
        aliases = [*b.codes, *b.aliases, *(a for _, labels in found for a in labels)]
        first = insert(KIND_POI, b.name, detail, city, b.lat, b.lon, weight, extra, aliases)
        db.execute("INSERT INTO entry_building SELECT id, ? FROM entry WHERE id >= ?", (b.id, first))
        db.execute("INSERT INTO building VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (b.id, b.campus, b.campus_name, b.name, " ".join(b.codes), micro(b.lat), micro(b.lon), b.status,
                    b.osm, b.source, b.checked))
        db.executemany("INSERT INTO entrance VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       [(b.id, seq, micro(e.lat), micro(e.lon), e.kind, e.name, e.level, int(e.routable),
                         int(e.connected), e.verified, e.wheelchair, e.osm, e.source, e.checked, e.note, e.crowd,
                         e.access)
                        for seq, e in enumerate(b.entrances)])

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
            "housenumbers": numbers, "boundaries": len(bounds.items), "containers": len(containers.areas.items),
            "aliases": aliases_written,
            "address_points": {"source": address_source if points_used else None,
                               "read": len(addresses) - osm_addresses,
                               "housenumbers": point_numbers, "streets": point_streets,
                               "osm_nearby": point_duplicates},
            "city_sources": city_sources,
            "campus": {"buildings": len(buildings), "generated": sum(bool(b.tags) for b in buildings),
                       "per_campus": {c: sum(b.campus == c for b in buildings) for c in sorted({b.campus for b in buildings})},
                       "status": {s: sum(b.status == s for b in buildings) for s in ("checked", "mapped", "missing")},
                       "folded_osm_entries": sum(len(v) for v in folded.values()),
                       "entrances": sum(len(b.entrances) for b in buildings),
                       "crowd_verdicts": crowd_applied,
                       "warnings": [f"{x.id}: {w}" for x in (*campuses, *buildings) for w in x.warnings]}}


def stops_outside(gtfs: Path, box: list[float]) -> list[tuple[str, float, float]]:
    """Stops of the feed outside `box` (west, south, east, north): (name, lat, lon)."""
    west, south, east, north = box
    with zipfile.ZipFile(gtfs) as archive, archive.open("stops.txt") as raw:
        rows = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig"))
        located = [(r.get("stop_name", ""), float(r["stop_lat"]), float(r["stop_lon"])) for r in rows
                   if r.get("stop_lat") and r.get("stop_lon")]
    return [s for s in located if not (west <= s[2] <= east and south <= s[1] <= north)]


def pack_pattern(agency: str) -> re.Pattern[str]:
    """Names this script owns inside a release; nothing else is ever pruned."""
    return re.compile(rf"^{re.escape(agency)}-places-\d{{8}}-[0-9a-f]{{8}}\.tar\.xz$")


def sources(address_source: str | None) -> list[dict]:
    """Every data source in a pack, OSM first, with its license and attribution line."""
    listed = [{"name": "OpenStreetMap", "license": LICENSE, "attribution": ATTRIBUTION}]
    if address_source:
        source = ADDRESS_SOURCES[address_source]
        listed.append({"name": address_source, "license": source["license"], "attribution": source["attribution"]})
    return listed


def copyright_text(address_source: str | None) -> str:
    return COPYRIGHT + ("\n" + ADDRESS_SOURCES[address_source]["copyright"] if address_source else "")


def pack_address_source(pack: Path) -> str | None:
    db = sqlite3.connect(f"file:{pack}?mode=ro", uri=True)
    try:
        row = db.execute("SELECT value FROM meta WHERE key = 'address_source'").fetchone()
    finally:
        db.close()
    return row[0] if row else None


def describe(agency: str, pack: Path, base_url: str, unpacked_size: int, osm_timestamp: str,
             now: datetime, address_source: str | None = None) -> tuple[dict, str]:
    """Return places.json and the content-addressed asset name of `pack`. `license` and `attribution`
    cover every source (an SPDX expression, one line); `sources` lists them one by one."""
    digest = sha256_of(pack)
    name = f"{agency}-places-{now.astimezone(timezone.utc):%Y%m%d}-{digest[:8]}.tar.xz"
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "agency": agency,
        "format": FORMAT,
        "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "license": " AND ".join(s["license"] for s in sources(address_source)),
        "attribution": "; ".join(s["attribution"] for s in sources(address_source)),
        "sources": sources(address_source),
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
    build_cmd.add_argument("--addresses", type=Path, help="address points (scripts/address_points.py fetch)")
    build_cmd.add_argument("--address-source", choices=sorted(ADDRESS_SOURCES), help="where --addresses come from")
    build_cmd.add_argument("--core-bbox", type=lambda v: [float(x) for x in v.split(",")],
                           help="west,south,east,north of the routing area; entries outside weigh less")
    build_cmd.add_argument("--campus", type=Path, help="config/campus/{agency}.json (scripts/campus_buildings.py)")
    build_cmd.add_argument("--campus-crowd", type=Path, action="append", default=[],
                           help="saved GET /v1/campus/entrances answer (repeatable; missing files are skipped)")
    build_cmd.add_argument("--out", type=Path, required=True)

    copyright_cmd = sub.add_parser("copyright", help="write COPYRIGHT.txt; print the pack's address source")
    copyright_cmd.add_argument("--pack", type=Path, help="places.sqlite, for its address source")
    copyright_cmd.add_argument("--out", type=Path, required=True)

    describe_cmd = sub.add_parser("describe", help="write places.json and the renamed pack")
    describe_cmd.add_argument("--agency", required=True)
    describe_cmd.add_argument("--pack", type=Path, required=True)
    describe_cmd.add_argument("--base-url", required=True, help="https://github.com/{repo}/releases/download/{tag}")
    describe_cmd.add_argument("--unpacked-size", type=int, required=True)
    describe_cmd.add_argument("--osm-timestamp", default="")
    describe_cmd.add_argument("--address-source", default="", help="the pack's address source, if any")
    describe_cmd.add_argument("--out-dir", type=Path, required=True)

    coverage = sub.add_parser("coverage", help="warn about stops outside the agency's places or routing area")
    coverage.add_argument("--agency", required=True)
    coverage.add_argument("--config", type=Path, default=Path("config/routing.json"))
    coverage.add_argument("--gtfs", type=Path, required=True)

    prune = sub.add_parser("prune", help="print packs places.json no longer lists")
    prune.add_argument("--manifest", type=Path, required=True)
    prune.add_argument("--assets", type=Path, required=True, help="one asset name per line")

    args = parser.parse_args(argv)
    if args.command == "build":
        stats = build(args.features, args.boundaries, args.out, args.agency, args.osm_timestamp,
                      datetime.now(timezone.utc), args.addresses, args.address_source, args.core_bbox, args.campus,
                      args.campus_crowd)
        for warning in stats["campus"]["warnings"]:  # a GitHub annotation: a curated building lost its OSM data
            print(f"::warning::{args.agency}: {warning}")
        print(json.dumps(stats))
    elif args.command == "copyright":
        source = pack_address_source(args.pack) if args.pack else None
        args.out.write_text(copyright_text(source), encoding="utf-8")
        print(source or "")
    elif args.command == "coverage":
        agency = {a["id"]: a for a in json.loads(args.config.read_text(encoding="utf-8"))["agencies"]}[args.agency]
        for key, area in (("places_bbox", "places"), ("bbox", "routing")):
            missing = stops_outside(args.gtfs, agency.get(key) or agency["bbox"])
            for name, lat, lon in missing:  # a GitHub annotation: search or street routing misses this stop's area
                print(f"::warning::{args.agency}: stop {name!r} ({lat:.5f}, {lon:.5f}) is outside {key}")
            if not missing:
                print(f"{args.agency}: every stop is inside the {area} area")
    elif args.command == "describe":
        manifest, name = describe(args.agency, args.pack, args.base_url, args.unpacked_size, args.osm_timestamp,
                                  datetime.now(timezone.utc), args.address_source or None)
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

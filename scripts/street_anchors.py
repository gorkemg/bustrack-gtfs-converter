"""Street anchors: a point on the nearest drivable street for each stop (schema 1.7).

Apps load Apple's Look Around for a stop with `MKLookAroundSceneRequest`, which
only searches a few metres around the coordinate it is given. Look Around is
recorded from cars on the street, while GTFS puts a stop at the curb, in the
waiting area or in a bus loop, often 10-30 m away. Measured on 2026-12-23:
Haigis Mall, Integrative Learning Center and Fine Arts Center (UMass) have no
scene at the GTFS point but do 15-50 m away on the street. See
bustrack-iOS docs/look-around.md.

This module derives one additive table from OpenStreetMap only:

  stop_street_anchors   stop_id, anchor_lat, anchor_lon, distance_m, highway

The anchor is the closest point on the centre line of a drivable OSM way, at
most `MAX_DISTANCE_M` from the stop. A stop without a drivable street that
close has no row, and the app asks at the GTFS point only.

The anchors must never be derived from Apple data (for example by probing
Look Around around a stop and storing where a scene was found): Apple's
licence forbids building a database from its map data. OSM ways are our own
input, so this table is ODbL data; the pack carries the notice in
app_metadata (`street_anchors_license`, `street_anchors_attribution`).

Manual anchors: where the GTFS point is far from the real stop (Fine Arts
Center: the shelter is about 40 m north-west of it), `config/street_anchor_overrides.json`
gives the real position by hand, per agency and stop_id. Like a GTFS point,
it is snapped to the closest drivable street within 40 m (or used as given
when there is none) and stored with `highway` "manual". Every entry names
its `source`, which must be "osm" (a point on an OSM way), "aerial" (public
orthophotos such as MassGIS or UGRC) or "local" (own knowledge of the place).
A point read off Apple Maps or found by probing Look Around is never allowed:
that would again be a database derived from Apple map data. Overrides may be
up to MAX_OVERRIDE_DISTANCE_M from the stop; an entry whose stop_id is no
longer in the feed is reported and skipped.

Input: the agency's OSM clip filtered to `w/highway` and exported with
`osmium export -f geojsonseq` (tags become GeoJSON properties). Without that
file the table is created empty, so clients see the same schema either way.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

TABLE = "stop_street_anchors"
MAX_DISTANCE_M = 40.0
MAX_OVERRIDE_DISTANCE_M = 100.0
MANUAL_HIGHWAY = "manual"
OVERRIDE_SOURCES = frozenset({"osm", "aerial", "local"})
LICENSE = "ODbL-1.0"
ATTRIBUTION = "© OpenStreetMap contributors"
METRES_PER_DEGREE = 111_320.0
# Grid cell of the segment index, in degrees of latitude (about 55 m). Longitude
# cells use the same size in degrees; at 40-42° N that is about 42 m wide.
CELL_DEG = 0.0005

# Streets a Look Around car can drive. Motorways are left out on purpose: no
# stop is on one, but a stop on a frontage road would otherwise snap to it.
DRIVABLE_HIGHWAYS = frozenset({
    "trunk", "trunk_link", "primary", "primary_link", "secondary", "secondary_link",
    "tertiary", "tertiary_link", "unclassified", "residential", "living_street",
    "service", "road",
})
# Service roads that are not streets: Apple does not record parking lots or driveways.
EXCLUDED_SERVICE = frozenset({"parking_aisle", "driveway", "drive-through", "emergency_access"})
NO_ACCESS = frozenset({"no"})
# Most specific mode first: a `motorcar=yes` overrides `access=no`.
ACCESS_KEYS = ("motorcar", "motor_vehicle", "vehicle", "access")
# Stops (0, empty) and stations (1) get anchors; entrances, nodes and boarding areas do not.
ANCHORED_LOCATION_TYPES = frozenset({None, "", "0", "1", 0, 1})


def is_drivable(tags: dict) -> bool:
    """True for a way a car may drive on: a street class, not a parking aisle, bus lane or tunnel.

    Private roads count: campus roads are often `access=private` and Apple
    records some of them (Presidents Drive at Haigis Mall).
    """
    if tags.get("highway") not in DRIVABLE_HIGHWAYS:
        return False
    if tags.get("service") in EXCLUDED_SERVICE or tags.get("area") == "yes":
        return False
    if tags.get("tunnel") not in (None, "no"):
        return False
    for key in ACCESS_KEYS:
        value = tags.get(key)
        if value is not None:
            return value not in NO_ACCESS
    return True


@dataclass(frozen=True)
class Road:
    highway: str
    points: tuple[tuple[float, float], ...]  # (lat, lon)


@dataclass(frozen=True)
class Anchor:
    stop_id: str
    lat: float
    lon: float
    distance_m: float
    highway: str


def _lines(geometry: dict) -> Iterator[list]:
    kind, coordinates = geometry.get("type"), geometry.get("coordinates") or []
    if kind == "LineString":
        yield coordinates
    elif kind in ("MultiLineString", "Polygon"):
        yield from coordinates
    elif kind == "MultiPolygon":
        for polygon in coordinates:
            yield from polygon


def roads_from_features(features: Iterable[dict]) -> Iterator[Road]:
    """Drivable roads from GeoJSON features (osmium export: tags are the properties)."""
    for feature in features:
        tags = feature.get("properties") or {}
        if not is_drivable(tags):
            continue
        for line in _lines(feature.get("geometry") or {}):
            points = tuple((float(lat), float(lon)) for lon, lat, *_ in line)
            if len(points) >= 2:
                yield Road(tags["highway"], points)


def load_roads(path: Path) -> Iterator[Road]:
    """Stream an `osmium export -f geojsonseq` file (records may start with the RS character).

    Lazy on purpose: a state's streets do not fit in memory as Python objects,
    and RoadIndex keeps only the segments near a stop.
    """
    with path.open(encoding="utf-8") as handle:
        features = (json.loads(line) for line in (raw.strip().lstrip("\x1e") for raw in handle) if line)
        yield from roads_from_features(features)


def osmium_filter() -> str:
    """`osmium tags-filter` expression that keeps only the street classes considered here."""
    return "w/highway=" + ",".join(sorted(DRIVABLE_HIGHWAYS))


@dataclass(frozen=True)
class Override:
    stop_id: str
    lat: float
    lon: float
    source: str
    note: str


def parse_overrides(payload: object, agency: str) -> list[Override]:
    """The agency's entries of `config/street_anchor_overrides.json`; raises ValueError on a bad entry."""
    if not isinstance(payload, dict):
        raise ValueError("street anchor overrides must be an object keyed by agency id")
    entries = payload.get(agency, [])
    if not isinstance(entries, list):
        raise ValueError(f"street anchor overrides for {agency} must be a list")
    overrides, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"{agency}: override entries must be objects")
        stop_id, source, note = entry.get("stop_id"), entry.get("source"), entry.get("note", "")
        try:
            lat, lon = float(entry["lat"]), float(entry["lon"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"{agency}: override {stop_id!r} needs numeric lat and lon") from error
        if not isinstance(stop_id, str) or not stop_id:
            raise ValueError(f"{agency}: override without stop_id")
        if stop_id in seen:
            raise ValueError(f"{agency}: duplicate override for stop {stop_id}")
        if source not in OVERRIDE_SOURCES:
            raise ValueError(f"{agency}: override {stop_id} has source {source!r}; allowed: {sorted(OVERRIDE_SOURCES)} "
                             "(never Apple Maps or Look Around)")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError(f"{agency}: override {stop_id} is outside WGS84")
        seen.add(stop_id)
        overrides.append(Override(stop_id, lat, lon, source, str(note)))
    return overrides


def load_overrides(path: Path, agency: str) -> list[Override]:
    if not path.is_file():
        return []
    return parse_overrides(json.loads(path.read_text(encoding="utf-8")), agency)


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Equirectangular distance; exact enough below a few hundred metres."""
    dx = (lon2 - lon1) * METRES_PER_DEGREE * math.cos(math.radians((lat1 + lat2) / 2))
    dy = (lat2 - lat1) * METRES_PER_DEGREE
    return math.hypot(dx, dy)


class RoadIndex:
    """Uniform grid over road segments for nearest-point queries."""

    def __init__(self, roads: Iterable[Road], near: set[tuple[int, int]] | None = None) -> None:
        """`near` (see `cells_near`) keeps only segments in those cells; None keeps all."""
        self._cells: dict[tuple[int, int], list[tuple[float, float, float, float, str]]] = defaultdict(list)
        self.segments = 0
        for road in roads:
            for (lat1, lon1), (lat2, lon2) in zip(road.points, road.points[1:]):
                segment = (lat1, lon1, lat2, lon2, road.highway)
                kept = False
                for row in range(_cell(min(lat1, lat2)), _cell(max(lat1, lat2)) + 1):
                    for col in range(_cell(min(lon1, lon2)), _cell(max(lon1, lon2)) + 1):
                        if near is None or (row, col) in near:
                            self._cells[(row, col)].append(segment)
                            kept = True
                self.segments += kept

    def nearest(self, lat: float, lon: float, max_distance_m: float = MAX_DISTANCE_M) -> tuple[float, float, float, str] | None:
        """(lat, lon, distance in metres, highway) of the closest point on a road, or None beyond the limit."""
        metres_per_lon = METRES_PER_DEGREE * math.cos(math.radians(lat))
        reach_lat = max_distance_m / METRES_PER_DEGREE
        reach_lon = max_distance_m / max(metres_per_lon, 1.0)
        best: tuple[float, float, float, str] | None = None
        seen: set[int] = set()
        for row in range(_cell(lat - reach_lat), _cell(lat + reach_lat) + 1):
            for col in range(_cell(lon - reach_lon), _cell(lon + reach_lon) + 1):
                for segment in self._cells.get((row, col), ()):
                    if id(segment) in seen:
                        continue
                    seen.add(id(segment))
                    lat1, lon1, lat2, lon2, highway = segment
                    # Local plane in metres around the stop; exact enough below 100 m.
                    ax, ay = (lon1 - lon) * metres_per_lon, (lat1 - lat) * METRES_PER_DEGREE
                    bx, by = (lon2 - lon) * metres_per_lon, (lat2 - lat) * METRES_PER_DEGREE
                    dx, dy = bx - ax, by - ay
                    length2 = dx * dx + dy * dy
                    t = 0.0 if length2 == 0 else min(1.0, max(0.0, -(ax * dx + ay * dy) / length2))
                    px, py = ax + t * dx, ay + t * dy
                    distance = math.hypot(px, py)
                    if distance <= max_distance_m and (best is None or distance < best[2]):
                        best = (lat + py / METRES_PER_DEGREE, lon + px / metres_per_lon, distance, highway)
        return best


def _cell(value: float) -> int:
    return math.floor(value / CELL_DEG)


def cells_near(points: Iterable[tuple[float, float]], max_distance_m: float = MAX_DISTANCE_M) -> set[tuple[int, int]]:
    """Every grid cell a `nearest(lat, lon, max_distance_m)` query for these points can read."""
    cells = set()
    for lat, lon in points:
        reach_lat = max_distance_m / METRES_PER_DEGREE
        reach_lon = max_distance_m / max(METRES_PER_DEGREE * math.cos(math.radians(lat)), 1.0)
        for row in range(_cell(lat - reach_lat), _cell(lat + reach_lat) + 1):
            for col in range(_cell(lon - reach_lon), _cell(lon + reach_lon) + 1):
                cells.add((row, col))
    return cells


def compute_anchors(stops: Iterable[tuple[str, float, float]], index: RoadIndex,
                    max_distance_m: float = MAX_DISTANCE_M) -> list[Anchor]:
    anchors = []
    for stop_id, lat, lon in stops:
        hit = index.nearest(lat, lon, max_distance_m)
        if hit is not None:
            anchor_lat, anchor_lon, distance, highway = hit
            anchors.append(Anchor(stop_id, round(anchor_lat, 7), round(anchor_lon, 7), round(distance, 1), highway))
    return anchors


def read_stops(connection: sqlite3.Connection) -> list[tuple[str, float, float]]:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(stops)")}
    location = "location_type" if "location_type" in columns else "NULL"
    stops = []
    for stop_id, lat, lon, location_type in connection.execute(
        f"SELECT stop_id, stop_lat, stop_lon, {location} FROM stops"
    ):
        if stop_id is None or lat is None or lon is None or location_type not in ANCHORED_LOCATION_TYPES:
            continue
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            continue
        if -90 <= lat <= 90 and -180 <= lon <= 180 and (lat, lon) != (0.0, 0.0):
            stops.append((str(stop_id), lat, lon))
    return stops


def create_street_anchor_table(connection: sqlite3.Connection) -> None:
    connection.execute(f"DROP TABLE IF EXISTS {TABLE}")
    connection.execute(
        f"CREATE TABLE {TABLE} (stop_id TEXT PRIMARY KEY, anchor_lat REAL NOT NULL, "
        "anchor_lon REAL NOT NULL, distance_m REAL NOT NULL, highway TEXT NOT NULL)"
    )


def build_street_anchors(connection: sqlite3.Connection, roads: Iterable[Road] | None,
                         osm_timestamp: str = "", overrides: Iterable[Override] = ()) -> dict:
    """(Re)create the table; `roads=None` means no OSM input, which leaves only the overrides.

    Returns counts plus `missing` (stop ids without an anchor) and `override_problems`
    (overrides that were skipped, with the reason) for the build summary.
    """
    stops = read_stops(connection)
    overrides = list(overrides)
    points = [(lat, lon) for _, lat, lon in stops] + [(o.lat, o.lon) for o in overrides]
    index = RoadIndex(roads or (), near=cells_near(points))
    anchors = {anchor.stop_id: anchor for anchor in compute_anchors(stops, index)}
    computed = len(anchors)
    positions = {stop_id: (lat, lon) for stop_id, lat, lon in stops}
    problems, manual = [], 0
    for override in overrides:
        position = positions.get(override.stop_id)
        if position is None:
            problems.append(f"{override.stop_id}: not a stop in this feed")
            continue
        if distance_m(*position, override.lat, override.lon) > MAX_OVERRIDE_DISTANCE_M:
            problems.append(f"{override.stop_id}: {distance_m(*position, override.lat, override.lon):.0f} m from the stop "
                            f"(limit {MAX_OVERRIDE_DISTANCE_M:.0f} m)")
            continue
        snapped = index.nearest(override.lat, override.lon)
        lat, lon = (snapped[0], snapped[1]) if snapped else (override.lat, override.lon)
        distance = distance_m(*position, lat, lon)
        if distance > MAX_OVERRIDE_DISTANCE_M:
            lat, lon, distance = override.lat, override.lon, distance_m(*position, override.lat, override.lon)
        anchors[override.stop_id] = Anchor(override.stop_id, round(lat, 7), round(lon, 7), round(distance, 1),
                                           MANUAL_HIGHWAY)
        manual += 1
    with connection:
        create_street_anchor_table(connection)
        connection.executemany(
            f"INSERT INTO {TABLE} VALUES (?, ?, ?, ?, ?)",
            [(a.stop_id, a.lat, a.lon, a.distance_m, a.highway) for a in anchors.values()],
        )
        if computed:
            metadata = [("street_anchors_license", LICENSE), ("street_anchors_attribution", ATTRIBUTION)]
            if osm_timestamp:
                metadata.append(("street_anchors_osm_timestamp", osm_timestamp))
            connection.executemany("INSERT OR REPLACE INTO app_metadata (key, value) VALUES (?, ?)", metadata)
    missing = sorted(stop_id for stop_id in positions if stop_id not in anchors)
    return {"stops": len(stops), "anchors": len(anchors), "manual": manual, "segments": index.segments,
            "missing": missing, "override_problems": problems}


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("osmium-filter", help="print the osmium tags-filter expression for drivable streets")
    args = parser.parse_args()
    if args.command == "osmium-filter":
        print(osmium_filter())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

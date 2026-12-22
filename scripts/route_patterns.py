"""Route patterns and simplified shapes (schema 1.6).

`canonical_route_stops` merges every trip of a route and direction into one
superset line. That is the right axis for progress, but it hides which stop
sequences actually run: PVTA R44 has 25 patterns in one direction, and a short
turn ("to Haigis Mall") looks like any other trip. Clients that want to label
short turns, draw one line per variant or pick the map line had to scan all
trips on the device.

This module derives four additive tables:

  route_patterns        one row per distinct (route_id, direction_id, ordered
                        stop_ids, shape_id): first/terminal stop, stop and trip
                        counts, most common headsign and is_primary
  route_pattern_stops   the ordered stops of each pattern
  trip_patterns         trip_id -> pattern_id, one row per trip
  shape_simplified      one encoded polyline per shape_id used by a pattern

Rules (see README, "Route patterns"):
  * the pattern key includes shape_id, so every pattern has exactly one shape;
    a stop sequence served with two shapes becomes two patterns. Trips without
    a shape get shape_id NULL.
  * pattern_id = "<route_id>:<direction_id>:<12 hex of sha1(key)>", stable
    across builds as long as the stop sequence and shape do not change.
  * is_primary = 1 for exactly one pattern per (route_id, direction_id): the
    most trips over the whole feed, ties broken by the smaller pattern_id. A
    map that draws one line per route and direction uses the primary
    pattern's shape; which patterns run on a given day comes from
    trip_patterns joined with the calendar.
  * shape_simplified keeps the raw `shapes` table untouched. Polylines use the
    Google encoded polyline format (precision 5, lat before lon) after
    Douglas-Peucker with SHAPE_TOLERANCE_M.
"""

from __future__ import annotations

import hashlib
import math
import sqlite3
from collections import Counter, defaultdict

PATTERN_TABLES = ("route_patterns", "route_pattern_stops", "trip_patterns", "shape_simplified")
SHAPE_TOLERANCE_M = 5.0
POLYLINE_PRECISION = 5


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def pattern_id_for(route_id: str, direction_id: int, stop_ids: list[str], shape_id: str | None) -> str:
    key = "\x1f".join([route_id, str(direction_id), shape_id or "", *stop_ids])
    return f"{route_id}:{direction_id}:{hashlib.sha1(key.encode('utf-8')).hexdigest()[:12]}"


def douglas_peucker(points: list[tuple[float, float]], tolerance_m: float) -> list[int]:
    """Indices of the (lat, lon) points kept by Douglas-Peucker on a local equirectangular projection."""
    if len(points) < 3 or tolerance_m <= 0:
        return list(range(len(points)))
    lat0 = math.radians(sum(lat for lat, _ in points) / len(points))
    xy = [(math.radians(lon) * math.cos(lat0) * 6371000.0, math.radians(lat) * 6371000.0) for lat, lon in points]
    keep = {0, len(points) - 1}
    stack = [(0, len(points) - 1)]
    while stack:
        start, end = stack.pop()
        (x1, y1), (x2, y2) = xy[start], xy[end]
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        worst, worst_index = 0.0, -1
        for index in range(start + 1, end):
            px, py = xy[index]
            distance = math.hypot(px - x1, py - y1) if length == 0 else abs(dy * px - dx * py + x2 * y1 - y2 * x1) / length
            if distance > worst:
                worst, worst_index = distance, index
        if worst_index >= 0 and worst > tolerance_m:
            keep.add(worst_index)
            stack.append((start, worst_index))
            stack.append((worst_index, end))
    return sorted(keep)


def encode_polyline(points: list[tuple[float, float]], precision: int = POLYLINE_PRECISION) -> str:
    """Google encoded polyline of (lat, lon) points."""
    factor = 10**precision
    output: list[str] = []
    previous_lat = previous_lon = 0
    for lat, lon in points:
        lat_e, lon_e = int(round(lat * factor)), int(round(lon * factor))
        for delta in (lat_e - previous_lat, lon_e - previous_lon):
            value = ~(delta << 1) if delta < 0 else delta << 1
            while value >= 0x20:
                output.append(chr((0x20 | (value & 0x1F)) + 63))
                value >>= 5
            output.append(chr(value + 63))
        previous_lat, previous_lon = lat_e, lon_e
    return "".join(output)


def decode_polyline(encoded: str, precision: int = POLYLINE_PRECISION) -> list[tuple[float, float]]:
    factor = 10**precision
    points: list[tuple[float, float]] = []
    index = lat = lon = 0
    while index < len(encoded):
        deltas = []
        for _ in range(2):
            shift = result = 0
            while True:
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            deltas.append(~(result >> 1) if result & 1 else result >> 1)
        lat += deltas[0]
        lon += deltas[1]
        points.append((lat / factor, lon / factor))
    return points


def _iter_trips(connection: sqlite3.Connection):
    """(route_id, direction_id, trip_id, headsign, shape_id, ordered stop_ids), one trip at a time."""
    trip_columns = _columns(connection, "trips")
    direction_sql = 'COALESCE(t."direction_id", 0)' if "direction_id" in trip_columns else "0"
    headsign_sql = "COALESCE(t.\"trip_headsign\", '')" if "trip_headsign" in trip_columns else "''"
    shape_sql = "NULLIF(TRIM(t.\"shape_id\"), '')" if "shape_id" in trip_columns else "NULL"
    query = (
        f'SELECT t."route_id", {direction_sql}, t."trip_id", {headsign_sql}, {shape_sql}, st."stop_id" '
        'FROM "trips" AS t JOIN "stop_times" AS st ON st."trip_id" = t."trip_id" '
        'WHERE t."route_id" IS NOT NULL AND st."stop_id" IS NOT NULL '
        'ORDER BY t."trip_id", st."stop_sequence"'
    )
    current = None
    for route_id, direction_id, trip_id, headsign, shape_id, stop_id in connection.execute(query):
        trip_id = str(trip_id)
        if current is None or current[2] != trip_id:
            if current is not None:
                yield current
            current = (str(route_id), int(direction_id), trip_id, str(headsign or ""), None if shape_id is None else str(shape_id), [])
        current[5].append(str(stop_id))
    if current is not None:
        yield current


def _create_tables(connection: sqlite3.Connection) -> None:
    for table in PATTERN_TABLES:
        connection.execute(f'DROP TABLE IF EXISTS "{table}"')
    connection.execute(
        "CREATE TABLE route_patterns ("
        "pattern_id TEXT PRIMARY KEY, route_id TEXT NOT NULL, direction_id INTEGER NOT NULL, shape_id TEXT, "
        "first_stop_id TEXT NOT NULL, terminal_stop_id TEXT NOT NULL, stop_count INTEGER NOT NULL, "
        "trip_count INTEGER NOT NULL, headsign TEXT NOT NULL, is_primary INTEGER NOT NULL)"
    )
    connection.execute("CREATE INDEX idx_route_patterns_route_direction ON route_patterns(route_id, direction_id)")
    connection.execute(
        "CREATE TABLE route_pattern_stops (pattern_id TEXT NOT NULL, stop_sequence INTEGER NOT NULL, "
        "stop_id TEXT NOT NULL, PRIMARY KEY (pattern_id, stop_sequence))"
    )
    connection.execute("CREATE TABLE trip_patterns (trip_id TEXT PRIMARY KEY, pattern_id TEXT NOT NULL)")
    connection.execute("CREATE INDEX idx_trip_patterns_pattern_id ON trip_patterns(pattern_id)")
    connection.execute(
        "CREATE TABLE shape_simplified (shape_id TEXT PRIMARY KEY, tolerance_m REAL NOT NULL, "
        "point_count INTEGER NOT NULL, polyline TEXT NOT NULL)"
    )


def _simplified_shapes(connection: sqlite3.Connection, shape_ids: set[str], tolerance_m: float) -> list[tuple[str, float, int, str]]:
    if not shape_ids or not _table_exists(connection, "shapes"):
        return []
    required = {"shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"}
    if not required <= _columns(connection, "shapes"):
        return []
    points: dict[str, list[tuple[float, float]]] = defaultdict(list)
    query = 'SELECT "shape_id", "shape_pt_lat", "shape_pt_lon" FROM "shapes" ORDER BY "shape_id", CAST("shape_pt_sequence" AS REAL)'
    for shape_id, lat, lon in connection.execute(query):
        shape_id = str(shape_id)
        if shape_id not in shape_ids:
            continue
        try:
            points[shape_id].append((float(lat), float(lon)))
        except (TypeError, ValueError):
            continue
    rows = []
    for shape_id in sorted(points):
        coordinates = points[shape_id]
        if len(coordinates) < 2:
            continue
        kept = [coordinates[index] for index in douglas_peucker(coordinates, tolerance_m)]
        rows.append((shape_id, tolerance_m, len(kept), encode_polyline(kept)))
    return rows


def build_route_patterns(connection: sqlite3.Connection, tolerance_m: float = SHAPE_TOLERANCE_M) -> dict[str, int]:
    """Create the schema 1.6 tables and return row counts."""
    patterns: dict[str, dict] = {}
    trip_rows: list[tuple[str, str]] = []
    for route_id, direction_id, trip_id, headsign, shape_id, stop_ids in _iter_trips(connection):
        pattern_id = pattern_id_for(route_id, direction_id, stop_ids, shape_id)
        pattern = patterns.get(pattern_id)
        if pattern is None:
            pattern = patterns[pattern_id] = {
                "route_id": route_id, "direction_id": direction_id, "shape_id": shape_id,
                "stop_ids": stop_ids, "trips": 0, "headsigns": Counter(),
            }
        pattern["trips"] += 1
        pattern["headsigns"][headsign] += 1
        trip_rows.append((trip_id, pattern_id))

    primary: dict[tuple[str, int], str] = {}
    for pattern_id in sorted(patterns):
        pattern = patterns[pattern_id]
        group = (pattern["route_id"], pattern["direction_id"])
        best = primary.get(group)
        if best is None or pattern["trips"] > patterns[best]["trips"]:
            primary[group] = pattern_id

    _create_tables(connection)
    primary_ids = set(primary.values())
    pattern_rows, stop_rows = [], []
    for pattern_id in sorted(patterns):
        pattern = patterns[pattern_id]
        stops = pattern["stop_ids"]
        # Most common headsign; ties resolve to the alphabetically first for stable output.
        headsign = min(pattern["headsigns"].items(), key=lambda item: (-item[1], item[0]))[0]
        pattern_rows.append((
            pattern_id, pattern["route_id"], pattern["direction_id"], pattern["shape_id"], stops[0], stops[-1],
            len(stops), pattern["trips"], headsign, 1 if pattern_id in primary_ids else 0,
        ))
        stop_rows.extend((pattern_id, sequence, stop_id) for sequence, stop_id in enumerate(stops))
    connection.executemany("INSERT INTO route_patterns VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", pattern_rows)
    connection.executemany("INSERT INTO route_pattern_stops VALUES (?, ?, ?)", stop_rows)
    connection.executemany("INSERT INTO trip_patterns VALUES (?, ?)", trip_rows)

    shape_ids = {pattern["shape_id"] for pattern in patterns.values() if pattern["shape_id"]}
    shape_rows = _simplified_shapes(connection, shape_ids, tolerance_m)
    connection.executemany("INSERT INTO shape_simplified VALUES (?, ?, ?, ?)", shape_rows)
    connection.commit()
    return {
        "patterns": len(pattern_rows),
        "primary": len(primary_ids),
        "trips": len(trip_rows),
        "pattern_stops": len(stop_rows),
        "shapes": len(shape_rows),
    }

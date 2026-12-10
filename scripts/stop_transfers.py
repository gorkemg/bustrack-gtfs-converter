"""Transfer options per stop (schema 1.4).

GTFS says which lines call at a stop (stop_times x trips), but not which other
stops are a short walk away: `transfers.txt` is practically empty for PVTA and
UTA, and rail stations are not linked to the bus bays beside them. This module
derives three additive tables so every client (iOS, Android, console) shows
the same transfer badges without repeating the rules:

  stop_lines                  lines (route + direction) calling at each stop,
                              with boardable departures in a reference week
  stop_transfers              stop pairs within walking distance
  canonical_route_transfers   per canonical route stop, the other lines a rider
                              can switch to there, with a display role

Rules (see README, "Transfers"):
  * hard transfer: same stop, or same GTFS parent_station
  * soft transfer: another stop within `bus_radius_m`, or within
    `rail_radius_m` when either stop is served by rail
  * transfers.txt type 3 removes a pair, type 2 sets min_transfer_secs
  * only boardable calls count (pickup_type != 1, not the trip's last stop)
  * the route's own family (same short name, or `family_pattern` variants such
    as B43E for B43) and `exclude_routes` (helper or garage trips) are skipped
  * a line reachable at several consecutive stops is `best` only at the stop
    with the shortest walk (earliest on ties) and `along` elsewhere; lines
    below `min_departures_per_week` are `rare`

Walks are estimates (crow-fly x WALK_DETOUR at WALK_SPEED_MPS) until the
street-graph walks from the MOTIS job are wired in (`walk_source`).
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

WALK_DETOUR = 1.3
WALK_SPEED_MPS = 1.2
REFERENCE_WEEKS = 4
GRID_DEGREES = 0.005  # ~555 m north-south; one neighbouring cell covers MAX_RADIUS_M
MAX_RADIUS_M = 500
ROLE_BEST, ROLE_ALONG, ROLE_RARE = "best", "along", "rare"


@dataclass(frozen=True)
class TransferConfig:
    bus_radius_m: int = 150
    rail_radius_m: int = 400
    family_pattern: str = ""
    exclude_routes: tuple[str, ...] = field(default_factory=tuple)
    min_departures_per_week: int = 5


def parse_transfer_config(agency_config: dict | None) -> TransferConfig:
    """Validate the optional `transfers` block of an agencies.json entry."""
    raw = (agency_config or {}).get("transfers") or {}
    if not isinstance(raw, dict):
        raise ValueError("transfers must be an object")
    unknown = set(raw) - {"bus_radius_m", "rail_radius_m", "family_pattern", "exclude_routes", "min_departures_per_week"}
    if unknown:
        raise ValueError(f"unknown transfers keys: {sorted(unknown)}")
    config = TransferConfig(
        bus_radius_m=int(raw.get("bus_radius_m", TransferConfig.bus_radius_m)),
        rail_radius_m=int(raw.get("rail_radius_m", TransferConfig.rail_radius_m)),
        family_pattern=str(raw.get("family_pattern", "")),
        exclude_routes=tuple(str(pattern) for pattern in raw.get("exclude_routes", [])),
        min_departures_per_week=int(raw.get("min_departures_per_week", TransferConfig.min_departures_per_week)),
    )
    if not 0 < config.bus_radius_m <= config.rail_radius_m <= MAX_RADIUS_M:
        raise ValueError(f"transfers radii must satisfy 0 < bus <= rail <= {MAX_RADIUS_M}")
    if config.min_departures_per_week < 0:
        raise ValueError("min_departures_per_week must not be negative")
    for pattern in (config.family_pattern, *config.exclude_routes):
        if pattern:
            try:
                re.compile(pattern)
            except re.error as error:
                raise ValueError(f"invalid transfers pattern {pattern!r}: {error}") from error
    if config.family_pattern and re.compile(config.family_pattern).groups < 1:
        raise ValueError("family_pattern needs a capture group for the base name")
    return config


def is_rail(route_type: int | None) -> bool:
    """GTFS basic and extended route types that run on rails."""
    if route_type is None:
        return False
    return (
        route_type in (0, 1, 2, 5, 7, 12)
        or 100 <= route_type < 200
        or 400 <= route_type < 500
        or 900 <= route_type < 1000
    )


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi, d_lambda = phi2 - phi1, math.radians(lon2 - lon1)
    h = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(h)))


def estimate_walk(distance_m: float) -> tuple[int, int]:
    walk_m = round(distance_m * WALK_DETOUR)
    return walk_m, round(walk_m / WALK_SPEED_MPS)


def family_key(short_name: str, route_id: str, pattern: re.Pattern[str] | None) -> str:
    name = (short_name or "").strip() or route_id
    if pattern is not None:
        match = pattern.fullmatch(name)
        if match and match.group(1):
            return match.group(1)
    return name


def natural_key(text: str) -> tuple:
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text or ""))


# --- service calendar -------------------------------------------------------

def _parse_day(value) -> date | None:
    try:
        return datetime.strptime(str(value).strip(), "%Y%m%d").date()
    except (TypeError, ValueError):
        return None


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def load_service_calendar(connection: sqlite3.Connection):
    """Return (weekly rules, exceptions) keyed by service_id."""
    rules: dict[str, tuple[tuple[bool, ...], date | None, date | None]] = {}
    if _table_exists(connection, "calendar"):
        days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        if set(days) <= _table_columns(connection, "calendar"):
            for row in connection.execute(
                "SELECT service_id, " + ", ".join(days) + ", start_date, end_date FROM calendar"
            ):
                flags = tuple(str(value).strip() == "1" for value in row[1:8])
                rules[str(row[0])] = (flags, _parse_day(row[8]), _parse_day(row[9]))
    exceptions: dict[date, dict[str, int]] = defaultdict(dict)
    if _table_exists(connection, "calendar_dates"):
        for service_id, day, exception_type in connection.execute(
            "SELECT service_id, date, exception_type FROM calendar_dates"
        ):
            parsed = _parse_day(day)
            if parsed is not None:
                exceptions[parsed][str(service_id)] = int(str(exception_type).strip() or 0)
    return rules, exceptions


def service_mask(service_id: str, week: list[date], rules, exceptions) -> int:
    """Bitmask of the week's days (bit 0 = week[0]) on which the service runs."""
    mask = 0
    rule = rules.get(service_id)
    for index, day in enumerate(week):
        active = False
        if rule is not None:
            flags, start, end = rule
            active = flags[day.weekday()] and (start is None or start <= day) and (end is None or day <= end)
        exception = exceptions.get(day, {}).get(service_id)
        if exception == 1:
            active = True
        elif exception == 2:
            active = False
        if active:
            mask |= 1 << index
    return mask


def choose_reference_week(feed_start: date, service_trip_counts: dict[str, int], rules, exceptions) -> list[date]:
    """The busiest of the first REFERENCE_WEEKS Monday-to-Sunday weeks of the feed.

    Agencies publish period services (semester, holidays); the busiest early
    week avoids counting a holiday week as the line's normal service.
    """
    first_monday = feed_start + timedelta(days=(7 - feed_start.weekday()) % 7)
    candidates = [feed_start - timedelta(days=feed_start.weekday())]
    candidates += [first_monday + timedelta(weeks=offset) for offset in range(REFERENCE_WEEKS)]
    best_week, best_trips = None, -1
    for monday in dict.fromkeys(candidates):
        week = [monday + timedelta(days=offset) for offset in range(7)]
        trips = sum(
            count * bin(service_mask(service_id, week, rules, exceptions)).count("1")
            for service_id, count in service_trip_counts.items()
        )
        if trips > best_trips:
            best_week, best_trips = week, trips
    return best_week


def feed_start_date(connection: sqlite3.Connection, rules, exceptions) -> date:
    if _table_exists(connection, "app_metadata"):
        row = connection.execute("SELECT value FROM app_metadata WHERE key='feed_start_date'").fetchone()
        if row and _parse_day(row[0]):
            return _parse_day(row[0])
    starts = [start for _, start, _ in rules.values() if start] + list(exceptions)
    return min(starts) if starts else date.today()


# --- stop_lines ---------------------------------------------------------------

def compute_stop_lines(connection: sqlite3.Connection):
    """Aggregate calls per (stop_id, route_id, direction_id) over the reference week.

    Returns {key: [departures_per_week, service_days, first_secs, last_secs]}.
    Every calling line gets a row, also one that only terminates here
    (departures 0), so stop pages can list it.
    """
    rules, exceptions = load_service_calendar(connection)
    trips: dict[str, tuple[str, int, str]] = {}
    service_trip_counts: dict[str, int] = defaultdict(int)
    trip_columns = _table_columns(connection, "trips")
    direction_column = "direction_id" if "direction_id" in trip_columns else "NULL"
    service_column = "service_id" if "service_id" in trip_columns else "NULL"
    for trip_id, route_id, direction_id, service_id in connection.execute(
        f"SELECT trip_id, route_id, {direction_column}, {service_column} FROM trips"
    ):
        try:
            direction = int(direction_id) if direction_id not in (None, "") else 0
        except (TypeError, ValueError):
            direction = 0
        trips[str(trip_id)] = (str(route_id), direction, str(service_id))
        service_trip_counts[str(service_id)] += 1

    week = choose_reference_week(feed_start_date(connection, rules, exceptions), service_trip_counts, rules, exceptions)
    masks = {service_id: service_mask(service_id, week, rules, exceptions) for service_id in service_trip_counts}

    columns = _table_columns(connection, "stop_times")
    pickup = "pickup_type" if "pickup_type" in columns else "NULL"
    departure = "departure_secs" if "departure_secs" in columns else "NULL"
    lines: dict[tuple[str, str, int], list] = {}
    previous: tuple | None = None

    def flush(call: tuple | None, is_last: bool) -> None:
        if call is None:
            return
        trip_id, stop_id, pickup_type, secs = call
        route_id, direction, service_id = trips.get(trip_id, (None, 0, None))
        if route_id is None:
            return
        entry = lines.setdefault((stop_id, route_id, direction), [0, 0, None, None])
        mask = masks.get(service_id, 0)
        if is_last or str(pickup_type).strip() == "1" or not mask:
            return
        entry[0] += bin(mask).count("1")
        entry[1] |= mask
        if secs is not None:
            entry[2] = secs if entry[2] is None else min(entry[2], secs)
            entry[3] = secs if entry[3] is None else max(entry[3], secs)

    for call in connection.execute(
        f"SELECT trip_id, stop_id, {pickup}, {departure} FROM stop_times ORDER BY trip_id, CAST(stop_sequence AS INTEGER)"
    ):
        call = (str(call[0]), str(call[1]), call[2], call[3])
        flush(previous, is_last=previous is not None and previous[0] != call[0])
        previous = call
    flush(previous, is_last=True)
    return lines, week


# --- stop_transfers -----------------------------------------------------------

def compute_stop_transfers(stops, served, rail_stops, config: TransferConfig, gtfs_transfers=()):
    """Pairs of served stops within walking distance.

    stops: {stop_id: (lat, lon, parent_station)}; served: stop ids with calls;
    rail_stops: served stops with a rail line; gtfs_transfers: rows
    (from, to, transfer_type, min_transfer_time) from transfers.txt.
    Returns {(from, to): [distance_m, walk_m, walk_secs, match_type, min_transfer_secs]}.
    """
    located = [stop_id for stop_id in served if stop_id in stops]
    # Longitude degrees shrink towards the poles: widen the cells so that a
    # neighbouring cell still spans more than MAX_RADIUS_M everywhere.
    max_lat = max((abs(stops[stop_id][0]) for stop_id in located), default=0.0)
    lon_step = GRID_DEGREES / max(math.cos(math.radians(min(max_lat, 80.0))), 0.05)
    grid: dict[tuple[int, int], list[str]] = defaultdict(list)
    for stop_id in sorted(located):
        lat, lon, _ = stops[stop_id]
        grid[(math.floor(lat / GRID_DEGREES), math.floor(lon / lon_step))].append(stop_id)

    pairs: dict[tuple[str, str], list] = {}
    for (cell_lat, cell_lon), members in grid.items():
        for stop_id in members:
            lat, lon, parent = stops[stop_id]
            for d_lat in (-1, 0, 1):
                for d_lon in (-1, 0, 1):
                    for other in grid.get((cell_lat + d_lat, cell_lon + d_lon), ()):
                        if other == stop_id:
                            continue
                        o_lat, o_lon, o_parent = stops[other]
                        distance = haversine_m(lat, lon, o_lat, o_lon)
                        if parent and parent == o_parent:
                            match_type = "parent_station"
                        elif distance <= config.bus_radius_m:
                            match_type = "nearby"
                        elif distance <= config.rail_radius_m and (stop_id in rail_stops or other in rail_stops):
                            match_type = "rail_hub"
                        else:
                            continue
                        pairs[(stop_id, other)] = [round(distance), *estimate_walk(distance), match_type, None]

    for from_stop, to_stop, transfer_type, min_time in gtfs_transfers:
        if from_stop == to_stop or from_stop not in served or to_stop not in served:
            continue
        if transfer_type == 3:
            pairs.pop((from_stop, to_stop), None)
            continue
        if (from_stop, to_stop) not in pairs:
            if from_stop not in stops or to_stop not in stops:
                continue
            distance = haversine_m(*stops[from_stop][:2], *stops[to_stop][:2])
            pairs[(from_stop, to_stop)] = [round(distance), *estimate_walk(distance), "gtfs_transfer", None]
        if transfer_type == 2 and min_time is not None:
            pairs[(from_stop, to_stop)][4] = min_time
    return pairs


# --- canonical_route_transfers --------------------------------------------------

def compute_route_transfers(sequence, own_route, routes, departures_at, neighbours, config: TransferConfig):
    """Transfer lines for one canonical direction group.

    sequence: stop ids in canonical order; routes: {route_id: (short_name, route_type)};
    departures_at: {stop_id: {route_id: departures per week over both directions}};
    neighbours: {stop_id: [(other_stop_id, walk_secs)]}.
    Returns rows (stop_id, transfer_route_id, via_stop_id, walk_secs, role, sort_key).
    """
    pattern = re.compile(config.family_pattern) if config.family_pattern else None
    excludes = [re.compile(item) for item in config.exclude_routes]
    own_family = family_key(routes.get(own_route, ("", 0))[0], own_route, pattern)

    def eligible(route_id: str) -> bool:
        short_name = routes.get(route_id, ("", 0))[0] or route_id
        if family_key(short_name, route_id, pattern) == own_family:
            return False
        return not any(item.fullmatch(short_name) for item in excludes)

    per_stop: list[dict[str, tuple[int, str, int]]] = []
    for stop_id in sequence:
        options: dict[str, tuple[int, str, int]] = {}
        for via, walk in [(stop_id, 0)] + sorted(neighbours.get(stop_id, ()), key=lambda item: (item[1], item[0])):
            for route_id, departures in departures_at.get(via, {}).items():
                if departures <= 0 or not eligible(route_id):
                    continue
                current = options.get(route_id)
                if current is None or walk < current[0]:
                    options[route_id] = (walk, via, max(departures, current[2] if current else 0))
                elif departures > current[2]:
                    options[route_id] = (current[0], current[1], departures)
        per_stop.append(options)

    roles: list[dict[str, str]] = [dict() for _ in sequence]
    for route_id in {route for options in per_stop for route in options}:
        index = 0
        while index < len(sequence):
            if route_id not in per_stop[index]:
                index += 1
                continue
            end = index
            while end + 1 < len(sequence) and route_id in per_stop[end + 1]:
                end += 1
            best = min(range(index, end + 1), key=lambda position: (per_stop[position][route_id][0], position))
            for position in range(index, end + 1):
                rare = per_stop[position][route_id][2] < config.min_departures_per_week
                roles[position][route_id] = ROLE_RARE if rare else (ROLE_BEST if position == best else ROLE_ALONG)
            index = end + 1

    rows = []
    for position, stop_id in enumerate(sequence):
        ordered = sorted(
            per_stop[position].items(),
            key=lambda item: (
                not is_rail(routes.get(item[0], ("", None))[1]),
                item[1][0],
                natural_key(routes.get(item[0], ("", 0))[0] or item[0]),
            ),
        )
        for rank, (route_id, (walk, via, _)) in enumerate(ordered):
            rows.append((stop_id, route_id, via, walk, roles[position][route_id], rank))
    return rows


# --- SQLite wiring ----------------------------------------------------------------

def create_transfer_tables(connection: sqlite3.Connection) -> None:
    for table in ("canonical_route_transfers", "stop_transfers", "stop_lines"):
        connection.execute(f"DROP TABLE IF EXISTS {table}")
    connection.execute(
        """
        CREATE TABLE stop_lines (
            stop_id TEXT,
            route_id TEXT,
            direction_id INTEGER,
            departures_per_week INTEGER,
            service_days INTEGER,
            first_departure_secs INTEGER,
            last_departure_secs INTEGER,
            PRIMARY KEY (stop_id, route_id, direction_id)
        ) WITHOUT ROWID
        """
    )
    connection.execute(
        """
        CREATE TABLE stop_transfers (
            from_stop_id TEXT,
            to_stop_id TEXT,
            distance_m INTEGER,
            walk_m INTEGER,
            walk_secs INTEGER,
            walk_source TEXT,
            match_type TEXT,
            min_transfer_secs INTEGER,
            PRIMARY KEY (from_stop_id, to_stop_id)
        ) WITHOUT ROWID
        """
    )
    connection.execute(
        """
        CREATE TABLE canonical_route_transfers (
            route_id TEXT,
            direction_id INTEGER,
            stop_id TEXT,
            transfer_route_id TEXT,
            via_stop_id TEXT,
            walk_secs INTEGER,
            role TEXT,
            sort_key INTEGER,
            PRIMARY KEY (route_id, direction_id, stop_id, transfer_route_id)
        ) WITHOUT ROWID
        """
    )


def _gtfs_transfer_rows(connection: sqlite3.Connection):
    if not _table_exists(connection, "transfers"):
        return []
    columns = _table_columns(connection, "transfers")
    if not {"from_stop_id", "to_stop_id", "transfer_type"} <= columns:
        return []
    # Route- or trip-specific rules do not describe a walk between two stops.
    scoped = [column for column in ("from_route_id", "to_route_id", "from_trip_id", "to_trip_id") if column in columns]
    where = " AND ".join(f"COALESCE({column}, '') = ''" for column in scoped) or "1"
    min_time = "min_transfer_time" if "min_transfer_time" in columns else "NULL"
    rows = []
    for from_stop, to_stop, transfer_type, minimum in connection.execute(
        f"SELECT from_stop_id, to_stop_id, transfer_type, {min_time} FROM transfers WHERE {where}"
    ):
        try:
            kind = int(str(transfer_type).strip() or 0)
        except ValueError:
            continue
        try:
            minimum = int(minimum) if minimum not in (None, "") else None
        except (TypeError, ValueError):
            minimum = None
        rows.append((str(from_stop), str(to_stop), kind, minimum))
    return rows


def build_stop_transfers(connection: sqlite3.Connection, config: TransferConfig) -> dict[str, int]:
    """Create and fill the three transfer tables. Returns row counts."""
    missing = [table for table in ("stops", "trips", "stop_times") if not _table_exists(connection, table)]
    if missing:
        # Like the canonical tables: the tables always exist, a feed without
        # trips simply yields no rows.
        with connection:
            create_transfer_tables(connection)
        return {"reference_week": "", "stop_lines": 0, "stop_transfers": 0, "canonical_route_transfers": 0}

    lines, week = compute_stop_lines(connection)

    stop_columns = _table_columns(connection, "stops")
    parent = "parent_station" if "parent_station" in stop_columns else "NULL"
    stops = {}
    coordinates_sql = "stop_lat, stop_lon" if {"stop_lat", "stop_lon"} <= stop_columns else "NULL, NULL"
    for stop_id, lat, lon, parent_station in connection.execute(
        f"SELECT stop_id, {coordinates_sql}, {parent} FROM stops"
    ):
        try:
            coordinates = (float(lat), float(lon))
        except (TypeError, ValueError):
            continue
        stops[str(stop_id)] = (*coordinates, str(parent_station or "").strip())

    routes = {}
    route_columns = _table_columns(connection, "routes") if _table_exists(connection, "routes") else set()
    route_query = connection.execute(
        "SELECT route_id, "
        + ("route_short_name" if "route_short_name" in route_columns else "NULL")
        + ", "
        + ("route_type" if "route_type" in route_columns else "NULL")
        + " FROM routes"
    ) if "route_id" in route_columns else []
    for route_id, short_name, route_type in route_query:
        try:
            kind = int(route_type)
        except (TypeError, ValueError):
            kind = None
        routes[str(route_id)] = (str(short_name or "").strip(), kind)

    served = {stop_id for stop_id, _, _ in lines}
    rail_stops = {stop_id for stop_id, route_id, _ in lines if is_rail(routes.get(route_id, ("", None))[1])}
    pairs = compute_stop_transfers(stops, served, rail_stops, config, _gtfs_transfer_rows(connection))

    departures_at: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for (stop_id, route_id, _), (departures, _, _, _) in lines.items():
        departures_at[stop_id][route_id] += departures
    neighbours: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for (from_stop, to_stop), (_, _, walk_secs, _, _) in pairs.items():
        neighbours[from_stop].append((to_stop, walk_secs))

    route_rows = []
    if _table_exists(connection, "canonical_route_stops"):
        sequences: dict[tuple[str, int], list[str]] = defaultdict(list)
        for route_id, direction_id, stop_id in connection.execute(
            "SELECT route_id, direction_id, stop_id FROM canonical_route_stops "
            "ORDER BY route_id, direction_id, superset_sequence"
        ):
            sequences[(str(route_id), int(direction_id))].append(str(stop_id))
        for (route_id, direction_id), sequence in sorted(sequences.items()):
            for row in compute_route_transfers(sequence, route_id, routes, departures_at, neighbours, config):
                route_rows.append((route_id, direction_id, *row))

    with connection:
        create_transfer_tables(connection)
        connection.executemany(
            "INSERT INTO stop_lines VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(stop, route, direction, *values) for (stop, route, direction), values in sorted(lines.items())],
        )
        connection.executemany(
            "INSERT INTO stop_transfers VALUES (?, ?, ?, ?, ?, 'estimate', ?, ?)",
            [(a, b, distance, walk_m, walk_secs, match, minimum)
             for (a, b), (distance, walk_m, walk_secs, match, minimum) in sorted(pairs.items())],
        )
        connection.executemany("INSERT INTO canonical_route_transfers VALUES (?, ?, ?, ?, ?, ?, ?, ?)", route_rows)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_stop_lines_route_id ON stop_lines (route_id, direction_id)")

    return {
        "reference_week": week[0].isoformat(),
        "stop_lines": len(lines),
        "stop_transfers": len(pairs),
        "canonical_route_transfers": len(route_rows),
    }

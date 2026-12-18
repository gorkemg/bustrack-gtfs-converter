"""Stations that group several stops (schema 1.5).

GTFS groups related stops with a `location_type` 1 station and the children's
`parent_station`. The station row itself never appears in stop_times, so an
app that draws every row of `stops` shows it as a stop with an empty board
(PVTA "Academy of Music", Madison BRT stations). Some feeds model no stations
at all although they have large hubs with many bays (UTA "Ogden Central
Station (Bay A)" ... "(Bay L)").

This module derives two additive tables so every client groups stops the same
way:

  station_groups          one row per station: id, display name, centre,
                          kind ('hub' for 3+ stops, 'pair' for 2) and source
  station_group_members   the boardable stops of each station with a short
                          label for the UI ("Bay 7", "E", "Main / Masonic (W)")

Rules (see README, "Stations"):
  * source 'gtfs': every location_type 1 station with at least one served
    child. The station id is the GTFS stop_id of the station row, so a client
    can map the parent row it hides to its group.
  * source 'inferred' (opt-in per agency, `stations.infer`): stops whose name
    up to a hub keyword (Station, Transit Center, Central, P+R, ...) is equal,
    chained within `link_m` and spanning at most `max_span_m`. Stops that
    already belong to a GTFS station are never inferred again.
  * `stations.deny` lists base names (case-insensitive) that must not be
    grouped, for name collisions or groups that are not one place.
  * only stops with at least one stop_times row are members; a group needs at
    least two members.
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field

KIND_HUB, KIND_PAIR = "hub", "pair"
SOURCE_GTFS, SOURCE_INFERRED = "gtfs", "inferred"
MAX_SPAN_LIMIT_M = 1000

HUB_KEYWORD = re.compile(
    r"\b(station|transit center|transportation center|transit hub|intermodal hub|central|p\s*\+\s*r|park\s*(?:and|&)\s*ride|terminal)\b",
    re.IGNORECASE,
)
# "(Bay C)", "(NB)", "(E)", "(Adjacent bus stop WB)" at the end of a name.
TRAILING_PARENS = re.compile(r"\s*\(([^()]*)\)\s*$")
# "Union Station Bay 7", "HTC Bay 7", "... Platform 2", "... Gate B".
BAY_LABEL = re.compile(r"(?:bay|platform|gate|track|stand)\s+[\w-]+", re.IGNORECASE)
TRAILING_BAY = re.compile(r"\s+((?:bay|platform|gate|track|stand)\s+[\w-]+)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class StationConfig:
    infer: bool = False
    link_m: int = 150
    max_span_m: int = 300
    deny: tuple[str, ...] = field(default_factory=tuple)


def parse_station_config(agency_config: dict | None) -> StationConfig:
    """Validate the optional `stations` block of an agencies.json entry."""
    raw = (agency_config or {}).get("stations")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("stations must be an object")
    unknown = set(raw) - {"infer", "link_m", "max_span_m", "deny"}
    if unknown:
        raise ValueError(f"unknown stations keys: {sorted(unknown)}")
    deny = raw.get("deny", [])
    if not isinstance(deny, list) or not all(isinstance(name, str) and name.strip() for name in deny):
        raise ValueError("stations.deny must be a list of names")
    config = StationConfig(
        infer=bool(raw.get("infer", False)),
        link_m=int(raw.get("link_m", StationConfig.link_m)),
        max_span_m=int(raw.get("max_span_m", StationConfig.max_span_m)),
        deny=tuple(normalize(name) for name in deny),
    )
    if not 0 < config.link_m <= config.max_span_m <= MAX_SPAN_LIMIT_M:
        raise ValueError(f"stations distances must satisfy 0 < link_m <= max_span_m <= {MAX_SPAN_LIMIT_M}")
    return config


def normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9+]+", " ", name.lower()).strip()


def split_name(name: str) -> tuple[str, str]:
    """Split "Ogden Central Station (Bay C)" into ("Ogden Central Station", "Bay C")."""
    stripped = name.strip()
    match = TRAILING_PARENS.search(stripped)
    if match and match.start() > 0:
        return stripped[: match.start()].strip(), match.group(1).strip()
    match = TRAILING_BAY.search(stripped)
    if match and match.start() > 0:
        return stripped[: match.start()].strip(), match.group(1).strip()
    return stripped, ""


def hub_base(name: str) -> str | None:
    """Base name when it ends with a hub keyword ("Ogden Central Station"), else None.

    Anchored at the end so street names ("Vista Station Blvd / Cephus Rd",
    "State St / Central Pointe Pl") are not mistaken for hubs.
    """
    base, _ = split_name(name)
    match = HUB_KEYWORD.search(base)
    while match and match.end() != len(base):
        match = HUB_KEYWORD.search(base, match.end())
    return base if match else None


def member_label(stop_name: str, station_name: str, platform_code: str) -> str:
    """Short label of a stop inside its station, "" when the name says nothing.

    The suffix ("Bay 7", "E") when the stop is named after the station or the
    suffix names a bay; the platform code when the name equals the station
    name; otherwise the full stop name, because a differently named stop
    ("Main / Masonic (W)" at "Academy of Music") is best recognised by it.
    """
    base, suffix = split_name(stop_name)
    same_place = normalize(base) == normalize(station_name)
    if suffix and (same_place or BAY_LABEL.fullmatch(suffix)):
        return suffix
    if same_place:
        return f"Bay {platform_code}" if platform_code.isdigit() else platform_code
    return stop_name.strip()


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371000.0 * 2 * math.asin(math.sqrt(min(1.0, h)))


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}


def create_station_tables(connection: sqlite3.Connection) -> None:
    connection.execute("DROP TABLE IF EXISTS station_group_members")
    connection.execute("DROP TABLE IF EXISTS station_groups")
    connection.execute(
        """
        CREATE TABLE station_groups (
            station_id TEXT PRIMARY KEY,
            station_name TEXT NOT NULL,
            station_lat REAL NOT NULL,
            station_lon REAL NOT NULL,
            kind TEXT NOT NULL,
            source TEXT NOT NULL,
            member_count INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE station_group_members (
            station_id TEXT NOT NULL,
            stop_id TEXT NOT NULL,
            label TEXT NOT NULL,
            sort_order INTEGER NOT NULL,
            PRIMARY KEY (station_id, stop_id)
        )
        """
    )
    connection.execute("CREATE UNIQUE INDEX idx_station_group_members_stop_id ON station_group_members (stop_id)")


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "station"


def _sort_key(label: str, stop_id: str) -> tuple:
    # Natural order: "Bay 2" before "Bay 10", letters after numbers.
    parts = re.split(r"(\d+)", label.lower())
    return (tuple((0, int(part)) if part.isdigit() else (1, part) for part in parts if part != ""), stop_id)


def _inferred_clusters(
    candidates: list[tuple[str, str, tuple[float, float]]], config: StationConfig
) -> list[list[tuple[str, str, tuple[float, float]]]]:
    """Single-linkage clusters within link_m, dropped when they span more than max_span_m."""
    clusters = []
    remaining = list(candidates)
    while remaining:
        cluster = [remaining.pop(0)]
        grew = True
        while grew:
            grew = False
            for item in list(remaining):
                if any(distance_m(item[2], member[2]) <= config.link_m for member in cluster):
                    cluster.append(item)
                    remaining.remove(item)
                    grew = True
        span = max((distance_m(a[2], b[2]) for a in cluster for b in cluster), default=0.0)
        if len(cluster) >= 2 and span <= config.max_span_m:
            clusters.append(cluster)
    return clusters


def _top_headsigns(connection: sqlite3.Connection, stop_ids: set[str]) -> dict[str, str]:
    """Most frequent non-empty trip_headsign per stop (only for the given stops)."""
    if not stop_ids or not _table_exists(connection, "trips") or "trip_headsign" not in _columns(connection, "trips"):
        return {}
    counts: dict[str, Counter] = defaultdict(Counter)
    placeholders = ",".join("?" * len(stop_ids))
    for stop_id, headsign, total in connection.execute(
        f"SELECT st.stop_id, t.trip_headsign, COUNT(*) FROM stop_times st JOIN trips t ON t.trip_id = st.trip_id "
        f"WHERE st.stop_id IN ({placeholders}) AND COALESCE(t.trip_headsign, '') <> '' GROUP BY st.stop_id, t.trip_headsign",
        sorted(stop_ids),
    ):
        counts[str(stop_id)][str(headsign).strip()] += int(total)
    return {stop_id: counter.most_common(1)[0][0] for stop_id, counter in counts.items() if counter}


def build_station_groups(connection: sqlite3.Connection, config: StationConfig) -> dict[str, int]:
    """Create and fill both station tables. Returns counts per source."""
    with connection:
        create_station_tables(connection)
    counts = {"gtfs": 0, "inferred": 0, "members": 0}
    if not _table_exists(connection, "stops") or not _table_exists(connection, "stop_times"):
        return counts

    columns = _columns(connection, "stops")
    optional = {name: (name if name in columns else "NULL") for name in ("location_type", "parent_station", "platform_code")}
    served = {str(row[0]) for row in connection.execute("SELECT DISTINCT stop_id FROM stop_times")}
    stops: dict[str, dict] = {}
    for stop_id, name, lat, lon, location_type, parent, platform in connection.execute(
        f"SELECT stop_id, stop_name, stop_lat, stop_lon, {optional['location_type']}, "
        f"{optional['parent_station']}, {optional['platform_code']} FROM stops"
    ):
        try:
            coordinate = (float(lat), float(lon))
        except (TypeError, ValueError):
            continue
        stops[str(stop_id)] = {
            "name": str(name or "").strip(),
            "coordinate": coordinate,
            "location_type": int(location_type) if str(location_type or "").strip().isdigit() else 0,
            "parent": str(parent or "").strip(),
            "platform": str(platform or "").strip(),
        }

    groups: list[tuple[str, str, tuple[float, float], str, list[str]]] = []
    grouped: set[str] = set()

    children: dict[str, list[str]] = defaultdict(list)
    for stop_id, stop in stops.items():
        if stop["parent"] and stop["location_type"] == 0 and stop_id in served:
            children[stop["parent"]].append(stop_id)
    for station_id in sorted(children):
        station = stops.get(station_id)
        members = children[station_id]
        if station is None or station["location_type"] != 1 or len(members) < 2:
            continue
        if normalize(station["name"]) in config.deny:
            continue
        groups.append((station_id, station["name"], station["coordinate"], SOURCE_GTFS, members))
        grouped.update(members)
        counts["gtfs"] += 1

    if config.infer:
        by_base: dict[str, list[tuple[str, str, tuple[float, float]]]] = defaultdict(list)
        for stop_id, stop in sorted(stops.items()):
            if stop_id in grouped or stop_id not in served or stop["location_type"] != 0:
                continue
            base = hub_base(stop["name"])
            if base and normalize(base) not in config.deny:
                by_base[normalize(base)].append((stop_id, base, stop["coordinate"]))
        used_ids = {group[0] for group in groups} | set(stops)
        for key in sorted(by_base):
            for cluster in _inferred_clusters(by_base[key], config):
                name = Counter(item[1] for item in cluster).most_common(1)[0][0]
                station_id = f"station:{_slug(name)}"
                suffix = 2
                while station_id in used_ids:
                    station_id = f"station:{_slug(name)}-{suffix}"
                    suffix += 1
                used_ids.add(station_id)
                centre = (
                    sum(item[2][0] for item in cluster) / len(cluster),
                    sum(item[2][1] for item in cluster) / len(cluster),
                )
                groups.append((station_id, name, centre, SOURCE_INFERRED, [item[0] for item in cluster]))
                counts["inferred"] += 1

    headsigns = _top_headsigns(connection, {stop_id for group in groups for stop_id in group[4]})
    with connection:
        for station_id, name, centre, source, members in groups:
            kind = KIND_HUB if len(members) >= 3 else KIND_PAIR
            connection.execute(
                "INSERT INTO station_groups VALUES (?, ?, ?, ?, ?, ?, ?)",
                (station_id, name, round(centre[0], 6), round(centre[1], 6), kind, source, len(members)),
            )
            labelled = []
            for stop_id in members:
                label = member_label(stops[stop_id]["name"], name, stops[stop_id]["platform"])
                if not label and headsigns.get(stop_id):
                    # Madison BRT: both platforms carry the station name, the direction tells them apart.
                    label = f"\u2192 {headsigns[stop_id]}"
                labelled.append((label or stops[stop_id]["name"], stop_id))
            labelled.sort(key=lambda item: _sort_key(item[0], item[1]))
            for order, (label, stop_id) in enumerate(labelled):
                connection.execute(
                    "INSERT INTO station_group_members VALUES (?, ?, ?, ?)", (station_id, stop_id, label, order)
                )
                counts["members"] += 1
    return counts

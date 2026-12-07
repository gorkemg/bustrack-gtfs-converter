"""Merge supplementary GTFS feeds (for example Amtrak or CTrail) into an agency's primary feed.

An agency in config/agencies.json may list `extra_sources`. Each one is a separate upstream GTFS ZIP
whose trips are filtered to the agency's region and appended to the primary feed before the SQLite
import, so the app keeps downloading exactly one pack per agency and MOTIS sees the same merged feed.

Rules (pure functions, no network):
- A trip is kept when at least one of its stops lies inside the source `bbox`
  ([min_lon, min_lat, max_lon, max_lat]) and, when given, its route type is in `route_types`
  and its agency is in `agency_ids`. Kept trips stay complete, so headsigns, arrivals at distant
  terminals and long-distance routing remain correct.
- Every identifier of the source is prefixed (`{id_prefix}`, default `{id}-`), so it can never
  collide with the primary feed. Fare, zone, level and network references are cleared.
- Only the core tables are merged (agency, stops, routes, trips, stop_times, calendar,
  calendar_dates, shapes). Only columns the primary file already has are kept, so merging never
  changes the primary schema.
- Routes without a short name get one (configured `route_short_names` by long name, else the
  initials of the long name); empty colours get the configured defaults; `route_sort_order` is
  placed after every primary route when the primary feed uses it.
- Times are zero padded (`5:50:00` -> `05:50:00`) because apps compare them as text, and
  all-caps stop names are title-cased (`SPRINGFIELD` -> `Springfield`).
- Shapes are simplified with Douglas-Peucker (`shape_tolerance_m`, default 10 m), because rail
  feeds ship survey-grade shapes that would grow the pack by megabytes.
- A source whose agency time zone differs from the primary feed is rejected, because GTFS
  requires one time zone per feed.
"""

from __future__ import annotations

import csv
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path

LOGGER = logging.getLogger("gtfs_converter.extra_sources")

MERGED_TABLES = (
    "agency",
    "stops",
    "routes",
    "trips",
    "stop_times",
    "calendar",
    "calendar_dates",
    "shapes",
)

# Column -> how it is rewritten. "prefix" namespaces an identifier, "clear" drops a reference to a
# table that is not merged.
COLUMN_RULES = {
    "agency_id": "prefix",
    "stop_id": "prefix",
    "parent_station": "prefix",
    "route_id": "prefix",
    "trip_id": "prefix",
    "service_id": "prefix",
    "shape_id": "prefix",
    "block_id": "prefix",
    "zone_id": "clear",
    "level_id": "clear",
    "network_id": "clear",
    "fare_id": "clear",
}


@dataclass
class ExtraSource:
    id: str
    url: str
    bbox: tuple[float, float, float, float]
    route_types: frozenset[int] | None = None
    agency_ids: frozenset[str] | None = None
    id_prefix: str = ""
    required: bool = False
    route_short_names: dict[str, str] = field(default_factory=dict)
    route_color: str = ""
    route_text_color: str = ""
    shape_tolerance_m: float = 10.0

    @property
    def prefix(self) -> str:
        return self.id_prefix or f"{self.id}-"


def parse_extra_sources(agency_config: dict) -> list[ExtraSource]:
    raw_sources = agency_config.get("extra_sources") or []
    if not isinstance(raw_sources, list):
        raise ValueError("extra_sources must be a list")

    sources: list[ExtraSource] = []
    seen: set[str] = set()
    for raw in raw_sources:
        if not isinstance(raw, dict):
            raise ValueError("extra_sources entries must be objects")
        source_id = str(raw.get("id", "")).strip()
        url = str(raw.get("url", "")).strip()
        if not source_id or not source_id.replace("-", "").isalnum() or source_id != source_id.lower():
            raise ValueError(f"Invalid extra source id: {source_id!r}")
        if source_id in seen:
            raise ValueError(f"Duplicate extra source id: {source_id}")
        seen.add(source_id)
        if not url.startswith("https://"):
            raise ValueError(f"Extra source {source_id} must use an https URL")
        bbox = raw.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4:
            raise ValueError(f"Extra source {source_id} needs bbox [min_lon, min_lat, max_lon, max_lat]")
        min_lon, min_lat, max_lon, max_lat = (float(value) for value in bbox)
        if not (min_lon < max_lon and min_lat < max_lat):
            raise ValueError(f"Extra source {source_id} has an empty bbox")
        route_types = raw.get("route_types")
        agency_ids = raw.get("agency_ids")
        sources.append(
            ExtraSource(
                id=source_id,
                url=url,
                bbox=(min_lon, min_lat, max_lon, max_lat),
                route_types=frozenset(int(value) for value in route_types) if route_types else None,
                agency_ids=frozenset(str(value) for value in agency_ids) if agency_ids else None,
                id_prefix=str(raw.get("id_prefix", "")),
                required=bool(raw.get("required", False)),
                route_short_names={str(k): str(v) for k, v in (raw.get("route_short_names") or {}).items()},
                route_color=str(raw.get("route_color", "")).strip().lstrip("#").upper(),
                route_text_color=str(raw.get("route_text_color", "")).strip().lstrip("#").upper(),
                shape_tolerance_m=float(raw.get("shape_tolerance_m", 10.0)),
            )
        )
    return sources


def parse_variant(agency_config: dict) -> dict:
    """Name and capabilities of the pack that includes the extra sources.

    The primary `{agency}.sqlite.zip` never contains extra sources. The merged build is written as
    `{agency}.{name}.sqlite.zip` and listed in feeds.json under `variants` with `requires`, so only apps that
    declare every required capability download it.
    """
    raw = agency_config.get("variant") or {}
    if not isinstance(raw, dict):
        raise ValueError("variant must be an object")
    name = str(raw.get("name", "extended")).strip()
    if not name or not name.replace("-", "").isalnum() or name != name.lower():
        raise ValueError(f"Invalid variant name: {name!r}")
    requires = raw.get("requires") or [name]
    if not isinstance(requires, list) or not all(isinstance(item, str) and item.strip() for item in requires):
        raise ValueError("variant.requires must be a list of capability names")
    return {"name": name, "requires": sorted({item.strip() for item in requires})}


def composite_source_metadata(
    primary: dict[str, str], extras: list[tuple[str, dict[str, str] | None]]
) -> dict[str, str]:
    """Fold the primary and extra source metadata into one comparable record.

    The combined ETag changes whenever any source changes, so the existing release comparison
    rebuilds the pack. An unreachable extra source is recorded as `unavailable`; it is retried
    on every run and triggers a rebuild once it answers again.
    """
    if not extras:
        return primary

    def token(metadata: dict[str, str] | None) -> str:
        if not metadata:
            return "unavailable"
        return metadata.get("source_etag") or metadata.get("source_last_modified") or "unavailable"

    parts = [f"primary={token(primary)}"] + [f"{source_id}={token(metadata)}" for source_id, metadata in extras]
    return {
        "source_last_modified": primary.get("source_last_modified", ""),
        "source_etag": ";".join(parts),
    }


# --- CSV helpers -------------------------------------------------------------------------------

Table = tuple[list[str], list[dict[str, str]]]


def read_table(folder: Path, name: str) -> Table | None:
    path = folder / f"{name}.txt"
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = [column.strip() for column in (reader.fieldnames or [])]
        rows = []
        for raw in reader:
            rows.append({key.strip(): (value or "").strip() for key, value in raw.items() if key is not None})
    return columns, rows


def read_header(path: Path) -> list[str]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [column.strip() for column in next(csv.reader(handle), [])]


# --- Filtering ---------------------------------------------------------------------------------


def _float(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _in_bbox(lat: float | None, lon: float | None, bbox: tuple[float, float, float, float]) -> bool:
    if lat is None or lon is None:
        return False
    min_lon, min_lat, max_lon, max_lat = bbox
    return min_lon <= lon <= max_lon and min_lat <= lat <= max_lat


def short_name_for(long_name: str, overrides: dict[str, str]) -> str:
    if long_name in overrides:
        return overrides[long_name]
    words = [word for word in long_name.replace("-", " ").split() if word[:1].isalnum()]
    initials = "".join(word[0].upper() for word in words)
    return initials[:4]


def select_source_tables(source_dir: Path, source: ExtraSource, primary_timezone: str) -> dict[str, Table]:
    """Return the filtered, prefixed tables of one extra source (empty when nothing matches)."""
    tables = {name: read_table(source_dir, name) for name in MERGED_TABLES}
    for required in ("agency", "stops", "routes", "trips", "stop_times"):
        if tables[required] is None:
            raise ValueError(f"Extra source {source.id} lacks {required}.txt")

    agency_columns, agency_rows = tables["agency"]
    timezones = {row.get("agency_timezone", "") for row in agency_rows}
    if timezones != {primary_timezone}:
        raise ValueError(
            f"Extra source {source.id} uses time zone(s) {sorted(timezones)}, primary feed uses {primary_timezone}"
        )
    default_agency_id = agency_rows[0].get("agency_id", "") or source.id if len(agency_rows) == 1 else ""

    _, stop_rows = tables["stops"]
    stops_by_id = {row.get("stop_id", ""): row for row in stop_rows}

    def stop_in_region(stop_id: str) -> bool:
        stop = stops_by_id.get(stop_id)
        if stop is None:
            return False
        if _in_bbox(_float(stop.get("stop_lat", "")), _float(stop.get("stop_lon", "")), source.bbox):
            return True
        parent = stops_by_id.get(stop.get("parent_station", ""))
        return parent is not None and _in_bbox(_float(parent.get("stop_lat", "")), _float(parent.get("stop_lon", "")), source.bbox)

    _, route_rows = tables["routes"]
    eligible_routes: set[str] = set()
    for route in route_rows:
        route_agency = route.get("agency_id", "") or default_agency_id
        if source.agency_ids is not None and route_agency not in source.agency_ids:
            continue
        if source.route_types is not None:
            try:
                route_type = int(route.get("route_type", ""))
            except ValueError:
                continue
            if route_type not in source.route_types:
                continue
        eligible_routes.add(route.get("route_id", ""))

    _, trip_rows = tables["trips"]
    candidate_trips = {row.get("trip_id", "") for row in trip_rows if row.get("route_id", "") in eligible_routes}

    _, stop_time_rows = tables["stop_times"]
    region_trips = {
        row.get("trip_id", "")
        for row in stop_time_rows
        if row.get("trip_id", "") in candidate_trips and stop_in_region(row.get("stop_id", ""))
    }

    kept_trips = [row for row in trip_rows if row.get("trip_id", "") in region_trips]
    kept_route_ids = {row.get("route_id", "") for row in kept_trips}
    kept_service_ids = {row.get("service_id", "") for row in kept_trips}
    kept_shape_ids = {row.get("shape_id", "") for row in kept_trips if row.get("shape_id", "")}
    kept_stop_times = [row for row in stop_time_rows if row.get("trip_id", "") in region_trips]
    kept_stop_ids = {row.get("stop_id", "") for row in kept_stop_times}
    for stop_id in list(kept_stop_ids):
        parent = stops_by_id.get(stop_id, {}).get("parent_station", "")
        if parent:
            kept_stop_ids.add(parent)

    kept_routes = []
    for route in route_rows:
        if route.get("route_id", "") not in kept_route_ids:
            continue
        route = dict(route)
        if not route.get("agency_id"):
            route["agency_id"] = default_agency_id
        if not route.get("route_short_name"):
            route["route_short_name"] = short_name_for(route.get("route_long_name", ""), source.route_short_names)
        if not route.get("route_color") and source.route_color:
            route["route_color"] = source.route_color
        if not route.get("route_text_color") and source.route_text_color:
            route["route_text_color"] = source.route_text_color
        kept_routes.append(route)

    kept_agency_ids = {route["agency_id"] for route in kept_routes}
    kept_agencies = []
    for agency in agency_rows:
        agency = dict(agency)
        if not agency.get("agency_id"):
            agency["agency_id"] = default_agency_id
        if agency["agency_id"] in kept_agency_ids:
            kept_agencies.append(agency)
    if "agency_id" not in agency_columns:
        agency_columns = ["agency_id"] + agency_columns

    selected: dict[str, Table] = {
        "agency": (agency_columns, kept_agencies),
        "stops": (tables["stops"][0], [row for row in stop_rows if row.get("stop_id", "") in kept_stop_ids]),
        "routes": (_with_column(tables["routes"][0], "agency_id"), kept_routes),
        "trips": (tables["trips"][0], kept_trips),
        "stop_times": (tables["stop_times"][0], kept_stop_times),
    }
    if tables["calendar"] is not None:
        columns, rows = tables["calendar"]
        selected["calendar"] = (columns, [row for row in rows if row.get("service_id", "") in kept_service_ids])
    if tables["calendar_dates"] is not None:
        columns, rows = tables["calendar_dates"]
        selected["calendar_dates"] = (columns, [row for row in rows if row.get("service_id", "") in kept_service_ids])
    if tables["shapes"] is not None and kept_shape_ids:
        columns, rows = tables["shapes"]
        kept_points = [row for row in rows if row.get("shape_id", "") in kept_shape_ids]
        selected["shapes"] = (columns, simplify_shapes(kept_points, source.shape_tolerance_m))

    return {name: (columns, [_rewrite(row, source.prefix) for row in rows]) for name, (columns, rows) in selected.items()}


def _douglas_peucker(points: list[tuple[float, float]], tolerance_m: float) -> list[int]:
    """Indices of the points kept by Douglas-Peucker on a local equirectangular projection."""
    if len(points) < 3:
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
            if length == 0:
                distance = math.hypot(px - x1, py - y1)
            else:
                distance = abs(dy * px - dx * py + x2 * y1 - y2 * x1) / length
            if distance > worst:
                worst, worst_index = distance, index
        if worst_index >= 0 and worst > tolerance_m:
            keep.add(worst_index)
            stack.append((start, worst_index))
            stack.append((worst_index, end))
    return sorted(keep)


def simplify_shapes(rows: list[dict[str, str]], tolerance_m: float) -> list[dict[str, str]]:
    """Drop shape points that deviate less than `tolerance_m` from the simplified line.

    Rail feeds often ship survey-grade shapes (hundreds of thousands of points) that would grow the
    pack by megabytes without changing what a map shows. 0 keeps every point.
    """
    if tolerance_m <= 0:
        return rows
    by_shape: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        by_shape.setdefault(row.get("shape_id", ""), []).append(row)
    simplified: list[dict[str, str]] = []
    for shape_rows in by_shape.values():
        shape_rows.sort(key=lambda row: float(row.get("shape_pt_sequence") or 0))
        coordinates = [(_float(row.get("shape_pt_lat", "")), _float(row.get("shape_pt_lon", ""))) for row in shape_rows]
        if any(lat is None or lon is None for lat, lon in coordinates):
            simplified.extend(shape_rows)
            continue
        simplified.extend(shape_rows[index] for index in _douglas_peucker(coordinates, tolerance_m))
    return simplified


def _with_column(columns: list[str], column: str) -> list[str]:
    return columns if column in columns else columns + [column]


TIME_COLUMNS = ("arrival_time", "departure_time")


def _canonical_time(value: str) -> str:
    """`5:50:00` -> `05:50:00`. Clients compare and sort GTFS times as text, so hours must be padded."""
    parts = value.split(":")
    if len(parts) == 3 and all(part.isdigit() for part in parts):
        return f"{int(parts[0]):02d}:{parts[1]}:{parts[2]}"
    return value


def _display_name(value: str) -> str:
    """`SPRINGFIELD` -> `Springfield`; mixed-case names stay as published."""
    if value and value.upper() == value and any(char.isalpha() for char in value):
        return " ".join(word.capitalize() if word.isalpha() and len(word) > 2 else word for word in value.split(" "))
    return value


def _rewrite(row: dict[str, str], prefix: str) -> dict[str, str]:
    rewritten = dict(row)
    for column in TIME_COLUMNS:
        if rewritten.get(column):
            rewritten[column] = _canonical_time(rewritten[column])
    if rewritten.get("stop_name"):
        rewritten["stop_name"] = _display_name(rewritten["stop_name"])
    for column, rule in COLUMN_RULES.items():
        value = rewritten.get(column)
        if not value:
            continue
        rewritten[column] = f"{prefix}{value}" if rule == "prefix" else ""
    return rewritten


# --- Merging -----------------------------------------------------------------------------------


def primary_timezone(primary_dir: Path) -> str:
    table = read_table(primary_dir, "agency")
    if table is None or not table[1]:
        raise ValueError("Primary feed lacks agency.txt")
    return table[1][0].get("agency_timezone", "")


def max_route_sort_order(primary_dir: Path) -> int | None:
    table = read_table(primary_dir, "routes")
    if table is None or "route_sort_order" not in table[0]:
        return None
    values = [int(row["route_sort_order"]) for row in table[1] if row.get("route_sort_order", "").lstrip("-").isdigit()]
    return max(values, default=0)


def append_tables(primary_dir: Path, tables: dict[str, Table], sort_order_start: int | None) -> dict[str, int]:
    """Append filtered tables to the primary feed files, keeping the primary header unchanged."""
    counts: dict[str, int] = {}
    if sort_order_start is not None and "routes" in tables:
        columns, rows = tables["routes"]
        for offset, row in enumerate(sorted(rows, key=lambda r: (r.get("route_short_name", ""), r.get("route_id", "")))):
            row["route_sort_order"] = str(sort_order_start + offset)

    for name, (_, rows) in tables.items():
        if not rows:
            continue
        path = primary_dir / f"{name}.txt"
        if not path.exists():
            # The primary feed has no such table (for example no shapes); skip instead of inventing one.
            LOGGER.info("Primary feed has no %s.txt; skipping %d extra rows", name, len(rows))
            continue
        header = read_header(path)
        dropped = sorted({key for row in rows for key, value in row.items() if value and key not in header})
        if dropped:
            LOGGER.info("Dropping extra-only columns from %s: %s", name, ", ".join(dropped))
        with path.open("rb+") as handle:
            handle.seek(0, 2)
            if handle.tell() > 0:
                handle.seek(-1, 2)
                if handle.read(1) not in (b"\n", b"\r"):
                    handle.write(b"\n")
        with path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            for row in rows:
                writer.writerow([row.get(column, "") for column in header])
        counts[name] = len(rows)
    return counts


def merge_extra_source(primary_dir: Path, source_dir: Path, source: ExtraSource) -> dict[str, int]:
    tables = select_source_tables(source_dir, source, primary_timezone(primary_dir))
    if not tables["trips"][1]:
        LOGGER.warning("Extra source %s has no trips in its region; nothing merged", source.id)
        return {}
    sort_max = max_route_sort_order(primary_dir)
    counts = append_tables(primary_dir, tables, None if sort_max is None else sort_max + 1)
    LOGGER.info(
        "Merged extra source %s: %s; routes: %s",
        source.id,
        ", ".join(f"{name}={count}" for name, count in counts.items()),
        ", ".join(sorted(f"{row.get('route_short_name', '')} {row.get('route_long_name', '')}".strip() for row in tables["routes"][1])),
    )
    return counts

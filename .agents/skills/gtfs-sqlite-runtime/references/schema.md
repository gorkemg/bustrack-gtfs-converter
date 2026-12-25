# Schema and GTFS Differences

This repository converts each GTFS `.txt` file into a SQLite table with the same base name:

- `stops.txt` -> `stops`
- `routes.txt` -> `routes`
- `trips.txt` -> `trips`
- `stop_times.txt` -> `stop_times`
- and so on for every discovered GTFS `.txt` file

Because the import walks the feed's actually present `.txt` files and preserves header-defined columns, two agencies do not necessarily produce identical SQLite schemas. Table presence, column presence, row counts, and some indexes can legitimately vary across agencies and across feed revisions of the same agency.

## Import behavior

- Table names come from filenames without `.txt`.
- Column names come from the CSV header row unchanged.
- Rows are imported as-is, except empty strings become `NULL`.
- The converter drops and recreates GTFS tables on each run.
- The converter does not create SQLite primary keys, foreign keys, or unique constraints for GTFS tables.

## SQLite type inference

The converter uses simple name-based inference:

- `REAL`
  - explicit known columns: `amount`, `shape_dist_traveled`, `shape_pt_lat`, `shape_pt_lon`, `stop_lat`, `stop_lon`
  - any column ending in `_lat` or `_lon`
- `INTEGER`
  - explicit known columns such as `direction_id`, `drop_off_type`, `pickup_type`, `route_type`, `wheelchair_accessible`, `wheelchair_boarding`, `stop_sequence`, `timepoint`, `exception_type`
  - any column ending in `_sequence`, `_sort_order`, `_count`, or `_type`
- `TEXT`
  - everything else

Important consequences:

- GTFS dates like `20260503` stay `TEXT`, not a date type.
- GTFS datetimes are not normalized into timestamp columns.
- GTFS times like `27:15:00` stay `TEXT`, which is correct for transit service days.
- IDs such as `trip_id`, `route_id`, `service_id`, `stop_id`, `shape_id` stay `TEXT`.

## Project-specific additions

### `app_metadata`

The converter creates a key-value table:

```sql
CREATE TABLE app_metadata (
  key TEXT PRIMARY KEY,
  value TEXT
)
```

All values are physically stored as `TEXT`, but their semantic meaning differs:

| Key | Meaning | Semantic type | Example |
| --- | --- | --- | --- |
| `build_timestamp` | UTC build time of conversion | ISO-8601 datetime string | `2026-05-03T12:34:56+00:00` |
| `build_id` | Unique build identifier | UUID string | `550e8400-e29b-41d4-a716-446655440000` |
| `agency_id` | Agency from `config/agencies.json` | String enum | `pvta`, `uta` |
| `git_commit_sha` | Converter revision | Git SHA string | `abc123...` |
| `workflow_run_id` | GitHub Actions run identifier | String containing integer-like ID | `987654321` |
| `feed_start_date` | Effective service period start | GTFS date string `YYYYMMDD` | `20260501` |
| `feed_end_date` | Effective service period end | GTFS date string `YYYYMMDD` | `20261231` |
| `gtfs_source_filename` | Local extracted folder name used as source | String | `pvta` |
| `schema_version` | App-facing schema contract version | String | `1.7` |

Notes:

- `feed_start_date` and `feed_end_date` are taken from `feed_info.txt` when both fields exist there.
- If `feed_info.txt` is missing or incomplete, the converter falls back to the first row of `calendar.txt`.
- `app_metadata` is recreated on every conversion run.

### `routes.route_rt_id`

The converter adds this non-standard column:

```sql
ALTER TABLE routes ADD COLUMN route_rt_id TEXT NOT NULL DEFAULT ''
```

Meaning:

- `route_rt_id` is the app/realtime-facing route identifier.
- For most agencies, it defaults to `route_id`.
- For `pvta`, the converter tries to map GTFS routes to provider realtime route IDs using the PVTA route details feed at:
  - `https://bustracker.pvta.com/InfoPoint/rest/routedetails/getallroutedetails`
- That payload is cached locally at:
  - `internal/assets/cache/pvta_routedetails_https_v2.json`

PVTA matching priority:

1. GTFS `routes.route_id` -> provider `ShortName`
2. GTFS `routes.route_short_name` -> provider `ShortName`
3. GTFS `routes.route_id` -> provider `RouteAbbreviation`

If no PVTA match is found, `route_rt_id` falls back to `route_id`.

### `canonical_routes` and `canonical_route_stops` (schema_version >= 1.1)

The converter derives one canonical, maximum-extent stop ordering per `(route_id, direction_id)` by merging all trip variants (including short-turn trips) into a directed graph and flattening it with a topological sort (the "topological superset"). This gives linear UI components (e.g. Live Activity progress bars) a single stable stop axis per direction.

```sql
CREATE TABLE canonical_routes (
  route_id TEXT,
  direction_id INTEGER,
  direction_label TEXT,
  start_stop_id TEXT,
  end_stop_id TEXT,
  total_distance REAL,
  PRIMARY KEY (route_id, direction_id)
);

CREATE TABLE canonical_route_stops (
  route_id TEXT,
  direction_id INTEGER,
  stop_id TEXT,
  superset_sequence INTEGER,
  progress_ratio REAL,
  PRIMARY KEY (route_id, direction_id, stop_id),
  FOREIGN KEY (route_id, direction_id) REFERENCES canonical_routes(route_id, direction_id)
);
```

Semantics:

- `route_id` is the GTFS route ID (join to `routes.route_id`; map to `route_rt_id` via `routes` when talking to realtime APIs).
- `direction_id` is the GTFS direction; feeds without a `direction_id` column collapse to `0`.
- `direction_label` is the most frequent non-empty `trip_headsign` of the direction group (ties resolved by the longest trip, then lexicographically); empty string when no headsign exists.
- `superset_sequence` starts at `0` and orders stops along the canonical line.
- `progress_ratio` is the cumulative haversine distance up to the stop divided by `total_distance` (meters); the first stop is exactly `0.0`, the last exactly `1.0`. When no coordinates are usable, ratios fall back to uniform spacing and `total_distance` is `0.0`.
- Each stop appears at most once per `(route_id, direction_id)`; cycles in the merged graph (loop routes, feed anomalies) are broken by removing the lowest-frequency edge, so ring services are approximated linearly.
- Groups that cannot form a line (fewer than 2 connected stops) are skipped.
- The `FOREIGN KEY` clause is declarative only; SQLite does not enforce it without `PRAGMA foreign_keys`.
- Both tables are dropped and recreated on every conversion run.

Indexes:

- `canonical_route_stops (route_id, direction_id, superset_sequence)` — ordered read path for one direction
- `canonical_route_stops (stop_id)` — reverse lookup from a stop to its canonical positions

### `stop_times.arrival_secs` / `stop_times.departure_secs` (schema_version >= 1.3)

Integer twins of `arrival_time` / `departure_time`: seconds since the start of the service day (GTFS "noon minus 12h"), so `25:10:00` is `90600` and belongs to the previous service day. `NULL` where the text column is empty. Index `idx_stop_times_stop_id_departure_secs (stop_id, departure_secs)`.

- Compare, filter and sort with these columns, never with the text: GTFS allows `5:30:00`, and text order puts it after `10:00:00`. Previous-day rows are `COALESCE(departure_secs, arrival_secs) >= 86400`.
- The text columns stay unchanged (zero padded since 2026-12-10) for older clients.
- Backward compatible: clients read columns by name, and optional GTFS columns already vary per feed. Clients built before 1.3 ignore the new columns.
- Release validation rejects a 1.3 pack where a non-empty time has no seconds value.

### `canonical_stop_counterparts` (schema_version >= 1.2)

GTFS has no standard link between a stop and its opposite-direction twin across the street. The converter derives that link per `(route_id, direction_id)` from the canonical tables so apps can offer a "switch direction" affordance on a stop page.

```sql
CREATE TABLE canonical_stop_counterparts (
  route_id TEXT,
  direction_id INTEGER,
  stop_id TEXT,
  counterpart_stop_id TEXT,
  counterpart_direction_id INTEGER,
  counterpart_distance REAL,
  match_type TEXT,
  PRIMARY KEY (route_id, direction_id, stop_id),
  FOREIGN KEY (route_id, direction_id) REFERENCES canonical_routes(route_id, direction_id)
);
```

Semantics:

- One row per stop of a canonical direction group whose route also has an opposite direction group. Loop routes and one-directional groups produce no rows — the absence of a row means "no direction switch possible here" and is intentional.
- `counterpart_stop_id` is a stop of the **same route** in the **opposite direction** (`counterpart_direction_id = 1 - direction_id`).
- `counterpart_distance` is the haversine distance in meters (`0.0` for `same_stop`; `NULL` when coordinates are missing).
- `match_type` explains the pairing provenance:
  - `same_stop` — the stop itself serves both directions (terminals, hubs); no street crossing needed.
  - `parent_station` — both stops share a GTFS `parent_station` (authoritative; no distance/mirror constraint).
  - `paired` — geometric match: nearest opposite-direction stop within 150 m whose mirrored linear position (`|p - (1 - p_counterpart)| <= 0.15`) confirms it lies on the corresponding section of the line.
- Pairings are computed independently per direction, so rows are not guaranteed to be perfectly symmetric.
- For a human-readable direction hint, join the counterpart to `canonical_routes` and display its `direction_label`:

```sql
SELECT c.counterpart_stop_id, s.stop_name, r.direction_label, c.match_type
FROM canonical_stop_counterparts c
JOIN canonical_routes r
  ON r.route_id = c.route_id AND r.direction_id = c.counterpart_direction_id
JOIN stops s ON s.stop_id = c.counterpart_stop_id
WHERE c.stop_id = ?;
```

Index:

- `canonical_stop_counterparts (stop_id)` — lookup of all counterpart rows for a stop page

### Transfer tables (schema_version >= 1.4)

Built by `scripts/stop_transfers.py` after the canonical tables. All three tables always exist; a feed without trips leaves them empty.

```sql
CREATE TABLE stop_lines (
  stop_id TEXT, route_id TEXT, direction_id INTEGER,
  departures_per_week INTEGER,   -- boardable departures in the reference week
  service_days INTEGER,          -- bit 0 = Monday ... bit 6 = Sunday of that week
  first_departure_secs INTEGER,  -- service-day seconds, like stop_times.departure_secs
  last_departure_secs INTEGER,
  PRIMARY KEY (stop_id, route_id, direction_id)
) WITHOUT ROWID;

CREATE TABLE stop_transfers (
  from_stop_id TEXT, to_stop_id TEXT,
  distance_m INTEGER,            -- haversine
  walk_m INTEGER, walk_secs INTEGER,
  walk_source TEXT,              -- estimate (distance x 1.3 at 1.2 m/s); later osr
  match_type TEXT,               -- parent_station | nearby | rail_hub | gtfs_transfer
  min_transfer_secs INTEGER,     -- transfers.txt type 2 only
  PRIMARY KEY (from_stop_id, to_stop_id)
) WITHOUT ROWID;

CREATE TABLE canonical_route_transfers (
  route_id TEXT, direction_id INTEGER, stop_id TEXT,
  transfer_route_id TEXT,
  via_stop_id TEXT,              -- = stop_id for a same-stop transfer
  walk_secs INTEGER,             -- 0 for a same-stop transfer
  role TEXT,                     -- best | along | rare
  sort_key INTEGER,              -- 0.. per stop: rail first, then walk, then natural name
  PRIMARY KEY (route_id, direction_id, stop_id, transfer_route_id)
) WITHOUT ROWID;
```

Semantics:

- The reference week is the busiest of the first Monday-to-Sunday weeks from `feed_start_date`, so a holiday or semester break does not define a line's normal service.
- `stop_lines` has a row for every line that calls at a stop, also one that only terminates there (`departures_per_week = 0`). A trip's last stop and `pickup_type = 1` calls never count as departures.
- `stop_transfers` is symmetric for geometric matches and excludes the stop itself. `rail_hub` pairs are 150 to 400 m apart with rail on at least one side (route types 0, 1, 2, 5, 7, 12 and the extended rail/tram ranges).
- `canonical_route_transfers` lists, per canonical stop, every other line a rider can board at that stop or a `stop_transfers` neighbour, via the neighbour with the shortest walk. It leaves out the route's own family (same `route_short_name`, or `family_pattern` variants such as `B43E` for `B43`), `exclude_routes` matches and lines without departures there. Roles: `best` = highlight here (shortest walk within a run of consecutive stops where the line is reachable, earliest on ties); `along` = reachable, but better at another stop of the run; `rare` = fewer than `min_departures_per_week`.
- Directions and headsigns of a transfer line at the via stop come from `stop_lines` joined with `canonical_routes.direction_label`.

```sql
-- badges for the route line sheet
SELECT t.stop_id, t.role, t.walk_secs, t.via_stop_id,
       r.route_short_name, r.route_color, r.route_text_color, r.route_type
FROM canonical_route_transfers t
JOIN routes r ON r.route_id = t.transfer_route_id
WHERE t.route_id = ? AND t.direction_id = ?
ORDER BY t.stop_id, t.sort_key;
```

### Station tables (schema_version >= 1.5)

Built by `scripts/station_groups.py` after the transfer tables. Both tables always exist.

```sql
CREATE TABLE station_groups (
    station_id TEXT PRIMARY KEY,   -- GTFS stop_id of the location_type 1 row, or "station:<slug>" when inferred
    station_name TEXT NOT NULL,
    station_lat REAL NOT NULL,     -- GTFS station coordinate, or centroid of the members when inferred
    station_lon REAL NOT NULL,
    kind TEXT NOT NULL,            -- 'hub' (3+ members) | 'pair' (2 members)
    source TEXT NOT NULL,          -- 'gtfs' | 'inferred'
    member_count INTEGER NOT NULL
);
CREATE TABLE station_group_members (
    station_id TEXT NOT NULL,
    stop_id TEXT NOT NULL,         -- served location_type 0 stop, in at most one station
    label TEXT NOT NULL,           -- "Bay 7", "E", "Main / Masonic (W)", "→ East Towne"; never empty
    sort_order INTEGER NOT NULL,   -- natural order of the labels
    PRIMARY KEY (station_id, stop_id)
);
CREATE UNIQUE INDEX idx_station_group_members_stop_id ON station_group_members (stop_id);
```

- Clients should not draw `location_type` 1 rows as stops: they never have departures. Map such a row to its group via `station_groups.station_id`.
- `inferred` stations exist only for agencies with `stations.infer` in `config/agencies.json` (UTA).

### Route pattern tables (schema_version >= 1.6)

Built by `scripts/route_patterns.py` after the station tables. All four tables always exist.

```sql
CREATE TABLE route_patterns (
    pattern_id TEXT PRIMARY KEY,      -- "<route_id>:<direction_id>:<12 hex of sha1(route, direction, shape, stops)>"
    route_id TEXT NOT NULL,
    direction_id INTEGER NOT NULL,    -- 0 when the feed has no direction_id
    shape_id TEXT,                    -- NULL when the trips carry no shape; part of the pattern key
    first_stop_id TEXT NOT NULL,
    terminal_stop_id TEXT NOT NULL,   -- short-turn label source
    stop_count INTEGER NOT NULL,
    trip_count INTEGER NOT NULL,      -- trips over the whole feed period, not per service day
    headsign TEXT NOT NULL,           -- most common trip_headsign ('' when none)
    is_primary INTEGER NOT NULL       -- exactly one 1 per (route_id, direction_id): max trip_count, ties to smaller pattern_id
);
CREATE INDEX idx_route_patterns_route_direction ON route_patterns (route_id, direction_id);
CREATE TABLE route_pattern_stops (
    pattern_id TEXT NOT NULL,
    stop_sequence INTEGER NOT NULL,   -- 0-based order within the pattern
    stop_id TEXT NOT NULL,
    PRIMARY KEY (pattern_id, stop_sequence)
);
CREATE TABLE trip_patterns (
    trip_id TEXT PRIMARY KEY,
    pattern_id TEXT NOT NULL
);
CREATE INDEX idx_trip_patterns_pattern_id ON trip_patterns (pattern_id);
CREATE TABLE shape_simplified (
    shape_id TEXT PRIMARY KEY,        -- only shapes used by a pattern
    tolerance_m REAL NOT NULL,        -- Douglas-Peucker tolerance (5)
    point_count INTEGER NOT NULL,
    polyline TEXT NOT NULL            -- Google encoded polyline, precision 1e5, lat before lon, in shape_pt_sequence order
);
```

- Patterns running on a service day: `trip_patterns` joined with `trips.service_id` and the calendar.
- Map line per route and direction: the primary pattern's `shape_id`, or sum `trip_count` per `shape_id` when a client prefers per-shape weight.


### `stop_street_anchors` (schema_version >= 1.7)

```sql
CREATE TABLE stop_street_anchors (
  stop_id TEXT PRIMARY KEY,
  anchor_lat REAL NOT NULL,
  anchor_lon REAL NOT NULL,
  distance_m REAL NOT NULL,
  highway TEXT NOT NULL
);
```

- One row per stop or station (`location_type` 0, empty or 1) that has a drivable OSM street within 40 m: the closest point on the street's centre line, its distance from the GTFS point and the OSM `highway` class.
- Purpose: the query point for Apple Look Around (`MKLookAroundSceneRequest` searches only a few metres around its coordinate). Ask at the anchor first, then at `stops.stop_lat/stop_lon`; at most two requests, only on user action.
- `highway` = `manual`: a hand-set point from `config/street_anchor_overrides.json` (source OSM, aerial imagery or local knowledge, never Apple), up to 100 m from the stop. Clients treat it like any other anchor.
- No row: no drivable street within 40 m. An empty table: the pack was built without OSM input; fall back to the GTFS point.
- OSM-derived (ODbL). When rows exist, `app_metadata` has `street_anchors_license`, `street_anchors_attribution` and `street_anchors_osm_timestamp`.
- Never fill or correct this table from Apple data (Apple's licence forbids a database built from its map data).

## Merged extra sources

A variant build of an agency (`{agency}.{variant}.sqlite.zip`, offered only via `feeds.json` `variants`, marked by `app_metadata.variant_requires`) contains trips from merged `extra_sources` (see README, for example Amtrak and CTrail Hartford Line rail in `pvta`). Their ids are prefixed (`amtrak-…`, `ctrail-…`), their routes carry their own `agency_id` and usually `route_type = 2`, and they have no realtime feed (`route_rt_id` equals the prefixed `route_id`). `app_metadata.agency_id`, `feed_start_date` and `feed_end_date` always describe the primary feed. The primary `{agency}.sqlite.zip` never contains extra sources. Clients that list or style routes should group by `route_type` / `agency_id` rather than assume every route is a bus of the primary agency.

## Why agency artifacts differ

Agency-specific SQLite differences are expected, not an error condition.

Primary drivers:

- Different agencies publish different optional GTFS files, so one database may include tables that another does not.
- Different agencies publish different header sets inside the same GTFS file class, so column sets may diverge.
- Feed size and service modeling vary, so row counts, file sizes, and date coverage differ.
- The converter only creates indexes whose required columns exist, so index sets can vary slightly with schema shape.
- `pvta` has provider-specific realtime route ID enrichment for `routes.route_rt_id`; most other agencies simply retain `route_id` semantics in that field.

Practical consequence:

- client code should verify table and column existence for agency-specific queries rather than assuming one monolithic canonical schema

## Recommended indexes

The converter creates these indexes when the needed columns exist:

- `stop_times`
  - `(trip_id)`
  - `(stop_id, departure_time)`
  - `(stop_id, arrival_time)`
  - `(stop_sequence)`
- `trips`
  - `(trip_id)`
  - `(service_id, route_id)`
  - `(trip_headsign)`
  - `(shape_id)`
- `calendar`
  - `(start_date, end_date)`
  - `(service_id, start_date, end_date)`
- `calendar_dates`
  - `(date, service_id)`
  - `(service_id, date)`
- `routes`
  - `(route_id)`
  - `(route_rt_id)` after enrichment
- `shapes`
  - `(shape_id)`
- `stops`
  - `(stop_id)`
  - `(stop_id, stop_lat, stop_lon)`

## Validation performed by the converter

After building the DB, the converter validates:

- row counts per GTFS file match CSV-to-SQLite
- `stops`, `trips`, and `stop_times` are not empty
- `canonical_routes` exists and is not empty
- `canonical_stop_counterparts` exists (may be empty for loop-only feeds)
- `stop_lines`, `stop_transfers` and `canonical_route_transfers` exist; `validate_release.py` additionally rejects 1.4 packs with an empty `stop_lines`, self pairs, distances over 500 m outside stations, unknown stops or routes, or a route listed as its own transfer
- `app_metadata` exists and is populated by the build flow

## Good inspection queries

```sql
SELECT key, value FROM app_metadata ORDER BY key;
SELECT route_id, route_short_name, route_rt_id FROM routes ORDER BY route_id LIMIT 50;
SELECT name, sql FROM sqlite_master WHERE type = 'index' ORDER BY name;
PRAGMA table_info(routes);
PRAGMA table_info(app_metadata);
```

# BusTrack GTFS Data Engine

A serverless GTFS Schedule pipeline that downloads transit feeds, converts them into SQLite databases, validates the result, and publishes versioned release artifacts for mobile clients.

## Core Architecture

The repository keeps feed processing out of the production app stack. Conversion, indexing, validation, release creation, and rollback preparation run in GitHub Actions, while client applications consume prebuilt SQLite artifacts by agency tag.

### Data Pipeline Stages
1. **Ingestion:** Automated retrieval of GTFS ZIP archives via authenticated HTTP requests.
2. **Transformation:** Python-based conversion of GTFS `.txt` source files into SQLite tables derived from the feed headers.
3. **Performance Optimization:** Post-import creation of query-oriented SQLite indexes.
4. **Validation:** Row-count validation, required-table sanity checks, and metadata generation for app-side verification.
5. **Distribution:** Multi-tier release strategy via GitHub's global CDN.

---

## Release & Redundancy Strategy

To ensure zero-downtime and high reliability for mobile end-users, this repository employs a triple-tier release model.

| Tier | Tag / Format | Scope | Purpose |
| :--- | :--- | :--- | :--- |
| **Production** | `{agency}` | Stable | Primary endpoint for production mobile applications. |
| **Previous** | `{agency}-previous` | Backup | Immediate rollback point in case of data inconsistencies. |
| **Archive** | Draft release `{agency} Archive YYYYMMDD-HHMM` (untagged) | Historical | Immutable record for audit trails and regression testing. Stored as maintainer-only draft releases so archive runs do not clutter the tags page. |
| **Beta** | `{agency}-prerelease` | Testing | Rolling pre-release built from the `staging` pointer for app-side testing. |
| **Next** | `{agency}-next` | Staged | Future-dated feed held back until its first service day (see below). Pre-release, only exists while a feed is waiting. |

### Future-dated feeds (`{agency}-next`)

Agencies sometimes publish a feed whose service starts days later and that no longer contains the current service (UTA, 2026-11-25). Publishing it immediately would leave clients without departures until the start date. The production sync therefore decides per new feed (`scripts/feed_activation.py decide`, dates are service days in the feed's `agency_timezone`):

- **stage** when the new feed starts after today *and* the current `{agency}` feed still covers today: the feed goes to the pre-release `{agency}-next`, `{agency}` and `{agency}-previous` stay untouched, and later cron runs skip the unchanged upstream feed (`matches_staged_next_release`).
- **publish** otherwise, as before; an older `{agency}-next` is deleted because the new production feed supersedes it.

`.github/workflows/gtfs-promote-next.yml` runs daily shortly after midnight US time. For every `{agency}-next` whose start date has begun (`feed_activation.py due`), it validates the asset, keeps the replaced production SQLite as `{agency}-previous`, uploads the staged assets and release notes (including the `source_etag` marker) to `{agency}`, deletes `{agency}-next` and rebuilds the production MOTIS data.

Each agency release also carries `{agency}.gtfs.zip`: the same feed as a normalized GTFS archive (every field trimmed, times zero padded to `HH:MM:SS`). Routing engines consume it; UTA's source feed has times such as `" 4:15:00"` that strict parsers misread. The manual rollback restores only the SQLite asset.

The repository does not rely on GitHub's global `Latest` badge. Clients are expected to fetch explicit agency tags such as `pvta` or `uta`.

### Beta Channel

Every push to the `staging` pointer (moved by *Promote*, see [docs/release-flow.md](docs/release-flow.md)) triggers the sync workflow in beta mode (see `.github/workflows/gtfs-staging-prerelease.yml`):

- The converter always runs with `--force-update`, so an artifact is produced even when the upstream GTFS feed is unchanged — the point is to test converter changes, not feed changes.
- The result is published as a GitHub pre-release under the rolling tag `{agency}-prerelease`, with the asset name `{agency}.sqlite.zip` replaced on each run.
- Production tags (`{agency}`, `{agency}-previous`, archive tags) are never created or modified by beta runs, so production clients remain unaffected.
- Scheduled runs, manual production dispatches and `config/agencies.json` changes reaching the `production` pointer publish through the production tiers only, always with code checked out from `production`. Merging into `main` publishes nothing.

### Sync Cadence and Release Timing

The scheduled sync workflow uses the cron expression `15 4 * * 0,3,5`. In nominal UTC terms, the repository checks for upstream GTFS updates at:

- Sunday `04:15 UTC`
- Wednesday `04:15 UTC`
- Friday `04:15 UTC`

That yields a deterministic `3-2-2` day cadence, which is why the project can be described as running "roughly every 2-3 days".

Operationally important caveats:

- GitHub Actions scheduled workflows are not a hard real-time scheduler. The run may start later than the cron expression, especially under platform load or queue contention.
- The cron timestamp should therefore be treated as the earliest intended check time, not as a guaranteed publication timestamp.
- Releases are only created for an agency when the converter actually produces a new `.sqlite.zip` artifact. If upstream source metadata indicates no change, the scheduled run may complete without publishing a fresh release.
- When a run does publish, archive tags such as `{agency}-YYYYMMDD-HHMM` use the workflow's UTC execution timestamp, so observed release times typically cluster shortly after the scheduled check window, but with GitHub-induced delay and per-agency matrix runtime variance.

For consumers that want to poll after the repository, the robust strategy is:

- anchor downstream polling to the nominal `04:15 UTC` schedule
- add tolerance for GitHub scheduling delay
- add tolerance for converter runtime and per-agency matrix execution
- avoid assuming that a new release exists immediately at `04:15 UTC`

---

## Metadata Specification (`app_metadata`)

Every generated SQLite database contains an `app_metadata` table. This serves as a "Digital Passport" for the dataset, allowing mobile clients to perform atomic validation before activating a new database version.

| Key | Description |
| :--- | :--- |
| `agency_id` | Unique identifier (e.g., `pvta`, `uta`) to prevent cross-agency data loading. |
| `build_timestamp` | ISO-8601 timestamp of the conversion process. |
| `schema_version` | Internal versioning of the database structure. Current version: `1.7` (1.1 canonical route tables, 1.2 opposite-direction stop counterparts, 1.3 integer `arrival_secs`/`departure_secs` in `stop_times`, 1.4 transfer tables, 1.5 station tables, 1.6 route patterns and simplified shapes, 1.7 street anchors for Look Around). Minor versions only add tables or columns; apps check the major version. |
| `git_commit_sha` | The exact version of the conversion logic used. |
| `workflow_run_id` | Reference to the GitHub Action run for full traceability. |
| `feed_start_date` | Commencement date of the GTFS schedule validity. |
| `feed_end_date` | Expiration date of the GTFS schedule validity. |

`feed_start_date` and `feed_end_date` are resolved from `feed_info.txt` when available, with a fallback to `calendar.txt`.

---

## Canonical Routes (Topological Superset)

Since `schema_version` `1.1`, every database additionally contains two derived tables: `canonical_routes` and `canonical_route_stops`. For each `(route_id, direction_id)` pair, the converter merges all trip variants — including short-turn trips — into a weighted directed graph and flattens it via topological sort into a single maximum-extent stop ordering. Each stop carries a `progress_ratio` (`0.0` at the first stop, `1.0` at the last, based on cumulative haversine distance), which lets linear UI components such as Live Activities position a vehicle on one stable axis per direction. Cycles caused by loop routes or feed anomalies are broken deterministically by removing the lowest-frequency edge. Full column semantics are documented in `.agents/skills/gtfs-sqlite-runtime/references/schema.md`.

Since `schema_version` `1.2`, the derived table `canonical_stop_counterparts` additionally links each stop to its opposite-direction twin per route ("the stop across the street"). Matching prefers GTFS `parent_station` grouping where present, otherwise pairs the nearest opposite-direction stop within 150 m whose mirrored `progress_ratio` confirms the corresponding line section. Loop routes yield no counterpart rows by design.

---

## Transfers (schema 1.4)

Since `schema_version` `1.4`, every database contains three derived tables for "where can I switch lines" UI, like the transfer strip in a metro car (`scripts/stop_transfers.py`):

| Table | One row per | Purpose |
| :--- | :--- | :--- |
| `stop_lines` | `(stop_id, route_id, direction_id)` | Lines calling at a stop, with boardable departures in a reference week, weekday bitmask and first/last departure. Stop pages, filters. |
| `stop_transfers` | `(from_stop_id, to_stop_id)` | Other stops within walking distance: same `parent_station`, within `bus_radius_m` (150 m), or within `rail_radius_m` (400 m) when either stop has rail. Walks are estimates (`walk_source = estimate`) until street-graph walks are wired in. |
| `canonical_route_transfers` | `(route_id, direction_id, stop_id, transfer_route_id)` | Ready-made transfer badges for the route line sheet, with `via_stop_id`, `walk_secs`, `role` (`best`, `along`, `rare`) and `sort_key`. |

`transfers.txt` is barely maintained by PVTA and UTA; it is honoured where present (type 3 removes a pair, type 2 sets `min_transfer_secs`). A line reachable at several consecutive stops of a route is `best` only at the stop with the shortest walk, so a sheet highlights it once instead of at every stop of a shared corridor. The route's own family and helper trips are left out via the optional per-agency `transfers` block in `config/agencies.json`:

```json
"transfers": {
  "bus_radius_m": 150,
  "rail_radius_m": 400,
  "family_pattern": "^(.*\\d)(E|NS)$",
  "exclude_routes": ["T\\d+", "UMG"],
  "min_departures_per_week": 5
}
```

The tables are additive: apps that check only the major schema version ignore them. Column semantics: `.agents/skills/gtfs-sqlite-runtime/references/schema.md`.

## Stations (schema 1.5)

Since `schema_version` `1.5`, every database contains two derived tables that group stops belonging to one place (`scripts/station_groups.py`):

| Table | One row per | Purpose |
| :--- | :--- | :--- |
| `station_groups` | station | `station_id`, display name, centre, `kind` (`hub` for 3+ stops, `pair` for 2), `source` (`gtfs`, `inferred`), `member_count` |
| `station_group_members` | stop of a station | `label` for the UI ("Bay 7", "E", "Main / Masonic (W)", or "→ headsign" when the name says nothing) and `sort_order`; a stop belongs to at most one station |

`source = gtfs` comes from `location_type` 1 stations and their children's `parent_station`; its `station_id` is the station row's `stop_id`, so an app that hides those rows (they never have departures) can map them to the group. Feeds without stations (UTA) can opt in to inference: stops whose name ends in a hub keyword (Station, Transit Center, Central, P+R, ...) and is equal after removing the bay or direction suffix, chained within `link_m` and spanning at most `max_span_m`:

```json
"stations": {
  "infer": true,
  "link_m": 150,
  "max_span_m": 300,
  "deny": ["Some Station"]
}
```

`deny` lists base names that must not be grouped. Only served stops are members, and a station needs two. The tables are additive: apps that check only the major schema version ignore them. Concept: bustrack-iOS `docs/station-grouping.md`.

## Route patterns (schema 1.6)

Since `schema_version` `1.6`, every database contains four derived tables that describe which stop sequences of a route actually run (`scripts/route_patterns.py`). `canonical_route_stops` stays the merged superset axis; the pattern tables add the variants behind it:

| Table | One row per | Purpose |
| :--- | :--- | :--- |
| `route_patterns` | distinct (route, direction, ordered stops, shape) | `first_stop_id`, `terminal_stop_id`, `stop_count`, `trip_count` over the whole feed, most common `headsign`, `is_primary` |
| `route_pattern_stops` | stop of a pattern | ordered `stop_id`s (`stop_sequence` from 0) |
| `trip_patterns` | trip | `trip_id` -> `pattern_id` |
| `shape_simplified` | shape used by a pattern | Google encoded polyline (precision 5) after Douglas-Peucker with 5 m tolerance; the raw `shapes` table stays |

`is_primary` is 1 for exactly one pattern per route and direction: the most trips, ties to the smaller `pattern_id`. A map that draws one line per route and direction can use the primary pattern's shape; short turns are the non-primary patterns, labelled by their `terminal_stop_id`. Which patterns run on a given day comes from `trip_patterns` joined with the calendar. `pattern_id` is `<route_id>:<direction_id>:<hash>` and stays stable while the stop sequence and shape do not change. Measured on the 2026-12-20 packs: PVTA 449 patterns for 123 route directions (R44 outbound 34), UTA 225 for 180; about +0.5 MB (PVTA) and +0.3 MB (UTA) compressed. The tables are additive: apps that check only the major schema version ignore them. Concept: bustrack-iOS `docs/route-line-sheet.md` (E7).

## Street anchors for Look Around (schema 1.7)

Since `schema_version` `1.7`, every database contains `stop_street_anchors` (`scripts/street_anchors.py`): for each stop and station (`location_type` 0, empty or 1) the closest point on the centre line of a drivable OpenStreetMap street, at most 40 m away.

| Column | Meaning |
| :--- | :--- |
| `stop_id` | GTFS stop (primary key) |
| `anchor_lat`, `anchor_lon` | point on the street, WGS84 |
| `distance_m` | distance from the GTFS stop point, metres |
| `highway` | OSM street class of that way (`residential`, `service`, `primary`, ...) |

Why: Apple's `MKLookAroundSceneRequest` only searches a few metres around the coordinate it is given, and Look Around is recorded from the street, while GTFS points sit at the curb, in a waiting area or a bus loop. Haigis Mall, Integrative Learning Center and Fine Arts Center (UMass) had no scene at the GTFS point but did 15-50 m away (measured 2026-12-23, bustrack-iOS `docs/look-around.md`). Apps ask at the anchor first and then at the GTFS point. A stop without a row has no drivable street within 40 m.

Drivable means `highway` trunk to residential, `living_street`, `service` and `road` (and their `_link`s); motorways (no stop is on one), parking aisles, driveways, tunnels, `area=yes` and ways closed to cars (`access`/`vehicle`/`motor_vehicle`/`motorcar=no`, the most specific key wins) are left out. Private roads stay in: campus roads are often private, and Apple records some of them.

Rules: anchors come from OSM only. Never derive or correct them from Apple data (probing Look Around around a stop and storing where a scene was found would build a database from Apple map data, which Apple's licence forbids). The table is ODbL data: when it has rows, `app_metadata` carries `street_anchors_license` (`ODbL-1.0`), `street_anchors_attribution` and `street_anchors_osm_timestamp`.

Manual anchors: where a GTFS point is confirmed to be far from the real stop, `config/street_anchor_overrides.json` gives the real stop position by hand, per agency and `stop_id`, up to 100 m from the GTFS point. It is snapped to the closest drivable street within 40 m like a GTFS point (used as given when there is none) and stored with `highway` = `manual`. Every entry needs `source`: `osm` (a point on an OSM way), `aerial` (public orthophotos such as MassGIS or UGRC) or `local` (own knowledge of the place, for example where the shelter stands), plus a `note`. A point chosen because Apple Maps shows Look Around there, or found by probing Look Around, is not allowed (decision 2026-12-25). Example:

```json
{
  "pvta": [
    {"stop_id": "example", "lat": 42.0, "lon": -72.0, "source": "local", "note": "where the shelter stands"}
  ],
  "uta": []
}
```

Overrides apply at the next pack build (production: *GTFS Sync & Release* with `force_update`). An entry whose stop no longer exists, or that is more than 100 m away, is skipped with a warning. Every build lists the stops without any anchor in the workflow summary ("Street anchors"); new stops show up there and can be checked in the app.

Input: GTFS Sync & Release restores the weekly OSM clip that the MOTIS workflow caches (or downloads the Geofabrik extract when none is cached), keeps the drivable streets with `osmium tags-filter "$(python scripts/street_anchors.py osmium-filter)"`, exports them with `osmium export -f geojsonseq` and passes the file as `convert.py --osm-roads`. Without OSM (local runs, a Geofabrik outage) the table exists but is empty, with a warning; the timetable is never held back. The table is additive: apps that check only the major schema version ignore it.

## Operations & Maintenance

### Local Conversion

Run the converter directly against a local GTFS folder:

```bash
python scripts/convert.py path/to/feed --output data/custom.sqlite
```

Run the agency-based flow using the configured URL from `config/agencies.json`:

```bash
python scripts/convert.py --agency pvta --cleanup-extracted
```

### Adding a New Agency
To integrate a new transit agency, append its configuration to `config/agencies.json`:

```json
{
  "id": "new-agency-id",
  "url": "https://source-url.com/gtfs.zip"
}
```

That is sufficient for normal operation. The sync workflow derives its agency matrix directly from `config/agencies.json`, and a push to that file also triggers the workflow.

The rollback workflow also validates the entered agency ID against `config/agencies.json`, so no workflow edits are required when onboarding a new agency.

Optional `fallback_urls` name mirrors for when the agency's own server is down. A mirror can lag behind, so scheduled runs keep a published release (the run warns and reports "unchanged") and use a mirror only for the first release and for forced builds.

An agency also needs an entry in `config/routing.json` (bounding box, Geofabrik extract, optional GTFS-RT URLs, smoke-test trip) so the routing dataset covers it; a test keeps both files in sync. With `"shared_dataset": false` (Madison) it gets street and places packs but stays out of the MOTIS dataset of the shared routing server, which has no memory for another timetable. It gets a dataset of its own instead, release `motis-{agency}` (`motis-{agency}-prerelease` on staging), without geocoding, for the agency's own server.

### Extra Sources (merged regional feeds)
An agency may list `extra_sources`: further GTFS feeds (for example Amtrak and CTrail Hartford Line for `pvta`) whose regional trips are merged into a **variant** build (`scripts/extra_sources.py`). The primary `{agency}.sqlite.zip` / `{agency}.gtfs.zip` stay exactly the upstream feed, so older apps, the backend and MOTIS are unaffected.

- The variant (`"variant": {"name": "rail", "requires": ["rail"]}`) is written as `{agency}.{name}.sqlite.zip` + `{agency}.{name}.gtfs.zip`, with `app_metadata.variant_requires` (e.g. `rail`).
- It is published only through `feeds.json`: each feed may carry `variants: [{"requires": ["rail"], "assets": {"sqlite": …, "gtfs": …}}]`. Apps that do not know the key ignore it (2026.1.4 decodes with `Codable`); an app that supports every capability in `requires` downloads the variant, otherwise `assets`. The feed id and service window are shared.
- Staged `-next` releases carry the variant files so the promotion lists them again; the fixed release assets never include variants.

```json
"extra_sources": [
  {"id": "amtrak", "url": "https://content.amtrak.com/content/gtfs/GTFS.zip",
   "bbox": [-72.95, 41.98, -72.35, 42.75], "route_types": [2],
   "route_short_names": {"Vermonter": "VT"}}
]
```

- A trip is kept when one of its stops lies in `bbox` (`[min_lon, min_lat, max_lon, max_lat]`) and its route matches the optional `route_types` / `agency_ids` filters. Kept trips stay complete (distant terminals included).
- All source ids are prefixed with `{id}-` (override with `id_prefix`); fare, zone, level and network references are cleared. Only agency, stops, routes, trips, stop_times, calendar, calendar_dates and shapes are merged, using only columns the primary file already has.
- Missing short names come from `route_short_names` or the long name's initials; `route_color` / `route_text_color` fill empty colours; `route_sort_order` continues after the primary routes. Times are zero padded and all-caps stop names title-cased. Shapes are simplified with Douglas-Peucker (`shape_tolerance_m`, default 10 m). A source in another time zone is rejected.
- The release comparison uses a combined ETag over all sources, so a change in any of them rebuilds the pack. A failing source is skipped with a warning unless `"required": true`.
- `.github/workflows/extra-sources-check.yml` builds such agencies from the live feeds on pull requests and writes a merge report to the job summary; it publishes nothing.

### Routing Data (MOTIS)

`.github/workflows/motis-data.yml` builds the preprocessed [MOTIS](https://github.com/motis-project/motis) dataset for directions:

| Trigger | Channel | Release tag |
| :--- | :--- | :--- |
| `GTFS Sync & Release` finished (production pointer, cron or dispatch), weekly Monday cron, manual dispatch | production | `motis` |
| Push to `staging` (after the beta prerelease), manual dispatch | beta | `motis-prerelease` |

Steps: download `{agency}.gtfs.zip` from the agency releases, clip Geofabrik OSM extracts to each `bbox` with osmium and merge them, run `motis import` with the pinned version from `config/routing.json`, then serve the packaged `data/` from a fresh directory and query `/api/v6/plan` for each agency's `smoke_trip`. Assets: `motis-data.tar.zst` (contains `data/`, including `config.yml` and `build-info.json`), its `.sha256`, and `build-info.json`. The routing server only downloads, verifies and swaps this package; `motis server` needs nothing but `data/`. Dataset tags equal agency ids, so MOTIS trip ids read `{date}_{time}_{agency}_{gtfs_trip_id}`.

The routing node pulls this package itself: `deploy/routing/` holds the updater (`motis_update.py`, blue/green swap with health and smoke test, rollback), the systemd units, the Caddy config with bearer-token auth, and `install.sh`. See [deploy/routing/README.md](deploy/routing/README.md).

### Agency-Specific SQLite Differences

Generated SQLite artifacts are intentionally not identical across agencies. The main reasons are upstream GTFS heterogeneity and one repository-specific enrichment path.

Differences that consumers should expect:

- Table presence can vary because the converter imports every discovered GTFS `.txt` file. If one agency publishes `calendar_dates.txt`, `fare_attributes.txt`, or other optional GTFS files and another does not, the resulting SQLite table set will differ.
- Column presence can vary because table schemas are derived directly from each feed's CSV headers. Optional GTFS columns and agency-specific feed extensions therefore propagate into the SQLite schema.
- Row counts, file size, and service date coverage vary with the upstream schedule content, service calendar horizon, and feed modeling choices.
- Index coverage can vary slightly because indexes are only created when the required table and column combination exists.
- `routes.route_rt_id` semantics vary by agency. For most agencies it mirrors `route_id`; for `pvta` the converter attempts provider-specific realtime ID enrichment from PVTA's route details feed.
- `app_metadata` values always differ per artifact, including `agency_id`, build provenance, and feed validity dates.

Implication for clients and agents:

- do not assume one fixed global schema beyond the repository's documented invariants
- validate `app_metadata.agency_id` before activation
- inspect table and column availability per agency when implementing raw SQL or generated models

## Manual Emergency Rollback

If an upstream GTFS update ships broken data, use the Manual Rollback workflow to restore the production tag from the previous release asset.

1. Open the Actions tab in GitHub.
2. Select the `Manual Rollback` workflow.
3. Enter the affected agency ID.
4. Start the workflow manually.

The workflow downloads `${agency}-previous.sqlite.zip` from the `${agency}-previous` release and uploads it back to the `${agency}` production release.

## Validation Summary

The pipeline currently validates:

- successful GTFS file discovery
- row counts between CSV input and SQLite output
- non-empty `stops`, `trips`, and `stop_times` tables
- presence of the derived `canonical_routes` (non-empty) and `canonical_stop_counterparts` tables; an empty counterpart table is allowed because loop-only feeds legitimately produce no counterparts
- presence of the transfer tables (schema 1.4); release validation also checks their references, distances and roles
- presence of `stop_street_anchors` (schema 1.7, may be empty); release validation rejects unknown stops, computed anchors over 40 m away (manual ones over 100 m) and computed rows without the ODbL notice
- release provenance fields in `app_metadata`

### Backward compatibility with shipped apps

Before a schema bump or any change to how values are written, compare the
candidate with the production pack:

```bash
python3 scripts/client_compat.py check prod/pvta.sqlite.zip data/pvta.sqlite --verbose
```

It replays the SQL of every recorded store version (contract files extracted
from the app tags with `client_compat.py extract`; they live in the private ops
repository because the app code is private, never in this repository) and reports schema
rejections, removed columns, type changes, queries that stop compiling and text
format drift. Procedure and rules:
[client-compat.md](.agents/skills/gtfs-sqlite-runtime/references/client-compat.md).

## Repository Layout

- `scripts/convert.py`: end-to-end GTFS download, conversion, validation, packaging, and metadata generation
- `config/agencies.json`: configured agencies and source URLs
- `config/routing.json`: MOTIS version and per-agency routing inputs (bbox, OSM extract, GTFS-RT, smoke trip)
- `scripts/motis_build.py`: MOTIS config generation, OSM clip commands, smoke test and build metadata
- `.github/workflows/motis-data.yml`: builds and publishes the MOTIS routing dataset
- `deploy/routing/`: routing node setup and pull-based dataset updater
- `data/`: generated runtime artifacts; keep only placeholder files in git
- `.github/workflows/gtfs-sync-release.yml`: scheduled and config-triggered sync, validation, and archive/previous/production publishing with a dynamic agency matrix
- `.github/workflows/gtfs-promote-next.yml`: daily promotion of staged future-dated feeds from `{agency}-next` to `{agency}`
- `.github/workflows/rollback.yml`: manual rollback from `previous` to `production` with agency validation against `config/agencies.json`
- `tests/test_convert.py`: standard-library regression tests

# License

This project is licensed under the MIT License - see LICENSE.md for details.

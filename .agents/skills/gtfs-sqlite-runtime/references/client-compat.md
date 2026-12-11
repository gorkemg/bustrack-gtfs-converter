# Backward compatibility of SQLite packs

Every pack the converter publishes is downloaded by app versions that are
already in the stores, some of them months old. A schema or data change is
only safe if those versions still work. This page explains how to test a
candidate mechanically and which changes are safe.

The client contracts (SQL extracted from the private app repositories) and
the per-app notes on how each client reads the pack live in the private
repository `gorkemg/bustrack-ops`: `compat/gtfs-client-contracts/` and
`docs/runbooks/gtfs-client-compat.md`. This repository is public: never
commit contract files or app code excerpts here.

## TL;DR procedure (run before every schema bump or data-format change)

```bash
# 1. current production pack (baseline) and the candidate (local build or beta asset)
gh release download pvta -R gorkemg/bustrack-gtfs-converter -p 'pvta.sqlite.zip' -D /tmp/prod
gh release download pvta-prerelease -R gorkemg/bustrack-gtfs-converter -p 'pvta.sqlite.zip' -D /tmp/beta
# (where gh release download is unavailable, the public URL works:
#  curl -sSL -o /tmp/prod/pvta.sqlite.zip https://github.com/gorkemg/bustrack-gtfs-converter/releases/download/pvta/pvta.sqlite.zip)
# 2. clone gorkemg/bustrack-ops next to this checkout (or set BUSTRACK_CLIENT_CONTRACTS)
# 3. replay the SQL of every recorded client version against both
python3 scripts/client_compat.py check /tmp/prod/pvta.sqlite.zip /tmp/beta/pvta.sqlite.zip --verbose
```

`check` accepts `.sqlite` or `.sqlite.zip`. Repeat per pack variant
(`uta`, `pvta`, and the rail variant: its dated `pvta-*.sqlite.zip` asset is
named in the release's `feeds.json`). For a local candidate build, pass the
`.sqlite` from `data/`. Exit code 1 = a recorded client would break.
Format drift is a warning; use `--strict` to fail on it.

What it checks, per contract file:

| Check | Catches |
| --- | --- |
| schema_version vs the client's accepted majors | a major bump that strands a store version |
| tables/columns/types of the baseline still exist | renamed or dropped columns, `TEXT` → `INTEGER` changes |
| `EXPLAIN` of every client statement on candidate | queries that no longer compile (nothing is executed) |
| result column names of every `SELECT` | `SELECT *` consumers that read a column by name that vanished |
| value shapes of `*_time`, `*_date`, `*_secs`, `*_type`, `*_id` text columns | `"5:30:00"` vs `"05:30:00"`: old clients compare times as text |

Statements that do not compile on the baseline either (dynamic table names,
SQL assembled from fragments) are reported as "unresolved", not as failures.
Review them by hand with `--verbose` when a change touches the tables they use.

## Refresh the contracts when an app version ships

A contract is the SQL a client version runs, extracted from its git tag.
Add one when a new store version ships and drop versions that no longer
have users (how to measure that is in the ops runbook).

```bash
# writes into ../bustrack-ops/compat/gtfs-client-contracts/ (commit there, not here)
python3 scripts/client_compat.py extract --repo ../bustrack-iOS --ref umass/v2026.1.4+60xx \
  --client ios-umass-2026.1.4 --note "UMass App Store 2026.1.4 (60xx)"
python3 scripts/client_compat.py extract --repo ../bustrack-android --ref umass/v2026.1.2+20260xx \
  --client android-umass-2026.1.2 --note "Android Play 2026.1.2"
python3 scripts/client_compat.py extract --repo ../bustrack-backend --ref origin/production \
  --client backend-production --include '^internal/staticdata/' --note "Backend production static data reader"
```

The extractor reads string literals from `.swift`, `.m`, `.java`, `.kt` and
`.go` files (test folders skipped) and replaces interpolations (`%@`,
`\(x)`, `$x`, `" + x + "`) with a neutral value. If a client starts using a
version check other than "major only", set `schema_check.accepted_versions`
in its contract by hand.

The list of recorded versions is in the ops repository.

## Schema version check in the clients

All store versions from iOS 2026.1.2 on (UMass, UTA, Watch), iOS 2026.2,
Android and the backend accept any `1.x` (major only). Additive minor bumps
are therefore safe. iOS 2026.1.0 and 2026.1.1 reject 1.2 and newer and have
been stranded since schema 1.2. A major bump (`2.0`) is rejected by every
client, which then keeps its old pack forever (there is no force-update).

## Rules that follow from this

- Never rename or drop a table or column, never change a column's type, and
  never change the text format of times, dates or ids. Add a new column
  instead (schema 1.3 added `arrival_secs`/`departure_secs` next to the text
  times rather than replacing them).
- Optional GTFS columns already vary per feed (e.g. UTA has no
  `route_sort_order`); clients must keep probing them. Do not "fix" a feed by
  removing a column that another feed has.
- New tables must not be required by old clients; they simply ignore them.
- `VACUUM` and new indexes are invisible to clients (rowids of stops, trips,
  stop_times and calendar were compared before/after for schema 1.4: identical).
- A major bump needs an app-side plan first (all store versions must accept
  `2.x` long before the converter emits it).

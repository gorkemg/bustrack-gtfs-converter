# Release flow: main, staging, production

This repository follows the BusTrack branching model (project document `overview/git-branching-model.md`).

| Branch / tag | Role | Publishes? |
|---|---|---|
| `main` | default and integration branch; PRs with `security-check` | **no** |
| `staging` | pointer, fast-forward only | every push → `{agency}-prerelease`, `motis-prerelease` |
| `production` | pointer, fast-forward only | push touching `config/agencies.json` → production tiers; cron, dispatch, MOTIS and asset rollback always use `production` code |
| `prod-YYYYMMDD-HHMM` | tag on every production promotion | no |

Release tag names (`{agency}`, `{agency}-previous`, `{agency}-prerelease`, `{agency}-YYYYMMDD-HHMM`, `motis`, `motis-prerelease`) are a consumer contract and unchanged; `feeds.json` and the content-addressed assets inside `{agency}` and `{agency}-prerelease` are a new, additive contract (see below).

Scheduled and dispatched runs use the workflow *definition* from `main` (GitHub always runs schedules from the default branch), but every job checks out pointer code.

## Feed manifest (feeds.json)

Apps with on-device routing (planned for BusTrack 2026.2) read `feeds.json` instead of the fixed asset URL and switch feeds locally by service day. The fixed `{agency}.sqlite.zip` and `{agency}.gtfs.zip` assets stay exactly as before for older apps and the backend.

- Location: `…/releases/download/{agency}/feeds.json` (production) and `…/releases/download/{agency}-prerelease/feeds.json` (beta).
- Every listed file lives in that same release under an immutable name `{agency}-{valid_from}-{sha8}.{sqlite|gtfs}.zip` (sha8 = the file's own sha256). A feed's `id` uses the GTFS digest.
- Channels: `previous`, `current`, `next`. Publishing a feed makes the old current previous and drops a staged next; staging (`{agency}-next`) adds the future feed as next, in `{agency}`, so its URLs survive the promotion; *GTFS Promote Next Feed* turns next into current; *Manual Rollback* turns previous into current.
- Order: content-addressed files first, then `feeds.json`, then deletion of files the manifest no longer lists. `gh release upload --clobber` replaces `feeds.json` by delete and upload, so clients must keep their last good copy when a fetch fails.
- Variants (additive, `schema_version` stays 1): a feed may carry `"variants": [{"requires": ["rail"], "assets": {"sqlite": {…}, "gtfs": {…}}}]`, builds of the same feed with `extra_sources` merged. Clients pick the first variant whose `requires` they fully support and otherwise use `assets`; clients that do not know the key ignore it. Variant files use the same content-addressed naming and are pruned with their feed. Client capability names so far: `rail` (pvta: Amtrak + CTrail Hartford Line, route_type 2, ids prefixed `amtrak-`/`ctrail-`, no realtime).
- Logic: `scripts/feeds_manifest.py` (pure, tested), release I/O: `scripts/publish_manifest.sh`. Runs whose pointer code predates these scripts skip the manifest with a notice.

```json
{
  "schema_version": 1,
  "agency": "uta",
  "timezone": "America/Denver",
  "generated_at": "2026-12-03T05:12:00Z",
  "feeds": [
    {
      "id": "uta-20260816-595a1659",
      "valid_from": "2026-08-16",
      "valid_to": "2026-12-05",
      "feed_version": "",
      "assets": {
        "sqlite": { "name": "uta-20260816-1f0c22aa.sqlite.zip", "url": "https://github.com/gorkemg/bustrack-gtfs-converter/releases/download/uta/uta-20260816-1f0c22aa.sqlite.zip", "sha256": "1f0c22aa…", "size": 17063879, "schema_version": "1.2" },
        "gtfs": { "name": "uta-20260816-595a1659.gtfs.zip", "url": "https://github.com/gorkemg/bustrack-gtfs-converter/releases/download/uta/uta-20260816-595a1659.gtfs.zip", "sha256": "595a1659…", "size": 4407060 }
      },
      "channel": "current"
    }
  ]
}
```

## Promote

Actions → **Promote** → *Run workflow* on `main`:

- `target: staging`, optional `sha` (default `main` HEAD, must be on `main`). The push builds the prerelease.
- `target: production`, optional `sha` (must equal the `staging` HEAD). Owner only. Tags `prod-*`. Tick `rebuild` to dispatch *GTFS Sync & Release* with `force_update` afterwards; code-only changes otherwise wait for the next upstream feed change.

```sh
R=gorkemg/bustrack-gtfs-converter
gh workflow run promote.yml -R $R --ref main -f target=staging
gh workflow run promote.yml -R $R --ref main -f target=production -f rebuild=true
```

The pointer moves with the `PROMOTE_SSH_KEY` deploy key (secret in the environments `staging` and `production`): a `GITHUB_TOKEN` push would trigger nothing and is refused for ranges that touch `.github/workflows`.

## Roll back

- Bad artifact: **Manual Rollback** (`rollback.yml`) restores `{agency}` from `{agency}-previous`.
- Bad code on production: **Roll back production pointer** (`rollback-pointer.yml`) with a `prod-*` tag, owner only. Then fix forward on `main`.

## Rules for agents

Merge into `main` where allowed (it publishes nothing). Promote `staging` only when the owner asked for a beta test. Never move `production`.

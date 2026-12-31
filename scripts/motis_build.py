"""Helpers for building the MOTIS routing dataset in CI.

The converter publishes a normalized `{agency}.gtfs.zip` next to the SQLite
release. This module turns `config/routing.json` into a MOTIS `config.yml`,
derives the OSM clip commands, writes build metadata and smoke-tests a running
MOTIS server. Pure functions are unit tested; the CLI wires them for the
workflow in `.github/workflows/motis-data.yml`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
ROUTING_CONFIG_PATH = REPO_ROOT / "config" / "routing.json"
AGENCY_ID_ALLOWED = set("abcdefghijklmnopqrstuvwxyz0123456789-")


def load_routing_config(path: Path = ROUTING_CONFIG_PATH) -> dict:
    config = json.loads(path.read_text(encoding="utf-8"))
    validate_routing_config(config)
    return config


def validate_routing_config(config: dict) -> None:
    motis = config.get("motis")
    if not isinstance(motis, dict) or not str(motis.get("version", "")).strip():
        raise ValueError("routing config needs motis.version")
    agencies = config.get("agencies")
    if not isinstance(agencies, list) or not agencies:
        raise ValueError("routing config needs a non-empty agencies list")
    seen: set[str] = set()
    for agency in agencies:
        agency_id = agency.get("id", "")
        if not agency_id or not set(agency_id) <= AGENCY_ID_ALLOWED or agency_id in seen:
            raise ValueError(f"invalid or duplicate agency id: {agency_id!r}")
        seen.add(agency_id)
        bbox = agency.get("bbox")
        if not (isinstance(bbox, list) and len(bbox) == 4 and bbox[0] < bbox[2] and bbox[1] < bbox[3]):
            raise ValueError(f"{agency_id}: bbox must be [min_lon, min_lat, max_lon, max_lat]")
        places = agency.get("places_bbox")
        if places is not None and not (isinstance(places, list) and len(places) == 4 and places[0] <= bbox[0]
                                       and places[1] <= bbox[1] and places[2] >= bbox[2] and places[3] >= bbox[3]):
            raise ValueError(f"{agency_id}: places_bbox must be [min_lon, min_lat, max_lon, max_lat] around bbox")
        if not str(agency.get("osm_url", "")).startswith("https://"):
            raise ValueError(f"{agency_id}: osm_url must be https")
        for url in agency.get("realtime", []):
            if not str(url).startswith("https://"):
                raise ValueError(f"{agency_id}: realtime URLs must be https")
        if not isinstance(agency.get("shared_dataset", True), bool):
            raise ValueError(f"{agency_id}: shared_dataset must be true or false")
        ZoneInfo(agency.get("timezone", ""))
        if not agency.get("smoke_trip"):
            raise ValueError(f"{agency_id}: smoke_trip is needed to test its routing dataset")
    if not server_agencies(config):
        raise ValueError("routing config needs an agency in the shared dataset")


def server_agencies(config: dict) -> list[dict]:
    """Agencies in the shared MOTIS dataset. `"shared_dataset": false` leaves one out: it still gets clips, street
    and places packs, but the shared routing server has no memory for its timetable (own_dataset_agencies)."""
    return [agency for agency in config["agencies"] if agency.get("shared_dataset", True)]


def own_dataset_agencies(config: dict) -> list[dict]:
    """Agencies with a MOTIS dataset of their own (release `motis-{agency}`), for the agency's own server."""
    return [agency for agency in config["agencies"] if not agency.get("shared_dataset", True)]


def dataset_agencies(config: dict, dataset: str | None = None) -> list[dict]:
    """The agencies of the shared dataset, or the one agency of its own dataset."""
    if dataset is None:
        return server_agencies(config)
    own = [agency for agency in own_dataset_agencies(config) if agency["id"] == dataset]
    if not own:
        raise ValueError(f"{dataset}: no dataset of its own (routing.json shared_dataset: false)")
    return own


def yaml_quote(value: str) -> str:
    return json.dumps(value)


def render_motis_config(config: dict, osm_file: str = "merged.osm.pbf", dataset: str | None = None) -> str:
    """Render the MOTIS config.yml. Dataset tags equal agency ids, so MOTIS
    trip ids carry `_{agency}_{gtfs_trip_id}`.

    An agency's own dataset has no geocoding: the backend only asks for plans, and the place index of the
    shared dataset serves nothing but its debug UI."""
    geocoding = "true" if dataset is None else "false"
    lines = [
        "server:",
        "  host: 127.0.0.1",
        "  port: 8080",
        f"osm: {yaml_quote(osm_file)}",
        "timetable:",
        "  first_day: TODAY",
        "  datasets:",
    ]
    for agency in dataset_agencies(config, dataset):
        agency_id = agency["id"]
        lines.append(f"    {agency_id}:")
        lines.append(f"      path: {yaml_quote(agency_id + '.gtfs.zip')}")
        realtime = agency.get("realtime", [])
        if realtime:
            lines.append("      rt:")
            for url in realtime:
                lines.append(f"        - url: {yaml_quote(url)}")
    lines += [
        "street_routing: true",
        "osr_footpath: true",
        f"geocoding: {geocoding}",
        f"reverse_geocoding: {geocoding}",
        "",
    ]
    return "\n".join(lines)


def osm_clip_commands(config: dict) -> list[list[str]]:
    """The routing clip (`bbox`) of each agency and, where `places_bbox` is wider, the clip the places
    pack is built from: every stop of the agency with a margin, intercity routes included."""
    commands = []
    for agency in config["agencies"]:
        boxes = [("clip", agency["bbox"])]
        if agency.get("places_bbox") and agency["places_bbox"] != agency["bbox"]:
            boxes.append(("places", agency["places_bbox"]))
        for name, (min_lon, min_lat, max_lon, max_lat) in boxes:
            commands.append([
                "osmium", "extract", "--overwrite", "--strategy", "complete_ways",
                "-b", f"{min_lon},{min_lat},{max_lon},{max_lat}",
                f"osm/{agency['id']}-source.osm.pbf", "-o", f"osm/{agency['id']}-{name}.osm.pbf",
            ])
    return commands


def next_weekday_morning(tz_name: str, now: datetime) -> datetime:
    local = now.astimezone(ZoneInfo(tz_name))
    candidate = (local + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


# Agencies run no or reduced service on public holidays (UTA has none on
# Thanksgiving), so a single probe day makes the smoke test fail on a correct
# package. Probe several consecutive weekday mornings and fail only if none
# of them yields a transit leg of the agency's dataset.
SMOKE_PROBE_DAYS = 3


def weekday_mornings(tz_name: str, now: datetime, count: int = SMOKE_PROBE_DAYS) -> list[datetime]:
    mornings = [next_weekday_morning(tz_name, now)]
    while len(mornings) < count:
        mornings.append(next_weekday_morning(tz_name, mornings[-1]))
    return mornings


def plan_url(base_url: str, origin: list[float], destination: list[float], when: datetime) -> str:
    query = urllib.parse.urlencode({
        "fromPlace": f"{origin[0]},{origin[1]}",
        "toPlace": f"{destination[0]},{destination[1]}",
        "time": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    return f"{base_url.rstrip('/')}/api/v6/plan?{query}"


def transit_trip_ids(plan: dict) -> list[str]:
    trip_ids = []
    for itinerary in plan.get("itineraries", []):
        for leg in itinerary.get("legs", []):
            trip_id = leg.get("tripId")
            if leg.get("mode") not in (None, "WALK", "BIKE", "CAR") and trip_id:
                trip_ids.append(str(trip_id))
    return trip_ids


def smoke_check(plan: dict, agency_id: str) -> str | None:
    """Return an error message, or None when the plan has a transit leg of
    this agency's dataset."""
    trip_ids = transit_trip_ids(plan)
    if not trip_ids:
        return f"{agency_id}: no transit leg in {len(plan.get('itineraries', []))} itineraries"
    if not any(f"_{agency_id}_" in trip_id for trip_id in trip_ids):
        return f"{agency_id}: no trip id tagged with the {agency_id} dataset: {trip_ids[:3]}"
    return None


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def build_info(config: dict, inputs: dict[str, Path], channel: str, now: datetime,
               dataset: str | None = None) -> dict:
    return {
        "channel": channel,
        "built_at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "motis_version": config["motis"]["version"],
        "motis_sha256": config["motis"].get("sha256", ""),
        "agencies": [agency["id"] for agency in dataset_agencies(config, dataset)],
        # The routing server repeats the CI smoke test before it swaps.
        "smoke_trips": {
            agency["id"]: {
                "timezone": agency["timezone"],
                "from": agency["smoke_trip"]["from"],
                "to": agency["smoke_trip"]["to"],
            }
            for agency in dataset_agencies(config, dataset)
        },
        "inputs": {name: file_sha256(path) for name, path in sorted(inputs.items())},
    }


def wait_for_server(base_url: str, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/v1/health", timeout=5) as response:
                if response.status == 200:
                    return
        except OSError as error:
            last_error = error
        time.sleep(1)
    raise TimeoutError(f"MOTIS did not become healthy: {last_error}")


def cmd_config(args: argparse.Namespace) -> int:
    config = load_routing_config(args.routing)
    args.out.write_text(render_motis_config(config, args.osm, args.dataset), encoding="utf-8")
    return 0


def osm_cache_key(config: dict) -> str:
    """Changes exactly when the clips would: an agency's id, OSM source or boxes."""
    clips = [[a["id"], a["osm_url"], a["bbox"], a.get("places_bbox")] for a in config["agencies"]]
    return hashlib.sha256(json.dumps(clips, separators=(",", ":")).encode()).hexdigest()[:16]


def cmd_osm_cache_key(args: argparse.Namespace) -> int:
    print(osm_cache_key(load_routing_config(args.routing)))
    return 0


def cmd_clip_commands(args: argparse.Namespace) -> int:
    config = load_routing_config(args.routing)
    for command in osm_clip_commands(config):
        print(" ".join(command))
    return 0


def cmd_server_clips(args: argparse.Namespace) -> int:
    print(" ".join(f"osm/{agency['id']}-clip.osm.pbf" for agency in server_agencies(load_routing_config(args.routing))))
    return 0


def cmd_own_datasets(args: argparse.Namespace) -> int:
    print(" ".join(agency["id"] for agency in own_dataset_agencies(load_routing_config(args.routing))))
    return 0


def cmd_smoke(args: argparse.Namespace) -> int:
    config = load_routing_config(args.routing)
    wait_for_server(args.base_url, args.timeout)
    now = datetime.now(timezone.utc)
    failures = []
    for agency in dataset_agencies(config, args.dataset):
        trip = agency.get("smoke_trip")
        if not trip:
            continue
        errors = []
        for when in weekday_mornings(agency["timezone"], now):
            url = plan_url(args.base_url, trip["from"], trip["to"], when)
            with urllib.request.urlopen(url, timeout=60) as response:
                plan = json.load(response)
            error = smoke_check(plan, agency["id"])
            if error is None:
                print(f"{agency['id']}: ok on {when.date().isoformat()} "
                      f"({len(plan.get('itineraries', []))} itineraries)")
                break
            errors.append(f"{when.date().isoformat()}: {error}")
            print(f"{agency['id']}: no service on {when.date().isoformat()}, trying next weekday")
        else:
            failures.append(f"{agency['id']}: failed on all {len(errors)} probe days: " + "; ".join(errors))
    for failure in failures:
        print(failure, file=sys.stderr)
    return 1 if failures else 0


def gtfs_asset_name(manifest: dict, requires: list[str]) -> str | None:
    """Name of the GTFS asset MOTIS should route on.

    With `gtfs_variant` in routing.json (e.g. ["rail"] for PVTA), routing uses
    the current feed's variant build, so Directions plans bus + train for every
    app version while the app SQLite stays plain. None means: use the plain
    `{agency}.gtfs.zip` (no variant configured, or none published yet).
    """
    if not requires:
        return None
    wanted = sorted(requires)
    for feed in manifest.get("feeds", []):
        if feed.get("channel") != "current":
            continue
        for variant in feed.get("variants", []):
            if sorted(variant.get("requires", [])) == wanted:
                name = variant.get("assets", {}).get("gtfs", {}).get("name")
                if name and "/" not in name and name.endswith(".gtfs.zip"):
                    return name
    return None


def cmd_gtfs_asset(args: argparse.Namespace) -> int:
    config = load_routing_config(args.routing)
    agency = next((a for a in config["agencies"] if a["id"] == args.agency), None)
    if agency is None:
        print(f"unknown agency {args.agency}", file=sys.stderr)
        return 1
    requires = agency.get("gtfs_variant", [])
    manifest = json.loads(args.feeds.read_text(encoding="utf-8")) if args.feeds.exists() else {}
    name = gtfs_asset_name(manifest, requires)
    if requires and name is None:
        print(f"::warning::{args.agency}: no current {'+'.join(requires)} variant; routing on the plain feed", file=sys.stderr)
    print(name or "")
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    config = load_routing_config(args.routing)
    inputs = {path.name: path for path in args.inputs}
    info = build_info(config, inputs, args.channel, datetime.now(timezone.utc), args.dataset)
    args.out.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--routing", type=Path, default=ROUTING_CONFIG_PATH)
    parser.add_argument("--dataset", help="agency with a dataset of its own; default: the shared dataset")
    sub = parser.add_subparsers(dest="command", required=True)
    p_config = sub.add_parser("config", help="write MOTIS config.yml")
    p_config.add_argument("--out", type=Path, required=True)
    p_config.add_argument("--osm", default="merged.osm.pbf", help="OSM file next to config.yml")
    p_config.set_defaults(func=cmd_config)
    p_own = sub.add_parser("own-datasets", help="print the agencies with a dataset of their own")
    p_own.set_defaults(func=cmd_own_datasets)
    p_clip = sub.add_parser("clip-commands", help="print osmium extract commands")
    p_clip.set_defaults(func=cmd_clip_commands)
    p_key = sub.add_parser("osm-cache-key", help="print the cache key part of the OSM clips")
    p_key.set_defaults(func=cmd_osm_cache_key)
    p_server = sub.add_parser("server-clips", help="print the OSM clips merged into the shared dataset")
    p_server.set_defaults(func=cmd_server_clips)
    p_smoke = sub.add_parser("smoke", help="query a running MOTIS server")
    p_smoke.add_argument("--base-url", default="http://127.0.0.1:8080")
    p_smoke.add_argument("--timeout", type=float, default=120)
    p_smoke.set_defaults(func=cmd_smoke)
    p_asset = sub.add_parser("gtfs-asset", help="print the variant GTFS asset name MOTIS routes on, or nothing")
    p_asset.add_argument("--agency", required=True)
    p_asset.add_argument("--feeds", type=Path, required=True)
    p_asset.set_defaults(func=cmd_gtfs_asset)
    p_info = sub.add_parser("info", help="write build-info.json")
    p_info.add_argument("--out", type=Path, required=True)
    p_info.add_argument("--channel", choices=["production", "beta"], required=True)
    p_info.add_argument("inputs", type=Path, nargs="+")
    p_info.set_defaults(func=cmd_info)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

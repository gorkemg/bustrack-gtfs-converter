from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import math
import os
import re
import stat
import tempfile
import time
import shutil
import sqlite3
import uuid
import zipfile
from collections.abc import Iterator
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from collections import Counter
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

try:  # `python scripts/convert.py` (workflows) and `from scripts import convert` (tests)
    from extra_sources import ExtraSource, composite_source_metadata, merge_extra_source, parse_extra_sources, parse_variant
    from stop_transfers import TransferConfig, build_stop_transfers, parse_transfer_config
    from station_groups import StationConfig, build_station_groups, parse_station_config
    from route_patterns import build_route_patterns
    from street_anchors import TABLE as STREET_ANCHORS_TABLE, Override, build_street_anchors, load_overrides, load_roads
except ModuleNotFoundError:  # pragma: no cover
    from scripts.extra_sources import ExtraSource, composite_source_metadata, merge_extra_source, parse_extra_sources, parse_variant
    from scripts.stop_transfers import TransferConfig, build_stop_transfers, parse_transfer_config
    from scripts.station_groups import StationConfig, build_station_groups, parse_station_config
    from scripts.route_patterns import build_route_patterns
    from scripts.street_anchors import TABLE as STREET_ANCHORS_TABLE, Override, build_street_anchors, load_overrides, load_roads


LOGGER = logging.getLogger("gtfs_converter")
IMPORT_CHUNK_SIZE = 5000
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
PVTA_ROUTE_DETAILS_URL = "https://bustracker.pvta.com/InfoPoint/rest/routedetails/getallroutedetails"
EARTH_RADIUS_METERS = 6371000.0
COUNTERPART_MAX_DISTANCE_METERS = 150.0
COUNTERPART_MAX_MIRROR_ERROR = 0.15
SOCKET_TIMEOUT = 15
NETWORK_DEADLINE = 180
MAX_REDIRECTS = 5
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_EXPANDED_BYTES = 2 * 1024 * 1024 * 1024
MAX_MEMBER_BYTES = 1024 * 1024 * 1024
MAX_ZIP_ENTRIES = 1000
MAX_XML_BYTES = 5 * 1024 * 1024
MAX_RELEASE_BYTES = 5 * 1024 * 1024
CACHE_DIR_RELATIVE_PATH = Path("internal") / "assets" / "cache"
PVTA_ROUTE_DETAILS_CACHE_RELATIVE_PATH = CACHE_DIR_RELATIVE_PATH / "pvta_routedetails_https_v2.json"

INTEGER_COLUMN_NAMES = {
    "bikes_allowed",
    "continuous_drop_off",
    "continuous_pickup",
    "direction_id",
    "drop_off_type",
    "duration_limit",
    "duration_limit_type",
    "exact_times",
    "exception_type",
    "fare_media_type",
    "fare_transfer_type",
    "location_type",
    "min_transfer_time",
    "payment_method",
    "pickup_type",
    "route_sort_order",
    "route_type",
    "shape_dist_traveled",
    "stop_sequence",
    "timepoint",
    "transfer_count",
    "transfer_type",
    "wheelchair_accessible",
    "wheelchair_boarding",
}

REAL_COLUMN_NAMES = {
    "amount",
    "shape_dist_traveled",
    "shape_pt_lat",
    "shape_pt_lon",
    "stop_lat",
    "stop_lon",
}

INDEX_SPECS = {
    "stop_times": [
        ("trip_id",),
        ("stop_id", "departure_time"),
        ("stop_id", "arrival_time"),
        ("stop_sequence",),
    ],
    "trips": [
        ("trip_id",),
        ("service_id", "route_id"),
        ("trip_headsign",),
        ("shape_id",),
    ],
    "calendar": [
        ("start_date", "end_date"),
        ("service_id", "start_date", "end_date"),
    ],
    "calendar_dates": [
        ("date", "service_id"),
        ("service_id", "date"),
    ],
    "routes": [
        ("route_id",),
    ],
    "shapes": [
        ("shape_id",),
    ],
    "stops": [
        ("stop_id",),
        ("stop_id", "stop_lat", "stop_lon"),
    ],
}


def get_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def get_agencies_config_path() -> Path:
    return get_repo_root() / "config" / "agencies.json"


def get_street_anchor_overrides_path() -> Path:
    return get_repo_root() / "config" / "street_anchor_overrides.json"


def get_release_cache_path() -> Path:
    return get_repo_root() / "data" / "release_cache.json"


def get_assets_cache_dir() -> Path:
    return get_repo_root() / CACHE_DIR_RELATIVE_PATH


def get_pvta_route_details_cache_path() -> Path:
    return get_repo_root() / PVTA_ROUTE_DETAILS_CACHE_RELATIVE_PATH


def load_agencies_config(config_path: Path) -> list[dict[str, str]]:
    with config_path.open("r", encoding="utf-8") as handle:
        config = json.load(handle)

    if not isinstance(config, list):
        raise ValueError(f"Agency config must be a JSON list: {config_path}")

    return config


def load_release_cache(cache_path: Path) -> dict[str, dict[str, str]]:
    if not cache_path.exists():
        return {}

    with cache_path.open("r", encoding="utf-8") as handle:
        cache = json.load(handle)

    if not isinstance(cache, dict):
        raise ValueError(f"Release cache must be a JSON object: {cache_path}")

    return cache


def save_release_cache(cache_path: Path, cache: dict[str, dict[str, str]]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with cache_path.open("w", encoding="utf-8") as handle:
        json.dump(cache, handle, indent=2, sort_keys=True)
        handle.write("\n")


def parse_http_datetime(value: str) -> datetime:
    parsed_value = parsedate_to_datetime(value)
    if parsed_value.tzinfo is None:
        return parsed_value.replace(tzinfo=timezone.utc)
    return parsed_value.astimezone(timezone.utc)


def parse_iso8601_datetime(value: str) -> datetime:
    parsed_value = datetime.fromisoformat(value)
    if parsed_value.tzinfo is None:
        return parsed_value.replace(tzinfo=timezone.utc)
    return parsed_value.astimezone(timezone.utc)


def parse_github_datetime(value: str) -> datetime:
    normalized_value = value.replace("Z", "+00:00")
    return parse_iso8601_datetime(normalized_value)


def parse_recorded_datetime(value: str) -> datetime:
    try:
        return parse_iso8601_datetime(value)
    except ValueError:
        return parse_http_datetime(value)


def normalize_release_metadata_value(value: str | None) -> str:
    if value is None:
        return ""
    return value.strip()


def validate_https_url(url: str) -> None:
    if any(ord(c) < 32 or ord(c) == 127 for c in url):
        raise ValueError("Invalid URL")
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("Only HTTPS URLs without embedded credentials are permitted")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def secure_open(request: Request, deadline: float):
    opener = build_opener(NoRedirect())
    for redirects in range(MAX_REDIRECTS + 1):
        validate_https_url(request.full_url)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Network time budget exhausted")
        try:
            return opener.open(request, timeout=min(SOCKET_TIMEOUT, remaining))
        except HTTPError as error:
            if error.code not in (301, 302, 303, 307, 308) or not error.headers.get("Location"):
                raise
            if redirects == MAX_REDIRECTS:
                error.close()
                raise ValueError("Too many redirects") from error
            destination = urljoin(request.full_url, error.headers["Location"])
            try:
                validate_https_url(destination)
            except ValueError:
                error.close()
                raise
            old, new = urlsplit(request.full_url), urlsplit(destination)
            if request.has_header("Authorization") and (old.hostname, old.port or 443) != (new.hostname, new.port or 443):
                error.close()
                raise ValueError("Refusing cross-origin authenticated redirect") from error
            headers = dict(request.header_items())
            method = request.get_method()
            error.close()
            request = Request(destination, headers=headers, method=method)
    raise ValueError("Too many redirects")


def read_network_chunk(source, size: int, deadline: float) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Network time budget exhausted")
    # HTTPResponse exposes the socket through its buffered reader. Test streams
    # have no socket and are still subject to the monotonic deadline check.
    sock = getattr(getattr(getattr(source, "fp", None), "raw", None), "_sock", None)
    if sock is not None:
        sock.settimeout(min(SOCKET_TIMEOUT, remaining))
    read = getattr(source, "read1", source.read)
    chunk = read(size)
    if time.monotonic() >= deadline:
        raise TimeoutError("Network time budget exhausted")
    return chunk


def read_bounded(source, limit: int, deadline: float) -> bytes:
    chunks = []
    total = 0
    while True:
        chunk = read_network_chunk(source, min(65536, limit - total + 1), deadline)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError("Download exceeds size limit")
        chunks.append(chunk)
    return b"".join(chunks)


def build_http_request(url: str, method: str = "GET", github_api: bool = False) -> Request:
    validate_https_url(url)
    headers = {
        "User-Agent": USER_AGENT,
    }
    if github_api:
        parts = urlsplit(url)
        if parts.hostname != "api.github.com" or (parts.port or 443) != 443:
            raise ValueError("GitHub API requests must target api.github.com")
        headers["Accept"] = "application/vnd.github+json"

    github_token = os.environ.get("GITHUB_TOKEN")
    if github_api and github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    return Request(url, headers=headers, method=method)


def fetch_last_modified(gtfs_url: str) -> datetime:
    request = build_http_request(gtfs_url, method="HEAD")
    with secure_open(request, time.monotonic() + NETWORK_DEADLINE) as response:
        last_modified = response.headers.get("Last-Modified")

    if not last_modified:
        raise ValueError(f"No Last-Modified header returned for {gtfs_url}")

    return parse_http_datetime(last_modified)


def fetch_source_metadata(gtfs_url: str) -> dict[str, str]:
    request = build_http_request(gtfs_url, method="HEAD")
    with secure_open(request, time.monotonic() + NETWORK_DEADLINE) as response:
        last_modified = response.headers.get("Last-Modified")
        etag = response.headers.get("ETag")

    metadata = {
        "source_last_modified": normalize_release_metadata_value(last_modified),
        "source_etag": normalize_release_metadata_value(etag),
    }
    if not metadata["source_last_modified"] and not metadata["source_etag"]:
        raise ValueError(f"No source metadata headers returned for {gtfs_url}")

    return metadata


def parse_release_metadata_from_body(body: str) -> dict[str, str]:
    metadata = {
        "source_last_modified": "",
        "source_etag": "",
    }

    for line in body.splitlines():
        stripped_line = line.strip()
        if stripped_line.startswith("<!-- source_last_modified:") and stripped_line.endswith("-->"):
            metadata["source_last_modified"] = normalize_release_metadata_value(
                stripped_line.removeprefix("<!-- source_last_modified:").removesuffix("-->")
            )
        if stripped_line.startswith("<!-- source_etag:") and stripped_line.endswith("-->"):
            metadata["source_etag"] = normalize_release_metadata_value(
                stripped_line.removeprefix("<!-- source_etag:").removesuffix("-->")
            )

    return metadata


def fetch_release_source_metadata_from_github(agency_id: str) -> dict[str, str] | None:
    repository = os.environ.get("GITHUB_REPOSITORY")
    if not repository:
        return None

    github_api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    release_url = f"{github_api_url}/repos/{repository}/releases/tags/{agency_id}"
    request = build_http_request(release_url, github_api=True)

    try:
        deadline = time.monotonic() + NETWORK_DEADLINE
        with secure_open(request, deadline) as response:
            payload = json.loads(read_bounded(response, MAX_RELEASE_BYTES, deadline))
    except HTTPError as error:
        if error.code == 404:
            return None
        raise

    if not isinstance(payload, dict):
        raise ValueError("GitHub release response must be a JSON object")

    body = str(payload.get("body", ""))
    metadata = parse_release_metadata_from_body(body)
    published_at = payload.get("published_at") or payload.get("created_at")
    if published_at:
        metadata["released_at"] = parse_github_datetime(str(published_at)).isoformat(timespec="seconds")

    return metadata


def get_last_successful_release_metadata(
    agency_id: str, cache_path: Path | None = None
) -> dict[str, str]:
    github_release_metadata = fetch_release_source_metadata_from_github(agency_id)
    if github_release_metadata is not None:
        return github_release_metadata

    effective_cache_path = cache_path or get_release_cache_path()
    release_cache = load_release_cache(effective_cache_path)
    return {
        "released_at": normalize_release_metadata_value(release_cache.get(agency_id, {}).get("released_at")),
        "source_last_modified": normalize_release_metadata_value(release_cache.get(agency_id, {}).get("source_last_modified")),
        "source_etag": normalize_release_metadata_value(release_cache.get(agency_id, {}).get("source_etag")),
    }


def compare_source_metadata(
    upstream_metadata: dict[str, str], last_release_metadata: dict[str, str]
) -> tuple[bool, str]:
    upstream_etag = upstream_metadata.get("source_etag", "")
    release_etag = last_release_metadata.get("source_etag", "")
    if upstream_etag and release_etag:
        if upstream_etag != release_etag:
            return True, "source_etag_changed"
        return False, "source_etag_unchanged"

    upstream_last_modified = upstream_metadata.get("source_last_modified", "")
    release_last_modified = last_release_metadata.get("source_last_modified", "")
    if upstream_last_modified and release_last_modified:
        upstream_dt = parse_http_datetime(upstream_last_modified)
        release_dt = parse_recorded_datetime(release_last_modified)
        if upstream_dt > release_dt:
            return True, "source_last_modified_newer"
        return False, "source_last_modified_not_newer"

    return True, "missing_comparable_release_metadata"


def get_staged_release_metadata(agency_id: str) -> dict[str, str] | None:
    """Source metadata of a feed staged as {agency}-next (None when nothing is staged)."""
    return fetch_release_source_metadata_from_github(f"{agency_id}-next")


def fetch_combined_source_metadata(gtfs_url: str, extra_sources: list[ExtraSource] | None = None) -> dict[str, str]:
    """Primary source metadata, folded with every extra source so a change in any of them rebuilds."""
    primary = fetch_source_metadata(gtfs_url)
    if not extra_sources:
        return primary
    extras: list[tuple[str, dict[str, str] | None]] = []
    for source in extra_sources:
        try:
            extras.append((source.id, fetch_source_metadata(source.url)))
        except (OSError, ValueError, HTTPError, URLError) as error:
            if source.required:
                raise
            LOGGER.warning("Extra source %s metadata unavailable: %s", source.id, error)
            extras.append((source.id, None))
    return composite_source_metadata(primary, extras)


def needs_update(
    agency_id: str,
    gtfs_url: str,
    cache_path: Path | None = None,
    extra_sources: list[ExtraSource] | None = None,
) -> tuple[bool, dict[str, str], dict[str, str], str]:
    upstream_metadata = fetch_combined_source_metadata(gtfs_url, extra_sources)

    # A future-dated feed is staged as {agency}-next until its start date (feed_activation.py). While the
    # upstream still serves that staged feed, there is nothing new to build.
    staged_metadata = get_staged_release_metadata(agency_id)
    if staged_metadata is not None and (staged_metadata.get("source_etag") or staged_metadata.get("source_last_modified")):
        changed_since_staged, _ = compare_source_metadata(upstream_metadata, staged_metadata)
        if not changed_since_staged:
            return False, upstream_metadata, staged_metadata, "matches_staged_next_release"

    last_release_metadata = get_last_successful_release_metadata(agency_id, cache_path)

    if not last_release_metadata.get("source_last_modified") and not last_release_metadata.get("source_etag"):
        return True, upstream_metadata, last_release_metadata, "no_previous_source_metadata"

    should_update, decision_reason = compare_source_metadata(upstream_metadata, last_release_metadata)
    return should_update, upstream_metadata, last_release_metadata, decision_reason


def update_release_cache(
    agency_id: str,
    upstream_metadata: dict[str, str],
    cache_path: Path | None = None,
) -> None:
    effective_cache_path = cache_path or get_release_cache_path()
    release_cache = load_release_cache(effective_cache_path)
    release_cache[agency_id] = {
        "released_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_last_modified": normalize_release_metadata_value(upstream_metadata.get("source_last_modified")),
        "source_etag": normalize_release_metadata_value(upstream_metadata.get("source_etag")),
    }
    save_release_cache(effective_cache_path, release_cache)


def resolve_agency_config(
    agencies_config: list[dict[str, str]], agency_id: str
) -> dict[str, str]:
    for agency_config in agencies_config:
        if agency_config.get("id") == agency_id:
            return agency_config

    raise ValueError(f"Agency '{agency_id}' not found in agencies config")


def resolve_input_path(input_path: Path | None, agency_id: str | None) -> Path:
    if input_path is not None:
        return input_path

    if agency_id is None:
        raise ValueError("Either input_path or --agency must be provided")

    repo_root = get_repo_root()
    candidate_paths = [repo_root / "data" / agency_id, repo_root / agency_id]
    for candidate_path in candidate_paths:
        if candidate_path.exists() and candidate_path.is_dir():
            return candidate_path

    return repo_root / "data" / agency_id


def resolve_output_path(
    input_path: Path, agency_id: str | None, output_name: str | None
) -> Path:
    repo_root = get_repo_root()

    if output_name:
        output_path = Path(output_name)
        if output_path.is_absolute():
            return output_path
        return repo_root / output_path

    output_stem = agency_id or input_path.name
    return repo_root / "data" / f"{output_stem}.sqlite"


# Prose that Madison Metro ships as .txt next to the tables (its terms of use are not even UTF-8).
NON_TABLE_FILES = frozenset({"terms_of_use.txt", "extended_data_dictionary.txt"})


def discover_gtfs_files(input_path: Path) -> list[Path]:
    gtfs_files = sorted(
        path for path in input_path.iterdir() if path.suffix == ".txt" and path.name not in NON_TABLE_FILES
    )

    if not gtfs_files:
        raise FileNotFoundError(f"No GTFS .txt files found in {input_path}")

    return gtfs_files


def is_folder_empty(folder_path: Path) -> bool:
    if not folder_path.exists() or not folder_path.is_dir():
        return True

    return not any(folder_path.iterdir())


def flatten_extracted_gtfs_files(target_dir: Path) -> None:
    direct_txt_files = [path for path in target_dir.iterdir() if path.is_file() and path.suffix == ".txt"]
    if direct_txt_files:
        return

    nested_txt_files = [
        path for path in target_dir.rglob("*.txt") if path.is_file() and path.parent != target_dir
    ]
    if not nested_txt_files:
        return

    for source_path in nested_txt_files:
        destination_path = target_dir / source_path.name
        if destination_path.exists() and destination_path != source_path:
            raise ValueError(
                f"Duplicate GTFS file encountered while flattening archive: {destination_path.name}"
            )
        shutil.move(str(source_path), str(destination_path))


def download_and_extract_zip(url: str, target_dir: Path) -> None:
    request = build_http_request(url)
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix=f".{target_dir.name}-", dir=target_dir.parent) as temp:
            root = Path(temp)
            archive_path = root / "feed.zip"
            staged = root / "staged"
            staged.mkdir()
            deadline = time.monotonic() + NETWORK_DEADLINE
            with secure_open(request, deadline) as response, archive_path.open("wb") as output:
                total = 0
                while True:
                    chunk = read_network_chunk(response, min(65536, MAX_DOWNLOAD_BYTES - total + 1), deadline)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise ValueError("GTFS download exceeds size limit")
                    output.write(chunk)
            with zipfile.ZipFile(archive_path) as archive:
                entries = archive.infolist()
                if len(entries) > MAX_ZIP_ENTRIES:
                    raise ValueError("Too many ZIP entries")
                names, txt_names = set(), set()
                expanded = 0
                for entry in entries:
                    name = entry.filename
                    if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                        raise ValueError("Unsupported ZIP compression method")
                    path = PurePosixPath(name)
                    mode = entry.external_attr >> 16
                    if (not name or "\\" in name or name.startswith("/") or
                        any(part in (".", "..") for part in name.rstrip("/").split("/")) or
                        re.match(r"^[A-Za-z]:", name) or
                        stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR) or
                        (stat.S_IFMT(mode) == stat.S_IFDIR) != entry.is_dir() and stat.S_IFMT(mode) != 0):
                        raise ValueError("Unsafe ZIP entry")
                    normalized = str(path)
                    if normalized in names:
                        raise ValueError("Duplicate ZIP entry")
                    names.add(normalized)
                    if not entry.is_dir() and path.suffix == ".txt":
                        if path.name in txt_names:
                            raise ValueError("Duplicate flattened GTFS file")
                        txt_names.add(path.name)
                    expanded += entry.file_size
                    if entry.file_size > MAX_MEMBER_BYTES or expanded > MAX_EXPANDED_BYTES:
                        raise ValueError("Expanded ZIP exceeds size limit")
                if not txt_names:
                    raise ValueError("ZIP contains no GTFS text files")
                actual_total = 0
                for entry in entries:
                    destination = staged.joinpath(*PurePosixPath(entry.filename).parts)
                    if entry.is_dir():
                        destination.mkdir(parents=True, exist_ok=True)
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    actual_member = 0
                    with archive.open(entry) as source, destination.open("xb") as output:
                        while True:
                            chunk = source.read(min(65536, MAX_MEMBER_BYTES - actual_member + 1))
                            if not chunk:
                                break
                            actual_member += len(chunk)
                            actual_total += len(chunk)
                            if actual_member > entry.file_size or actual_member > MAX_MEMBER_BYTES or actual_total > MAX_EXPANDED_BYTES:
                                raise ValueError("Expanded ZIP exceeds size limit")
                            output.write(chunk)
                    if actual_member != entry.file_size:
                        raise ValueError("ZIP entry size mismatch")
            flatten_extracted_gtfs_files(staged)
            backup = root / "previous"
            if target_dir.is_symlink():
                raise ValueError("Input directory is a symlink")
            if target_dir.exists():
                target_dir.rename(backup)
            try:
                staged.rename(target_dir)
            except BaseException:
                if backup.exists():
                    backup.rename(target_dir)
                raise
    except (OSError, URLError, zipfile.BadZipFile, ValueError) as error:
        raise ValueError(f"Failed to download or extract GTFS archive: {error}") from error


def parse_fallback_urls(agency_config: dict) -> list[str]:
    """Optional `fallback_urls` of an agencies.json entry: mirrors for when the agency's own server is down."""
    urls = agency_config.get("fallback_urls", [])
    if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
        raise ValueError("fallback_urls must be a list of URLs")
    for url in urls:
        validate_https_url(url)
    return urls


def download_from_mirrors(urls: list[str], target_dir: Path) -> str:
    """Download the feed from the first mirror that works and return its URL."""
    for url in urls:
        try:
            download_and_extract_zip(url, target_dir)
            return url
        except ValueError as error:
            LOGGER.warning("Mirror %s failed: %s", url, error)
    raise ValueError("the agency's server and every mirror failed")


def has_published_release(agency_id: str) -> bool:
    try:
        return fetch_release_source_metadata_from_github(agency_id) is not None
    except (OSError, ValueError) as error:
        LOGGER.warning("Could not look up the published release: %s", error)
        return True  # unknown: do not risk replacing it


def merge_extra_sources(input_path: Path, extra_sources: list[ExtraSource]) -> None:
    """Download each extra source next to the primary feed, merge its regional trips, then delete it."""
    for source in extra_sources:
        source_dir = input_path.parent / f".{input_path.name}-extra-{source.id}"
        try:
            download_and_extract_zip(source.url, source_dir)
            merge_extra_source(input_path, source_dir, source)
        except (OSError, ValueError, csv.Error) as error:
            if source.required:
                raise ValueError(f"Required extra source {source.id} failed: {error}") from error
            LOGGER.warning("Skipping extra source %s: %s", source.id, error)
        finally:
            if source_dir.exists() and not source_dir.is_symlink():
                shutil.rmtree(source_dir)


def zip_sqlite_file(sqlite_path: Path) -> Path:
    zip_path = sqlite_path.with_suffix(f"{sqlite_path.suffix}.zip")

    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(sqlite_path, arcname=sqlite_path.name)

    LOGGER.info("Created SQLite archive: %s", zip_path)
    return zip_path


GTFS_TIME_COLUMNS = frozenset({"arrival_time", "departure_time", "start_time", "end_time"})
GTFS_TIME_PATTERN = re.compile(r"^(\d{1,3}):([0-5]\d):([0-5]\d)$")


def normalize_gtfs_time(value: str) -> str:
    """Return a GTFS time as HH:MM:SS without surrounding whitespace.

    Some feeds (UTA) pad hours with a leading space (" 4:15:00"). Strict GTFS
    consumers such as MOTIS misparse those, so the exported feed is canonical.
    Values that are not times are returned stripped but otherwise unchanged.
    """
    stripped = value.strip()
    match = GTFS_TIME_PATTERN.fullmatch(stripped)
    if not match:
        return stripped
    hours, minutes, seconds = match.groups()
    return f"{int(hours):02d}:{minutes}:{seconds}"


SCHEMA_VERSION = "1.7"

# schema_version >= 1.7: stop_street_anchors (scripts/street_anchors.py), the
# closest point on a drivable OSM street per stop, so apps can ask Look Around
# where the recording car drove; table only, nothing existing changes.
# schema_version >= 1.6: route_patterns, route_pattern_stops, trip_patterns and
# shape_simplified (scripts/route_patterns.py): the distinct stop sequences and
# shapes of each route and direction, the primary one per direction, and one
# encoded polyline per used shape; tables only, nothing existing changes.

# schema_version >= 1.5: station tables station_groups and station_group_members
# (scripts/station_groups.py) group a GTFS parent station's stops, or inferred
# hubs for feeds without parents; tables only, nothing existing changes.
# schema_version >= 1.4: derived transfer tables stop_lines, stop_transfers and
# canonical_route_transfers (scripts/stop_transfers.py); tables only, nothing
# existing changes.
# schema_version >= 1.3: integer twins of the GTFS time columns, so clients
# compare and sort numbers instead of text. The text columns stay unchanged
# for older clients; adding columns is backward compatible because every
# client reads columns by name (feeds already differ in optional columns).
TIME_SECONDS_COLUMNS = (
    ("arrival_time", "arrival_secs"),
    ("departure_time", "departure_secs"),
)


def gtfs_time_seconds(value: str | None) -> int | None:
    """Seconds since the start of the service day ("noon minus 12h").

    "25:10:00" is 90600: it belongs to the previous service day. Empty or
    malformed values return None, exactly like the SQL used for the pack.
    """
    if value is None:
        return None
    match = GTFS_TIME_PATTERN.fullmatch(value.strip())
    if not match:
        return None
    hours, minutes, seconds = (int(part) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def _time_seconds_sql(column: str) -> str:
    quoted = quote_identifier(column)
    # Works for padded and unpadded hours, and for hours >= 100.
    return (
        f"CASE WHEN {quoted} GLOB '[0-9]*:[0-5][0-9]:[0-5][0-9]' "
        f"THEN CAST(substr({quoted}, 1, length({quoted}) - 6) AS INTEGER) * 3600 "
        f"+ CAST(substr({quoted}, -5, 2) AS INTEGER) * 60 "
        f"+ CAST(substr({quoted}, -2, 2) AS INTEGER) END"
    )


def add_time_seconds_columns(connection: sqlite3.Connection) -> int:
    """Add arrival_secs/departure_secs to stop_times (schema 1.3).

    Returns the number of added columns. A column whose text twin is missing
    in this feed is skipped, like the indexes.
    """
    if not table_exists(connection, "stop_times"):
        return 0
    existing = list_table_columns(connection, "stop_times")
    added = 0
    with connection:
        for text_column, seconds_column in TIME_SECONDS_COLUMNS:
            if text_column not in existing:
                continue
            if seconds_column not in existing:
                connection.execute(
                    f"ALTER TABLE stop_times ADD COLUMN {quote_identifier(seconds_column)} INTEGER"
                )
            connection.execute(
                f"UPDATE stop_times SET {quote_identifier(seconds_column)} = {_time_seconds_sql(text_column)}"
            )
            added += 1
        if "stop_id" in existing and "departure_time" in existing:
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_stop_times_stop_id_departure_secs "
                "ON stop_times (stop_id, departure_secs)"
            )
    LOGGER.info("Added %d time-in-seconds columns to stop_times", added)
    return added


def check_time_seconds_columns(connection: sqlite3.Connection) -> None:
    """Fail when an integer twin disagrees with its text column.

    Passes on packs without the columns (schema 1.2), so the same check runs
    before and after the switch.
    """
    if not table_exists(connection, "stop_times"):
        return
    existing = list_table_columns(connection, "stop_times")
    for text_column, seconds_column in TIME_SECONDS_COLUMNS:
        if text_column not in existing or seconds_column not in existing:
            continue
        mismatch = connection.execute(
            f"SELECT {quote_identifier(text_column)}, {quote_identifier(seconds_column)} FROM stop_times "
            f"WHERE {quote_identifier(seconds_column)} IS NOT ({_time_seconds_sql(text_column)}) LIMIT 1"
        ).fetchone()
        if mismatch is not None:
            raise ValueError(f"{seconds_column} {mismatch[1]!r} does not match {text_column} {mismatch[0]!r}")


# Deprecated tz database aliases some feeds still publish (Madison: US/Central). Consumers get the canonical
# name: minimal tz databases leave the aliases out, and clients compare time zone names as text.
GTFS_TIMEZONE_COLUMNS = frozenset({"agency_timezone", "stop_timezone"})
TIMEZONE_ALIASES = {
    "US/Eastern": "America/New_York",
    "US/Central": "America/Chicago",
    "US/Mountain": "America/Denver",
    "US/Arizona": "America/Phoenix",
    "US/Pacific": "America/Los_Angeles",
    "US/Alaska": "America/Anchorage",
    "US/Hawaii": "Pacific/Honolulu",
}


def normalize_gtfs_timezone(value: str) -> str:
    stripped = value.strip()
    return TIMEZONE_ALIASES.get(stripped, stripped)


def normalize_gtfs_row(columns: list[str], row: list[str]) -> tuple[list[str], int]:
    normalized: list[str] = []
    changed = 0
    for column_name, raw_value in zip(columns, row):
        if column_name in GTFS_TIME_COLUMNS:
            value = normalize_gtfs_time(raw_value)
        elif column_name in GTFS_TIMEZONE_COLUMNS:
            value = normalize_gtfs_timezone(raw_value)
        else:
            value = raw_value.strip()
        if value != raw_value:
            changed += 1
        normalized.append(value)
    return normalized, changed


def write_normalized_gtfs_zip(gtfs_files: list[Path], zip_path: Path) -> int:
    """Write the feed as a normalized GTFS ZIP for routing engines.

    Every field is stripped and time columns are zero padded. Returns the
    number of changed cells so the log shows how much the source deviated.
    """
    changed_cells = 0
    temp_path = zip_path.with_name(f".{zip_path.name}.tmp")
    temp_path.unlink(missing_ok=True)
    with zipfile.ZipFile(temp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for gtfs_file in gtfs_files:
            columns = [column.strip() for column in read_gtfs_header(gtfs_file)]
            with gtfs_file.open("r", encoding="utf-8-sig", newline="") as source, archive.open(
                gtfs_file.name, mode="w"
            ) as raw_target:
                reader = csv.reader(source)
                next(reader, None)
                with io.TextIOWrapper(raw_target, encoding="utf-8", newline="") as target:
                    writer = csv.writer(target, lineterminator="\n")
                    writer.writerow(columns)
                    for row_number, row in enumerate(reader, start=2):
                        if len(row) != len(columns):
                            raise ValueError(
                                f"Row {row_number} in {gtfs_file} has {len(row)} values; expected {len(columns)}"
                            )
                        normalized, changed = normalize_gtfs_row(columns, row)
                        changed_cells += changed
                        writer.writerow(normalized)
    temp_path.replace(zip_path)
    LOGGER.info("Created normalized GTFS archive: %s (%d cells normalized)", zip_path, changed_cells)
    return changed_cells


def cleanup_extracted_folder(target_dir: Path) -> None:
    if not target_dir.exists():
        return

    shutil.rmtree(target_dir)
    LOGGER.info("Removed extracted GTFS folder: %s", target_dir)


def count_csv_rows(file_path: Path) -> int:
    with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        next(reader, None)
        return sum(1 for _ in reader)


def count_table_rows(connection: sqlite3.Connection, table_name: str) -> int:
    result = connection.execute(
        f"SELECT COUNT(*) FROM {quote_identifier(table_name)}"
    ).fetchone()
    if result is None:
        raise ValueError(f"Failed to count rows for table {table_name}")
    return int(result[0])


def validate_database(sqlite_path: Path, csv_folder: Path) -> tuple[int, int]:
    gtfs_files = discover_gtfs_files(csv_folder)
    validated_tables = 0
    total_rows = 0
    sanity_tables = {"stops", "trips", "stop_times"}

    connection = sqlite3.connect(sqlite_path)
    try:
        for gtfs_file in gtfs_files:
            table_name = gtfs_file.stem
            csv_row_count = count_csv_rows(gtfs_file)
            table_row_count = count_table_rows(connection, table_name)

            if table_row_count != csv_row_count:
                LOGGER.error(
                    "Validation failed for %s: SQLite has %d rows, CSV has %d rows",
                    table_name,
                    table_row_count,
                    csv_row_count,
                )
                raise SystemExit(1)

            if table_name in sanity_tables and table_row_count == 0:
                LOGGER.error("Sanity check failed: %s contains 0 rows", table_name)
                raise SystemExit(1)

            validated_tables += 1
            total_rows += table_row_count

        # Derived tables have no CSV counterpart, so the row-count loop above
        # never sees them. Apps depend on the canonical line structures, so
        # canonical_routes must be populated for any real feed. The
        # counterpart table only has to exist: a feed consisting solely of
        # one-directional loop routes legitimately yields zero counterparts.
        for derived_table in ("canonical_routes", "canonical_stop_counterparts", *TRANSFER_TABLES, *STATION_TABLES, STREET_ANCHORS_TABLE):
            if not table_exists(connection, derived_table):
                LOGGER.error(
                    "Sanity check failed: %s table is missing", derived_table
                )
                raise SystemExit(1)

        if count_table_rows(connection, "canonical_routes") == 0:
            LOGGER.error("Sanity check failed: canonical_routes contains 0 rows")
            raise SystemExit(1)
    finally:
        connection.close()

    return validated_tables, total_rows


def connect_sqlite(database_path: Path) -> sqlite3.Connection:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path)
    return connection


def quote_identifier(identifier: str) -> str:
    escaped_identifier = identifier.replace('"', '""')
    return f'"{escaped_identifier}"'


def infer_sqlite_type(column_name: str) -> str:
    normalized_name = column_name.strip().lower()

    if normalized_name in REAL_COLUMN_NAMES:
        return "REAL"

    if normalized_name.endswith(("_lat", "_lon")):
        return "REAL"

    if normalized_name == "currency_type":  # fare_attributes: an ISO 4217 code such as USD, not an enum
        return "TEXT"

    if normalized_name.endswith(("_sequence", "_sort_order", "_count", "_type")):
        return "INTEGER"

    if normalized_name in INTEGER_COLUMN_NAMES:
        return "INTEGER"

    return "TEXT"


def read_gtfs_header(file_path: Path) -> list[str]:
    with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration as error:
            raise ValueError(f"GTFS file is empty: {file_path}") from error

    if not header:
        raise ValueError(f"GTFS header is empty: {file_path}")

    return header


def build_create_table_sql(table_name: str, columns: list[str]) -> str:
    column_definitions = [
        f"{quote_identifier(column_name)} {infer_sqlite_type(column_name)}"
        for column_name in columns
    ]
    joined_columns = ", ".join(column_definitions)
    return f"CREATE TABLE {quote_identifier(table_name)} ({joined_columns})"


def build_insert_sql(table_name: str, columns: list[str]) -> str:
    quoted_columns = ", ".join(quote_identifier(column_name) for column_name in columns)
    placeholders = ", ".join("?" for _ in columns)
    return (
        f"INSERT INTO {quote_identifier(table_name)} ({quoted_columns}) "
        f"VALUES ({placeholders})"
    )


def convert_value(raw_value: str, column_name: str) -> int | float | str | None:
    value = raw_value.strip()
    if value == "":
        return None

    if column_name.strip() in GTFS_TIME_COLUMNS:
        # Apps compare and sort GTFS times as text ("5:30:00" > "10:00:00"),
        # so the SQLite pack stores them zero padded like the routing feed.
        return normalize_gtfs_time(value)

    if column_name.strip() in GTFS_TIMEZONE_COLUMNS:
        return normalize_gtfs_timezone(value)

    sqlite_type = infer_sqlite_type(column_name)
    if sqlite_type == "INTEGER":
        return int(value)

    if sqlite_type == "REAL":
        return float(value)

    return value


def iter_gtfs_chunks(
    file_path: Path, columns: list[str], chunk_size: int = IMPORT_CHUNK_SIZE
) -> Iterator[list[tuple[int | float | str | None, ...]]]:
    with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        next(reader, None)
        chunk: list[tuple[int | float | str | None, ...]] = []

        for row_number, row in enumerate(reader, start=2):
            if len(row) != len(columns):
                raise ValueError(
                    f"Row {row_number} in {file_path} has {len(row)} values; expected {len(columns)}"
                )

            converted_row = tuple(
                convert_value(raw_value, column_name)
                for column_name, raw_value in zip(columns, row)
            )
            chunk.append(converted_row)

            if len(chunk) >= chunk_size:
                yield chunk
                chunk = []

        if chunk:
            yield chunk


def create_gtfs_tables(connection: sqlite3.Connection, gtfs_files: list[Path]) -> None:
    with connection:
        for gtfs_file in gtfs_files:
            table_name = gtfs_file.stem
            columns = read_gtfs_header(gtfs_file)
            connection.execute(f"DROP TABLE IF EXISTS {quote_identifier(table_name)}")
            connection.execute(build_create_table_sql(table_name, columns))
            LOGGER.info("Created table %s with %d columns", table_name, len(columns))


def import_gtfs_data(connection: sqlite3.Connection, gtfs_files: list[Path]) -> None:
    for gtfs_file in gtfs_files:
        table_name = gtfs_file.stem
        columns = read_gtfs_header(gtfs_file)
        insert_sql = build_insert_sql(table_name, columns)
        imported_rows = 0

        with connection:
            for chunk in iter_gtfs_chunks(gtfs_file, columns):
                connection.executemany(insert_sql, chunk)
                imported_rows += len(chunk)

        LOGGER.info("Imported %d rows into %s", imported_rows, table_name)


def list_table_columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    rows = connection.execute(
        f"PRAGMA table_info({quote_identifier(table_name)})"
    ).fetchall()
    return {str(row[1]) for row in rows}


def table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def ensure_route_rt_id_column(connection: sqlite3.Connection) -> None:
    columns = list_table_columns(connection, "routes")
    if "route_rt_id" in columns:
        return

    connection.execute(
        f"ALTER TABLE {quote_identifier('routes')} "
        f"ADD COLUMN {quote_identifier('route_rt_id')} TEXT NOT NULL DEFAULT ''"
    )


def create_route_rt_id_index(connection: sqlite3.Connection) -> None:
    index_name = build_index_name("routes", ("route_rt_id",))
    connection.execute(
        "CREATE INDEX IF NOT EXISTS "
        f"{quote_identifier(index_name)} ON "
        f"{quote_identifier('routes')} ({quote_identifier('route_rt_id')})"
    )


def xml_child_text(element: ElementTree.Element, child_name: str) -> str:
    for child in list(element):
        local_name = child.tag.rsplit("}", 1)[-1]
        if local_name == child_name:
            return (child.text or "").strip()
    return ""


def normalize_route_match_key(value: str | None) -> str:
    if value is None:
        return ""
    return "".join(value.split()).upper()


def parse_pvta_route_details_records(xml_payload: bytes) -> list[dict[str, str]]:
    if len(xml_payload) > MAX_XML_BYTES:
        raise ValueError("Route details payload exceeds size limit")
    text = xml_payload.decode("utf-8-sig")
    if "\x00" in text:
        raise ValueError("Route details must use UTF-8 without NUL bytes")
    declaration = re.match(r"\s*<\?xml\s+[^?]*\?>", text, flags=re.IGNORECASE)
    if declaration:
        encoding = re.search(r"\bencoding\s*=\s*(['\"])(.*?)\1", declaration.group(), flags=re.IGNORECASE)
        if encoding and encoding.group(2).lower() != "utf-8":
            raise ValueError("Route details XML must declare UTF-8")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, flags=re.IGNORECASE):
        raise ValueError("XML DTD and entity declarations are forbidden")
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        payload = json.loads(text)
        if not isinstance(payload, list):
            raise

        records: list[dict[str, str]] = []
        for route in payload:
            if not isinstance(route, dict):
                continue

            route_id = str(route.get("RouteId") or "").strip()
            route_abbreviation = str(route.get("RouteAbbreviation") or "").strip()
            short_name = str(route.get("ShortName") or "").strip()
            if route_id:
                records.append(
                    {
                        "route_rt_id": route_id,
                        "route_abbreviation": route_abbreviation,
                        "short_name": short_name,
                    }
                )

        return records

    records: list[dict[str, str]] = []

    for element in root.iter():
        local_name = element.tag.rsplit("}", 1)[-1]
        if local_name != "Route":
            continue

        route_id = xml_child_text(element, "RouteId")
        route_abbreviation = xml_child_text(element, "RouteAbbreviation")
        short_name = xml_child_text(element, "ShortName")
        if route_id:
            records.append(
                {
                    "route_rt_id": route_id,
                    "route_abbreviation": route_abbreviation,
                    "short_name": short_name,
                }
            )

    return records


def parse_pvta_route_details_mapping(xml_payload: bytes) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for record in parse_pvta_route_details_records(xml_payload):
        route_abbreviation = record.get("route_abbreviation", "")
        route_rt_id = record.get("route_rt_id", "")
        if route_abbreviation and route_rt_id:
            mapping[route_abbreviation] = route_rt_id
    return mapping


def validate_pvta_route_details(xml_payload: bytes) -> None:
    records = parse_pvta_route_details_records(xml_payload)
    if not any(record["route_rt_id"] and (record["route_abbreviation"] or record["short_name"]) for record in records):
        raise ValueError("Route details contain no usable mappings")


def load_pvta_route_details_xml(cache_path: Path | None = None) -> bytes | None:
    effective_cache_path = cache_path or get_pvta_route_details_cache_path()
    request = build_http_request(PVTA_ROUTE_DETAILS_URL)
    try:
        deadline = time.monotonic() + NETWORK_DEADLINE
        with secure_open(request, deadline) as response:
            xml_payload = read_bounded(response, MAX_XML_BYTES, deadline)
        validate_pvta_route_details(xml_payload)
    except (OSError, URLError, ValueError, ElementTree.ParseError, UnicodeDecodeError) as error:
        LOGGER.warning("PVTA route details download or validation failed: %s", error)
        try:
            if effective_cache_path.is_symlink():
                raise ValueError("Route details cache is a symlink")
            with effective_cache_path.open("rb") as source:
                xml_payload = source.read(MAX_XML_BYTES + 1)
            validate_pvta_route_details(xml_payload)
        except (OSError, ValueError, ElementTree.ParseError, UnicodeDecodeError) as cache_error:
            LOGGER.warning("PVTA route details cache unavailable or invalid: %s", cache_error)
            return None
        LOGGER.warning("Using validated cached PVTA route details: %s", effective_cache_path)
        return xml_payload
    try:
        effective_cache_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=effective_cache_path.parent, delete=False) as temp:
            temp_path = Path(temp.name)
            try:
                temp.write(xml_payload)
                temp.flush()
                os.replace(temp_path, effective_cache_path)
            finally:
                temp_path.unlink(missing_ok=True)
    except OSError as cache_error:
        LOGGER.warning("PVTA route details XML could not be cached: %s", cache_error)
    return xml_payload


def build_provider_route_rt_id_records(
    agency_id: str, cache_path: Path | None = None
) -> list[dict[str, str]]:
    if agency_id != "pvta":
        return []

    xml_payload = load_pvta_route_details_xml(cache_path)
    if xml_payload is None:
        return []

    try:
        records = parse_pvta_route_details_records(xml_payload)
    except (ElementTree.ParseError, ValueError, UnicodeDecodeError) as error:
        LOGGER.warning("PVTA route details payload could not be parsed: %s", error)
        return []

    LOGGER.info("Loaded %d PVTA realtime route records", len(records))
    return records


def enrich_route_realtime_ids(
    connection: sqlite3.Connection,
    agency_id: str,
    cache_path: Path | None = None,
) -> None:
    if not table_exists(connection, "routes"):
        LOGGER.warning("Skipping route realtime ID enrichment because routes table is missing")
        return

    provider_records = build_provider_route_rt_id_records(agency_id, cache_path)

    with connection:
        ensure_route_rt_id_column(connection)
        route_columns = list_table_columns(connection, "routes")
        connection.execute(
            f"UPDATE {quote_identifier('routes')} "
            f"SET {quote_identifier('route_rt_id')} = COALESCE(CAST({quote_identifier('route_id')} AS TEXT), '')"
        )

        if provider_records:
            short_name_map: dict[str, str] = {}
            route_abbreviation_map: dict[str, str] = {}
            for record in provider_records:
                route_rt_id = record.get("route_rt_id", "")
                normalized_short_name = normalize_route_match_key(record.get("short_name"))
                normalized_route_abbreviation = normalize_route_match_key(
                    record.get("route_abbreviation")
                )
                if route_rt_id and normalized_short_name:
                    short_name_map[normalized_short_name] = route_rt_id
                if route_rt_id and normalized_route_abbreviation:
                    route_abbreviation_map[normalized_route_abbreviation] = route_rt_id

            select_columns = ["rowid", "route_id"]
            if "route_short_name" in route_columns:
                select_columns.append("route_short_name")
            route_rows = connection.execute(
                "SELECT "
                + ", ".join(quote_identifier(column_name) for column_name in select_columns)
                + f" FROM {quote_identifier('routes')}"
            ).fetchall()

            route_rt_id_updates: list[tuple[str, int]] = []
            for route_row in route_rows:
                rowid = int(route_row[0])
                route_id = "" if route_row[1] is None else str(route_row[1])
                route_short_name = ""
                if len(route_row) > 2 and route_row[2] is not None:
                    route_short_name = str(route_row[2])

                normalized_route_id = normalize_route_match_key(route_id)
                normalized_route_short_name = normalize_route_match_key(route_short_name)

                matched_route_rt_id = ""
                match_level = ""
                matched_value = ""

                if normalized_route_id in short_name_map:
                    matched_route_rt_id = short_name_map[normalized_route_id]
                    match_level = "level_1_route_id_to_short_name"
                    matched_value = normalized_route_id
                elif normalized_route_short_name in short_name_map:
                    matched_route_rt_id = short_name_map[normalized_route_short_name]
                    match_level = "level_2_route_short_name_to_short_name"
                    matched_value = normalized_route_short_name
                elif normalized_route_id in route_abbreviation_map:
                    matched_route_rt_id = route_abbreviation_map[normalized_route_id]
                    match_level = "level_3_route_id_to_route_abbreviation"
                    matched_value = normalized_route_id

                if matched_route_rt_id:
                    route_rt_id_updates.append((matched_route_rt_id, rowid))
                    if matched_route_rt_id != route_id:
                        LOGGER.info(
                            "PVTA route realtime mapping applied: route_id=%s, route_short_name=%s, route_rt_id=%s, match_level=%s, matched_value=%s",
                            route_id,
                            route_short_name,
                            matched_route_rt_id,
                            match_level,
                            matched_value,
                        )

            if route_rt_id_updates:
                connection.executemany(
                    f"UPDATE {quote_identifier('routes')} "
                    f"SET {quote_identifier('route_rt_id')} = ? "
                    "WHERE rowid = ?",
                    route_rt_id_updates,
                )

        connection.execute(
            f"UPDATE {quote_identifier('routes')} "
            f"SET {quote_identifier('route_rt_id')} = COALESCE(NULLIF({quote_identifier('route_rt_id')}, ''), "
            f"COALESCE(CAST({quote_identifier('route_id')} AS TEXT), ''))"
        )
        create_route_rt_id_index(connection)

        verification_short_name_sql = "''"
        if "route_short_name" in route_columns:
            verification_short_name_sql = (
                f"COALESCE({quote_identifier('route_short_name')}, '')"
            )
        for route_id, route_short_name, route_rt_id in connection.execute(
            f"SELECT {quote_identifier('route_id')}, "
            f"{verification_short_name_sql}, "
            f"{quote_identifier('route_rt_id')} "
            f"FROM {quote_identifier('routes')} "
            f"WHERE {quote_identifier('route_rt_id')} != COALESCE(CAST({quote_identifier('route_id')} AS TEXT), '') "
            f"ORDER BY {quote_identifier('route_id')}"
        ).fetchall():
            LOGGER.info(
                "PVTA route realtime ID verified: route_id=%s, route_short_name=%s, route_rt_id=%s",
                route_id,
                route_short_name,
                route_rt_id,
            )

    LOGGER.info("Initialized routes.route_rt_id for agency %s", agency_id)


def read_first_csv_row(file_path: Path) -> dict[str, str] | None:
    if not file_path.exists():
        return None

    with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        first_row = next(reader, None)

    if first_row is None:
        return None

    return {str(key): value or "" for key, value in first_row.items() if key is not None}


def extract_feed_date_range(input_path: Path) -> tuple[str, str]:
    feed_info_row = read_first_csv_row(input_path / "feed_info.txt")
    if feed_info_row is not None:
        feed_start_date = feed_info_row.get("feed_start_date", "").strip()
        feed_end_date = feed_info_row.get("feed_end_date", "").strip()
        if feed_start_date and feed_end_date:
            return feed_start_date, feed_end_date

    calendar_row = read_first_csv_row(input_path / "calendar.txt")
    if calendar_row is not None:
        feed_start_date = calendar_row.get("start_date", "").strip()
        feed_end_date = calendar_row.get("end_date", "").strip()
        if feed_start_date and feed_end_date:
            return feed_start_date, feed_end_date

    return "", ""


def create_app_metadata(
    connection: sqlite3.Connection,
    input_path: Path,
    agency_id: str,
    schema_version: str = SCHEMA_VERSION,
    extra_rows: list[tuple[str, str]] | None = None,
) -> None:
    feed_start_date, feed_end_date = extract_feed_date_range(input_path)
    metadata_rows = [
        (
            "build_timestamp",
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        ),
        ("build_id", str(uuid.uuid4())),
        ("agency_id", agency_id),
        ("git_commit_sha", os.environ.get("GITHUB_SHA", "")),
        ("workflow_run_id", os.environ.get("GITHUB_RUN_ID", "")),
        ("feed_start_date", feed_start_date),
        ("feed_end_date", feed_end_date),
        ("gtfs_source_filename", input_path.name),
        ("schema_version", schema_version),
    ]
    metadata_rows.extend(extra_rows or [])

    with connection:
        connection.execute("DROP TABLE IF EXISTS app_metadata")
        connection.execute(
            "CREATE TABLE app_metadata (key TEXT PRIMARY KEY, value TEXT)"
        )
        connection.executemany(
            "INSERT INTO app_metadata (key, value) VALUES (?, ?)", metadata_rows
        )

    LOGGER.info("Created app_metadata with %d entries", len(metadata_rows))


def write_release_notes(
    release_notes_path: Path,
    agency_id: str,
    source_metadata: dict[str, str],
    validated_tables: int,
    total_rows: int,
) -> None:
    workflow_run_id = os.environ.get("GITHUB_RUN_ID", "")
    github_repository = os.environ.get("GITHUB_REPOSITORY", "")
    github_server_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    github_sha = os.environ.get("GITHUB_SHA", "")
    workflow_url = ""
    if workflow_run_id and github_repository:
        workflow_url = f"{github_server_url}/{github_repository}/actions/runs/{workflow_run_id}"

    notes_lines = [
        f"Automated GTFS release for {agency_id}.",
        f"Validated tables: {validated_tables}",
        f"Validated rows: {total_rows}",
    ]
    if workflow_url:
        notes_lines.append(f"Workflow run: {workflow_url}")
    if github_sha:
        notes_lines.append(f"Commit: {github_sha}")
    notes_lines.extend(
        [
            "",
            f"<!-- source_last_modified: {normalize_release_metadata_value(source_metadata.get('source_last_modified'))} -->",
            f"<!-- source_etag: {normalize_release_metadata_value(source_metadata.get('source_etag'))} -->",
        ]
    )

    release_notes_path.write_text("\n".join(notes_lines) + "\n", encoding="utf-8")
    LOGGER.info("Wrote release notes to %s", release_notes_path)


def build_index_name(table_name: str, columns: tuple[str, ...]) -> str:
    return f"idx_{table_name}_{'_'.join(columns)}"


def create_recommended_indexes(
    connection: sqlite3.Connection, gtfs_files: list[Path]
) -> None:
    created_indexes = 0

    with connection:
        for gtfs_file in gtfs_files:
            table_name = gtfs_file.stem
            available_columns = set(read_gtfs_header(gtfs_file))
            for index_columns in INDEX_SPECS.get(table_name, []):
                if not set(index_columns).issubset(available_columns):
                    LOGGER.warning(
                        "Skipping index for %s on %s because required columns are missing",
                        table_name,
                        index_columns,
                    )
                    continue

                index_name = build_index_name(table_name, index_columns)
                quoted_columns = ", ".join(
                    quote_identifier(column_name) for column_name in index_columns
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS "
                    f"{quote_identifier(index_name)} ON "
                    f"{quote_identifier(table_name)} ({quoted_columns})"
                )
                created_indexes += 1

    LOGGER.info("Created %d recommended indexes", created_indexes)


# ---------------------------------------------------------------------------
# Canonical routes (topological superset)
#
# A single (route_id, direction_id) usually carries several trip variants:
# the full pattern plus short-turn trips that cover only a subsequence of it.
# Linear UI components (e.g. Live Activity progress bars) need exactly one
# maximum-extent stop ordering per direction. We obtain it by merging every
# trip variant into one directed graph and flattening that graph with a
# topological sort — the "topological superset".
# ---------------------------------------------------------------------------


def haversine_distance_meters(
    lat1: float, lon1: float, lat2: float, lon2: float
) -> float:
    """Great-circle distance between two WGS84 coordinates in meters."""
    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)

    # Haversine formula: a is the squared half-chord length between the points.
    a = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * EARTH_RADIUS_METERS * math.asin(math.sqrt(a))


def build_stop_graph(
    trip_stop_sequences: list[list[str]],
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]]]:
    """Merge all trip stop sequences of one direction into a weighted digraph.

    Graph model:
      - Nodes are unique stop_ids.
      - A directed edge u -> v exists when some trip serves v immediately
        after u. Its weight counts how many trips traverse u -> v; this
        frequency later drives cycle breaking and tie-breaking.
      - Short-turn trips are subpaths of the full pattern, so merging them
        adds no new structure — only extra edge weight on the trunk. The
        merged graph is therefore acyclic for plain linear routes; cycles
        only appear through loop routes or feed anomalies.

    Returns forward and reverse adjacency dicts (adjacency[u][v] == weight and
    reverse_adjacency[v][u] == weight). Adjacency dicts give O(1) edge updates
    and O(V + E) traversal without materializing an O(V^2) matrix.
    """
    adjacency: dict[str, dict[str, int]] = {}
    reverse_adjacency: dict[str, dict[str, int]] = {}

    for stop_ids in trip_stop_sequences:
        for stop_id in stop_ids:
            adjacency.setdefault(stop_id, {})
            reverse_adjacency.setdefault(stop_id, {})

        for previous_stop_id, next_stop_id in zip(stop_ids, stop_ids[1:]):
            # A stop repeated back-to-back would form a self-loop, which can
            # never be part of a topological order — skip it.
            if previous_stop_id == next_stop_id:
                continue
            adjacency[previous_stop_id][next_stop_id] = (
                adjacency[previous_stop_id].get(next_stop_id, 0) + 1
            )
            reverse_adjacency[next_stop_id][previous_stop_id] = (
                reverse_adjacency[next_stop_id].get(previous_stop_id, 0) + 1
            )

    return adjacency, reverse_adjacency


def remove_cycle_edges(
    adjacency: dict[str, dict[str, int]],
    reverse_adjacency: dict[str, dict[str, int]],
) -> list[tuple[str, str, int]]:
    """Break every cycle by greedily deleting minimum-weight edges in place.

    A topological order exists only for a DAG. Loop routes and feed anomalies
    can introduce cycles, so we apply a greedy minimum-feedback-arc heuristic:
    the lowest-frequency edge inside the cyclic region is the least
    representative traversal (often a single looping trip) and removing it
    best preserves the dominant linear pattern.

    Detection uses Kahn's theorem: peeling in-degree-0 nodes consumes the
    whole graph iff it is acyclic. Nodes that never reach in-degree 0 are on
    a cycle or downstream of one; trimming nodes without outgoing edges inside
    that remainder shrinks it to the cyclic core, from which we delete the
    (weight, u, v)-minimal edge. The lexicographic tie-break keeps output
    deterministic across runs. Each pass removes one edge, so the loop
    terminates after at most E passes (in practice one per anomaly).
    """
    removed_edges: list[tuple[str, str, int]] = []

    while True:
        # Plain counting pass of Kahn's algorithm to test acyclicity.
        in_degree = {node: len(reverse_adjacency[node]) for node in adjacency}
        queue = [node for node, degree in in_degree.items() if degree == 0]
        processed_count = 0
        while queue:
            node = queue.pop()
            processed_count += 1
            for successor in adjacency[node]:
                in_degree[successor] -= 1
                if in_degree[successor] == 0:
                    queue.append(successor)

        if processed_count == len(adjacency):
            return removed_edges

        # Nodes never peeled lie on a cycle or strictly downstream of one.
        remaining = {node for node, degree in in_degree.items() if degree > 0}

        # Trim to the cyclic core: keep only nodes that still have an outgoing
        # edge inside the remainder. The fixpoint contains every cycle, while
        # chains that merely hang off a cycle are discarded so their edges are
        # never sacrificed.
        while True:
            trimmed = {
                node
                for node in remaining
                if any(successor in remaining for successor in adjacency[node])
            }
            if trimmed == remaining:
                break
            remaining = trimmed

        weight, source, target = min(
            (edge_weight, node, successor)
            for node in remaining
            for successor, edge_weight in adjacency[node].items()
            if successor in remaining
        )
        del adjacency[source][target]
        del reverse_adjacency[target][source]
        removed_edges.append((source, target, weight))


def compute_longest_downstream_paths(
    adjacency: dict[str, dict[str, int]],
) -> dict[str, int]:
    """Longest path (in edges) from each node to any sink of the DAG.

    Used as a tie-break metric: a node with a longer remaining path sits on
    the route trunk rather than on a short branch. Longest path is NP-hard on
    general graphs but linear on a DAG via dynamic programming over a
    post-order traversal: longest(u) = 1 + max(longest(v) for v in succ(u)).

    Must only be called after remove_cycle_edges — the memoized post-order
    DFS assumes acyclicity. The DFS is iterative to avoid RecursionError on
    very long stop chains.
    """
    longest_paths: dict[str, int] = {}

    for start_node in adjacency:
        if start_node in longest_paths:
            continue

        stack = [(start_node, iter(adjacency[start_node]))]
        while stack:
            node, successors = stack[-1]
            descended = False
            for successor in successors:
                if successor not in longest_paths:
                    stack.append((successor, iter(adjacency[successor])))
                    descended = True
                    break
            if descended:
                continue

            # All successors resolved: apply the DP recurrence.
            stack.pop()
            longest_paths[node] = max(
                (longest_paths[successor] + 1 for successor in adjacency[node]),
                default=0,
            )

    return longest_paths


def topological_superset_order(
    adjacency: dict[str, dict[str, int]],
    reverse_adjacency: dict[str, dict[str, int]],
) -> list[str]:
    """Flatten the DAG into one linear stop order via Kahn's algorithm.

    Kahn's algorithm repeatedly emits a node with in-degree 0 and removes its
    outgoing edges. When several nodes are ready simultaneously (a branch in
    the route), the choice determines how branch stops interleave. We pick the
    node minimizing:

        (-incoming edge weight sum,  # busier approach == dominant pattern
         -longest downstream path,   # trunk before short spurs
         stop_id)                    # lexicographic => reproducible builds

    Incoming weights are precomputed from the final reverse adjacency (not
    decremented during the sort) so the metric is stable. The ready set is a
    plain set scanned with min(); per-direction graphs hold tens to hundreds
    of stops, so O(V^2) selection is simpler and fast enough compared to a
    heap of composite keys.
    """
    incoming_weight = {
        node: sum(reverse_adjacency[node].values()) for node in adjacency
    }
    longest_paths = compute_longest_downstream_paths(adjacency)
    in_degree = {node: len(reverse_adjacency[node]) for node in adjacency}

    ready = {node for node, degree in in_degree.items() if degree == 0}
    ordered_stop_ids: list[str] = []

    while ready:
        node = min(
            ready,
            key=lambda candidate: (
                -incoming_weight[candidate],
                -longest_paths[candidate],
                candidate,
            ),
        )
        ready.remove(node)
        ordered_stop_ids.append(node)

        for successor in adjacency[node]:
            in_degree[successor] -= 1
            if in_degree[successor] == 0:
                ready.add(successor)

    if len(ordered_stop_ids) != len(adjacency):
        raise ValueError(
            "Topological sort left unvisited nodes; graph still contains a cycle"
        )

    return ordered_stop_ids


def compute_progress_ratios(
    ordered_stop_ids: list[str],
    stop_coordinates: dict[str, tuple[float, float]],
) -> tuple[float, list[float]]:
    """Cumulative haversine progress of each superset stop along the line.

    Returns (total_distance_meters, ratios) where ratios[i] is the cumulative
    distance up to stop i divided by the total. Stops without coordinates
    contribute a zero-length segment (the last known coordinate is carried
    forward). If no distance can be computed at all, ratios fall back to
    uniform spacing. The endpoints are forced to exactly 0.0 and 1.0 so
    clients can rely on closed-interval bounds despite float accumulation.
    """
    if len(ordered_stop_ids) < 2:
        raise ValueError("Progress ratios require at least two stops")

    cumulative_distances = [0.0]
    total_distance = 0.0
    last_known_coordinate = stop_coordinates.get(ordered_stop_ids[0])

    for stop_id in ordered_stop_ids[1:]:
        coordinate = stop_coordinates.get(stop_id)
        if last_known_coordinate is not None and coordinate is not None:
            total_distance += haversine_distance_meters(
                last_known_coordinate[0],
                last_known_coordinate[1],
                coordinate[0],
                coordinate[1],
            )
        if coordinate is not None:
            last_known_coordinate = coordinate
        cumulative_distances.append(total_distance)

    if total_distance > 0.0:
        ratios = [distance / total_distance for distance in cumulative_distances]
    else:
        segment_count = len(ordered_stop_ids) - 1
        ratios = [index / segment_count for index in range(len(ordered_stop_ids))]

    ratios[0] = 0.0
    ratios[-1] = 1.0
    return total_distance, ratios


def select_direction_label(trips: list[tuple[str, str, list[str]]]) -> str:
    """Pick the direction label from the most frequent non-empty headsign.

    Ties are resolved in favor of the headsign carried by the longest trip
    (most stops), then lexicographically for deterministic output. Returns an
    empty string when no trip has a headsign so clients can fall back.
    """
    headsign_counts = Counter(headsign for _, headsign, _ in trips if headsign)
    if not headsign_counts:
        return ""

    max_count = max(headsign_counts.values())
    tied_headsigns = {
        headsign for headsign, count in headsign_counts.items() if count == max_count
    }
    if len(tied_headsigns) == 1:
        return next(iter(tied_headsigns))

    longest_trip_length: dict[str, int] = {}
    for _, headsign, stop_ids in trips:
        if headsign in tied_headsigns:
            longest_trip_length[headsign] = max(
                longest_trip_length.get(headsign, 0), len(stop_ids)
            )

    return min(
        tied_headsigns,
        key=lambda headsign: (-longest_trip_length[headsign], headsign),
    )


def fetch_stop_coordinates(
    connection: sqlite3.Connection,
) -> dict[str, tuple[float, float]]:
    """Load stop_id -> (lat, lon) once; stops without coordinates are omitted."""
    if not table_exists(connection, "stops"):
        return {}

    stop_columns = list_table_columns(connection, "stops")
    if not {"stop_id", "stop_lat", "stop_lon"}.issubset(stop_columns):
        return {}

    stop_coordinates: dict[str, tuple[float, float]] = {}
    for stop_id, stop_lat, stop_lon in connection.execute(
        f"SELECT {quote_identifier('stop_id')}, {quote_identifier('stop_lat')}, "
        f"{quote_identifier('stop_lon')} FROM {quote_identifier('stops')}"
    ):
        if stop_id is None or stop_lat is None or stop_lon is None:
            continue
        stop_coordinates[str(stop_id)] = (float(stop_lat), float(stop_lon))

    return stop_coordinates


def iter_direction_group_trips(
    connection: sqlite3.Connection,
) -> Iterator[tuple[tuple[str, int], list[tuple[str, str, list[str]]]]]:
    """Stream trips grouped by (route_id, direction_id).

    Yields ((route_id, direction_id), trips) where each trip is
    (trip_id, headsign, ordered_stop_ids). A single ORDER BY query guarantees
    group contiguity, so only one group is materialized at a time and the
    total cost stays O(|stop_times|) regardless of trip count. Missing
    direction_id/trip_headsign columns (agency schema variance) degrade to
    constant selects.
    """
    trip_columns = list_table_columns(connection, "trips")
    direction_sql = (
        f"COALESCE(t.{quote_identifier('direction_id')}, 0)"
        if "direction_id" in trip_columns
        else "0"
    )
    headsign_sql = (
        f"COALESCE(t.{quote_identifier('trip_headsign')}, '')"
        if "trip_headsign" in trip_columns
        else "''"
    )

    query = (
        f"SELECT t.{quote_identifier('route_id')}, {direction_sql} AS direction_value, "
        f"t.{quote_identifier('trip_id')}, {headsign_sql}, st.{quote_identifier('stop_id')} "
        f"FROM {quote_identifier('trips')} AS t "
        f"JOIN {quote_identifier('stop_times')} AS st "
        f"ON st.{quote_identifier('trip_id')} = t.{quote_identifier('trip_id')} "
        f"WHERE t.{quote_identifier('route_id')} IS NOT NULL "
        f"AND st.{quote_identifier('stop_id')} IS NOT NULL "
        f"ORDER BY t.{quote_identifier('route_id')}, direction_value, "
        f"t.{quote_identifier('trip_id')}, st.{quote_identifier('stop_sequence')}"
    )

    current_key: tuple[str, int] | None = None
    current_trips: list[tuple[str, str, list[str]]] = []
    current_trip_id: str | None = None

    cursor = connection.execute(query)
    for route_id, direction_id, trip_id, headsign, stop_id in cursor:
        group_key = (str(route_id), int(direction_id))
        trip_id = str(trip_id)

        if group_key != current_key:
            if current_key is not None and current_trips:
                yield current_key, current_trips
            current_key = group_key
            current_trips = []
            current_trip_id = None

        if trip_id != current_trip_id:
            current_trips.append((trip_id, str(headsign or ""), []))
            current_trip_id = trip_id

        current_trips[-1][2].append(str(stop_id))

    if current_key is not None and current_trips:
        yield current_key, current_trips


def build_canonical_route_records(
    route_id: str,
    direction_id: int,
    trips: list[tuple[str, str, list[str]]],
    stop_coordinates: dict[str, tuple[float, float]],
) -> tuple[tuple, list[tuple]] | None:
    """Run the full superset pipeline for one (route_id, direction_id) group.

    Returns the canonical_routes row and the canonical_route_stops rows, or
    None when the group cannot form a meaningful linear superset (< 2 stops).
    Superset nodes are unique by construction, so the composite primary key
    (route_id, direction_id, stop_id) can never collide.
    """
    adjacency, reverse_adjacency = build_stop_graph(
        [stop_ids for _, _, stop_ids in trips]
    )

    # Single-stop trips contribute nodes without edges; an isolated node has
    # no defined position on a line, so it is dropped.
    isolated_nodes = [
        node
        for node in adjacency
        if not adjacency[node] and not reverse_adjacency[node]
    ]
    for node in isolated_nodes:
        del adjacency[node]
        del reverse_adjacency[node]

    if len(adjacency) < 2:
        LOGGER.warning(
            "Skipping canonical route %s direction %d: fewer than 2 connected stops",
            route_id,
            direction_id,
        )
        return None

    for source, target, weight in remove_cycle_edges(adjacency, reverse_adjacency):
        LOGGER.info(
            "Removed cycle edge for route %s direction %d: %s -> %s (weight %d)",
            route_id,
            direction_id,
            source,
            target,
            weight,
        )

    superset_stop_ids = topological_superset_order(adjacency, reverse_adjacency)
    total_distance, progress_ratios = compute_progress_ratios(
        superset_stop_ids, stop_coordinates
    )
    direction_label = select_direction_label(trips)

    route_row = (
        route_id,
        direction_id,
        direction_label,
        superset_stop_ids[0],
        superset_stop_ids[-1],
        total_distance,
    )
    stop_rows = [
        (route_id, direction_id, stop_id, sequence, ratio)
        for sequence, (stop_id, ratio) in enumerate(
            zip(superset_stop_ids, progress_ratios)
        )
    ]
    return route_row, stop_rows


def create_canonical_route_tables(connection: sqlite3.Connection) -> None:
    """(Re)create the canonical route tables; caller owns the transaction."""
    connection.execute("DROP TABLE IF EXISTS canonical_route_stops")
    connection.execute("DROP TABLE IF EXISTS canonical_routes")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS canonical_routes (
            route_id TEXT,
            direction_id INTEGER,
            direction_label TEXT,
            start_stop_id TEXT,
            end_stop_id TEXT,
            total_distance REAL,
            PRIMARY KEY (route_id, direction_id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS canonical_route_stops (
            route_id TEXT,
            direction_id INTEGER,
            stop_id TEXT,
            superset_sequence INTEGER,
            progress_ratio REAL,
            PRIMARY KEY (route_id, direction_id, stop_id),
            FOREIGN KEY (route_id, direction_id) REFERENCES canonical_routes(route_id, direction_id)
        )
        """
    )


def build_canonical_routes(connection: sqlite3.Connection) -> None:
    """Generate canonical_routes and canonical_route_stops from imported GTFS."""
    for required_table in ("trips", "stop_times", "stops"):
        if not table_exists(connection, required_table):
            LOGGER.warning(
                "Skipping canonical routes because %s table is missing",
                required_table,
            )
            return

    trip_columns = list_table_columns(connection, "trips")
    if not {"trip_id", "route_id"}.issubset(trip_columns):
        LOGGER.warning(
            "Skipping canonical routes because trips table lacks required columns"
        )
        return

    stop_time_columns = list_table_columns(connection, "stop_times")
    if not {"trip_id", "stop_id", "stop_sequence"}.issubset(stop_time_columns):
        LOGGER.warning(
            "Skipping canonical routes because stop_times table lacks required columns"
        )
        return

    stop_coordinates = fetch_stop_coordinates(connection)

    created_routes = 0
    inserted_stop_rows = 0
    skipped_groups = 0

    with connection:
        create_canonical_route_tables(connection)

        for (route_id, direction_id), trips in iter_direction_group_trips(connection):
            records = build_canonical_route_records(
                route_id, direction_id, trips, stop_coordinates
            )
            if records is None:
                skipped_groups += 1
                continue

            route_row, stop_rows = records
            connection.execute(
                "INSERT INTO canonical_routes (route_id, direction_id, "
                "direction_label, start_stop_id, end_stop_id, total_distance) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                route_row,
            )
            for chunk_start in range(0, len(stop_rows), IMPORT_CHUNK_SIZE):
                connection.executemany(
                    "INSERT INTO canonical_route_stops (route_id, direction_id, "
                    "stop_id, superset_sequence, progress_ratio) "
                    "VALUES (?, ?, ?, ?, ?)",
                    stop_rows[chunk_start : chunk_start + IMPORT_CHUNK_SIZE],
                )
            created_routes += 1
            inserted_stop_rows += len(stop_rows)

        for index_columns in (
            ("route_id", "direction_id", "superset_sequence"),
            ("stop_id",),
        ):
            index_name = build_index_name("canonical_route_stops", index_columns)
            quoted_columns = ", ".join(
                quote_identifier(column_name) for column_name in index_columns
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS "
                f"{quote_identifier(index_name)} ON "
                f"{quote_identifier('canonical_route_stops')} ({quoted_columns})"
            )

    LOGGER.info(
        "Created %d canonical routes with %d superset stops (%d groups skipped)",
        created_routes,
        inserted_stop_rows,
        skipped_groups,
    )


# ---------------------------------------------------------------------------
# Canonical stop counterparts (opposite-direction stop pairing)
#
# GTFS has no standard link between a stop and its opposite-direction twin
# across the street. We derive that link per (route_id, direction_id) from
# the canonical supersets: the counterpart of a stop is a stop of the same
# route in the opposite direction group, geometrically close, and at a
# mirrored position along the line. Loop routes without an opposite group
# correctly yield no counterpart.
# ---------------------------------------------------------------------------


def fetch_stop_parent_stations(connection: sqlite3.Connection) -> dict[str, str]:
    """Load stop_id -> parent_station for stops with a non-empty parent.

    parent_station is the official GTFS mechanism for grouping related stops
    (location_type 1 stations). Feeds rarely maintain it exhaustively, but
    where present it is authoritative, so it outranks geometric matching.
    """
    if not table_exists(connection, "stops"):
        return {}

    stop_columns = list_table_columns(connection, "stops")
    if not {"stop_id", "parent_station"}.issubset(stop_columns):
        return {}

    parent_stations: dict[str, str] = {}
    for stop_id, parent_station in connection.execute(
        f"SELECT {quote_identifier('stop_id')}, {quote_identifier('parent_station')} "
        f"FROM {quote_identifier('stops')} "
        f"WHERE {quote_identifier('parent_station')} IS NOT NULL "
        f"AND {quote_identifier('parent_station')} != ''"
    ):
        if stop_id is not None:
            parent_stations[str(stop_id)] = str(parent_station)

    return parent_stations


def fetch_canonical_direction_groups(
    connection: sqlite3.Connection,
) -> dict[tuple[str, int], dict[str, float]]:
    """Load canonical_route_stops as (route_id, direction_id) -> {stop_id: ratio}."""
    groups: dict[tuple[str, int], dict[str, float]] = {}
    for route_id, direction_id, stop_id, progress_ratio in connection.execute(
        "SELECT route_id, direction_id, stop_id, progress_ratio "
        "FROM canonical_route_stops"
    ):
        groups.setdefault((str(route_id), int(direction_id)), {})[str(stop_id)] = (
            float(progress_ratio)
        )
    return groups


def match_stop_counterparts(
    forward_ratios: dict[str, float],
    backward_ratios: dict[str, float],
    stop_coordinates: dict[str, tuple[float, float]],
    parent_stations: dict[str, str],
) -> list[tuple[str, str, float | None, str]]:
    """Pair each forward-direction stop with its opposite-direction twin.

    Returns (stop_id, counterpart_stop_id, distance_meters, match_type) rows.
    Matching priority per stop:

      1. 'same_stop'       - the stop itself serves both directions.
      2. 'parent_station'  - a candidate shares the stop's GTFS parent_station
                             (authoritative grouping; no distance or mirror
                             constraint applied).
      3. 'paired'          - geometric match: candidates within
                             COUNTERPART_MAX_DISTANCE_METERS whose mirrored
                             progress |p - (1 - p_candidate)| stays below
                             COUNTERPART_MAX_MIRROR_ERROR; the nearest wins.

    The mirror check is a filter, not a ranking: superset ratios of the two
    directions are not exactly symmetric (short-turns, branch interleaving),
    so ranking by mirror error picks wrong stops. Its job is only to reject
    candidates from another passage of the same route through the area.
    Distance decides among the survivors; stop_id breaks remaining ties for
    reproducible builds. Stops without any admissible candidate produce no
    row - the app then correctly offers no direction switch.
    """
    matches: list[tuple[str, str, float | None, str]] = []

    for stop_id in sorted(forward_ratios):
        if stop_id in backward_ratios:
            matches.append((stop_id, stop_id, 0.0, "same_stop"))
            continue

        stop_coordinate = stop_coordinates.get(stop_id)

        def candidate_distance(candidate_id: str) -> float | None:
            candidate_coordinate = stop_coordinates.get(candidate_id)
            if stop_coordinate is None or candidate_coordinate is None:
                return None
            return haversine_distance_meters(
                stop_coordinate[0],
                stop_coordinate[1],
                candidate_coordinate[0],
                candidate_coordinate[1],
            )

        parent_station = parent_stations.get(stop_id, "")
        if parent_station:
            parent_candidates = sorted(
                candidate_id
                for candidate_id in backward_ratios
                if parent_stations.get(candidate_id, "") == parent_station
            )
            if parent_candidates:
                best_candidate = min(
                    parent_candidates,
                    key=lambda candidate_id: (
                        candidate_distance(candidate_id)
                        if candidate_distance(candidate_id) is not None
                        else float("inf"),
                        candidate_id,
                    ),
                )
                matches.append(
                    (
                        stop_id,
                        best_candidate,
                        candidate_distance(best_candidate),
                        "parent_station",
                    )
                )
                continue

        stop_ratio = forward_ratios[stop_id]
        geometric_candidates: list[tuple[float, str]] = []
        for candidate_id, candidate_ratio in backward_ratios.items():
            distance = candidate_distance(candidate_id)
            if distance is None or distance > COUNTERPART_MAX_DISTANCE_METERS:
                continue
            mirror_error = abs(stop_ratio - (1.0 - candidate_ratio))
            if mirror_error > COUNTERPART_MAX_MIRROR_ERROR:
                continue
            geometric_candidates.append((distance, candidate_id))

        if geometric_candidates:
            distance, candidate_id = min(geometric_candidates)
            matches.append((stop_id, candidate_id, distance, "paired"))

    return matches


def create_canonical_stop_counterpart_table(connection: sqlite3.Connection) -> None:
    """(Re)create the counterpart table; caller owns the transaction."""
    connection.execute("DROP TABLE IF EXISTS canonical_stop_counterparts")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS canonical_stop_counterparts (
            route_id TEXT,
            direction_id INTEGER,
            stop_id TEXT,
            counterpart_stop_id TEXT,
            counterpart_direction_id INTEGER,
            counterpart_distance REAL,
            match_type TEXT,
            PRIMARY KEY (route_id, direction_id, stop_id),
            FOREIGN KEY (route_id, direction_id) REFERENCES canonical_routes(route_id, direction_id)
        )
        """
    )


def build_canonical_stop_counterparts(connection: sqlite3.Connection) -> None:
    """Generate canonical_stop_counterparts from the canonical route tables."""
    for required_table in ("canonical_routes", "canonical_route_stops"):
        if not table_exists(connection, required_table):
            LOGGER.warning(
                "Skipping stop counterparts because %s table is missing",
                required_table,
            )
            return

    direction_groups = fetch_canonical_direction_groups(connection)
    stop_coordinates = fetch_stop_coordinates(connection)
    parent_stations = fetch_stop_parent_stations(connection)

    inserted_rows = 0
    match_type_counts: dict[str, int] = {}
    groups_without_opposite = 0

    with connection:
        create_canonical_stop_counterpart_table(connection)

        for route_id, direction_id in sorted(direction_groups):
            # GTFS constrains direction_id to 0 or 1, so the opposite group
            # is always the complement.
            opposite_key = (route_id, 1 - direction_id)
            if opposite_key not in direction_groups:
                groups_without_opposite += 1
                continue

            matches = match_stop_counterparts(
                direction_groups[(route_id, direction_id)],
                direction_groups[opposite_key],
                stop_coordinates,
                parent_stations,
            )
            rows = [
                (
                    route_id,
                    direction_id,
                    stop_id,
                    counterpart_stop_id,
                    1 - direction_id,
                    distance,
                    match_type,
                )
                for stop_id, counterpart_stop_id, distance, match_type in matches
            ]
            for chunk_start in range(0, len(rows), IMPORT_CHUNK_SIZE):
                connection.executemany(
                    "INSERT INTO canonical_stop_counterparts (route_id, "
                    "direction_id, stop_id, counterpart_stop_id, "
                    "counterpart_direction_id, counterpart_distance, match_type) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    rows[chunk_start : chunk_start + IMPORT_CHUNK_SIZE],
                )
            inserted_rows += len(rows)
            for _, _, _, match_type in matches:
                match_type_counts[match_type] = match_type_counts.get(match_type, 0) + 1

        index_name = build_index_name("canonical_stop_counterparts", ("stop_id",))
        connection.execute(
            "CREATE INDEX IF NOT EXISTS "
            f"{quote_identifier(index_name)} ON "
            f"{quote_identifier('canonical_stop_counterparts')} "
            f"({quote_identifier('stop_id')})"
        )

    LOGGER.info(
        "Created %d stop counterparts (%s; %d one-directional groups skipped)",
        inserted_rows,
        ", ".join(
            f"{match_type}: {count}"
            for match_type, count in sorted(match_type_counts.items())
        )
        or "none",
        groups_without_opposite,
    )


TRANSFER_TABLES = ("stop_lines", "stop_transfers", "canonical_route_transfers")


def build_transfer_tables(connection: sqlite3.Connection, config: TransferConfig) -> None:
    """Schema 1.4 transfer tables; see scripts/stop_transfers.py for the rules."""
    counts = build_stop_transfers(connection, config)
    LOGGER.info(
        "Created transfer tables (reference week from %s): %d stop lines, %d stop transfers, %d route transfers",
        counts["reference_week"],
        counts["stop_lines"],
        counts["stop_transfers"],
        counts["canonical_route_transfers"],
    )


STATION_TABLES = ("station_groups", "station_group_members")


def build_station_tables(connection: sqlite3.Connection, config: StationConfig) -> None:
    """Schema 1.5 station tables; see scripts/station_groups.py for the rules."""
    counts = build_station_groups(connection, config)
    LOGGER.info(
        "Created station tables: %d GTFS stations, %d inferred stations, %d member stops",
        counts["gtfs"],
        counts["inferred"],
        counts["members"],
    )


def build_pattern_tables(connection: sqlite3.Connection) -> None:
    """Schema 1.6 route pattern tables; see scripts/route_patterns.py for the rules."""
    counts = build_route_patterns(connection)
    LOGGER.info(
        "Created route pattern tables: %d patterns (%d primary), %d trips, %d simplified shapes",
        counts["patterns"],
        counts["primary"],
        counts["trips"],
        counts["shapes"],
    )


def build_street_anchor_table(
    connection: sqlite3.Connection,
    osm_roads: Path | None,
    osm_timestamp: str,
    overrides: list[Override] | None = None,
    summary_label: str = "",
) -> None:
    """Schema 1.7 street anchors; see scripts/street_anchors.py for the rules."""
    if osm_roads is None:
        LOGGER.warning("No OSM roads given (--osm-roads); stop_street_anchors has only manual anchors")
    counts = build_street_anchors(
        connection, load_roads(osm_roads) if osm_roads else None, osm_timestamp, overrides or ()
    )
    LOGGER.info(
        "Created street anchors: %d of %d stops (%d manual; %d OSM street segments near stops)",
        counts["anchors"],
        counts["stops"],
        counts["manual"],
        counts["segments"],
    )
    for problem in counts["override_problems"]:
        LOGGER.warning("Skipped street anchor override %s", problem)
    if osm_roads is not None:
        write_street_anchor_summary(connection, summary_label, counts)


def write_street_anchor_summary(connection: sqlite3.Connection, label: str, counts: dict) -> None:
    """Stops without an anchor (no drivable street within 40 m, no override) for the workflow summary.

    New stops show up here, so someone can check them in the app and add an
    override from OSM, aerial imagery or local knowledge if Look Around stays empty.
    """
    names = dict(connection.execute("SELECT stop_id, stop_name FROM stops"))
    missing = counts["missing"]
    lines = [
        f"### Street anchors {label}".rstrip(),
        "",
        f"{counts['anchors']} of {counts['stops']} stops have a street anchor ({counts['manual']} manual); "
        f"{len(missing)} have none.",
    ]
    if missing:
        lines += ["", "<details><summary>Stops without a street anchor</summary>", ""]
        lines += [f"- `{stop_id}` {names.get(stop_id) or ''}".rstrip() for stop_id in missing]
        lines += ["", "</details>"]
    lines += [f"- Skipped override {problem}" for problem in counts["override_problems"]]
    text = "\n".join(lines) + "\n"
    LOGGER.info("Stops without a street anchor: %s", ", ".join(missing) or "none")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert a GTFS directory into an optimized SQLite database."
    )
    parser.add_argument(
        "input_path",
        nargs="?",
        type=Path,
        help="Optional path to the GTFS directory containing .txt files.",
    )
    parser.add_argument(
        "--agency",
        help="Agency ID from config/agencies.json, for example pvta or uta.",
    )
    parser.add_argument(
        "--url",
        help="Override GTFS download URL for the selected agency.",
    )
    parser.add_argument(
        "--output",
        "-o",
        default=None,
        help="Output SQLite database filename.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging verbosity.",
    )
    parser.add_argument(
        "--cleanup-extracted",
        action="store_true",
        help="Delete the extracted GTFS folder after a successful run when data was downloaded.",
    )
    parser.add_argument(
        "--force-update",
        action="store_true",
        help="Force download and conversion even if no newer GTFS source metadata is detected.",
    )
    parser.add_argument("--status-file", type=Path, help="Write the successful conversion result to this file.")
    parser.add_argument(
        "--osm-roads",
        type=Path,
        help="osmium geojsonseq export of the agency's OSM highways for stop_street_anchors; "
        "without it the table stays empty.",
    )
    parser.add_argument("--osm-timestamp", default="", help="OSM data timestamp recorded with the street anchors.")
    return parser.parse_args()


def configure_logging(log_level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main() -> int:
    args = parse_args()
    configure_logging(args.log_level)
    if args.status_file:
        args.status_file.unlink(missing_ok=True)

    try:
        agencies_config = load_agencies_config(get_agencies_config_path())
    except (OSError, json.JSONDecodeError, ValueError) as error:
        LOGGER.error("Failed to load agencies config: %s", error)
        return 1

    agency_config: dict[str, str] | None = None
    if args.agency:
        try:
            agency_config = resolve_agency_config(agencies_config, args.agency)
        except ValueError as error:
            LOGGER.error("%s", error)
            return 1

    try:
        input_path = resolve_input_path(args.input_path, args.agency)
    except (ValueError, FileNotFoundError) as error:
        LOGGER.error("%s", error)
        return 1

    gtfs_url = args.url or (agency_config or {}).get("url")
    try:
        extra_sources = [] if args.url else parse_extra_sources(agency_config or {})
        fallback_urls = [] if args.url else parse_fallback_urls(agency_config or {})
    except (TypeError, ValueError) as error:
        LOGGER.error("Invalid source config: %s", error)
        return 1
    output_path = resolve_output_path(input_path, args.agency, args.output)

    LOGGER.info("Starting GTFS conversion pipeline")
    LOGGER.info("Agency: %s", args.agency or input_path.name)
    LOGGER.info("Input path: %s", input_path)
    LOGGER.info("Output database: %s", output_path)
    if gtfs_url:
        LOGGER.info("GTFS URL: %s", gtfs_url)

    upstream_metadata: dict[str, str] | None = None
    should_download = False
    release_check_failed = False
    if args.agency and gtfs_url and args.input_path is None:
        if args.force_update:
            should_download = True
            LOGGER.info(
                "Force update enabled; skipping remote release comparison and downloading GTFS source."
            )
        else:
            try:
                should_update, upstream_metadata, last_release_metadata, decision_reason = needs_update(
                    args.agency, gtfs_url, extra_sources=extra_sources
                )
            except (
                OSError,
                ValueError,
                json.JSONDecodeError,
                HTTPError,
                URLError,
            ) as error:
                release_check_failed = True
                LOGGER.warning("Release check failed, evaluating local GTFS availability: %s", error)
            else:
                LOGGER.info(
                    "Release decision for %s: should_update=%s, reason=%s, upstream_last_modified=%s, upstream_etag=%s, release_source_last_modified=%s, release_source_etag=%s",
                    args.agency,
                    should_update,
                    decision_reason,
                    upstream_metadata.get("source_last_modified", ""),
                    upstream_metadata.get("source_etag", ""),
                    last_release_metadata.get("source_last_modified", ""),
                    last_release_metadata.get("source_etag", ""),
                )
                if not should_update:
                    LOGGER.info("No update needed; skipping download, conversion, and release creation.")
                    if args.status_file:
                        args.status_file.write_text("unchanged\n", encoding="utf-8")
                    return 0
                should_download = True

    if gtfs_url and release_check_failed and (not input_path.exists() or is_folder_empty(input_path)):
        if release_check_failed:
            LOGGER.info("Local GTFS folder is missing or empty after release-check failure. Forcing download.")
        should_download = True

    try:
        variant = parse_variant(agency_config or {}) if extra_sources else None
    except (TypeError, ValueError) as error:
        LOGGER.error("Invalid variant config: %s", error)
        return 1
    variant_input_path = input_path.parent / f"{input_path.name}-{variant['name']}" if variant else None
    try:
        transfer_config = parse_transfer_config(agency_config)
    except (TypeError, ValueError) as error:
        LOGGER.error("Invalid transfers config: %s", error)
        return 1
    try:
        station_config = parse_station_config(agency_config)
    except (TypeError, ValueError) as error:
        LOGGER.error("Invalid stations config: %s", error)
        return 1

    if args.osm_roads and not args.osm_roads.is_file():
        LOGGER.error("OSM roads file does not exist: %s", args.osm_roads)
        return 1
    try:
        anchor_overrides = load_overrides(get_street_anchor_overrides_path(), args.agency or input_path.name)
    except (OSError, ValueError) as error:
        LOGGER.error("Invalid street anchor overrides: %s", error)
        return 1

    if should_download:
        try:
            try:
                download_and_extract_zip(gtfs_url, input_path)
            except ValueError as error:
                if not fallback_urls:
                    raise
                LOGGER.warning("%s", error)
                # A mirror can lag behind the agency, so a scheduled run never replaces a published feed with it.
                # Mirrors serve the first release and forced builds.
                if not args.force_update and has_published_release(args.agency):
                    print(f"::warning::{args.agency}: {gtfs_url} is unavailable; the published release stays.")
                    if args.status_file:
                        args.status_file.write_text("unchanged\n", encoding="utf-8")
                    return 0
                mirror = download_from_mirrors(fallback_urls, input_path)
                print(f"::warning::{args.agency}: {gtfs_url} is unavailable; built from the mirror {mirror}.")
                # No source metadata, so the next run that reaches the agency's server rebuilds from it.
                upstream_metadata = {}
            if variant_input_path is not None:
                # The primary pack stays exactly the upstream feed (older apps, backend, routing); the variant
                # pack adds the extra sources and is only offered through feeds.json to apps that support it.
                if variant_input_path.exists():
                    shutil.rmtree(variant_input_path)
                shutil.copytree(input_path, variant_input_path)
                merge_extra_sources(variant_input_path, extra_sources)
        except ValueError as error:
            LOGGER.error("%s", error)
            return 1
        if upstream_metadata is None and extra_sources:
            # Forced builds record the combined metadata too, so the next scheduled run compares like with like.
            try:
                upstream_metadata = fetch_combined_source_metadata(gtfs_url, extra_sources)
            except (OSError, ValueError, HTTPError, URLError) as error:
                LOGGER.warning("Could not record combined source metadata: %s", error)

    if not input_path.exists():
        LOGGER.error("Input path does not exist: %s", input_path)
        return 1

    if not input_path.is_dir():
        LOGGER.error("Input path is not a directory: %s", input_path)
        return 1

    agency_label = args.agency or input_path.name
    result = build_outputs(
        input_path,
        output_path,
        agency_label,
        transfer_config=transfer_config,
        station_config=station_config,
        osm_roads=args.osm_roads,
        osm_timestamp=args.osm_timestamp,
        anchor_overrides=anchor_overrides,
    )
    if result is None:
        return 1
    validated_tables, total_rows, zip_path = result

    if variant_input_path is not None and variant_input_path.is_dir():
        variant_output_path = output_path.with_name(f"{output_path.stem}.{variant['name']}{output_path.suffix}")
        if build_outputs(
            variant_input_path,
            variant_output_path,
            agency_label,
            extra_metadata=[("variant_requires", ",".join(variant["requires"]))],
            transfer_config=transfer_config,
            station_config=station_config,
            osm_roads=args.osm_roads,
            osm_timestamp=args.osm_timestamp,
            anchor_overrides=anchor_overrides,
        ) is None:
            return 1

    if args.agency and upstream_metadata is not None:
        try:
            update_release_cache(args.agency, upstream_metadata)
        except (OSError, ValueError, json.JSONDecodeError) as error:
            LOGGER.error("Failed to update release cache: %s", error)
            return 1

    if args.agency:
        release_notes_path = output_path.with_suffix(".release-notes.md")
        try:
            write_release_notes(
                release_notes_path,
                args.agency,
                upstream_metadata or {},
                validated_tables,
                total_rows,
            )
        except OSError as error:
            LOGGER.error("Failed to write release notes: %s", error)
            return 1

    if should_download and args.cleanup_extracted:
        try:
            cleanup_extracted_folder(input_path)
            if variant_input_path is not None:
                cleanup_extracted_folder(variant_input_path)
        except OSError as error:
            LOGGER.error("Failed to clean up extracted GTFS folder: %s", error)
            return 1

    LOGGER.info("SQLite archive is available at: %s", zip_path)
    if args.status_file:
        args.status_file.write_text("generated\n", encoding="utf-8")
    return 0


def build_outputs(
    input_path: Path,
    output_path: Path,
    agency_label: str,
    extra_metadata: list[tuple[str, str]] | None = None,
    transfer_config: TransferConfig | None = None,
    station_config: StationConfig | None = None,
    osm_roads: Path | None = None,
    osm_timestamp: str = "",
    anchor_overrides: list[Override] | None = None,
) -> tuple[int, int, Path] | None:
    """Convert one GTFS folder into `{output}.sqlite(.zip)` and the normalized `{output}.gtfs.zip`.

    Returns (validated tables, total rows, SQLite archive path), or None after logging the failure.
    """
    try:
        gtfs_files = discover_gtfs_files(input_path)
    except FileNotFoundError as error:
        LOGGER.error("%s", error)
        return None

    LOGGER.info("Discovered %d GTFS files in %s", len(gtfs_files), input_path)
    LOGGER.debug("GTFS files: %s", [path.name for path in gtfs_files])

    try:
        connection = connect_sqlite(output_path)
    except sqlite3.Error as error:
        LOGGER.error("Failed to connect to SQLite database %s: %s", output_path, error)
        return None

    steps = (
        ("create GTFS tables", lambda: create_gtfs_tables(connection, gtfs_files), (OSError, ValueError, sqlite3.Error)),
        ("import GTFS data", lambda: import_gtfs_data(connection, gtfs_files), (OSError, ValueError, sqlite3.Error)),
        ("enrich route realtime IDs", lambda: enrich_route_realtime_ids(connection, agency_label), (OSError, ValueError, sqlite3.Error)),
        ("create app_metadata", lambda: create_app_metadata(connection, input_path, agency_label, extra_rows=extra_metadata), (sqlite3.Error,)),
        ("create recommended indexes", lambda: create_recommended_indexes(connection, gtfs_files), (OSError, ValueError, sqlite3.Error)),
        ("add time-in-seconds columns", lambda: add_time_seconds_columns(connection), (sqlite3.Error,)),
        ("check time-in-seconds columns", lambda: check_time_seconds_columns(connection), (ValueError, sqlite3.Error)),
        ("build canonical routes", lambda: build_canonical_routes(connection), (ValueError, sqlite3.Error)),
        ("build stop counterparts", lambda: build_canonical_stop_counterparts(connection), (ValueError, sqlite3.Error)),
        ("build stop transfers", lambda: build_transfer_tables(connection, transfer_config or TransferConfig()), (ValueError, sqlite3.Error)),
        ("build station groups", lambda: build_station_tables(connection, station_config or StationConfig()), (ValueError, sqlite3.Error)),
        ("build route patterns", lambda: build_pattern_tables(connection), (ValueError, sqlite3.Error)),
        ("build street anchors", lambda: build_street_anchor_table(connection, osm_roads, osm_timestamp, anchor_overrides, output_path.stem), (OSError, ValueError, sqlite3.Error)),
        # Index builds and the seconds UPDATE leave half-filled pages; VACUUM
        # repacks them and shrinks the download by about 1 MB per pack.
        ("compact database", lambda: connection.execute("VACUUM"), (sqlite3.Error,)),
    )
    for label, step, handled in steps:
        try:
            step()
        except handled as error:
            LOGGER.error("Failed to %s: %s", label, error)
            connection.close()
            return None
    connection.close()

    try:
        validated_tables, total_rows = validate_database(output_path, input_path)
    except (FileNotFoundError, OSError, ValueError, sqlite3.Error) as error:
        LOGGER.error("Database validation failed: %s", error)
        return None

    try:
        zip_path = zip_sqlite_file(output_path)
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        LOGGER.error("Failed to create SQLite archive: %s", error)
        return None

    try:
        write_normalized_gtfs_zip(gtfs_files, output_path.with_suffix(".gtfs.zip"))
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        LOGGER.error("Failed to create normalized GTFS archive: %s", error)
        return None

    LOGGER.info(
        "SQLite schema, data, metadata, and indexes initialized successfully: %s (%d tables, %d rows)",
        output_path,
        validated_tables,
        total_rows,
    )
    return validated_tables, total_rows, zip_path


if __name__ == "__main__":
    raise SystemExit(main())

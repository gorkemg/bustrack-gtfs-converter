"""Validate the generated release asset before any release is modified."""
import argparse
import re
from datetime import datetime
import uuid
import sqlite3
import stat
import tempfile
import zipfile
from pathlib import Path

MAX_DATABASE_SIZE = 2 * 1024 * 1024 * 1024
# Minor versions only add tables or columns; apps check the major version only.
SUPPORTED_SCHEMA_VERSIONS = {"1.2", "1.3", "1.4", "1.5"}
TIME_SECONDS_COLUMNS = (("arrival_time", "arrival_secs"), ("departure_time", "departure_secs"))


def copy_bounded(source, destination, expected_size: int) -> None:
    copied = 0
    while True:
        chunk = source.read(min(65536, MAX_DATABASE_SIZE - copied + 1))
        if not chunk:
            break
        copied += len(chunk)
        if copied > MAX_DATABASE_SIZE or copied > expected_size:
            raise ValueError("Decompressed database exceeds its size limit")
        destination.write(chunk)
    if copied != expected_size:
        raise ValueError("Decompressed database size does not match archive metadata")


VARIANT_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


def validate_release(archive_path: Path, agency: str) -> None:
    """Validate `{agency}.sqlite.zip` or a variant build `{agency}.{variant}.sqlite.zip` (extra_sources)."""
    variant = archive_path.name.removeprefix(f"{agency}.").removesuffix(".sqlite.zip") if archive_path.name != f"{agency}.sqlite.zip" else ""
    if variant and (not archive_path.name.startswith(f"{agency}.") or not archive_path.name.endswith(".sqlite.zip") or not VARIANT_NAME.fullmatch(variant)):
        raise ValueError("Unexpected archive name or file type")
    stem = f"{agency}.{variant}" if variant else agency
    if archive_path.is_symlink() or not archive_path.is_file():
        raise ValueError("Unexpected archive name or file type")
    if not 0 < archive_path.stat().st_size <= MAX_DATABASE_SIZE:
        raise ValueError("Invalid archive size")
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        if len(entries) != 1 or entries[0].filename != f"{stem}.sqlite":
            raise ValueError("Archive must contain exactly the expected SQLite file")
        entry = entries[0]
        mode = entry.external_attr >> 16
        if entry.is_dir() or (stat.S_IFMT(mode) not in (0, stat.S_IFREG)):
            raise ValueError("Archive entry must be a regular file")
        if not 0 < entry.file_size <= MAX_DATABASE_SIZE or not 0 < entry.compress_size <= MAX_DATABASE_SIZE:
            raise ValueError("Invalid archive entry size")
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "release.sqlite"
            with archive.open(entry) as source, database.open("wb") as dest:
                copy_bounded(source, dest, entry.file_size)
            with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
                if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("SQLite integrity check failed")
                metadata = dict(connection.execute("SELECT key, value FROM app_metadata"))
                if metadata.get("agency_id") != agency or metadata.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
                    raise ValueError("SQLite agency or schema version does not match")
                required_metadata = {"build_timestamp", "build_id", "agency_id", "git_commit_sha", "workflow_run_id", "feed_start_date", "feed_end_date", "gtfs_source_filename", "schema_version"}
                if not required_metadata.issubset(metadata) or not metadata["gtfs_source_filename"]:
                    raise ValueError("Missing required release metadata")
                if bool(variant) != bool(metadata.get("variant_requires")):
                    raise ValueError("Variant builds, and only they, must declare variant_requires")
                try:
                    timestamp = datetime.fromisoformat(metadata["build_timestamp"])
                    uuid.UUID(metadata["build_id"])
                    if timestamp.tzinfo is None:
                        raise ValueError("Build timestamp must include a timezone")
                    for key in ("feed_start_date", "feed_end_date"):
                        if metadata[key]:
                            datetime.strptime(metadata[key], "%Y%m%d")
                    if metadata["feed_start_date"] and metadata["feed_end_date"] and metadata["feed_start_date"] > metadata["feed_end_date"]:
                        raise ValueError("Invalid feed date range")
                except (ValueError, TypeError) as error:
                    raise ValueError("Invalid release metadata") from error
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"stops", "trips", "stop_times"}.issubset(tables):
                    raise ValueError("SQLite is missing required GTFS tables")
                for table in ("stops", "trips", "stop_times"):
                    if connection.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() is None:
                        raise ValueError(f"SQLite table {table} is empty")

                validate_canonical(connection)
                validate_time_seconds(connection, metadata["schema_version"])
                validate_transfers(connection, metadata["schema_version"])
                validate_stations(connection, metadata["schema_version"])


def validate_time_seconds(connection: sqlite3.Connection, schema_version: str) -> None:
    """Schema 1.3: stop_times carries integer twins of its time columns."""
    columns = {row[1] for row in connection.execute('PRAGMA table_info("stop_times")')}
    for text_column, seconds_column in TIME_SECONDS_COLUMNS:
        if text_column not in columns:
            continue
        if seconds_column not in columns:
            if schema_version == "1.2":
                continue
            raise ValueError(f"Schema {schema_version} requires stop_times.{seconds_column}")
        bad = connection.execute(
            f'SELECT COUNT(*) FROM stop_times WHERE COALESCE("{text_column}", \'\') <> \'\' AND "{seconds_column}" IS NULL'
        ).fetchone()[0]
        if bad:
            raise ValueError(f"{bad} stop_times rows have {text_column} but no {seconds_column}")


TRANSFER_TABLES = ("stop_lines", "stop_transfers", "canonical_route_transfers")
TRANSFER_ROLES = {"best", "along", "rare"}
TRANSFER_MATCH_TYPES = {"parent_station", "nearby", "rail_hub", "gtfs_transfer"}


def validate_transfers(connection: sqlite3.Connection, schema_version: str) -> None:
    """Schema 1.4: transfer tables exist and reference real stops and routes."""
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not set(TRANSFER_TABLES) & tables and schema_version in ("1.2", "1.3"):
        return
    if not set(TRANSFER_TABLES) <= tables:
        raise ValueError(f"Schema {schema_version} requires {', '.join(TRANSFER_TABLES)}")
    if connection.execute("SELECT 1 FROM stop_lines LIMIT 1").fetchone() is None:
        raise ValueError("stop_lines is empty")
    checks = {
        "stop_lines with unknown stop or route": "SELECT COUNT(*) FROM stop_lines l LEFT JOIN stops s ON s.stop_id = l.stop_id "
        "LEFT JOIN routes r ON r.route_id = l.route_id WHERE s.stop_id IS NULL OR r.route_id IS NULL",
        "stop_transfers self pairs or bad distances": "SELECT COUNT(*) FROM stop_transfers WHERE from_stop_id = to_stop_id "
        "OR distance_m < 0 OR walk_secs < 0 OR (match_type <> 'gtfs_transfer' AND match_type <> 'parent_station' AND distance_m > 500)",
        "stop_transfers with unknown stops": "SELECT COUNT(*) FROM stop_transfers t LEFT JOIN stops a ON a.stop_id = t.from_stop_id "
        "LEFT JOIN stops b ON b.stop_id = t.to_stop_id WHERE a.stop_id IS NULL OR b.stop_id IS NULL",
        "route transfers outside canonical stops": "SELECT COUNT(*) FROM canonical_route_transfers t LEFT JOIN canonical_route_stops c "
        "ON c.route_id = t.route_id AND c.direction_id = t.direction_id AND c.stop_id = t.stop_id WHERE c.stop_id IS NULL",
        "route transfers to own route or unknown route": "SELECT COUNT(*) FROM canonical_route_transfers t LEFT JOIN routes r "
        "ON r.route_id = t.transfer_route_id WHERE r.route_id IS NULL OR t.transfer_route_id = t.route_id",
    }
    for label, query in checks.items():
        bad = connection.execute(query).fetchone()[0]
        if bad:
            raise ValueError(f"{bad} {label}")
    roles = {row[0] for row in connection.execute("SELECT DISTINCT role FROM canonical_route_transfers")}
    matches = {row[0] for row in connection.execute("SELECT DISTINCT match_type FROM stop_transfers")}
    if not roles <= TRANSFER_ROLES or not matches <= TRANSFER_MATCH_TYPES:
        raise ValueError("Unknown transfer role or match type")


STATION_TABLES = ("station_groups", "station_group_members")
STATION_KINDS = {"hub", "pair"}
STATION_SOURCES = {"gtfs", "inferred"}


def validate_stations(connection: sqlite3.Connection, schema_version: str) -> None:
    """Schema 1.5: station tables exist; members are real, served stops in exactly one station."""
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if schema_version in ("1.2", "1.3", "1.4") and not set(STATION_TABLES) & tables:
        return
    if not set(STATION_TABLES) <= tables:
        raise ValueError(f"Schema {schema_version} requires {', '.join(STATION_TABLES)}")
    checks = {
        "station members with unknown stop": "SELECT COUNT(*) FROM station_group_members m LEFT JOIN stops s ON s.stop_id = m.stop_id "
        "WHERE s.stop_id IS NULL",
        "station members without a station": "SELECT COUNT(*) FROM station_group_members m LEFT JOIN station_groups g "
        "ON g.station_id = m.station_id WHERE g.station_id IS NULL",
        "stations with a wrong member count": "SELECT COUNT(*) FROM station_groups g WHERE g.member_count < 2 OR g.member_count <> "
        "(SELECT COUNT(*) FROM station_group_members m WHERE m.station_id = g.station_id)",
        "station members with an empty label": "SELECT COUNT(*) FROM station_group_members WHERE TRIM(label) = ''",
    }
    for label, query in checks.items():
        bad = connection.execute(query).fetchone()[0]
        if bad:
            raise ValueError(f"{bad} {label}")
    kinds = {row[0] for row in connection.execute("SELECT DISTINCT kind FROM station_groups")}
    sources = {row[0] for row in connection.execute("SELECT DISTINCT source FROM station_groups")}
    if not kinds <= STATION_KINDS or not sources <= STATION_SOURCES:
        raise ValueError("Unknown station kind or source")


def validate_canonical(connection: sqlite3.Connection) -> None:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"canonical_routes", "canonical_route_stops", "canonical_stop_counterparts"}
    if not required.issubset(tables):
        raise ValueError("Missing canonical tables")
    routes = connection.execute("SELECT route_id, direction_id, start_stop_id, end_stop_id FROM canonical_routes").fetchall()
    if not routes:
        raise ValueError("No canonical routes")
    groups = {}
    for route, direction, start, end in routes:
        rows = connection.execute("SELECT stop_id, superset_sequence, progress_ratio FROM canonical_route_stops WHERE route_id=? AND direction_id=? ORDER BY superset_sequence", (route, direction)).fetchall()
        if len(rows) < 2 or rows[0][0] != start or rows[-1][0] != end or [r[1] for r in rows] != list(range(len(rows))):
            raise ValueError("Invalid canonical stop ordering")
        ratios = [r[2] for r in rows]
        if any(not isinstance(r, (int, float)) or not 0 <= r <= 1 for r in ratios) or ratios[0] != 0 or ratios[-1] != 1 or ratios != sorted(ratios):
            raise ValueError("Invalid canonical progress ratios")
        groups[(route, direction)] = {r[0] for r in rows}
    if connection.execute("SELECT COUNT(*) FROM canonical_route_stops").fetchone()[0] != sum(map(len, groups.values())):
        raise ValueError("Orphan or duplicate canonical stops")
    for route, direction, stop, counterpart, opposite, distance, match in connection.execute("SELECT route_id, direction_id, stop_id, counterpart_stop_id, counterpart_direction_id, counterpart_distance, match_type FROM canonical_stop_counterparts"):
        if direction not in (0, 1) or opposite != 1 - direction or stop not in groups.get((route, direction), set()) or counterpart not in groups.get((route, opposite), set()) or match not in ("same_stop", "parent_station", "paired") or (distance is not None and (not isinstance(distance, (int, float)) or distance < 0)) or (match == "same_stop" and (stop != counterpart or distance != 0)):
            raise ValueError("Invalid canonical counterpart")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agency")
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    validate_release(args.archive, args.agency)


if __name__ == "__main__":
    main()

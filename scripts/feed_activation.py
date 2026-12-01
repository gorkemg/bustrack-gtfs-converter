"""Decide whether a freshly built feed may replace the production release right away.

Some agencies (UTA, 2026-11-25) publish a feed whose service only starts days later and that no longer
contains the current service. Publishing it to `{agency}` immediately leaves every client without departures
until the start date. Instead such a feed is staged as `{agency}-next` and promoted on its start date
(gtfs-promote-next.yml).

Rules (dates are service days in the feed's agency time zone):
- stage   when the new feed starts after today AND the current production feed still covers today;
- publish otherwise (the new feed is in service, or the current one has nothing to protect any more).

The module is pure apart from reading SQLite archives; the CLI writes `key=value` lines for GITHUB_OUTPUT.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "UTC"


@dataclass(frozen=True)
class FeedWindow:
    start: date
    end: date
    timezone: str = DEFAULT_TIMEZONE

    def covers(self, day: date) -> bool:
        return self.start <= day <= self.end


def parse_gtfs_date(value: str) -> date:
    value = value.strip()
    if len(value) != 8 or not value.isdigit():
        raise ValueError(f"invalid GTFS date: {value!r}")
    return date(int(value[0:4]), int(value[4:6]), int(value[6:8]))


def service_day(now: datetime, tz_name: str) -> date:
    """Today's service day in the agency time zone (falls back to UTC for unknown zones)."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    try:
        zone = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(DEFAULT_TIMEZONE)
    return now.astimezone(zone).date()


def decide(new: FeedWindow, current: FeedWindow | None, now: datetime) -> tuple[str, str]:
    """Return ("publish" | "stage", reason)."""
    today = service_day(now, new.timezone)
    if new.start <= today:
        return "publish", "new_feed_in_service"
    if current is None:
        return "publish", "no_current_feed"
    if not current.covers(today):
        return "publish", "current_feed_not_in_service"
    return "stage", f"new_feed_starts_{new.start.isoformat()}"


def is_due(candidate: FeedWindow, now: datetime) -> bool:
    """A staged feed is promoted once its first service day has begun in the agency time zone."""
    return candidate.start <= service_day(now, candidate.timezone)


def read_feed_window(sqlite_zip: Path) -> FeedWindow:
    """Read feed_start_date/feed_end_date (app_metadata) and agency_timezone from a release archive."""
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(sqlite_zip) as archive:
            names = [name for name in archive.namelist() if name.endswith((".sqlite", ".db"))]
            if len(names) != 1:
                raise ValueError(f"{sqlite_zip} must contain exactly one SQLite database, found {names}")
            target = Path(tmp) / "feed.sqlite"
            target.write_bytes(archive.read(names[0]))
        connection = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        try:
            metadata = dict(connection.execute("SELECT key, value FROM app_metadata").fetchall())
            row = connection.execute("SELECT agency_timezone FROM agency LIMIT 1").fetchone()
        finally:
            connection.close()
    tz_name = (row[0] or "").strip() if row else ""
    return FeedWindow(
        start=parse_gtfs_date(str(metadata.get("feed_start_date", ""))),
        end=parse_gtfs_date(str(metadata.get("feed_end_date", ""))),
        timezone=tz_name or DEFAULT_TIMEZONE,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    decide_cmd = sub.add_parser("decide", help="publish or stage a new feed")
    decide_cmd.add_argument("--new", type=Path, required=True)
    decide_cmd.add_argument("--current", type=Path)
    due_cmd = sub.add_parser("due", help="is a staged feed due for promotion")
    due_cmd.add_argument("--candidate", type=Path, required=True)
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    if args.command == "decide":
        new = read_feed_window(args.new)
        current = read_feed_window(args.current) if args.current and args.current.is_file() else None
        action, reason = decide(new, current, now)
        print(f"action={action}")
        print(f"reason={reason}")
        print(f"feed_start={new.start:%Y%m%d}")
    else:
        candidate = read_feed_window(args.candidate)
        print(f"due={'true' if is_due(candidate, now) else 'false'}")
        print(f"feed_start={candidate.start:%Y%m%d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

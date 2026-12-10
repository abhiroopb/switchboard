#!/usr/bin/env python3
"""The current time, or a ledger time, in the owner's zone with UTC alongside.

    python3 system/scripts/owner_time.py now                       Mon 2026-11-30 9:56 AM PT (17:56 UTC)
    python3 system/scripts/owner_time.py convert 2026-11-30T17:56:20Z

Why it exists: `TZ=America/Los_Angeles date` in Git Bash on Windows, which has no zone
database, prints UTC with no zone label, and a worker that reads that as local time is
hours off. Workers get the time here instead: the zone name is always printed, and UTC always sits beside it.

The owner's zone is SWITCHBOARD_TZ when set and known, else America/Los_Angeles (AGENTS.md,
"Timezone Rule"), shown as "PT"; any other zone shows its own abbreviation. A Python with
no zone database gets Pacific from built-in US rules instead of UTC.
Standard library only.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python before 3.9
    ZoneInfo = None  # type: ignore[assignment]

DEFAULT_TZ = "America/Los_Angeles"


class PacificFallback(tzinfo):
    """US Pacific time from the rules in force since 2007 (PDT from 2 AM on the second Sunday
    of March to 2 AM on the first Sunday of November), for a Python with no zone database.
    Windows Python has none of its own: it needs the tzdata package, which `python3 -s`, a
    fresh install, or another interpreter may not have, and the owner's time must not
    quietly fall back to UTC there."""
    key = DEFAULT_TZ

    @staticmethod
    def _sunday(year: int, month: int, nth: int) -> datetime:
        first = datetime(year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

    def _dst(self, wall: datetime) -> bool:
        naive = wall.replace(tzinfo=None, fold=0)
        start = self._sunday(wall.year, 3, 2).replace(hour=2)
        end = self._sunday(wall.year, 11, 1).replace(hour=2)
        if not start <= naive < end:
            return False
        # 1:00 to 2:00 AM on the November Sunday happens twice: fold 0 is still PDT, fold 1 is PST.
        return not (naive >= end - timedelta(hours=1) and wall.fold == 1)

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=-7 if dt is not None and self._dst(dt) else -8)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1 if dt is not None and self._dst(dt) else 0)

    def tzname(self, dt: datetime | None) -> str:
        return "PDT" if dt is not None and self._dst(dt) else "PST"

    def fromutc(self, dt: datetime) -> datetime:
        naive = dt.replace(tzinfo=None)
        start = self._sunday(naive.year, 3, 2).replace(hour=10)   # 2 AM PST in UTC
        end = self._sunday(naive.year, 11, 1).replace(hour=9)     # 2 AM PDT in UTC
        local = naive + timedelta(hours=-7 if start <= naive < end else -8)
        second = end <= naive < end + timedelta(hours=1)          # the repeated 1 AM hour, now in PST
        return local.replace(tzinfo=self, fold=1 if second else 0)


def owner_zone() -> Any:
    """SWITCHBOARD_TZ when set and known, else America/Los_Angeles. With no zone database at all,
    Pacific comes from PacificFallback, never a silent UTC."""
    for name in ((os.environ.get("SWITCHBOARD_TZ") or "").strip(), DEFAULT_TZ):
        if name.upper() in ("UTC", "ETC/UTC", "Z"):
            return timezone.utc   # needs no zone database
        if name and ZoneInfo is not None:
            try:
                return ZoneInfo(name)
            except Exception:
                continue
    return PacificFallback()


def zone_label(moment: datetime) -> str:
    """'PT' for Pacific, else the zone's own abbreviation (EST, CET, UTC)."""
    if getattr(moment.tzinfo, "key", "") == DEFAULT_TZ:
        return "PT"
    return moment.tzname() or "UTC"


def parse(text: str) -> datetime | None:
    """An ISO time from a ledger or state file. A time with no zone is read as UTC,
    because every switchboard state file writes UTC."""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _clock(moment: datetime) -> str:
    return moment.strftime("%I:%M %p").lstrip("0")


def label(moment: datetime, weekday: bool = True) -> str:
    """'Mon 2026-11-30 9:56 AM PT (17:56 UTC)': the owner's zone first, named, UTC beside it."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(owner_zone())
    utc = moment.astimezone(timezone.utc)
    day = local.strftime("%a %Y-%m-%d" if weekday else "%Y-%m-%d")
    if local.utcoffset() == utc.utcoffset() and zone_label(local) in ("UTC", "GMT"):
        return f"{day} {utc.strftime('%H:%M')} UTC"
    return f"{day} {_clock(local)} {zone_label(local)} ({utc.strftime('%H:%M')} UTC)"


def label_iso(text: str) -> str | None:
    """label() for an ISO string; None when it does not parse."""
    moment = parse(text)
    return label(moment) if moment else None


def now_label() -> str:
    return label(datetime.now(timezone.utc))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("now", help="the current time in the owner's zone, with UTC")
    conv = sub.add_parser("convert", help="an ISO time (a ledger *_at field) in the owner's zone, with UTC")
    conv.add_argument("time")
    args = parser.parse_args(argv)
    if args.cmd == "now":
        print(now_label())
        return 0
    text = label_iso(args.time)
    if text is None:
        print(f"owner_time: not an ISO time: {args.time!r}", file=sys.stderr)
        return 2
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

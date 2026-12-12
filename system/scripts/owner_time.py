#!/usr/bin/env python3
"""The current time, or a ledger time, in the owner's zone with UTC alongside.

    python3 system/scripts/owner_time.py now                       Mon 2026-11-30 9:56 AM EST (14:56 UTC)
    python3 system/scripts/owner_time.py convert 2026-11-30T17:56:20Z
    python3 system/scripts/owner_time.py local                     the zone in use and why

Why it exists: `TZ=... date` in Git Bash on Windows, which has no zone database, prints UTC with no
zone label, and a worker that reads that as local time is hours off. Workers get the time here instead:
the zone name is always printed, and UTC always sits beside it.

The home zone is SWITCHBOARD_TZ or SWITCHBOARD_HOME_TZ when set and known, else this computer's own zone.
SWITCHBOARD_TZ also pins the zone shown, whatever the phone reports; SWITCHBOARD_HOME_TZ sets only home. While the owner
travels, the zone shown is the one the companion phone app last reported (the app sends the device's
IANA zone name with every request, and inbox_server.py records it with `record_report`), with the home
zone beside it. Only the zone name and the time of the report are kept, never a location. When
SWITCHBOARD_OWNER_ZONE_PRIMARY names part of a device label, that device's report wins; otherwise the
freshest report counts. The file is .state/owner-zone.json (SWITCHBOARD_OWNER_ZONE_FILE overrides it). Test
runs (SWITCHBOARD_TEST_SANDBOX=1, or unittest loaded) read no real report unless SWITCHBOARD_OWNER_ZONE_FILE names
one. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python before 3.9
    ZoneInfo = None  # type: ignore[assignment]

FRESH_HOURS = 24                 # a phone report older than this no longer counts: the home zone again
REWRITE_MINUTES = 10             # an unchanged report is rewritten at most this often (it only refreshes "at")
ZONE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-]{0,30}(?:/[A-Za-z0-9_+\-]{1,30}){0,2}$")
# Zones whose own abbreviation is only an offset ("+08"): the short name people use.
SHORT_NAMES = {
    "Asia/Kuala_Lumpur": "MYT", "Asia/Singapore": "SGT", "Europe/Istanbul": "TRT", "Asia/Dubai": "GST",
    "Asia/Bangkok": "ICT", "Asia/Ho_Chi_Minh": "ICT", "Asia/Manila": "PHT", "Asia/Taipei": "TST",
    "America/Sao_Paulo": "BRT", "America/Argentina/Buenos_Aires": "ART", "Asia/Doha": "AST", "Asia/Qatar": "AST",
}
# Common abbreviations shortened for chat lines (Pacific reads as PT the year round, and so on).
GENERIC_NAMES = {
    "America/Los_Angeles": "PT", "America/Denver": "MT", "America/Phoenix": "MT", "America/Chicago": "CT",
    "America/New_York": "ET",
}


def _zone_named(name: str) -> Any:
    if not name:
        return None
    if name.upper() in ("UTC", "ETC/UTC", "Z"):
        return timezone.utc   # needs no zone database
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            return None
    return None


class LocalZone(tzinfo):
    """This computer's own zone, asked of the operating system for each moment, so daylight saving is right all year
    and no zone database is needed (Windows Python has none of its own)."""

    @staticmethod
    def _at(ts: float) -> time.struct_time:
        return time.localtime(ts)

    def _ts(self, dt: datetime | None) -> float:
        if dt is None:
            return time.time()
        try:
            return time.mktime(dt.replace(tzinfo=None).timetuple()[:8] + (-1,))
        except (OverflowError, ValueError):
            return time.time()

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(seconds=self._at(self._ts(dt)).tm_gmtoff or 0)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1 if self._at(self._ts(dt)).tm_isdst > 0 else 0)

    def tzname(self, dt: datetime | None) -> str:
        return self._at(self._ts(dt)).tm_zone or "local"

    def fromutc(self, dt: datetime) -> datetime:
        ts = dt.replace(tzinfo=timezone.utc).timestamp()
        local = self._at(ts)
        return (dt + timedelta(seconds=local.tm_gmtoff or 0)).replace(tzinfo=self)


def home_zone() -> Any:
    """SWITCHBOARD_TZ or SWITCHBOARD_HOME_TZ when set and known, else this computer's own zone (from the operating system, so
    it needs no zone database)."""
    for var in ("SWITCHBOARD_TZ", "SWITCHBOARD_HOME_TZ"):
        explicit = _zone_named((os.environ.get(var) or "").strip())
        if explicit is not None:
            return explicit
    return LocalZone()


def owner_zone(now: datetime | None = None) -> Any:
    """The zone to show the owner: SWITCHBOARD_TZ when set and known; else the phone's fresh report; else the home zone."""
    if _zone_named((os.environ.get("SWITCHBOARD_TZ") or "").strip()) is not None:
        return home_zone()
    reported = reported_zone(now)
    if reported:
        zone = _zone_named(reported["zone"])
        if zone is not None:
            return zone
    return home_zone()


def zone_label(moment: datetime) -> str:
    """A short name for the zone: PT, ET and the like for the common US zones, else the zone's own abbreviation
    (CET, UTC), or a short name for a zone whose abbreviation is only an offset (MYT), or the city."""
    key = getattr(moment.tzinfo, "key", "")
    if key in GENERIC_NAMES:
        return GENERIC_NAMES[key]
    if key in SHORT_NAMES:
        return SHORT_NAMES[key]
    name = moment.tzname() or "UTC"
    if name[:1] in "+-" and key:
        return key.rsplit("/", 1)[-1].replace("_", " ") + " time"
    if len(name) > 6 and " " in name:   # Windows names the local zone in words ("Pacific Standard Time")
        name = "".join(w[0] for w in name.split() if w[:1].isalpha()).upper()
    if not key:   # this computer's own zone: the common US zones read PT, MT, CT, ET as the named ones do
        offset = moment.utcoffset()
        hours = offset.total_seconds() / 3600 if offset is not None else None
        for short, letter, standard in (("PT", "P", -8), ("MT", "M", -7), ("CT", "C", -6), ("ET", "E", -5)):
            if name in (letter + "ST", letter + "DT") and hours in (standard, standard + 1):
                return short
    return name


# --- where the owner is: the phone's reported zone ----------------------------------------------------------------

def _repo_root() -> Path:
    return _toplevel(os.getcwd())


@lru_cache(maxsize=8)
def _toplevel(cwd: str) -> Path:
    """One git call per working folder per process: the server asks on every new connection."""
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return Path(__file__).resolve().parent.parent.parent


def zone_file() -> Path | None:
    """The report file, or None in a test run with no SWITCHBOARD_OWNER_ZONE_FILE (a trip never changes a test)."""
    forced = (os.environ.get("SWITCHBOARD_OWNER_ZONE_FILE") or "").strip()
    if forced:
        return Path(forced)
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" or "unittest" in sys.modules:
        return None
    return _repo_root() / ".state" / "owner-zone.json"


def valid_zone(name: Any) -> str:
    """The zone name when it is a well-formed IANA name this Python knows, else ""."""
    text = str(name or "").strip()
    if not ZONE_RE.match(text) or ZoneInfo is None or text not in _known_zones():
        return ""   # only a listed zone: a phone-sent name never reaches a file path such as NUL or CON
    try:
        ZoneInfo(text)
    except Exception:
        return ""
    return text


@lru_cache(maxsize=1)
def _known_zones() -> frozenset[str]:
    try:
        from zoneinfo import available_timezones  # noqa: PLC0415
        return frozenset(available_timezones())
    except Exception:
        return frozenset()


def _parse_utc(text: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_reports() -> dict[str, Any]:
    path = zone_file()
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _primary(label: str) -> bool:
    want = (os.environ.get("SWITCHBOARD_OWNER_ZONE_PRIMARY") or "").strip().lower()
    return bool(want) and want in label.lower()


def reported_zone(now: datetime | None = None) -> dict[str, Any] | None:
    """{zone, at, device} of the freshest report under FRESH_HOURS old, the primary device's first; else None."""
    now = now or datetime.now(timezone.utc)
    reports = read_reports().get("devices") or {}
    fresh = []
    for device, row in reports.items() if isinstance(reports, dict) else []:
        if not isinstance(row, dict):
            continue
        at = _parse_utc(row.get("at"))
        zone = valid_zone(row.get("zone"))
        if at is None or not zone or now - at > timedelta(hours=FRESH_HOURS) or at - now > timedelta(minutes=5):
            continue
        fresh.append((not _primary(str(device)), -at.timestamp(), {"zone": zone, "at": _iso(at), "device": str(device)}))
    if not fresh:
        return None
    return sorted(fresh, key=lambda f: (f[0], f[1]))[0][2]


def record_report(zone: Any, device: str, now: datetime | None = None) -> dict[str, Any]:
    """Record one device's zone (inbox_server.py calls this for each paired request). Returns {result: ...}:
    "recorded", "changed", "unchanged" (fresh enough, nothing written), "invalid" or "error". Only the zone name,
    the device label and the time are written, never a location. Never raises."""
    name = valid_zone(zone)
    if not name:
        return {"result": "invalid"}
    path = zone_file()
    if path is None:
        return {"result": "error", "error": "no zone file in a test run"}
    now = now or datetime.now(timezone.utc)
    label = re.sub(r"[^\w .()-]", "", str(device or "device"))[:40] or "device"
    try:
        data = read_reports()
        devices = data.get("devices") if isinstance(data.get("devices"), dict) else {}
        before = reported_zone(now)
        row = devices.get(label) if isinstance(devices.get(label), dict) else {}
        at = _parse_utc(row.get("at"))
        if row.get("zone") == name and at is not None and now - at < timedelta(minutes=REWRITE_MINUTES):
            return {"result": "unchanged", "zone": name}
        devices[label] = {"zone": name, "at": _iso(now)}
        data = {"devices": devices, "changes": [c for c in data.get("changes") or [] if isinstance(c, dict)][-19:]}
        if row.get("zone") and row.get("zone") != name:
            data["changes"].append({"at": _iso(now), "device": label, "from": row.get("zone"), "to": name})
        _write(path, data)
        after = reported_zone(now)
        changed = (before or {}).get("zone") != (after or {}).get("zone")
        return {"result": "changed" if changed else "recorded", "zone": name, "local": (after or {}).get("zone")}
    except Exception as exc:  # noqa: BLE001  a report must never break the server
        return {"result": "error", "error": type(exc).__name__}


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
        for _ in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.05)
        raise PermissionError(str(path))   # record_report then answers "error", never "recorded"
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def local_info(now: datetime | None = None) -> dict[str, Any]:
    """What `local` prints: the zone in use, why, and both clocks."""
    now = now or datetime.now(timezone.utc)
    explicit = (os.environ.get("SWITCHBOARD_TZ") or "").strip()
    reported = None if (explicit and _zone_named(explicit) is not None) else reported_zone(now)
    zone = owner_zone(now)
    source = ("SWITCHBOARD_TZ" if explicit and _zone_named(explicit) is not None
              else f"{reported['device']} report at {label(_parse_utc(reported['at']), now=now)}" if reported
              else f"no phone report in {FRESH_HOURS} hours: this computer's zone")
    return {"zone": getattr(zone, "key", None) or zone_label(now.astimezone(zone)), "source": source,
            "local": label(now, now=now), "away": not same_as_home(zone, now)}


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


def same_as_home(zone: Any, moment: datetime) -> bool:
    """True when `zone` reads the same wall clock as the home zone at `moment`."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(zone).utcoffset() == moment.astimezone(home_zone()).utcoffset()


def label(moment: datetime, weekday: bool = True, now: datetime | None = None) -> str:
    """'Mon 2026-11-30 9:56 AM ET (14:56 UTC)': the owner's zone first, named, UTC beside it. Away from home, the
    home zone sits beside it too: 'Thu 2026-12-10 4:41 PM MYT (3:41 AM ET, 08:41 UTC)', with the home weekday when
    the day differs."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    zone = owner_zone(now)
    local = moment.astimezone(zone)
    utc = moment.astimezone(timezone.utc)
    day = local.strftime("%a %Y-%m-%d" if weekday else "%Y-%m-%d")
    if local.utcoffset() == utc.utcoffset() and zone_label(local) in ("UTC", "GMT"):
        return f"{day} {utc.strftime('%H:%M')} UTC"
    if same_as_home(zone, moment):
        return f"{day} {_clock(local)} {zone_label(local)} ({utc.strftime('%H:%M')} UTC)"
    home = moment.astimezone(home_zone())
    home_day = "" if home.date() == local.date() else home.strftime("%a ")
    return (f"{day} {_clock(local)} {zone_label(local)} "
            f"({home_day}{_clock(home)} {zone_label(home)}, {utc.strftime('%H:%M')} UTC)")


def short(moment: datetime, zone: Any | None = None, with_home: bool = True) -> str:
    """'4:30 PM ET' at home; '3:00 PM MYT (2:00 AM ET Wed)' away: a push or chat line, no date, no UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    zone = zone or owner_zone()
    local = moment.astimezone(zone)
    text = f"{_clock(local)} {zone_label(local)}"
    if with_home and not same_as_home(zone, moment):
        home = moment.astimezone(home_zone())
        text += f" ({_clock(home)} {zone_label(home)}{'' if home.date() == local.date() else ' ' + home.strftime('%a')})"
    return text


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
    sub.add_parser("local", help="the zone in use and why")
    args = parser.parse_args(argv)
    if args.cmd == "now":
        print(now_label())
        return 0
    if args.cmd == "local":
        print(json.dumps(local_info(), indent=2))
        return 0
    text = label_iso(args.time)
    if text is None:
        print(f"owner_time: not an ISO time: {args.time!r}", file=sys.stderr)
        return 2
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""The phone feed: notifications from apps the owner allows, read by Switchboard Remote on the phone (Switchboard 1.7).

Both sides stay lean: the phone sends small batches, and the laptop keeps plain files with hard caps.

POST /api/feed {"items": [...], "health": {...}} arrives through inbox_server's app_body(): the same paired-phone
cookie, Tailscale identity, origin and app checks as every other app write. This module then:

- refuses everything while SWITCHBOARD_PHONE_FEED=off (403);
- caps the body (16 KB, as app_body does), the items per batch (50), each field's length and the rate
  (30 batches an hour per device, 429);
- re-checks the allow list (`allowed_apps()`: SWITCHBOARD_PHONE_FEED_APPS, a comma list of Android package names, or
  Google Home and Nest by default), dropping items from any other app and counting them as refused;
- stores items as JSONL under private_dir()/phone-feed, one file per UTC day, outside Dropbox, and deletes day files
  older than 14 days on every write and on `purge`. Daily counts per app and channel live on in counts.json;
- stores the app's own health numbers in health.jsonl (at most 2000 rows).

Log only: it makes no Inbox cards, no pushes and no CoS messages. Text is untrusted data: stored as
plain text, never rendered, forwarded or logged. inbox.log lines carry counts only.

  python3 system/scripts/phone_feed.py summary [--days N] [--json]   per app and channel per day: posted, opened, swiped, cleared
  python3 system/scripts/phone_feed.py health [--n N] [--json]       the latest health rows from the phone
  python3 system/scripts/phone_feed.py purge                         delete item files older than 14 days

Run the tests: python3 system/scripts/test_phone_feed.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

ALLOWED = frozenset({
    "com.google.android.apps.chromecast.app",   # Google Home
    "com.nest.android",                         # Nest
})
APPS_KEY = "SWITCHBOARD_PHONE_FEED_APPS"   # a comma list of package names replaces ALLOWED
# Apps that open on a date of the owner's choosing ({"com.example.app": date(2027, 1, 1)}). None by default.
LATER: dict[str, date] = {}
# The emulator test pass posts with `cmd notification post`, which posts as the shell. Only a sandboxed test server
# (SWITCHBOARD_TEST_SANDBOX=1, inbox_testbed.py) accepts it; the live server never does.
TEST_ONLY = frozenset({"com.android.shell"})

# app_body() refuses a body over 16 KB before it gets here; this is the same cap, for receive() called directly.
MAX_BODY = 16 * 1024
MAX_ITEMS = 50
MAX_TITLE = 200
MAX_TEXT = 500
MAX_CHANNEL = 100
RATE_N = 30
RATE_WINDOW = 3600.0
KEEP_DAYS = 14
COUNT_DAYS = 400
HEALTH_ROWS = 2000
HEALTH_INTS = ("pss_kb", "cpu_ms", "uptime_ms", "seen", "posted", "kept", "dropped", "batches", "tx_bytes", "rx_bytes",
               "queue")
HEALTH_BOOLS = ("paused", "connected")
REASONS = ("opened", "swiped", "cleared", "other")   # cleared: a swiped group or Clear all
PKG = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$")
KEY = re.compile(r"^[0-9a-f]{16}$")
VERSION = re.compile(r"^[0-9A-Za-z._-]{1,40}$")
DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# A per-chat channel can carry a phone number in any format: the counts, which outlive the items, keep letters only.
CHANNEL_KEEP = re.compile(r"[^A-Za-z_]+")

_lock = threading.Lock()
_rate: dict[str, deque] = {}
_recent: deque = deque(maxlen=64)   # digests of the last batches stored


class Refused(ValueError):
    """Malformed input: the whole batch is refused with 400."""


def folder() -> Path:
    import inbox_server  # noqa: PLC0415  (private_dir honours INBOX_PRIVATE_DIR, which the tests set)
    return inbox_server.private_dir() / "phone-feed"


def _log(line: str) -> None:
    try:
        import inbox  # noqa: PLC0415
        inbox.log(line)
    except Exception:  # noqa: BLE001  a log line never fails a post
        pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def enabled() -> bool:
    return os.environ.get("SWITCHBOARD_PHONE_FEED", "").strip().lower() != "off"


def owner_today() -> date:
    """Today in the owner's zone (the phone's own clock decides the app's switch; this decides the server's)."""
    try:
        import owner_time  # noqa: PLC0415
        return datetime.now(owner_time.owner_zone()).date()
    except Exception:  # noqa: BLE001
        return _now().date()


def allowed_apps() -> frozenset[str]:
    """The apps whose notifications are stored: SWITCHBOARD_PHONE_FEED_APPS when set, else ALLOWED."""
    raw = os.environ.get(APPS_KEY)
    if raw is None or not raw.strip():
        return ALLOWED
    return frozenset(p.strip() for p in raw.split(",") if PKG.match(p.strip()))


def allowed(pkg: str, today: date | None = None) -> bool:
    if pkg in allowed_apps():
        return True
    opens = LATER.get(pkg)
    if opens is not None and (today or owner_today()) >= opens:
        return True
    return pkg in TEST_ONLY and os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1"


def _text(value: Any, cap: int, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise Refused(f"{name} is not text")
    if len(value) > cap:
        raise Refused(f"{name} is too long")
    return CONTROL.sub(" ", value)


def _clean_item(raw: Any, now: datetime) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise Refused("an item is not an object")
    kind = raw.get("kind")
    if kind not in ("posted", "removed"):
        raise Refused("bad kind")
    pkg = raw.get("pkg")
    if not isinstance(pkg, str) or len(pkg) > 100 or not PKG.match(pkg):
        raise Refused("bad app name")
    key = raw.get("key")
    if not isinstance(key, str) or not KEY.match(key):
        raise Refused("bad key")
    at = raw.get("at")
    if isinstance(at, bool) or not isinstance(at, int):
        raise Refused("bad time")
    when = datetime.fromtimestamp(at / 1000, timezone.utc) if 0 < at < 10 ** 14 else None
    if when is None or when < now - timedelta(days=30) or when > now + timedelta(days=1):
        raise Refused("bad time")
    item: dict[str, Any] = {"kind": kind, "pkg": pkg, "key": key,
                            "channel": _text(raw.get("channel"), MAX_CHANNEL, "channel"),
                            "at": when.isoformat(timespec="seconds").replace("+00:00", "Z")}
    if kind == "posted":
        item["title"] = _text(raw.get("title"), MAX_TITLE, "title")
        item["text"] = _text(raw.get("text"), MAX_TEXT, "text")
        update = raw.get("update", False)
        if not isinstance(update, bool):
            raise Refused("bad update flag")
        item["update"] = update
    else:
        reason = raw.get("reason")
        if reason not in REASONS:
            raise Refused("bad removal reason")
        item["reason"] = reason
    return item


def _clean_health(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise Refused("health is not an object")
    out: dict[str, Any] = {}
    for name in HEALTH_INTS:
        value = raw.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2 ** 53:
            out[name] = value
    for name in HEALTH_BOOLS:
        if isinstance(raw.get(name), bool):
            out[name] = raw[name]
    if isinstance(raw.get("version"), str) and VERSION.match(raw["version"]):
        out["version"] = raw["version"]
    return out or None


def _rate_ok(device: str, at: float) -> bool:
    with _lock:
        seen = _rate.setdefault(device or "?", deque())
        while seen and at - seen[0] > RATE_WINDOW:
            seen.popleft()
        if len(seen) >= RATE_N:
            return False
        seen.append(at)
        return True


def _load_counts() -> dict[str, Any]:
    try:
        data = json.loads((folder() / "counts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"days": {}}
    if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
        return {"days": {}}
    return data


def _save_json(path: Path, data: Any) -> None:
    import inbox  # noqa: PLC0415  write_json retries Windows' sharing error while a reader has the file open
    inbox.write_json(path, data)


def _prepare() -> Path:
    target = folder()
    target.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(target, 0o700)
    return target


def purge(today: date | None = None) -> int:
    """Delete item files older than KEEP_DAYS, and counts older than COUNT_DAYS. Returns the files deleted."""
    today = today or _now().date()
    target = folder()
    if not target.is_dir():
        return 0
    cutoff = today - timedelta(days=KEEP_DAYS)
    gone = 0
    for path in target.iterdir():
        match = DAY_FILE.match(path.name)
        if not match:
            continue
        try:
            day = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if day <= cutoff:   # KEEP_DAYS day files in all, today included
            try:
                path.unlink()
                gone += 1
            except OSError:
                pass
    counts = _load_counts()
    old = [d for d in counts["days"] if d < (today - timedelta(days=COUNT_DAYS)).isoformat()]
    if old:
        for d in old:
            counts["days"].pop(d, None)
        _save_json(target / "counts.json", counts)
    return gone


PURGE_S = 3600.0
_purger: dict[str, Any] = {}


def start_purge() -> None:
    """The 14-day limit holds with no phone posting (a lost phone, the feed paused or off): one purge at server start,
    then hourly. A daemon thread that sleeps; it reads only the folder listing."""
    if _purger.get("thread"):
        return

    def loop() -> None:
        while True:
            try:
                with _lock:
                    purge()
            except Exception:  # noqa: BLE001  the next hour tries again
                pass
            time.sleep(PURGE_S)

    _purger["thread"] = threading.Thread(target=loop, name="phone-feed-purge", daemon=True)
    _purger["thread"].start()


def receive(body: dict[str, Any], device: str = "", now: datetime | None = None,
            label: str | None = None) -> tuple[int, dict[str, Any]]:
    """One batch from the phone. Returns (HTTP status, answer). Never raises on bad input.

    `device` names the paired device (its cookie hash when known, for the rate limit) and is never stored whole."""
    now = now or _now()
    label = device if label is None else label
    # Retention runs first, even with the feed off (security review: the off switch also stopped the 14-day purge).
    with _lock:
        purge(now.date())
    if not enabled():
        return 403, {"ok": False, "error": "phone feed off"}
    # Every post counts toward the limit, refused ones too, so a bad batch cannot fill the log.
    if not _rate_ok(device, time.monotonic()):
        _log("phone feed: rate limit reached")
        return 429, {"ok": False, "error": "too many batches"}
    try:
        size = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return 400, {"ok": False, "error": "malformed"}
    if size > MAX_BODY:
        return 413, {"ok": False, "error": "too long"}
    raw_items = body.get("items", [])
    try:
        if not isinstance(raw_items, list):
            raise Refused("items is not a list")
        if len(raw_items) > MAX_ITEMS:
            raise Refused("too many items")
        # One bad item is skipped and counted, never the whole batch (code review: one item from a long time offline
        # dropped 19 good ones, because the phone deletes a batch the laptop refuses).
        items, bad = [], 0
        for raw in raw_items:
            try:
                items.append(_clean_item(raw, now))
            except Refused:
                bad += 1
        health = _clean_health(body.get("health"))
    except Refused as error:
        _log(f"phone feed: refused a batch of {len(raw_items) if isinstance(raw_items, list) else 0} ({error})")
        return 400, {"ok": False, "error": str(error)}
    if not items and health is None:
        return 400, {"ok": False, "error": "no usable items" if bad else "empty"}
    # A batch the phone sends again (its answer was lost) is stored once: the same items, the same digest.
    digest = hashlib.sha1(json.dumps(raw_items, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    if raw_items and digest in _recent:
        return 200, {"ok": True, "stored": 0, "refused": bad, "duplicate": True}
    today = owner_today()
    # An item older than the keep window is dropped, not stored: each day file is named by the item's own date, so
    # nothing stays past KEEP_DAYS (security review: a 29-day-old item filed under today stayed 44 days).
    oldest = (now - timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds").replace("+00:00", "Z")
    kept = [item for item in items if allowed(item["pkg"], today) and item["at"] >= oldest]
    refused = len(items) - len(kept) + bad
    stamp = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    with _lock:
        try:
            target = _prepare()
            if kept:
                by_day: dict[str, list[dict[str, Any]]] = {}
                for item in kept:
                    by_day.setdefault(item["at"][:10], []).append(item)
                counts = _load_counts()
                for item in kept:
                    row = counts["days"].setdefault(item["at"][:10], {}).setdefault(
                        f"{item['pkg']}|{CHANNEL_KEEP.sub('_', item['channel']).strip('_')[:60]}",
                        {"posted": 0, "opened": 0, "swiped": 0, "cleared": 0, "other": 0})
                    if item["kind"] == "posted":
                        if not item["update"]:
                            row["posted"] += 1
                    else:
                        row[item["reason"]] = int(row.get(item["reason"]) or 0) + 1
                # Counts first (a retried replace), then the items: a failure leaves no item without its count.
                _save_json(target / "counts.json", counts)
                for day, rows in by_day.items():
                    with (target / f"{day}.jsonl").open("a", encoding="utf-8") as out:
                        for item in rows:
                            out.write(json.dumps({**item, "received": stamp, "device": label[:40]},
                                                 ensure_ascii=False) + "\n")
            if raw_items:
                _recent.append(digest)
        except OSError as error:
            _log(f"phone feed: could not store a batch ({type(error).__name__})")
            return 503, {"ok": False, "error": "the laptop could not store it now"}
        if health is not None:
            try:
                _append_health(target, {**health, "at": stamp, "device": label[:40], "items": len(kept)})
            except OSError as error:   # secondary: never turns a stored batch into a failure
                _log(f"phone feed: health row not saved ({type(error).__name__})")
    posted = sum(1 for i in kept if i["kind"] == "posted")
    removed = len(kept) - posted
    # Counts only: never a title, a text, an app's channel or a key.
    _log(f"phone feed: {label or 'a device'} stored {posted} posted, {removed} removed, refused {refused}"
         f"{', health' if health is not None else ''}")
    return 200, {"ok": True, "stored": len(kept), "refused": refused}


def _append_health(target: Path, row: dict[str, Any]) -> None:
    path = target / "health.jsonl"
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(row, sort_keys=True) + "\n")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if len(lines) > HEALTH_ROWS:
        tmp = path.with_suffix(f".jsonl.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text("\n".join(lines[-HEALTH_ROWS:]) + "\n", encoding="utf-8")
        for attempt in range(5):   # Windows refuses a replace while a reader has the file open: retry briefly
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    tmp.unlink(missing_ok=True)
                    raise
                time.sleep(0.1)


def summary(days: int = 14, today: date | None = None) -> list[dict[str, Any]]:
    """Per day, app and channel: posted, opened, swiped, cleared, other. Newest day first."""
    today = today or _now().date()
    first = (today - timedelta(days=days - 1)).isoformat()
    rows = []
    for day, apps in sorted(_load_counts()["days"].items(), reverse=True):
        if day < first or not isinstance(apps, dict):
            continue
        for name, counts in sorted(apps.items()):
            pkg, _, channel = name.partition("|")
            rows.append({"day": day, "pkg": pkg, "channel": channel,
                         **{k: int((counts or {}).get(k) or 0) for k in ("posted", "opened", "swiped", "cleared", "other")}})
    return rows


def health(n: int = 20) -> list[dict[str, Any]]:
    try:
        lines = (folder() / "health.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-n:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="verb", required=True)
    s = sub.add_parser("summary")
    s.add_argument("--days", type=int, default=14)
    s.add_argument("--json", action="store_true")
    h = sub.add_parser("health")
    h.add_argument("--n", type=int, default=20)
    h.add_argument("--json", action="store_true")
    sub.add_parser("purge")
    args = parser.parse_args(argv)
    if args.verb == "purge":
        print(f"deleted {purge()} day files older than {KEEP_DAYS} days")
        return 0
    if args.verb == "summary":
        rows = summary(max(1, args.days))
        if args.json:
            print(json.dumps(rows, indent=1))
            return 0
        if not rows:
            print("No phone feed items yet.")
        for r in rows:
            print(f"{r['day']}  {r['pkg']}  {r['channel'] or '-'}  posted {r['posted']}, opened {r['opened']}, "
                  f"swiped {r['swiped']}, cleared {r['cleared']}, other {r['other']}")
        return 0
    rows = health(max(1, args.n))
    if args.json:
        print(json.dumps(rows, indent=1))
        return 0
    if not rows:
        print("No health rows yet.")
    for r in rows:
        print(f"{r.get('at', '?')}  {r.get('device') or '-'}  pss {r.get('pss_kb', '?')} KB, cpu {r.get('cpu_ms', '?')} ms, "
              f"up {r.get('uptime_ms', '?')} ms, posted {r.get('posted', '?')}, kept {r.get('kept', '?')}, "
              f"batches {r.get('batches', '?')}, tx {r.get('tx_bytes', '?')} B, rx {r.get('rx_bytes', '?')} B, "
              f"paused {r.get('paused', '?')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

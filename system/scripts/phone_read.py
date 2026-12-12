#!/usr/bin/env python3
"""Where the owner stopped reading a phone chat, shared by their devices (Switchboard Remote 1.6.0).

Reopening a chat starts at the last message the owner sent or read, under an "unread" line.

The app keeps the newest turn the owner saw on screen (or sent) per chat on the device, and shares it here so the
phone and the tablet agree: GET /api/read?chat=cos answers the stored point, POST /api/read moves it. A point
only ever moves forward in time, so a device that was away cannot pull it back. The file holds turn ids and times,
never message text, and lives in the server's private folder beside the CoS outbox.

Run the tests: python3 system/scripts/test_phone_read.py
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CHAT = re.compile(r"^(?:cos|w:[A-Za-z0-9:._-]{1,80})$")   # "cos", or "w:" and a worker's session ref
TURN_ID = re.compile(r"^[A-Za-z0-9:._-]{1,80}$")
DEVICE = re.compile(r"^[A-Za-z0-9 ._-]{1,40}$")
KEEP = 60                                                 # chats remembered; the oldest updated go first
SKEW = timedelta(minutes=5)                               # a point later than now plus this is refused
AT = re.compile(r"^[0-9T:.+\-Z]{10,40}$")
_lock = threading.Lock()


def path() -> Path:
    import inbox_server  # noqa: PLC0415
    return inbox_server.private_dir() / "phone-read.json"


def _when(value: str) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _load() -> dict[str, Any]:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: dict[str, Any]) -> None:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    tmp.replace(target)


def get(chat: str) -> dict[str, Any] | None:
    """The stored point for a chat, {"chat", "id", "at", "device", "updated"}; {} when none; None for a bad name."""
    if not CHAT.match(chat or ""):
        return None
    with _lock:
        row = _load().get(chat)
    if not isinstance(row, dict):
        return {}
    return {"chat": chat, **{k: str(row.get(k) or "") for k in ("id", "at", "device", "updated")}}


def put(chat: str, turn_id: str, at: str, device: str = "") -> dict[str, Any]:
    """Move a chat's point to this turn when it is not older than the stored one.

    {"ok": True, "state": "moved"|"kept", ...the stored point} or {"ok": False, "state": "refused", "text"}."""
    if not CHAT.match(chat or "") or not TURN_ID.match(turn_id or ""):
        return {"ok": False, "state": "refused", "text": "Bad chat or message id."}
    when = _when(at) if AT.match(at or "") else None
    if when is None:
        return {"ok": False, "state": "refused", "text": "Bad message time."}
    if when > datetime.now(timezone.utc) + SKEW:   # one bad clock must never lock the point (code review)
        return {"ok": False, "state": "refused", "text": "That time is in the future."}
    device = device if DEVICE.match(device or "") else ""
    with _lock:
        data = _load()
        old = data.get(chat) if isinstance(data.get(chat), dict) else None
        old_when = _when(str((old or {}).get("at") or "")) if old else None
        # A tie keeps the stored point: an activity line and its reply share one time (code review).
        if old and old_when is not None and when <= old_when:
            state = "kept"
        elif old and old.get("id") == turn_id:
            state = "kept"
        else:
            # The time goes back exactly as the app sent it: Android 10 to 13 parse only a "Z" time (code review).
            data[chat] = {"id": turn_id, "at": at, "device": device,
                          "updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            if len(data) > KEEP:
                for name in sorted(data, key=lambda k: str((data[k] or {}).get("updated") or ""))[:len(data) - KEEP]:
                    data.pop(name, None)
            _save(data)
            state = "moved"
        row = data.get(chat) or {}
    return {"ok": True, "state": state, "chat": chat,
            **{k: str(row.get(k) or "") for k in ("id", "at", "device", "updated")}}

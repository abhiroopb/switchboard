#!/usr/bin/env python3
"""inbox_echo.py: the owner's Switchboard Inbox sends, shown in the CoS chat and told to CoS.

Sends from the Inbox show in the main CoS thread. Two parts:

1. Timeline. Every answer, pick, dismiss or later sent from the Inbox is recorded here, and the phone's CoS chat shows
   it as the owner's own bubble at its time: "From Inbox · Alpha: Choose a · You answer now", with image thumbnails
   (phone_console.merge_echo).
2. CoS sees them. This morning CoS had to dig the owner's phone answers out of the ledger. Each delivered send also goes to
   the CoS tab as one compact callback line, `[INBOX ANSWER] <workstream> · <item>: <answer>`, with image paths.
   Sends that arrive close together go as one line: a batch waits BATCH_QUIET_S after the last send and never more
   than BATCH_MAX_S after the first. The line goes through the CoS outbox, whose flusher types it with
   lib/cmux-inject-guard.sh, which never types over a turn or a draft; the phone never shows those rows.
   Lines that start with [INBOX ANSWER] are callbacks for CoS, never new asks (AGENTS.md).
   Kill switch for part 2: SWITCHBOARD_INBOX_ECHO=off (environment or local/machines/<MACHINE>.env).

The record lives in the inbox's private folder (%LOCALAPPDATA%\\switchboard\\inbox), next to the CoS outbox: it holds the
owner's own words, which only the paired app and CoS see.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KILL_KEY = "SWITCHBOARD_INBOX_ECHO"
ECHO_FILE = "inbox-echo.json"
KEEP = 200
KEEP_DAYS = 3
BATCH_QUIET_S = 10
BATCH_MAX_S = 30
LINE_MAX = 3800

_lock = threading.Lock()
_pending: list[dict[str, Any]] = []
_thread: dict[str, Any] = {}


def _path() -> Path:
    import inbox_server  # noqa: PLC0415
    return inbox_server.private_dir() / ECHO_FILE


def _iso(moment: datetime | None = None) -> str:
    return (moment or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def enabled() -> bool:
    raw = os.environ.get(KILL_KEY)
    if raw is None:
        try:
            import machine_role  # noqa: PLC0415
            raw = machine_role.value(KILL_KEY)
        except Exception:  # noqa: BLE001
            raw = ""
    return (raw or "on").strip().lower() not in {"off", "0", "false", "no"}


def _rows() -> list[dict[str, Any]]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def record(workstream: str, title: str, answer: str, images: list[str] | None = None,
           paths: list[str] | None = None, tell_cos: bool = True) -> dict[str, Any]:
    """One Inbox send: kept for the timeline and, unless switched off, queued for the CoS callback line.
    `images` are upload ids (thumbnails in the app); `paths` are the "Image from the phone: <path>" lines."""
    row = {"id": uuid.uuid4().hex[:12], "at": _iso(), "workstream": " ".join(str(workstream or "").split())[:80],
           "title": " ".join(str(title or "").split())[:160], "answer": " ".join(str(answer or "").split())[:1200],
           "images": [str(i) for i in images or []][:10]}
    row["text"] = f"From Inbox · {row['workstream']}: {row['title']}\n\n{row['answer']}".strip()
    cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    with _lock:
        rows = [r for r in _rows() if _when(r.get("at")) > cutoff]
        rows.append(row)
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows[-KEEP:], ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        if tell_cos and enabled():
            _pending.append({**row, "paths": list(paths or []), "queued": time.time()})
    return row


def _when(value: Any) -> datetime:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def timeline() -> list[dict[str, Any]]:
    with _lock:
        return _rows()


def callback_line(batch: list[dict[str, Any]]) -> str:
    """`[INBOX ANSWER] Alpha · Police form questions: (a) You answer now` (several joined with the ⏎ marker)."""
    parts = []
    for row in batch:
        piece = f"{row['workstream']} · {row['title']}: {row['answer']}"
        for line in row.get("paths") or []:
            piece += f" ⏎ {line}"
        parts.append(piece)
    return ("[INBOX ANSWER] " + " ⏎ [INBOX ANSWER] ".join(parts))[:LINE_MAX]


def flush_due(now: float | None = None) -> str:
    """Queue the pending batch for CoS when it is due; returns the line queued, or ""."""
    now = now or time.time()
    with _lock:
        if not _pending:
            return ""
        first, last = _pending[0]["queued"], _pending[-1]["queued"]
        if now - last < BATCH_QUIET_S and now - first < BATCH_MAX_S:
            return ""
        # Only the answers that fit in one line go now; the rest wait for the next tick (the line was
        # cut at LINE_MAX but the whole batch was dropped, so answers past the cut never reached CoS).
        batch = [_pending[0]]
        for row in _pending[1:]:
            if len(callback_line(batch + [row])) >= LINE_MAX:
                break
            batch.append(row)
    line = callback_line(batch)
    import phone_console  # noqa: PLC0415
    out = phone_console.queue_for_cos(line, echo=True)
    if out.get("state") != "accepted":
        return ""            # kept: the next tick tries again (a full outbox clears as CoS takes lines)
    with _lock:
        del _pending[:len(batch)]
    return line


def start() -> None:
    if _thread.get("thread"):
        return

    def loop() -> None:
        while True:
            time.sleep(2)
            try:
                flush_due()
            except Exception:  # noqa: BLE001  the next tick tries again
                pass
    thread = threading.Thread(target=loop, name="inbox-echo", daemon=True)
    thread.start()
    _thread["thread"] = thread

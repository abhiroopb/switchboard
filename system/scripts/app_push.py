#!/usr/bin/env python3
"""app_push.py: phone pushes for the Switchboard Remote Android app, over Tailscale, with no third-party push service
(rt-8b37fec7be6f).

cos_phone_push.py still decides when to push (away only, quiet hours 10 PM to 7 AM PT, one push per 10 minutes).
Each push it decides is appended here as one event. inbox_server.py hands new events to the paired phone app on
`GET /api/events` (a held request over Tailscale, paired-phone cookie required), and the app shows each one as a
native Android notification. Nothing leaves the tailnet, but a notification shows on a locked screen, so the text
stays short: the workstream name, with a private workstream shown only as "Private workstream" and people's names
and any word with a digit taken out, and no summary of the ask (the app shows the live inbox once opened).

The event file is .state/phone-push/app-events.jsonl (gitignored), capped at KEEP rows. An event carries no task
id and no reply: a notification only opens the app, and the app shows the live inbox, where every send has its own
confirm screen. So a forged event can at worst show a misleading line; it cannot send anything.

Kill switch: SWITCHBOARD_APP_PUSH=off (environment or local/machines/<MACHINE>.env). SWITCHBOARD_TEST_SANDBOX=1 writes only
under SWITCHBOARD_APP_PUSH_ROOT.

  app_push.py status                 switch, event count, the last few events (kind and time only)
  app_push.py test                   add one test event now (the phone shows it within a minute)
Tests: system/scripts/test_app_push.py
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
KILL_KEY = "SWITCHBOARD_APP_PUSH"
KEEP = 200
ASK_KINDS = {"question", "waiting", "ruling", "blocked", "failed"}
KIND_LABEL = {"question": "question", "waiting": "waiting on you", "ruling": "needs a ruling", "blocked": "blocked",
              "failed": "failed", "done": "finished"}


def repo_root(explicit: str | os.PathLike | None = None) -> Path:
    if explicit:
        return Path(explicit)
    env = os.environ.get("SWITCHBOARD_APP_PUSH_ROOT")
    if env:
        return Path(env)
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return SCRIPTS.parent.parent


def events_path(root: Path) -> Path:
    return root / ".state" / "phone-push" / "app-events.jsonl"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def switch(root: Path) -> str:
    raw = os.environ.get(KILL_KEY)
    if raw is None:
        try:
            sys.path.insert(0, str(root / "system" / "scripts"))
            import machine_role  # noqa: PLC0415
            raw = machine_role.value(KILL_KEY)
        except Exception:
            raw = ""
    return (raw or "on").strip().lower()


def enabled(root: Path) -> bool:
    return switch(root) not in {"off", "0", "false", "no"}


def message_for(kind: str, held: int = 0, workstream: str = "", summary: str = "") -> dict[str, str]:
    """{title, body, priority} for one event. Asks are high priority; a finished task is default."""
    if kind == "test":
        return {"title": "switchboard test push", "body": summary or "The inbox app gets pushes over Tailscale.",
                "priority": "default"}
    if kind == "cos-stuck":   # cos_stuck_watch.py: CoS has sat on a dialog for 10 minutes (rt-7ba64c748b09)
        body = "Answer it at the laptop. Callbacks wait until then."
        if held:
            body += f"\n({int(held)} waiting)"
        return {"title": "CoS is waiting on a prompt", "body": body, "priority": "high"}
    ask = kind in ASK_KINDS
    title = "CoS needs you" if ask else "A task finished"
    head = workstream or "A worker"
    if kind in KIND_LABEL and kind != "done":
        head += f" · {KIND_LABEL[kind]}"
    body = head + (f"\n{summary}" if summary else "")
    if held:
        body += f"\n(plus {int(held)} more)"
    return {"title": title, "body": body, "priority": "high" if ask else "default"}


class Unreadable(Exception):
    """The event file exists but could not be read (the server answers 503, never "nothing new")."""


def _read_rows(path: Path, strict: bool = False) -> list[dict[str, Any]]:
    """Event rows, oldest first. A missing file is no events. An unreadable one is [] for writers and status, and
    raises Unreadable when `strict` (the server), so a read error never looks like an empty feed and makes the
    phone replay old events. A half-written last line is skipped."""
    text = ""
    for attempt in range(5):
        try:
            text = path.read_text(encoding="utf-8")
            break
        except FileNotFoundError:
            return []
        except OSError:
            if attempt == 4:
                if strict:
                    raise Unreadable(str(path)) from None
                return []
            time.sleep(0.05)
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("id"), int):
            rows.append(row)
    return rows


class _FileLock:
    """A lock across processes (cos_phone_push hooks, cos_stuck_watch, the CLI): an O_EXCL lock file next to the
    event file. A lock older than STALE_S is a crashed writer's and is taken over. Raises TimeoutError."""
    STALE_S = 10.0

    def __init__(self, path: Path, wait_s: float = 5.0) -> None:
        self.path = path.with_name(path.name + ".lock")
        self.wait_s = wait_s

    def __enter__(self) -> "_FileLock":
        deadline = time.time() + self.wait_s
        while True:
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > self.STALE_S:
                        self.path.unlink()
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise TimeoutError("app-events lock")
                time.sleep(0.02)

    def __exit__(self, *exc: Any) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass


def _trim(path: Path, rows: list[dict[str, Any]]) -> None:
    """Rewrite the file with the newest KEEP rows. A unique temp file, and a few retries, because Windows refuses
    os.replace while the server has the file open; if it still fails the file just stays longer until next time."""
    fd, tmp = tempfile.mkstemp(prefix="app-events.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows[-KEEP:]))
        for _ in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.05)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def add(kind: str, held: int = 0, root: Path | None = None, workstream: str = "", summary: str = "") -> dict[str, Any]:
    """Append one event. Never raises. Returns {"result": "added"|"off"|"error", "id": ...}.
    Appending (no rewrite) keeps the add working while the server holds the file open to read it."""
    root = repo_root(root)
    if not enabled(root):
        return {"result": "off"}
    try:
        msg = message_for(kind, held, workstream, summary)
        path = events_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _FileLock(path):
            rows = _read_rows(path)
            last = max((r["id"] for r in rows), default=0)
            event_id = max(last + 1, int(time.time() * 1000))
            row = {"id": event_id, "at": now_iso(), "kind": kind, **msg}
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, sort_keys=True) + "\n")
            if len(rows) + 1 > KEEP * 2:
                _trim(path, rows + [row])
        return {"result": "added", "id": event_id}
    except Exception as exc:
        return {"result": "error", "error": type(exc).__name__}


def latest_id(root: Path | None = None) -> int:
    """The newest event id (0 when none). Raises Unreadable when the file cannot be read."""
    return max((r["id"] for r in _read_rows(events_path(repo_root(root)), strict=True)), default=0)


def after(event_id: int, root: Path | None = None, limit: int = 10) -> list[dict[str, Any]]:
    """Events newer than `event_id`, oldest first, at most `limit` (the newest ones when more are waiting).
    Raises Unreadable when the file cannot be read."""
    rows = [r for r in _read_rows(events_path(repo_root(root)), strict=True) if r["id"] > event_id]
    return [{k: r.get(k) for k in ("id", "at", "kind", "title", "body", "priority")} for r in rows[-limit:]]


def _people_names(root: Path) -> list[str]:
    """First and full names from the people/ profiles (people/<first>-<last>.md), longest first."""
    names: set[str] = set()
    for folder in (root / "people", root / "people" / "_archive"):
        try:
            for f in folder.glob("*.md"):
                parts = [p for p in f.stem.split("-") if p and not p.startswith("_")]
                if 2 <= len(parts) <= 4:
                    names.add(" ".join(p.capitalize() for p in parts))
                    names.add(parts[0].capitalize())
        except OSError:
            continue
    return sorted((n for n in names if len(n) > 2), key=len, reverse=True)


def detail(root: Path, task_id: str, name: str, text: str, kind: str) -> tuple[str, str]:
    """(workstream label, summary) for a cos_phone_push lead. A private workstream gives ("Private workstream", ""),
    an unknown one ("A worker", ""). The summary is always "": the ask's text stays in the inbox, off the lock screen."""
    try:
        sys.path.insert(0, str(SCRIPTS))
        import cos_phone_push  # noqa: PLC0415
        import private_workstreams  # noqa: PLC0415
        slug = str(cos_phone_push.ledger_row(root, task_id).get("workstream") or "")
        if not slug.strip():
            return "A worker", ""
        if private_workstreams.is_private_slug(slug, root):
            return "Private workstream", ""
        label = re.sub(r"[^\w &()'-]", "", str(name or ""))
        for person in _people_names(root):
            label = re.sub(rf"\b{re.escape(person)}(?:'s)?\b", "someone", label, flags=re.I)
        label = re.sub(r"\s+", " ", re.sub(r"\S*\d\S*", " ", label)).strip()[:40]
        return label or "A worker", ""
    except Exception:
        return "A worker", ""


def status(root: Path) -> dict[str, Any]:
    rows = _read_rows(events_path(root))
    return {"switch": switch(root), "enabled": enabled(root), "events": len(rows),
            "recent": [{"at": r.get("at"), "kind": r.get("kind")} for r in rows[-5:]]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="switchboard phone pushes for the Inbox app, over Tailscale.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("test")   # fixed text only: no free-text events from the command line
    args = ap.parse_args(argv)
    root = repo_root()
    if args.cmd == "status":
        print(json.dumps(status(root), indent=2))
        return 0
    out = add("test", 0, root)
    print(json.dumps(out))
    return 0 if out.get("result") == "added" else 1

if __name__ == "__main__":
    sys.exit(main())

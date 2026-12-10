#!/usr/bin/env python3
"""dispatch_hold.py: the one switch that holds every new switchboard worker launch.

    python3 system/scripts/dispatch.py hold on --by <name> --reason '<why>' [--tell-running]
    python3 system/scripts/dispatch.py hold off --by <name>
    python3 system/scripts/dispatch.py hold status [--json]
    python3 system/scripts/dispatch.py hold tell --task-id rt-... [--task-id rt-...]

    python3 system/scripts/dispatch_hold.py status [--short] [--json]   (read-only, for status surfaces)

Why (rt-5173ebc3e043): to hold new workers, CoS once hand-edited TEMP lines in
system/config/router.yaml. When the owner later let everything run, CoS reverted the
lines to HEAD. The repair worker running then, whose brief said to keep the TEMP lines,
saw router.yaml at HEAD, took it for the sync client resetting the file, and put the
hold back minutes later. Nothing ran until the next morning. A hold written into config cannot say who set it, when, or why, and any
copy of the file (a worker, Dropbox, a revert) can turn it on or off by accident.

This hold is state, never config: one JSON file, system/state/dispatch-hold.json, which
is gitignored and Dropbox-ignored. dispatch.py reads it before every launch: a fresh
dispatch queues, release_queued() leaves queued rows queued, the background launcher
puts a not-yet-launched row back in the queue, and no ask goes to an open owner tab.
Workers already running keep running. `hold off` lifts it, starts the queue, and sends a notice to
every running worker that was told about the hold (never a same-task steer, which would
count as the owner's answer), so nobody keeps holding after it
lifts. Each change is appended to system/state/logs/dispatch-hold.jsonl.

A row dispatched with --through-hold (router-dispatch.sh --through-hold) launches anyway:
the repair worker a hold exists for, for example a restore after a sync-client reinstall.

An unreadable hold file reads as held (fail closed), with a reason that says so; `hold
off` rewrites it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import owner_time  # noqa: E402
from repo_paths import main_checkout  # noqa: E402  (a worktree's copy reads main's hold, never its own state dir)

FILE_NAME = "dispatch-hold.json"
LOG_NAME = "logs/dispatch-hold.jsonl"
SHORT_REASON = 60   # characters of the reason the sidebar status shows
REPLACE_TRIES, REPLACE_PAUSE = 20, 0.05   # up to about 1 s against a reader holding the file (Windows)


def default_state_dir() -> Path:
    env = os.environ.get("SWITCHBOARD_STATE_DIR") or os.environ.get("STATE_DIR")
    if env:
        return Path(env)
    root = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
    # report-to-cos.sh runs a worktree's copy of the status publisher: it must read main's
    # hold, or it clears the sidebar line on every report (code review, rt-5173ebc3e043).
    return main_checkout(root) / "system" / "state"


def hold_path(state_dir: Path | None = None) -> Path:
    return (state_dir or default_state_dir()) / FILE_NAME


def now_iso(at: datetime | None = None) -> str:
    return (at or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Unreadable(Exception):
    pass


def load(state_dir: Path | None = None) -> dict[str, Any]:
    """The whole hold file ({} when absent). Raises Unreadable on a broken file."""
    path = hold_path(state_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise Unreadable(f"{path.name} could not be read ({error.__class__.__name__})") from error
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as error:
        raise Unreadable(f"{path.name} is not valid JSON") from error
    if not isinstance(data, dict):
        raise Unreadable(f"{path.name} does not hold an object")
    return data


def current(state_dir: Path | None = None) -> dict[str, Any] | None:
    """The hold in force, or None. A broken hold file is a hold (fail closed)."""
    try:
        data = load(state_dir)
    except Unreadable as error:
        return {"by": "unknown", "since": None, "unreadable": True,
                "reason": f"{error}; run dispatch.py hold status, then hold off to clear it"}
    hold = data.get("hold")
    return hold if isinstance(hold, dict) and hold else None


def _write(state_dir: Path | None, data: dict[str, Any]) -> None:
    path = hold_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(data, indent=1, sort_keys=True) + "\n")
        # Windows refuses the replace while any reader has the file open, and every launch
        # path and status surface reads it: retry briefly before giving up.
        for attempt in range(REPLACE_TRIES):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == REPLACE_TRIES - 1:
                    raise
                time.sleep(REPLACE_PAUSE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _log(state_dir: Path | None, event: dict[str, Any]) -> None:
    """Best effort: the history line never stops a hold from changing."""
    path = (state_dir or default_state_dir()) / LOG_NAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(event, sort_keys=True) + "\n")
    except OSError:
        pass


def _clean(text: str) -> str:
    return " ".join(str(text or "").split())


def turn_on(by: str, reason: str, state_dir: Path | None = None, at: datetime | None = None) -> tuple[dict[str, Any], bool]:
    """Set the hold. Returns (hold, created). A hold already on keeps its `since` and
    the workers told about it; a new `by` or reason replaces the old and is logged."""
    by, reason = _clean(by), _clean(reason)
    if not by or not reason:
        raise ValueError("a hold needs --by (who asked for it) and --reason (why)")
    try:
        data = load(state_dir)
    except Unreadable:
        data = {}
    hold = data.get("hold") if isinstance(data.get("hold"), dict) else None
    created = hold is None
    stamp = now_iso(at)
    if created:
        hold = {"by": by, "reason": reason, "since": stamp, "told": []}
    else:
        hold = {**hold, "by": by, "reason": reason, "updated_at": stamp}
    data["hold"] = hold
    _write(state_dir, data)
    _log(state_dir, {"event": "on" if created else "updated", "by": by, "reason": reason, "at": stamp})
    return hold, created


def turn_off(by: str, state_dir: Path | None = None, at: datetime | None = None) -> dict[str, Any] | None:
    """Lift the hold. Returns the lifted hold (with its told list), or None when none was on."""
    by = _clean(by)
    if not by:
        raise ValueError("lifting a hold needs --by (who lifted it)")
    try:
        data = load(state_dir)
    except Unreadable:
        data = {}
        lifted: dict[str, Any] | None = {"by": "unknown", "reason": "unreadable hold file", "since": None, "told": []}
    else:
        lifted = data.get("hold") if isinstance(data.get("hold"), dict) else None
    stamp = now_iso(at)
    if lifted is None:
        return None
    data["hold"] = None
    data["last_lifted"] = {**lifted, "lifted_by": by, "lifted_at": stamp}
    _write(state_dir, data)
    _log(state_dir, {"event": "off", "by": by, "reason": lifted.get("reason"), "since": lifted.get("since"), "at": stamp})
    return data["last_lifted"]


def record_told(task_ids: list[str], state_dir: Path | None = None, at: datetime | None = None) -> list[str]:
    """Remember the running workers told about the hold, so `hold off` steers them.
    Returns the ids now on the list; nothing is recorded when no hold is on."""
    try:
        data = load(state_dir)
    except Unreadable:
        return []
    hold = data.get("hold") if isinstance(data.get("hold"), dict) else None
    if hold is None:
        return []
    told = [t for t in hold.get("told") or [] if isinstance(t, dict) and t.get("task_id")]
    known = {t["task_id"] for t in told}
    stamp = now_iso(at)
    for task_id in task_ids:
        if task_id and task_id not in known:
            told.append({"task_id": task_id, "at": stamp})
            known.add(task_id)
    hold["told"] = told
    data["hold"] = hold
    _write(state_dir, data)
    return [t["task_id"] for t in told]


def when(stamp: str | None) -> str:
    """'Mon Dec 7 9:10 AM PT' in the owner's zone, or 'an unknown time'."""
    moment = owner_time.parse(stamp or "")
    if moment is None:
        return "an unknown time"
    local = moment.astimezone(owner_time.owner_zone())
    return f"{local.strftime('%a %b')} {local.day} {local.strftime('%I:%M %p').lstrip('0')} {owner_time.zone_label(local)}"


def describe(hold: dict[str, Any]) -> str:
    """'held by {{OWNER_FIRST}} since Mon Dec 7 9:10 AM PT: repo restore'."""
    return f"held by {hold.get('by') or 'unknown'} since {when(hold.get('since'))}: {hold.get('reason') or 'no reason given'}"


def short(hold: dict[str, Any]) -> str:
    """The sidebar form: the reason clipped to SHORT_REASON characters."""
    reason = str(hold.get("reason") or "no reason given")
    if len(reason) > SHORT_REASON:
        reason = reason[: SHORT_REASON - 1].rstrip() + "…"
    return f"Workers held by {hold.get('by') or 'unknown'} since {when(hold.get('since'))}: {reason}"


def digest_line(state_dir: Path | None = None) -> str:
    """One CoS digest line while a hold is on, else ''."""
    hold = current(state_dir)
    if hold is None:
        return ""
    return (f"⏸️ New workers are {describe(hold)}. Queued tasks wait; running workers keep going. "
            f"Lift it only on the owner's word: dispatch.py hold off --by <name>.")


def signature(state_dir: Path | None = None) -> str:
    """What a status surface must republish on: the hold's who, since and reason."""
    hold = current(state_dir)
    return "" if hold is None else "|".join(str(hold.get(k) or "") for k in ("by", "since", "reason"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("status", help="print the hold in force (read-only); set it with dispatch.py hold on|off")
    st.add_argument("--short", action="store_true", help="the sidebar form; prints nothing when no hold is on")
    st.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")   # a reason with any character never blanks the status line
    except (AttributeError, ValueError):
        pass
    hold = current()
    if args.json:
        print(json.dumps({"held": hold is not None, "hold": hold, "text": describe(hold) if hold else ""}))
    elif args.short:
        if hold is not None:
            print(short(hold))
    else:
        print(describe(hold) if hold else "no hold: new workers launch as usual")
    return 0


if __name__ == "__main__":
    sys.exit(main())

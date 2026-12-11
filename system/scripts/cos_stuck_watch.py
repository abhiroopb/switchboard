#!/usr/bin/env python3
"""cos_stuck_watch.py: a CoS tab stuck on a dialog, or a worker prompt CoS never got, reaches the owner's phone.

rt-7ba64c748b09: the CoS tab once sat overnight on one permission dialog (the CoS delivery gate asking about CoS's
own restart snapshot). Every callback was refused ("waiting on a dialog"), reports and worker
questions piled up in the cos-outbox, the permission relay skipped the prompt because CoS is an operator tab, and
nothing counted how long CoS had been stuck.

Each command-center tick (command-center-loop.sh run_delivery_sweep) runs `check`:

1. CoS stuck. When the CoS tab's agent state is `blocked` (a dialog is up) for STUCK_AFTER (10 minutes), one
   generic phone alert goes out through the phone app (app_push.py): "CoS is waiting on a prompt". It
   never names the command. One alert per stuck spell; the spell ends when CoS is no longer blocked.
2. Worker prompts left over. permission_relay.py records a worker permission prompt it could not deliver to CoS
   (CoS refused, no CoS tab) and puts it on the phone inbox as an Allow / Deny ask on the task's row. After
   STUCK_AFTER with the prompt still on screen, one generic alert ("<workstream> · waiting on you") goes out. A
   prompt that left the screen (answered in the tab, or by the inbox) is closed and its ask marked answered.

The stuck-CoS alert goes out at once, even in quiet hours; SWITCHBOARD_COS_STUCK_QUIET=on holds it
to the first tick after quiet hours end. Worker-prompt alerts keep quiet hours (cos_phone_push.py, 10 PM to 7 AM PT by
default). The inbox ask is there at once either way, because the inbox is pull only.

  cos_stuck_watch.py check              one tick (prints JSON); add --dry-run to send nothing
  cos_stuck_watch.py status              the stored state

State: .state/cos-stuck-watch.json. Kill switch: SWITCHBOARD_COS_STUCK_WATCH=off (process environment only, so an agent
that edits a machine env file cannot silence the check that watches it). Tests: test_cos_stuck_watch.py.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

STUCK_AFTER = timedelta(minutes=10)
KILL_KEY = "SWITCHBOARD_COS_STUCK_WATCH"
Sender = Callable[..., dict]


def repo_root() -> Path:
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return SCRIPTS.parent.parent


def state_path(root: Path) -> Path:
    return Path(os.environ.get("SWITCHBOARD_COS_STUCK_STATE") or root / ".state" / "cos-stuck-watch.json")


def now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse(raw: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def load(root: Path) -> dict:
    try:
        data = json.loads(state_path(root).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(root: Path, data: dict) -> None:
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-" + str(os.getpid()))
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def cos_agent_state() -> dict:
    """{"ref", "state", "blocked_reason"} for the live CoS tab; state "" when it cannot be read."""
    import owner_tabs
    tab = owner_tabs.cos_tab(owner_tabs.cmux_workspaces(), owner_tabs.agents_by_workspace())
    ref = str(tab.get("ref") or "")
    if not ref:
        return {"ref": "", "state": "", "blocked_reason": ""}
    try:
        proc = subprocess.run(owner_tabs._cmux_argv() + ["agent", "state", ref, "--json"], capture_output=True,
                              text=True, encoding="utf-8", timeout=20, env=dict(os.environ, CMUX_QUIET="1"))
        data = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    return {"ref": ref, "state": str(data.get("state") or ""), "blocked_reason": str(data.get("blocked_reason") or "")}


def outbox_count(root: Path) -> int:
    folder = root / ".state" / "cos-outbox"
    try:
        return sum(1 for p in folder.iterdir() if p.suffix == ".json")
    except OSError:
        return 0


def quiet(root: Path, moment: datetime, cos: bool = False) -> bool:
    """Whether quiet hours hold this alert. The stuck-CoS alert goes out at once, night or day; SWITCHBOARD_COS_STUCK_QUIET=on holds it to the end of quiet hours again. Worker-prompt
    alerts keep quiet hours."""
    if cos and (os.environ.get("SWITCHBOARD_COS_STUCK_QUIET") or "off").strip().lower() not in {"on", "1", "true", "yes"}:
        return False
    try:
        import cos_phone_push
        return bool(cos_phone_push.in_quiet_hours(moment, root))
    except Exception:  # noqa: BLE001  (an unreadable setting never blocks the alert)
        return False


def send_alert(kind: str, root: Path, held: int = 0, workstream: str = "") -> dict:
    """The phone app (app_push.py). Generic text only."""
    try:
        import app_push
        added = app_push.add(kind, held, root, workstream=workstream).get("result") == "added"
        return {"result": "sent" if added else "app-failed"}
    except Exception as exc:  # noqa: BLE001
        return {"result": "app-error:" + type(exc).__name__}


def check_cos(root: Path, data: dict, moment: datetime, cos: dict, sender: Sender, dry_run: bool) -> dict:
    spell = data.get("cos") or {}
    if not cos.get("state"):   # unreadable: unknown, so the spell (and its clock) stays as it was
        return {"status": "unreadable", **({"since": spell.get("since")} if spell else {})}
    if cos.get("state") != "blocked":
        if spell:
            data["cos"] = {}
            return {"status": "clear", "was_blocked_since": spell.get("since"), "alerted": bool(spell.get("alerted_at"))}
        return {"status": "ok"}
    if not spell:
        spell = {"since": iso(moment), "ref": cos.get("ref")}
        data["cos"] = spell
    since = parse(spell.get("since")) or moment
    out = {"status": "blocked", "since": spell["since"], "minutes": int((moment - since).total_seconds() // 60)}
    if spell.get("alerted_at") or moment - since < STUCK_AFTER:
        return out
    if quiet(root, moment, cos=True):
        out["held"] = "quiet hours"
        return out
    result = {"result": "dry-run"} if dry_run else sender("cos-stuck", root, held=outbox_count(root))
    out["alert"] = result.get("result")
    if result.get("result") == "sent" or dry_run:
        spell["alerted_at"] = iso(moment)
    return out


def check_prompts(root: Path, moment: datetime, sender: Sender, dry_run: bool,
                  visible: Callable | None = None) -> list:
    import permission_relay
    on_screen_now = visible or permission_relay.prompt_on_screen
    out = []
    for key, entry in list(permission_relay.undelivered().items()):
        ref = str(entry.get("ref") or "")
        seen = on_screen_now(ref)
        if seen is None:   # unreadable screen: unknown, keep the ask and its clock
            out.append({"key": key, "task_id": entry.get("task_id"), "status": "unknown"})
            continue
        if not seen:
            if not dry_run:
                permission_relay.close_undelivered(key, "the prompt left the screen")
            out.append({"key": key, "task_id": entry.get("task_id"), "status": "closed"})
            continue
        at = parse(entry.get("at")) or moment
        row = {"key": key, "task_id": entry.get("task_id"), "status": "waiting",
               "minutes": int((moment - at).total_seconds() // 60)}
        if entry.get("alerted_at") or moment - at < STUCK_AFTER:
            out.append(row)
            continue
        if quiet(root, moment):
            row["held"] = "quiet hours"
            out.append(row)
            continue
        result = {"result": "dry-run"} if dry_run else sender("waiting", root,
                                                               workstream=str(entry.get("workstream_name") or ""))
        row["alert"] = result.get("result")
        if result.get("result") == "sent" and not dry_run:
            permission_relay.mark_undelivered_alerted(key, iso(moment))
        out.append(row)
    return out


def check(root: Path | None = None, dry_run: bool = False, moment: datetime | None = None,
          cos: dict | None = None, sender: Sender | None = None, visible: Callable | None = None) -> dict:
    if (os.environ.get(KILL_KEY) or "on").strip().lower() in {"off", "0", "false", "no"}:
        return {"status": "off"}
    root = root or repo_root()
    moment = moment or now()
    sender = sender or send_alert
    data = load(root)
    result = {"cos": check_cos(root, data, moment, cos if cos is not None else cos_agent_state(), sender, dry_run)}
    try:
        result["prompts"] = check_prompts(root, moment, sender, dry_run, visible)
    except Exception as exc:  # noqa: BLE001  (the CoS check above still counts)
        result["prompts_error"] = type(exc).__name__ + ": " + str(exc)
    if not dry_run:
        data["checked_at"] = iso(moment)
        save(root, data)
    return result


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--dry-run", action="store_true")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    if args.cmd == "status":
        print(json.dumps(load(repo_root()), indent=2))
        return 0
    print(json.dumps(check(dry_run=args.dry_run)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

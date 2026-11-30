#!/usr/bin/env python3
"""cos_outbox.py: callbacks that could not be typed into CoS wait here, and CoS still sees them.

Why: from about 3:30 PM PT every worker question failed
with "no Claude composer on screen" (Claude Code 2.1.332 had moved the effort label into
the composer rule). ask_cos.py logged each refusal and retried quietly for 30 minutes,
then gave up. CoS never saw the asks, no alert reached the owner, and the owner waited
with nothing on screen. A refusal must never be the end of a question.

The outbox is one JSON file per callback under `.state/cos-outbox/` in the main checkout.
Three paths empty it, whichever comes first:

  1. The CoS prompt hook (switchboard plugin `surface-context.py`) runs on every CoS prompt, the
     owner's own included, and needs no composer: `context_text()` takes every parked
     line and hands it to CoS as context, so the next prompt that reaches CoS carries it.
  2. The sender's short retry (ask_cos.py retry) types it once CoS frees up.
  3. Every command-center tick runs `cos_outbox.py flush`, which types each parked line
     into CoS (the next successful inject delivers it).

A sender claims an entry (rename to `.sending`) before typing it, so the hook never shows
a line that is being typed at the same moment. A claim older than CLAIM_STALE_SECONDS is
released again, so a sender that died never strands a line.

When the outbox takes a worker question, the question's ledger entry is marked delivered
(`delivered_via`), so its retry stops.

Terminal reports: report-to-cos.sh parks a CoS report that
CoS refused (kind `report`, key `report-<task id>`). Once the hook shows it, or a flush
types it and the shim proves it, the ledger row is marked report_delivered, so reap can
close the worker tab. Before, three maintenance tabs stayed open all afternoon until CoS
marked their reports delivered by hand.

Phone push: a new parked entry that is an alert (a worker question, a blocked, failed,
ruling, or done report) is held in cos_phone_push.py (`hold_parked`), so an owner away from
the laptop still gets it on the phone once CoS takes any line.

CLI: cos_outbox.py list | flush
     cos_outbox.py park --key K --kind KIND [--sender S] [--reason R] [--task-id T] [--decode-marks] < line
     cos_outbox.py claim|release|drop --key K [--reason R]
       claim exits 0 (claimed), 1 (nothing parked under K), 2 (another sender holds it)
Env: SWITCHBOARD_COS_OUTBOX_DIR (tests), SWITCHBOARD_TEST_SANDBOX=1 (no desktop notice).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
CLAIM_STALE_SECONDS = 120
CONTEXT_ROOM = 6000          # the hook's context budget for parked lines
LINE_ROOM = 1500             # one parked line past this goes to a file the context names
PUSH_KINDS = {"worker-question", "report", "message"}   # parked kinds the phone push may hold
KEEP_DAYS = 3                # an entry nobody took in three days is stale, not news


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def default_root() -> Path:
    sys.path.insert(0, str(SCRIPTS))
    import owner_tabs
    return Path(owner_tabs.REPO_ROOT)


def outbox_dir(root: Path | None = None) -> Path:
    override = os.environ.get("SWITCHBOARD_COS_OUTBOX_DIR")
    if override:
        return Path(override)
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        # A worktree's .state links to the live one: a test report parked there would reach the
        # real CoS on its next prompt. Tests that mean to park set SWITCHBOARD_COS_OUTBOX_DIR.
        import tempfile
        return Path(tempfile.gettempdir()) / f"switchboard-test-cos-outbox-{os.getpid()}"
    return Path(root or default_root()) / ".state" / "cos-outbox"


def _safe(key: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip("-")[:80]
    return cleaned or hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def _path(key: str, root: Path | None = None) -> Path:
    return outbox_dir(root) / f"{_safe(key)}.json"


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def park(key: str, line: str, *, sender: str, kind: str, reason: str, meta: dict[str, Any] | None = None,
         root: Path | None = None) -> dict[str, Any]:
    """Write (or refresh) one undelivered callback. Returns the entry plus `new`."""
    path = _path(key, root)
    old = _read(path) or _read(path.with_suffix(".sending")) or {}
    entry = {"key": key, "kind": kind, "sender": sender, "line": line, "reason": reason,
             "parked_at": old.get("parked_at") or now_iso(), "last_refusal_at": now_iso(),
             "attempts": int(old.get("attempts") or 0) + 1, "meta": {**(old.get("meta") or {}), **(meta or {})}}
    _write(path, entry)
    out = {**entry, "new": not old, "path": str(path)}
    if not old and kind in PUSH_KINDS:
        out["phone_push"] = hold_phone_push(line, root)
    return out


def hold_phone_push(line: str, root: Path | None = None) -> str:
    """Hold a parked alert for the phone (cos_phone_push.hold_parked). Never fails the park."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and not os.environ.get("SWITCHBOARD_PHONE_PUSH_STATE_DIR"):
        return "sandbox"   # never the live phone-push state from a test
    try:
        sys.path.insert(0, str(SCRIPTS))
        import cos_phone_push
        return str(cos_phone_push.hold_parked(line, Path(root or default_root())).get("status") or "")
    except Exception as error:  # noqa: BLE001
        return f"failed: {type(error).__name__}"


def _release_stale(root: Path | None = None) -> None:
    folder = outbox_dir(root)
    if not folder.is_dir():
        return
    for claim in folder.glob("*.sending"):
        try:
            if time.time() - claim.stat().st_mtime > CLAIM_STALE_SECONDS:
                target = claim.with_suffix(".json")
                if not target.exists():
                    os.replace(claim, target)
        except OSError:
            continue


def entries(root: Path | None = None) -> list[dict[str, Any]]:
    """Parked callbacks, oldest first (claimed ones excluded)."""
    _release_stale(root)
    folder = outbox_dir(root)
    if not folder.is_dir():
        return []
    out = [e for e in (_read(p) for p in folder.glob("*.json")) if e]
    return sorted(out, key=lambda e: str(e.get("parked_at") or ""))


def has(key: str, root: Path | None = None) -> bool:
    path = _path(key, root)
    return path.exists() or path.with_suffix(".sending").exists()


def claim(key: str, root: Path | None = None) -> dict[str, Any] | None:
    """Take one entry for sending; None when the hook or another sender took it first."""
    path = _path(key, root)
    sending = path.with_suffix(".sending")
    try:
        os.replace(path, sending)
    except OSError:
        return None
    try:
        os.utime(sending, None)
    except OSError:
        pass
    return _read(sending)


def release(key: str, reason: str = "", root: Path | None = None) -> None:
    """The send failed: put the entry back for the hook and the next tick."""
    sending = _path(key, root).with_suffix(".sending")
    entry = _read(sending)
    if entry is None:
        return
    entry.update({"attempts": int(entry.get("attempts") or 0) + 1, "last_refusal_at": now_iso(),
                  **({"reason": reason} if reason else {})})
    _write(_path(key, root), entry)
    try:
        sending.unlink()
    except OSError:
        pass


def drop(key: str, root: Path | None = None) -> None:
    for path in (_path(key, root), _path(key, root).with_suffix(".sending")):
        try:
            path.unlink()
        except OSError:
            pass


def settle(entry: dict[str, Any], via: str) -> None:
    """Record where a parked callback finally went. A worker question's ledger entry is
    marked delivered, so its retry loop stops and the CoS Review feed shows it as asked.
    A terminal report's row is marked report_delivered, so reap can close the worker tab."""
    meta = entry.get("meta") or {}
    if entry.get("kind") == "report" and meta.get("task_id"):
        settle_report(str(meta["task_id"]), via)
        return
    if entry.get("kind") != "worker-question" or not meta.get("task_id") or not meta.get("qid"):
        return
    try:
        sys.path.insert(0, str(SCRIPTS))
        import ask_cos
        ask_cos.update_question(str(meta["task_id"]), str(meta["qid"]), delivered=True, delivered_at=now_iso(),
                                delivered_via=via)
        ask_cos.log(f"{meta['task_id']} {meta['qid']} delivered from the CoS outbox via {via}")
    except Exception as error:  # noqa: BLE001  the outbox never fails its caller
        print(f"cos_outbox: settle {entry.get('key')}: {type(error).__name__}: {error}", file=sys.stderr)


def settle_report(task_id: str, via: str) -> None:
    try:
        sys.path.insert(0, str(SCRIPTS))
        import owner_tabs
        ledger = owner_tabs._ledger()
        note = ("shown to CoS from the outbox by the CoS prompt hook" if via == "cos-context"
                else f"typed into CoS from the outbox ({via})")
        # The ledger mutation itself, not command_report_delivered: that prints the row, and the
        # hook's stdout is its JSON reply to Claude Code.
        def mutate(payload: dict[str, Any]) -> None:
            row = ledger.find_task(payload, task_id)
            if row is None or row.get("report_delivered") is True:
                return
            row.update(report_delivered=True, report_delivered_at=ledger.now_iso(), note=note,
                       updated_at=ledger.now_iso())
            row.pop("report_delivery_unknown", None)
        ledger.locked_mutation(mutate)
    except Exception as error:  # noqa: BLE001  the outbox never fails its caller
        print(f"cos_outbox: settle report {task_id}: {type(error).__name__}: {error}", file=sys.stderr)


def report_delivered(task_id: str) -> bool:
    """Is this row's report already settled? A parked report never comes back after that."""
    if not task_id:
        return False
    try:
        sys.path.insert(0, str(SCRIPTS))
        import owner_tabs
        ledger = owner_tabs._ledger()
        row = ledger.find_task(ledger.load_payload(), task_id)
        return bool(row and row.get("report_delivered") is True)
    except Exception:  # noqa: BLE001  unknown: park it (a duplicate beats a lost report)
        return False


def take(root: Path | None = None) -> list[dict[str, Any]]:
    """Claim and remove every parked entry (the hook's path). Each one is settled as delivered."""
    taken: list[dict[str, Any]] = []
    for entry in entries(root):
        key = str(entry.get("key") or "")
        got = claim(key, root) if key else None
        if got is None:
            continue
        drop(key, root)
        if _too_old(got):
            continue
        settle(got, "cos-context")
        taken.append(got)
    return taken


def _too_old(entry: dict[str, Any]) -> bool:
    try:
        at = datetime.fromisoformat(str(entry.get("parked_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    return (datetime.now(timezone.utc) - at).total_seconds() > KEEP_DAYS * 86400


def context_text(root: Path | None = None) -> str:
    """The CoS prompt hook's block for parked callbacks, or "" (nothing parked).
    Claimed lines are removed, so a line reaches CoS once."""
    folder = outbox_dir(root)
    if not folder.is_dir() or not any(folder.glob("*.json")):
        return ""
    taken = take(root)
    if not taken:
        return ""
    reasons = sorted({str(e.get("reason") or "").strip() for e in taken if e.get("reason")})
    head = (f"switchboard CoS outbox: {len(taken)} callback{'' if len(taken) == 1 else 's'} could not be typed into "
            f"CoS earlier" + (f" ({'; '.join(reasons)[:200]})" if reasons else "") +
            ", so they arrive here instead. Handle each one now exactly as if it had arrived as its own message "
            "(present a [WORKER QUESTION] to the owner with its options and default; show a worker report to the "
            "owner as usual, reading any file it names in full), then answer the owner's prompt.")
    lines, used = [], len(head)
    for i, e in enumerate(taken, 1):
        line = f"{i}. {spill(e, root)}"
        if used + len(line) > CONTEXT_ROOM:
            line = line[: max(200, CONTEXT_ROOM - used)] + "…"
        lines.append(line)
        used += len(line) + 1
    return "\n".join([head, *lines])


def spill(entry: dict[str, Any], root: Path | None = None) -> str:
    """The entry's line, or for a long one its start plus the file that holds it all
    (the same `[full message, N characters: <path>]` tail the wmux shim writes)."""
    text = str(entry.get("line") or "").strip()
    try:
        # No 127.0.0.1 bridge link reaches the owner.
        from review_surface import owner_safe_links
        text = owner_safe_links(text)
    except Exception:  # noqa: BLE001 - a scrub failure keeps the line as parked
        pass
    if len(text) <= LINE_ROOM:
        return text
    path = outbox_dir(root) / "full" / f"{_safe(str(entry.get('key') or 'entry'))}.md"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
    except OSError:
        return text[:LINE_ROOM] + "…"
    return f"{text[:LINE_ROOM].rstrip()} … [full message, {len(text)} characters: {path}: read that file for the rest]"


def notify_owner(title: str, body: str, cos_ref: str = "") -> str:
    """A desktop notice (cmux notify, the wmux shim on Windows), so a refusal is never silent."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return "sandbox"
    try:
        sys.path.insert(0, str(SCRIPTS))
        import owner_tabs
        cmd = owner_tabs._cmux_argv() + ["notify", "--title", title, "--body", body]
        if cos_ref:
            cmd += ["--workspace", cos_ref]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
        return "sent" if out.returncode == 0 else f"failed: {(out.stderr or out.stdout).strip()[:120]}"
    except Exception as error:  # noqa: BLE001
        return f"failed: {type(error).__name__}"


def flush(root: Path | None = None) -> dict[str, Any]:
    """Type each parked line into CoS (the command-center tick). Stops at the first refusal."""
    pending = entries(root)
    if not pending:
        return {"status": "empty"}
    sys.path.insert(0, str(SCRIPTS))
    import owner_tabs
    ref = str(owner_tabs.cos_tab(owner_tabs.cmux_workspaces(), owner_tabs.agents_by_workspace(),
                                 owner_tabs.configured_agent()).get("ref") or "")
    if not ref:
        return {"status": "no-cos", "pending": len(pending)}
    sent = 0
    for entry in pending:
        key = str(entry.get("key") or "")
        got = claim(key, root)
        if got is None:
            continue
        if got.get("kind") == "report" and report_delivered(str((got.get("meta") or {}).get("task_id") or "")):
            drop(key, root)   # report-to-cos.sh's waiter delivered it first
            continue
        result = owner_tabs.agent_message(ref, str(got.get("line") or ""), str(got.get("sender") or "switchboard"))
        if not result.get("ok"):
            release(key, str(result.get("reason") or ""), root)
            return {"status": "refused", "sent": sent, "pending": len(pending) - sent, "reason": result.get("reason")}
        drop(key, root)
        # A report counts as delivered only when the line is proven in CoS (wmux types it, so
        # "accepted" can be a truncated line). Unproven, the waiter's `seen` check settles it.
        if got.get("kind") != "report" or result.get("verified"):
            settle(got, "outbox-flush")
        sent += 1
    return {"status": "sent", "sent": sent}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    sub.add_parser("flush")
    pk = sub.add_parser("park", help="park the line on stdin")
    pk.add_argument("--key", required=True)
    pk.add_argument("--kind", required=True)
    pk.add_argument("--sender", default="switchboard")
    pk.add_argument("--reason", default="")
    pk.add_argument("--task-id", default="")
    pk.add_argument("--decode-marks", action="store_true", help='turn " ⏎ " markers into newlines first')
    for name in ("claim", "release", "drop"):
        one = sub.add_parser(name)
        one.add_argument("--key", required=True)
        one.add_argument("--reason", default="")
    args = parser.parse_args(argv)
    if args.command == "list":
        print(json.dumps([{k: e.get(k) for k in ("key", "kind", "parked_at", "attempts", "reason")} for e in entries()]))
        return 0
    if args.command == "park":
        line = sys.stdin.read()
        if args.decode_marks:
            line = re.sub(r" ?⏎ ?", "\n", line)
        line = line.strip()
        if not line:
            print(json.dumps({"parked": False, "reason": "empty line"}))
            return 1
        if args.kind == "report" and report_delivered(args.task_id):
            print(json.dumps({"parked": False, "reason": "report already delivered"}))
            return 0
        got = park(args.key, line, sender=args.sender, kind=args.kind, reason=args.reason,
                   meta={"task_id": args.task_id} if args.task_id else None)
        print(json.dumps({"parked": True, "new": got["new"], "key": got["key"], "phone_push": got.get("phone_push")}))
        return 0
    if args.command == "claim":
        if claim(args.key) is not None:
            print(json.dumps({"claimed": True}))
            return 0
        busy = _path(args.key).with_suffix(".sending").exists()
        print(json.dumps({"claimed": False, "reason": "another sender holds it" if busy else "nothing parked"}))
        return 2 if busy else 1
    if args.command == "release":
        release(args.key, args.reason)
        print(json.dumps({"released": True}))
        return 0
    if args.command == "drop":
        drop(args.key)
        print(json.dumps({"dropped": True}))
        return 0
    print(json.dumps(flush()))
    return 0


if __name__ == "__main__":
    try:
        import no_window
        no_window.install()
    except ImportError:
        pass
    sys.exit(main())

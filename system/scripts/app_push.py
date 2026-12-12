#!/usr/bin/env python3
"""app_push.py: phone pushes for the switchboard Inbox Android app, over Tailscale, with no third-party push service.

Notifications reach the phone through the companion Android app's own inbox, with no third-party push service.

cos_phone_push.py still decides when to push (away only, quiet hours 10 PM to 7 AM, one push per 10 minutes).
Each push it decides is appended here as one event. inbox_server.py hands new events to the paired phone app on
`GET /api/events` (a held request over Tailscale, paired-phone cookie required), and the app shows each one as a
native Android notification. Nothing leaves the tailnet, so the text can name the workstream and a short summary;
it is still scrubbed (push_scrub.py): a private workstream shows
only as "Private workstream", and names, emails, money, paths, links and identifiers are taken out.

The event file is .state/phone-push/app-events.jsonl (gitignored), capped at KEEP rows. An event carries no task
id and no reply: a notification only opens the app, and the app shows the live inbox, where every send has its own
confirm screen. So a forged event can at worst show a misleading line; it cannot send anything.

Kill switch: SWITCHBOARD_APP_PUSH=off (environment or local/machines/<MACHINE>.env). SWITCHBOARD_TEST_SANDBOX=1 writes only
under SWITCHBOARD_APP_PUSH_ROOT. remote-check alerts (the optional remote_access_check.py) ignore the switch.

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
    forced = os.environ.get("SWITCHBOARD_APP_PUSH_NOW") if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" else None
    if forced:   # tests only: an event stamped at the test's clock (test_nudges.py)
        return forced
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


def message_for(kind: str, held: int = 0, workstream: str = "", summary: str = "", generic: bool = False) -> dict[str, str]:
    """{title, body, priority} for one event. Asks are high priority; a finished task is default.

    Descriptive, never a bare "something needs you": an ask is titled "<emoji> <workstream> · <kind>" with the scrubbed one-line summary (and the lean) as the
    body; a finished task is "✅ <workstream>" with the first line of its result. `generic` (a private workstream, or
    text naming money, accounts, identifiers or secrets) gives "<emoji> <workstream> needs you" with no body."""
    if kind == "test":
        return {"title": "switchboard test push", "body": summary or "The inbox app gets pushes over Tailscale.",
                "priority": "default"}
    if kind == "remote-check":
        return {"title": "Remote access check failed", "body": "Open CoS at the laptop or RustDesk to look.",
                "priority": "high"}
    if kind == "cos-stuck":   # cos_stuck_watch.py: CoS has sat on a dialog for 10 minutes
        body = "Answer it at the laptop or over RustDesk. Callbacks wait until then."
        if held:
            body += f"\n({int(held)} waiting)"
        return {"title": "CoS is waiting on a prompt", "body": body, "priority": "high"}
    if kind == "cos-draft":   # phone_console._note_held: a phone message waits behind unsent text
        body = ("The CoS box on the laptop has unsent text, so nothing is typed over it. Send or clear it at the "
                "laptop, or over remote access, and yours goes in after it.")
        if held > 1:
            body += f"\n({int(held)} messages waiting)"
        return {"title": "Your message to CoS is waiting", "body": body, "priority": "high"}
    if kind == "push-broken":   # cos_phone_push.hook_health: CoS callbacks are no longer pushing
        return {"title": "Phone alerts may be missing", "body": summary or "CoS alerts stopped reaching the push "
                "check. Needs you in Switchboard still lists every open ask.", "priority": "high"}
    ask = kind in ASK_KINDS
    who = (workstream or "A worker").strip()
    if ask:
        title = f"{who} needs you" if generic else f"{who} · {KIND_LABEL.get(kind, 'needs you')}"
    else:
        title = f"✅ {who.split(' ', 1)[1] if _leads_with_emoji(who) else who}" + (" finished" if generic else "")
    body = "" if generic else summary
    if ask and body:   # "You answer ..." rather than "the owner answers ..."
        try:
            import inbox_format  # noqa: PLC0415
            body = inbox_format.second_person(body)
        except Exception:  # noqa: BLE001
            pass
    if held:
        body = (body + "\n" if body else "") + f"Plus {int(held)} more."
    return {"title": title[:120], "body": body, "priority": "high" if ask else "default"}


def _leads_with_emoji(label: str) -> bool:
    first = label.split(" ", 1)[0]
    return " " in label and bool(first) and not any(c.isalnum() for c in first)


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
    """A lock across processes (cos_phone_push hooks, the drift check, the CLI): an O_EXCL lock file next to the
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


def add(kind: str, held: int = 0, root: Path | None = None, workstream: str = "", summary: str = "",
        generic: bool = False) -> dict[str, Any]:
    """Append one event. Never raises. Returns {"result": "added"|"off"|"error", "id": ...}.
    Appending (no rewrite) keeps the add working while the server holds the file open to read it."""
    root = repo_root(root)
    if kind not in ("remote-check", "push-broken") and not enabled(root):
        return {"result": "off"}
    try:
        return _append(root, kind, message_for(kind, held, workstream, summary, generic))
    except Exception as exc:
        return {"result": "error", "error": type(exc).__name__}


def add_reminder(title: str, body: str, root: Path | None = None) -> dict[str, Any]:
    """One owner reminder (owner_reminders.py): its own "⏰ <title>" and one line of when, high priority, so a tap
    opens the Inbox tab behind the app lock, where the reminder's card has Done and Snooze. owner_reminders.py
    decides what is safe to say (a sensitive to-do arrives as "⏰ Reminder: a to-do is due"). Never raises."""
    root = repo_root(root)
    if not enabled(root):
        return {"result": "off"}
    try:
        msg = {"title": " ".join(str(title).split())[:120] or "⏰ Reminder", "body": " ".join(str(body).split())[:400],
               "priority": "high"}
        return _append(root, "reminder", msg)
    except Exception as exc:
        return {"result": "error", "error": type(exc).__name__}


def add_cos_dialog(question: str, options: list[str], root: Path | None = None) -> dict[str, Any]:
    """A dialog holds the CoS pane (cos_dialog.py). The question and its options, high priority, at
    once (CoS can do nothing until it is answered). A tap opens the app; the CoS tab and the Inbox carry the buttons.
    Never raises."""
    root = repo_root(root)
    if not enabled(root):
        return {"result": "off"}
    try:
        choices = " · ".join(" ".join(str(o).split())[:40] for o in options[:4])
        msg = {"title": "CoS is waiting on a choice",
               "body": (" ".join(str(question).split())[:240] + ("\n" + choices if choices else ""))[:400],
               "priority": "high"}
        return _append(root, "cos-dialog", msg)
    except Exception as exc:
        return {"result": "error", "error": type(exc).__name__}


def add_nudge(title: str, body: str, priority: str = "high", root: Path | None = None) -> dict[str, Any]:
    """One proactive nudge (nudges.py). nudges.py has already made the text safe (a sensitive nudge
    arrives as "💡 A nudge is waiting"). A tap opens the Inbox, where the nudge's card has its answers. Never raises."""
    root = repo_root(root)
    if not enabled(root):
        return {"result": "off"}
    try:
        msg = {"title": " ".join(str(title).split())[:120] or "💡 Nudge", "body": " ".join(str(body).split())[:400],
               "priority": "high" if priority == "high" else "default"}
        return _append(root, "nudge", msg)
    except Exception as exc:
        return {"result": "error", "error": type(exc).__name__}


def _sandbox_live(root: Path) -> bool:
    """A test run (SWITCHBOARD_TEST_SANDBOX=1) that names no push root of its own would write the live push file: a
    worktree's .state links to main's, so test runs from other workers could send real pushes to the owner's phone."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") != "1" or os.environ.get("SWITCHBOARD_APP_PUSH_ROOT"):
        return False
    try:
        return Path(root).resolve() == repo_root(None).resolve()
    except OSError:
        return True


def _append(root: Path, kind: str, msg: dict[str, str]) -> dict[str, Any]:
    if _sandbox_live(root):
        return {"result": "sandbox"}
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


def latest_id(root: Path | None = None) -> int:
    """The newest event id (0 when none). Raises Unreadable when the file cannot be read."""
    return max((r["id"] for r in _read_rows(events_path(repo_root(root)), strict=True)), default=0)


def after(event_id: int, root: Path | None = None, limit: int = 10) -> list[dict[str, Any]]:
    """Events newer than `event_id`, oldest first, at most `limit` (the newest ones when more are waiting).
    Raises Unreadable when the file cannot be read."""
    rows = [r for r in _read_rows(events_path(repo_root(root)), strict=True) if r["id"] > event_id]
    keep = [{k: r.get(k) for k in ("id", "at", "kind", "title", "body", "priority")} for r in rows[-limit:]]
    skipped = rows[:-limit] if len(rows) > limit else []
    if skipped:
        # After a flight or a long outage: the older events never notify one by one, so one line
        # says how many there were, and how many needed the owner, instead of dropping them without a word.
        asks = sum(1 for r in skipped if r.get("priority") == "high")
        keep = keep[1:]
        missed = len(skipped) + 1
        asks += 1 if rows[-limit].get("priority") == "high" else 0
        keep.insert(0, {"id": rows[-limit]["id"], "at": rows[-limit].get("at"), "kind": "summary",
                        "title": f"{missed} more while you were away",
                        "body": (f"{asks} of them needed you. " if asks else "") + "Open Switchboard to see them.",
                        "priority": "high" if asks else "default"})
    return keep


# Text that names money, accounts, identifiers or secrets: the notification stays generic, with no body at all
# (the scrubber would only blank the numbers and leave the topic).
SENSITIVE_RE = re.compile(
    r"[$£€₹¥]|\b(?:usd|eur|gbp|inr)\b|\b\d[\d,.]*\s*(?:k|m|bn|dollars?|bucks)\b|"
    r"\b(?:balance|balances|bank|banking|brokerage|account(?:s| number)?|routing|iban|swift|card|credit|debit|"
    r"loan|mortgage|payment|payroll|salary|invoice|tax(?:es)?|ssn|social security|passport|licen[cs]e|vin|"
    r"password|passcode|passphrase|pin|otp|2fa|token|api key|secret|credential|private key|seed phrase)\b", re.I)


def describe(root: Path, task_id: str, name: str, text: str, kind: str) -> tuple[str, str, bool]:
    """("<emoji> <workstream>", body, generic) for a cos_phone_push lead. The body is the scrubbed first
    sentence (a finished task: the first line of its result) plus the lean when the inbox has one. Generic, with no
    body, for a private workstream, an unknown task, or text that names money, accounts, identifiers or secrets.
    Never raises: anything unexpected is generic."""
    try:
        sys.path.insert(0, str(SCRIPTS))
        import cos_phone_push  # noqa: PLC0415
        import push_scrub  # noqa: PLC0415
        import owner_tabs  # noqa: PLC0415
        slug = str(cos_phone_push.ledger_row(root, task_id).get("workstream") or "")
        if not slug:
            return "A worker", "", True
        emoji = owner_tabs.owner_title(slug, root).split(" ", 1)[0] or "📁"
        first = str(text or "").strip().splitlines()[0] if str(text or "").strip() else ""
        label, summary = push_scrub.detail_for(root, slug, name, "" if kind == "waiting" else first)
        import private_workstreams  # noqa: PLC0415
        private = private_workstreams.is_private_slug(slug, root)
        if label == "A worker":
            return f"{emoji} A worker", "", True
        if private:
            clean = push_scrub._drop_names(re.sub(r"[^\w &()'-]", "", str(name or "")), root).strip()[:40]
            return f"{emoji} {clean or 'Private workstream'}", "", True
        if SENSITIVE_RE.search(str(text or "")):
            return f"{emoji} {label}", "", True
        letter, lean = _lean(root, task_id, kind)
        if lean and not SENSITIVE_RE.search(lean):
            # An option label opens with a capitalized verb, which the scrubber would drop as a possible name; the
            # profile names are still taken out.
            lean = push_scrub.scrub_summary(lean[:1].lower() + lean[1:], root, limit=60)
            lean = lean[:1].upper() + lean[1:]
            if lean:
                summary = (summary + "\n" if summary else "") + f"Lean: {letter} · {lean}"
        return f"{emoji} {label}", summary.strip(), False
    except Exception:
        return "A worker", "", True


def _lean(root: Path, task_id: str, kind: str) -> tuple[str, str]:
    """(letter, label) of the lean option on this task's live inbox ask, or ("", "")."""
    if kind not in ASK_KINDS or not task_id:
        return "", ""
    try:
        import inbox  # noqa: PLC0415
        for item in inbox.collect().get("items", []):
            if item.get("task_id") == task_id:
                lean = next((o for o in item.get("options") or [] if o.get("lean")), None)
                return (str(lean["letter"]), str(lean["label"])) if lean else ("", "")
    except Exception:
        return "", ""
    return "", ""


def detail(root: Path, task_id: str, name: str, text: str, kind: str) -> tuple[str, str]:
    """(workstream label, scrubbed summary): the older two-part form of describe()."""
    label, summary, _generic = describe(root, task_id, name, text, kind)
    return label, summary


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

#!/usr/bin/env python3
"""owner_reminders.py: reminders for the owner's dated to-dos, as Switchboard pushes with Done and Snooze.

A simple reminder system for the owner's dated to-dos: on the day, a few hours before (or, for an all-day item, the
day before), a reminder goes to the phone app, in the time zone the owner is in.

Which to-dos: open ones in system/state/todo.json with a `due` date and `remind: true` (todo_cli.py add ... --remind,
or todo_cli.py remind --id <id>). A `due_time` ("16:30") makes the item timed; its `due_tz` (an IANA zone, set to the
owner's zone when the time was given) fixes the real instant, so a timed item keeps its moment wherever the owner is.

When, in the owner's current zone (owner_time.owner_zone: the phone's report, else the home zone):

* timed: about 3 hours before (BEFORE_HOURS), and at the time;
* all-day: 6 PM the evening before, and 9 AM on the day;
* snoozed: at the time the owner picked (an hour later, or 9 AM tomorrow).

Quiet hours (cos_phone_push's window, 10 PM to 7 AM, read in the owner's zone) hold a reminder until they end, except
an at-time reminder (or a snooze) of a P0 or P1. Only the newest due reminder of a to-do goes out; earlier ones it
covers are recorded as superseded. A reminder more than LATE_HOURS late (the laptop slept), a "before" reminder once
the time has come, and anything after the to-do's day is over are recorded as missed, never sent late.

Delivery: app_push.add_reminder, the same Tailscale event feed the inbox notifications use. Title "⏰ <to-do title>",
one line of when, in the owner's zone with the home zone beside it when they differ. A to-do in a private workstream, tagged
sensitive or private, or whose text names money, accounts, identifiers or secrets (app_push.SENSITIVE_RE) is pushed
as "⏰ Reminder: a to-do is due" with no title. A tap opens the app behind its lock, on the Inbox tab, where the
reminder is a card (inbox.py collects `inbox_items`) with Done, Snooze 1 hour and Snooze until tomorrow; each answer
comes back through inbox.deliver to `act`, which closes the to-do with todo_cli.py or records the snooze. Nothing is
ever sent twice: every reminder is keyed (to-do, due, time, kind) in the sent ledger, .state/owner-reminders.json.

Commands::

    python3 system/scripts/owner_reminders.py tick [--dry-run]   # the command-center tick runs this every 10 minutes
    python3 system/scripts/owner_reminders.py plan [--days 14]   # what will fire when, in the owner's zone
    python3 system/scripts/owner_reminders.py status             # switch, zone, sent count, cards
    python3 system/scripts/owner_reminders.py test               # one "⏰ Test reminder" push now

Kill switch: SWITCHBOARD_OWNER_REMINDERS=off (environment or local/machines/<MACHINE>.env). SWITCHBOARD_APP_PUSH=off also stops
the pushes. Test seams: SWITCHBOARD_OWNER_REMINDERS_TODO (the to-do file), SWITCHBOARD_OWNER_REMINDERS_STATE (the ledger),
SWITCHBOARD_OWNER_REMINDERS_NOW (an ISO time), SWITCHBOARD_APP_PUSH_ROOT, SWITCHBOARD_OWNER_ZONE_FILE.
Tests: system/scripts/test_owner_reminders.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import owner_time  # noqa: E402

KILL_KEY = "SWITCHBOARD_OWNER_REMINDERS"
BEFORE_HOURS = 3           # a timed to-do: this long before, then at the time
EVENING_HOUR = 18          # an all-day to-do: 6 PM the evening before
MORNING_HOUR = 9           # ... and 9 AM on the day (also where "Snooze until tomorrow" lands)
LATE_HOURS = 6             # a reminder this late (the laptop slept through it) is missed, never sent
CARD_AFTER_HOURS = 3       # a timed to-do's card stays this long after its time
SNOOZE_CARD_HOURS = 12     # a snoozed reminder's card stays this long after it fired
KEEP_DAYS = 60             # ledger rows older than this are dropped
OPEN_STATUSES_NOT = {"done", "dropped", "cancelled", "canceled", "completed"}
URGENT = {"P0", "P1"}
GENERIC_TITLE = "Reminder: a to-do is due"
REPLIES = {"done": "done", "snooze-1h": "snooze 1 hour", "snooze-tomorrow": "snooze until tomorrow"}
_lock = threading.Lock()


# --- clock, paths, switch -------------------------------------------------------------------------------------------

def now_utc() -> datetime:
    forced = os.environ.get("SWITCHBOARD_OWNER_REMINDERS_NOW")
    if forced:
        moment = owner_time.parse(forced)
        if moment:
            return moment
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def repo_root() -> Path:
    import owner_tabs  # noqa: PLC0415
    return Path(owner_tabs.REPO_ROOT)


def todo_file() -> Path:
    forced = os.environ.get("SWITCHBOARD_OWNER_REMINDERS_TODO")
    if forced:
        return Path(forced)
    import owner_action_capture  # noqa: PLC0415  main's list, never a worktree's hard-linked copy
    return owner_action_capture.todo_path()


def state_file() -> Path:
    forced = os.environ.get("SWITCHBOARD_OWNER_REMINDERS_STATE")
    if forced:
        return Path(forced)
    return repo_root() / ".state" / "owner-reminders.json"


def switch() -> str:
    raw = os.environ.get(KILL_KEY)
    if raw is None:
        try:
            import machine_role  # noqa: PLC0415
            raw = machine_role.value(KILL_KEY)
        except Exception:
            raw = ""
    return (raw or "on").strip().lower()


def enabled() -> bool:
    """On unless the switch says off. A test run (SWITCHBOARD_TEST_SANDBOX=1) is off unless it names its own ledger, so a
    test never reads the owner's list or pushes to the owner's phone."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and not os.environ.get("SWITCHBOARD_OWNER_REMINDERS_STATE"):
        return False
    return switch() not in {"off", "0", "false", "no"}


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False, sort_keys=True)
            f.write("\n")
        for _ in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:   # Windows: a reader has it open for a moment
                time.sleep(0.05)
        raise PermissionError(str(path))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


class _StateLock:
    """The ledger is written by two processes (the sweep's tick and the inbox server's Done or Snooze), so every
    load-change-save holds this thread lock and a lock file beside the state file."""

    def __enter__(self) -> "_StateLock":
        _lock.acquire()
        try:
            import app_push  # noqa: PLC0415
            self._file = app_push._FileLock(state_file(), wait_s=15.0)
            self._file.__enter__()
        except BaseException:
            _lock.release()
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            self._file.__exit__(*exc)
        finally:
            _lock.release()


def load_state() -> dict[str, Any]:
    data = load_json(state_file(), {})
    if not isinstance(data, dict):
        data = {}
    for key in ("sent", "snoozes", "acted"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    return data


def save_state(state: dict[str, Any], now: datetime) -> None:
    cutoff = now - timedelta(days=KEEP_DAYS)
    state["sent"] = {k: v for k, v in state["sent"].items()
                     if isinstance(v, dict) and (owner_time.parse(v.get("at") or "") or now) > cutoff}
    for todo_id in list(state["snoozes"]):
        rows = [s for s in state["snoozes"][todo_id] if isinstance(s, dict)
                and (owner_time.parse(s.get("until") or "") or now) > cutoff]
        if rows:
            state["snoozes"][todo_id] = rows[-10:]
        else:
            state["snoozes"].pop(todo_id)
    state["acted"] = {k: v for k, v in state["acted"].items() if (owner_time.parse(str(v)) or now) > cutoff}
    write_json(state_file(), state)


def log(line: str) -> None:
    if os.environ.get("SWITCHBOARD_OWNER_REMINDERS_STATE"):
        return   # tests: no log in the real state folder
    path = repo_root() / "system" / "state" / "logs" / "owner-reminders.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{iso(now_utc())} {line}\n")
    except OSError:
        pass


# --- the to-dos ------------------------------------------------------------------------------------------------------

def todo_items() -> list[dict[str, Any]]:
    data = load_json(todo_file(), {})
    items = data.get("items") if isinstance(data, dict) else data
    return [i for i in items or [] if isinstance(i, dict) and i.get("id")]


def is_open(item: dict[str, Any]) -> bool:
    return str(item.get("status") or "open").strip().lower() not in OPEN_STATUSES_NOT


def due_date(item: dict[str, Any]) -> date | None:
    try:
        return date.fromisoformat(str(item.get("due") or "")[:10])
    except ValueError:
        return None


def due_clock(item: dict[str, Any]) -> dtime | None:
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(item.get("due_time") or ""))
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        return None
    return dtime(int(match.group(1)), int(match.group(2)))


def wants_reminder(item: dict[str, Any]) -> bool:
    return item.get("remind") is True and is_open(item) and due_date(item) is not None \
        and not item.get("is_duplicate") and not nudge_owned(item)


def nudge_owned(item: dict[str, Any]) -> bool:
    """True while nudges.py is live and owns this to-do (one linked from the trip itinerary): one owner per subject,
    so the owner never hears about one thing twice. Off or in shadow, the reminders keep it."""
    try:
        import nudges  # noqa: PLC0415
        return nudges.owns(item)
    except Exception:
        return False


def priority(item: dict[str, Any]) -> str:
    return str(item.get("priority") or "").upper()


# A to-do title is the owner's own words (CoS already writes a generic one for a sensitive item, like "Call
# the office"), so the check is narrower than app_push.SENSITIVE_RE for worker text: "Arrival Card" or "Pay the hotel" stay
# readable, while money amounts, balances, account and identity numbers, and secrets go generic.
SENSITIVE_TODO_RE = re.compile(
    r"[$£€₹¥]\s*\d|\b\d[\d,.]*\s*(?:k|m|bn|dollars?|usd|eur|gbp|inr)\b|"
    r"\b(?:balance|balances|account number|routing number|iban|swift|ssn|social security|passport number|"
    r"password|passcode|passphrase|otp|2fa code|api key|secret|credential|private key|seed phrase|token|"
    r"accounts?|bank|banking|brokerage|credit card|debit card|loan|mortgage|salary|payroll|tax return|"
    r"amex|american express|capital one|citi|citibank|chase|wells fargo|schwab|fidelity|vanguard|robinhood|"
    r"venmo|paypal|zelle)\b", re.I)


def sensitive(item: dict[str, Any]) -> bool:
    """Push the generic line only when the title cannot be checked (the identifier list exists but is unreadable).
    Everything is visible on the owner's own paired phone: private
    workstreams, sensitive tags and topic words (a bank, a mortgage) push their real title; secret values are masked
    in push_title (phone_console.phone_text, then amounts, links, emails and long numbers)."""
    try:
        import phone_console  # noqa: PLC0415
        title = str(item.get("title") or "")
        if os.environ.get("SWITCHBOARD_OWNER_REMINDERS_TODO"):   # tests have no identifier list of their own
            return False
        return phone_console.phone_text(title) == phone_console.WITHHELD_TEXT
    except Exception:
        return True


EMAIL_RE = re.compile(r"\S+@\S+\.\w+")
URL_RE = re.compile(r"https?://\S+|\b\w[\w.-]*\.(?:com|org|net|dev|io)/\S*")
LONG_NUMBER_RE = re.compile(r"\b\d{6,}\b")
AMOUNT_RE = re.compile(r"[$£€₹¥]\s*\d[\d,.]*(?:\s*(?:k|m|bn)\b)?", re.I)   # a figure, never the topic


def push_title(item: dict[str, Any]) -> str:
    """'⏰ <title>' with emails, links and long numbers taken out; the generic line for a sensitive to-do."""
    if sensitive(item):
        return f"⏰ {GENERIC_TITLE}"
    title = " ".join(str(item.get("title") or "").split())
    if not os.environ.get("SWITCHBOARD_OWNER_REMINDERS_TODO"):
        import phone_console  # noqa: PLC0415
        title = phone_console.phone_text(title)
    title = AMOUNT_RE.sub("…", title)
    title = LONG_NUMBER_RE.sub("…", URL_RE.sub("…", EMAIL_RE.sub("…", title)))
    return f"⏰ {title or GENERIC_TITLE}"[:120]


# --- when ------------------------------------------------------------------------------------------------------------

@dataclass
class Slot:
    key: str          # the sent-ledger key: never sent twice
    kind: str         # before | at | evening | morning | snooze
    fire_at: datetime
    exempt: bool      # may sound in quiet hours


def zone_of(item: dict[str, Any], current: Any) -> Any:
    name = owner_time.valid_zone(item.get("due_tz"))
    return owner_time._zone_named(name) if name else current


def instant(item: dict[str, Any], current: Any) -> datetime | None:
    """The real moment of a timed to-do (its due_tz, else the owner's current zone); None for all-day."""
    day, clock = due_date(item), due_clock(item)
    if day is None or clock is None:
        return None
    return datetime.combine(day, clock, tzinfo=zone_of(item, current)).astimezone(timezone.utc)


def day_end(item: dict[str, Any], current: Any) -> datetime:
    """After this nothing fires and the card goes: a timed to-do's time plus CARD_AFTER_HOURS, else the end of its
    day in the owner's current zone."""
    moment = instant(item, current)
    if moment is not None:
        return moment + timedelta(hours=CARD_AFTER_HOURS)
    day = due_date(item) or date.min
    return datetime.combine(day + timedelta(days=1), dtime(0, 0), tzinfo=current).astimezone(timezone.utc)


def base_key(item: dict[str, Any]) -> str:
    return f"{item['id']}|{item.get('due') or ''}|{item.get('due_time') or ''}|{owner_time.valid_zone(item.get('due_tz'))}"


def slots(item: dict[str, Any], current: Any, state: dict[str, Any]) -> list[Slot]:
    urgent = priority(item) in URGENT
    out: list[Slot] = []
    moment = instant(item, current)
    day = due_date(item)
    if moment is not None:
        out.append(Slot(f"{base_key(item)}|before", "before", moment - timedelta(hours=BEFORE_HOURS), False))
        out.append(Slot(f"{base_key(item)}|at", "at", moment, urgent))
    elif day is not None:
        out.append(Slot(f"{base_key(item)}|evening", "evening",
                        datetime.combine(day - timedelta(days=1), dtime(EVENING_HOUR), tzinfo=current).astimezone(timezone.utc), False))
        out.append(Slot(f"{base_key(item)}|morning", "morning",
                        datetime.combine(day, dtime(MORNING_HOUR), tzinfo=current).astimezone(timezone.utc), False))
    for snooze in state["snoozes"].get(str(item["id"]), []):
        until = owner_time.parse(snooze.get("until") or "")
        if until:
            out.append(Slot(f"{item['id']}|snooze|{iso(until)}", "snooze", until, urgent))
    return out


def quiet_window() -> tuple[int, int] | None:
    try:
        import cos_phone_push  # noqa: PLC0415
        return cos_phone_push.quiet_window(repo_root())
    except Exception:
        return 22, 7


def in_quiet(moment: datetime, current: Any) -> bool:
    window = quiet_window()
    if not window or window[0] == window[1]:
        return False
    start, end = window
    hour = moment.astimezone(current).hour
    return start <= hour < end if start < end else (hour >= start or hour < end)


def last_quiet_end(now: datetime, current: Any) -> datetime | None:
    """When the most recent quiet hours ended, at or before now (None with no quiet hours)."""
    window = quiet_window()
    if not window or window[0] == window[1]:
        return None
    local = now.astimezone(current)
    end = local.replace(hour=window[1], minute=0, second=0, microsecond=0)
    if end > local:
        end -= timedelta(days=1)
    return end.astimezone(timezone.utc)


def effective_at(slot: Slot, current: Any) -> datetime:
    """When the slot may sound: at once, or (quiet hours, not exempt) when quiet hours end."""
    if slot.exempt or not in_quiet(slot.fire_at, current):
        return slot.fire_at
    window = quiet_window() or (22, 7)
    local = slot.fire_at.astimezone(current)
    end = local.replace(hour=window[1], minute=0, second=0, microsecond=0)
    if end <= local:
        end += timedelta(days=1)
    return end.astimezone(timezone.utc)


# --- what the push says ----------------------------------------------------------------------------------------------

def _day_words(day: date, today: date) -> str:
    if day == today:
        return "today"
    if day == today + timedelta(days=1):
        return "tomorrow"
    return f"{day.strftime('%a')} {day.strftime('%b')} {day.day}"


def when_line(item: dict[str, Any], slot: Slot, now: datetime, current: Any) -> str:
    """One line: when it is due, in the owner's zone, with the home zone beside it when they differ."""
    moment = instant(item, current)
    today = now.astimezone(current).date()
    if moment is not None:
        local_day = moment.astimezone(current).date()
        at = owner_time.short(moment, current)
        if slot.kind == "at" or moment <= now:
            return f"Due now: {at}"
        seconds = (moment - now).total_seconds()
        if seconds < 3000:
            minutes = max(5, int(round(seconds / 300.0)) * 5)
            soon = f"In about {minutes} minutes"
        else:
            hours = max(1, round(seconds / 3600))
            soon = f"In about {hours} hour{'s' if hours != 1 else ''}"
        lead = soon if local_day == today else f"Due {_day_words(local_day, today)}"
        return f"{lead}, at {at}"
    day = due_date(item) or today
    where = owner_time.zone_label(now.astimezone(current))
    zone_note = "" if owner_time.same_as_home(current, now) else f" ({where})"
    lead = "Snoozed. " if slot.kind == "snooze" else ""
    return f"{lead}Due {_day_words(day, today)}, all day{zone_note}"


# --- the tick --------------------------------------------------------------------------------------------------------

def decide(now: datetime | None = None) -> dict[str, Any]:
    """What a tick would do: {"send": [(item, slot)], "skip": [(key, why)]}. Reads only."""
    now = now or now_utc()
    current = owner_time.owner_zone(now)
    state = load_state()
    send: list[tuple[dict[str, Any], Slot]] = []
    skip: list[tuple[str, str]] = []
    for item in todo_items():
        if not wants_reminder(item):
            continue
        end = day_end(item, current)
        moment = instant(item, current)
        due = []
        for slot in slots(item, current, state):
            if slot.key in state["sent"]:
                continue
            at = effective_at(slot, current)
            if at <= now:
                due.append((at, slot))
        if not due:
            continue
        due.sort(key=lambda pair: pair[0])
        latest_at, latest = due[-1]
        if not latest.exempt and in_quiet(now, current):
            continue   # a late slot (the laptop slept, or the to-do came late) waits for quiet hours to end
        for _, older in due[:-1]:
            skip.append((older.key, "superseded"))
        if not latest.exempt:
            quiet_end = last_quiet_end(now, current)
            if quiet_end is not None and latest_at < quiet_end <= now:
                latest_at = quiet_end   # held through quiet hours: lateness counts from when they ended
        if now - latest_at > timedelta(hours=LATE_HOURS):
            skip.append((latest.key, "missed: too late"))
        elif latest.kind == "evening" and now.astimezone(current).date() >= (due_date(item) or date.max):
            skip.append((latest.key, "missed: the morning one covers the day"))
        elif now >= end and latest.kind != "snooze":
            skip.append((latest.key, "missed: the day is over"))
        elif latest.kind == "before" and moment is not None and now >= moment:
            skip.append((latest.key, "missed: the time has come"))
        else:
            send.append((item, latest))
    return {"now": now, "zone": current, "send": send, "skip": skip}


def tick(dry_run: bool = False, now: datetime | None = None) -> dict[str, Any]:
    if not enabled():
        return {"status": "off"}
    now = now or now_utc()
    with _StateLock():
        plan_ = decide(now)
        current = plan_["zone"]
        if dry_run:
            return {"status": "dry-run", "zone": getattr(current, "key", str(current)),
                    "would_send": [{"todo": i["id"], "kind": s.kind, "title": push_title(i),
                                    "body": when_line(i, s, now, current)} for i, s in plan_["send"]],
                    "would_skip": [{"key": k, "why": w} for k, w in plan_["skip"]]}
        state = load_state()
        for key, why in plan_["skip"]:
            state["sent"][key] = {"at": iso(now), "status": why}
        sent = []
        if plan_["skip"]:
            save_state(state, now)
        import app_push  # noqa: PLC0415
        for item, slot in plan_["send"]:
            todo_id = str(item.get("id") or "")
            title, body = push_title(item), when_line(item, slot, now, current)
            # Ledger first: once this row is saved the slot never sends again, even if the push or a later save
            # fails. A failed save raises here, before any push, so nothing repeats every tick.
            state["sent"][slot.key] = {"at": iso(now), "status": "pending", "todo": todo_id, "kind": slot.kind}
            save_state(state, now)
            out = app_push.add_reminder(title, body)
            if out.get("result") != "added":
                state["sent"].pop(slot.key, None)
                log(f"push not added for {todo_id[:8]} {slot.kind}: {out.get('result')}")
            else:
                state["sent"][slot.key] = {"at": iso(now), "status": "sent", "event": out.get("id"), "todo": todo_id,
                                           "kind": slot.kind}
                sent.append({"todo": todo_id[:8], "kind": slot.kind})
                log(f"sent {slot.kind} for {todo_id[:8]}")
            try:
                save_state(state, now)
            except OSError as exc:
                log(f"ledger not updated after {slot.kind} for {todo_id[:8]}: {type(exc).__name__}")
    later = inbox_laters(now, current)
    return {"status": "ok", "sent": sent, "skipped": len(plan_["skip"]), "later": later,
            "zone": getattr(current, "key", str(current))}


def inbox_laters(now: datetime, current: Any) -> int:
    """Inbox cards swiped to Later come back after 3 hours with a new Switchboard notification. The
    card reappears in the list at its time on its own; this sends the push, held while quiet hours last in the
    owner's zone and sent when they end. The push names only the workstream, never the ask."""
    try:
        import inbox  # noqa: PLC0415
        due = inbox.later_due(now)
    except Exception as exc:  # noqa: BLE001  reminders still run
        log(f"inbox later check failed: {type(exc).__name__}")
        return 0
    if not due or in_quiet(now, current):
        return 0
    # A card that settled while it was put off (answered in CoS, steered, closed by a later task, or out of Needs
    # you) comes back to nothing: no push for it ("older items ... that we've already dealt with").
    # Done for you cards (reports, went-with-default) keep their Later push. A reminder key is dropped only when the
    # reminder cards built, so a failed reminder read never swallows a push (code review).
    try:
        data = inbox.collect()
        needs = inbox.needs_you(data)
        live = {i["key"] for i in needs} | {i["key"] for i in data.get("done", [])} | \
            {i["key"] for i in data["items"] if i.get("group") == "defaulted"}
        reminders_built = any(i.get("kind") == "reminder" and not i.get("group") for i in needs)
    except Exception as exc:  # noqa: BLE001  never push blind: try again next tick
        log(f"inbox later check failed: {type(exc).__name__}")
        return 0
    for key, row in [(k, r) for k, r in due if k not in live]:
        if key.startswith("r:") and not key.endswith(":due") and not reminders_built \
                and now - inbox.parse_time(row.get("until")) < timedelta(hours=24):
            continue   # unknown, not settled: ask again next tick (for a day at most)
        inbox.mark_later_pushed(key, str(row.get("until") or ""))
    due = [(k, r) for k, r in due if k in live]
    if not due:
        return 0
    import app_push  # noqa: PLC0415
    sent = 0
    for key, row in due:
        name = " ".join(str(row.get("label") or "").split())   # the workstream's name, set by inbox.swipe
        line = " ".join(str(row.get("line") or "").split())   # "" for a sensitive card (inbox_server.push_line)
        title = (f"{name}: {line}" if name and line else line or (f"{name} needs you" if name else "An Inbox card is back"))
        out = app_push.add_reminder(title[:120], "Back from Later, 3 hours on. Open the Inbox to answer it.")
        if out.get("result") == "added" or out.get("result") == "off":
            inbox.mark_later_pushed(key, str(row.get("until") or ""))
            sent += out.get("result") == "added"
    if sent:
        log(f"sent {sent} Inbox Later return push(es)")
    return sent


def upcoming(days: int = 14, now: datetime | None = None) -> list[dict[str, Any]]:
    """Every reminder still to fire in the next `days` days, in the owner's zone, soonest first."""
    now = now or now_utc()
    current = owner_time.owner_zone(now)
    state = load_state()
    rows = []
    for item in todo_items():
        if not wants_reminder(item):
            continue
        for slot in slots(item, current, state):
            at = effective_at(slot, current)
            if slot.key in state["sent"] or at < now - timedelta(minutes=10) or at > now + timedelta(days=days):
                continue
            rows.append({"at": iso(at), "when": owner_time.label(at, now=now), "kind": slot.kind,
                         "title": push_title(item), "todo": item["id"][:8]})
    return sorted(rows, key=lambda r: r["at"])


# --- cards and answers (inbox.py) ------------------------------------------------------------------------------------

def _card_for(item: dict[str, Any], key: str, row: dict[str, Any], state: dict[str, Any], now: datetime,
              current: Any) -> dict[str, Any] | None:
    sent_at = owner_time.parse(row.get("at") or "")
    if sent_at is None:
        return None
    acted = owner_time.parse(str(state["acted"].get(str(item["id"])) or ""))
    if acted and acted >= sent_at:
        return None
    until = sent_at + timedelta(hours=SNOOZE_CARD_HOURS) if row.get("kind") == "snooze" else day_end(item, current)
    if now >= until:
        return None
    title = push_title(item)[2:]
    slot = Slot(key, str(row.get("kind") or ""), sent_at, False)
    when = when_line(item, slot, now, current)
    options = [
        {"letter": "a", "label": "Done", "sentence": "Marks the to-do done.", "reply": REPLIES["done"],
         "record_only": False, "default": False, "lean": False},
        {"letter": "b", "label": "Snooze 1 hour", "sentence": "Reminds you again in an hour.",
         "reply": REPLIES["snooze-1h"], "record_only": False, "default": False, "lean": False},
        {"letter": "c", "label": "Snooze until tomorrow", "sentence": f"Reminds you again at {MORNING_HOUR} AM tomorrow, your time.",
         "reply": REPLIES["snooze-tomorrow"], "record_only": False, "default": False, "lean": False},
    ]
    digest = hashlib.sha256(key.encode()).hexdigest()[:10]
    return {
        "key": f"r:{item['id']}:{digest}", "kind": "reminder", "task_id": None, "qid": "", "todo_id": item["id"],
        "workstream": "", "workstream_name": "Reminder", "summary": f"Reminder: {title}", "context": when,
        "at": iso(sent_at), "age": "", "state": "to-do open", "tab": "", "continues": False, "options": options,
        "version": hashlib.sha256(f"{key}|{item.get('title')}|{item.get('due')}|{item.get('due_time')}".encode()).hexdigest()[:12],
        "note": "",
    }


def inbox_items(now: datetime | None = None) -> list[dict[str, Any]]:
    """One card per to-do whose newest reminder went out and that is still open, until the owner answers it or its
    day is over. Never raises: the inbox must build without it."""
    try:
        if not enabled():
            return []
        now = now or now_utc()
        current = owner_time.owner_zone(now)
        state = load_state()
        items = {str(i["id"]): i for i in todo_items() if wants_reminder(i)}
        newest: dict[str, tuple[str, dict[str, Any]]] = {}
        for key, row in state["sent"].items():
            if not isinstance(row, dict) or row.get("status") != "sent" or str(row.get("todo")) not in items:
                continue
            todo = str(row["todo"])
            if todo not in newest or str(row.get("at")) > str(newest[todo][1].get("at")):
                newest[todo] = (key, row)
        cards = [_card_for(items[t], k, r, state, now, current) for t, (k, r) in newest.items()]
        return [c for c in cards if c]
    except Exception:
        return []


def _run_todo_cli(*args: str) -> dict[str, Any]:
    if os.environ.get("SWITCHBOARD_OWNER_REMINDERS_TODO"):
        # Tests: edit the test list directly, never the owner's.
        path = todo_file()
        data = load_json(path, {})
        for item in data.get("items", []):
            if item.get("id") == args[args.index("--id") + 1]:
                item["status"], item["completed_at"] = "done", iso(now_utc())
                write_json(path, data)
                return {"completed": True}
        return {"failed": "no such to-do"}
    import owner_action_capture  # noqa: PLC0415
    return owner_action_capture.run_cli(*args)


def act(item: dict[str, Any], reply: str, via: str = "phone-inbox") -> dict[str, Any]:
    """The owner's answer to a reminder card: done, snooze 1 hour, or snooze until tomorrow. {ok, state, message}."""
    todo_id = str(item.get("todo_id") or "")
    action = next((k for k, v in REPLIES.items() if v == " ".join(str(reply).lower().split())), "")
    if not todo_id or not action:
        return {"ok": False, "state": "refused", "message": "a reminder takes done, snooze 1 hour or snooze until tomorrow"}
    now = now_utc()
    current = owner_time.owner_zone(now)
    if action == "done":   # the to-do CLI runs outside the ledger lock: it can take a while (the calendar hold)
        if os.environ.get("INBOX_DRY_RUN") == "1":
            out = {"completed": True}
        else:
            out = _run_todo_cli("complete", "--id", todo_id, "--reason", f"the owner: done, from a reminder ({via})")
        if not out.get("completed"):
            return {"ok": False, "state": "failed", "message": f"the to-do did not close ({out.get('failed') or out.get('skipped') or 'no answer'})"}
        message = "Marked done."
    try:
        lock = _StateLock().__enter__()
    except TimeoutError:
        return {"ok": False, "state": "failed", "message": "the reminder list is busy; try again in a moment"}
    try:
        if action != "done":
            if action == "snooze-1h":
                until = (now + timedelta(hours=1)).replace(second=0, microsecond=0)
            else:
                tomorrow = now.astimezone(current).date() + timedelta(days=1)
                until = datetime.combine(tomorrow, dtime(MORNING_HOUR), tzinfo=current).astimezone(timezone.utc)
            state = load_state()
            state["snoozes"].setdefault(todo_id, []).append({"until": iso(until), "at": iso(now)})
            state["acted"][todo_id] = iso(now)
            save_state(state, now)
            message = f"Snoozed until {owner_time.short(until, current)}."
        else:
            state = load_state()
            state["acted"][todo_id] = iso(now)
            save_state(state, now)
    finally:
        lock.__exit__(None, None, None)
    log(f"{via} {action} for {todo_id[:8]}")
    return {"ok": True, "state": action, "message": message}


def option_effect(option: dict[str, Any]) -> str:
    return {REPLIES["done"]: "closes the to-do", REPLIES["snooze-1h"]: "reminds you again in an hour",
            REPLIES["snooze-tomorrow"]: "reminds you again tomorrow morning"}.get(str(option.get("reply")), "")


def signature_paths() -> list[Path]:
    """What inbox_items reads, for inbox.inputs_signature."""
    try:
        return [todo_file(), state_file()]
    except Exception:
        return []


# --- commands --------------------------------------------------------------------------------------------------------

def status() -> dict[str, Any]:
    state = load_state()
    sent = [r for r in state["sent"].values() if isinstance(r, dict) and r.get("status") == "sent"]
    return {"switch": switch(), "enabled": enabled(), "zone": owner_time.local_info(),
            "reminding": sum(1 for i in todo_items() if wants_reminder(i)), "sent": len(sent),
            "cards": len(inbox_items()), "next": upcoming(2)[:5]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Reminders for the owner's dated to-dos, as Switchboard pushes.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tick")
    t.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("plan")
    p.add_argument("--days", type=int, default=14)
    sub.add_parser("status")
    sub.add_parser("test")
    args = ap.parse_args(argv)
    if args.cmd == "tick":
        print(json.dumps(tick(dry_run=args.dry_run), ensure_ascii=False, default=str))
        return 0
    if args.cmd == "plan":
        print(json.dumps(upcoming(args.days), indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "status":
        print(json.dumps(status(), indent=2, ensure_ascii=False))
        return 0
    import app_push  # noqa: PLC0415
    out = app_push.add_reminder("⏰ Test reminder", f"Reminders reach this phone. Sent {owner_time.short(now_utc())}.")
    print(json.dumps(out))
    return 0 if out.get("result") == "added" else 1


if __name__ == "__main__":
    sys.exit(main())

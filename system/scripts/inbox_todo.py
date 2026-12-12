#!/usr/bin/env python3
"""The To-do section of the Switchboard Inbox.

The Inbox is split three ways: what needs the owner, what has been done, and a to-do list of things to do in the
physical world (for example, booking a bus).

What shows: the owner's own open to-dos from the switchboard to-do list (system/state/todo.json, through owner_reminders),
the things only the owner does: `requires_user` true, or one the owner added (source manual or switchboard). A to-do switchboard
does itself (`requires_user` false from a worker or a plan review) never shows. Duplicates and snoozed to-dos stay off.
Order: P0 and overdue first, then due today, this week, later, and no date; inside a group by due date, then priority.

Each to-do is an Inbox item in the shape the app already draws (inbox_server.api_item): its title as the card text,
"P1 · Due Mon Dec 14" on the right, one Done button (POST /api/inbox/act, which closes it through todo_cli.py
complete, logged and echoed like every other Inbox action). Adding one (POST /api/inbox/todo) runs todo_cli.py add with
source switchboard. Every to-do shows its real title and context, private workstreams and sensitive tags included; only secret values are masked (phone_console.phone_text).
A to-do whose stored title was withheld at capture gets its real wording back from its task's report on the ledger.

Main view: only what the owner must act on now, which is
overdue, due today or within WEEK_DAYS, P0, or added on the phone. Everything else open (later dates, no date, waiting or snoozed, the
recurring plan checks) folds into one read-only summary card at the end, one line per group saying why it is there.

Apps up to 1.5.5 have no To-do section: the same items reach them in `later`, the quiet "Later" row under Needs you,
whose sheet already has a Done button per item. Switchboard 1.5.6 draws `todos` as its own section and skips that row.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

OWNER_SOURCES = {"manual", "switchboard"}
PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
GROUPS = [("now", "Overdue or P0"), ("today", "Today"), ("week", "This week"), ("later", "Later"),
          ("undated", "No date")]
GROUP_TITLE = dict(GROUPS)
WEEK_DAYS = 7
MORE_KEY = "t:more"
TITLE_MAX = 200
CONTEXT_MAX = 1200
ADD_SOURCE = "switchboard"

_cache: dict[str, Any] = {}
_cache_lock = threading.Lock()
_build = threading.Lock()   # one build at a time; other requests get the last list (the stall)
ADD_FLAGS = ("--title", "--source", "--source-ref", "--priority", "--requires-user", "--allow-unrouted", "--tag")


def _rem():
    import owner_reminders  # noqa: PLC0415
    return owner_reminders


def is_owner_todo(item: dict[str, Any], today: date) -> bool:
    """An open to-do only the owner does, not a duplicate and not snoozed past today."""
    rem = _rem()
    if not rem.is_open(item) or item.get("is_duplicate"):
        return False
    if item.get("requires_user") is not True and str(item.get("source") or "") not in OWNER_SOURCES:
        return False
    snooze = str(item.get("snooze_until") or "")[:10]
    try:
        if snooze and date.fromisoformat(snooze) > today:
            return False
    except ValueError:
        pass
    return True


def _phone(text: str, limit: int) -> str:
    try:
        import phone_console  # noqa: PLC0415
        return phone_console.phone_text(text, limit=limit)
    except Exception:  # noqa: BLE001  fails empty, never the raw text
        return ""


WITHHELD = re.compile(r"\b(?:a private item from the|private question in CoS|report with private details)\b"
                      r"|^Review the .+ report and act on it$", re.I)


def _holds_secret(oac: Any, text: str) -> bool:
    """Capture withholds a title for a private workstream or for a secret in it. Only the first comes back on the
    phone: text with a password, token, labelled or long number, or identity number stays withheld (code review)."""
    try:
        return bool(oac.hard_reasons(oac.sensitive_reasons(text)))
    except Exception:  # noqa: BLE001  fails withheld
        return True


def real_title(item: dict[str, Any]) -> str:
    """The real wording of a to-do whose title owner_action_capture withheld, from its task's report or question on
    the ledger; "" when it cannot be found. Shown on the phone only; the stored title (calendar, digests) is unchanged."""
    ref = str(item.get("source_ref") or "")
    m = re.match(r"^switchboard://owner-action/(rt-[0-9a-f]{12})/([\w-]+)/(.+)$", ref)
    if not m:
        return ""
    task_id, kind, key = m.groups()
    try:
        import owner_action_capture as oac  # noqa: PLC0415
        row = oac.row_for(task_id) or {}
        if kind == "question":
            entry = next((q for q in row.get("worker_questions") or [] if str(q.get("id")) == key), None)
            question = " ".join(str((entry or {}).get("question") or "").split())
            title = f"Answer the {oac.worker_name(str(row.get('workstream') or ''))} worker: {question}" if question else ""
            return "" if _holds_secret(oac, title) else title
        summary = str(row.get("summary") or "")
        actions = oac.extract_actions(summary, str(row.get("status") or "done"), True)
        if kind == "private":
            hit = actions[0] if len(actions) == 1 else None
        else:
            hit = next((a for a in actions if str(getattr(a, "key", "")) == key), None)
        title = oac.title_of(hit) if hit else ""
        return "" if _holds_secret(oac, title) else title
    except Exception:  # noqa: BLE001  the stored title stays
        return ""


def due_parts(item: dict[str, Any], today: date, zone: Any) -> tuple[str, str, date | None]:
    """(group, label, due date). The label is in the owner's zone: "Due today", "Overdue · Wed Dec 10",
    "Due Mon Dec 14"; a timed to-do adds its time ("Due today, 4:30 PM PT")."""
    rem = _rem()
    due = rem.due_date(item)
    pri = rem.priority(item)
    if due is None:
        return ("now" if pri == "P0" else "undated"), "No date", None
    clock = ""
    when = rem.due_clock(item) if hasattr(rem, "due_clock") else None
    if when is not None:
        try:
            import owner_time  # noqa: PLC0415
            from zoneinfo import ZoneInfo  # noqa: PLC0415
            src = ZoneInfo(str(item.get("due_tz"))) if item.get("due_tz") else zone
            moment = datetime.combine(due, when, tzinfo=src)
            due = moment.astimezone(zone).date()
            clock = ", " + owner_time.short(moment, zone)
        except Exception:  # noqa: BLE001  the date alone
            clock = ""
    day = f"{due:%a} {due:%b} {due.day}" + ("" if due.year == today.year else f", {due.year}")
    if due < today:
        return "now", f"Overdue · {day}{clock}", due
    if due == today:
        return ("now" if pri == "P0" else "today"), f"Due today{clock}", due
    if due == today + timedelta(days=1):
        group = "now" if pri == "P0" else "week"
        return group, f"Due tomorrow{clock}", due
    group = "now" if pri == "P0" else ("week" if due <= today + timedelta(days=7) else "later")
    return group, f"Due {day}{clock}", due


def _names() -> dict[str, tuple[str, str]]:
    return _cache.setdefault("names", {})


def workstream_label(slug: str) -> tuple[str, str]:
    """(emoji, name) for a workstream slug, cached."""
    if not slug:
        return "☑️", "To-do"
    names = _names()
    if slug not in names:
        try:
            import owner_tabs  # noqa: PLC0415
            title = owner_tabs.owner_title(slug)
            emoji, _, name = title.partition(" ")
            names[slug] = (emoji or "☑️", name.strip() or slug.replace("-", " ").capitalize())
        except Exception:  # noqa: BLE001
            names[slug] = ("☑️", slug.replace("-", " ").capitalize())
    return names[slug]


def card(item: dict[str, Any], today: date, zone: Any) -> dict[str, Any]:
    """One to-do as an Inbox item (the shape inbox_server.api_item gives the app)."""
    rem = _rem()
    tid = str(item["id"])
    raw_title = " ".join(str(item.get("title") or "").split())
    shown = raw_title
    if WITHHELD.search(raw_title):
        shown = real_title(item) or raw_title
    title = _phone(shown, TITLE_MAX) or "A to-do"
    pri = rem.priority(item) or "P2"
    group, label, due = due_parts(item, today, zone)
    emoji, name = workstream_label(str(item.get("workstream") or ""))
    lines = [f"**{label}** · {pri}"]
    if name and name != "To-do":
        lines.append(f"Workstream: {name}")
    context = _phone(" ".join(str(item.get("context") or "").split()), CONTEXT_MAX)
    if context:
        lines.append(context)
    key = f"t:{tid}"
    version = hashlib.sha256(f"{key}|{raw_title}|{item.get('due')}|{item.get('due_time')}|{pri}|{item.get('status')}"
                             .encode("utf-8")).hexdigest()[:12]
    return {
        "key": key, "version": version, "kind": "todo", "todo_id": tid, "emoji": emoji, "workstream_name": name,
        "ask": title, "summary": title, "context": "", "note": "", "age": f"{pri} · {label}", "state": "to-do open",
        "tab": "", "continues": False, "options": [], "dismissable": False, "section": "todo",
        "situation": title, "body": "\n\n".join(lines), "title": title, "links": [],
        "actions": [{"id": "done", "label": "Done", "style": "outlined",
                     "body": "Marks the to-do done on your switchboard to-do list."}],
        "composer": {"enabled": False, "hint": ""}, "swipe": {"dismiss": False, "later": False},
        "group": group, "group_title": GROUP_TITLE[group], "settled_minutes": None, "code": None,
        "priority": pri, "due": due.isoformat() if due else "", "due_label": label,
        "overdue": label.startswith("Overdue"), "sensitive": False,
        # One the owner added on the phone stays in view even with no date, so it never vanishes as the owner adds it.
        "phone_added": str(item.get("source") or "") == ADD_SOURCE,
    }


def _signature(today: date) -> tuple:
    """The to-do file and the owner's day: the list changes only when one of them does."""
    try:
        path = _rem().todo_file()
        st = os.stat(path)
        return (str(path), st.st_size, st.st_mtime_ns, today.isoformat())
    except Exception:  # noqa: BLE001
        return ("", None, None, today.isoformat(), int(time.time() // 60))


def last_error() -> bool:
    """True when the last build failed: the app says the list could not be read, never "nothing on your list"."""
    return bool(_cache.get("error"))


def todos(at: datetime | None = None) -> list[dict[str, Any]]:
    """The owner's to-dos as Inbox items, ordered. Cached on the to-do file and the minute. [] when unreadable, and in
    tests unless SWITCHBOARD_OWNER_REMINDERS_TODO names a test list (tests never read the real list)."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and not os.environ.get("SWITCHBOARD_OWNER_REMINDERS_TODO"):
        return []
    try:
        import inbox  # noqa: PLC0415  INBOX_NOW in tests
        import owner_time  # noqa: PLC0415
        now = at or inbox.now()
        zone = owner_time.owner_zone(now)
        today = now.astimezone(zone).date()
    except Exception:  # noqa: BLE001
        _cache["error"] = True
        return [dict(i) for i in _cache.get("items", [])]
    sig = _signature(today) if at is None else None
    with _cache_lock:
        if sig is not None and _cache.get("sig") == sig:
            return [dict(i) for i in _cache["items"]]
    # One build at a time: while one runs, other requests get the last list at once; only the first build waits.
    have = "items" in _cache
    if not _build.acquire(blocking=not have):
        return [dict(i) for i in _cache["items"]]
    try:
        with _cache_lock:
            if sig is not None and _cache.get("sig") == sig:
                return [dict(i) for i in _cache["items"]]
        try:
            mine = [i for i in _rem().todo_items() if is_owner_todo(i, today)]
            out = [card(i, today, zone) for i in mine]
            parked = {str(i["id"]) for i in mine if parked_status(i, today)}
        except Exception as error:  # noqa: BLE001  the Inbox builds without them, and says so
            try:
                inbox.log(f"inbox: to-do list failed ({type(error).__name__})")
            except Exception:  # noqa: BLE001
                pass
            _cache["error"] = True
            return [dict(i) for i in _cache.get("items", [])]
        order = {g: n for n, (g, _) in enumerate(GROUPS)}
        out.sort(key=lambda c: (order[c["group"]], c["due"] or "9999", PRIORITY_RANK.get(c["priority"], 9),
                                c["title"].lower()))
        out = main_view(out, parked, today)
        if sig is not None:
            with _cache_lock:
                _cache.update(sig=sig, items=out, error=False)
        else:
            _cache["error"] = False
        return [dict(i) for i in out]
    finally:
        _build.release()


PARKED_STATUSES = {"waiting", "blocked", "needs-response", "needs-follow-up", "scheduled", "snoozed", "deferred",
                   "someday"}


def parked_status(item: dict[str, Any], today: date) -> bool:
    """Waiting on someone, scheduled or deferred, or under review until a later day: off the main view."""
    if str(item.get("status") or "").strip().lower() in PARKED_STATUSES:
        return True
    review = str(item.get("review_on") or "")[:10]
    try:
        return bool(review) and date.fromisoformat(review) > today
    except ValueError:
        return False


MAIN_GROUPS = ("now", "today", "week")


def main_view(cards: list[dict[str, Any]], parked: set[str], today: date) -> list[dict[str, Any]]:
    """The cards the owner must act on now (overdue, P0, due today or this week), then one summary card for the rest."""
    main = [c for c in cards if c["todo_id"] not in parked and (c["group"] in MAIN_GROUPS or c.get("phone_added"))]
    rest = [c for c in cards if c not in main]
    if not rest:
        return main
    waiting = [c for c in rest if c["todo_id"] in parked]
    later = [c for c in rest if c["todo_id"] not in parked and c["group"] == "later"]
    undated = [c for c in rest if c["todo_id"] not in parked and c["group"] == "undated"]
    horizon = today + timedelta(days=WEEK_DAYS)
    sections = []
    for cards_in, why in ((later, f"Due after {horizon:%a} {horizon:%b} {horizon.day}, so not this week's list"),
                          (undated, "No due date yet"),
                          (waiting, "Waiting on someone, scheduled or snoozed to a later day")):
        if cards_in:
            lines = [f"- {c['title']} ({c['due_label']})" for c in cards_in]
            sections.append(f"**{why}: {len(cards_in)}**\n" + "\n".join(lines))
    n = len(rest)
    title = f"{n} more on your list, not due this week"
    body = "\n\n".join(sections + ["They stay on your switchboard to-do list and come back here when they fall due."])
    version = hashlib.sha256("|".join(sorted(c["version"] for c in rest)).encode("utf-8")).hexdigest()[:12]
    more = {**{k: v for k, v in rest[0].items()}, "key": MORE_KEY, "version": version, "todo_id": "",
            "emoji": "🗂️", "workstream_name": "Later", "ask": title, "summary": title, "situation": title,
            "title": title, "body": body, "age": "", "state": "to-do summary", "actions": [], "group": "later",
            "group_title": "Later, no date or waiting", "priority": "", "due": "", "due_label": "", "overdue": False,
            "swipe": {"dismiss": False, "later": False}, "more_count": n}
    return main + [more]


def find(key: str) -> dict[str, Any] | None:
    return next((i for i in todos() if i["key"] == key), None)


def later_copy(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same to-dos for apps up to 1.5.5, whose quiet Later row shows only the header and the card text."""
    return [{**i, "situation": f"{i['title']} ({i['age']})", "section": "needs_you"} for i in items
            if i["key"] != MORE_KEY]


def count(items: list[dict[str, Any]]) -> int:
    """The To-do count: real to-dos on the main view, never the summary card."""
    return sum(1 for i in items if i["key"] != MORE_KEY)


def later_line(items: list[dict[str, Any]]) -> str:
    items = [i for i in items if i["key"] != MORE_KEY]
    if not items:
        return ""
    n = len(items)
    urgent = sum(1 for i in items if i["group"] == "now")
    line = f"{n} to-do{'s' if n != 1 else ''} on your list"
    return line + (f", {urgent} overdue or P0" if urgent else "") + ". Tap to tick one off"


def _cli(*args: str) -> dict[str, Any]:
    return _rem()._run_todo_cli(*args)  # noqa: SLF001  the same path reminders use (tests edit a test list)


def complete(item: dict[str, Any], via: str) -> dict[str, Any]:
    """Close the to-do through todo_cli.py complete. {ok, message}."""
    if not item.get("todo_id"):
        return {"ok": False, "message": "that card is a summary, not a to-do"}
    if os.environ.get("INBOX_DRY_RUN") == "1":
        return {"ok": True, "message": "Marked done."}
    out = _cli("complete", "--id", str(item["todo_id"]), "--reason", f"the owner: done, from the Switchboard Inbox ({via})")
    if out.get("completed") or out.get("already_done"):
        return {"ok": True, "message": "Marked done."}
    return {"ok": False, "message": f"the to-do did not close ({out.get('failed') or out.get('skipped') or 'no answer'})"}


ADD_BAD = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_title(text: str) -> str:
    """One line, no control characters, at most TITLE_MAX characters; "" when nothing is left."""
    text = ADD_BAD.sub(" ", str(text or ""))
    return " ".join(text.split())[:TITLE_MAX].strip()


def add_args(title: str, via: str) -> list[str]:
    """The todo_cli.py add call. Every flag is in ADD_FLAGS, which a test checks against the installed CLI."""
    return ["add", "--title", title, "--source", ADD_SOURCE, "--source-ref", f"switchboard:{via}",
            "--priority", "P2", "--requires-user", "true", "--allow-unrouted", "--tag", "switchboard"]


def add(title: str, via: str) -> dict[str, Any]:
    """Add the owner's own to-do through todo_cli.py add. {ok, message, id}."""
    title = clean_title(title)
    if not title:
        return {"ok": False, "message": "the to-do has no words"}
    if os.environ.get("INBOX_DRY_RUN") == "1":
        return {"ok": True, "message": f"Added: {title}", "id": ""}
    if os.environ.get("SWITCHBOARD_OWNER_REMINDERS_TODO"):   # tests: append to the test list directly
        rem = _rem()
        path = rem.todo_file()
        data = rem.load_json(path, {})
        tid = hashlib.sha256(f"{title}{time.time()}".encode()).hexdigest()[:12]
        data.setdefault("items", []).append({"id": tid, "title": title, "status": "open", "priority": "P2",
                                             "source": ADD_SOURCE, "requires_user": True, "due": None})
        rem.write_json(path, data)
        return {"ok": True, "message": f"Added: {title}", "id": tid}
    out = _cli(*add_args(title, via))
    # No --verified-needed: the installed todo_cli.py (the copy run_cli runs) predates that flag, and run_cli already
    # sets SWITCHBOARD_SOURCE_CHECKED=1, which skips the same source check (code review).
    if out.get("duplicate_skipped"):
        existing = out.get("existing") if isinstance(out.get("existing"), dict) else {}
        return {"ok": True, "message": f"Already on your list: {title}", "id": str(existing.get("id") or "")}
    item = out.get("item") if isinstance(out.get("item"), dict) else {}
    if not out.get("added"):
        return {"ok": False, "message": f"not added ({out.get('failed') or out.get('skipped') or 'no answer'})"}
    return {"ok": True, "message": f"Added: {title}", "id": str(item.get("id") or "")}

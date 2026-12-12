#!/usr/bin/env python3
"""inbox_more.py: the decisions the Switchboard Inbox missed.

An empty Inbox must mean nothing needs the owner. Three sources join the worker questions and follow-up steps. Each one is deterministic:

1. Went with default: a worker question answered in the last DEFAULTED_HOURS by something other than the owner's own
   answer (a sibling's steer, the inbox sweep, a later steer about something else). It stays answerable. An answer
   goes to the task as a steer, or as a continuation when the task has finished. Swiping it away hides it.
2. CoS's own asks: the numbered blockquote options CoS writes in chat ("> 1. **Label:** ..."), read from the CoS
   transcript. An ask stays open for COS_ASK_HOURS. It closes when the owner's next CoS message picks it (a bare
   number, "option N", or an option's label), when a later ask repeats it, or when the owner answers or swipes it in the
   Inbox. An ask that relays a worker question (same option labels) is left to that question's card. An answer goes
   to CoS as a message.
3. To-dos due today or yesterday on the owner's list, with Done. Older ones only count. A to-do whose workstream
   already has a card is left to that card.
"""
from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import inbox
import inbox_format as fmt

DEFAULTED_HOURS = 24
DEFAULTED_MAX = 12
DEFAULTED_STALE_DAYS = 7   # a went-with-default card never shows once its question is this old
COS_ASK_HOURS = 24
COS_ASK_MAX = 8
TODO_DAYS_BACK = 1
TODO_MAX = 12

OWNER_ANSWER = re.compile(r"^\s*(?:Continued as rt-[0-9a-f]{12}:\s*)?(?:Answers? to (?:your question|q\d+)|"
                          r"Answers? (?:and new asks )?from {{OWNER_FIRST}}|{{OWNER_FIRST}}'?s answer|Partial answer|{{OWNER_FIRST}} \(about|"
                          r"Browser: owner-named)", re.I)


# --- 1. went with default -------------------------------------------------------------------------------------------

def went_default(question: dict[str, Any]) -> bool:
    """Settled without the owner choosing for it: the sweep closed it, a sibling's steer answered it, or a steer about
    something else arrived. An answer that names one of its options, by letter ("(b)", "option b", ": b") or by
    label, is the owner's choice (code review: "Go with (b)" and "Same-task steer from the owner: b" are answers)."""
    answer = str(question.get("answer") or "")
    if not question.get("answered") or not answer:
        return False
    # A CoS close settled it another way (code review): no "went with default: change?" card, whose
    # options would start work on a question that is already resolved.
    if question.get("closed_by") == "cos-close" or answer.startswith("Closed by CoS"):
        return False
    if answer.startswith(("Answered by the steer that answered", "Closed by the inbox sweep")):
        return True
    if OWNER_ANSWER.match(answer):
        return False
    letters = inbox.LETTERS[:max(1, len(question.get("options") or []))]
    if re.search(rf"\(([{letters}])\)|\boption\s+([{letters}])\b|:\s*\(?([{letters}])\)?\s*(?:[.,;]|$)", answer, re.I):
        return False
    labels = [inbox.option_parts(str(o))[0].lower() for o in question.get("options") or []]
    low = answer.lower()
    if any(len(label) >= 4 and label in low for label in labels):
        return False
    return not re.search(rf"\b{re.escape(str(question.get('id') or ''))}\b", answer)


def task_running(row: dict[str, Any]) -> bool:
    """The worker is still at it (active, queued or routing), so "Going with (b)" is true and the card stays changeable
    in Needs you. A blocked task stopped and reported: its went-with-default cards counted it as live, never aged
    out under the never-vanish rule, and sat in Needs you for days saying the worker carries on."""
    return str(row.get("status") or "") in inbox.LIVE_ROW


def default_shows(row: dict[str, Any], q: dict[str, Any], at: datetime) -> bool:
    """Whether a question that went with its default still has a card. While its task runs it stays (code review,
    at 25 hours it fell out and came back read-only), up to DEFAULTED_STALE_DAYS from its ask. A
    finished task's card shows FINISHED_ASK_HOURS after it settled, a stopped (blocked) task's DEFAULTED_HOURS."""
    asked = inbox.parse_time(q.get("asked_at"))
    settled = inbox.parse_time(q.get("answered_at"))
    if max(asked, settled) < at - timedelta(days=DEFAULTED_STALE_DAYS):
        return False
    if task_running(row):
        return True
    finished = str(row.get("status") or "") in inbox.FINISHED_ROW
    return settled >= at - timedelta(hours=inbox.FINISHED_ASK_HOURS if finished else DEFAULTED_HOURS)


def aged_defaulted(rows: list[dict[str, Any]], at: datetime, shown: set[str] | None = None) -> set[str]:
    """Card ids (c:<task>:<q>) of went-with-default questions that no longer show because of age, or (given `shown`,
    the g: keys defaulted() returned) past its DEFAULTED_MAX cap, so the one-section sweep (inbox_cards.reconcile)
    logs them as aged out instead of keeping them in Done for you as a lost card. A card shown under another key (an
    a: card once answered) is placed, and the sweep never looks it up here."""
    out: set[str] = set()
    for row in rows:
        task_id = str(row.get("id") or "")
        if not re.fullmatch(r"rt-[0-9a-f]{12}", task_id):
            continue
        for q in row.get("worker_questions") or []:
            if not isinstance(q, dict) or not went_default(q):
                continue
            if not default_shows(row, q, at) or (shown is not None and f"g:{task_id}:{q.get('id')}" not in shown):
                out.add(f"c:{task_id}:{q.get('id')}")
    return out


def defaulted(rows: list[dict[str, Any]], at: datetime, skip_keys: set[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        task_id = str(row.get("id") or "")
        if not re.fullmatch(r"rt-[0-9a-f]{12}", task_id):
            continue
        for q in row.get("worker_questions") or []:
            if not isinstance(q, dict) or not went_default(q):
                continue
            settled = inbox.parse_time(q.get("answered_at"))
            if not default_shows(row, q, at):
                continue
            key = f"g:{task_id}:{q.get('id')}"
            if key in skip_keys:
                continue
            item = inbox.finish_choices(inbox.question_item(row, q, 0))
            source_version = item["version"]     # the open question's version: a stale app answer must match it
            default = str(q.get("default") or "").strip()
            pick = re.match(r"^\(([a-j])\)\s*([^:]+)", default)
            went = f" ({pick.group(1)}) {fmt.second_person(pick.group(2).strip())}" if pick else ""
            item.update(
                key=key, group="defaulted", group_title="Went with default: change?",
                at=inbox.iso(settled), age=inbox.age_label(settled),
                note=f"The worker went on with its default{went}. Your answer still reaches it"
                     + (" as a continuation." if item.get("continues") else "."),
                settled_minutes=int((at - settled).total_seconds() // 60),
                swipe={"dismiss": True, "later": False},
                task_live=task_running(row),
            )
            item["version"] = hashlib.sha256(f"{key}|{q.get('answered_at')}".encode()).hexdigest()[:12]
            item["source_version"] = source_version
            # The default is what already happened: picking it again starts nothing.
            for o in item["options"]:
                if o.get("default"):
                    o["record_only"], o["needs_work"] = True, False
                    o["body"] = ((o.get("body") or "") + " This is what the worker already did.").strip()
            out.append(item)
    out.sort(key=lambda i: i["at"], reverse=True)
    live = [i for i in out if i.get("task_live")]
    return live + [i for i in out if not i.get("task_live")][:DEFAULTED_MAX]


# --- 2. CoS's own asks ----------------------------------------------------------------------------------------------

OPTION_LINE = re.compile(r"^>\s*(\d)\.\s+\*\*(.+?)\*\*\s*(.*)$")
PICK_MARK = re.compile(r"\s*\((?:I'?d pick this|recommended|my pick)\)\s*", re.I)
CALLBACK = re.compile(r"^\s*(?:\[|<|Same-task steer|Heads-up from)")


def _text_of(row: dict[str, Any]) -> str:
    content = (row.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def parse_asks(text: str) -> list[dict[str, Any]]:
    """The numbered blockquote option runs in one CoS reply. Each gets its title (the line just before it) and the
    reply's lead as its situation."""
    lines = text.splitlines()
    asks = []
    i = 0
    while i < len(lines):
        if not OPTION_LINE.match(lines[i]):
            i += 1
            continue
        start = i
        options = []
        while i < len(lines) and OPTION_LINE.match(lines[i]):
            n, label, rest = OPTION_LINE.match(lines[i]).groups()
            lean = bool(PICK_MARK.search(label) or PICK_MARK.search(rest))
            label = PICK_MARK.sub(" ", label).strip().rstrip(":").strip()
            body = PICK_MARK.sub(" ", rest).strip().lstrip(":").strip()
            options.append({"n": n, "label": label, "body": body, "lean": lean})
            i += 1
        if len(options) < 2:
            continue
        before = [line.strip() for line in lines[:start] if line.strip() and not line.strip().startswith(">")]
        title = re.sub(r"\*\*|__|`", "", before[-1] if before else "").strip().rstrip(":")
        lead = re.sub(r"\*\*|__|`", "", " ".join(before[:-1] or before[:1]))
        asks.append({"title": title, "lead": lead, "options": options})
    return asks


BARE_PICK = re.compile(r"^\s*(?:option\s*)?(\d)\s*[.)]?\s*$", re.I)


def picked(text: str, ask: dict[str, Any]) -> bool:
    """A bare pick ("1", "option 2", "2.") or a message that opens with one of the ask's labels."""
    t = " ".join(text.lower().split())
    m = BARE_PICK.match(t)
    if m:
        return any(o["n"] == m.group(1) for o in ask["options"])
    return any(len(o["label"]) >= 4 and t.startswith(o["label"].lower()) for o in ask["options"])


def _same(a: set[str], b: set[str]) -> bool:
    return bool(a) and bool(b) and (a == b or len(a & b) >= max(2, min(len(a), len(b))))


def cos_asks(at: datetime, worker_labels: list[set[str]], skip_keys: set[str],
             rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    if rows is None:
        if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and not os.environ.get("PHONE_COS_TRANSCRIPT"):
            return []       # tests never read the real CoS conversation
        try:
            import phone_console  # noqa: PLC0415
            path = phone_console.cos_transcript()
            rows = phone_console.tail_lines(path) if path else []
        except Exception:  # noqa: BLE001  the inbox builds without them
            return []
    cutoff = at - timedelta(hours=COS_ASK_HOURS)
    found: list[dict[str, Any]] = []
    for row in rows:
        if row.get("isSidechain") or row.get("isMeta"):
            continue
        when = inbox.parse_time(row.get("timestamp"))
        if when < cutoff:
            continue
        text = _text_of(row)
        if row.get("type") == "user":
            if text.strip() and not CALLBACK.match(text):
                # A pick answers the newest open ask before it, never an older one with the same numbers.
                newest = next((a for a in reversed(found) if not a["closed"] and a["at"] < when), None)
                if newest and picked(text, newest):
                    newest["closed"] = True
            continue
        if row.get("type") != "assistant":
            continue
        for ask in parse_asks(text):
            labels = {o["label"].lower() for o in ask["options"]}
            for older in found:        # asked again: the newer one stands
                if older["labels"] == labels:
                    older["closed"] = True
            ask.update(at=when, closed=False, uuid=str(row.get("uuid") or ""), labels=labels)
            found.append(ask)
    out = []
    for ask in found:
        if ask["closed"] or any(_same(ask["labels"], w) for w in worker_labels):
            continue
        key = "c:" + hashlib.sha256(f"{ask['uuid']}|{ask['title']}".encode()).hexdigest()[:16]
        if key in skip_keys:
            continue
        out.append(cos_item(ask, key))
    out.sort(key=lambda i: i["at"], reverse=True)
    return out[:COS_ASK_MAX]


def cos_item(ask: dict[str, Any], key: str) -> dict[str, Any]:
    title = inbox.plain(ask["title"]) or "CoS asks"
    options = []
    for o in ask["options"][:len(inbox.LETTERS)]:
        index = int(o["n"]) - 1
        letter = inbox.LETTERS[index] if 0 <= index < len(inbox.LETTERS) else o["n"]
        options.append({"letter": letter, "label": fmt.plain_label(o["label"]),
                        "sentence": inbox.plain(o["body"]) or inbox.plain(o["label"]),
                        "reply": f"{o['n']}. {o['label']}", "record_only": False, "default": False,
                        "lean": o["lean"], "body": inbox.shown(o["body"]) or inbox.plain(o["label"]), "reason": "",
                        "owner_only": bool(re.match(r"^\s*You\b", o["label"])),
                        "needs_work": not inbox.NO_WORK_RE.match(o["label"]), "number": o["n"]})
    at = ask["at"]
    return {
        "key": key, "kind": "cos_ask", "task_id": None, "qid": "", "workstream": "", "workstream_name": "CoS",
        "summary": f"CoS asks: {title}", "context": inbox.plain(ask["lead"]), "at": inbox.iso(at),
        "age": inbox.age_label(at), "state": "asked in CoS chat", "tab": "", "continues": False, "options": options,
        "version": hashlib.sha256(key.encode()).hexdigest()[:12], "note": "Your answer goes to CoS as a message.",
        "section": "needs_you", "group": "cos", "group_title": "CoS asked in chat",
        "situation": title if title.endswith("?") else (fmt.sentences(inbox.plain(ask["lead"]), 2) or title),
        "body": inbox.shown(ask["lead"]),
        "actions": [], "composer": {"enabled": True, "hint": "Answer CoS in your own words"},
        "swipe": {"dismiss": True, "later": True}, "links": [], "title": title, "ask_title": title,
    }


# --- 3. to-dos due today --------------------------------------------------------------------------------------------

def due_todos(at: datetime, carded_todos: set[str], busy_workstreams: set[str]) -> tuple[list[dict[str, Any]], int]:
    """Cards for open to-dos due today or yesterday (owner's zone), and how many older ones are overdue."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and not os.environ.get("SWITCHBOARD_OWNER_REMINDERS_TODO"):
        return [], 0        # tests never read the real to-do list
    try:
        import owner_reminders as rem  # noqa: PLC0415
        import owner_time  # noqa: PLC0415
        current = owner_time.owner_zone(at)
        today = at.astimezone(current).date()
        out, older = [], 0
        for item in rem.todo_items():
            if not rem.is_open(item) or item.get("is_duplicate"):
                continue
            due = rem.due_date(item)
            if due is None or due > today:
                continue
            if due < today - timedelta(days=TODO_DAYS_BACK):
                older += 1
                continue
            tid = str(item["id"])
            if tid in carded_todos or str(item.get("workstream") or "") in busy_workstreams:
                continue
            title = fmt.second_person(rem.push_title(item)[2:])
            key = f"r:{tid}:due"
            when = "Due today" if due == today else "Due yesterday"
            start = datetime.combine(due, datetime.min.time(), tzinfo=current).astimezone(timezone.utc)
            out.append({
                "key": key, "kind": "reminder", "task_id": None, "qid": "", "todo_id": tid, "workstream": "",
                "workstream_name": "To-do", "summary": f"To-do: {title}", "context": when, "at": inbox.iso(start),
                "age": "", "state": "to-do open", "tab": "", "continues": False,
                "options": [{"letter": "a", "label": "Done", "sentence": "Marks the to-do done.",
                             "reply": rem.REPLIES["done"], "record_only": False, "default": False, "lean": False,
                             "body": "Marks the to-do done.", "reason": "", "owner_only": False, "needs_work": False}],
                "version": hashlib.sha256(f"{key}|{item.get('title')}|{item.get('due')}".encode()).hexdigest()[:12],
                "note": "", "section": "needs_you", "group": "todo", "group_title": "Due today",
                "situation": f"{when}: {title}", "body": "", "actions": [],
                "composer": {"enabled": False, "hint": ""}, "swipe": {"dismiss": True, "later": True}, "links": [],
                "title": title,
            })
        out.sort(key=lambda i: i["at"], reverse=True)
        return out[:TODO_MAX], older + max(0, len(out) - TODO_MAX)
    except Exception:  # noqa: BLE001  the inbox builds without them
        return [], 0

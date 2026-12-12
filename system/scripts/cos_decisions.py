#!/usr/bin/env python3
"""cos_decisions.py: owner decisions CoS raises itself, shown in Needs you beside worker questions and rulings.

A decision CoS raises itself, with no worker question behind it, would otherwise reach no surface. CoS adds such a decision with the question itself as the title, its options and
its lean; it is then an item in `inbox.py list` and in Switchboard's Needs you, numbered and answerable the same way.

Commands (CoS and Launchpad run them; workers ask through ask-cos.sh instead)::

    python3 system/scripts/inbox.py decision add --question "When should the archive merge run?" \\
        --option "Sunday: the worker runs it Sunday at 9 AM once the backup copy is done." \\
        --option "Next week: the same plan on Monday." --lean a --reason "The backup copy finishes Saturday." \\
        [--task-id rt-...] [--workstream <slug>] [--context "<one or two sentences>"] [--record-only b]
    python3 system/scripts/inbox.py decision close <id> --reason "<the owner's words>"
    python3 system/scripts/inbox.py decision list

Where an answer goes: with --task-id, the pick is a steer to that task through router-dispatch.sh (a queued or
running row gets it, a finished one is continued; --record-only letters go as --record-only), exactly like a worker
question. Without a task the pick is a ruling: it is recorded here, and an answer from the phone also reaches CoS as
a message so CoS acts on it. A decision closes when it is answered in the inbox, when CoS closes it, or when a steer,
a ruling, an owner answer or a continuation lands on its task after it was raised (inbox_closure.ruling_closed).
Open decisions older than inbox.LIVE_HOURS fold as older.

State: system/state/cos-decisions.json (INBOX_STATE_DIR in tests).
"""
from __future__ import annotations

import contextlib
import hashlib
from datetime import timedelta
import os
import re
import threading
import time
from typing import Any

import inbox
import inbox_format as fmt

FILE = "cos-decisions.json"
KEY_PREFIX = "o:"
MAX_OPTIONS = 6
TASK_RE = re.compile(r"rt-[0-9a-f]{12}")


def path():
    return inbox.state_dir() / FILE


def load() -> list[dict[str, Any]]:
    data = inbox.load_json(path(), {})
    rows = data.get("decisions") if isinstance(data, dict) else None
    return [d for d in rows or [] if isinstance(d, dict) and d.get("id")]


def save(rows: list[dict[str, Any]]) -> None:
    inbox.write_json(path(), {"decisions": rows[-200:]})


_thread_lock = threading.Lock()
LOCK_STALE_SECONDS = 30


@contextlib.contextmanager
def locked():
    """One writer at a time across threads (the phone server answers from several) and processes (CoS runs `decision
    add` beside it): an exclusive lock file next to the store, taken over when older than LOCK_STALE_SECONDS. Code
    review: a lost update put an answered decision back to open."""
    lock = path().with_name(FILE + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock:
        deadline = time.monotonic() + 10
        while True:
            try:
                os.close(os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                break
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime > LOCK_STALE_SECONDS:
                        lock.unlink()
                        continue
                except OSError:
                    continue
                if time.monotonic() > deadline:
                    raise TimeoutError("cos-decisions.json is locked by another writer")
                time.sleep(0.05)
        try:
            yield
        finally:
            try:
                lock.unlink()
            except OSError:
                pass


def _row(task_id: str) -> dict[str, Any] | None:
    return next((r for r in inbox.ledger_rows() if r.get("id") == task_id), None) if task_id else None


def add(question: str, options: list[str], *, lean: str = "", reason: str = "", context: str = "", task_id: str = "",
        workstream: str = "", record_only: str = "", by: str = "cos") -> dict[str, Any]:
    question = " ".join(str(question or "").split())
    options = [" ".join(str(o).split()) for o in options if str(o).strip()]
    if not question:
        raise ValueError("the question is empty")
    if not 2 <= len(options) <= MAX_OPTIONS:
        raise ValueError(f"give 2 to {MAX_OPTIONS} options")
    letters = inbox.LETTERS[:len(options)]
    lean = lean.strip().strip("()").lower()
    if lean and lean not in letters:
        raise ValueError(f"the lean must be one of {', '.join(letters)}")
    quiet = sorted({c for c in re.findall(r"[a-j]", record_only.lower()) if c in letters})
    if task_id:
        if not TASK_RE.fullmatch(task_id):
            raise ValueError("--task-id must look like rt-0123456789ab")
        row = _row(task_id)
        if row is None:
            raise ValueError(f"no task {task_id} on the ledger")
        workstream = workstream or str(row.get("workstream") or "")
    if workstream and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,60}", workstream):
        raise ValueError("--workstream must be a workstream slug")
    stamp = inbox.iso(inbox.now())
    did = "cd-" + hashlib.sha256(f"{stamp}|{question}".encode()).hexdigest()[:10]
    entry = {"id": did, "raised_at": stamp, "by": by, "question": question, "options": options, "lean": lean,
             "reason": " ".join(reason.split()), "context": " ".join(context.split()), "task_id": task_id,
             "workstream": workstream, "record_only": quiet, "status": "open"}
    with locked():
        rows = load()
        # Asked again with the same question: the open one stands, so `add` can never close a decision (code review:
        # a worker running `add` would otherwise settle CoS's open decision as "asked again").
        same = next((d for d in rows if d.get("status") == "open" and d.get("question") == question), None)
        if same:
            return same
        rows.append(entry)
        save(rows)
    inbox.log(f"decision {did} added ({'task ' + task_id if task_id else 'no task'})")
    return entry


def _finish(did: str, **fields: Any) -> dict[str, Any] | None:
    with locked():
        rows = load()
        hit = next((d for d in rows if d.get("id") == did), None)
        if hit is None or hit.get("status") != "open":
            return None
        hit.update(fields)
        save(rows)
        return hit


def close(did: str, reason: str = "", by: str = "cos") -> dict[str, Any] | None:
    return _finish(did, status="closed", closed_at=inbox.iso(inbox.now()), closed_by=by,
                   closed_why=" ".join(reason.split())[:200])


def mark_answered(did: str, answer: str, via: str) -> dict[str, Any] | None:
    return _finish(did, status="answered", answered_at=inbox.iso(inbox.now()), answered_via=via,
                   answer=" ".join(str(answer).split())[:300])


def _names_it(text: Any, entry: dict[str, Any]) -> bool:
    low = " ".join(str(text or "").split()).lower()
    return bool(low) and (str(entry.get("question") or "").lower() in low or str(entry["id"]) in low)


def settled_why(entry: dict[str, Any], led: Any) -> str:
    """Why an open decision no longer waits: a steer on its task, or a continuation of it, after it was raised that
    carries this decision (its question or id; every inbox answer does). Any other steer on the task, such as the
    answer to the task's own worker question, settles nothing (code review). CoS closes one answered in chat with
    `inbox.py decision close`."""
    task_id = str(entry.get("task_id") or "")
    row = led.by_id.get(task_id) if task_id else None
    if row is None:
        return ""
    import inbox_closure  # noqa: PLC0415
    raised = inbox.parse_time(entry.get("raised_at"))
    for steer in row.get("pending_steers") or []:
        if (isinstance(steer, dict) and not steer.get("dropped_at") and inbox.parse_time(steer.get("queued_at")) > raised
                and _names_it(steer.get("text"), entry)):
            return "a steer with the owner's pick reached its task"
    for member in led.descendants(task_id):
        if inbox_closure.row_time(member) > raised and _names_it(member.get("prompt"), entry):
            return f"continued as {member['id']} with the owner's pick"
    return ""


def item(entry: dict[str, Any], row: dict[str, Any] | None) -> dict[str, Any]:
    slug = str(entry.get("workstream") or "")
    name = inbox.owner_tabs.owner_name(slug) if slug else "CoS"
    at = inbox.parse_time(entry.get("raised_at"))
    status = str((row or {}).get("status") or "")
    task_id = str(entry.get("task_id") or "")
    live = status in inbox.LIVE_ROW
    question = str(entry.get("question") or "")
    reason = str(entry.get("reason") or "")
    options = []
    for index, text in enumerate([str(o) for o in entry.get("options") or []][:len(inbox.LETTERS)]):
        letter = inbox.LETTERS[index]
        label, sentence = inbox.option_parts(text)
        quiet = letter in (entry.get("record_only") or [])
        reply = f'The owner\'s pick on "{question}": ({letter}) {label}. {sentence}'
        lean = letter == entry.get("lean")
        options.append({"letter": letter, "label": fmt.plain_label(label), "sentence": inbox.plain(sentence),
                        "reply": reply, "record_only": quiet, "default": False, "lean": lean,
                        "body": inbox.shown(sentence), "reason": inbox.plain(reason) if lean else "",
                        "owner_only": False, "needs_work": not quiet})
    context = str(entry.get("context") or "")
    lean_line = ""
    if entry.get("lean"):
        lean_line = f"CoS leans ({entry['lean']})" + (f": {reason}" if reason else ".")
    where = (f"Your pick goes to the {name} task as a steer" + (" and continues it." if task_id and not live else ".")
             if task_id else "Your pick is recorded as a ruling and goes to CoS.")
    body = inbox.shown("\n\n".join(x for x in (context, lean_line, where) if x))
    # The opened card carries the task's whole report under CoS's own framing, so it holds enough detail to decide.
    report = inbox.report_detail(str((row or {}).get("summary") or "")) if task_id and row else ""
    if report:
        body += "\n\n**The worker's report:**\n\n" + report
    version = hashlib.sha256(f"{entry['id']}|{entry.get('options')}|{entry.get('lean')}".encode()).hexdigest()[:12]
    return {
        "key": KEY_PREFIX + entry["id"], "kind": "ruling", "task_id": task_id or None, "qid": "",
        "decision_id": entry["id"], "workstream": slug, "workstream_name": name,
        "summary": f"{name} {inbox.KIND_WORDS['ruling']}: {inbox.sentence_case(inbox.plain(question))}",
        "context": inbox.plain(context), "at": inbox.iso(at), "age": inbox.age_label(at),
        "state": f"task {status}" if task_id else "raised by CoS", "tab": "",
        "continues": bool(task_id) and not live, "options": options, "version": version,
        "note": "Raised by CoS.", "section": "needs_you",
        "situation": fmt.sentences(fmt.second_person(inbox.plain(context)), 2) or inbox.plain(question),
        "body": body, "title": inbox.plain(question),
        "actions": [inbox._action(*inbox.SNOOZE)], "composer": {"enabled": True, "hint": "Answer in your own words"},
        "swipe": {"dismiss": True, "later": True}, "links": [],
    }


def open_items(led: Any, folded: dict[str, int], answered: dict[str, str]) -> list[dict[str, Any]]:
    """Every open decision, however old: it stays until answered, closed by CoS, or settled by its task (code review:
    "every open owner decision shows")."""
    out = []
    for entry in load():
        if entry.get("status") != "open" or KEY_PREFIX + entry["id"] in answered:
            continue
        if settled_why(entry, led):
            folded["closed"] = folded.get("closed", 0) + 1
            continue
        out.append(item(entry, led.by_id.get(str(entry.get("task_id") or ""))))
    return out


def option_labels(hours: float = 24) -> list[set[str]]:
    """Option labels of decisions open now or settled in the last `hours`, so the same ask parsed from CoS chat
    (inbox_more.cos_asks) is not shown twice, and never comes back once its decision is answered (a chat ask used to
    reappear beside its answered decision)."""
    since = inbox.now() - timedelta(hours=hours)
    return [{inbox.option_parts(str(o))[0].lower() for o in d.get("options") or []}
            for d in load() if d.get("status") == "open"
            or inbox.parse_time(d.get("answered_at") or d.get("closed_at")) > since]

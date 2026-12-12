#!/usr/bin/env python3
"""inbox_closure.py: when a worker question or a follow-up step has stopped waiting on the owner.

Older decisions that were already made must not show as open. Answers the owner gives in CoS chat reach workers as steers on continuation rows or as record-only
notes, and neither marked the ask-cos question answered; follow-ups from finished tasks never closed at all. These
rules decide what is still open. ``inbox.collect`` reads them live, so the CoS list and the phone page agree at
once, and ``inbox.py sweep --apply`` (each command-center tick) writes the outcome back, so the ledger, the CoS
Review feed and the to-do list agree too.

A question counts as answered when, after it was asked:

  1. any steer, record-only note or other answer lands on its row (``pending_steers`` not dropped, ``decisions``
     recorded by CoS, Launchpad or a steer, ``owner_answered_at``, or a later question on the same row answered by
     a steer);
  2. a continuation of its row starts (a steer on a finished or blocked row, or a CoS dispatch with
     --continuation-of); a sibling continuation of the same parent carries other work and answers nothing;
  3. its row finished done or cancelled after the question (the worker went on with its default and ended), or
     its row is finished (done, failed or cancelled; never deferred, which waits to resume) and a later done task
     on the same workstream says in its report that this task's step was done (``says_done``).

  On a finished task, a question still open after these rules shows for FINISHED_ASK_HOURS (12) and then folds
  (inbox.collect: a "needs you" many hours old is a bug). On a task that finished done or was cancelled it folds at once while an open to-do carries the task's step:
  the to-do list is where it waits. Folding writes nothing: `inbox.py reopen <task>:<q>` shows it again for 12 hours. A
  closed question to-do is no evidence of an answer: owner_action_capture closes those itself when a task ends.

  Rule 3 never applies while the finished task's report still says the owner picks (``report_still_asks``: a
  "Follow-up:" line naming the question, as in "(q1)", or one where the owner picks, decides or says which, or an
  "Options: (a) ... Lean:" block). Two questions that finished on their
  defaults, with reports that said the owner still picks, were once closed by the sweep. A later done task on a busy workstream
  is no answer either: it has to say so (rule 3, second half).

A follow-up step closes when:

  1. the owner says it is done (``inbox.py done <n>`` in CoS, or Dismiss on the phone card), or the CoS Review
     feed already holds a complete or skip for it;
  2. a continuation of its own task starts after it, or a later done report on the workstream names its task in a
     sentence that says it was done and does not say it is still open (shared topic words prove nothing: reports
     on one workstream share them whether or not the step happened);
  3. it is older than FOLLOWUP_STALE_HOURS and the workstream has moved on (a later task there finished done);
  4. every to-do captured for the task's follow-up steps (owner_action_capture.py, source_ref
     ``switchboard://owner-action/<task>/followup/...``) is closed: the owner ticked it off on the list or CoS closed it
     (older items already dealt with must leave "needs you").

A CoS Review ruling, go ask, blocked or failed report closes when:

  1. the CoS Review actions hold a complete or skip for it;
  2. a steer, CoS or Launchpad ruling or owner answer lands on its task after it was raised;
  3. a continuation of its task starts after it;
  4. its own task has finished and a later done task on the workstream says in its report that this task's step
     was done (``says_done``). This one only folds it from view; the sweep never writes it back. A later task that
     merely finished on the same workstream settles nothing.

Supplemental rows (a second worker beside a live one) never count: they answer nothing.
Environment: SWITCHBOARD_FOLLOWUP_STALE_HOURS (48).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

FINISHED = {"done", "failed", "cancelled"}   # deferred waits to resume, so its question still stands
SETTLED_ON_FINISH = {"done", "cancelled"}    # finished after the question: the worker took its default
STALE_HOURS = float(os.environ.get("SWITCHBOARD_FOLLOWUP_STALE_HOURS") or 48)
DONE_WORDS = re.compile(r"\b(?:done|closed|finished|completed|resolved|settled|handled|applied|ran|went up|is live|"
                        r"now live|set up|turned on|is on|confirmed|superseded)\b", re.I)
OPEN_WORDS = re.compile(r"\b(?:still|pending|waiting|waits|open|not yet|needs?|remains?|until|once|when|if|"
                        r"left|next)\b", re.I)
DECIDERS = ("cos", "launchpad")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SWEEP_PREFIX = "Closed by the inbox sweep"
# `inbox.py close`: CoS settles a question on a finished task with no answer and no worker. Like the
# sweep's close, it never counts as an answer that settles the task's other questions.
COS_CLOSE_PREFIX = "Closed by CoS"
NO_ANSWER_PREFIXES = (SWEEP_PREFIX, COS_CLOSE_PREFIX)



def parse_time(value: Any) -> datetime:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return EPOCH


def row_time(row: dict[str, Any]) -> datetime:
    """When a row started: created_at, else its first attempt, else EPOCH (never 'after' anything)."""
    for key in ("created_at", "attempt_began_at", "launched_at", "started_at"):
        stamp = parse_time(row.get(key))
        if stamp > EPOCH:
            return stamp
    return EPOCH


def row_end(row: dict[str, Any]) -> datetime:
    for key in ("finished_at", "updated_at"):
        stamp = parse_time(row.get(key))
        if stamp > EPOCH:
            return stamp
    return row_time(row)


@dataclass
class Ledger:
    rows: list[dict[str, Any]]
    by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    children: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    by_ws: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.rows = [r for r in self.rows if isinstance(r, dict) and r.get("id")]
        self.by_id = {str(r["id"]): r for r in self.rows}
        for row in self.rows:
            if row.get("continuation_of") and not row.get("supplemental"):
                self.children.setdefault(str(row["continuation_of"]), []).append(row)
            self.by_ws.setdefault(str(row.get("workstream") or ""), []).append(row)

    def chain(self, task_id: str) -> list[dict[str, Any]]:
        """Every row in the task's continuation chain: up to the root, then all descendants."""
        root, seen = self.by_id.get(task_id), set()
        while root and root.get("continuation_of") and not root.get("supplemental") and root["id"] not in seen:
            seen.add(root["id"])
            parent = self.by_id.get(str(root["continuation_of"]))
            if not parent:
                break
            root = parent
        if not root:
            return []
        return [root, *self.descendants(str(root["id"]))]

    def descendants(self, task_id: str) -> list[dict[str, Any]]:
        """Continuations of this task, of those, and so on (never its siblings)."""
        out, stack, seen = [], list(self.children.get(task_id, [])), {task_id}
        while stack:
            row = stack.pop()
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            out.append(row)
            stack.extend(self.children.get(str(row["id"]), []))
        return out


# --- questions ------------------------------------------------------------------------------------------------------

def _owner_decision(entry: dict[str, Any]) -> bool:
    """A ruling CoS, Launchpad or a steer recorded. ``annotate`` writes by "owner" when a caller names nobody, so a
    worker annotating its own row would pass a looser check: only these named recorders count."""
    by = str(entry.get("by") or "").strip().lower()
    return by in DECIDERS or by.startswith(("the owner via ", "dispatch:"))


def question_closed(row: dict[str, Any], question: dict[str, Any], ledger: Ledger) -> str:
    """Why an open question is no longer waiting on the owner, or '' when it is."""
    if not isinstance(question, dict) or question.get("answered"):
        return ""
    asked = parse_time(question.get("asked_at"))
    if asked <= EPOCH:
        return ""
    for steer in row.get("pending_steers") or []:
        if isinstance(steer, dict) and not steer.get("dropped_at") and parse_time(steer.get("queued_at")) > asked:
            return f"a steer reached this task after the question ({parse_time(steer.get('queued_at')):%b %d})"
    for decision in row.get("decisions") or []:
        if isinstance(decision, dict) and _owner_decision(decision) and parse_time(decision.get("at")) > asked:
            return f"a ruling was recorded on this task after the question ({parse_time(decision.get('at')):%b %d})"
    if parse_time(row.get("owner_answered_at")) > asked:
        return "the owner answered this task after the question"
    for other in row.get("worker_questions") or []:
        if (isinstance(other, dict) and other is not question and other.get("answered") and not other.get("auto_answer")
                and not str(other.get("answer") or "").startswith(NO_ANSWER_PREFIXES)
                and parse_time(other.get("answered_at")) > asked):
            return f"a later answer on this task ({other.get('id')}) came after the question"
    task_id = str(row.get("id") or "")
    # This row's own continuations only: a sibling under the same parent carries other work (code review).
    for member in ledger.descendants(task_id):
        if row_time(member) > asked:
            return f"continued as {member['id']} after the question"
    status = str(row.get("status") or "")
    if status in FINISHED and status != "cancelled" and report_still_asks(row, question):
        # the report the task finished with still says the owner picks, so finishing on the
        # default settled nothing. Only a steer, a ruling, an answer or a continuation (above) closes it.
        return ""
    if status in SETTLED_ON_FINISH and row_end(row) > asked:
        # a worker never waits
        # on ask-cos.sh, it goes on with its default. A task that then finished done or was cancelled has nothing
        # left to answer; a steer on it would only start a continuation. Failed stays open: a retry may need it.
        return f"the task finished ({status}) after the question, on its default"
    if status in FINISHED:
        later = later_report_done(row, ledger, asked)
        if later:
            return f"the task finished and a later {row.get('workstream')} task ({later}) says it is done"
    return ""


# A "Follow-up:" sentence of a report: from the label to its first sentence end, the next label, a line break or the
# resume line (the next sentence is often "Worked around: ..." and says nothing about the owner).
# The sentence end is case-sensitive (code review): under re.I "4 p.m. and picks" ended at "p.m.".
FOLLOWUP_SEG = re.compile(r"Follow-up:\s*(.+?)(?=Follow-up:|\s⏎\s|\n|claude --resume|[.!?](?:\s+(?-i:[A-Z])|\s*$)|$)",
                          re.I | re.S)
OWNER_SUBJECT = re.compile(r"\b(?:the owner|{{OWNER_FIRST}}|you)\b", re.I)
# Choice verbs only: "loads the extension; guardrail rule 18" or "checks the page looks ok" is a step, not a pick.
OWNER_PICKS = re.compile(r"\b(?:picks?|decides?|chooses?|says? (?:which|whether|who|when|how|what|if)|"
                         r"answers? q\d+|approves?|gives the go|says go)\b", re.I)
OPTIONS_BLOCK = re.compile(r"\bOptions:\s*\(a\).*?\bLean\b", re.I | re.S)


def report_still_asks(row: dict[str, Any], question: dict[str, Any] | None = None) -> bool:
    """The task's report still says the owner picks: a Follow-up line that names the question ("(q1)"), a Follow-up
    line where the owner picks, decides or says which, or an "Options: (a) ... Lean:" block. A row with no report
    (still running) answers False: its question is open anyway."""
    report = str(row.get("summary") or "")
    if not report:
        return False
    qid = str((question or {}).get("id") or "")
    for match in FOLLOWUP_SEG.finditer(report):
        seg = match.group(1)
        if qid and re.search(rf"\b{re.escape(qid)}\b", seg):
            return True
        if OWNER_SUBJECT.search(seg) and OWNER_PICKS.search(seg):
            return True
    return bool(OPTIONS_BLOCK.search(report))


def later_report_done(row: dict[str, Any], ledger: "Ledger", since: datetime) -> str:
    """The id of a later done task on the row's workstream whose report says this task's step was done, or ''.
    Merely finishing later on the same workstream proves nothing: busy workstreams finish a task an hour."""
    task_id = str(row.get("id") or "")
    slug = str(row.get("workstream") or "")
    if not task_id or not slug:
        return ""
    for later in sorted(ledger.by_ws.get(slug, []), key=row_time):
        if (later["id"] != task_id and not later.get("supplemental") and str(later.get("status") or "") == "done"
                and row_time(later) > since and says_done(str(later.get("summary") or ""), task_id)):
            return str(later["id"])
    return ""


def on_todo_list(task_id: str, todos: list[dict[str, Any]] | None) -> bool:
    """An open to-do carries this task's step for the owner (a captured question or follow-up)."""
    if not task_id or not todos:
        return False
    prefix = f"{TODO_REF_PREFIX}{task_id}/"
    return any(isinstance(t, dict) and str(t.get("source_ref") or "").startswith(prefix)
               and str(t.get("status") or "").strip().lower() not in TODO_CLOSED for t in todos)


def open_questions(row: dict[str, Any], ledger: Ledger) -> list[dict[str, Any]]:
    return [q for q in row.get("worker_questions") or []
            if isinstance(q, dict) and not q.get("answered") and not question_closed(row, q, ledger)]


# --- follow-ups -----------------------------------------------------------------------------------------------------

def review_record(actions: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
    """A complete or skip in cos-review-actions.json that covers this feed item, recorded after it was raised."""
    records = actions.get("items") if isinstance(actions, dict) and isinstance(actions.get("items"), dict) else {}
    raised = parse_time(item.get("updated_at"))
    task_id = str(item.get("task_id") or "")
    for key, scope_ok in ((str(item.get("id") or ""), True), (f"task:{task_id}", False)):
        rec = records.get(key)
        if not isinstance(rec, dict) or rec.get("action") not in {"complete", "skip"}:
            continue
        if not scope_ok and rec.get("scope") != "task":
            continue
        if parse_time(rec.get("at")) >= raised:
            return rec
    return None


def says_done(report: str, task_id: str) -> bool:
    """The report names the task in a sentence that says it was done, and nothing in that sentence says the step is
    still open ("the rt-x follow-up is still open" names it too)."""
    for sentence in re.split(r"(?<=[.!?])\s+|\s⏎\s|\n", report):
        if task_id in sentence and DONE_WORDS.search(sentence) and not OPEN_WORDS.search(sentence):
            return True
    return False


TODO_REF_PREFIX = "switchboard://owner-action/"
TODO_CLOSED = {"done", "dropped", "cancelled", "canceled", "completed"}


def followup_todos_closed(task_id: str, todos: list[dict[str, Any]] | None) -> bool:
    """The task has at least one captured follow-up to-do and every one of them is closed."""
    if not task_id or not todos:
        return False
    prefix = f"{TODO_REF_PREFIX}{task_id}/followup/"
    mine = [t for t in todos if isinstance(t, dict) and str(t.get("source_ref") or "").startswith(prefix)]
    return bool(mine) and all(str(t.get("status") or "").strip().lower() in TODO_CLOSED for t in mine)


def followup_closed(item: dict[str, Any], ledger: Ledger, actions: dict[str, Any] | None = None,
                    now: datetime | None = None, todos: list[dict[str, Any]] | None = None) -> str:
    """Why a follow-up feed item is no longer the owner's to do, or '' when it is. `todos`: the owner's to-do items
    (rule 4); None skips that rule."""
    now = now or datetime.now(timezone.utc)
    rec = review_record(actions or {}, item)
    if rec:
        by = str(rec.get("by") or "the owner")
        return f"{'dismissed' if rec.get('action') == 'complete' else 'skipped'} by {by}" + (
            f": {rec['reason']}" if rec.get("reason") else "")
    task_id = str(item.get("task_id") or "")
    if followup_todos_closed(task_id, todos):
        return "its to-do is done"
    row = ledger.by_id.get(task_id)
    if row is None:
        return ""
    raised = max(parse_time(item.get("updated_at")), row_end(row))
    # Only this task's own continuations: a sibling in the chain carries other work (photo picks,
    # is a sibling of the Netfirms transfer step).
    for member in ledger.descendants(task_id):
        if row_time(member) > raised:
            return f"continued as {member['id']}"
    slug = str(row.get("workstream") or "")
    later_done = [r for r in ledger.by_ws.get(slug, []) if r["id"] != task_id and not r.get("supplemental")
                  and str(r.get("status") or "") == "done" and row_time(r) > raised]
    for later in sorted(later_done, key=row_time):
        # The report only. A later prompt often names a task for context alone (a phone DNS fix once
        # named the Inbox app task while that task still had a check open), so a prompt proves nothing.
        if task_id and says_done(str(later.get("summary") or ""), task_id):
            return f"a later report ({later['id']}) says it is done"
    if now - parse_time(item.get("updated_at")) > timedelta(hours=STALE_HOURS) and later_done:
        newest = max(later_done, key=row_time)
        return f"older than {STALE_HOURS:g} h and {slug} has moved on ({newest['id']} done since)"
    return ""


# --- rulings, go asks, blocked and failed reports -------------------------------------------------

def ruling_closed(item: dict[str, Any], ledger: Ledger, actions: dict[str, Any] | None = None) -> str:
    """Why a CoS Review ruling, go ask, blocked or failed item no longer waits on the owner, or '' when it does.
    Answered in CoS chat (a steer or a recorded ruling), continued, or settled by a later finished task's report."""
    rec = review_record(actions or {}, item)
    if rec:
        return f"{'closed' if rec.get('action') == 'complete' else 'skipped'} in CoS Review"
    task_id = str(item.get("task_id") or "")
    row = ledger.by_id.get(task_id)
    if row is None:
        return ""
    raised = parse_time(item.get("updated_at"))
    if raised <= EPOCH:
        return ""
    for steer in row.get("pending_steers") or []:
        if isinstance(steer, dict) and not steer.get("dropped_at") and parse_time(steer.get("queued_at")) > raised:
            return "a steer reached the task after it"
    for decision in row.get("decisions") or []:
        if isinstance(decision, dict) and _owner_decision(decision) and parse_time(decision.get("at")) > raised:
            return "a ruling was recorded on the task after it"
    if parse_time(row.get("owner_answered_at")) > raised:
        return "the owner answered the task after it"
    for member in ledger.descendants(task_id):
        if row_time(member) > raised:
            return f"continued as {member['id']}"
    # Weaker evidence, shown folded but never written back by the sweep (code review): the item's own task has
    # finished and a later task on the workstream started after it and finished done, the same test a question on a
    # finished task gets. A task still blocked or running keeps its ruling whatever else finishes on the workstream.
    if str(row.get("status") or "") not in FINISHED:
        return ""
    later = later_report_done(row, ledger, raised)
    if later:
        return f"{SUPERSEDED_PREFIX} ({later}) says it is done"
    return ""


SUPERSEDED_PREFIX = "superseded: a later task on the workstream"


def ruling_settled_for_good(reason: str) -> bool:
    """A steer, ruling, answer, continuation or CoS Review record: the sweep may write it back. Supersession only folds."""
    return bool(reason) and not reason.startswith(SUPERSEDED_PREFIX)


# --- decisions left in a finished task's report ---------------------------------------------------------------------
# Decisions CoS showed were not reaching Needs you. A report with "Options a/b/c, Lean a, Follow-up: the owner picks
# a, b or c and says go" reached the feed as a follow-up, and follow-ups are the owner's steps, folded under "on your
# to-do list".
# A follow-up that is a decision is an ask: it shows in Needs you, never folds by age or by its to-do, and closes only
# when it is answered (a pick, a steer, a continuation, a CoS ruling, a CoS Review record or its to-do ticked off), the
# owner dismisses it, or a later report says it was done. A decision the follow-up itself defers to a later date or
# to after the trip stays a step until then.

MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                      "dec"), 1)}
MONTH_DAY = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+(\d{1,2})\b")
DEFER_DATE = re.compile(r"\b(?:after|on or after|not before)\s+"
                        r"(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?" + MONTH_DAY, re.I)
DEFER_HOME = re.compile(r"\b(?:after (?:the|their|your) trip|(?:once|when|after) (?:they are|they're|you're|you are|"
                        r"they get|you get|they're back|you're back) (?:home|back)|(?:once|when|after) (?:home|back home))\b",
                        re.I)
QUESTION_REF = re.compile(r"\(q\d+\)|\bq\d+\b")


def _away() -> bool:
    """Travel mode is on: "after the trip" is still ahead. Once home it is a live decision."""
    try:
        import review_surface  # noqa: PLC0415
        return review_surface.travel_mode_on()
    except Exception:  # noqa: BLE001
        return False


def deferred(step: str, now: datetime | None = None) -> bool:
    """The step's own words put the decision later: "decides after Dec 27", "after the trip"."""
    now = now or datetime.now(timezone.utc)
    if DEFER_HOME.search(step) and _away():
        return True
    for match in DEFER_DATE.finditer(step):
        month, day = MONTHS[match.group(1).lower()[:3]], int(match.group(2))
        try:
            when = datetime(now.year, month, day, tzinfo=timezone.utc)
        except ValueError:
            continue
        if when < now - timedelta(days=180):     # "after Jan 4" said in December
            when = when.replace(year=now.year + 1)
        if when > now:
            return True
    return False


def followup_decision(item: dict[str, Any], now: datetime | None = None) -> bool:
    """A follow-up feed item that is the owner's decision, not a step: the owner picks, decides, approves or says
    which (or answers a named question), or the report carries an "Options: (a) ... Lean:" block. Owner steps only."""
    if str(item.get("waits_on") or "owner") not in ("owner", ""):
        return False
    step = str(item.get("summary") or item.get("title") or "")
    if not OWNER_SUBJECT.search(step) or deferred(step, now):
        return False
    if OWNER_PICKS.search(step):
        return True
    return bool(OPTIONS_BLOCK.search(str(item.get("report_markdown") or "")))


DEADLINE_TIME = re.compile(r"\bby (?:\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?|noon|midnight|tonight|today|end of (?:the )?day)\b",
                           re.I)
DEADLINE_DATE = re.compile(r"\bby\b[^.;\n]{0,30}?\b" + MONTH_DAY, re.I)
WEEKDAY = re.compile(r"\b(mon|tue|wed|thu|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?\b", re.I)


def deadline_passed(step: str, raised: datetime, now: datetime | None = None) -> bool:
    """The step names its own deadline and it has gone: "by 4 PM PT" (same day: a day after it was raised) or
    "by Dec 14" (the end of that day, a day's grace for zones)."""
    now = now or datetime.now(timezone.utc)
    dates = list(DEADLINE_DATE.finditer(step))
    if raised > EPOCH and not dates and DEADLINE_TIME.search(step):
        day = WEEKDAY.search(step[DEADLINE_TIME.search(step).start():])
        wait = 1
        if day:   # "by 5 PM Friday": the next Friday on or after the day it was raised
            wanted = ("mon", "tue", "wed", "thu", "fri", "sat", "sun").index(day.group(1).lower())
            wait = (wanted - raised.weekday()) % 7 + 1
        if now > raised + timedelta(days=wait):
            return True
    for match in dates:
        try:
            when = datetime(raised.year if raised > EPOCH else now.year, MONTHS[match.group(1).lower()[:3]],
                            int(match.group(2)), tzinfo=timezone.utc)
        except ValueError:
            continue
        if raised > EPOCH and when < raised - timedelta(days=180):
            when = when.replace(year=when.year + 1)
        if now > when + timedelta(days=2):
            return True
    return False


def step_todos_closed(task_id: str, todos: list[dict[str, Any]] | None) -> bool:
    """Every to-do that carries the task's step (its own id, or an owner-action ref other than a question, which
    owner_action_capture closes by itself when a task ends) exists and is closed: the owner or CoS settled it."""
    if not task_id or not todos:
        return False
    prefix = f"{TODO_REF_PREFIX}{task_id}/"
    mine = [t for t in todos if isinstance(t, dict) and (
        str(t.get("source_ref") or "") == task_id or (str(t.get("source_ref") or "").startswith(prefix)
                                                      and "/question/" not in str(t.get("source_ref") or "")))]
    return bool(mine) and all(str(t.get("status") or "").strip().lower() in TODO_CLOSED for t in mine)


def decision_closed(item: dict[str, Any], ledger: Ledger, actions: dict[str, Any] | None = None,
                    todos: list[dict[str, Any]] | None = None, now: datetime | None = None) -> str:
    """Why a decision follow-up is no longer waiting on the owner, or ''. Answers and records only, plus a deadline
    the step itself names: no age rule."""
    rec = review_record(actions or {}, item)
    if rec:
        by = str(rec.get("by") or "the owner")
        return f"{'dismissed' if rec.get('action') == 'complete' else 'skipped'} by {by}" + (
            f": {rec['reason']}" if rec.get("reason") else "")
    task_id = str(item.get("task_id") or "")
    if followup_todos_closed(task_id, todos) or step_todos_closed(task_id, todos):
        return "its to-do is done"
    if deadline_passed(str(item.get("summary") or ""), parse_time(item.get("updated_at")), now):
        return "its deadline passed"
    row = ledger.by_id.get(task_id)
    if row is None:
        return ""
    raised = max(parse_time(item.get("updated_at")), row_end(row))
    for steer in row.get("pending_steers") or []:
        if isinstance(steer, dict) and not steer.get("dropped_at") and parse_time(steer.get("queued_at")) > raised:
            return "a steer reached the task after it"
    for decision in row.get("decisions") or []:
        if isinstance(decision, dict) and _owner_decision(decision) and parse_time(decision.get("at")) > raised:
            return "a ruling was recorded on the task after it"
    if parse_time(row.get("owner_answered_at")) > raised:
        return "the owner answered the task after it"
    for member in ledger.descendants(task_id):
        if row_time(member) > raised:
            return f"continued as {member['id']}"
    later = later_report_done(row, ledger, raised)
    if later:
        return f"a later report ({later}) says it is done"
    return ""


def report_offers_pick(row: dict[str, Any]) -> bool:
    """Stricter than report_still_asks: the report puts a pick to the owner (an "Options: (a) ... Lean:" block, or a
    Follow-up where the owner picks, decides, approves or says which). A Follow-up that only names the question while
    the owner does a step ("the owner runs the export ... (q1)") is a step: it waits on the to-do list."""
    report = str(row.get("summary") or "")
    if OPTIONS_BLOCK.search(report):
        return True
    return any(OWNER_SUBJECT.search(m.group(1)) and OWNER_PICKS.search(m.group(1)) and not deferred(m.group(1))
               for m in FOLLOWUP_SEG.finditer(report))

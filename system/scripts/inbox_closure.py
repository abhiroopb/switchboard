#!/usr/bin/env python3
"""inbox_closure.py: when a worker question or a follow-up step has stopped waiting on the owner.

rt-0e76a278cda6: the phone inbox showed many older decisions that were already made. Answers the owner gives in CoS
chat reach workers as steers on continuation rows or as record-only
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
  3. its row is finished (done, failed or cancelled; never deferred, which waits to resume) and a later task on
     the same workstream started after the question and finished done.

A follow-up step closes when:

  1. the owner says it is done (``inbox.py done <n>`` in CoS, or Dismiss on the phone card), or the CoS Review
     feed already holds a complete or skip for it;
  2. a continuation of its own task starts after it, or a later done report on the workstream names its task in a
     sentence that says it was done and does not say it is still open (shared topic words prove nothing: reports
     on one workstream share them whether or not the step happened);
  3. it is older than FOLLOWUP_STALE_HOURS and the workstream has moved on (a later task there finished done).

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
STALE_HOURS = float(os.environ.get("SWITCHBOARD_FOLLOWUP_STALE_HOURS") or 48)
DONE_WORDS = re.compile(r"\b(?:done|closed|finished|completed|resolved|settled|handled|applied|ran|went up|is live|"
                        r"now live|set up|turned on|is on|confirmed|superseded)\b", re.I)
OPEN_WORDS = re.compile(r"\b(?:still|pending|waiting|waits|open|not yet|needs?|remains?|until|once|when|if|"
                        r"left|next)\b", re.I)
DECIDERS = ("cos", "launchpad")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SWEEP_PREFIX = "Closed by the inbox sweep"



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
                and not str(other.get("answer") or "").startswith(SWEEP_PREFIX)
                and parse_time(other.get("answered_at")) > asked):
            return f"a later answer on this task ({other.get('id')}) came after the question"
    task_id = str(row.get("id") or "")
    # This row's own continuations only: a sibling under the same parent carries other work (code review).
    for member in ledger.descendants(task_id):
        if row_time(member) > asked:
            return f"continued as {member['id']} after the question"
    if str(row.get("status") or "") in FINISHED:
        slug = str(row.get("workstream") or "")
        later = [r for r in ledger.by_ws.get(slug, []) if r["id"] != task_id and not r.get("supplemental")
                 and str(r.get("status") or "") == "done" and row_time(r) > asked]
        if slug and later:
            newest = max(later, key=row_time)
            return f"the task finished and a later {slug} task ({newest['id']}) superseded it"
    return ""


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


def followup_closed(item: dict[str, Any], ledger: Ledger, actions: dict[str, Any] | None = None,
                    now: datetime | None = None) -> str:
    """Why a follow-up feed item is no longer the owner's to do, or '' when it is."""
    now = now or datetime.now(timezone.utc)
    rec = review_record(actions or {}, item)
    if rec:
        by = str(rec.get("by") or "the owner")
        return f"{'dismissed' if rec.get('action') == 'complete' else 'skipped'} by {by}" + (
            f": {rec['reason']}" if rec.get("reason") else "")
    task_id = str(item.get("task_id") or "")
    row = ledger.by_id.get(task_id)
    if row is None:
        return ""
    raised = max(parse_time(item.get("updated_at")), row_end(row))
    # Only this task's own continuations: a sibling in the chain carries other work.
    for member in ledger.descendants(task_id):
        if row_time(member) > raised:
            return f"continued as {member['id']}"
    slug = str(row.get("workstream") or "")
    later_done = [r for r in ledger.by_ws.get(slug, []) if r["id"] != task_id and not r.get("supplemental")
                  and str(r.get("status") or "") == "done" and row_time(r) > raised]
    for later in sorted(later_done, key=row_time):
        # The report only. A later prompt often names a task for context alone while that task's own step is still
        # open, so a prompt proves nothing.
        if task_id and says_done(str(later.get("summary") or ""), task_id):
            return f"a later report ({later['id']}) says it is done"
    if now - parse_time(item.get("updated_at")) > timedelta(hours=STALE_HOURS) and later_done:
        newest = max(later_done, key=row_time)
        return f"older than {STALE_HOURS:g} h and {slug} has moved on ({newest['id']} done since)"
    return ""

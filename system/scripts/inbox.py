#!/usr/bin/env python3
"""inbox.py: the live asks waiting on the owner, as one numbered list in CoS and as cards on the phone inbox page.

The summary and options must be clearly laid out. Every ask therefore has the same shape, in the CoS list and on
the page:

  1. a one-line summary in plain words that names the workstream and what is being decided, with no task ids,
     question ids, paths or code;
  2. the options as separate choices: a bold short label, one sentence, the worker's default or lean marked, and
     the exact reply the choice sends;
  3. context below (kind, age, task state, the worker's tab), folded on the page when long.

Live asks only. Shown: the newest open ask-cos question on a running or blocked task, and the CoS Review feed's
Needs-you rulings, follow-ups, failures and go asks from the last ``LIVE_HOURS`` hours. Folded into one line each:
older items, questions on finished tasks, drafts (sent only on the owner's word in CoS) and tasks stuck in the
queue. Nothing here changes those records; folding is display only.

Commands (CoS runs them; workers never do, guardrail rule 15)::

    python3 system/scripts/inbox.py list            # the numbered list, Markdown for the CoS chat
    python3 system/scripts/inbox.py list --steps    # the same, plus the owner's follow-up steps (folded otherwise)
    python3 system/scripts/inbox.py answer 1a 3b    # send those picks, one steer each
    python3 system/scripts/inbox.py json            # the items as JSON (the page server reads the same)
    python3 system/scripts/inbox.py done 7          # a follow-up step the owner says is done: shows it, asks yes
    python3 system/scripts/inbox.py done 7 --confirm   # after the owner's yes: closes it, its to-do too
    python3 system/scripts/inbox.py sweep [--apply] # settle what a later answer, task or age already closed
    python3 system/scripts/inbox.py reopen rt-x:q1  # a question the sweep closed that the rules now leave open
    python3 system/scripts/inbox.py close rt-x:q2 --reason "<why>"   # a finished task's stale question: no worker
    python3 system/scripts/inbox.py decision add --question "<the question>" --option "Label: sentence" ... \\
        --lean a --reason "<why>" [--task-id rt-x] [--context "..."]   # CoS's own decision (cos_decisions.py)
    python3 system/scripts/inbox.py decision close <id> --reason "<why>"

What still counts as open comes from inbox_closure.py: a question a later steer, ruling, continuation or superseding task
answered, and a follow-up the owner dismissed, a later task covered, or that aged out after its workstream moved
on, never show. `sweep --apply` runs each command-center tick and writes that back to the ledger and the CoS
Review actions.

Codes come from the last ``list``: number = ask, letter = option. ``answer`` re-reads the live state first and
refuses an ask that was answered, finished or changed since the list, so a stale code never sends. Every answer
goes through ``router-dispatch.sh --origin cos --steer`` (``--record-only`` for drop and hold choices, which
start nothing), the same path CoS uses for a typed answer. A steer on a finished task starts a worker to continue
it; the list and the page say so next to that choice.

Environment for tests: INBOX_FEED_FILE, INBOX_STATE_DIR, RUNNING_TASKS_FILE (the ledger), INBOX_DRY_RUN=1 (record
but never steer), INBOX_NOW (an ISO time).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import owner_tabs  # noqa: E402
import inbox_format as fmt  # noqa: E402

LIVE_HOURS = 72
FINISHED_ASK_HOURS = 12   # a finished task's open question shows this long, then folds
SNAPSHOT_MAX_HOURS = 24
LETTERS = "abcdefghij"
LIVE_ROW = {"routing", "queued", "active"}
FINISHED_ROW = {"done", "failed", "cancelled", "deferred"}
ACTIONABLE_KINDS = ("question", "ruling", "blocked", "failed", "go", "followup")
STEP_KINDS = {"followup"}   # the owner's own steps: already on the to-do list, so folded unless asked for
KIND_WORDS = {
    "question": "asks", "ruling": "needs a pick", "blocked": "is blocked and needs a pick", "followup": "has a step for you",
    "failed": "failed", "go": "needs a go or hold", "draft": "has a draft for you to send", "stalled": "is stuck in the queue",
}
# Choices with no work in them: they go as --record-only steers, which answer and record but start nothing.
RECORD_ONLY_RE = re.compile(r"^(drop|hold|veto|do not|don't|no vetoes|skip|leave it|keep (?:it|as|the current)|not needed|wait|no change)\b", re.I)
PLACEHOLDER_RE = re.compile(r"<[^<>\n]{1,40}>")
ID_RE = re.compile(r"\b(?:rt-[0-9a-f]{12}(?:\.a\d+\.[0-9a-f]+)?|q\d+|draft[:-]\d+|workspace:\d+)\b")
STOP_WORDS = {"with", "on", "in", "to", "for", "and", "then", "which", "because", "so", "from", "by", "at", "of",
              "after", "before", "until", "but", "or", "if", "while", "since", "using", "via", "into"}
CODE_RE = re.compile(r"(\d{1,2})\s*([a-j])", re.I)


# --- clock and paths ------------------------------------------------------------------------------------------------

def now() -> datetime:
    forced = os.environ.get("INBOX_NOW")
    return parse_time(forced) if forced else datetime.now(timezone.utc)


def parse_time(value: Any) -> datetime:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return datetime(1970, 1, 1, tzinfo=timezone.utc)


def iso(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def root() -> Path:
    return owner_tabs.REPO_ROOT


STEER_TIMEOUT_S = 180


def state_dir() -> Path:
    return Path(os.environ.get("INBOX_STATE_DIR") or root() / "system" / "state")


def feed_file() -> Path:
    return Path(os.environ.get("INBOX_FEED_FILE") or root() / "system" / "state" / "cos-review-feed.json")


# Windows refuses a read or a rename while another handle holds the file without sharing (Dropbox syncing it, a
# virus scan, another thread's os.replace). These are brief, so both sides retry for about a second before giving up
# (a failed replace after a steer that worked showed "Not delivered", and a resend steered twice).
SHARING_TRIES = 20
SHARING_WAIT_S = 0.05


def _sharing_error(error: OSError) -> bool:
    return isinstance(error, PermissionError) or getattr(error, "winerror", None) in (5, 32, 33)


def load_json(path: Path, default: Any) -> Any:
    for attempt in range(SHARING_TRIES):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except OSError as error:
            if not _sharing_error(error) or attempt == SHARING_TRIES - 1:
                return default
            time.sleep(SHARING_WAIT_S)
        except ValueError:
            return default
    return default


def load_json_strict(path: Path, default: Any) -> Any:
    """Like load_json, but a file that exists and cannot be read raises OSError instead of reading as `default`:
    for callers where "empty" and "unreadable" mean different things (the paired-devices list)."""
    last: OSError | None = None
    for _ in range(SHARING_TRIES):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except OSError as error:
            last = error
            if not _sharing_error(error):
                raise
            time.sleep(SHARING_WAIT_S)
        except ValueError as error:
            raise OSError(f"unreadable JSON in {path.name}") from error
    raise last or OSError(f"could not read {path.name}")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")   # one per thread: the server writes from several
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        for attempt in range(SHARING_TRIES):
            try:
                os.replace(tmp, path)
                return
            except OSError as error:
                if not _sharing_error(error) or attempt == SHARING_TRIES - 1:
                    raise
                time.sleep(SHARING_WAIT_S)
    finally:
        try:
            tmp.unlink()   # gone already after a replace that worked; a failed one never leaves a .tmp behind
        except OSError:
            pass


def log(line: str) -> None:
    # A test sets INBOX_STATE_DIR, and its log lines stay there (a worktree's logs folder links to
    # main's, so a test run wrote made-up swipes into the live inbox.log).
    path = (state_dir() if os.environ.get("INBOX_STATE_DIR") else root() / "system" / "state") / "logs" / "inbox.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{iso(now())} {line}\n")
    except OSError:
        pass


def ledger_rows() -> list[dict[str, Any]]:
    module = owner_tabs._ledger()
    return [t for t in module.load_payload().get("tasks", []) if isinstance(t, dict)]


# --- words ----------------------------------------------------------------------------------------------------------

def age_label(stamp: datetime, at: datetime | None = None) -> str:
    minutes = max(0, int(((at or now()) - stamp).total_seconds() // 60))
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // 1440} days ago"


def plain(text: str) -> str:
    """Summary text with ids, code, paths and links taken out, one line."""
    text = re.sub(r"`[^`]*`", "", str(text or ""))
    # A Markdown link keeps its words (Tab test pass, "[The note](https://...)" read "[The note](").
    text = re.sub(r"\[([^\]\n]{1,200})\]\((?:https?|obsidian|file)://[^)\s]*\)", r"\1", text)
    text = re.sub(r"https?://\S+|obsidian://\S+|file://\S+", "", text)
    text = re.sub(r"(?:[A-Za-z]:)?[\\/]?(?:[\w.~-]+[\\/]){2,}[\w.~-]+", "a file", text)
    text = re.sub(r"\b(?:branch\s+)?task/rt-[0-9a-f]{12}\b", "its branch", text)
    text = re.sub(r"\(\s*(?:rt-[0-9a-f]{12}|q\d+)(?:\s*,\s*(?:rt-[0-9a-f]{12}|q\d+))*\s*\)", "", text)
    text = ID_RE.sub("", text)
    text = re.sub(r"\bclaude --resume \S+", "", text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", " ".join(text.split()))
    return text.strip(" ,;:-")


def first_sentence(text: str, limit: int = 140) -> str:
    text = re.split(r"\s⏎\s|\n|\s\d\)\s", str(text or ""), maxsplit=1)[0]
    text = plain(text)
    match = re.match(r"(.+?[.?!])(?:\s+[A-Z(\"]|$)", text)
    sentence = match.group(1) if match else text
    if len(sentence) > limit:
        cut = sentence[:limit].rsplit(" ", 1)[0].rstrip(" ,;:")
        sentence = cut + "…"
    return sentence


def card_title(text: str, whole: int = 200) -> str:
    """A card title that never stops mid-sentence (the phone used to show titles like "...on the CoS list and the…").
    The whole first sentence when it fits in ``whole`` characters; else its lead before the
    first colon or dash when that names the subject (12 to 90 characters); else the sentence up to its last clause
    break that fits, with no ellipsis."""
    sentence = first_sentence(text, 10_000)
    if len(sentence) <= whole:
        return sentence
    lead = re.match(r"^(.{12,90}?)(?::\s|\s[—–-]\s)", sentence)
    if lead:
        return lead.group(1).strip()
    head = sentence[:whole]
    breaks = [m.start() for m in re.finditer(r"[,;:](?=\s)|\s[—–]\s", head) if m.start() >= 40]
    if breaks:
        return head[:breaks[-1]].strip() + "."
    return head.rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


def asked_sentence(text: str) -> str:
    """The question's own question: its last sentence ending in '?', when short enough, else its first sentence."""
    head = re.split(r"\s⏎\s|\n", str(text or ""), maxsplit=1)[0]
    asks = [q for q in re.findall(r"(?:^|(?<=[.!?]\s))([^.!?]{8,140}\?)", plain(head))]
    if not asks:
        return first_sentence(text)
    ask, lead = asks[-1].strip(), first_sentence(text, 400)
    # A short ask ("When should it run?") keeps the sentence that says what "it" is, when both fit on one line.
    return f"{lead} {ask}" if lead != ask and ask not in lead and len(lead) + len(ask) <= 170 else ask


PRESET_SENTENCES = {
    "retry": "Run the task again.",
    "drop it": "Close it. Nothing more happens.",
    "go": "Go ahead as planned.",
    "dispatch the follow-up": "A worker picks up this step and does what it can.",
    "re-dispatch": "Start the stuck task again.",
}


def sentence_case(text: str) -> str:
    text = text.strip()
    return text[:1].upper() + text[1:] if text else text


def option_parts(text: str) -> tuple[str, str]:
    """(short label, one sentence) for an option. A worker's "Label: sentence" wins; otherwise the label is the
    option's first words up to a joining word, without a leading article."""
    raw = " ".join(str(text or "").split())
    raw = re.sub(r"^\(?[a-j]\)\s*", "", raw)
    raw = re.sub(r"\s*\((?:lean|default|recommended)\)\s*$", "", raw, flags=re.I)
    match = re.match(r"^([^:]{2,40}):\s+(\S.*)$", raw)
    if match and not re.search(r"https?$", match.group(1)):
        label, sentence = match.group(1), match.group(2)
    else:
        words = raw.split()
        picked: list[str] = []
        for word in words:
            bare = word.strip(",;.").lower()
            if picked and (bare in STOP_WORDS or len(picked) >= 5):
                break
            picked.append(word.rstrip(",;"))
            if word.endswith((",", ";")):
                break
        while len(picked) > 1 and picked[0].lower() in ("a", "an", "the"):
            picked = picked[1:]
        label, sentence = " ".join(picked).rstrip("."), raw
    sentence = sentence_case(sentence.rstrip(" ,;"))
    if sentence and sentence[-1] not in ".?!":
        sentence += "."
    return sentence_case(label), sentence


# --- items ----------------------------------------------------------------------------------------------------------

def _option(letter: str, text: str, reply: str, *, record_only: bool = False, default: bool = False,
            lean: bool = False) -> dict[str, Any]:
    label, sentence = option_parts(text)
    sentence = PRESET_SENTENCES.get(label.lower(), sentence)
    return {"letter": letter, "label": label, "sentence": sentence, "reply": reply, "record_only": record_only,
            "default": default, "lean": lean}


def _default_letter(question: dict[str, Any]) -> str:
    default = str(question.get("default") or "").strip()
    match = re.match(r"^\(?([a-j])\)", default) or re.match(r"^([a-j])$", default)
    if match:
        return match.group(1).lower()
    options = [str(o) for o in question.get("options") or []]
    return next((LETTERS[i] for i, o in enumerate(options) if default and o.strip() == default), "")


def _row_state(row: dict[str, Any]) -> str:
    status = str(row.get("status") or "")
    if status in LIVE_ROW:
        return "worker running"
    if status == "blocked":
        return "worker stopped, blocked"
    return f"task {status or 'unknown'}"


def _tab(row: dict[str, Any]) -> str:
    title = str(row.get("tab_title") or "").strip()
    if title:
        return title
    slug = str(row.get("workstream") or "")
    return owner_tabs.owner_title(slug) if slug else ""


def question_item(row: dict[str, Any], question: dict[str, Any], older_open: int) -> dict[str, Any]:
    slug = str(row.get("workstream") or "")
    name = owner_tabs.owner_name(slug) if slug else "A worker"
    asked = parse_time(question.get("asked_at"))
    live = str(row.get("status") or "") in LIVE_ROW
    default = _default_letter(question)
    qid = str(question.get("id") or "")
    options = []
    for index, text in enumerate([str(o) for o in question.get("options") or []][:len(LETTERS)]):
        letter = LETTERS[index]
        label = option_parts(text)[0]
        # The worker holds its own options, so the letter and label name the pick without the whole sentence.
        # A worker permission prompt CoS never got (permission_relay.record_undelivered): the reply is the bare word,
        # which dispatch.py reads as a permission answer and presses the dialog.
        reply = label.strip().lower() if question.get("permission_prompt") and label.strip().lower() in ("allow", "deny") \
            else f"Answer to your question {qid}: ({letter}) {label}" if re.fullmatch(r"q\d+", qid) \
            else f"Answer to your question: ({letter}) {label}"
        options.append(_option(letter, text, reply,
                               record_only=not live and bool(RECORD_ONLY_RE.match(label)), default=letter == default))
    subject = question.get("summary") or asked_sentence(str(question.get("question") or ""))
    context = plain(str(question.get("question") or ""))
    return with_code({
        "key": f"q:{row.get('id')}:{qid}", "kind": "question", "task_id": row.get("id"), "qid": qid,
        "workstream": slug, "workstream_name": name,
        "summary": f"{name} {KIND_WORDS['question']}: {sentence_case(plain(subject))}",
        "context": context, "at": iso(asked), "age": age_label(asked), "state": _row_state(row), "tab": _tab(row),
        "continues": not live, "options": options,
        "version": hashlib.sha256(f"{row.get('attempt_id')}|{qid}|{question.get('asked_at')}".encode()).hexdigest()[:12],
        "note": f"{older_open} earlier question{'s' if older_open != 1 else ''} on this task folded" if older_open else "",
    } | enrich_question(question, live, subject, context), question, live)


def with_code(item: dict[str, Any], question: dict[str, Any], live: bool) -> dict[str, Any]:
    """A code card (ask-cos.sh --code): the site, when the code window closes, and
    a composer for the code. The app counts down from expires_at; the server checks it again on the answer, and the
    answer goes to signin_code.py's one-time hand-off, never into the steer or a record."""
    code = question.get("code")
    if not isinstance(code, dict) or not code.get("site"):
        return item
    expires = parse_time(code.get("expires_at"))
    open_ = live and expires > now()
    item["code"] = {"site": str(code["site"]), "expires_at": iso(expires), "open": open_}
    item["composer"] = {"enabled": open_, "mode": "code", "hint": f"Code for {code['site']}" if open_ else
                        "The code window closed. The worker asks again if it still needs one."}
    return item


IMPERATIVE = {"picks": "Pick", "pick": "Pick", "decides": "Decide", "decide": "Decide", "chooses": "Choose",
              "choose": "Choose", "says": "Say", "say": "Say", "rules": "Rule", "answers": "Answer",
              "approves": "Approve", "oks": "OK", "gives": "Give"}


def decision_title(item: dict[str, Any], row: dict[str, Any] | None = None) -> str:
    """The question a ruling asks, never a sentence lifted from the report (a card once read
    as a step from the report instead of the question). In order: the worker
    question the report names ("(q1)"), or the task's newest question when the report has an Options block; the
    report's own Follow-up line where the owner picks, as an instruction ("Pick how the keys move into the password manager"); a
    sentence ending in '?' before the options; else the options themselves ("Script export, By hand or Hold?")."""
    import inbox_closure  # noqa: PLC0415
    report = str(item.get("report_markdown") or (row or {}).get("summary") or "")
    # Open ones only: an answered question from earlier in the task is about something else (code review).
    questions = [q for q in (row or {}).get("worker_questions") or [] if isinstance(q, dict) and not q.get("answered")]
    for q in reversed(questions):
        if re.search(rf"\({re.escape(str(q.get('id') or ''))}\)", report) or (
                q is questions[-1] and inbox_closure.OPTIONS_BLOCK.search(report)):
            title = q.get("summary") or asked_sentence(str(q.get("question") or ""))
            if title:
                return plain(str(title))
    for match in inbox_closure.FOLLOWUP_SEG.finditer(report):
        seg = re.sub(r"\s*\((?:q\d+|verified[^)]*)\)", "", plain(match.group(1))).strip(" .")
        found = re.match(r"^(?:the owner|{{OWNER_FIRST}}|you)\s+(\w+)\s+(.+)$", seg, re.I)
        if found and found.group(1).lower() in IMPERATIVE and inbox_closure.OWNER_PICKS.search(seg):
            return first_sentence(f"{IMPERATIVE[found.group(1).lower()]} {found.group(2)}")
    head = re.split(r"\bOptions:\s*\(a\)", report, maxsplit=1)[0] if "Options:" in report else ""
    asks = re.findall(r"(?:^|(?<=[.!?]\s))([^.!?]{8,140}\?)", plain(head))
    if asks:
        return asks[-1].strip()
    labels = [option_parts(re.sub(r"^\(?[a-j]\)\s*", "", str(o.get("label") or "")))[0]
              for o in item.get("options") or [] if isinstance(o, dict) and re.match(r"^\(?[a-j]\)", str(o.get("label") or "").strip())]
    if len(labels) >= 2:
        return f"{', '.join(labels[:-1])} or {labels[-1]}?"
    return ""


def feed_item(item: dict[str, Any], row: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """A CoS Review feed item as an inbox item. The feed file is written by scripts any agent could also write, so
    the task's workstream and state come from its ledger row: a feed item whose task has no row, or whose row is in
    another workstream, is dropped (security review)."""
    if row is None:
        return None
    kind = str(item.get("kind") or "")
    slug = str(row.get("workstream") or "")
    if str(item.get("workstream") or slug) != slug:
        return None
    status = str(row.get("status") or "")
    name = owner_tabs.owner_name(slug) if slug else "switchboard"
    at = parse_time(item.get("updated_at"))
    lean = str((item.get("lean") or {}).get("letter") or "") if isinstance(item.get("lean"), dict) else ""
    summary_src = str(item.get("summary") or item.get("title") or "")
    if kind in ("ruling", "blocked"):
        subject = decision_title(item, row) or card_title(summary_src)
    else:
        subject = re.sub(r"^(?:failed|blocked|stalled)\s*:\s*", "", card_title(summary_src), flags=re.I)
    options = []
    if kind == "followup":
        return followup_item(item, row, name, slug, status, at)
    if kind in ACTIONABLE_KINDS:
        letter_index = 0
        for opt in item.get("options") or []:
            if not isinstance(opt, dict):
                continue
            text = str(opt.get("label") or "")
            reply = str(opt.get("reply") or text)
            if PLACEHOLDER_RE.search(reply) or not text.strip():
                continue   # "hold: <why>" needs the owner's own words: the free-text answer covers it
            body = re.sub(rf"^{re.escape(str(item.get('task_id') or ''))}:\s*", "", reply).strip()
            choice = re.match(r"^\(?([a-j])\)", text.strip())
            letter = LETTERS[letter_index]
            letter_index += 1
            if kind == "followup" and body.lower().startswith("dispatch"):
                steer = f"Do the follow-up: {plain(summary_src)}"
            elif kind == "followup":
                steer = "Drop the follow-up. Nothing more to do on it."
            elif choice:
                # Built outside the f-string: a backslash inside {...} parses on Python 3.12+ only.
                option_text = re.sub(r'^\(?[a-j]\)\s*', '', text)
                steer = f"Go with ({choice.group(1)}): {option_text.replace(' (lean)', '')}"
                if RECORD_ONLY_RE.match(option_text):
                    body = "drop"
            else:
                steer = sentence_case(body.rstrip(".")) + "."
            options.append(_option(letter, text, steer, record_only=bool(RECORD_ONLY_RE.match(body)),
                                   lean=bool(choice and choice.group(1) == lean)))
            if len(options) >= len(LETTERS):
                break
    # A ruling with no choice to tap is a question, never "needs a pick".
    verb = KIND_WORDS["question"] if kind == "ruling" and not options else KIND_WORDS.get(kind, "needs you")
    return {
        "key": f"f:{item.get('id')}", "kind": kind, "task_id": item.get("task_id"), "qid": "",
        "workstream": slug, "workstream_name": name,
        "summary": f"{name} {verb}: {sentence_case(subject)}",
        "context": plain(str(item.get("meaning") or item.get("summary") or "")), "at": iso(at), "age": age_label(at),
        "state": f"task {status or 'unknown'}", "tab": owner_tabs.owner_title(slug) if slug else "",
        "continues": status not in LIVE_ROW, "options": options,
        "version": hashlib.sha256(json.dumps([item.get("id"), item.get("updated_at"), status, text_of(options)],
                                             ensure_ascii=False).encode()).hexdigest()[:12],
        "note": "",
    } | enrich_ruling(item, options, status, subject)


# --- detail for the phone --------------------------------------------------------------------------
# Options must answer the question, never a generic "dispatch or drop it", with the same detail CoS gives in chat.
# Every item carries a plain situation (one or two whole sentences, second
# person), a Markdown body, its real options with a body each and the lean's reason, and the buttons that are not
# choices (Done, Snooze, Do it for me, Not needed) as actions. Generic "Dispatch / Drop" stays only on an item that
# asks nothing, as "Start a worker on this" / "Not needed".

OWNER_LEAD = re.compile(r"^\s*(?:\(?[a-j]\)\s*)?(?:{{OWNER_FIRST}}|[Tt]he owner|You)\b")
WORKER_AFTER = re.compile(r"\b(?:so|then|and|after which)\s+(?:a|the)\s+worker\b|\bthe worker (?:files|does|makes|"
                          r"carries|continues|finishes|runs|sends|publishes|builds)\b", re.I)
OWNER_HANDS = re.compile(r"\b(?:sign(?:s|ed)? (?:in|into)|passkey|2fa|two-factor|windows hello|cmdkey|own powershell|"
                         r"password|\bPIN\b|texted|in person|by hand|physically|phone call|looks? at|says|tells CoS|"
                         r"answers?|decides?|picks?|approves?|attach(?:es)?|scans?|signs)\b", re.I)
WORKER_CAN = re.compile(r"\bso a worker does it\b|\ba worker (?:can )?do(?:es)? it\b|\bor a worker\b|"
                        r"\bso a worker (?:can )?(?:do|does)\b", re.I)
OPEN_QUESTION = re.compile(r"\b(?:says?|tells?(?: CoS)?|names?|confirms?)\s+(?:which|what|who|whom|where|when|how|if)\b|"
                           r"\banswers? the [\w\s-]{0,40}question\b", re.I)
WHETHER = re.compile(r"\bsays? whether to (.+?)(?:[.;]|,\s+(?:so|and|then)\b|$)", re.I)
# A report option with no work in it ("Leave it stuck", "Keep the current setup"). Narrower than RECORD_ONLY_RE:
# "Skip the import for now: ... and an unattended restart" is work.
NO_WORK_RE = re.compile(r"^\s*(?:leave|keep|drop|hold|do nothing|no change|not needed|wait|nothing)\b", re.I)
GENERIC_LABEL = re.compile(r"^(?:dispatch|re-?dispatch|retry|drop|go)\b", re.I)


def shown(text: str) -> str:
    """Display text for the phone: ids and resume lines out, the owner in second person, Markdown structure."""
    return fmt.structure(fmt.second_person(phone_plain(text)))


def phone_plain(text: str) -> str:
    """Like plain() but keeps line breaks, paths and links, which the body shows (the viewer opens links)."""
    text = str(text or "")
    text = re.sub(r"\b(?:branch\s+)?task/rt-[0-9a-f]{12}\b", "its branch", text)
    text = re.sub(r"\(\s*(?:rt-[0-9a-f]{12}|q\d+)(?:\s*,\s*(?:rt-[0-9a-f]{12}|q\d+))*\s*\)", "", text)
    text = re.sub(r"\bclaude --resume \S+", "", text)
    text = re.sub(r"\b(?:answers?|answer) q\d+ with\b", lambda m: m.group(0).split(" ")[0] + " with", text)
    text = re.sub(r"\bq\d+\b", "the question", text)
    text = ID_RE.sub("", text)
    text = re.sub(r"[ \t]+([,.;:!?])", r"\1", re.sub(r"[ \t]{2,}", " ", text))
    return text.strip()


def situation_of(text: str) -> str:
    return fmt.sentences(fmt.second_person(plain(re.sub(r"\*\*|__", "", str(text or "")))), 2)


def _choice(o: dict[str, Any], *, live: bool, reason: str = "", source_text: str = "") -> dict[str, Any]:
    """One option with its phone fields. `source_text` is the worker's full option text."""
    full = source_text or o.get("sentence") or o.get("label") or ""
    owner = bool(OWNER_LEAD.match(str(source_text or o.get("label") or "")))
    worker_after = bool(WORKER_AFTER.search(full))
    record = bool(o.get("record_only")) or (owner and not live and not worker_after)
    body_src = re.sub(r"^\s*\(?[a-j]\)\s*", "", str(full))
    label_part, _, rest = body_src.partition(": ")
    if rest and len(label_part) <= 40:
        body_src = rest
    body = shown(sentence_case(body_src.strip()))
    if body and body[-1].isalnum():
        body += "."
    return {**o, "label": fmt.plain_label(o.get("label") or ""),
            "sentence": fmt.second_person(plain(o.get("sentence") or "")),
            "body": body or fmt.second_person(plain(o.get("sentence") or "")),
            "reason": fmt.second_person(plain(reason)) if o.get("lean") and reason else "",
            "owner_only": owner and not worker_after, "record_only": record, "needs_work": not record}


def _action(aid: str, label: str, body: str, style: str = "outlined") -> dict[str, str]:
    return {"id": aid, "label": label, "body": body, "style": style}


SNOOZE = ("snooze", "Snooze 3 hours", "It leaves the list and comes back in 3 hours with a new notification.", "text")
NOT_NEEDED = ("not_needed", "Not needed", "Closes it. Nothing more happens and no worker starts.", "text")


def enrich_question(question: dict[str, Any], live: bool, subject: Any, context: str) -> dict[str, Any]:
    texts = [str(o) for o in question.get("options") or []][:len(LETTERS)]
    return {"section": "needs_you",
            "situation": situation_of(question.get("summary") or subject),
            "body": shown(str(question.get("question") or context)),
            "_choices": [(t, live) for t in texts],
            "actions": [], "composer": {"enabled": True, "hint": "Answer in your own words"},
            "swipe": {"dismiss": True, "later": True}, "links": [], "title": ""}


def enrich_ruling(item: dict[str, Any], options: list[dict[str, Any]], status: str, subject: str) -> dict[str, Any]:
    report = str(item.get("report_markdown") or "")
    reason = ""
    seg = None
    if "Options:" in report:
        try:
            import cos_review_asks  # noqa: PLC0415
            seg = cos_review_asks.options_segment(report)
            reason = seg.lean.reason if seg and seg.lean else ""
        except Exception:  # noqa: BLE001  the card still shows its options
            reason, seg = "", None
    actions: list[dict[str, str]] = []
    generic = bool(options) and all(GENERIC_LABEL.match(str(o.get("label") or "")) for o in options)
    if generic:
        # Nothing is asked: a worker on it, or nothing.
        actions = [_action("do_it", "Start a worker on this", "A worker picks it up and does what it can.", "filled"),
                   _action(*NOT_NEEDED)]
    meaning = str(item.get("meaning") or item.get("summary") or "")
    # The opened card reads like CoS: the whole report laid out, never the one-line meaning stub.
    detail = report_detail(report, seg.span if seg and options else None)
    return {"section": "needs_you", "situation": situation_of(subject or meaning),
            "body": detail or shown(meaning), "_choices": None if not generic else [],
            "_reason": reason, "actions": actions + ([] if generic else [_action(*SNOOZE)]),
            "composer": {"enabled": True, "hint": "Answer in your own words"},
            "swipe": {"dismiss": True, "later": True}, "links": feed_links(item), "title": ""}


def followup_item(item: dict[str, Any], row: dict[str, Any], name: str, slug: str, status: str,
                  at: datetime) -> dict[str, Any]:
    """An owner step left by a finished task, with choices that answer it:
    the report's own "Options: (a) ...; Lean: ..." when it has them; "says whether to X" as X or keep it; "says which
    ..." as a typed answer; otherwise the step itself with Done, Do it for me (when a worker can), Snooze, Not needed."""
    step = str(item.get("summary") or item.get("title") or "")
    report = str(item.get("report_markdown") or "")
    task_id = str(item.get("task_id") or "")
    live = status in LIVE_ROW
    options: list[dict[str, Any]] = []
    reason = ""
    seg = None
    if "Options:" in report:
        try:
            import cos_review_asks  # noqa: PLC0415
            seg = cos_review_asks.options_segment(report)
        except Exception:  # noqa: BLE001
            seg = None
    if seg and len(seg.options) >= 2:
        lean = seg.lean.letter if seg.lean else ""
        reason = seg.lean.reason if seg.lean else ""
        for letter, text in seg.options[:len(LETTERS)]:
            raw = _option(letter, text, f"Go with ({letter}): {text}",
                          record_only=bool(NO_WORK_RE.match(text)), lean=letter == lean)
            options.append(_choice(raw, live=live, reason=reason, source_text=text))
    else:
        whether = WHETHER.search(step)
        if whether:
            what = whether.group(1).strip().rstrip(".")
            options = [
                _choice(_option("a", f"{sentence_case(what)}: Yes, {what}.", f"Yes: {what}. Go ahead."), live=live,
                        source_text=f"Yes, {what}. A worker does it."),
                _choice(_option("b", "Keep it as it is: No change.", "No: keep it as it is. Nothing more to do.",
                                record_only=True), live=live, source_text="No change. Nothing more happens."),
            ]
    open_q = not options and bool(OPEN_QUESTION.search(step))
    worker_can = bool(WORKER_CAN.search(step)) or not OWNER_HANDS.search(step)
    actions: list[dict[str, str]] = []
    if not options and not open_q:
        carries_on = bool(WORKER_AFTER.search(step))
        actions.append(_action("done", "Done", "You did it. " + ("A worker carries on from there." if carries_on
                                                                 else "Closes the step and its to-do. No worker starts."),
                               "filled"))
        if worker_can:
            actions.append(_action("do_it", "Do it for me", "A worker does this step for you.", "outlined"))
    actions += [_action(*SNOOZE), _action(*NOT_NEEDED)]
    for o in options:
        o["reply"] = re.sub(r"^\s*", "", o["reply"])
    out = {
        "key": f"f:{item.get('id')}", "kind": "followup", "task_id": task_id, "qid": "",
        "workstream": slug, "workstream_name": name,
        "summary": f"{name} {KIND_WORDS['followup']}: {sentence_case(first_sentence(step, 400))}",
        "context": plain(str(item.get("meaning") or step)), "at": iso(at), "age": age_label(at),
        "state": f"task {status or 'unknown'}", "tab": owner_tabs.owner_title(slug) if slug else "",
        "continues": not live, "options": options,
        "note": "",
        "section": "needs_you", "situation": situation_of(step),
        "body": report_detail(report, seg.span if seg and options else None) or shown(step),
        "actions": actions, "composer": {"enabled": bool(options) or open_q,
                                         "hint": "Your answer" if open_q else "Answer in your own words"},
        "swipe": {"dismiss": True, "later": True}, "links": feed_links(item), "title": "",
        "step": step, "worker_can": worker_can,
    }
    # Old apps (1.3.1) still show the step's Done and Later from "dismissable"; the generic pair is gone.
    out["version"] = hashlib.sha256(json.dumps([item.get("id"), item.get("updated_at"), status, text_of(options),
                                                [a["id"] for a in actions]], ensure_ascii=False).encode()).hexdigest()[:12]
    return out


# --- the opened card reads like CoS -----------------------------------------------------------------------------------
# An opened Needs you card carries as much detail as CoS shows in chat (a bold headline, a rewritten line quoted,
# labelled bullets of what changed). The card body is the worker's whole report laid out that way: its first sentence as a bold headline, then the rest in short paragraphs,
# "Label: text" sentences as labelled bullets, quoted lines as quotes, any draft verbatim, then the Open links. The
# options block is left out of the body because the card shows each option with its sentence and the lean below it.

DETAIL_DROP = re.compile(r"⚠️[^\n]*?(?=\n|$)|\bclaude --resume \S+|🗑️[^\n]*?(?=\n|$)")
LABEL_SENTENCE = re.compile(r"^([A-Z][\w'’/ .&+-]{1,40}?):\s+(?=\S)")
SENTENCE_SPLIT = re.compile(r"(?<=[.!?\"”])\s+(?=[A-Z0-9(\"“*])")


PATH_ONLY_SENTENCE = re.compile(r"^(?:[A-Z][\w ]{0,20}:\s*)?[\w./-]+\.(?:md|html|png|jpe?g|pdf)\.?(?:\s+Open)?$")
LONG_QUOTE = re.compile(r"^(?P<lead>[^\"“]*?)[\"“](?P<quote>[^\"”]{60,})[\"”](?P<tail>.*)$")


def split_sentences(text: str) -> list[str]:
    """Sentences of flat text, never splitting inside a double-quoted passage (a rewritten line of three sentences
    stays one quote)."""
    out: list[str] = []
    start = 0
    for match in SENTENCE_SPLIT.finditer(text):
        piece = text[start:match.start()]
        if (piece.count('"') + piece.count("“") + piece.count("”")) % 2:
            continue   # inside a quote: keep going
        out.append(piece.strip())
        start = match.end()
    out.append(text[start:].strip())
    return [s for s in out if s]


def quoted(sentence: str, label: str = "") -> str:
    """A sentence carrying a long quote as a lead line and a Markdown quote block, the way CoS shows a rewritten line."""
    m = LONG_QUOTE.match(sentence)
    if not m:
        return f"**{label}:** {sentence}" if label else sentence
    lead = m.group("lead").strip().rstrip(":").strip()
    head = f"**{label}:**" + (f" {lead}" if lead else "") if label else (lead or "It reads")
    tail = m.group("tail").strip(" .")
    out = f"{head}\n\n> {m.group('quote').strip()}"
    if len(tail) > 3:
        out += f"\n\n{sentence_case(tail.strip('()').strip())}."
    return out


def report_detail(report: str, options_span: tuple[int, int] | None = None) -> str:
    """The report as an opened Needs you card shows it, in Markdown. Empty when there is no report."""
    report = str(report or "").replace("\r\n", "\n").replace(" ⏎ ", "\n").strip()
    if not report:
        return ""
    if options_span and options_span[1] > options_span[0]:
        report = (report[:options_span[0]].rstrip() + " " + report[options_span[1]:].lstrip(" .")).strip()
    drafts = re.findall(r"```.*?```", report, flags=re.S)
    report = re.sub(r"```.*?```", "\n", report, flags=re.S)
    report = DETAIL_DROP.sub("", report)
    prose_lines, link_lines = [], []
    for line in report.split("\n"):
        line = line.strip()
        if not line:
            continue
        if re.search(r"\]\((?:https?|obsidian|file)://", line) and len(re.sub(r"\[[^\]]*\]\([^)]*\)|[·|\s]", "", line)) < 12:
            link_lines.append(line)
        elif re.fullmatch(r"[\w./ -]+\.(?:md|html|png|jpe?g|pdf)", line):
            continue   # the bare note path; its Open links follow
        else:
            prose_lines.append(line)
    sentences = [s for s in split_sentences(" ".join(prose_lines))
                 if not PATH_ONLY_SENTENCE.match(s)]
    blocks: list[str] = []
    if sentences:
        blocks.append(f"**{sentences[0].rstrip()}**")
    para: list[str] = []
    bullets: list[str] = []

    def flush() -> None:
        if para:
            blocks.append(" ".join(para))
            para.clear()
        if bullets:
            blocks.append("\n".join(bullets))
            bullets.clear()

    for sentence in sentences[1:]:
        label = LABEL_SENTENCE.match(sentence)
        if label and not re.match(r"(?i)^(?:https?|note|open)$", label.group(1)):
            if para:
                blocks.append(" ".join(para))
                para.clear()
            rest = sentence[label.end():]
            if LONG_QUOTE.match(rest):
                flush()
                blocks.append(quoted(rest, label.group(1)))
                continue
            bullets.append(f"- **{label.group(1)}:** {rest}")
            continue
        if bullets:
            blocks.append("\n".join(bullets))
            bullets.clear()
        if LONG_QUOTE.match(sentence):
            flush()
            blocks.append(quoted(sentence))
            continue
        para.append(sentence)
        if len(para) == 3:
            blocks.append(" ".join(para))
            para.clear()
    flush()
    blocks = [fmt.second_person(phone_plain(b)) for b in blocks]
    # Drafts go out word for word: no second person, no id stripping.
    blocks += ["**Draft, word for word:**\n\n" + draft for draft in drafts]
    if link_lines:
        blocks.append("**Open:** " + " · ".join(link_lines))
    return "\n\n".join(b for b in blocks if b.strip())


def report_lead(text: str, limit: int = 1400) -> str:
    """The report before its Options block, cut at a sentence or paragraph boundary from the end (never mid-word)."""
    text = text.strip()
    if len(text) <= limit:
        return text
    tail = text[-limit:]
    cut = max(tail.find("\n\n"), tail.find(" ⏎ "))
    if cut < 0:
        m = re.search(r"[.!?]\s+(?=[A-Z*])", tail)
        cut = m.end() if m else tail.find(" ") + 1
    return "… " + tail[cut:].strip(" ⏎\n")


def feed_links(item: dict[str, Any]) -> list[dict[str, str]]:
    """The feed item's note and compare-page links, labelled, without duplicates (obsidian:// and its http twin)."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for link in item.get("links") or []:
        if not isinstance(link, dict):
            continue
        url, label = str(link.get("url") or ""), str(link.get("label") or link.get("short") or "")
        if not re.match(r"^(?:https?|obsidian)://", url) or url in seen:
            continue
        if label == "Open in Obsidian" and any(l["label"].startswith("Note") for l in out):
            continue
        if label == "Edit in Obsidian":
            # Open plus Edit: on the phone the Edit link opens the same view as Open beside it.
            continue
        seen.add(url)
        out.append({"label": plain(label) or "Open", "url": url})
    return out[:6]


def finish_choices(item: dict[str, Any]) -> dict[str, Any]:
    """Second pass, once the item's options exist: the phone fields on each option."""
    if "_choices" not in item:   # built whole already (follow-ups, reminders)
        return item
    pending = item.pop("_choices", None)
    reason = item.pop("_reason", "")
    if pending is None:   # a ruling: its options are the feed's, parsed from the report
        live = str(item.get("state") or "").startswith("worker running") or not item.get("continues")
        item["options"] = [_choice(o, live=live, reason=reason, source_text=o.get("sentence") or "") for o in
                           item["options"]]
    elif pending and item.get("kind") == "question":
        item["options"] = [_choice(o, live=t[1], source_text=t[0]) for o, t in zip(item["options"], pending)]
    elif pending == [] and item.get("kind") != "followup":
        item["options"] = []
    return item


def text_of(options: list[dict[str, Any]]) -> list[str]:
    return [f"{o['letter']}|{o['label']}|{o['reply']}|{o['record_only']}" for o in options]


def answered_recently() -> dict[str, str]:
    data = load_json(state_dir() / "inbox-answered.json", {})
    cutoff = now() - timedelta(hours=SNAPSHOT_MAX_HOURS)
    return {k: v for k, v in (data.items() if isinstance(data, dict) else []) if parse_time(v) > cutoff}


def review_actions_file() -> Path:
    forced = os.environ.get("COS_REVIEW_ACTIONS_FILE")
    return Path(forced) if forced else root() / "system" / "state" / "cos-review-actions.json"


def review_actions() -> dict[str, Any]:
    data = load_json(review_actions_file(), {})
    return data if isinstance(data, dict) else {}


def feed_needs_you() -> list[dict[str, Any]]:
    feed = load_json(feed_file(), {})
    return [i for i in (feed.get("needs_you") or []) if isinstance(i, dict)] if isinstance(feed, dict) else []


RULING_KINDS = {"ruling", "go", "blocked", "failed"}


def owner_todos() -> list[dict[str, Any]] | None:
    """The owner's to-do items, for the follow-up to-do rule (inbox_closure rule 4). None when unreadable, and in
    tests unless SWITCHBOARD_OWNER_REMINDERS_TODO names a test list (tests never read the real list)."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and not os.environ.get("SWITCHBOARD_OWNER_REMINDERS_TODO"):
        return None
    try:
        import owner_reminders  # noqa: PLC0415
        return owner_reminders.todo_items()
    except Exception:  # noqa: BLE001  the list builds without the rule
        return None


def collect() -> dict[str, Any]:
    """Live items (ordered, actionable first) and the folded counts. Questions and follow-ups that a steer, a
    continuation, a later task or the owner already settled (inbox_closure.py) never show, even before
    ``sweep --apply`` writes that back; they count under ``closed``."""
    import inbox_closure
    at = now()
    cutoff = at - timedelta(hours=LIVE_HOURS)
    answered = answered_recently()
    aged: set[str] = set()   # went-with-default cards that aged out (inbox_more.aged_defaulted)
    folded = {"finished_questions": 0, "older": 0, "drafts": 0, "stalled": 0, "closed": 0}
    items: list[dict[str, Any]] = []
    asked_tasks: set[str] = set()
    folded_tasks: set[str] = set()
    all_rows = ledger_rows()
    led = inbox_closure.Ledger(all_rows)
    todos = owner_todos()
    actions = review_actions()
    terminal = {str(r.get("id") or "") for r in all_rows if str(r.get("status") or "") in FINISHED_ROW}
    newer_question: set[str] = set()   # open questions shown under their task's newest one (inbox_cards.reconcile)
    for row in all_rows:
        waiting = [q for q in row.get("worker_questions") or [] if isinstance(q, dict) and not q.get("answered")]
        open_q = inbox_closure.open_questions(row, led)
        newer_question.update(f"c:{row.get('id')}:{q.get('id')}" for q in open_q[:-1])
        folded["closed"] += len(waiting) - len(open_q)
        if not open_q:
            continue
        status = str(row.get("status") or "")
        if status in FINISHED_ROW:
            # Still open after inbox_closure (a decision must never be missing from the
            # Inbox): the task finished on its default but its report says the owner
            # still picks, or it failed. The question shows; an answer starts a continuation. Old ones fold.
            # A finished task's question folds once its step is on the to-do list, or after FINISHED_ASK_HOURS
            # (a "needs you" many hours old is a bug).
            # Folding writes nothing: `inbox.py reopen <task>:<q>` shows the task again for FINISHED_ASK_HOURS.
            # The clock runs from the latest ask or reopen of any open question. The card always shows the newest open
            # question: an answer reaches the worker's session, whose last question that is (code review pass 6).
            # A decision the report still asks the owner for (inbox_closure.report_offers_pick) never folds by age
            # or by its to-do: it stays until it is answered. Only a failed task's question keeps the 12-hour fold.
            reopened = [q for q in open_q if q.get("reopened_at")]
            shown_from = max(max(parse_time(q.get("asked_at")), parse_time(q.get("reopened_at"))) for q in open_q)
            still_asks = status in ("done", "cancelled") and inbox_closure.report_offers_pick(row)
            if status == "deferred" or (not still_asks and (
                    shown_from < at - timedelta(hours=FINISHED_ASK_HOURS)
                    or (status in ("done", "cancelled") and not reopened
                        and inbox_closure.on_todo_list(str(row.get("id") or ""), todos)))):
                folded["finished_questions"] += len(open_q)
                folded_tasks.add(str(row.get("id")))   # its failed/ruling card folds with it (code review pass 4)
                continue
            item = finish_choices(question_item(row, open_q[-1], len(open_q) - 1))
            if item["key"] not in answered:
                items.append(item)
                asked_tasks.add(str(row.get("id")))
            continue
        if status == "blocked" and parse_time(row.get("updated_at")) < cutoff:
            folded["older"] += 1
            continue
        if status not in LIVE_ROW and status != "blocked":
            continue
        item = finish_choices(question_item(row, open_q[-1], len(open_q) - 1))
        if item["key"] in answered:
            continue
        items.append(item)
        asked_tasks.add(str(row.get("id")))
    rows = led.by_id
    swiped = swipes()
    for raw in feed_needs_you():
        if str(raw.get("task_id") or "") in asked_tasks:
            continue
        kind = str(raw.get("kind") or "")
        if kind in RULING_KINDS and str(raw.get("task_id") or "") in folded_tasks:
            folded["finished_questions"] += 1
            continue
        if kind == "followup" and str(raw.get("waits_on") or "owner") not in ("owner", ""):
            continue
        # A follow-up that is the owner's decision: an ask in Needs you until it is answered.
        decision = kind == "followup" and inbox_closure.followup_decision(raw, at)
        if decision and inbox_closure.decision_closed(raw, led, actions, todos, at):
            folded["closed"] += 1
            continue
        if kind == "followup" and not decision and inbox_closure.followup_closed(raw, led, actions, at, todos):
            folded["closed"] += 1
            continue
        if kind in RULING_KINDS and inbox_closure.ruling_closed(raw, led, actions):
            folded["closed"] += 1
            continue
        if not decision and parse_time(raw.get("updated_at")) < cutoff:
            folded["older"] += 1
            continue
        if kind == "draft":
            folded["drafts"] += 1
            continue
        if kind == "stalled":
            folded["stalled"] += 1
            continue
        if kind not in ACTIONABLE_KINDS:
            continue
        item = feed_item(raw, rows.get(str(raw.get("task_id") or "")))
        if item:
            item = finish_choices(item)
        if item and decision:
            mark_decision(item, raw, rows.get(str(raw.get("task_id") or "")))
            if swipe_state(item["key"], swiped, at) == "dismissed":   # dismissed on the phone: gone on both lists
                folded["closed"] += 1
                continue
        if item and (item["options"] or item.get("actions")) and item["key"] not in answered:
            items.append(item)
    # One card per report choice: a done report with an Options/Lean block is a ruling card now, so
    # its "the owner picks a, b or c" Follow-up is the same choice and drops out.
    ruled = {str(i.get("task_id") or "") for i in items if i.get("kind") in RULING_KINDS}
    items = [i for i in items if not (i.get("decision") and i.get("kind") == "followup"
                                      and str(i.get("task_id") or "") in ruled)]
    # CoS's own owner decisions (cos_decisions.py): rulings CoS raised with no worker question.
    try:
        import cos_decisions  # noqa: PLC0415
        mine = [finish_choices(i) for i in cos_decisions.open_items(led, folded, answered)]
        # CoS restated a worker's decision as its own: one card, CoS's.
        restated = {str(i.get("task_id") or "") for i in mine if i.get("task_id")}
        items = [i for i in items if not ((i.get("decision") or i["key"].startswith("q:"))
                                          and str(i.get("task_id") or "") in restated)]
        items += mine
    except Exception as error:  # noqa: BLE001  the list still builds
        log(f"inbox: CoS decisions failed ({type(error).__name__})")
    # The owner's reminders (owner_reminders.py): a card per reminder that went out, with Done and
    # Snooze, first in the list because each is tied to a time.
    try:   # a dialog holding the CoS pane (cos_dialog.py): first, a tap answers it there
        import cos_dialog  # noqa: PLC0415
        dialog_cards = cos_dialog.inbox_items()
    except Exception as error:  # noqa: BLE001  the list still builds
        dialog_cards = []
        log(f"inbox: CoS dialog card failed ({type(error).__name__})")
    for item in dialog_cards + reminder_cards(at) + nudge_cards(at):
        if item["key"] not in answered:
            item.setdefault("section", "needs_you")
            item.setdefault("situation", fmt.sentences(plain(item.get("summary") or ""), 2))
            item.setdefault("body", shown(str(item.get("context") or "")))
            item.setdefault("actions", [])
            item.setdefault("composer", {"enabled": False, "hint": ""})
            item.setdefault("swipe", {"dismiss": True, "later": True})
            item.setdefault("links", [])
            item.setdefault("title", "")
            for o in item["options"]:
                o.setdefault("body", o.get("sentence") or "")
                o.setdefault("reason", "")
                o.setdefault("owner_only", False)
                o.setdefault("needs_work", False)
            items.append(item)
    order = {kind: i for i, kind in enumerate(ACTIONABLE_KINDS)}
    order["reminder"] = -1
    order["nudge"] = -1
    order["cos_dialog"] = -2
    items.sort(key=lambda i: (order.get("ruling" if i.get("decision") else i["kind"], 9), -parse_time(i["at"]).timestamp()))
    # The decisions this list used to miss (inbox_more.py): CoS's own asks in chat, to-dos due
    # today, and worker questions that went with their default in the last day.
    try:
        import inbox_more  # noqa: PLC0415
        skip = set(answered)
        worker_labels = []
        for row in all_rows:
            for q in row.get("worker_questions") or []:
                if isinstance(q, dict) and parse_time(q.get("asked_at")) > at - timedelta(hours=inbox_more.COS_ASK_HOURS):
                    worker_labels.append({option_parts(str(o))[0].lower() for o in q.get("options") or []})
        try:
            import cos_decisions  # noqa: PLC0415
            worker_labels += cos_decisions.option_labels()   # a chat ask CoS also added as a decision shows once
        except Exception:  # noqa: BLE001
            pass
        items += inbox_more.cos_asks(at, worker_labels, skip, task_cards=task_cards(items))
        carded = {str(i.get("todo_id") or "") for i in items if i.get("todo_id")}
        busy = {str(i.get("workstream") or "") for i in items if i.get("workstream")}
        todos, older_todos = inbox_more.due_todos(at, carded, busy)
        items += todos
        if older_todos:
            folded["older_todos"] = older_todos
        went = inbox_more.defaulted(all_rows, at, skip)
        items += went
        aged = inbox_more.aged_defaulted(all_rows, at, {str(i["key"]) for i in went})
    except Exception as error:  # noqa: BLE001  the list still builds
        log(f"inbox: extra sources failed ({type(error).__name__})")
    # Questions the owner answered: one "You answered" card each, for Done for you, with what the owner
    # chose and by whom. A "went with default" card the owner then answered (on the phone or in CoS) gives way to it.
    answered_list: list[dict[str, Any]] = []
    try:
        import inbox_cards  # noqa: PLC0415
        open_ids = {inbox_cards.card_id(i["key"]) for i in items if str(i["key"]).startswith("q:")}
        answered_list = inbox_cards.answered_cards(all_rows, at, open_ids)
        taken = {inbox_cards.card_id(i["key"]) for i in answered_list}
        items = [i for i in items if not (str(i["key"])[:2] in ("g:", "q:") and inbox_cards.card_id(i["key"]) in taken)]
    except Exception as error:  # noqa: BLE001  the list still builds
        log(f"inbox: answered cards failed ({type(error).__name__})")
    # Done for you leaves out only tasks that still ask something in Needs you; a task whose only open item is the
    # owner's follow-up step, or a question that went with its default, shows its report here.
    asked = {str(i.get("task_id") or "") for i in needs_you({"items": items})}
    done = done_for_you(rows, asked, cutoff)
    return {"generated_at": iso(at), "items": items, "folded": folded, "done": done, "answered": answered_list,
            "terminal": sorted(terminal), "newer_question": sorted(newer_question), "aged": sorted(aged)}


def find_card(key: str) -> dict[str, Any] | None:
    """A live item, or an answered ("a:") card, by its key."""
    data = collect()
    return next((i for i in data["items"] + data.get("answered", []) if i["key"] == key), None)


DONE_MAX = 25


def done_for_you(rows: dict[str, dict[str, Any]], asked: set[str], cutoff: datetime) -> list[dict[str, Any]]:
    """Finished worker reports to read. From the CoS Review feed's For review list: done tasks of the
    last LIVE_HOURS whose ledger row agrees on the workstream, newest first. A task that still asks something (its
    question, ruling or owner step is in Needs you) is left out here. The page server shows every workstream,
    private ones included, masks secret values and bounds the section (inbox_server.bound_done)."""
    feed = load_json(feed_file(), {})
    raws = [i for i in (feed.get("for_review") or []) if isinstance(i, dict)] if isinstance(feed, dict) else []
    out: list[dict[str, Any]] = []
    seen_tasks: set[str] = set()
    for raw in sorted(raws, key=lambda r: str(r.get("updated_at") or ""), reverse=True):
        task_id = str(raw.get("task_id") or "")
        row = rows.get(task_id)
        if not row or task_id in asked or task_id in seen_tasks:
            continue
        slug = str(row.get("workstream") or "")
        if str(raw.get("workstream") or slug) != slug or str(raw.get("status") or "") != "done":
            continue
        at = parse_time(raw.get("updated_at"))
        if at < cutoff:
            continue
        seen_tasks.add(task_id)
        name = owner_tabs.owner_name(slug) if slug else "switchboard"
        title = str(raw.get("title") or "")
        if title.lower().startswith(name.lower() + ":"):
            title = title[len(name) + 1:].strip()
        summary = str(raw.get("summary") or "")
        out.append({
            # One card per task, keyed by the task (code review): a feed whose review and follow-up
            # entries tie on updated_at could flip the key and bring back a report already marked read.
            # feed_key is the old key, so a mark-read made under it still counts.
            "key": f"d:task:{task_id}", "feed_key": f"d:{raw.get('id')}", "kind": "report", "task_id": task_id, "qid": "", "workstream": slug,
            "workstream_name": name, "summary": f"{name}: {sentence_case(plain(title))}",
            "context": plain(summary), "at": iso(at), "age": age_label(at), "state": "task done", "tab": "",
            "continues": True, "options": [], "note": "",
            "version": hashlib.sha256(f"{raw.get('id')}|{raw.get('updated_at')}".encode()).hexdigest()[:12],
            "section": "done_for_you", "title": sentence_case(plain(title)),
            "situation": situation_of(summary),
            "body": shown(summary), "links": feed_links(raw),
            "actions": [_action("mark_read", "Mark read", "Takes it off this list. The report stays in CoS.", "text")],
            "composer": {"enabled": False, "hint": ""}, "swipe": {"dismiss": True, "later": True},
        })
        if len(out) >= DONE_MAX:
            break
    return out


# --- swipes ---------------------------------------------------------------------------------------
# Every card swipes: left to dismiss, right to do later (another alert and notification in a few hours). Left: the card leaves the list (a report counts as
# read); a question is never answered by it and stays answerable under Dismissed, so its worker keeps its default.
# Right: hidden for LATER_HOURS, then back with a new Switchboard notification (owner_reminders.tick sends it,
# holding it through quiet hours). Undo reverses either. Display state only: nothing here touches a task or a to-do.

SWIPES_FILE = "inbox-swipes.json"
LATER_HOURS = 3
SWIPE_KEEP_DAYS = 14
_swipe_lock = threading.Lock()


def swipes() -> dict[str, dict[str, Any]]:
    data = load_json(state_dir() / SWIPES_FILE, {})
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def swipe_state(key: str, data: dict[str, dict[str, Any]] | None = None, at: datetime | None = None) -> str:
    """"dismissed", "later" (still hidden), or ""."""
    row = (data if data is not None else swipes()).get(key)
    if not row:
        return ""
    if row.get("state") == "later":
        return "later" if parse_time(row.get("until")) > (at or now()) else ""
    return str(row.get("state") or "")


def swipe(key: str, action: str, *, label: str = "", line: str = "", via: str = "phone-inbox") -> dict[str, Any]:
    """dismiss | later | undo on one item key. Returns {"state", "text", "until"?}."""
    at = now()
    with _swipe_lock:
        data = swipes()
        cutoff = at - timedelta(days=SWIPE_KEEP_DAYS)
        data = {k: v for k, v in data.items() if parse_time(v.get("at")) > cutoff}
        if action == "undo":
            data.pop(key, None)
            out = {"state": "back", "text": "Back in the list."}
        elif action == "dismiss":
            data[key] = {"state": "dismissed", "at": iso(at), "label": label[:120]}
            out = {"state": "dismissed", "text": "Dismissed. Find it under Dismissed. Nothing was sent."}
        elif action == "later":
            until = at + timedelta(hours=LATER_HOURS)
            data[key] = {"state": "later", "at": iso(at), "until": iso(until), "pushed": False, "label": label[:120],
                         "line": line[:160]}
            out = {"state": "later", "until": iso(until), "text": "Later: back in 3 hours with a notification."}
        else:
            return {"state": "refused", "text": "Unknown action."}
        write_json(state_dir() / SWIPES_FILE, data)
    log(f"{via} swipe {action} {key}")
    return out


def later_due(at: datetime | None = None) -> list[tuple[str, dict[str, Any]]]:
    """Later rows whose time has come and whose push has not gone yet."""
    at = at or now()
    return [(k, v) for k, v in swipes().items()
            if v.get("state") == "later" and not v.get("pushed") and parse_time(v.get("until")) <= at]


def mark_later_pushed(key: str, until: str) -> None:
    with _swipe_lock:
        data = swipes()
        row = data.get(key)
        if row and row.get("state") == "later" and row.get("until") == until:
            row["pushed"] = True
            write_json(state_dir() / SWIPES_FILE, data)


def nudge_cards(at: datetime) -> list[dict[str, Any]]:
    """Nudge cards (nudges.py): live nudges, or in shadow mode the dry-run previews the owner marks
    Useful or Noise. INBOX_NUDGES=off leaves them out. Never raises."""
    if os.environ.get("INBOX_NUDGES") == "off":
        return []
    try:
        import nudges  # noqa: PLC0415
        return nudges.inbox_items(at)
    except Exception:  # noqa: BLE001  the inbox builds without nudges
        return []


def reminder_cards(at: datetime) -> list[dict[str, Any]]:
    if os.environ.get("INBOX_REMINDERS") == "off":
        return []
    try:
        import owner_reminders  # noqa: PLC0415
        cards = owner_reminders.inbox_items(at)
    except Exception:  # noqa: BLE001  the inbox builds without reminders
        return []
    for card in cards:
        card["age"] = age_label(parse_time(card["at"]), at)
    return cards


def inputs_signature() -> tuple:
    """What collect reads, as (path, size, mtime) per file, plus the minute: equal signatures give equal lists
    (ages and the LIVE_HOURS cutoff move with the clock, so a cached list lives at most a minute). The phone
    server rebuilds the list only when this changes (held requests rebuilt it every second)."""
    ledger = Path(os.environ.get("RUNNING_TASKS_FILE") or root() / "system" / "state" / "running-tasks.json")
    sig: list[Any] = [os.environ.get("INBOX_NOW") or int(time.time() // 60)]
    try:
        import owner_reminders  # noqa: PLC0415  the to-do list and the reminder ledger build the reminder cards
        reminder_paths = owner_reminders.signature_paths() if os.environ.get("INBOX_REMINDERS") != "off" else []
    except Exception:  # noqa: BLE001
        reminder_paths = []
    try:
        import nudges  # noqa: PLC0415  the nudge state, settings and previews build the nudge cards
        reminder_paths += nudges.signature_paths() if os.environ.get("INBOX_NUDGES") != "off" else []
    except Exception:  # noqa: BLE001
        pass
    try:
        import cos_decisions  # noqa: PLC0415  its cards show in Needs you (code review: they cleared up to 60 s late)
        decisions = [state_dir() / cos_decisions.FILE]
    except Exception:  # noqa: BLE001
        decisions = []
    for path in (ledger, feed_file(), review_actions_file(), state_dir() / "inbox-answered.json",
                 state_dir() / "inbox-choices.json", state_dir() / LATER_FILE, *reminder_paths, *decisions):
        try:
            st = os.stat(path)
            sig.append((str(path), st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append((str(path), None))
    return tuple(sig)


# --- follow-up steps for later (the phone) ---------------------------------------------------------------------------
# Older, acknowledged messages must not keep showing. The cards were the owner's own follow-up steps, shown every
# time the app opened. A step is a card until the owner has seen it for SEEN_LATER_MINUTES or taps Later; then it is one quiet "Later"
# row (it is on the owner's to-do list already). A step whose version changes is new and shows as a card again.

LATER_FILE = "inbox-later.json"
SEEN_LATER_MINUTES = float(os.environ.get("INBOX_SEEN_LATER_MINUTES") or 30)
_later_lock = threading.Lock()   # read, change and write as one step: two devices ask at once (code review)


def _later_state() -> dict[str, dict[str, Any]]:
    data = load_json(state_dir() / LATER_FILE, {})
    data = data if isinstance(data, dict) else {}
    return {name: (data.get(name) if isinstance(data.get(name), dict) else {}) for name in ("later", "seen")}


def _later_write(state: dict[str, dict[str, Any]], live_keys: set[str] | None) -> None:
    """Write the state (with _later_lock held). On Windows a reader holding the file open can make the swap fail for
    a moment, so it tries a few times before giving up."""
    if live_keys is not None:   # forget steps that are no longer live, so the file stays small
        state = {name: {k: v for k, v in rows.items() if k in live_keys} for name, rows in state.items()}
    for attempt in range(5):
        try:
            write_json(state_dir() / LATER_FILE, state)
            return
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def note_seen(steps: list[dict[str, Any]], live_keys: set[str] | None = None) -> None:
    """The phone showed these steps on screen (its Inbox list asks only while the tab is open). `live_keys` is every
    live step, Later ones included, so their records are kept (code review: pruning to the shown steps only brought
    every folded step back as a card whenever a new one arrived)."""
    with _later_lock:
        state = _later_state()
        stamp = iso(now())
        changed = False
        for item in steps:
            seen = state["seen"].get(item["key"])
            if not isinstance(seen, dict) or seen.get("version") != item["version"]:
                state["seen"][item["key"]] = {"version": item["version"], "at": stamp}
                changed = True
        if changed:
            keep = (live_keys if live_keys is not None else {i["key"] for i in steps}) | set(state["later"])
            _later_write(state, keep)


def mark_later(item: dict[str, Any], why: str = "later") -> None:
    """The owner tapped Later on a step: from now on it is in the quiet Later row only."""
    with _later_lock:
        state = _later_state()
        state["later"][item["key"]] = {"version": item["version"], "at": iso(now()), "why": why}
        _later_write(state, None)
    log(f"phone inbox: step {item['key']} moved to later ({why})")


def later_keys(steps: list[dict[str, Any]]) -> set[str]:
    """The steps that are Later now: tapped Later, or seen at least SEEN_LATER_MINUTES ago, at the same version."""
    state = _later_state()
    at = now()
    out = set()
    for item in steps:
        for name in ("later", "seen"):
            row = state[name].get(item["key"])
            if not isinstance(row, dict) or row.get("version") != item["version"]:
                continue
            if name == "later" or at - parse_time(row.get("at")) >= timedelta(minutes=SEEN_LATER_MINUTES):
                out.add(item["key"])
    return out


def folded_line(folded: dict[str, int]) -> str:
    parts = []
    if folded.get("stalled"):
        parts.append(f"{folded['stalled']} stuck in the queue")
    if folded.get("drafts"):
        parts.append(f"{folded['drafts']} draft{'s' if folded['drafts'] != 1 else ''} to send in CoS")
    if folded.get("older"):
        parts.append(f"{folded['older']} older than {LIVE_HOURS // 24} days")
    if folded.get("finished_questions"):
        n = folded["finished_questions"]
        parts.append(f"{n} question{'s' if n != 1 else ''} on finished tasks")
    if folded.get("closed"):
        n = folded["closed"]
        parts.append(f"{n} already settled by a later answer or task")
    if folded.get("older_todos"):
        n = folded["older_todos"]
        parts.append(f"{n} older overdue to-do{'s' if n != 1 else ''} on your list")
    return ", ".join(parts)


# --- the CoS list ---------------------------------------------------------------------------------------------------

def option_effect(item: dict[str, Any], option: dict[str, Any]) -> str:
    if item.get("kind") == "nudge":
        import nudges  # noqa: PLC0415
        return nudges.option_effect(option)
    if item.get("kind") == "reminder":
        import owner_reminders  # noqa: PLC0415
        return owner_reminders.option_effect(option)
    if option.get("record_only"):
        return "records it, starts nothing"
    return "starts a worker to continue" if item.get("continues") else "goes to the running worker"


def is_step(item: dict[str, Any]) -> bool:
    """The owner's own step (folded unless asked for). A follow-up that is a decision is an ask."""
    return item.get("kind") in STEP_KINDS and not item.get("decision")


def mark_decision(item: dict[str, Any], raw: dict[str, Any], row: dict[str, Any] | None) -> None:
    """A decision follow-up reads as a pick: "Personal Website needs a pick: Pick a, b or c ...", in Needs you."""
    item["decision"] = True
    title = decision_title(raw, row) or card_title(str(raw.get("summary") or ""))
    name = str(item.get("workstream_name") or "switchboard")
    item["summary"] = f"{name} {KIND_WORDS['ruling']}: {sentence_case(title)}"
    item["section"] = "needs_you"
    item["group"], item["group_title"] = "", ""


def listed(data: dict[str, Any], with_steps: bool) -> list[dict[str, Any]]:
    """The numbered items: asks, then (only when asked for) the owner's follow-up steps. The phone-only groups stay off
    this list: CoS's own chat asks are CoS's to restate, due to-dos live on the to-do list, and
    questions that went with their default were already settled."""
    items = [i for i in data["items"] if (with_steps or not is_step(i))
             and (i.get("group") not in PHONE_ONLY_GROUPS or (i.get("group") == "cos" and i.get("waiting")))]
    return [i for i in items if not is_step(i)] + [i for i in items if is_step(i)]


PHONE_ONLY_GROUPS = {"cos", "todo", "defaulted"}


def needs_you(data: dict[str, Any]) -> list[dict[str, Any]]:
    """What waits on the owner, the same on every surface: the CoS list's live asks and Switchboard's Needs you
    (older items must leave "needs you", and worker
    tasks never mix with CoS tasks). Only:

    - the newest open question on a running or blocked task;
    - CoS Review rulings, go asks, blocked and failed reports still open (inbox_closure.ruling_closed);
    - reminders that went out and are still open (owner_reminders.inbox_items), each tied to a time.

    Never the owner's follow-up steps (worker callbacks, already on the to-do list), questions that went with their
    default (worker progress), to-dos that are merely due, or the asks CoS wrote in its own chat."""
    return listed(data, with_steps=False)


def render_list(data: dict[str, Any], pt_label: str, with_steps: bool = False) -> str:
    items = listed(data, with_steps)
    asks = [i for i in items if not is_step(i)]
    lines = [f"**Waiting on you: {len(asks)} live ask{'s' if len(asks) != 1 else ''}** ({pt_label})", ""]
    if not items:
        lines.append("Nothing is waiting on you right now.")
    for n, item in enumerate(items, 1):
        if is_step(item) and (n == 1 or not is_step(items[n - 2])):
            lines += ["**Your follow-up steps** (also on your to-do list)", ""]
        lines.append(f"**{n}. {item['summary']}**")
        for opt in item["options"]:
            marks = [m for m, on in (("default", opt["default"]), ("lean", opt["lean"])) if on]
            mark = f" ({', '.join(marks)})" if marks else ""
            lines.append(f"- **{n}{opt['letter']} · {opt['label']}**{mark}: {opt['sentence']} "
                         f"_Sends “{opt['reply']}”, {option_effect(item, opt)}._")
        context = [item["kind"].capitalize(), item["age"], item["state"]]
        if item.get("tab"):
            context.append(f"tab {item['tab']}")
        if item.get("note"):
            context.append(item["note"])
        lines.append(f"  Context: {', '.join(context)}.")
        lines.append("")
    folded = folded_line(data["folded"])
    steps = sum(1 for i in data["items"] if is_step(i))
    if steps and not with_steps:
        folded = ", ".join(x for x in (f"{steps} follow-up step{'s' if steps != 1 else ''} on your to-do list (say inbox steps)", folded) if x)
    if folded:
        lines.append(f"Folded: {folded}.")
    sent = sent_lately()
    if sent:
        lines.append(f"Sent in the last day: {'; '.join(sent)}.")
    lines.append("Reply with codes like 1a, or 1a 2b for several. Anything else, just say it.")
    return "\n".join(lines).rstrip() + "\n"


def pt_label(stamp: datetime) -> str:
    """'Thu Dec 10, 4:41 PM ET' at home; away, the owner's zone with the home zone beside it ('Fri Dec 11, 5:41 AM HKT
    (4:41 PM ET)'), from owner_time (times follow where the owner is)."""
    try:
        import owner_time  # noqa: PLC0415
        zone = owner_time.owner_zone(stamp)
        local = stamp.astimezone(zone)
        head = local.strftime("%a %b %d, ").replace(" 0", " ")
        return head + owner_time.short(stamp, zone)
    except Exception:
        return iso(stamp)


def snapshot_path() -> Path:
    return state_dir() / "inbox-list.json"


def command_list(args: argparse.Namespace) -> int:
    data = collect()
    write_json(snapshot_path(), {"generated_at": data["generated_at"],
                                 "items": [{k: i[k] for k in ("key", "version", "task_id", "summary")}
                                           for i in listed(data, args.steps)]})
    print(render_list(data, pt_label(parse_time(data["generated_at"])), args.steps), end="")
    return 0


def command_json(args: argparse.Namespace) -> int:
    print(json.dumps(collect(), ensure_ascii=False, indent=2))
    return 0


# --- answering ------------------------------------------------------------------------------------------------------

def parse_codes(text: str) -> list[tuple[int, str]]:
    cleaned = re.sub(r"[,;&]|\band\b", " ", text or "", flags=re.I).strip()
    if not cleaned or re.sub(CODE_RE, "", cleaned).strip():
        raise ValueError(f"not a list of codes like 1a 3b: {text!r}")
    return [(int(m.group(1)), m.group(2).lower()) for m in CODE_RE.finditer(cleaned)]


def find_live(key: str) -> dict[str, Any] | None:
    return next((i for i in collect()["items"] if i["key"] == key), None)


def mark_answered(key: str) -> None:
    path = state_dir() / "inbox-answered.json"
    data = answered_recently()
    data[key] = iso(now())
    write_json(path, data)


SENT_FILE = "inbox-sent.json"
VIA_WORDS = {"phone-inbox": "from the phone", "cos-list": "from CoS"}


def record_sent(item: dict[str, Any], label: str, via: str) -> None:
    """What was sent in the last day, shown on the page and under the CoS list, so a send the owner did not make
    stands out (security review)."""
    path = state_dir() / SENT_FILE
    rows = [r for r in load_json(path, []) if isinstance(r, dict)
            and parse_time(r.get("at")) > now() - timedelta(hours=SNAPSHOT_MAX_HOURS)]
    rows.append({"at": iso(now()), "via": via, "workstream_name": item.get("workstream_name"), "label": label,
                 "key": str(item.get("key") or ""), "task_id": str(item.get("task_id") or ""),
                 "options": len(item.get("options") or [])})
    write_json(path, rows[-20:])
    try:
        import inbox_cards  # noqa: PLC0415  who chose what, for the card's "You answered" line
        inbox_cards.record_choice(item, label, via)
    except Exception as error:  # noqa: BLE001  the answer went; the card falls back to the ledger's record
        log(f"{via} {item.get('key')} choice not recorded ({type(error).__name__})")


def steered_tasks(since: datetime | None = None) -> dict[str, set[int]]:
    """Tasks answered from a card in the last day (from `since` when given), with the option count of each card
    answered: a CoS chat ask restating that card is the same choice."""
    out: dict[str, set[int]] = {}
    for r in load_json(state_dir() / SENT_FILE, []):
        if not isinstance(r, dict) or not r.get("task_id") or not r.get("options"):
            continue
        when = parse_time(r.get("at"))
        if when > now() - timedelta(hours=SNAPSHOT_MAX_HOURS) and (since is None or when >= since):
            out.setdefault(str(r["task_id"]), set()).add(int(r["options"]))
    return out


def task_cards(items: list[dict[str, Any]]) -> dict[str, set[int]]:
    """Option counts of the task cards open now or answered today, per task: CoS's chat restatement of one of them
    is not raised as a second card."""
    out = steered_tasks()
    for item in items:
        task = str(item.get("task_id") or "")
        if task and item.get("kind") != "cos_ask" and len(item.get("options") or []) >= 2:
            out.setdefault(task, set()).add(len(item["options"]))
    return out


def tells_cos(item: dict[str, Any]) -> bool:
    """The answer's own delivery is already a message to CoS, with the full text: an ask CoS made in chat ("Re your
    ask …") and a CoS decision with no task ("Ruling from the Inbox …"). The Inbox echo then shows it in the chat
    only and never sends the [INBOX ANSWER] line as well, so each answer reaches CoS once."""
    # A CoS dialog answer goes to the pane as keys; no [INBOX ANSWER] line carries pane text to CoS.
    return item.get("kind") in ("cos_ask", "cos_dialog") or \
        (str(item.get("key") or "").startswith("o:") and not item.get("task_id"))


def sent_lately() -> list[str]:
    rows = [r for r in load_json(state_dir() / SENT_FILE, []) if isinstance(r, dict)
            and parse_time(r.get("at")) > now() - timedelta(hours=SNAPSHOT_MAX_HOURS)]
    return [f"{r.get('workstream_name')}: {r.get('label')}, {VIA_WORDS.get(str(r.get('via')), 'from elsewhere')}, "
            f"{pt_label(parse_time(r.get('at'))).split(', ', 1)[-1]}" for r in reversed(rows[-5:])]


INFLIGHT_SECONDS = 300


def claim(key: str) -> Path | None:
    """One send per ask at a time, across the page, the CoS list and any second tap: an exclusive file per key while
    the steer runs (it can take minutes). None when another send holds it."""
    folder = state_dir() / "inflight"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".lock")
    for _ in range(2):
        try:
            os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return path
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > INFLIGHT_SECONDS:
                    path.unlink()
                    continue
            except OSError:
                continue
            return None
    return None


def deliver(item: dict[str, Any], text: str, *, record_only: bool, via: str, label: str = "") -> dict[str, Any]:
    """One steer to the item's task through router-dispatch.sh. Returns {ok, state, message}."""
    held = claim(str(item.get("key")))
    if held is None:
        return {"ok": False, "state": "busy", "message": "another answer to this ask is being sent right now"}
    try:
        # A change of answer on a "You answered" card (a:) is allowed: its version names the answer it replaces.
        if str(item.get("key")) in answered_recently() and not str(item.get("key")).startswith("a:"):
            return {"ok": False, "state": "answered", "message": "already answered"}
        out = _deliver(item, text, record_only=record_only, via=via)
        if out["ok"]:
            try:
                record_sent(item, label or "your answer", via)
            except OSError as error:   # the steer went: saying "Not delivered" would invite a second one
                log(f"{via} {item.get('key')} delivered; recording it failed ({type(error).__name__})")
        return out
    finally:
        try:
            held.unlink()
        except OSError:
            pass


def _deliver(item: dict[str, Any], text: str, *, record_only: bool, via: str) -> dict[str, Any]:
    if item.get("kind") == "cos_dialog":   # a dialog in the CoS pane: the option is pressed there (cos_dialog.py)
        import cos_dialog  # noqa: PLC0415
        out = cos_dialog.deliver_item(item, text)
        log(f"{via} {item['key']} -> CoS dialog {out.get('state')}")
        return out
    if item.get("kind") == "cos_ask":   # an ask CoS made in chat: the answer goes to CoS as a message
        # The same choice already went to its task from the task's own card: not sent again.
        steered = steered_tasks(parse_time(item.get("at")))
        count = int(item.get("option_count") or len(item.get("options") or []))
        if any(count in steered.get(str(task), set()) for task in item.get("linked_tasks") or []):
            mark_answered(str(item["key"]))
            log(f"{via} {item['key']} -> already answered on its task card")
            return {"ok": False, "state": "answered", "message": "already answered on the task's own card"}
        title = str(item.get("ask_title") or "")
        text = " ".join(str(text).split())[:2000]
        message = f'Re your ask "{title}" (from the Inbox): {re.sub(r"^Answer from the phone: ", "", text)}'
        if os.environ.get("INBOX_DRY_RUN") == "1":
            mark_answered(str(item["key"]))
            return {"ok": True, "state": "dry-run", "message": "dry run: would tell CoS"}
        import phone_console  # noqa: PLC0415
        out = phone_console.queue_for_cos(message)
        ok = out.get("state") == "accepted"
        if ok:
            mark_answered(str(item["key"]))
        log(f"{via} {item['key']} -> CoS {'queued' if ok else 'refused'}")
        return {"ok": ok, "state": "queued for CoS" if ok else "failed", "message": str(out.get("text") or "")}
    if str(item.get("key") or "").startswith("o:"):   # a decision CoS raised (cos_decisions.py)
        out = _deliver_decision(item, text, record_only=record_only, via=via)
        if out["ok"]:
            import cos_decisions  # noqa: PLC0415
            cos_decisions.mark_answered(str(item.get("decision_id") or ""), text, via)
        return out
    if item.get("kind") == "nudge":   # a nudge card (nudges.py): the to-do list and the nudge ledger, never a worker
        import nudges  # noqa: PLC0415
        out = nudges.act(item, text, via=via)
        if out["ok"]:
            mark_answered(str(item["key"]))
        log(f"{via} {item['key']} nudge {out['state']}")
        return out
    if item.get("kind") == "reminder":   # Done or Snooze on a reminder card: the to-do list, never a worker
        import owner_reminders  # noqa: PLC0415
        out = owner_reminders.act(item, text, via=via)
        if out["ok"]:
            mark_answered(str(item["key"]))
        log(f"{via} {item['key']} reminder {out['state']}")
        return out
    task_id = str(item.get("task_id") or "")
    if not re.fullmatch(r"rt-[0-9a-f]{12}", task_id):
        return {"ok": False, "state": "refused", "message": "this ask has no task to answer"}
    text = " ".join(str(text).split())[:2000]
    if not text:
        return {"ok": False, "state": "refused", "message": "empty answer"}
    log(f"{via} {item['key']} -> {task_id}{' record-only' if record_only else ''}")   # never the answer text
    if os.environ.get("INBOX_DRY_RUN") == "1":
        mark_answered(item["key"])
        return {"ok": True, "state": "dry-run", "message": f"dry run: would steer {item['workstream_name']}"}
    cmd = ["bash", str(root() / "system" / "scripts" / "router-dispatch.sh"), "--origin", "cos", "--steer", task_id]
    if record_only:
        cmd.append("--record-only")
    cmd.append(text)
    # bounded_run: subprocess.run's timeout on Windows ends only bash, then waits with no limit for
    # dispatch.py to let go of the pipe, which held the answer "sending" (hidden on both devices) and blocked every
    # code restart for as long as dispatch.py hung.
    import bounded_run  # noqa: PLC0415
    # This card closes itself, and the steer must not close the task's other cards.
    status_run, proc = bounded_run.run_status(cmd, STEER_TIMEOUT_S, cwd=str(root()),
                                              env={**os.environ, "SWITCHBOARD_STEER_SETTLE": "off"})
    if proc is None:
        why = "did not answer in 3 minutes" if status_run == "timeout" else "could not start"
        log(f"{via} {item['key']} failed: the steer {why}")
        message = ("the steer did not answer in 3 minutes; it may still have reached the task, so check the task "
                   "before sending again" if status_run == "timeout" else "the steer could not start")
        return {"ok": False, "state": "unconfirmed" if status_run == "timeout" else "failed", "message": message}
    result: dict[str, Any] = {}
    for line in reversed((proc.stdout or "").strip().splitlines()):
        try:
            result = json.loads(line)
            break
        except ValueError:
            continue
    status = str(result.get("status") or "")
    ok = proc.returncode == 0 and status not in ("rejected", "failed", "error")
    message = str(result.get("message") or (proc.stderr or proc.stdout or "no output").strip()[-300:])
    if ok:
        try:
            mark_answered(item["key"])
        except OSError as error:   # the steer reached the task: bookkeeping never turns that into "Not delivered"
            log(f"{via} {item['key']} answered, but the answered marker was not saved ({type(error).__name__})")
    log(f"{via} {item['key']} {'ok' if ok else 'failed'} ({status or proc.returncode})")
    return {"ok": ok, "state": status or ("sent" if ok else "failed"), "message": message}


def _deliver_decision(item: dict[str, Any], text: str, *, record_only: bool, via: str) -> dict[str, Any]:
    """A CoS decision's answer: a steer to its task, like any ask, or with no task a ruling recorded in
    cos-decisions.json. A ruling picked on the phone also reaches CoS as a message, because CoS raised it and acts on
    it; one picked through `inbox.py answer` is CoS's own command, so CoS already has it."""
    if item.get("task_id"):
        # The plain steer path, under a key that does not lead back here.
        out = _deliver({**item, "key": "x" + str(item["key"])[1:]}, text, record_only=record_only, via=via)
        if out["ok"]:
            try:
                mark_answered(str(item["key"]))
            except OSError as error:   # delivered all the same (second review)
                log(f"{via} {item.get('key')} delivered; marking it answered failed ({type(error).__name__})")
        return out
    text = " ".join(str(text).split())[:2000]
    if not text:
        return {"ok": False, "state": "refused", "message": "empty answer"}
    log(f"{via} {item['key']} -> ruling recorded")
    if via == "phone-inbox" and os.environ.get("INBOX_DRY_RUN") != "1":
        import phone_console  # noqa: PLC0415
        out = phone_console.queue_for_cos(f'Ruling from the Inbox on your decision "{item.get("title")}": '
                                          f'{re.sub(r"^Answer from the phone: ", "", text)}')
        if out.get("state") != "accepted":
            return {"ok": False, "state": "failed", "message": str(out.get("text") or "CoS did not take it")}
    mark_answered(str(item["key"]))
    return {"ok": True, "state": "recorded", "message": "ruling recorded" + (" and sent to CoS" if via == "phone-inbox" else "")}


def command_decision_add(args: argparse.Namespace) -> int:
    import cos_decisions
    try:
        entry = cos_decisions.add(args.question, args.option, lean=args.lean, reason=args.reason, context=args.context,
                                  task_id=args.task_id, workstream=args.workstream, record_only=args.record_only)
    except ValueError as exc:
        print(json.dumps({"ok": False, "reason": str(exc)}))
        return 2
    live = find_live(cos_decisions.KEY_PREFIX + entry["id"])
    print(json.dumps({"ok": True, "id": entry["id"], "shown": bool(live),
                      "line": f"Added to Needs you: {live['summary'] if live else entry['question']}"}, ensure_ascii=False))
    return 0


def command_decision_close(args: argparse.Namespace) -> int:
    import cos_decisions
    hit = cos_decisions.close(args.id, args.reason)
    print(json.dumps({"ok": bool(hit), "line": f"closed: {hit['question']}" if hit else f"{args.id}: no open decision"},
                     ensure_ascii=False))
    return 0 if hit else 1


def command_decision_list(args: argparse.Namespace) -> int:
    import cos_decisions
    print(json.dumps([d for d in cos_decisions.load() if d.get("status") == "open"], ensure_ascii=False, indent=1))
    return 0


def command_answer(args: argparse.Namespace) -> int:
    try:
        codes = parse_codes(" ".join(args.codes))
    except ValueError as exc:
        print(json.dumps({"ok": False, "reason": str(exc)}))
        return 2
    snap = load_json(snapshot_path(), {})
    if not snap.get("items") or parse_time(snap.get("generated_at")) < now() - timedelta(hours=SNAPSHOT_MAX_HOURS):
        print(json.dumps({"ok": False, "reason": "no recent list; run inbox.py list and show it first"}))
        return 1
    results = []
    for number, letter in codes:
        code = f"{number}{letter}"
        if not 1 <= number <= len(snap["items"]):
            results.append({"code": code, "ok": False, "line": f"{code}: no ask {number} in the last list"})
            continue
        listed = snap["items"][number - 1]
        item = find_live(listed["key"])
        if item is None:
            results.append({"code": code, "ok": False, "line": f"{code}: already answered or no longer live, nothing sent"})
            continue
        if item["version"] != listed["version"]:
            results.append({"code": code, "ok": False, "line": f"{code}: this ask changed since the list, nothing sent; say inbox to see it again"})
            continue
        option = next((o for o in item["options"] if o["letter"] == letter), None)
        if option is None:
            results.append({"code": code, "ok": False, "line": f"{code}: ask {number} has no option {letter}"})
            continue
        out = deliver(item, option["reply"], record_only=option["record_only"], via="cos-list", label=option["label"])
        line = f"{code} · {item['workstream_name']}: {option['label']}, " + (out["message"] if out["ok"] else f"not sent: {out['message']}")
        results.append({"code": code, "ok": out["ok"], "state": out["state"], "line": line})
    print(json.dumps({"ok": all(r["ok"] for r in results), "results": results}, ensure_ascii=False))
    return 0 if all(r["ok"] for r in results) else 1


# --- closing what is settled ----------------------------------------------------------------------------------------

def _rebuild_feed_quietly() -> None:
    if os.environ.get("INBOX_NO_FEED_REBUILD") == "1":
        return
    try:
        import cos_review_actions as actions_mod  # noqa: PLC0415
        actions_mod.rebuild_feed(actions_mod.feed_mod.repo_root())
    except Exception as exc:  # noqa: BLE001  the record stands; the next tick rebuilds the feed
        log(f"inbox: review feed rebuild after a dismiss failed ({type(exc).__name__})")


def record_review(entries: list[tuple[str, str, str]], *, rebuild: bool = True) -> dict[str, Any]:
    """Write complete records (item id, by, reason) into cos-review-actions.json through its own module, so the
    CoS Review feed moves them to Past; then rebuild the feed once. Never drops a draft."""
    if not entries:
        return {"recorded": 0}
    import cos_review_actions as actions_mod
    path = review_actions_file()
    stamp = now()
    with actions_mod.locked(path):   # the same lock cos_review_actions.py holds, so no record is lost
        data = actions_mod.load_actions(path)
        for item_id, by, reason in entries:
            actions_mod.record(data, actions_mod.check_item_id(item_id), "complete", None, stamp, by=by, reason=reason)
        actions_mod.write_actions(data, path)
    out: dict[str, Any] = {"recorded": len(entries)}
    if rebuild and os.environ.get("INBOX_NO_FEED_REBUILD") != "1":
        try:
            out["feed"] = actions_mod.rebuild_feed(actions_mod.feed_mod.repo_root())
        except Exception as exc:  # noqa: BLE001  the record stands; the next tick rebuilds the feed
            out["feed_error"] = f"{type(exc).__name__}: {exc}"[:200]
    return out


def matching_todos(todos: list[dict[str, Any]], text: str, same_action) -> list[dict[str, Any]]:
    """The open follow-up to-dos of one task that name this step. One report can raise several steps while the inbox
    shows one card (code review): a lone to-do is that step; among several only those that read as the same action."""
    if len(todos) == 1:
        return todos
    return [t for t in todos if same_action(text, str(t.get("title") or ""))]


def close_followup_todos(task_id: str, reason: str, text: str = "") -> list[dict[str, Any]]:
    """The owner said the follow-up is done, so its to-do closes too, and only its own. Inferred closures (a later
    task, age) leave the to-do open: the to-do list stays the owner's own record of steps."""
    if os.environ.get("INBOX_DRY_RUN") == "1":
        return []
    try:
        import owner_action_capture as capture
        todos = [t for t in capture.captured_items(task_id) if capture.is_open(t)
                 and capture.ref_parts(str(t.get("source_ref")))[1] in {"followup", "must"}]
        return [capture.close(t, reason) for t in matching_todos(todos, text, capture.same_action)]
    except Exception as exc:  # noqa: BLE001
        log(f"follow-up to-do close for {task_id} failed ({type(exc).__name__})")
        return []


def dismiss(item: dict[str, Any], *, via: str, reason: str = "") -> dict[str, Any]:
    """The owner says a follow-up step is done: it leaves the inbox and the CoS Review list, and its to-do closes.
    Nothing is sent to a worker."""
    if item.get("kind") != "followup" or not str(item.get("key") or "").startswith("f:"):
        return {"ok": False, "state": "refused", "message": "only a follow-up step can be dismissed; answer an ask with its code"}
    held = claim(str(item["key"]))
    if held is None:
        return {"ok": False, "state": "busy", "message": "another answer to this item is being sent right now"}
    try:
        if str(item["key"]) in answered_recently():
            return {"ok": False, "state": "answered", "message": "already dismissed"}
        why = " ".join((reason or f"the owner: done ({VIA_WORDS.get(via, via)})").split())[:200]
        log(f"{via} {item['key']} dismissed")
        if os.environ.get("INBOX_DRY_RUN") != "1":
            try:
                # The record first, the feed rebuild after, in the background: a rebuild took 12 to 14 minutes on
                # Dec 10 (23:53 to 00:07 UTC), and the phone showed "Sent: closing the step" all that time while a
                # code restart could cut the job off (code review).
                record_review([(str(item["key"])[2:], "owner", why)], rebuild=False)
            except Exception as exc:  # noqa: BLE001  the phone gets a line, never a 500
                log(f"{via} {item['key']} dismiss failed ({type(exc).__name__})")
                return {"ok": False, "state": "failed", "message": f"the close was not recorded ({type(exc).__name__}); try again"}
            mark_answered(str(item["key"]))
            threading.Thread(target=_rebuild_feed_quietly, name="review-feed", daemon=True).start()
            close_followup_todos(str(item.get("task_id") or ""), "the owner said it is done",
                                 str(item.get("context") or item.get("summary") or ""))
        mark_answered(str(item["key"]))
        record_sent(item, "Dismissed, done", via)
        return {"ok": True, "state": "dismissed", "message": f"dismissed: {item['summary']}"}
    finally:
        try:
            held.unlink()
        except OSError:
            pass


def sweep(apply: bool) -> dict[str, Any]:
    """Every open question and owner follow-up the closure rules settle, across the whole ledger and feed. With
    apply: questions are marked answered on their ledger rows (answer starts with SWEEP_PREFIX) and follow-ups get a
    complete record in the CoS Review actions, so every surface reads the same state. Follow-up to-dos stay open."""
    import inbox_closure
    at = now()
    rows = ledger_rows()
    led = inbox_closure.Ledger(rows)
    todos = owner_todos()
    questions = []
    for row in rows:
        for q in row.get("worker_questions") or []:
            why = inbox_closure.question_closed(row, q, led) if isinstance(q, dict) and not q.get("answered") else ""
            if why:
                questions.append({"task_id": row["id"], "qid": q.get("id"), "workstream": row.get("workstream"),
                                  "status": row.get("status"), "reason": why})
    actions = review_actions()
    followups = []
    for raw in feed_needs_you():
        kind = str(raw.get("kind") or "")
        if kind in RULING_KINDS:
            # A ruling a steer, a continuation or a later finished task settled leaves the CoS Review list too.
            why = "" if inbox_closure.review_record(actions, raw) else inbox_closure.ruling_closed(raw, led, actions)
            if inbox_closure.ruling_settled_for_good(why):
                followups.append({"item_id": raw.get("id"), "task_id": raw.get("task_id"),
                                  "workstream": raw.get("workstream"), "reason": why, "kind": kind,
                                  "summary": first_sentence(str(raw.get("summary") or ""), 120)})
            continue
        if kind != "followup" or str(raw.get("waits_on") or "owner") not in ("owner", ""):
            continue
        if inbox_closure.review_record(actions, raw):
            continue   # already recorded; the feed drops it on its next rebuild
        why = inbox_closure.followup_closed(raw, led, actions, at, todos)
        if why:
            followups.append({"item_id": raw.get("id"), "task_id": raw.get("task_id"), "workstream": raw.get("workstream"),
                              "reason": why, "summary": first_sentence(str(raw.get("summary") or ""), 120)})
    # Listed, never applied: an older sweep close may be moot by now in ways no rule reads (a deadline passed, another
    # path replaced it). `inbox.py reopen` brings back the ones CoS names.
    out: dict[str, Any] = {"applied": apply, "questions": questions, "followups": followups,
                           "reopen_candidates": reopenable(rows, led, at)}
    if not apply:
        return out
    if questions:
        stamp = iso(at)
        wanted = {(q["task_id"], q["qid"]): q["reason"] for q in questions}

        def mutate(payload):
            done = 0
            for row in payload.get("tasks", []):
                for q in row.get("worker_questions") or [] if isinstance(row, dict) else []:
                    why = wanted.get((row.get("id"), q.get("id"))) if isinstance(q, dict) else None
                    if why and not q.get("answered"):
                        q.update(answered=True, answered_at=stamp, answer=f"{inbox_closure.SWEEP_PREFIX}: {why}",
                                 closed_by="inbox-sweep")
                        done += 1
            return done
        out["questions_marked"] = owner_tabs._ledger().locked_mutation(mutate)
    if followups:
        out["review"] = record_review([(str(f["item_id"]), "inbox-sweep", f"settled: {f['reason']}")
                                       for f in followups if str(f.get("item_id") or "").startswith("task:")])
    log(f"sweep closed {len(questions)} question(s) and {len(followups)} follow-up(s)")
    return out


def command_reopen(args: argparse.Namespace) -> int:
    """`inbox.py reopen rt-x:q1 [rt-y:q2 ...]`: a question the inbox sweep closed comes back as open, when the current
    rules leave it open (see `sweep` "reopen_candidates"). An owner's or a steer's answer is never undone. A question
    still open on a finished task that collect() folded (FINISHED_ASK_HOURS) shows again for that long, from now."""
    import inbox_closure
    wanted = {}
    for ref in args.refs:
        match = re.fullmatch(r"(rt-[0-9a-f]{12}):(q\d+)", ref.strip())
        if not match:
            print(json.dumps({"ok": False, "reason": f"not a task:question ref like rt-0123456789ab:q1: {ref!r}"}))
            return 2
        wanted[(match.group(1), match.group(2))] = ref
    rows = ledger_rows()
    led = inbox_closure.Ledger(rows)
    allowed = {(c["task_id"], c["qid"]) for c in reopenable(rows, led, now())}
    # Deferred tasks always fold (their asks wait for the deferral), so reopen leaves them alone.
    folded_open = {(str(r.get("id")), str(q.get("id"))) for r in rows
                   if str(r.get("status") or "") in FINISHED_ROW - {"deferred"}
                   for q in inbox_closure.open_questions(r, led)}
    # A CoS close comes back only while nothing after the question settled it (a steer or a ruling the owner gave
    # later, for one), the same probe the sweep's closes pass (code review: reopen must never undo an owner answer).
    cos_closed = {(str(r.get("id")), str(q.get("id"))) for r in rows for q in r.get("worker_questions") or []
                  if isinstance(q, dict) and q.get("closed_by") == "cos-close" and q.get("answered")
                  and not inbox_closure.question_closed(r, {k: v for k, v in q.items()
                                                           if k not in ("answered", "answered_at", "answer",
                                                                        "closed_by")}, led)}
    results = {ref: "not a sweep-closed question the rules leave open; nothing changed" for ref in wanted.values()}
    stamp = iso(now())
    why = " ".join((args.reason or "reopened by CoS: the report still says the owner picks").split())[:200]

    def mutate(payload):
        done = 0
        for row in payload.get("tasks", []):
            for q in row.get("worker_questions") or [] if isinstance(row, dict) else []:
                key = (row.get("id"), q.get("id")) if isinstance(q, dict) else None
                if key in wanted and q.get("answered") and (
                        (key in allowed and q.get("closed_by") == "inbox-sweep") or
                        (key in cos_closed and q.get("closed_by") == "cos-close")):
                    reopen_question(q, stamp, why)
                    results[wanted[key]] = "reopened"
                    done += 1
                elif key in wanted and key in folded_open and not q.get("answered"):
                    q.update(reopened_at=stamp, reopened_why=why)   # folded, never closed: show it again
                    results[wanted[key]] = "reopened"
                    done += 1
        return done
    changed = (owner_tabs._ledger().locked_mutation(mutate) if wanted.keys() & (allowed | folded_open | cos_closed)
               else 0)
    log(f"reopen: {changed} question(s) back to open")
    print(json.dumps({"ok": all(v == "reopened" for v in results.values()), "results": results}, ensure_ascii=False))
    return 0 if changed == len(wanted) else 1


SETTLE_REASON = "answered in CoS chat"
# What a steer answers: a choice or a question. Never the owner's own follow-up step or a draft still to send, and
# never a failed or stuck notice (code review).
SETTLE_KINDS = {"ruling", "question", "go", "blocked"}


def settle(*, task_id: str = "", keys: list[str] | tuple[str, ...] = (), reason: str = "",
           items: list[dict[str, Any]] | None = None) -> list[str]:
    """Close the Needs you cards the owner already answered in the CoS chat, so answered asks never linger. With
    `task_id` (a CoS steer that relays the owner's answer to that task): the task's report rulings and questions
    (`f:` cards other than the owner's own follow-up steps, which a steer does not do for them) and the CoS chat asks
    linked to it. With `keys`: exactly those cards, any kind (CoS closing what the owner answered). Worker questions close
    through the steer itself (inbox_closure.py). Records go where the owner's own answers go (inbox-answered.json, and
    CoS Review actions for `f:` cards), so every surface agrees. Returns the keys closed."""
    task_id = str(task_id or "").strip()
    wanted = {str(k).strip() for k in keys if str(k).strip()}
    if not task_id and not wanted:
        return []
    why = " ".join((reason or SETTLE_REASON).split())[:200]
    if items is None:
        items = collect()["items"]
    done = answered_recently()
    picked = []
    for item in items:
        key = str(item.get("key") or "")
        if not key or key in done:
            continue
        if key in wanted:
            picked.append(item)
        elif task_id and key.startswith("f:") and item.get("task_id") == task_id and item.get("kind") in SETTLE_KINDS:
            picked.append(item)
        elif task_id and item.get("kind") == "cos_ask" and task_id in (item.get("linked_tasks") or []):
            picked.append(item)
    closed = []
    feed = [(str(i["key"])[2:], "owner", why) for i in picked if str(i["key"]).startswith("f:")]
    if feed and os.environ.get("INBOX_DRY_RUN") != "1":
        try:
            record_review(feed, rebuild=False)
        except Exception as exc:  # noqa: BLE001  the Inbox still closes it; the CoS Review list catches up at its sweep
            log(f"settle: CoS Review record failed ({type(exc).__name__})")
    for item in picked:
        mark_answered(str(item["key"]))
        closed.append(str(item["key"]))
    if closed:
        log(f"settle: {len(closed)} card(s) closed, {why}" + (f" (task {task_id})" if task_id else ""))
        if feed and os.environ.get("INBOX_DRY_RUN") != "1":
            threading.Thread(target=_rebuild_feed_quietly, name="review-feed", daemon=True).start()
    return closed


def command_settle(args: argparse.Namespace) -> int:
    """`inbox.py settle --task-id rt-x` (dispatch.py runs it after every CoS steer) or `inbox.py settle <key> ...`:
    close the Needs you cards the owner answered in the CoS chat. Prints the keys closed."""
    if not args.task_id and not args.keys:
        print(json.dumps({"ok": False, "reason": "give card keys or --task-id"}))
        return 2
    closed = settle(task_id=args.task_id, keys=args.keys, reason=args.reason)
    missing = [k for k in args.keys if k not in closed]
    print(json.dumps({"ok": not missing, "closed": closed, "not_open": missing}, ensure_ascii=False))
    return 0 if not missing else 1


def command_close(args: argparse.Namespace) -> int:
    """`inbox.py close rt-x:q2 [...] --reason "<why>"`: CoS closes an open question on a finished task (done, failed,
    cancelled or deferred) that no longer needs the owner, with no steer and no continuation (a card can stay in Needs you after
    later work resolved it, and `dismiss` only finds follow-up steps). The question is marked answered with "Closed by CoS: <why>" and closed_by
    "cos-close", which, like the sweep's close, is no answer: it settles none of the task's other questions and closes
    no to-do. A question on a queued or running task is refused, since its worker still waits on it: answer it.
    `inbox.py reopen` brings a closed one back. Workers never run it (guardrail rule 15)."""
    wanted = {}
    for ref in args.refs:
        match = re.fullmatch(r"(rt-[0-9a-f]{12}):(q\d+)", ref.strip())
        if not match:
            print(json.dumps({"ok": False, "reason": f"not a task:question ref like rt-0123456789ab:q1: {ref!r}"}))
            return 2
        wanted[(match.group(1), match.group(2))] = ref
    why = " ".join((args.reason or "").split())[:200]
    if not why:
        print(json.dumps({"ok": False, "reason": "give --reason: why the question no longer needs the owner"}))
        return 2
    import inbox_closure
    results = {ref: "no such question" for ref in wanted.values()}
    stamp = iso(now())

    def mutate(payload):
        done = 0
        for row in payload.get("tasks", []):
            if not isinstance(row, dict):
                continue
            status = str(row.get("status") or "")
            for q in row.get("worker_questions") or []:
                key = (row.get("id"), q.get("id")) if isinstance(q, dict) else None
                if key not in wanted:
                    continue
                ref = wanted[key]
                if q.get("answered"):
                    results[ref] = "already closed or answered; nothing changed"
                elif status not in FINISHED_ROW:
                    results[ref] = f"its task is {status or 'not finished'}: the worker still waits on it, so answer it"
                else:
                    q.update(answered=True, answered_at=stamp, closed_by="cos-close",
                             answer=f"{inbox_closure.COS_CLOSE_PREFIX}: {why}")
                    results[ref] = "closed"
                    done += 1
        return done
    changed = owner_tabs._ledger().locked_mutation(mutate)
    log(f"close: {changed} question(s) on finished tasks closed by CoS")
    print(json.dumps({"ok": all(v == "closed" for v in results.values()), "results": results}, ensure_ascii=False))
    return 0 if changed == len(wanted) else 1


def reopenable(rows: list[dict[str, Any]], led: Any, at: datetime) -> list[dict[str, Any]]:
    """Questions the sweep closed that the rules now leave open, asked in the last LIVE_HOURS (it
    closed two questions because their tasks finished on the default, while both reports
    still said the owner picks). Only the sweep's own closes come back; an owner's or a steer's answer never does."""
    import inbox_closure
    out = []
    cutoff = at - timedelta(hours=LIVE_HOURS)
    for row in rows:
        for q in row.get("worker_questions") or []:
            if not (isinstance(q, dict) and q.get("answered") and q.get("closed_by") == "inbox-sweep"
                    and str(q.get("answer") or "").startswith(inbox_closure.SWEEP_PREFIX)
                    and parse_time(q.get("asked_at")) > cutoff):
                continue
            probe = {k: v for k, v in q.items() if k not in ("answered", "answered_at", "answer", "closed_by")}
            if not inbox_closure.question_closed(row, probe, led):
                out.append({"task_id": row.get("id"), "qid": q.get("id"), "workstream": row.get("workstream"),
                            "status": row.get("status"), "was": str(q.get("answer") or "")[:160]})
    return out


def reopen_question(q: dict[str, Any], stamp: str, why: str) -> None:
    """Back to open, keeping what the sweep had said under reopened_from."""
    q["reopened_from"] = {k: q.get(k) for k in ("answered_at", "answer", "closed_by")}
    for k in ("answered_at", "answer", "closed_by"):
        q.pop(k, None)
    q.update(answered=False, reopened_at=stamp, reopened_why=why)


def command_sweep(args: argparse.Namespace) -> int:
    if os.environ.get("INBOX_SWEEP_DISABLED") == "1":
        print(json.dumps({"skipped": "INBOX_SWEEP_DISABLED=1"}))
        return 0
    before = collect()
    out = sweep(args.apply)
    out["live_before"] = len([i for i in before["items"] if i.get("group") != "defaulted"])
    if args.apply:
        out["live_after"] = len([i for i in collect()["items"] if i.get("group") != "defaulted"])
    print(json.dumps(out, ensure_ascii=False, indent=None if args.apply else 1))
    return 0


def resolve_items(refs: list[str], task_id: str) -> list[tuple[str, dict[str, Any] | None, str]]:
    """(ref, live follow-up item or None, problem) for numbers from the last list, or the task's follow-up."""
    live = collect()["items"]
    if task_id:
        hits = [i for i in live if i["kind"] == "followup" and i.get("task_id") == task_id]
        if not hits:
            # A follow-up the rules already folded (a later task, age) is still the owner's to close by name, so
            # their "done" also closes its to-do; one already recorded in CoS Review stays closed.
            rows = {str(r.get("id")): r for r in ledger_rows()}
            actions = review_actions()
            import inbox_closure
            for raw in feed_needs_you():
                if (raw.get("kind") == "followup" and raw.get("task_id") == task_id
                        and str(raw.get("waits_on") or "owner") in ("owner", "")
                        and not inbox_closure.review_record(actions, raw)):
                    item = feed_item(raw, rows.get(task_id))
                    if item:
                        hits.append(item)
        return [(task_id, hits[0] if hits else None, "" if hits else "no open follow-up on that task")]
    snap = load_json(snapshot_path(), {})
    if not snap.get("items") or parse_time(snap.get("generated_at")) < now() - timedelta(hours=SNAPSHOT_MAX_HOURS):
        return [(r, None, "no recent list; run inbox.py list --steps and show it first") for r in refs]
    out = []
    for ref in refs:
        if not ref.isdigit() or not 1 <= int(ref) <= len(snap["items"]):
            out.append((ref, None, f"no item {ref} in the last list"))
            continue
        listed = snap["items"][int(ref) - 1]
        item = next((i for i in live if i["key"] == listed["key"]), None)
        if item is None:
            out.append((ref, None, "already settled or no longer live"))
        elif item["version"] != listed["version"]:
            out.append((ref, None, "this step changed since the list; say inbox steps to see it again"))
        elif item["kind"] != "followup":
            out.append((ref, None, "that is an ask, not a follow-up step; answer it with a code like 1a"))
        else:
            out.append((ref, item, ""))
    return out


def command_done(args: argparse.Namespace) -> int:
    """`inbox.py done 7` (CoS, after `list --steps`): show what would close and ask for the owner's yes;
    `inbox.py done 7 --confirm` closes it. `--task-id rt-x` names the task instead of a number."""
    refs = [r for raw in args.refs for r in re.split(r"[\s,]+", raw) if r]
    if not refs and not args.task_id:
        print(json.dumps({"ok": False, "reason": "give list numbers (inbox.py list --steps) or --task-id"}))
        return 2
    results = []
    for ref, item, problem in resolve_items(refs, args.task_id):
        if item is None:
            results.append({"ref": ref, "ok": False, "line": f"{ref}: {problem}, nothing closed"})
            continue
        if not args.confirm:
            results.append({"ref": ref, "ok": True, "confirm_needed": True,
                            "line": f"{ref} · {item['summary']}: close it as done? Say yes to confirm."})
            continue
        out = dismiss(item, via="cos-list", reason=args.reason)
        results.append({"ref": ref, "ok": out["ok"], "state": out["state"],
                        "line": f"{ref} · {item['workstream_name']}: " + ("closed as done" if out["ok"] else f"not closed: {out['message']}")})
    print(json.dumps({"ok": all(r["ok"] for r in results), "confirmed": bool(args.confirm), "results": results},
                     ensure_ascii=False))
    return 0 if all(r["ok"] for r in results) else 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    lst = sub.add_parser("list")
    lst.add_argument("--steps", action="store_true", help="also number the owner's follow-up steps")
    lst.set_defaults(func=command_list)
    sub.add_parser("json").set_defaults(func=command_json)
    answer = sub.add_parser("answer")
    answer.add_argument("codes", nargs="+")
    answer.set_defaults(func=command_answer)
    for name in ("done", "dismiss"):
        done = sub.add_parser(name, help="close follow-up steps the owner says are done (asks first without --confirm)")
        done.add_argument("refs", nargs="*", help="numbers from the last list --steps")
        done.add_argument("--task-id", default="", help="the task whose follow-up is done, instead of a number")
        done.add_argument("--reason", default="", help="the owner's words, shown on the CoS Review Past row")
        done.add_argument("--confirm", action="store_true", help="the owner said yes: close it")
        done.set_defaults(func=command_done)
    sw = sub.add_parser("sweep", help="close questions and follow-ups a later answer, task or age already settled")
    sw.add_argument("--apply", action="store_true", help="write it back (ledger, CoS Review actions); else a dry run")
    sw.set_defaults(func=command_sweep)
    ro = sub.add_parser("reopen", help="bring back questions the sweep closed that the rules now leave open")
    ro.add_argument("refs", nargs="+", help="task:question refs, as in rt-0123456789ab:q1")
    ro.add_argument("--reason", default="", help="why, kept on the question")
    ro.set_defaults(func=command_reopen)
    cl = sub.add_parser("close", help="CoS closes a finished task's question that no longer needs the owner (no worker)")
    cl.add_argument("refs", nargs="+", help="task:question refs, as in rt-0123456789ab:q2")
    cl.add_argument("--reason", required=True, help="why it no longer needs the owner, kept on the question")
    cl.set_defaults(func=command_close)
    st = sub.add_parser("settle", help="close Needs you cards the owner answered in the CoS chat")
    st.add_argument("keys", nargs="*", help="card keys, as in c:0123456789abcdef or f:task:rt-0123456789ab")
    st.add_argument("--task-id", default="", help="the task CoS steered with the owner's answer: its rulings and linked asks")
    st.add_argument("--reason", default="", help="why, kept on the CoS Review record")
    st.set_defaults(func=command_settle)
    decision = sub.add_parser("decision", help="CoS's own owner decisions in Needs you (add, close, list)")
    dsub = decision.add_subparsers(dest="action")
    add = dsub.add_parser("add", help="add a decision with options and a lean")
    add.add_argument("--question", required=True, help="the question itself, one line, as the card title")
    add.add_argument("--option", action="append", default=[], help='"Label: one sentence", two to six, in order')
    add.add_argument("--lean", default="", help="the leaning option's letter")
    add.add_argument("--reason", default="", help="why the lean, one sentence")
    add.add_argument("--context", default="", help="the situation in one or two sentences")
    add.add_argument("--task-id", default="", help="the task the answer steers (rt-...); none records a ruling")
    add.add_argument("--workstream", default="", help="the workstream slug (defaults to the task's)")
    add.add_argument("--record-only", default="", help="letters whose answer starts no work, as in c or b,c")
    add.set_defaults(func=command_decision_add)
    close = dsub.add_parser("close", help="close a decision the owner answered elsewhere or that no longer applies")
    close.add_argument("id")
    close.add_argument("--reason", default="", help="the owner's words, or why it no longer applies")
    close.set_defaults(func=command_decision_close)
    dsub.add_parser("list", help="open CoS decisions as JSON").set_defaults(func=command_decision_list)
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

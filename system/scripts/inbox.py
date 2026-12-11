#!/usr/bin/env python3
"""inbox.py: the live asks waiting on the owner, as one numbered list in CoS and as cards on the phone inbox page.

The summary and options must be clearly laid out (rt-9ec7257b48de), so every ask has the same shape, in the CoS
list and on the page:

  1. a one-line summary in plain words that names the workstream and what is being decided, with no task ids,
     question ids, paths or code;
  2. the options as separate choices: a bold short label, one sentence, the worker's default or lean marked, and
     the exact reply the choice sends;
  3. context below (kind, age, task state, the worker's tab), folded on the page when long.

Live asks only. Shown: the newest open ask-cos question on a running or blocked task, and the CoS Review feed's
Needs-you rulings, follow-ups, failures and go asks from the last ``LIVE_HOURS`` hours. Folded into one line each:
older items, questions on finished tasks, drafts (sent only on the owner's word in CoS) and tasks stuck in the
queue. Nothing here changes those records; folding is display only.

Commands (CoS runs them; workers never do, a guardrail rule)::

    python3 system/scripts/inbox.py list            # the numbered list, Markdown for the CoS chat
    python3 system/scripts/inbox.py list --steps    # the same, plus the owner's follow-up steps (folded otherwise)
    python3 system/scripts/inbox.py answer 1a 3b    # send those picks, one steer each
    python3 system/scripts/inbox.py json            # the items as JSON (the page server reads the same)
    python3 system/scripts/inbox.py done 7          # a follow-up step the owner says is done: shows it, asks yes
    python3 system/scripts/inbox.py done 7 --confirm   # after the owner's yes: closes it, its to-do too
    python3 system/scripts/inbox.py sweep [--apply] # settle what a later answer, task or age already closed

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
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import owner_tabs  # noqa: E402

LIVE_HOURS = 72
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
RECORD_ONLY_RE = re.compile(r"^(drop|hold|veto|do not|don't|no vetoes|skip)\b", re.I)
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


def state_dir() -> Path:
    return Path(os.environ.get("INBOX_STATE_DIR") or root() / "system" / "state")


def feed_file() -> Path:
    return Path(os.environ.get("INBOX_FEED_FILE") or root() / "system" / "state" / "cos-review-feed.json")


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def log(line: str) -> None:
    path = root() / "system" / "state" / "logs" / "inbox.log"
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
        # which dispatch.py reads as a permission answer and presses the dialog (rt-7ba64c748b09).
        reply = label.strip().lower() if question.get("permission_prompt") and label.strip().lower() in ("allow", "deny") \
            else f"Answer to your question: ({letter}) {label}"
        options.append(_option(letter, text, reply,
                               record_only=not live and bool(RECORD_ONLY_RE.match(label)), default=letter == default))
    subject = question.get("summary") or asked_sentence(str(question.get("question") or ""))
    context = plain(str(question.get("question") or ""))
    return {
        "key": f"q:{row.get('id')}:{qid}", "kind": "question", "task_id": row.get("id"), "qid": qid,
        "workstream": slug, "workstream_name": name,
        "summary": f"{name} {KIND_WORDS['question']}: {sentence_case(plain(subject))}",
        "context": context, "at": iso(asked), "age": age_label(asked), "state": _row_state(row), "tab": _tab(row),
        "continues": not live, "options": options,
        "version": hashlib.sha256(f"{row.get('attempt_id')}|{qid}|{question.get('asked_at')}".encode()).hexdigest()[:12],
        "note": f"{older_open} earlier question{'s' if older_open != 1 else ''} on this task folded" if older_open else "",
    }


def _decision_sentence(item: dict[str, Any]) -> str:
    """For a ruling: the sentence just before 'Options:' in the report, which usually names what is being decided."""
    report = str(item.get("report_markdown") or "")
    head = re.split(r"\bOptions:\s*\(a\)", report, maxsplit=1)[0] if "Options:" in report else ""
    sentences = [s for s in re.split(r"(?<=[a-z0-9)][.?!])\s+(?=[A-Za-z(])", plain(head)) if re.search(r"\w{3}", s)]
    return first_sentence(sentences[-1]) if sentences else ""


def feed_item(item: dict[str, Any], row: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """A CoS Review feed item as an inbox item. The feed file is written by scripts any agent could also write, so
    the task's workstream and state come from its ledger row: a feed item whose task has no row, or whose row is in
    another workstream, is dropped (security review, rt-9ec7257b48de)."""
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
        subject = _decision_sentence(item) or first_sentence(summary_src)
    else:
        subject = re.sub(r"^(?:failed|blocked|stalled)\s*:\s*", "", first_sentence(summary_src), flags=re.I)
    options = []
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
    return {
        "key": f"f:{item.get('id')}", "kind": kind, "task_id": item.get("task_id"), "qid": "",
        "workstream": slug, "workstream_name": name,
        "summary": f"{name} {KIND_WORDS.get(kind, 'needs you')}: {sentence_case(subject)}",
        "context": plain(str(item.get("meaning") or item.get("summary") or "")), "at": iso(at), "age": age_label(at),
        "state": f"task {status or 'unknown'}", "tab": owner_tabs.owner_title(slug) if slug else "",
        "continues": status not in LIVE_ROW, "options": options,
        "version": hashlib.sha256(json.dumps([item.get("id"), item.get("updated_at"), status, text_of(options)],
                                             ensure_ascii=False).encode()).hexdigest()[:12],
        "note": "",
    }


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


def collect() -> dict[str, Any]:
    """Live items (ordered, actionable first) and the folded counts. Questions and follow-ups that a steer, a
    continuation, a later task or the owner already settled (inbox_closure.py) never show, even before
    ``sweep --apply`` writes that back; they count under ``closed``."""
    import inbox_closure
    at = now()
    cutoff = at - timedelta(hours=LIVE_HOURS)
    answered = answered_recently()
    folded = {"finished_questions": 0, "older": 0, "drafts": 0, "stalled": 0, "closed": 0}
    items: list[dict[str, Any]] = []
    asked_tasks: set[str] = set()
    all_rows = ledger_rows()
    led = inbox_closure.Ledger(all_rows)
    actions = review_actions()
    for row in all_rows:
        waiting = [q for q in row.get("worker_questions") or [] if isinstance(q, dict) and not q.get("answered")]
        open_q = inbox_closure.open_questions(row, led)
        folded["closed"] += len(waiting) - len(open_q)
        if not open_q:
            continue
        status = str(row.get("status") or "")
        if status in FINISHED_ROW:
            folded["finished_questions"] += len(open_q)
            continue
        if status == "blocked" and parse_time(row.get("updated_at")) < cutoff:
            folded["older"] += 1
            continue
        if status not in LIVE_ROW and status != "blocked":
            continue
        item = question_item(row, open_q[-1], len(open_q) - 1)
        if item["key"] in answered:
            continue
        items.append(item)
        asked_tasks.add(str(row.get("id")))
    rows = led.by_id
    for raw in feed_needs_you():
        if str(raw.get("task_id") or "") in asked_tasks:
            continue
        kind = str(raw.get("kind") or "")
        if kind == "followup" and str(raw.get("waits_on") or "owner") not in ("owner", ""):
            continue
        if kind == "followup" and inbox_closure.followup_closed(raw, led, actions, at):
            folded["closed"] += 1
            continue
        if parse_time(raw.get("updated_at")) < cutoff:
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
        if item and item["options"] and item["key"] not in answered:
            items.append(item)
    order = {kind: i for i, kind in enumerate(ACTIONABLE_KINDS)}
    items.sort(key=lambda i: (order.get(i["kind"], 9), -parse_time(i["at"]).timestamp()))
    return {"generated_at": iso(at), "items": items, "folded": folded}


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
    return ", ".join(parts)


# --- the CoS list ---------------------------------------------------------------------------------------------------

def option_effect(item: dict[str, Any], option: dict[str, Any]) -> str:
    if option.get("record_only"):
        return "records it, starts nothing"
    return "starts a worker to continue" if item.get("continues") else "goes to the running worker"


def listed(data: dict[str, Any], with_steps: bool) -> list[dict[str, Any]]:
    """The numbered items: asks, then (only when asked for) the owner's follow-up steps."""
    return [i for i in data["items"] if with_steps or i["kind"] not in STEP_KINDS]


def render_list(data: dict[str, Any], pt_label: str, with_steps: bool = False) -> str:
    items = listed(data, with_steps)
    asks = [i for i in items if i["kind"] not in STEP_KINDS]
    lines = [f"**Waiting on you: {len(asks)} live ask{'s' if len(asks) != 1 else ''}** ({pt_label})", ""]
    if not items:
        lines.append("Nothing is waiting on you right now.")
    for n, item in enumerate(items, 1):
        if item["kind"] in STEP_KINDS and (n == 1 or items[n - 2]["kind"] not in STEP_KINDS):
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
    steps = sum(1 for i in data["items"] if i["kind"] in STEP_KINDS)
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
    try:
        from zoneinfo import ZoneInfo
        local = stamp.astimezone(ZoneInfo("America/Los_Angeles"))
        return local.strftime("%a %b %d, %I:%M %p PT").replace(" 0", " ")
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
    stands out (security review, rt-9ec7257b48de)."""
    path = state_dir() / SENT_FILE
    rows = [r for r in load_json(path, []) if isinstance(r, dict)
            and parse_time(r.get("at")) > now() - timedelta(hours=SNAPSHOT_MAX_HOURS)]
    rows.append({"at": iso(now()), "via": via, "workstream_name": item.get("workstream_name"), "label": label})
    write_json(path, rows[-20:])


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
        if str(item.get("key")) in answered_recently():
            return {"ok": False, "state": "answered", "message": "already answered"}
        out = _deliver(item, text, record_only=record_only, via=via)
        if out["ok"]:
            record_sent(item, label or "your answer", via)
        return out
    finally:
        try:
            held.unlink()
        except OSError:
            pass


def _deliver(item: dict[str, Any], text: str, *, record_only: bool, via: str) -> dict[str, Any]:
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
    try:
        proc = subprocess.run(cmd, cwd=str(root()), capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"{via} {item['key']} failed: {exc}")
        return {"ok": False, "state": "failed", "message": f"the steer did not run: {exc}"}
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
        mark_answered(item["key"])
    log(f"{via} {item['key']} {'ok' if ok else 'failed'} ({status or proc.returncode})")
    return {"ok": ok, "state": status or ("sent" if ok else "failed"), "message": message}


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
                record_review([(str(item["key"])[2:], "owner", why)])
            except Exception as exc:  # noqa: BLE001  the phone gets a line, never a 500
                log(f"{via} {item['key']} dismiss failed ({type(exc).__name__})")
                return {"ok": False, "state": "failed", "message": f"the close was not recorded ({type(exc).__name__}); try again"}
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
        if str(raw.get("kind") or "") != "followup" or str(raw.get("waits_on") or "owner") not in ("owner", ""):
            continue
        if inbox_closure.review_record(actions, raw):
            continue   # already recorded; the feed drops it on its next rebuild
        why = inbox_closure.followup_closed(raw, led, actions, at)
        if why:
            followups.append({"item_id": raw.get("id"), "task_id": raw.get("task_id"), "workstream": raw.get("workstream"),
                              "reason": why, "summary": first_sentence(str(raw.get("summary") or ""), 120)})
    out: dict[str, Any] = {"applied": apply, "questions": questions, "followups": followups}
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


def command_sweep(args: argparse.Namespace) -> int:
    if os.environ.get("INBOX_SWEEP_DISABLED") == "1":
        print(json.dumps({"skipped": "INBOX_SWEEP_DISABLED=1"}))
        return 0
    before = collect()
    out = sweep(args.apply)
    out["live_before"] = len(before["items"])
    if args.apply:
        out["live_after"] = len(collect()["items"])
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
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

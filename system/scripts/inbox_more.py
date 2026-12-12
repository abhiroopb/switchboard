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
import json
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
PICK_MARK = re.compile(r"\s*\((?:I'?d pick this|recommended|my pick|lean(?:,\s*default)?|default,\s*lean)\)\s*", re.I)
# "(lean, default)" or "(default)": CoS says the work goes ahead on it unless the owner says otherwise. Such an ask
# waits on nobody, so it stays off Needs you; every other CoS chat ask is a live ask there.
DEFAULT_MARK = re.compile(r"\((?:[^()]*,\s*)?default(?:,[^()]*)?\)", re.I)
GOES_AHEAD = re.compile(r"\b(?:going ahead with|goes ahead with|go ahead with|carries on with)\b[^.]{0,40}\bunless\b", re.I)
SUPERSEDE_LABEL_MIN = 8    # a newer ask sharing a label this long re-asks the older one
CALLBACK = re.compile(r"^\s*(?:\[|<|Same-task steer|Heads-up from)")


def _text_of(row: dict[str, Any]) -> str:
    content = (row.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


BOLD_LEAD = re.compile(r"^\s*\*\*(?P<bold>[^*\n]{3,240}?)\*\*")
MD_LINK = re.compile(r"\[(?P<label>[^\]\n]{1,120})\]\((?P<url>(?:https?|obsidian)://[^)\s]+)\)")
BARE_URL = re.compile(r"(?<![(\[])\bhttps?://[^\s)>\]]+")


def headline_of(lines: list[str], question: str = "") -> str:
    """The card title for a CoS message (a title once ran three sentences into the first bullet). The message's opening bold span when it has one; else the question line
    just above the options when it asks something; else the first sentence of the first line. Never past a newline."""
    first = next((line for line in lines if line.strip() and not line.strip().startswith(">")), "")
    bold = BOLD_LEAD.match(first)
    if bold:
        return bold.group("bold").strip().rstrip(":").strip()
    if question.rstrip().endswith("?"):
        return question.strip()
    flat = re.sub(r"\*\*|__|`", "", first).strip()
    return inbox.first_sentence(flat, 10_000) if flat else question.strip()


def body_markdown(lines: list[str]) -> str:
    """The message's own Markdown for the opened card, minus its bold headline (the title shows it) and with blank-line
    runs collapsed: newlines, bullets, bold lead-ins and quotes kept as CoS wrote them."""
    out = list(lines)
    for index, line in enumerate(out):
        if not line.strip():
            continue
        bold = BOLD_LEAD.match(line)
        if bold:
            out[index] = line[bold.end():].lstrip(" :.")
        break
    return md_spaced("\n".join(out))


LIST_LINE = re.compile(r"^\s*(?:[-*+]|\d{1,2}[.)])\s+\S")


def md_spaced(text: str) -> str:
    """Markdown every renderer reads alike: a blank line before a list that follows a paragraph line, and no runs of
    blank lines."""
    out: list[str] = []
    for line in str(text or "").splitlines():
        line = line.rstrip()
        if out and out[-1].strip() and LIST_LINE.match(line) and not LIST_LINE.match(out[-1]) \
                and not out[-1].startswith((" ", "\t")):
            out.append("")
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def message_links(text: str) -> list[dict[str, str]]:
    """The links a CoS message carries, labelled, without duplicates, so the card shows them as Open links."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in MD_LINK.finditer(text):
        url = m.group("url")
        if url not in seen:
            seen.add(url)
            out.append({"label": inbox.plain(m.group("label")) or "Open", "url": url})
    for m in BARE_URL.finditer(MD_LINK.sub("", text)):
        url = m.group(0).rstrip(".,;:")
        if url not in seen:
            seen.add(url)
            out.append({"label": "Open", "url": url})
    return out[:6]


# A topic header in a CoS message that covers several things ("**⚙️ Home Network: the VPN is ready.**"): a bold lead
# that opens with an emoji, after a blank line. A reply that said "I've started 📁 Garden Plan as a new workstream" and
# then asked about the VPN under its own header used to become a card titled with the Garden Plan line, linked to that
# task, with no choice of its own in it.
TOPIC_HEAD = re.compile(r"^\*\*[\u2190-\u21FF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF\U0001f000-\U0001faff]")


def topic_start(lines: list[str], start: int, end: int) -> int:
    """Where the ask's own topic starts: the last topic header in lines[start:end] with text above it, else start."""
    seen_text = False
    found = start
    for j in range(start, end):
        line = lines[j]
        if seen_text and TOPIC_HEAD.match(line.strip()) and (j == 0 or not lines[j - 1].strip()):
            found = j
        if line.strip():
            seen_text = True
    return found


def parse_asks(text: str) -> list[dict[str, Any]]:
    """The numbered blockquote option runs in one CoS reply. Each gets its title (the line just before it) and the
    reply's lead as its situation. `headline`, `lead_md`, `after_md` and `links` keep the message's own Markdown for
    the card."""
    lines = text.splitlines()
    asks = []
    i = 0
    region = 0          # where this ask's part of the message starts (after the previous ask's options)
    while i < len(lines):
        if not OPTION_LINE.match(lines[i]):
            i += 1
            continue
        start = i
        options = []
        while i < len(lines) and OPTION_LINE.match(lines[i]):
            n, label, rest = OPTION_LINE.match(lines[i]).groups()
            lean = bool(PICK_MARK.search(label) or PICK_MARK.search(rest))
            default = bool(DEFAULT_MARK.search(label) or DEFAULT_MARK.search(rest[:40]))
            label = DEFAULT_MARK.sub(" ", label)
            label = PICK_MARK.sub(" ", label).strip().rstrip(":").strip()
            body = PICK_MARK.sub(" ", rest).strip().lstrip(":").strip()
            options.append({"n": n, "label": label, "body": body, "lean": lean, "default": default})
            i += 1
        if len(options) < 2:
            continue
        before = [line.strip() for line in lines[:start] if line.strip() and not line.strip().startswith(">")]
        title = re.sub(r"\*\*|__|`", "", before[-1] if before else "").strip().rstrip(":")
        own = topic_start(lines, region, start)   # an earlier topic in the same reply is not part of this ask
        scoped = [line.strip() for line in lines[own:start] if line.strip() and not line.strip().startswith(">")]
        lead = re.sub(r"\*\*|__|`", "", " ".join(scoped[:-1] or scoped[:1]))
        after = " ".join(line.strip() for line in lines[i:i + 4] if line.strip() and not line.strip().startswith(">"))
        going = any(o["default"] for o in options) or bool(GOES_AHEAD.search(after) or GOES_AHEAD.search(title))
        mine = [line for line in lines[own:start] if not line.strip().startswith(">")]
        nxt = next((j for j in range(i, len(lines)) if OPTION_LINE.match(lines[j])), len(lines))
        # Text after the options belongs to this ask unless another ask follows in the same message.
        tail = lines[i:] if nxt == len(lines) else []
        tail = [line for line in tail if not line.strip().startswith(">")]
        question = before[-1] if before else ""
        asks.append({"cut": own > region, "title": title, "lead": lead, "options": options, "going": going,
                     "headline": headline_of(mine, re.sub(r"\*\*|__|`", "", question).strip()),
                     "lead_md": body_markdown(mine), "after_md": "\n".join(tail).strip(),
                     "links": message_links("\n".join(lines[own:start] + tail)),
                     "section": "\n".join(lines[own:start] + tail)})
        region = i
    return asks


BARE_PICK = re.compile(r"^\s*(?:option\s*)?(\d)\s*[.)]?\s*$", re.I)


def picked(text: str, ask: dict[str, Any]) -> bool:
    """A bare pick ("1", "option 2", "2.") or a message that opens with one of the ask's labels."""
    t = " ".join(text.lower().split())
    m = BARE_PICK.match(t)
    if m:
        return any(o["n"] == m.group(1) for o in ask["options"])
    return any(len(o["label"]) >= 4 and t.startswith(o["label"].lower()) for o in ask["options"])


def picked_by_line(text: str, ask: dict[str, Any]) -> bool:
    """One line of a longer message opens with one of the ask's labels (the owner may answer four things in one
    message, one line each: "small fix now, bigger move after the trip (lean)" on its own line)."""
    for line in re.split(r"\n| ⏎ ", text):
        line = re.sub(r"^\s*(?:[-*>]\s*|\d[.)]\s*)?", "", line).strip()
        if line and not BARE_PICK.match(line) and _line_picks(line, ask):
            return True
    return False


def _line_picks(line: str, ask: dict[str, Any]) -> bool:
    """A line of a longer message picks an option when it opens with the label as whole words, is no question, and
    (for a short label such as "Keep" or "Wait") says little else: "keep me posted" or "Wait, why did it fail?" are
    not picks."""
    t = " ".join(line.lower().split())
    if t.endswith("?"):
        return False
    for option in ask["options"]:
        label = option["label"].lower()
        if len(label) < 4 or not t.startswith(label):
            continue
        rest = t[len(label):]
        if rest and rest[0].isalnum():
            continue
        if len(label) >= SUPERSEDE_LABEL_MIN or not re.sub(r"[\s.,:;!()\-·]|\blean\b|\bdefault\b", "", rest):
            return True
    return False


CHAT_ANSWER_MAX = 300
NAMED_LABEL_MIN = 5


NEGATION = re.compile(r"\b(?:not|no|don'?t|do not|never|skip|without|instead of|rather than)\b(?:\W+\w+){0,2}\W*$")
PICK_CUE = re.compile(r"(?:^|[.,;:!]\s*|\b(?:yes|yep|ok|okay|sure|go|do|let'?s|pick|choose|take|with|to|for)\s+)$")


def named_one(text: str, ask: dict[str, Any]) -> bool:
    """A short chat reply that picks exactly one of the newest ask's options by name and asks nothing back
    ("Yes to the VPN. Let's do monthly" to "> 1. **Monthly (lean):** ..." / "> 2. **Annual:**").
    The label must stand as the pick: at the start of a sentence or after a pick word ("do", "go with", "yes to"),
    ending the sentence, with no "not" or "don't" just before it (code review: "Not monthly", "the annual review",
    "pause the worker" are not picks)."""
    t = " ".join(text.lower().split())
    if not t or len(t) > CHAT_ANSWER_MAX or "?" in t:
        return False
    hits = []
    for o in ask["options"]:
        label = o["label"].lower()
        if len(label) < NAMED_LABEL_MIN:
            continue
        for m in re.finditer(rf"(?<![\w-]){re.escape(label)}(?=\s*(?:[.,;:!)]|$|\s(?:please|then|now|plan|option)\b))", t):
            before = t[:m.start()]
            if PICK_CUE.search(before) and not NEGATION.search(before):
                hits.append(o)
                break
    return len(hits) == 1


def _same(a: set[str], b: set[str]) -> bool:
    # Two shared labels, or most of the smaller set, is the same ask restated (CoS rewords one option of three).
    return bool(a) and bool(b) and (a == b or len(a & b) >= max(2, (min(len(a), len(b)) + 1) // 2))


REPORT_TAG = re.compile(r"^\s*\[(?P<name>[^\]\n]*?)\s*·\s*(?P<task>rt-[0-9a-f]{12})\]")
TASK_ID = re.compile(r"\brt-[0-9a-f]{12}\b")


def _bare_name(name: str) -> str:
    """"📊 Switchboard Maintenance" -> "switchboard maintenance": the workstream name without its emoji, for matching."""
    return " ".join(re.sub(r"[^\w\s&'-]", " ", name).lower().split())


def linked_tasks(text: str, reports: list[tuple[str, str]], lone_report: bool = True) -> list[str]:
    """The tasks a CoS chat ask is about: task ids it names, and the worker reports it answers (the
    `[📊 Switchboard Maintenance · rt-…] done: …` callbacks since the owner last typed). With one report waiting, the ask
    presents that one; with several, those whose workstream name the ask names."""
    found = list(dict.fromkeys(TASK_ID.findall(text)))
    lowered = _bare_name(text)
    named = [task for name, task in reports if _bare_name(name) and _bare_name(name) in lowered]
    for task in (named or ([reports[0][1]] if len(reports) == 1 and lone_report else [])):
        if task not in found:
            found.append(task)
    return found


def _carded(ask: dict[str, Any], task_cards: dict[str, set[int]] | None) -> bool:
    """The report card wins (one choice used to show as two cards, and both got answered): an ask about a task that has, or had today, its own card with the same number of options is that
    card restated, so it is not raised again."""
    count = len(ask["options"])
    return any(count in (task_cards or {}).get(task, set()) for task in ask.get("tasks") or [])


def cos_asks(at: datetime, worker_labels: list[set[str]], skip_keys: set[str],
             rows: list[dict[str, Any]] | None = None,
             task_cards: dict[str, set[int]] | None = None) -> list[dict[str, Any]]:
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
    reports: list[tuple[str, str]] = []     # worker reports since the owner last typed: what CoS's next reply presents
    for row in rows:
        if row.get("isSidechain") or row.get("isMeta"):
            continue
        when = inbox.parse_time(row.get("timestamp"))
        if when < cutoff:
            continue
        text = _text_of(row)
        if row.get("type") == "user":
            tag = REPORT_TAG.match(text)
            if tag:
                reports = [r for r in reports if r[1] != tag.group("task")] + [(tag.group("name"), tag.group("task"))]
            if text.strip() and not CALLBACK.match(text):
                reports = []
                # A pick answers the newest open ask before it, never an older one with the same numbers.
                newest = next((a for a in reversed(found) if not a["closed"] and a["at"] < when), None)
                if newest and (picked(text, newest) or named_one(text, newest)):
                    newest["closed"] = True
                # A line that opens with an option's label answers that ask, whichever it is (labels are specific).
                for older in found:
                    if not older["closed"] and older["at"] < when and picked_by_line(text, older):
                        older["closed"] = True
            continue
        if row.get("type") != "assistant":
            continue
        for ask in parse_asks(text):
            labels = {o["label"].lower() for o in ask["options"]}
            # An ask cut from an earlier topic links only to tasks it names (code review: the lone waiting report
            # was the earlier topic's).
            ask["tasks"] = linked_tasks(ask.get("section") or text, reports, lone_report=not ask.get("cut"))
            for older in found:        # asked again: the newer one stands
                shared = {x for x in older["labels"] & labels if len(x) >= SUPERSEDE_LABEL_MIN}
                if older["labels"] == labels or shared:
                    older["closed"] = True
            ask.update(at=when, closed=False, uuid=str(row.get("uuid") or ""), labels=labels)
            found.append(ask)
    out = []
    for ask in found:
        if ask["closed"] or any(_same(ask["labels"], w) for w in worker_labels) or _carded(ask, task_cards):
            continue
        key = "c:" + hashlib.sha256(f"{ask['uuid']}|{ask['title']}".encode()).hexdigest()[:16]
        if key in skip_keys:
            continue
        out.append(cos_item(ask, key))
    out.sort(key=lambda i: i["at"], reverse=True)
    return out[:COS_ASK_MAX]


def cos_item(ask: dict[str, Any], key: str) -> dict[str, Any]:
    # The card reads like the CoS message: the bold headline as the title, the message's own Markdown as the body, options capitalised.
    title = inbox.plain(ask.get("headline") or ask["title"]) or "CoS asks"
    options = []
    for o in ask["options"][:len(inbox.LETTERS)]:
        index = int(o["n"]) - 1
        letter = inbox.LETTERS[index] if 0 <= index < len(inbox.LETTERS) else o["n"]
        sentence = inbox.sentence_case(inbox.plain(o["body"]))
        options.append({"letter": letter, "label": fmt.plain_label(o["label"]),
                        "sentence": sentence or inbox.plain(o["label"]),
                        "reply": f"{o['n']}. {o['label']}", "record_only": False, "default": False,
                        "lean": o["lean"], "body": inbox.shown(inbox.sentence_case(o["body"].strip())) or inbox.plain(o["label"]),
                        "reason": "", "owner_only": bool(re.match(r"^\s*You\b", o["label"])),
                        "needs_work": not inbox.NO_WORK_RE.match(o["label"]), "number": o["n"]})
    at = ask["at"]
    body_md = md_spaced("\n\n".join(x for x in (ask.get("lead_md") or "", ask.get("after_md") or "") if x.strip()))
    body = inbox.shown(body_md) if body_md else inbox.shown(ask["lead"])
    return {
        "key": key, "kind": "cos_ask", "task_id": None, "qid": "", "workstream": "", "workstream_name": "CoS",
        "summary": f"CoS asks: {title}", "context": inbox.plain(ask["lead"]), "at": inbox.iso(at),
        "age": inbox.age_label(at), "state": "asked in CoS chat", "tab": "", "continues": False, "options": options,
        # The version follows what the card shows, so a re-rendered card replaces the one a phone already drew.
        "version": hashlib.sha256(json.dumps([key, title, body, [[o["label"], o["body"]] for o in options]],
                                             ensure_ascii=False).encode()).hexdigest()[:12],
        "note": "Your answer goes to CoS as a message.",
        "section": "needs_you", "group": "cos", "group_title": "CoS asked in chat",
        # Waits on the owner: shown in Needs you on every surface. An ask CoS is already going ahead
        # on by default ("(lean, default)", "going ahead with 1 unless...") waits on nobody and stays off.
        "waiting": not ask.get("going"),
        # The phone shows `situation` as the card's heading: the headline only, never the body's sentences.
        "situation": title, "body": body,
        "actions": [], "composer": {"enabled": True, "hint": "Answer CoS in your own words"},
        "swipe": {"dismiss": True, "later": True}, "links": list(ask.get("links") or []), "title": title,
        "ask_title": title,
        # The tasks this ask is about, so an answer to it after the task's own card was answered is not sent again.
        "linked_tasks": list(ask.get("tasks") or []), "option_count": len(ask["options"]),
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

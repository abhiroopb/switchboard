#!/usr/bin/env python3
"""inbox_format.py: text shaping for the Switchboard inbox and chat, pure functions, no I/O.

A question sheet must never be one dense paragraph: it gets formatting (bullets, line breaks, bold), and the
option bodies read "You answer 1 to 8 ...", never "the owner answers". Every question card carries the detail CoS gives in chat, built from the worker's
full option text, names never ids, no truncation mid-sentence.

* ``structure(text)``: a worker's flat text as Markdown. Inline runs of "1) ... 2) ..." and "(a) ... (b) ..." become
  one list item per line; "PERMIT FORM (...):" or "DMV:" group leads become **bold** labels on their own line; the
  " ⏎ " new-line marker becomes a real line break. Text that already carries Markdown structure (line-start lists,
  headings, fences) is kept as it is.
* ``second_person(text)``: "{{OWNER_FIRST}} replies ... and does ..." becomes "You reply ... and do ...", "the owner's" becomes
  "your". Only the owner's own clauses change: "the worker files" stays.
* ``sentences(text, n)``: the first n whole sentences, never cut inside one.
"""
from __future__ import annotations

import re

OWNER_NAMES = ("{{OWNER_FIRST}}", "the owner", "The owner")
# Verbs a worker writes after the owner's name, third person singular -> base form. Irregulars first.
IRREGULAR = {"does": "do", "has": "have", "is": "are", "was": "were", "goes": "go", "says": "say", "pays": "pay",
             "buys": "buy", "tries": "try", "replies": "reply", "applies": "apply", "copies": "copy",
             "carries": "carry", "hurries": "hurry", "denies": "deny", "verifies": "verify", "doesn't": "don't",
             "isn't": "aren't", "hasn't": "haven't", "wasn't": "weren't"}
NOT_VERBS = {"this", "his", "is", "was", "has", "as", "us", "yes", "plus", "status", "always", "perhaps", "thus",
             "less", "unless", "across", "process", "address", "access", "success", "business", "series",
             "news", "bus", "gas", "its", "options", "answers", "steps", "items", "forms", "results", "details",
             "minutes", "hours", "days", "weeks", "months", "years", "times", "notes", "files", "photos", "images",
             "receipts", "renders", "questions", "contacts", "keys", "cars", "vehicles", "timers"}
LIST_LEAD = re.compile(r"^\s*(?:[-*+]\s|\d{1,3}[.)]\s|#{1,6}\s|```|>\s|\|)", re.M)
# "1) step" and "(1) step" (a card's "(1) ... (2) ..." steps once showed as
# one paragraph).
NUM_ITEM = re.compile(r"(?:(?<=^)|(?<=[\s:;.?!]))\(?(\d{1,2})\)\s+(?=\S)")
LETTER_ITEM = re.compile(r"(?:(?<=^)|(?<=[\s:;.?!]))\(([a-j])\)\s+(?=\S)")
# A group lead: an upper-case word run (optionally with a parenthesis) or a short Title Case run, then a colon, at the
# start of the text or after a sentence end, followed by the group's first numbered item or sentence.
GROUP_LEAD = re.compile(
    r"(?:(?<=^)|(?<=[.?!]\s)|(?<=\n))"
    r"((?:[A-Z][A-Z0-9&/'\-]+(?:\s+[A-Z][A-Z0-9&/'\-]+){0,4})(?:\s*\([^()\n]{1,120}\))?)\s*:\s+(?=\S)")
MARKER = re.compile(r"\s*⏎\s*")


def sentences(text: str, n: int = 2) -> str:
    """The first n whole sentences of plain text. A sentence ends at . ? or ! followed by a space and an upper-case
    letter, a digit or an opening bracket; abbreviations like "e.g." do not end one."""
    text = " ".join(str(text or "").split())
    if not text:
        return ""
    parts = re.split(r"(?<!\be\.g)(?<!\bi\.e)(?<!\bvs)(?<=[.?!])\s+(?=[A-Z0-9(\"'])", text)
    out = " ".join(parts[:max(1, n)]).strip()
    return out


def _has_markdown(text: str) -> bool:
    return bool(LIST_LEAD.search(text)) and "\n" in text


def _split_items(text: str, pattern: re.Pattern[str], marker) -> list[str] | None:
    """Text before the first item, then each item. Items must ascend (1, 2, 5 is fine; 3 then 2 is not). A run starts
    at 1 (or a), or at any number when the text opens with it (a group such as "DMV: 9) ..." continues a list).
    One item is a list only when the text opens with it. None when the text holds no list."""
    found = list(pattern.finditer(text))
    if not found:
        return None
    def rank(m: re.Match[str]) -> int:
        return int(m.group(1)) if pattern is NUM_ITEM else ord(m.group(1))
    opens = found[0].start() == 0
    first = "1" if pattern is NUM_ITEM else "a"
    if found[0].group(1) != first and not opens:
        return None
    run = [found[0]]
    for m in found[1:]:
        if rank(m) > rank(run[-1]) and rank(m) - rank(run[-1]) <= 3:
            run.append(m)
    if len(run) < 2 and not opens:
        return None
    pieces = [text[:run[0].start()].rstrip()]
    for i, m in enumerate(run):
        end = run[i + 1].start() if i + 1 < len(run) else len(text)
        pieces.append(marker(m.group(1)) + text[m.end():end].strip())
    return pieces


def _bold_groups(text: str) -> str:
    """"PERMIT FORM (City hall ...): 1) ..." -> "\n**Permit form** (City hall ...)\n1) ..."."""
    def lead(m: re.Match[str]) -> str:
        label = m.group(1).strip()
        head, _, paren = label.partition("(")
        head = head.strip()
        if len(head) < 2 or not re.search(r"[A-Z]{2}", head):
            return m.group(0)
        words = head.split()
        # Upper-case runs read as sentence case unless they are short acronyms (DMV, FAQ).
        if len(words) > 1 or len(head) > 5:
            head = head[:1] + head[1:].lower()
        shown = f"**{head}**" + (f" ({paren.rstrip(')').strip()})" if paren else "")
        return f"\n\n{shown}\n"
    return GROUP_LEAD.sub(lead, text)


def structure(text: str) -> str:
    """Markdown for the phone from a worker's flat text (see the module note). Deterministic."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    raw = MARKER.sub("\n", raw).strip()
    if not raw:
        return ""
    if _has_markdown(raw) or "```" in raw:
        return raw
    out_blocks: list[str] = []
    for para in re.split(r"\n{2,}", raw):
        # A paragraph whose lines start no list, heading or quote was wrapped by its writer: one line, so steps
        # written "(1) ... (2) ..." across the wrap still read as one list (a real card).
        flat = " ".join(para.split())
        wrapped_steps = "\n" in para.strip() and not LIST_LEAD.search(para) and len(NUM_ITEM.findall(flat)) >= 2
        para = flat if "\n" not in para.strip() or wrapped_steps else para.strip()
        grouped = _bold_groups(para)
        lines: list[str] = []
        for chunk in grouped.split("\n"):
            chunk = chunk.strip()
            if not chunk:
                lines.append("")
                continue
            nums = _split_items(chunk, NUM_ITEM, lambda k: f"{k}. ")
            lets = None if nums else _split_items(chunk, LETTER_ITEM, lambda k: f"- **({k})** ")
            pieces = nums or lets
            if not pieces:
                lines.append(chunk)
                continue
            lead, items = pieces[0], pieces[1:]
            if lead:
                lines.append(lead)
                lines.append("")
            # A "Lean:" sentence after the last lettered item is its own paragraph, and so is a last numbered item's
            # run-on sentence (two or more Title Case words after the item's sentence).
            tail = ""
            if items and lets:
                m = re.search(r"\s+(Lean:\s.*)$", items[-1])
                if m:
                    items[-1], tail = items[-1][:m.start()].rstrip(), "**Lean:** " + m.group(1)[5:].strip()
            if items and not tail:
                last = items[-1]
                m = re.search(r"(?<=[.?!])\s+(?=(?:[A-Z][a-z]+\s){2,})", last[3:])
                if m and nums:
                    cut = 3 + m.start()
                    items[-1], tail = last[:cut].rstrip(), last[cut:].strip()
            lines.extend(items)
            if tail:
                lines.append("")
                lines.append(tail)
        block = "\n".join(lines).strip()
        block = re.sub(r"\n{3,}", "\n\n", block)
        out_blocks.append(block)
    return "\n\n".join(b for b in out_blocks if b)


def _base_form(verb: str) -> str:
    low = verb.lower()
    if low in IRREGULAR:
        base = IRREGULAR[low]
    elif re.search(r"(?:ss|sh|ch|x|z|o|cus)es$", low):
        base = low[:-2]
    elif low.endswith("ies") and len(low) > 4:
        base = low[:-3] + "y"
    elif low.endswith("s") and not low.endswith("ss") and len(low) > 2:
        base = low[:-1]
    else:
        return verb
    return base[:1].upper() + base[1:] if verb[:1].isupper() else base


# Words that are verbs when they follow the owner's name or an "and" in the owner's clause, even where they could be
# nouns elsewhere ("answers", "signs").
OWNER_VERBS = {"answers", "keeps", "tells", "picks", "signs", "says", "does", "runs", "saves", "restarts", "looks",
               "checks", "opens", "types", "sends", "approves", "decides", "replies", "attaches", "scans", "confirms",
               "reviews", "reads", "turns", "adds", "removes", "moves", "deletes", "pays", "books", "calls", "texts",
               "emails", "uploads", "downloads", "installs", "enables", "disables", "chooses", "gives", "takes",
               "makes", "puts", "sets", "starts", "stops", "writes", "fills", "names", "has", "is", "goes", "needs",
               "wants", "agrees", "accepts", "rejects", "skips", "waits", "tries", "uses", "visits", "submits",
               "clicks", "taps", "presses", "copies", "pastes", "renames", "plugs", "unplugs", "reboots", "charges",
               "packs", "prints", "signs", "logs", "buys", "orders", "cancels", "drops", "holds", "leaves", "lets", "files", "finishes", "finds", "follows", "forwards", "shares", "unlocks", "locks",
               "marks", "brings", "carries", "drives", "fixes", "pairs", "connects", "creates", "edits", "updates",
               "reserves", "re-adds", "re-saves", "rolls", "switches", "presents", "gets", "receives", "returns"}


def _looks_like_verb(word: str, after_subject: bool = False) -> bool:
    """A verb the owner's clause carries. Right after the owner's name, any lower-case word ending in a plain -s that is not
    a known noun counts too ("{{OWNER_FIRST}} relaunches", "{{OWNER_FIRST}} re-pairs"), so no verb is ever left as "You relaunches"."""
    low = word.lower().strip(",.;:")
    if low in OWNER_VERBS or low in IRREGULAR:
        return True
    return after_subject and word[:1].islower() and low not in NOT_VERBS and bool(re.fullmatch(r"[a-z][a-z-]{1,}[^s]s", low))


SUBJECT = re.compile(r"\b(?:{{OWNER_FIRST}}|[Tt]he owner)\b(?!'s)")
CLAUSE_END = re.compile(r"[.?!;:](?:\s|$)|\n")
OTHER_SUBJECT = re.compile(r"(?:,\s*)?(?:\b(?:and|so|then|while|but|before|after|once)\s+)?"
                           r"\b(?:(?:the|a)\s+(?:worker|task|laptop|script|server|app)|CoS|it|they|we)\b")


def _conjugate(clause: str) -> str:
    """The owner's own verbs in base form: the first word, and a verb after and/or/then, until a new subject."""
    cut = OTHER_SUBJECT.search(clause)
    own, other = (clause[:cut.start()], clause[cut.start():]) if cut else (clause, "")
    own = re.sub(r"^(\s*)(\S+)", lambda m: m.group(1) + (_base_form(m.group(2)) if _looks_like_verb(m.group(2), True) else m.group(2)), own, count=1)
    own = re.sub(r"(?:(?<=\band )|(?<=\bor )|(?<=\bthen )|(?<=, ))([A-Za-z']+)\b",
                 lambda v: _base_form(v.group(1)) if _looks_like_verb(v.group(1)) else v.group(0), own)
    return own + other


def second_person(text: str) -> str:
    """The owner's clauses in second person. "{{OWNER_FIRST}} replies with answers and does steps 9 and 10, and the worker
    files both forms" -> "You reply with answers and do steps 9 and 10, and the worker files both forms"."""
    text = str(text or "")
    if not text:
        return text
    text = re.sub(r"\b(?:{{OWNER_FIRST}}|[Tt]he owner)'s\b",
                  lambda m: "Your" if not text[:m.start()].strip() or text[:m.start()].rstrip()[-1:] in ".?!:" else "your", text)
    text = re.sub(r"\b(?:his|her) own\b", "your own", text)
    out: list[str] = []
    pos = 0
    for m in SUBJECT.finditer(text):
        if m.start() < pos:
            continue
        out.append(text[pos:m.start()])
        before = text[:m.start()].rstrip()
        out.append("You" if not before or before[-1:] in ".?!:\n(" else "you")
        end_m = CLAUSE_END.search(text, m.end())
        end = end_m.start() if end_m else len(text)
        again = SUBJECT.search(text, m.end())
        if again and again.start() < end:
            end = again.start()
        out.append(_conjugate(text[m.end():end]))
        pos = end
    out.append(text[pos:])
    return "".join(out)


OWNER_LEAD = re.compile(r"^\s*(?:{{OWNER_FIRST}}|[Tt]he owner)\s+(?=[a-z])")


def plain_label(label: str) -> str:
    """An option label as a button reads, in the imperative: "{{OWNER_FIRST}} relaunches this task" -> "Relaunch this task",
    "the owner answers" -> "Answer" (never "You relaunches this task").
    A label that does not open with the owner keeps its subject, in second person: "the worker retries" stays."""
    out = second_person(label).strip()
    lead = OWNER_LEAD.match(label)
    first = label[lead.end():].split(" ", 1)[0] if lead else ""
    if lead and re.match(r"^You\s+\S", out) and _looks_like_verb(first, True) \
            and first.lower().strip(",.;:") not in {"is", "was", "has", "isn't", "wasn't", "hasn't", "doesn't"}:
        out = out[4:]           # "You relaunch this task" -> "Relaunch this task"; "You may skip" keeps its subject
    return out[:1].upper() + out[1:] if out else out

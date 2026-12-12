#!/usr/bin/env python3
"""inbox_cards.py: every Inbox card is in exactly one place, always.

Why: a card the worker answered with its lean must never vanish from every list; the owner must still be able to
see it and change the answer.

What happened (8:32 to 8:41 AM PT): a worker asked q1. Four minutes later CoS sent that task an unrelated heads-up
steer. The ledger counts any steer as the answer to the open question, so q1 read as "went with its default" and its
card left Needs you for a collapsed "Went with default" group in Done for you. When the owner tapped (a) there; the
answer reached the worker, and the server then dropped the card from every list, because an answered card had no
place to go.

The rule, enforced here and by the app:
  * A card is in exactly one section: Needs you, Done for you, Dismissed, or To-do.
  * A worker question leaves Needs you only on the owner's answer, a dismiss, or its task ending. A question the
    worker continues on by default stays in Needs you, marked "Going with (b) ...", with its options to change it.
  * An answered card lands in Done for you, saying what was chosen and by whom (the phone, CoS, or the default), and
    keeps its options while the task is live, so the owner can still redirect.
  * Each worker-question card has one stable id, c:<task>:<question>, whatever its key's prefix (q: open, g: going
    with default, a: answered). An answer must name a card the server shows now, with its current version; anything
    else is refused and logged, never applied to another card.

reconcile runs on every Inbox build (and on a 60 s sweep in the server): it drops a second copy of a card, re-adds
any card that left every section with no answer, dismiss, snooze, task end or age-out behind it (kept in Done for
you), and logs every move with its reason (system/state/logs/inbox.log, lines starting "card "). The registry is
system/state/inbox-cards.json; answers from the phone and the CoS list are inbox-choices.json.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Any

import inbox

CHOICES_FILE = "inbox-choices.json"
REGISTRY_FILE = "inbox-cards.json"
KEY_RE = re.compile(r"^([qgak]):(rt-[0-9a-f]{12}):(q\d+)$")   # k: a kept copy (reconcile)
SECTIONS = ("needs_you", "done_for_you", "dismissed", "todo")
VIEW_LISTS = {"needs_you": "asks", "done_for_you": "done", "dismissed": "dismissed", "todo": "todos"}
CHOICE_HOURS = inbox.LIVE_HOURS
KEEP_HOURS = inbox.LIVE_HOURS          # a card kept by a repair, and the registry's memory of a card
REGISTRY_MAX = 400
ANSWER_STEER = re.compile(r"^Answer to your question(?: (q\d+))?:\s*(?:\(([a-j])\)\s*)?(.*)$", re.S)
VIA_WORDS = {"phone-inbox": "from the phone", "cos-list": "from the CoS list", "cos": "in CoS"}
_lock = threading.Lock()
_last = {"pushed_at": 0.0, "generated_at": "", "saved_at": 0.0}
REPAIR_PUSH_EVERY_S = 1800  # a repair pushes to the phone at most once per 30 minutes (one push per card)
REPAIR_PUSH = {"title": "🗂️ Inbox kept a card",
               "body": "A card left the Inbox with no answer or dismiss behind it. It is kept in Done for you, so "
                       "nothing was lost. Open the Inbox to see it.", "priority": "default"}
LAST_SEEN_EVERY_S = 60     # the registry is rewritten when a card moves, and otherwise at most once a minute


def parts(key: str) -> tuple[str, str, str] | None:
    """(prefix, task, question) of a worker-question key, or None."""
    m = KEY_RE.match(str(key or ""))
    return (m.group(1), m.group(2), m.group(3)) if m else None


def card_id(key: str) -> str:
    """The card's stable id: one per task and question, whatever state its key shows; any other key is its own id."""
    p = parts(key)
    return f"c:{p[1]}:{p[2]}" if p else str(key or "")


def _path(name: str):
    return inbox.state_dir() / name


# --- choices: who picked what --------------------------------------------------------------------------------------

def letter_of(label: str) -> str:
    """"a · Tab is on" or "(a) Tab is on" -> "a"."""
    m = re.match(r"^\s*\(?([a-j])\)?\s*(?:·|:|\)|$|\s)", str(label or ""))
    return m.group(1) if m else ""


def record_choice(item: dict[str, Any], label: str, via: str) -> None:
    """The owner's answer to a worker question, from the phone or the CoS list (inbox.deliver calls this once the
    steer went). Keyed by the card's stable id, so an answer on its q:, g: or a: card all count for the same card."""
    p = parts(str(item.get("key") or ""))
    if not p:
        return
    with _lock:
        data = choices()
        data[card_id(item["key"])] = {"task_id": p[1], "qid": p[2], "label": str(label or "")[:200],
                                      "letter": letter_of(label), "via": via, "at": inbox.iso(inbox.now())}
        inbox.write_json(_path(CHOICES_FILE), data)


def choices() -> dict[str, dict[str, Any]]:
    data = inbox.load_json(_path(CHOICES_FILE), {})
    cutoff = inbox.now() - timedelta(hours=CHOICE_HOURS)
    return {k: v for k, v in (data.items() if isinstance(data, dict) else [])
            if isinstance(v, dict) and inbox.parse_time(v.get("at")) > cutoff}


def steer_choice(row: dict[str, Any], q: dict[str, Any]) -> dict[str, Any] | None:
    """An answer typed in CoS: the newest "Answer to your question: (x) ..." steer to this task after the question
    was asked, naming this question or no question (then it answers the latest one asked before it)."""
    asked = inbox.parse_time(q.get("asked_at"))
    qid = str(q.get("id") or "")
    later_qs = sorted(inbox.parse_time(o.get("asked_at")) for o in row.get("worker_questions") or []
                      if isinstance(o, dict) and str(o.get("id") or "") != qid
                      and inbox.parse_time(o.get("asked_at")) > asked)
    best = None
    for s in row.get("delivered_steers") or []:
        if not isinstance(s, dict):
            continue
        m = ANSWER_STEER.match(str(s.get("text") or "").strip())
        at = inbox.parse_time(s.get("delivered_at"))
        if not m or at <= asked:
            continue
        if m.group(1) and m.group(1) != qid:
            continue
        if not m.group(1) and later_qs and at > later_qs[0]:
            continue          # a later question was open by then: the bare answer is for that one
        if best is None or at > inbox.parse_time(best["at"]):
            label = f"{m.group(2)} · {m.group(3).strip()}" if m.group(2) else m.group(3).strip()
            best = {"label": label[:200], "letter": m.group(2) or "", "via": "cos", "at": inbox.iso(at)}
    return best


# --- answered cards --------------------------------------------------------------------------------------------------

def answered_cards(rows: list[dict[str, Any]], at: datetime, open_ids: set[str]) -> list[dict[str, Any]]:
    """Done for you cards for worker questions the owner answered: what was chosen, by whom, and while the task is
    live the options to change it. A question still open (or going with its default and never answered by the owner) is
    not here: it is in Needs you."""
    import inbox_more  # noqa: PLC0415
    picked = choices()
    out: list[dict[str, Any]] = []
    for row in rows:
        task_id = str(row.get("id") or "")
        if not re.fullmatch(r"rt-[0-9a-f]{12}", task_id):
            continue
        live = str(row.get("status") or "") not in inbox.FINISHED_ROW
        for q in row.get("worker_questions") or []:
            if not isinstance(q, dict) or not q.get("id"):
                continue
            cid = f"c:{task_id}:{q['id']}"
            choice = picked.get(cid)
            typed = steer_choice(row, q)
            if typed and (not choice or inbox.parse_time(typed["at"]) > inbox.parse_time(choice["at"])):
                # A CoS steer newer than the phone's answer. The phone's own steer carries the same letter and lands
                # later when it was queued for a task that had not started: that one stays "from the phone".
                same = choice and typed["letter"] and typed["letter"] == choice.get("letter")
                if not choice or (not same and inbox.parse_time(typed["at"]) - inbox.parse_time(choice["at"])
                                  > timedelta(seconds=90)):
                    choice = typed
            if choice and inbox.parse_time(choice["at"]) < inbox.parse_time(q.get("asked_at")):
                choice = None           # an answer to an earlier ask of the same id never answers this one
            if cid in open_ids and not choice:
                continue                # still open in Needs you
            # Open in the ledger but answered (a steer still queued for a task that has not started): answered.
            answer = str(q.get("answer") or "")
            closed_by_cos = q.get("closed_by") == "cos-close" or answer.startswith("Closed by CoS")
            owner_words = bool(q.get("answered")) and bool(answer) and not inbox_more.went_default(q) \
                and not closed_by_cos and not ANSWER_STEER.match(answer)
            if not choice and not owner_words and not closed_by_cos:
                if q.get("answered") and not answer and \
                        inbox.parse_time(q.get("answered_at")) > at - timedelta(hours=inbox.LIVE_HOURS):
                    choice = {"label": "", "letter": "", "via": "unknown", "at": str(q.get("answered_at") or "")}
                else:
                    continue
            if choice:
                when = inbox.parse_time(choice["at"])
            else:
                when = inbox.parse_time(q.get("answered_at"))
            if when < at - timedelta(hours=inbox.LIVE_HOURS):
                continue
            item = inbox.finish_choices(inbox.question_item(row, q, 0))
            key = f"a:{task_id}:{q['id']}"
            letter = (choice or {}).get("letter") or ""
            if choice and choice["via"] == "unknown":
                note = "Answered, but no record says how. It is kept here so it is not lost."
                by = "unknown"
            elif choice:
                what = f"({letter}) " + re.sub(r"^[a-j] · ", "", choice["label"]) if letter else "your own words"
                note = f"You chose {what}, {VIA_WORDS.get(choice['via'], 'elsewhere')}, {inbox.pt_label(when)}."
                by = "owner"
            elif closed_by_cos:
                note = f"CoS closed this question, {inbox.pt_label(when)}."
                by = "cos"
            else:
                note = f"You answered in CoS, {inbox.pt_label(when)}."
                by = "owner"
            if live and by != "cos":
                note += " Tap another option to change it."
            elif not live:
                note += " The task has finished."
            item.update(key=key, group="answered", group_title="You answered", section="done_for_you",
                        at=inbox.iso(when), age=inbox.age_label(when, at), note=note, answered_by=by,
                        chosen=letter, task_live=live, swipe={"dismiss": True, "later": False})
            item["source_version"] = item["version"]
            item["version"] = hashlib.sha256(f"{key}|{inbox.iso(when)}|{(choice or {}).get('label', '')}".encode()
                                             ).hexdigest()[:12]
            if live and by != "cos":
                for o in item["options"]:
                    if letter and o.get("letter") == letter:
                        o["chosen"] = True
                        o["record_only"], o["needs_work"] = True, False
                        o["body"] = ((o.get("body") or "") + " This is what you chose.").strip()
            else:
                item["options"] = []
                item["composer"] = {"enabled": False, "hint": ""}
            out.append(item)
    out.sort(key=lambda i: i["at"], reverse=True)
    return out


# --- the one-section rule ------------------------------------------------------------------------------------------

def _registry() -> dict[str, dict[str, Any]]:
    data = inbox.load_json(_path(REGISTRY_FILE), {})
    return {k: v for k, v in (data.items() if isinstance(data, dict) else []) if isinstance(v, dict)}


def _note(cid: str, old: str, new: str, reason: str) -> None:
    inbox.log(f"card {cid} {old or 'new'} -> {new}: {reason}")


def _why_moved(cid: str, old: dict[str, Any], key: str, new: str, ctx: dict[str, Any]) -> str:
    p = parts(key)
    if new == "dismissed":
        return "you dismissed it"
    if p and p[0] == "a":
        return "answered " + ("by you" if ctx.get("answered_by", {}).get(cid) != "cos" else "or closed by CoS")
    if p and p[0] == "g" and new == "needs_you":
        return "the worker is going with its default; you can still change it"
    if p and p[0] == "g":
        return "the task ended on its default"
    if old.get("section") == "dismissed":
        return "undo of a dismiss"
    return f"now {key.split(':', 1)[0] or 'a'} card"


def reconcile(view: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    """Make the view obey the one-section rule, in place, and log every card's move with its reason.

    ctx: "at" (now), "busy" (card ids whose answer is sending), "later" (keys snoozed), "terminal" (task ids that
    ended), "answered_by" (card id -> owner or cos). Returns the problems found (each also logged)."""
    at: datetime = ctx["at"]
    problems: list[str] = []
    repaired: list[str] = []
    placed: dict[str, str] = {}
    # A request served the previous build while another thread rebuilt (collect_cached without wait): dedupe it and
    # set its counts, but never judge the registry from it (code review: false "REPAIRED" alerts and flapping).
    gen = str(ctx.get("generated_at") or "")
    stale = bool(gen) and gen < _last["generated_at"]
    for section in SECTIONS:
        rows = view.get(VIEW_LISTS[section]) or []
        keep = []
        for item in rows:
            cid = card_id(str(item.get("key") or ""))
            if cid in placed:
                problems.append(f"{cid} was in {placed[cid]} and {section}: kept in {placed[cid]}")
                continue
            placed[cid] = section
            keep.append(item)
        view[VIEW_LISTS[section]] = keep
    if stale:
        _counts(view)
        return problems
    with _lock:
        _last["generated_at"] = max(_last["generated_at"], gen)
        changed = False
        reg = _registry()
        now_s = inbox.iso(at)
        for cid, rec in list(reg.items()):
            if cid in placed or rec.get("section") in ("gone", "later"):
                if rec.get("section") == "later" and cid not in placed and rec.get("key") not in ctx.get("later", set()):
                    rec["section"] = "gone"     # a snooze that ended with the card already settled elsewhere
                    changed = True
                continue
            first = inbox.parse_time(rec.get("first_seen"))
            key = str(rec.get("key") or "")
            p = parts(key)
            if rec.get("kept"):
                if first < at - timedelta(hours=KEEP_HOURS) or rec["snapshot"].get("key") in ctx.get("dismissed", set()):
                    rec["section"] = "gone"
                    changed = True
                    _note(cid, "done_for_you", "gone", "kept card aged out" if first < at - timedelta(hours=KEEP_HOURS)
                          else "you dismissed it")
                    continue
                view["done"].append(copy.deepcopy(rec["snapshot"]))
                placed[cid] = "done_for_you"
                continue
            reason = ""
            if cid in ctx.get("busy", set()):
                continue                          # its answer is sending: it lands in Done for you in seconds
            if key in ctx.get("later", set()):
                _note(cid, rec.get("section") or rec.get("section_was") or "needs_you", "later", "you snoozed it")
                rec["section"] = "later"
                changed = True              # saved, so the move is logged once (Tab matrix: it was logged per view)
                continue
            if cid in ctx.get("newer_question", set()):
                reason = "folded under a newer question on the same task (still open; its answer goes to the newest)"
            elif cid in ctx.get("aged", set()):
                reason = ("aged out: its worker went with the default and the task stopped, the ask is over a week old, "
                          "or it is past the 12-card limit")
            elif key.startswith("t:"):
                reason = "the to-do was closed or changed"
            elif key.startswith("d:"):
                reason = "the report was marked read or aged out"
            elif first < at - timedelta(hours=inbox.LIVE_HOURS):
                reason = "aged out"
            elif not p and rec.get("section") != "needs_you":
                reason = "left Done for you"
            elif not p:
                reason = "settled in CoS or by its task"
            if reason:
                _note(cid, rec.get("section", ""), "gone", reason)
                rec["section"] = "gone"
                changed = True
                continue
            # A worker question (or another Needs you card) that left every section with no answer, dismiss, snooze
            # or age-out behind it: keep it in Done for you, read only, and raise it.
            snap = copy.deepcopy(rec.get("snapshot") or {})
            if not snap:
                rec["section"] = "gone"
                problems.append(f"{cid} left every section and had no snapshot to keep")
                continue
            ended = p and p[1] in ctx.get("terminal", set())
            snap.update(section="done_for_you", group="kept", group_title="Kept here", options=[], actions=[],
                        composer={"enabled": False, "hint": ""}, swipe={"dismiss": True, "later": False},
                        note=("Its task ended before you answered." if ended else
                              "This card left the list without an answer or a dismiss, so it is kept here."))
            snap["key"] = "k:" + cid[2:] if cid.startswith("c:") else "k:" + cid
            snap["card_id"] = cid
            rec.update(kept=True, snapshot=snap, section="done_for_you")
            changed = True
            view["done"].append(copy.deepcopy(snap))
            placed[cid] = "done_for_you"
            text = f"{cid} left {rec.get('section_was') or 'its section'} with no reason: kept in Done for you"
            if not ended:
                problems.append(text)
                if not rec.get("alerted"):
                    rec["alerted"] = True
                    repaired.append(cid)
            _note(cid, rec.get("section_was", ""), "done_for_you", "task ended" if ended else "REPAIRED, no reason")
        for section in SECTIONS:
            for item in view.get(VIEW_LISTS[section]) or []:
                cid = card_id(str(item.get("key") or ""))
                if str(item.get("key") or "").startswith("k:"):
                    continue
                old = reg.get(cid) or {}
                moved = old.get("section") != section or old.get("key") != item.get("key") \
                    or old.get("version") != item.get("version")
                if old.get("section") != section or old.get("key") != item.get("key"):
                    _note(cid, old.get("section", ""), section, "new" if not old else
                          _why_moved(cid, old, str(item.get("key") or ""), section, ctx))
                if not moved:
                    old["last_seen"] = now_s
                    continue
                changed = True
                reg[cid] = {"key": item.get("key"), "version": item.get("version"), "section": section,
                            "section_was": section, "first_seen": old.get("first_seen") or now_s, "last_seen": now_s,
                            "task_id": item.get("task_id") or "",
                            "snapshot": _slim(item) if section in ("needs_you", "done_for_you") else {}}
        cutoff = at - timedelta(hours=KEEP_HOURS)
        before = len(reg)
        reg = {k: v for k, v in reg.items() if inbox.parse_time(v.get("last_seen") or v.get("first_seen")) > cutoff}
        if len(reg) > REGISTRY_MAX:
            reg = dict(sorted(reg.items(), key=lambda kv: str(kv[1].get("last_seen") or ""))[-REGISTRY_MAX:])
        changed = changed or len(reg) != before
        # Written when a card moved, and otherwise at most once a minute for last_seen (code review: held polls asked
        # about once a second per device, each rewriting the whole file in a Dropbox-synced folder).
        if changed or time.time() - _last["saved_at"] > LAST_SEEN_EVERY_S:
            try:
                inbox.write_json(_path(REGISTRY_FILE), reg)
                _last["saved_at"] = time.time()
            except OSError as error:
                problems.append(f"registry not saved ({type(error).__name__})")
    for line in problems:
        inbox.log(f"card ALERT {line}")
    if repaired:
        _push_repair(len(repaired))
    _counts(view)
    return problems


def _push_repair(count: int) -> None:
    """One fixed-text Switchboard push when the sweep had to keep a card (a sweep that repairs or
    alerts). Fixed text only, so no card text reaches the notification. Never raises."""
    if time.time() - _last["pushed_at"] < REPAIR_PUSH_EVERY_S:
        inbox.log(f"card ALERT push held: {count} kept, one was pushed in the last 30 minutes")
        return
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and not os.environ.get("SWITCHBOARD_APP_PUSH_ROOT"):
        return                      # a test or the testbed with nowhere sandboxed to write: never the live feed
    try:
        import app_push
        root = app_push.repo_root()
        if not app_push.enabled(root):
            return
        out = app_push._append(root, "inbox-repair", dict(REPAIR_PUSH))  # noqa: SLF001  the shared one-writer append
        _last["pushed_at"] = time.time()
        inbox.log(f"card ALERT pushed to the phone ({out.get('result')}, {count} kept)")
    except Exception as error:  # noqa: BLE001
        inbox.log(f"card ALERT push failed ({type(error).__name__})")


def _counts(view: dict[str, Any]) -> None:
    view.setdefault("counts", {}).update({"needs_you": len(view.get("asks") or []),
                                          "done_for_you": len(view.get("done") or []),
                                          "dismissed": len(view.get("dismissed") or []),
                                          "todo": len(view.get("todos") or [])})


SLIM = ("key", "card_id", "version", "kind", "emoji", "workstream_name", "situation", "summary", "title", "body", "age", "at",
        "task_id", "qid", "section", "group", "group_title", "note", "links", "state")


def _slim(item: dict[str, Any]) -> dict[str, Any]:
    return {k: copy.deepcopy(item[k]) for k in SLIM if k in item}


def check(view: dict[str, Any]) -> list[str]:
    """Problems in a built view, without changing it: a card in two sections, or an answered card with no record."""
    seen: dict[str, str] = {}
    out = []
    for section in SECTIONS:
        for item in view.get(VIEW_LISTS[section]) or []:
            cid = card_id(str(item.get("key") or ""))
            if cid in seen:
                out.append(f"{cid} is in {seen[cid]} and {section}")
            seen[cid] = section
            if item.get("answered_by") == "unknown":
                out.append(f"{cid} was answered with no record of the choice")
    return out


def refusal(key: str, version: str, found: dict[str, Any] | None) -> str:
    """Why an answer to this key and version is not applied (logged), or "" when it may go. An answer must name the
    card's current state: a late or replayed answer never attaches to another card or to a newer version."""
    p = parts(key)
    if found is not None:
        fp = (str(found.get("task_id") or ""), str(found.get("qid") or ""))
        if p and fp != (p[1], p[2]):
            return f"key {key} names {p[1]}:{p[2]} but the card found is {fp[0]}:{fp[1]}"
        return ""
    return f"no card {card_id(key)} with version {version[:12]} is showing"

#!/usr/bin/env python3
"""Switchboard Workers sub-tabs (1.5.6): Running, Finished and Queue, built from the ledger.

Each running worker shows a brief description, how long it has run and roughly how long it takes. Finished
shows each outcome, Queue shows what is coming up, workers older than a week clear out, and a swipe dismisses one.

- **Running:** one row per live ledger task (routing or active): workstream emoji and name, a one-line description
  from the brief (never the raw prompt or a task id), when it started, and a typical length for its workstream (the
  median of its finished runs in the last 30 days, else of all workstreams). The app shows elapsed time and "about N
  min left" from those, or "unknown" when the run is already well past its typical length.
- **Finished:** terminal rows of the last 7 days, newest first, at most FINISHED_MAX, with the outcome in one or two
  sentences from the report. The full report and its review note come from `report(task_id)`.
- **Queue:** queued rows in the dispatcher's order (`dispatch.queue_rank`, read here without importing dispatch),
  with why each waits in plain words and roughly when it may start.
- **Dismiss:** a swipe hides a row on every paired device (state on the laptop, so phone and tablet agree) and never
  touches the task: dismissing a Running row does not stop the worker. Undo restores it. Entries older than 7 days
  are dropped.

Times go out as UTC ISO strings; the app shows them in the phone's own zone, which is the owner's zone while the owner
travels. Private workstreams show as "Private workstream" with no description or outcome (phone_console rules).
"""
from __future__ import annotations

import heapq
import math
import json
import os
import re
import statistics
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import inbox
import phone_console

RUNNING_STATUSES = ("routing", "active")
FINISHED_STATUSES = ("done", "failed", "cancelled", "blocked")
QUEUE_STATUSES = ("queued", "deferred")
KEEP_DAYS = 7                     # finished rows and dismissals older than this are cleared
FINISHED_MAX = 60                 # 150 rows were 94 of the list's 100 KB and 36 h deep (about 100
                                  # rows finish a day); 60 is today's work. Older reports stay in the Inbox and on the laptop
TYPICAL_WINDOW_DAYS = 30
TYPICAL_MIN_RUNS = 3
TYPICAL_FALLBACK_MIN = 25
DESC_MAX = 140
OUTCOME_MAX = 320
MAINTENANCE = "switchboard-maintenance"
MAINTENANCE_AGING_MIN = 30        # dispatch.DEFAULTS["queue_maintenance_aging_minutes"]

OUTCOME_WORD = {"done": "Done", "failed": "Failed", "cancelled": "Cancelled", "blocked": "Blocked"}

_lock = threading.Lock()
_ledger_cache: dict[str, Any] = {"key": None, "rows": []}
_titles: dict[str, tuple[tuple[Any, ...], tuple[str, str]]] = {}


# --- inputs --------------------------------------------------------------------------------------------------------

def _ledger_path() -> Path:
    return Path(os.environ.get("RUNNING_TASKS_FILE") or phone_console.root() / "system" / "state" / "running-tasks.json")


def ledger_rows() -> list[dict[str, Any]]:
    """The ledger, parsed once per change: it is about 4.5 MB and a held request asks every second."""
    path = _ledger_path()
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    with _lock:
        if key is not None and _ledger_cache["key"] == key:
            return _ledger_cache["rows"]
        last = _ledger_cache["rows"]
    try:
        data = inbox.load_json_strict(path, {})
    except OSError as error:   # Dropbox holding the file, or a half-written copy: keep the last good rows and retry
        inbox.log(f"phone workers: ledger unreadable ({type(error).__name__}), keeping the last copy")
        return last
    rows = data.get("tasks", data) if isinstance(data, dict) else data
    if isinstance(rows, dict):
        rows = list(rows.values())
    rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    with _lock:
        _ledger_cache.update(key=key, rows=rows)
    return rows


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _iso(moment: datetime | None) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else ""


def _now() -> datetime:
    forced = _time(os.environ.get("PHONE_WORKERS_NOW"))
    return forced or datetime.now(timezone.utc)


def _scalar(text: str, key: str) -> str:
    """A top-level `key: value` from a small YAML file, quotes removed."""
    for line in text.splitlines():
        if line.startswith(key + ":"):
            return line.split(":", 1)[1].strip().strip("'\"").strip()
    return ""


def title_of(slug: str, base: Path) -> tuple[str, str]:
    """(emoji, name) for a workstream slug, as its owner tab shows it."""
    cfgs = (base / "workstreams" / slug / "config.yaml", base / "workstreams" / "_archive" / slug / "config.yaml")
    stamp: tuple[Any, ...] = ()
    for cfg in cfgs:
        try:
            stamp += (cfg.stat().st_mtime_ns,)
        except OSError:
            stamp += (None,)
    hit = _titles.get(slug)
    if hit is not None and hit[0] == stamp:
        return hit[1]   # a renamed or newly made workstream shows its new name
    emoji, name = "", ""
    for cfg in cfgs:
        try:
            text = cfg.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        emoji, name = _scalar(text, "emoji"), _scalar(text, "name")
        break
    out = (emoji or "📁", name or slug.replace("-", " ").title() or "Worker")
    if slug:
        _titles[slug] = (stamp, out)
    return out


def worker_cap(base: Path) -> int:
    """dispatch's worker cap (router.yaml max_workers_windows on Windows), read as text."""
    try:
        text = (base / "system" / "config" / "router.yaml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 3
    key = "max_workers_windows:" if os.name == "nt" else "max_workers:"
    for line in text.splitlines():
        if line.strip().startswith(key):
            value = line.split(":", 1)[1].split("#")[0].strip()
            if value.isdigit() and int(value) > 0:
                return int(value)
    return 3


# --- words ---------------------------------------------------------------------------------------------------------

TASK_ID = re.compile(r"\s*\(?\brt-[0-9a-f]{12}(?:\.a\d+\.[0-9a-f]+)?\b\)?")
PREAMBLE = re.compile(r"^(?:Workstream|Browser|Agent|Mode)\s*:", re.I)
STEER = re.compile(r"^Steer on rt-[0-9a-f]+\s*\(([^)]*)\)[^\n:]*:?\s*$", re.I)
GRANT = re.compile(r"^Rule-14 grant:\s*", re.I)
# "<owner first name> (about 9:15 PM, on the phone): "…"" / "<owner first name>, Fri: "…"" /
# "the owner's answer to q1 (…): "…"" / "From <owner first name> (…): …" / "the owner, Mon …:"
ATTRIBUTION = re.compile(r"(?:^|(?<=\s))(?:From\s+)?(?:{{OWNER_FIRST}}|the owner)(?:['’]s\s+[\w\s-]{1,40}?)?\s*(?:\((?:[^()]|\([^)]*\))*\))?\s*(?:,(?:[^:\"“]|:(?=\d)){0,160})?:\s*", re.I)


def _clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    end = max(text.rfind(". ", 0, limit), text.rfind("? ", 0, limit), text.rfind("! ", 0, limit))
    if end >= limit // 2:
        return text[:end + 1]
    cut = text[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit // 2 else cut).rstrip(" ,;:(-") + "…"


def _unquote(text: str) -> str:
    text = text.strip()
    m = re.match(r"^[\"“](.+?)[\"”](?:\s|$|[.,;])", text)
    if m:
        return m.group(1).strip()
    return text.strip("\"“” ")


def _tidy(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = TASK_ID.sub("", text)
    text = re.sub(r"[*`]+|(?:^|\s)#+\s|^>\s*", " ", text)
    text = re.sub(r"\s+([,.;:])", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip(" -:;,")
    if text[:2].isupper() or text[1:2].isupper():
        return text   # iOS, switchboard: leave the case alone
    return text[:1].upper() + text[1:] if text else ""


ANSWER = re.compile(r"^Answer to (?:your|the) question q\d+:\s*(?:\([a-z]\)\s*)?", re.I)


def describe(prompt: str) -> str:
    """One plain line of what a worker is doing, from its brief: the lead sentence when the brief has one, else the
    owner's quoted words. Routing lines, grants and task ids never show."""
    text, follow_up = _description_text(prompt)
    text = _clip(text, DESC_MAX)
    return ("Follow-up: " + text) if follow_up and text else text


def _description_text(prompt: str) -> tuple[str, bool]:
    """describe() before clipping, so redaction sees whole values (a clipped account number no longer matches)."""
    raw = str(prompt or "").replace(" ⏎ ", "\n")
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    follow_up = False
    picked = ""
    for line in lines[:8]:
        if PREAMBLE.match(line):
            continue
        if STEER.match(line):
            follow_up = True
            continue
        answer = ANSWER.match(line)
        if answer:   # an inbox answer continuing a task: a follow-up, without the q-number
            follow_up = True
            line = line[answer.end():]
        line = GRANT.sub("", line)
        m = ATTRIBUTION.search(line)
        if m:
            lead = line[:m.start()].strip(" .,:;-")
            rest = line[m.end():].strip()
            if len(lead.split()) >= 3:
                picked = lead
            elif rest:
                picked = _unquote(rest)
            else:
                continue   # an attribution line alone ("the owner, Mon … in CoS:"): its words are on the next line
        else:
            picked = line
        if picked.endswith(":") and len(picked) < 60:
            continue       # a lead-in ("Build it so:"): keep reading
        break
    return _tidy(picked), follow_up


NOTE_PATH = re.compile(r"((?:workstreams|outputs|projects|knowledge)/[^\s)\]'\"<>`&]+?)(?:\.md)?(?=[\s)\]'\"<>`&]|$)")


def note_of(text: str) -> str:
    """The first review note a report names, as a vault path ending in .md, or ""."""
    for m in NOTE_PATH.finditer(str(text or "").replace("%2F", "/")):
        path = m.group(1).rstrip(".,;:")
        if "/assets/" in path or path.endswith((".png", ".jpg", ".html", ".pdf", ".json", ".py")):
            continue
        return path if path.endswith(".md") else path + ".md"
    return ""


def outcome(summary: str) -> str:
    """The report's lead in one or two sentences: no links, ids, resume lines or note pointers."""
    return _clip(_outcome_text(summary), OUTCOME_MAX)


def _outcome_text(summary: str) -> str:
    """outcome() before clipping, for redaction."""
    text = str(summary or "").split(" ⏎ ")[0]
    text = re.sub(r"\bclaude --resume \S+", "", text)
    text = re.sub(r"\bResume:\s*", "", text)
    text = _tidy(text)
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text)
    return " ".join(sentences[:2]) if sentences else text


WAITING_ON = re.compile(r"waiting on (.+?)\s*\((rt-[0-9a-f]{12})\)\s*because\s+(.+)$")


def wait_reason(row: dict[str, Any], names: dict[str, str]) -> tuple[str, str]:
    """(plain words, blocking task id) for why a queued row waits."""
    summary = str(row.get("summary") or "")
    m = WAITING_ON.search(summary)
    if m:
        tid, why = m.group(2), m.group(3).strip()   # the summary's own name for it is never shown
        name = names.get(tid) or "another task"
        if "already running" in why:
            return "Waiting for a free slot", ""
        if "depends on" in why:
            return f"After {name} finishes", tid
        if "for " in why and ("\\" in why or "/" in why):
            return f"After {name} frees a shared folder", tid
        return f"After {name}: {_tidy(why)}", tid
    if str(row.get("status")) == "deferred":
        return "Deferred: " + (_tidy(summary) or "held for later"), ""
    if summary.strip().lower() in ("", "queued", "started", "routing"):
        return "Waiting for a free slot", ""
    return _tidy(summary), ""


# --- typical length ------------------------------------------------------------------------------------------------

def typical_minutes(rows: list[dict[str, Any]], now: datetime) -> tuple[dict[str, float], float]:
    cutoff = now - timedelta(days=TYPICAL_WINDOW_DAYS)
    per: dict[str, list[float]] = {}
    for r in rows:
        if r.get("status") != "done":
            continue
        end = _time(r.get("finished_at"))
        start = _time(r.get("attempt_began_at")) or _time(r.get("started_at"))
        if not end or not start or end < cutoff or end <= start:
            continue
        minutes = (end - start).total_seconds() / 60
        if minutes > 24 * 60:
            continue   # a row parked overnight says nothing about a run's length
        per.setdefault(str(r.get("workstream") or ""), []).append(minutes)
    every = [m for v in per.values() for m in v]
    overall = statistics.median(every) if len(every) >= TYPICAL_MIN_RUNS else TYPICAL_FALLBACK_MIN
    return {k: statistics.median(v) for k, v in per.items() if len(v) >= TYPICAL_MIN_RUNS}, overall


def _queue_settings() -> tuple[bool, int]:
    """router.yaml dispatch.queue_owner_first and queue_maintenance_aging_minutes, read as text like worker_cap."""
    owner_first, aging = True, MAINTENANCE_AGING_MIN
    try:
        text = (phone_console.root() / "system" / "config" / "router.yaml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return owner_first, aging
    for line in text.splitlines():
        key, _, value = line.strip().partition(":")
        value = value.split("#", 1)[0].strip().lower()
        if key == "queue_owner_first":
            owner_first = value not in ("false", "no", "off", "0")
        elif key == "queue_maintenance_aging_minutes" and value.isdigit():
            aging = int(value)
    return owner_first, aging


# Queued rows the dispatcher passes over for now (dispatch.queue_hold): they take no free slot and get no start time.
HELD = re.compile(r"^waiting on (?:the switchboard hold|the owner|the multiplexer|the usage limit|the quiet window|memory)"
                  r"|usage limit|quiet window|launch hold|continuation", re.I)


def held(row: dict[str, Any]) -> bool:
    return bool(HELD.search(str(row.get("summary") or ""))) or bool(row.get("needs_ruling"))


def queue_rank(row: dict[str, Any], now: datetime) -> tuple[int, float]:
    """dispatch.queue_rank, read-only: urgent first, then the owner's asks, then switchboard fixes until they age."""
    born = _time(row.get("created_at"))
    created = born.timestamp() if born else float("inf")
    if row.get("jump_queue"):
        return (-1, created)
    owner_first, aging = _queue_settings()
    if not owner_first or str(row.get("workstream") or "") != MAINTENANCE:
        return (0, created)
    if aging > 0 and born and now - born >= timedelta(minutes=aging):
        return (0, created)
    return (1, created)


# --- dismissals ----------------------------------------------------------------------------------------------------

def _dismiss_path() -> Path:
    return inbox.state_dir() / "phone-workers-dismissed.json"


def _phase(status: Any) -> str:
    status = str(status or "")
    return "running" if status in RUNNING_STATUSES else "queue" if status in QUEUE_STATUSES else "finished"


_dismiss_lock = threading.Lock()
_dismiss_cache: dict[str, Any] = {"key": None, "data": {}}


def dismissed(now: datetime | None = None, strict: bool = False) -> dict[str, dict[str, str]]:
    """{task id: {"at", "phase"}} for the last 7 days. A mark hides the row only in the list it was hidden from: a
    Running card hidden while it ran shows again under Finished with its outcome. Unreadable reads as the last good
    copy (or raises OSError with strict=True, so a write never wipes the other marks)."""
    now = now or _now()
    path = _dismiss_path()
    try:
        st = path.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None and _dismiss_cache["key"] == key and not strict:
        data = _dismiss_cache["data"]
    else:
        try:
            data = inbox.load_json_strict(path, {})
        except OSError:
            if strict:
                raise
            data = _dismiss_cache["data"]
        else:
            _dismiss_cache.update(key=key, data=data)
    if not isinstance(data, dict):
        return {}
    cutoff = now - timedelta(days=KEEP_DAYS)
    out = {}
    for task_id, value in data.items():
        mark = value if isinstance(value, dict) else {"at": str(value), "phase": ""}
        at = _time(mark.get("at"))
        if at and at >= cutoff:
            out[str(task_id)] = {"at": str(mark.get("at")), "phase": str(mark.get("phase") or "")}
    return out


def is_hidden(marks: dict[str, dict[str, str]], task_id: str, phase: str) -> bool:
    mark = marks.get(task_id)
    return bool(mark) and mark["phase"] in ("", phase)


TASK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")   # rt-… tasks and job rows (capacity-…, skill-sync-…)
DISMISS_MAX = 2000


def set_dismissed(task_id: str, hide: bool) -> dict[str, Any]:
    """Hide (or, for undo, show again) one row on every device. Never touches the task itself."""
    if not TASK_RE.fullmatch(str(task_id or "")):
        return {"ok": False, "text": "That row is not a task."}
    row = next((r for r in reversed(ledger_rows()) if r.get("id") == task_id), None)
    if hide and row is None:
        return {"ok": False, "text": "That row is not a task."}
    with _dismiss_lock:   # never _lock: a slow Dropbox write must not hold up the lists
        try:
            data = dismissed(strict=True)
        except OSError:
            return {"ok": False, "text": "The hidden list could not be read. Try again in a minute."}
        if hide:
            if len(data) >= DISMISS_MAX:   # keep the newest marks; a week of rows is far under this
                for old in sorted(data, key=lambda k: data[k]["at"])[:len(data) - DISMISS_MAX + 1]:
                    data.pop(old, None)
            data[task_id] = {"at": _iso(_now()), "phase": _phase(row.get("status"))}
        else:
            data.pop(task_id, None)
        inbox.write_json(_dismiss_path(), data)
    # Served lists pick this up at once: latest() applies the marks to the last good copy on every request.
    inbox.log(f"phone workers: {'dismiss' if hide else 'undo'} {task_id}")
    return {"ok": True, "text": "Hidden on your devices. The task is untouched." if hide else "Back in the list."}


_outcomes: dict[tuple[str, int], tuple[str, str]] = {}
_descriptions: dict[int, str] = {}
_privacy_seen: dict[str, Any] = {}


def _privacy_stamp(base: Path) -> tuple[Any, ...] | None:
    """(size, mtime) of the private identifier list and the private workstream list; None when either cannot be
    statted for a reason other than being absent (then nothing is cached)."""
    import private_identifiers  # noqa: PLC0415
    out: list[Any] = []
    for path in (Path(private_identifiers.list_path(base)), base / "system" / "config" / "private-workstreams.txt"):
        try:
            st = path.stat()
            out.append((str(path), st.st_size, st.st_mtime_ns))
        except FileNotFoundError:
            out.append((str(path), None))
        except OSError:
            return None
    return tuple(out)


def _cache_ok(base: Path) -> bool:
    """Redacted text is cached only while both privacy lists are unchanged: an identifier or private workstream
    added later must reach text already shown (security review, Dec 11 2026)."""
    stamp = _privacy_stamp(base)
    if stamp is None or _privacy_seen.get("stamp") != stamp:
        _outcomes.clear()
        _descriptions.clear()
        _privacy_seen["stamp"] = stamp
    return stamp is not None


def _redact_then_clip(text: str, limit: int, base: Path) -> tuple[str, bool]:
    """Redact the whole line first, then clip, so a cut can never leave part of a withheld value showing. Also says
    whether the result may be cached: not when a privacy list could not be read (that blank is temporary)."""
    raw = phone_console.redact_shown(text, base) if text else ""
    if raw == phone_console.WITHHELD_TEXT:
        return "", False
    if raw == phone_console.PRIVATE_TEXT or raw.startswith("(line withheld"):
        raw = ""
    return (_clip(raw, limit) if raw else ""), True


def _safe_short(text: str, base: Path) -> str:
    """A short line through phone_console.redact; "" when redaction withholds it."""
    out = phone_console.redact_shown(text, base) if text else ""
    if out in (phone_console.PRIVATE_TEXT, phone_console.WITHHELD_TEXT) or out.startswith("(line withheld"):
        return ""
    return out


def safe_description(prompt: str, base: Path) -> str:
    """describe(), redacted like every phone text (a brief can name an account or a private workstream), once per
    brief text."""
    cache = _cache_ok(base)
    key = hash(prompt)
    hit = _descriptions.get(key) if cache else None
    if hit is not None:
        return hit
    whole, follow_up = _description_text(prompt)
    text, ok = _redact_then_clip(whole, DESC_MAX, base)
    if follow_up and text:
        text = "Follow-up: " + text
    if cache and ok:
        if len(_descriptions) > 2000:
            _descriptions.clear()
        _descriptions[key] = text
    return text


def _outcome_and_note(row: dict[str, Any], base: Path) -> tuple[str, str]:
    """The redacted one- or two-sentence outcome and the review note of a finished row, once per summary text.
    Only the short outcome goes through phone_console.redact: the private-identifier check hashes every word, and
    150 whole reports took 27 s cold on Dec 11 2026, where the short leads take a fraction of that."""
    summary = str(row.get("summary") or "")
    cache = _cache_ok(base)
    key = (str(row.get("id") or ""), hash(summary))
    hit = _outcomes.get(key) if cache else None
    if hit is not None:
        return hit
    lead, ok = _redact_then_clip(_outcome_text(summary), OUTCOME_MAX, base)
    note = note_of(summary)
    if note and phone_console.redact(note, base) != note:
        note = ""
    if cache and ok:
        if len(_outcomes) > 2000:
            _outcomes.clear()
        _outcomes[key] = (lead, note)
    return lead, note


# --- the view ------------------------------------------------------------------------------------------------------

def _private(slug: str, name: str, base: Path) -> bool:
    return phone_console.names_private(f"{slug} {name}", base)


def view(tabs: list[dict[str, Any]] | None = None, base: Path | None = None) -> dict[str, Any]:
    """{"running", "finished", "queue", "cap"} for /api/workers (protocol 11). `tabs` is phone_console.workers()."""
    base = base or phone_console.root()
    now = _now()
    rows = ledger_rows()
    hidden = dismissed(now)
    typical, overall = typical_minutes(rows, now)
    by_ref = {str(t.get("ref")): t for t in (tabs or []) if t.get("ref")}
    names: dict[str, str] = {}

    def head(r: dict[str, Any]) -> dict[str, Any]:
        slug = str(r.get("workstream") or "")
        emoji, name = title_of(slug, base)
        private = _private(slug, name, base)
        if not private:
            name = _safe_short(name, base) or slug.replace("-", " ").title()
        if r.get("id"):
            names[str(r["id"])] = "a private workstream" if private else f"{emoji} {name}".strip()
        return {"id": str(r.get("id") or ""), "workstream": "" if private else slug,
                "emoji": "" if private else emoji, "name": "Private workstream" if private else name,
                "private": private}

    running: list[dict[str, Any]] = []
    ends: list[datetime] = []
    by_id_end: dict[str, datetime] = {}
    for r in rows:
        if str(r.get("status")) not in RUNNING_STATUSES:
            continue
        item = head(r)
        started = _time(r.get("attempt_began_at")) or _time(r.get("started_at")) or _time(r.get("launched_at")) \
            or _time(r.get("created_at"))
        typ = typical.get(str(r.get("workstream") or ""), overall)
        ref = str(r.get("workspace_ref") or "")
        tab = by_ref.get(ref, {})
        state = str(tab.get("state") or "")
        asks = [q for q in (r.get("worker_questions") or [])
                if isinstance(q, dict) and not q.get("answered") and q.get("delivered")]
        if asks:
            state = "blocked"
        if state not in phone_console.STATE_LABEL:
            state = "working"
        item.update(
            description="" if item["private"] else safe_description(str(r.get("prompt") or ""), base),
            started_at=_iso(started), typical_min=round(typ),
            ref=ref if tab else "",
            state=state, state_label=phone_console.STATE_LABEL[state],
            activity="" if item["private"] else inbox.plain(str(tab.get("activity") or ""))[:160],
            dismissed=is_hidden(hidden, item["id"], "running"),
        )
        running.append(item)
        if started:
            end = started + timedelta(minutes=typ)
            end = end if end > now else now + timedelta(minutes=10)   # past its usual length: assume soon, not never
            ends.append(end)
            by_id_end[item["id"]] = end
    running.sort(key=lambda i: i["started_at"] or "")

    # Who starts next, roughly: each free slot goes to the next row in the dispatcher's order; a row that waits on
    # one task starts when that task is expected to end. Wait reasons name the task they wait on by its workstream,
    # looked up in the whole ledger, so a private one reads "a private workstream" whatever its summary says.
    blockers = {m.group(2) for r in rows if str(r.get("status")) in QUEUE_STATUSES
                for m in [WAITING_ON.search(str(r.get("summary") or ""))] if m}
    for r in rows:
        if str(r.get("id") or "") in blockers and str(r["id"]) not in names:
            head(r)
    queued = sorted((r for r in rows if str(r.get("status")) in QUEUE_STATUSES),
                    key=lambda r: (str(r.get("status")) == "deferred", queue_rank(r, now)))
    cap = worker_cap(base)
    heap = [now] * max(0, cap - len(running)) + sorted(ends)[: max(0, min(cap, len(running)))]
    heapq.heapify(heap)
    queue: list[dict[str, Any]] = []
    for pos, r in enumerate(queued, 1):
        item = head(r)
        why, blocker = wait_reason(r, names)
        if item["private"]:   # a private row's summary can name its details: say only that it waits
            why = "Deferred" if str(r.get("status")) == "deferred" else "Waiting"
        else:
            why = _safe_short(why, base) or "Waiting"
        typ = typical.get(str(r.get("workstream") or ""), overall)
        if str(r.get("status")) == "deferred" or held(r):
            start = None
        elif blocker and blocker in by_id_end:
            start = max(by_id_end[blocker], now)
        elif heap:
            start = max(heapq.heappop(heap), now)
            heapq.heappush(heap, start + timedelta(minutes=typ))
        else:
            start = None
        item.update(position=pos, description="" if item["private"] else safe_description(str(r.get("prompt") or ""), base),
                    why=why, queued_at=_iso(_time(r.get("created_at"))), start_at=_iso(_round_up(start, now)),
                    urgent=queue_rank(r, now)[0] < 0, dismissed=is_hidden(hidden, item["id"], "queue"))
        queue.append(item)

    cutoff = now - timedelta(days=KEEP_DAYS)
    done_rows = []
    for r in rows:
        if str(r.get("status")) not in FINISHED_STATUSES:
            continue
        end = _time(r.get("finished_at")) or _time(r.get("updated_at"))
        if end and end >= cutoff:
            done_rows.append((end, r))
    done_rows.sort(key=lambda p: p[0], reverse=True)
    finished: list[dict[str, Any]] = []
    for end, r in done_rows[:FINISHED_MAX]:
        item = head(r)
        status = str(r.get("status"))
        short, note = ("", "") if item["private"] else _outcome_and_note(r, base)
        ref = str(r.get("workspace_ref") or "")
        item.update(status=status, status_label=OUTCOME_WORD.get(status, status.title()), finished_at=_iso(end),
                    description="" if item["private"] else safe_description(str(r.get("prompt") or ""), base),
                    outcome=short, note=note,
                    ref=ref if ref in by_ref and by_ref[ref].get("task_status") == status else "",
                    dismissed=is_hidden(hidden, item["id"], "finished"))
        finished.append(item)

    return {"running": running, "finished": finished, "queue": queue, "cap": cap}


def _round_up(moment: datetime | None, now: datetime) -> datetime | None:
    """Start estimates in 5-minute steps: a slot estimated from `now` would otherwise move the feed's version on
    every rebuild and end the long poll every 4 s (code review, Dec 11 2026)."""
    if moment is None:
        return None
    step = 300
    seconds = math.ceil(moment.timestamp() / step) * step
    return datetime.fromtimestamp(seconds, timezone.utc)


_latest: dict[str, Any] = {"at": 0.0, "data": None, "building": False, "failed_at": 0.0, "key": None,
                            "loaded": False, "saved_at": 0.0, "done": None, "stamp": None, "saved_stamp": None}
FRESH_S = 4.0
# The Workers tab could sit on "Loading…" on a slow link. The first /api/workers after each code restart built the
# lists in line: 5.6 s here for 150 finished rows (every outcome and brief redacted cold), longer on the live server
# while the Inbox's own cold build ran beside it, and about 10 restarts a day. Now: the last good lists are kept on
# disk and answer the first request at once; a first-ever request waits at most FIRST_WAIT_S for the background build
# (then {}: the app shows its tab list and the held poll brings the lists when they land); and a copy is rebuilt only
# when the ledger or the tabs changed, or every MAX_AGE_S, instead of every FRESH_S while a device watches.
MAX_AGE_S = 60.0                  # start estimates move in 5-minute steps, so a minute-old copy is still right
FIRST_WAIT_S = 3.0
DISK_FILE = "workers-view-cache.json"
DISK_MAX_AGE_S = 86400.0
SAVE_EVERY_S = 60.0


_load_lock = threading.Lock()


def _inputs_key(tabs: list[dict[str, Any]] | None) -> tuple[Any, ...]:
    """What a fresh build would read that can change between requests: the ledger file and the tabs."""
    path = _ledger_path()
    try:
        st = path.stat()
        ledger: Any = (st.st_mtime_ns, st.st_size)
    except OSError:
        ledger = None
    return ledger, json.dumps(tabs or [], sort_keys=True, ensure_ascii=False, default=str)


def _disk_path() -> Path | None:
    """The kept lists' file in the Inbox state folder. None under a test without its own INBOX_STATE_DIR, so a test
    never reads or writes the live copy."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and not os.environ.get("INBOX_STATE_DIR"):
        return None
    return inbox.state_dir() / DISK_FILE


def _stamp_text(base: Path) -> str | None:
    stamp = _privacy_stamp(base)
    return None if stamp is None else json.dumps(stamp, default=str)


def _save(data: dict[str, Any], at: float, stamp: str | None) -> None:
    """The last good lists on disk (phone-safe text only, as served), with the stamp of the privacy lists they were
    redacted under: the stamp read before the build, and only when the lists did not change during it (security
    review: a stamp read after the build could label old text with a new list). A failed write
    costs only the next start's head start."""
    import time  # noqa: PLC0415
    path = _disk_path()
    if path is None or stamp is None:
        return
    try:
        inbox.write_json(path, {"at": at, "stamp": stamp, "data": data})
        with _lock:
            _latest.update(saved_at=time.time(), saved_stamp=stamp)
    except Exception as error:  # noqa: BLE001
        inbox.log(f"phone workers: kept lists not saved ({type(error).__name__})")


def _load() -> None:
    """Once per process: the saved lists become the served copy (a rebuild always starts behind them). Never a
    copy over a day old, and never one redacted under different privacy lists: an identifier or private workstream
    added since must reach text already shown (security review)."""
    import time  # noqa: PLC0415
    with _load_lock:   # held for the read, so a request beside the start-up warm-up waits for it, not 3 s
        if _latest["loaded"]:
            return
        _latest["loaded"] = True
        _load_file(time.time())


def _load_file(now: float) -> None:
    path = _disk_path()
    if path is None:
        return
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        data, at, stamp = saved["data"], float(saved["at"]), saved["stamp"]
    except (OSError, ValueError, KeyError, TypeError):
        return
    if not isinstance(data, dict) or not all(isinstance(data.get(k), list) for k in ("running", "finished", "queue")):
        return
    if now - at > DISK_MAX_AGE_S or stamp != _stamp_text(phone_console.root()):
        return
    with _lock:
        if _latest["data"] is None:
            _latest.update(data=data, at=at, key=("saved",), stamp=stamp, saved_stamp=stamp)


def latest(tabs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """view(), but never in the way of a request: the last good copy at once (from disk after a restart), rebuilt in
    the background when its inputs changed and it is older than FRESH_S, or once it is older than MAX_AGE_S (the
    inbox build's pattern). With no copy at all, the request waits up to
    FIRST_WAIT_S for that build; a failed build waits 30 s before the next try. Hidden marks are applied to the copy
    on every request, so a swipe shows on every device at once and a build that started before it cannot undo it.
    {} until a build has worked: the app then keeps its older tab list."""
    import time  # noqa: PLC0415

    _load()
    key = _inputs_key(tabs)
    base = phone_console.root()
    now_stamp = _stamp_text(base)

    def build(done: threading.Event) -> None:
        try:
            before = _stamp_text(base)
            data = view(tabs)
            steady = before is not None and _stamp_text(base) == before
            with _lock:
                changed = _latest["data"] != data or _latest["saved_stamp"] != before
                _latest.update(at=time.time(), data=data, key=key, stamp=before)
                save = steady and changed and time.time() - _latest["saved_at"] >= SAVE_EVERY_S
            if save:
                _save(data, time.time(), before)
        except Exception as error:  # noqa: BLE001
            inbox.log(f"phone workers: build failed ({type(error).__name__})")
            with _lock:
                _latest["failed_at"] = time.time()
        finally:
            with _lock:
                _latest["building"] = False
            done.set()

    with _lock:
        if _latest["data"] is not None and _latest["stamp"] != now_stamp:
            # The privacy lists changed since this copy was redacted: never served again; the request waits for a
            # rebuild like a first one (security review).
            _latest.update(data=None, key=None)
        data, age, busy, wait = _latest["data"], time.time() - _latest["at"], _latest["building"], _latest["done"]
        moved = _latest["key"] != key
        saved = _latest["key"] == ("saved",)   # loaded from disk: always rebuilt behind the first request
        # A failed build waits 30 s before the next, copy or not (code review: a build failing on every try started
        # a new 5 s build each second under a held poll).
        start = not busy and time.time() - _latest["failed_at"] > 30 and (
            data is None or (moved and (age >= FRESH_S or saved)) or age >= MAX_AGE_S)
        if start:
            wait = threading.Event()
            _latest.update(building=True, done=wait)
            threading.Thread(target=build, args=(wait,), name="phone-workers", daemon=True).start()
    if data is None and wait is not None:
        wait.wait(FIRST_WAIT_S)
        with _lock:   # a build that started under the old lists is never served under the new ones
            data = _latest["data"] if _latest["stamp"] == now_stamp else None
    return _with_marks(data) if data is not None else {}


# Fields the apps never read, or read only for a value they default to anyway: `workstream` (the slug; the card
# shows the name), `private` when False, `dismissed` when False and `ref` when blank. Android reads them with
# optBoolean and optString, whose defaults are False and "".
LEAN_DROP_ALWAYS = ("workstream",)
LEAN_DROP_FALSY = ("private", "dismissed", "ref")


def lean(data: dict[str, Any]) -> dict[str, Any]:
    """A copy of /api/workers for the wire without the fields above. The served copy keeps them."""
    out = dict(data)
    for section in ("running", "finished", "queue"):
        items = data.get(section)
        if isinstance(items, list):
            out[section] = [{k: v for k, v in item.items()
                             if k not in LEAN_DROP_ALWAYS and not (k in LEAN_DROP_FALSY and not v)}
                            if isinstance(item, dict) else item for item in items]
    return out


def _with_marks(data: dict[str, Any]) -> dict[str, Any]:
    marks = dismissed()
    out = dict(data)
    for key, phase in (("running", "running"), ("queue", "queue"), ("finished", "finished")):
        out[key] = [dict(item, dismissed=is_hidden(marks, item["id"], phase)) for item in data.get(key, [])]
    return out


def report(task_id: str, base: Path | None = None) -> dict[str, Any] | None:
    """The full report of one task for the Finished sheet: redacted, with its review note path."""
    if not TASK_RE.fullmatch(str(task_id or "")):
        return None
    base = base or phone_console.root()
    row = next((r for r in reversed(ledger_rows()) if r.get("id") == task_id), None)
    if row is None:
        return None
    slug = str(row.get("workstream") or "")
    emoji, name = title_of(slug, base)
    if _private(slug, name, base):
        return {"id": task_id, "emoji": "", "name": "Private workstream", "report": phone_console.PRIVATE_TEXT,
                "note": "", "description": "", "status": str(row.get("status") or ""), "finished_at": ""}
    summary = str(row.get("summary") or "")
    text = "" if summary.strip().lower() in ("", "started", "queued", "launching") \
        else phone_console.redact_shown(summary.replace(" ⏎ ", "\n"), base)
    return {"id": task_id, "emoji": emoji, "name": name, "status": str(row.get("status") or ""),
            "description": safe_description(str(row.get("prompt") or ""), base), "report": text,
            "note": note_of(text), "finished_at": _iso(_time(row.get("finished_at")))}


if __name__ == "__main__":
    print(json.dumps(view(phone_console.workers()), ensure_ascii=False, indent=1)[:20000])

#!/usr/bin/env python3
"""phone_console.py: what the Switchboard Remote app reads and sends besides the inbox (rt-3c03453d8fe8).

A browser view is hard to read and type on, so the app is a native console: a CoS chat tab, a Workers tab and a
viewer for the notes, compare pages, images and PDFs CoS links, which otherwise open only in Obsidian on the laptop.

inbox_server.py serves all of this on the same tailnet-only port (8443) behind the same three checks as the inbox:
the laptop's tailnet Host, the Tailscale login header `tailscale serve` adds, and the paired phone's cookie. This
module holds the logic, so it can be tested without a server:

* CoS chat. The CoS session's own transcript (Claude Code's JSONL, read from its tail only), user and assistant
  text only: no tool calls, no tool results, no system reminders. Every turn goes through `redact` first.
* Sending to CoS. The owner's message is typed into the CoS tab through the inject guard
  (lib/cmux-inject-guard.sh, `cig_safe_send`), which never types over a draft or into a running turn. When the guard
  holds it, the message waits in a small outbox in the private inbox folder (outside any synced folder) and a background loop
  retries it every 10 seconds; the app shows "queued, CoS is busy" until it lands.
* Workers. Every wmux sidebar tab, in sidebar order, with its ledger row (task summary, age), its agent state
  (Running, Idle, Waiting on you) and an activity line read from the last entry of its session transcript.
* Files. `resolve` turns any link CoS writes (http://obsidian.localhost:7472/n/<id>, /c/<id>, obsidian://open,
  a vault-relative path, a file:// link or an absolute path inside the vault or a live task worktree) into a vault
  file, and `refusal` decides whether the phone may see it. Refused: local/, people/, notes/sensitive/,
  notes/chrome-tabs/, .state/, system/state/, .git/, private workstreams, any other hidden folder, gitignored files
  (except a file in .amp/in that a report or CoS turn names), path tricks, and a note or PDF that holds a private
  identifier, a key or a token. The app shows "Not available on the phone" for every refusal.

Redaction (`redact`): token-shaped keys (local_backup's patterns), private identifiers (the whole line is withheld),
and anything naming a private workstream (the whole turn becomes a generic line). When the private identifier list
cannot be read, text is withheld rather than shown.

Environment for tests: PHONE_ROOT (the vault), PHONE_COS_TRANSCRIPT, PHONE_COS_REF, PHONE_AGENT_STATE_FILE,
PHONE_WORKSPACES_FILE, PHONE_TRANSCRIPT_DIR (session transcripts by id), PHONE_SEND_DRY=1 (record sends, type
nothing), PHONE_SEND_BUSY=1 (dry sends are held, as if CoS were busy), PHONE_NO_GIT=1.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "lib"))
import inbox  # noqa: E402

TAIL_BYTES = 6 * 1024 * 1024        # the CoS transcript runs to hundreds of MB; only its tail is read
TURNS_MAX = 80
TEXT_MAX = 12_000
SEND_MAX = 4000
OUTBOX_MAX = 10
OUTBOX_RETRY_S = 10
OUTBOX_EXPIRE_S = 6 * 3600
FILE_MAX = 25 * 1024 * 1024
PDF_SCAN_MAX = 15 * 1024 * 1024
PRIVATE_TEXT = "A private workstream update. Details stay on the laptop."
WITHHELD_TEXT = "Hidden on the phone: a privacy list on the laptop could not be read."
REFUSED = "Not available on the phone"
NOTE_MAX = 400_000                  # characters of a note the viewer renders
LINE_MAX = 4000                     # characters of one note line (keeps the inline regexes linear enough)

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}
BLOCKED_TOP = {"local", "people", ".state", ".git", ".obsidian", ".claude", ".agents", "graphify-out"}
BLOCKED_PAIRS = {("system", "state"), ("notes", "sensitive"), ("notes", "chrome-tabs")}


def root() -> Path:
    forced = os.environ.get("PHONE_ROOT")
    return Path(forced) if forced else inbox.root()


# --- redaction -----------------------------------------------------------------------------------------------------

_private_cache: dict[str, Any] = {}


class PrivateListUnreadable(Exception):
    """system/config/private-workstreams.txt exists but could not be read: everything is treated as private."""


def private_markers(base: Path | None = None) -> list[re.Pattern[str]]:
    """Patterns that name a private workstream: its slug and its display name (config.yaml `name:`). Raises
    PrivateListUnreadable (never cached) when the list cannot be read, so callers withhold rather than show."""
    base = base or root()
    key = str(base)
    if _private_cache.get("key") == key and _private_cache.get("at", 0) > time.time() - 120:
        return _private_cache["pats"]
    pats: list[re.Pattern[str]] = []
    try:
        import private_workstreams  # noqa: PLC0415
        slugs = private_workstreams.slugs(base)
    except Exception as error:
        raise PrivateListUnreadable(type(error).__name__) from error
    for slug in sorted(slugs):
        pats.append(re.compile(r"(?<![\w-])" + re.escape(slug) + r"(?![\w-])", re.I))
        for folder in (base / "workstreams" / slug, base / "workstreams" / "_archive" / slug):
            try:
                text = (folder / "config.yaml").read_text(encoding="utf-8")
            except OSError:
                continue
            m = re.search(r"^name:\s*[\"']?(.+?)[\"']?\s*$", text, re.M)
            if m and len(m.group(1).strip()) >= 4:
                pats.append(re.compile(r"(?<!\w)" + re.escape(m.group(1).strip()) + r"(?!\w)", re.I))
    _private_cache.update(key=key, at=time.time(), pats=pats)
    return pats


def private_slugs(base: Path | None = None) -> frozenset[str]:
    import private_workstreams  # noqa: PLC0415
    return private_workstreams.slugs(base or root())


def names_private(text: str, base: Path | None = None) -> bool:
    """True when the text names a private workstream, or when the private list cannot be read (fail closed)."""
    try:
        pats = private_markers(base)
    except PrivateListUnreadable:
        return True
    return any(p.search(text or "") for p in pats)


CODE_FENCE = re.compile(r"^```[^\n]*\n(.*?)^```[ \t]*$", re.M | re.S)
CODE_FOLD_LINES = 10


def fold_code(text: str) -> str:
    """Long fenced code blocks in chat turns become one line: CoS often pastes file excerpts and drafts there."""
    def fold(m: re.Match[str]) -> str:
        n = m.group(1).count("\n")
        return m.group(0) if n <= CODE_FOLD_LINES else f"_Code block hidden on the phone ({n} lines)._"
    return CODE_FENCE.sub(fold, text)


def _identifier_list(base: Path):
    import private_identifiers  # noqa: PLC0415
    return private_identifiers, private_identifiers.load_list(base)


def scrub_keys(text: str) -> str:
    """Token-shaped keys (local_backup.SECRET_PATTERNS) become [hidden]."""
    try:
        import local_backup  # noqa: PLC0415
        out = []
        for line in text.split("\n"):
            new, _ = local_backup.redact_line(line.encode("utf-8", "replace"))
            out.append(new.decode("utf-8", "replace"))
        return re.sub(r"\[REDACTED:[\w-]+\]", "[hidden]", "\n".join(out))
    except Exception:
        return re.sub(r"(?i)\b(?:sk-ant-|sk-|xox[abeoprs]-|gh[pousr]_|github_pat_|AKIA|AIza|ya29\.)[\w.-]{10,}", "[hidden]", text)


def redact(text: str, base: Path | None = None, limit: int = TEXT_MAX) -> str:
    """Text the phone may show: keys hidden, private identifier lines withheld, private workstream text replaced
    by one generic line. Fails closed when either list exists but cannot be read."""
    base = base or root()
    text = str(text or "")[:limit]
    if not text.strip():
        return ""
    try:
        pats = private_markers(base)
    except PrivateListUnreadable:
        return WITHHELD_TEXT
    if any(p.search(text) for p in pats):
        return PRIVATE_TEXT
    text = scrub_keys(text)
    try:
        mod, listed = _identifier_list(base)
    except Exception:
        return WITHHELD_TEXT
    if listed is not None:
        text, _ = mod.redact_text(text, listed)
    return text


def pdf_text(raw: bytes) -> str | None:
    """The PDF's bytes with every Flate stream inflated, as text to scan; None when a stream will not inflate
    (the caller refuses the file: text it cannot read is text it cannot check)."""
    import zlib  # noqa: PLC0415
    parts = [raw.decode("latin-1")]
    for m in re.finditer(rb"/FlateDecode.{0,400}?stream\r?\n", raw, re.S):
        start = m.end()
        end = raw.find(b"endstream", start)
        if end < 0:
            return None
        try:
            parts.append(zlib.decompressobj().decompress(raw[start:end], 20 * 1024 * 1024).decode("latin-1"))
        except zlib.error:
            return None
    text = "\n".join(parts)
    # Text-showing operators keep words in (...) runs: join them so a value split across runs is still found.
    return text + "\n" + "".join(re.findall(r"\(((?:[^()\\]|\\.){0,200})\)", text))


def holds_private(raw: bytes, base: Path | None = None) -> bool:
    """True when file bytes hold a private identifier or a key, or name a private workstream. A PDF is checked on
    its inflated streams; one that cannot be inflated counts as holding something."""
    base = base or root()
    if raw[:4] == b"%PDF":
        got = pdf_text(raw)
        if got is None:
            return True
        text = got
    else:
        text = raw.decode("utf-8", "replace")
    try:
        _, listed = _identifier_list(base)
    except Exception:
        return True
    if listed is not None and listed.kinds_in(text):
        return True
    if scrub_keys(text) != text:
        return True
    return names_private(text, base)


# --- transcripts ---------------------------------------------------------------------------------------------------

def projects_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def transcript_for(session_id: str) -> Path | None:
    """The session's transcript, <claude config>/projects/<project>/<session>.jsonl (PHONE_TRANSCRIPT_DIR in tests)."""
    if not session_id or not re.fullmatch(r"[0-9a-f-]{36}", session_id):
        return None
    forced = os.environ.get("PHONE_TRANSCRIPT_DIR")
    if forced:
        path = Path(forced) / f"{session_id}.jsonl"
        return path if path.is_file() else None

    def find() -> Path | None:
        best: Path | None = None
        try:
            folders = [d for d in projects_dir().iterdir() if d.is_dir()]
        except OSError:
            return None
        for folder in folders:
            cand = folder / f"{session_id}.jsonl"
            if cand.is_file() and (best is None or cand.stat().st_mtime > best.stat().st_mtime):
                best = cand
        return best
    return cached(f"transcript:{session_id}", 60, find)


_tail_cache: dict[str, tuple[tuple[int, float, int], list[dict[str, Any]]]] = {}
_tail_lock = threading.Lock()


def tail_lines(path: Path, limit: int = TAIL_BYTES) -> list[dict[str, Any]]:
    """The parsed JSON lines in the last `limit` bytes of a transcript (the first, cut line is dropped). Cached on
    size and mtime, so a held request polling once a second costs one stat."""
    try:
        st = path.stat()
    except OSError:
        return []
    sig = (st.st_size, st.st_mtime, limit)
    with _tail_lock:
        hit = _tail_cache.get(str(path))
        if hit and hit[0] == sig:
            return hit[1]
    with path.open("rb") as fh:
        start = max(0, st.st_size - limit)
        fh.seek(start)
        data = fh.read()
    lines = data.split(b"\n")
    if start:
        lines = lines[1:]
    rows: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    with _tail_lock:
        _tail_cache[str(path)] = (sig, rows)
        while len(_tail_cache) > 40:
            _tail_cache.pop(next(iter(_tail_cache)))
    return rows


_REMINDER = re.compile(r"<(system-reminder|command-[\w-]+|local-command-[\w-]+|task-notification|user-prompt-submit-hook)\b[^>]*>.*?</\1>", re.S)
REPORT_LEAD = re.compile(r"^\s*\[(?:ROUTER REPORT|WORKSPACE REPORT|WORKER QUESTION|NEXT-UP AUTOPOST|PHONE PUSH FLUSH|[^\]\n]{1,80}·\s*rt-[0-9a-f]{12})")


def _user_text(content: Any) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    else:
        return ""
    text = _REMINDER.sub("", text[:TEXT_MAX * 4]).strip()
    if not text or text.startswith(("<", "Caveat:", "This session is being continued")):
        return ""
    return text


def visible_turns(rows: list[dict[str, Any]], limit: int = TURNS_MAX, base: Path | None = None,
                  assistant_only: bool = False) -> list[dict[str, Any]]:
    """User and assistant text turns, oldest first, redacted. Tool calls, tool results, sidechains, meta lines and
    system reminders never appear. Consecutive assistant lines of one message merge into one turn."""
    out: list[dict[str, Any]] = []
    for row in rows:
        kind = row.get("type")
        if kind not in ("user", "assistant") or row.get("isSidechain") or row.get("isMeta"):
            continue
        # Compaction summaries hold paths, code excerpts and tool output from the whole session.
        if row.get("isCompactSummary") or row.get("isVisibleInTranscriptOnly"):
            continue
        msg = row.get("message") or {}
        content = msg.get("content")
        if kind == "user":
            if assistant_only:
                continue
            if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                continue
            text = _user_text(content)
            if not text:
                continue
            role = "report" if REPORT_LEAD.match(text) else "user"
            out.append({"id": str(row.get("uuid") or len(out)), "role": role, "text": text,
                        "at": str(row.get("timestamp") or "")})
            continue
        if not isinstance(content, list):
            continue
        text = "\n\n".join(str(b.get("text") or "").strip() for b in content
                           if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip())
        if not text:
            continue
        mid = str(msg.get("id") or "")
        if out and out[-1]["role"] == "assistant" and mid and out[-1].get("_mid") == mid:
            out[-1]["text"] += "\n\n" + text
            continue
        out.append({"id": str(row.get("uuid") or len(out)), "role": "assistant", "text": text,
                    "at": str(row.get("timestamp") or ""), "_mid": mid})
    out = out[-limit:]
    for turn in out:
        turn.pop("_mid", None)
        text = turn["text"][:TEXT_MAX * 2]
        turn["text"] = redact(fold_code(text) if turn["role"] != "user" else text, base)
    return out


TOOL_ACTIVITY = (
    (re.compile(r"^(Bash|PowerShell|BashOutput|KillShell|Monitor)$"), "Running command"),
    (re.compile(r"^(Write|Edit|MultiEdit|NotebookEdit)$"), "Writing file"),
    (re.compile(r"^(Read|Grep|Glob|LS)$"), "Reading files"),
    (re.compile(r"^(WebFetch|WebSearch)$|chrome|browser", re.I), "Browsing"),
    (re.compile(r"^(Agent|Task|Workflow)$"), "Running a subagent"),
    (re.compile(r"^(TodoWrite|TaskCreate|TaskUpdate)$"), "Planning"),
    (re.compile(r"^Skill$"), "Loading a skill"),
    (re.compile(r"^mcp__"), "Using a connector"),
)


def activity_of(rows: list[dict[str, Any]]) -> str:
    """A short activity line from the last transcript entry: the tool it runs, or that it is writing or thinking."""
    for row in reversed(rows):
        kind = row.get("type")
        if kind not in ("user", "assistant") or row.get("isSidechain"):
            continue
        content = (row.get("message") or {}).get("content")
        if kind == "user":
            return "Thinking"
        if isinstance(content, list) and content:
            last = content[-1] if isinstance(content[-1], dict) else {}
            if last.get("type") == "tool_use":
                name = str(last.get("name") or "")
                for pat, label in TOOL_ACTIVITY:
                    if pat.search(name):
                        return label
                return "Using a tool"
            if last.get("type") == "thinking":
                return "Thinking"
            return "Writing a reply"
    return ""


# --- wmux and the ledger -------------------------------------------------------------------------------------------

def _wmux_json(args: list[str], timeout: float = 10.0) -> Any:
    import mux  # noqa: PLC0415
    argv, extra = mux.wmux_cli()
    if not argv:
        return None
    try:
        out = subprocess.run([*argv, *args], capture_output=True, text=True, timeout=timeout,
                             stdin=subprocess.DEVNULL, env={**os.environ, **extra})
        return json.loads(out.stdout) if out.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


_cache: dict[str, tuple[float, Any]] = {}
_cache_lock = threading.Lock()


def cached(key: str, seconds: float, make):
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.time() - seconds:
            return hit[1]
    value = make()
    with _cache_lock:
        _cache[key] = (time.time(), value)
    return value


def agent_states() -> dict[str, dict[str, Any]]:
    """wmux agent-state rows keyed by Claude session id."""
    forced = os.environ.get("PHONE_AGENT_STATE_FILE")
    data = inbox.load_json(Path(forced), {}) if forced else cached("agent-state", 2, lambda: _wmux_json(["agent-state"]) or {})
    rows = (data or {}).get("states") or []
    return {str(r.get("sessionId")): r for r in rows if isinstance(r, dict) and r.get("sessionId")}


def workspaces() -> list[dict[str, Any]]:
    """The wmux sidebar tabs in order (through the cmux shim, as owner_tabs reads them)."""
    forced = os.environ.get("PHONE_WORKSPACES_FILE")
    if forced:
        return list((inbox.load_json(Path(forced), {}) or {}).get("workspaces") or [])

    def read() -> list[dict[str, Any]]:
        try:
            import owner_tabs  # noqa: PLC0415
            return owner_tabs.cmux_workspaces()
        except Exception:
            return []
    return cached("workspaces", 3, read)


def cos_target() -> dict[str, str]:
    """{"ref", "session"} of the live CoS tab."""
    if os.environ.get("PHONE_COS_REF") is not None:
        return {"ref": os.environ.get("PHONE_COS_REF", ""), "session": os.environ.get("PHONE_COS_SESSION", "")}

    def read() -> dict[str, str]:
        try:
            import owner_tabs  # noqa: PLC0415
            tab = owner_tabs.cos_tab(owner_tabs.cmux_workspaces(), owner_tabs.agents_by_workspace(),
                                     owner_tabs.configured_agent())
            return {"ref": str(tab.get("ref") or ""), "session": str(tab.get("thread_id") or "")}
        except Exception:
            return {"ref": "", "session": ""}
    return cached("cos", 20, read)


def cos_transcript() -> Path | None:
    forced = os.environ.get("PHONE_COS_TRANSCRIPT")
    if forced:
        return Path(forced)
    return transcript_for(cos_target().get("session", ""))


def ledger_rows() -> list[dict[str, Any]]:
    path = Path(os.environ.get("RUNNING_TASKS_FILE") or root() / "system" / "state" / "running-tasks.json")
    data = inbox.load_json(path, {})
    rows = data.get("tasks", data) if isinstance(data, dict) else data
    if isinstance(rows, dict):
        rows = list(rows.values())
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


STATE_LABEL = {"working": "Running", "idle": "Idle", "blocked": "Waiting on you"}
TERMINAL = ("done", "failed", "cancelled", "blocked")


def cos_status() -> dict[str, str]:
    session = cos_target().get("session", "")
    row = agent_states().get(session) if session else None
    state = str((row or {}).get("state") or "unknown")
    label = {"working": "working", "idle": "idle", "blocked": "waiting on a prompt"}.get(state, "unknown")
    return {"state": state, "label": label}


def _age(value: Any) -> str:
    stamp = inbox.parse_time(value)
    if stamp.year < 2000:
        return ""
    now = inbox.parse_time(os.environ["INBOX_NOW"]) if os.environ.get("INBOX_NOW") else datetime.now(timezone.utc)
    mins = max(0, int((now - stamp).total_seconds() // 60))
    if mins < 60:
        return f"{mins} min"
    if mins < 48 * 60:
        return f"{mins // 60} h {mins % 60} min" if mins < 600 else f"{mins // 60} h"
    return f"{mins // 1440} days"


def _split_title(title: str) -> tuple[str, str]:
    title = (title or "").strip()
    m = re.match(r"^([^\w\s(\[]{1,8})\s+(.*)$", title)
    return (m.group(1), m.group(2)) if m else ("", title)


def _row_for(ws: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    desc = str(ws.get("description") or "")
    m = re.search(r"rt-[0-9a-f]{12}", desc)
    if m:
        hit = [r for r in rows if r.get("id") == m.group(0)]
        if hit:
            return hit[-1]
    live = [r for r in rows if r.get("workspace_ref") == ws.get("ref") and str(r.get("status")) not in TERMINAL]
    return live[-1] if live else {}


def _summary_of(row: dict[str, Any]) -> str:
    summary = str(row.get("summary") or "")
    if summary and summary.lower() not in ("started", "queued", "launching", "running"):
        return summary
    prompt = str(row.get("prompt") or "")
    lines = [ln.strip() for ln in prompt.splitlines()
             if ln.strip() and not re.match(r"^(Workstream|Browser):", ln.strip())]
    return lines[0] if lines else ""


def workers(base: Path | None = None) -> list[dict[str, Any]]:
    """Every wmux sidebar tab: name, emoji, state, activity line, task summary and age."""
    base = base or root()
    rows = ledger_rows()
    states = agent_states()
    cos = cos_target()
    out = []
    for ws in workspaces():
        ref = str(ws.get("ref") or "")
        emoji, name = _split_title(str(ws.get("title") or ""))
        row = _row_for(ws, rows)
        is_cos = bool(ref) and ref == cos.get("ref")
        session = cos.get("session", "") if is_cos else str(row.get("session_id") or row.get("thread_id") or "")
        st = states.get(session) if session else None
        state = str((st or {}).get("state") or ("none" if not session else "unknown"))
        if state == "blocked":
            activity = "Waiting on you"
        elif state == "working":
            path = transcript_for(session)
            activity = (activity_of(tail_lines(path, 512 * 1024)) if path else "") or "Working"
        elif state == "idle":
            activity = "Idle"
        else:
            activity = "No agent" if state == "none" else ""
        slug = str(row.get("workstream") or "")
        summary = str(ws.get("description") or "") if is_cos else (_summary_of(row) or str(ws.get("description") or ""))
        private = names_private(f"{slug} {name}", base)
        out.append({
            "ref": ref, "emoji": "" if private else emoji, "name": "Private workstream" if private else name,
            "state": state, "state_label": STATE_LABEL.get(state, "No agent" if state == "none" else "Unknown"),
            "activity": activity, "is_cos": is_cos,
            "summary": "" if private else inbox.plain(redact(summary, base))[:220],
            "age": _age(row.get("started_at") or row.get("launched_at") or row.get("created_at")),
            "task_status": str(row.get("status") or ""),
            "blocked_reason": "" if private else inbox.plain(redact(str((st or {}).get("blockedReason") or ""), base))[:200],
        })
    return out


def worker_detail(ref: str, base: Path | None = None) -> dict[str, Any] | None:
    """One tab's latest report (its ledger summary once it has one) and its recent visible messages, read only."""
    base = base or root()
    ws = next((w for w in workspaces() if str(w.get("ref")) == ref), None)
    if not ws:
        return None
    row = _row_for(ws, ledger_rows())
    emoji, name = _split_title(str(ws.get("title") or ""))
    cos = cos_target()
    is_cos = ref == cos.get("ref")
    session = cos.get("session", "") if is_cos else str(row.get("session_id") or row.get("thread_id") or "")
    slug = str(row.get("workstream") or "")
    if names_private(f"{slug} {name}", base):
        return {"ref": ref, "emoji": "", "name": "Private workstream", "report": PRIVATE_TEXT, "status": "",
                "messages": []}
    summary = "" if is_cos else str(row.get("summary") or "")
    report = "" if summary.lower() in ("", "started", "queued", "launching") else redact(summary.replace(" ⏎ ", "\n"), base)
    path = transcript_for(session)
    messages = visible_turns(tail_lines(path, 2 * 1024 * 1024), limit=12, base=base, assistant_only=True) if path else []
    return {"ref": ref, "emoji": emoji, "name": name, "report": report, "status": str(row.get("status") or ""),
            "messages": messages}


# --- sending to CoS ------------------------------------------------------------------------------------------------

_outbox_lock = threading.Lock()


def outbox_path() -> Path:
    import inbox_server  # noqa: PLC0415
    return inbox_server.private_dir() / "cos-outbox.json"


def _outbox() -> list[dict[str, Any]]:
    data = inbox.load_json(outbox_path(), [])
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def _save_outbox(rows: list[dict[str, Any]]) -> None:
    path = outbox_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    inbox.write_json(path, rows[-50:])


def clean_message(text: str) -> str:
    """The composer's text as one line for the CoS input box: controls and bidi overrides dropped (they could steer
    the terminal), line breaks as the " ⏎ " marker switchboard already reads as a new line."""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch == "\n" or (ord(ch) >= 0x20 and not 0x7f <= ord(ch) <= 0x9f
                                                         and not 0x202a <= ord(ch) <= 0x202e
                                                         and not 0x2066 <= ord(ch) <= 0x2069))
    lines = [" ".join(ln.split()) for ln in text.split("\n")]
    text = " ⏎ ".join(ln for ln in lines if ln)[:SEND_MAX]
    # The cmux shim turns the spellings \r, \n, \t, \e and \x.. into keystrokes (cmux-shim.py unescape), so a
    # Windows path like C:\new\report.md would press Enter mid-message. A backslash before one of those letters
    # becomes a forward slash, which Windows paths accept too.
    text = re.sub(r"\\(?=[rntexRNTEX])", "/", text)
    # A leading ! runs a shell command in Claude Code, / a slash command, # a memory note, - could read as a flag.
    if text[:1] in ("!", "/", "#", "-"):
        text = "(phone) " + text
    return text[:SEND_MAX + 8]


SENT, HELD, UNSURE = "sent", "held", "unconfirmed"


def _type_into_cos(text: str) -> str:
    """One guarded attempt: SENT when typed and submitted, HELD when the guard deferred it (CoS busy or a draft in
    the box, safe to retry), UNSURE when the outcome is unknown (guard exit 3 or a timeout). The guard's rule is
    never to retry an unknown outcome, since most of them did land."""
    if os.environ.get("PHONE_SEND_DRY") == "1":
        if os.environ.get("PHONE_SEND_BUSY") == "1":
            return HELD
        if os.environ.get("PHONE_SEND_UNSURE") == "1":
            return UNSURE
        with (root() / "phone-sends.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"text": text}) + "\n")
        return SENT
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return HELD
    ref = cos_target().get("ref", "")
    if not ref:
        return HELD
    guard = SCRIPTS / "lib" / "cmux-inject-guard.sh"
    try:
        proc = subprocess.run(["bash", "-c", 'source "$1" >/dev/null 2>&1; cig_safe_send "$2" "$3" 4 1', "_",
                               str(guard), ref, text], capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return UNSURE
    except (OSError, subprocess.SubprocessError):
        return HELD   # the guard never started, so nothing was typed
    if proc.returncode == 0:
        return SENT
    if proc.returncode == 3:
        return UNSURE
    return HELD


# The outbox file is read and written under _outbox_lock, held only briefly. Typing into CoS (up to a minute) runs
# under _typing_lock instead, so a phone send never waits behind the flusher: when typing is busy, it queues.
_typing_lock = threading.Lock()


def send_to_cos(text: str) -> dict[str, Any]:
    """Queue the owner's message, then deliver queued messages in order if the guard allows. Never types over a
    draft; a message the guard holds stays queued for the flusher."""
    message = clean_message(text)
    if not message:
        return {"state": "empty"}
    with _outbox_lock:
        rows = _outbox()
        if sum(1 for r in rows if r.get("state") == "queued") >= OUTBOX_MAX:
            return {"state": "full"}
        row = {"id": uuid.uuid4().hex[:12], "text": message, "state": "queued",
               "at": inbox.iso(datetime.now(timezone.utc)), "tries": 0}
        rows.append(row)
        _save_outbox(rows)
    flush_outbox()
    state = next((r.get("state") for r in _outbox() if r.get("id") == row["id"]), "queued")
    inbox.log(f"phone console: message to CoS from the paired phone, {state}")
    return {"state": state, "id": row["id"]}


def _next_queued() -> dict[str, Any] | None:
    """Expire stale rows and return the oldest queued one (under the outbox lock)."""
    with _outbox_lock:
        rows = _outbox()
        now = datetime.now(timezone.utc)
        changed = False
        first = None
        for row in rows:
            if row.get("state") != "queued":
                continue
            if (now - inbox.parse_time(row.get("at"))).total_seconds() > OUTBOX_EXPIRE_S:
                row["state"] = "expired"
                changed = True
            elif first is None:
                first = dict(row)
        if changed:
            _save_outbox(rows)
        return first


def _mark(row_id: str, outcome: str) -> None:
    with _outbox_lock:
        rows = _outbox()
        for row in rows:
            if row.get("id") == row_id:
                row["tries"] = int(row.get("tries", 0)) + 1
                if outcome == SENT:
                    row["state"] = "delivered"
                    row["delivered_at"] = inbox.iso(datetime.now(timezone.utc))
                elif outcome == UNSURE:
                    row["state"] = "unconfirmed"
        _save_outbox(rows)


def flush_outbox() -> int:
    """Deliver queued messages in order; stop at the first one the guard holds or cannot confirm. Returns how many
    landed. When another thread is already typing, returns 0 at once (that thread delivers in order)."""
    if not _typing_lock.acquire(blocking=False):
        return 0
    landed = 0
    try:
        while True:
            row = _next_queued()
            if row is None:
                break
            outcome = _type_into_cos(str(row.get("text") or ""))
            _mark(str(row.get("id")), outcome)
            if outcome != SENT:
                break
            landed += 1
    finally:
        _typing_lock.release()
    if landed:
        inbox.log(f"phone console: {landed} queued message(s) reached CoS")
    return landed


def outbox_view() -> list[dict[str, Any]]:
    """Recent phone messages and their state, for the app (text included: it is the owner's own)."""
    cutoff = datetime.now(timezone.utc).timestamp() - 24 * 3600
    return [{"id": r.get("id"), "state": r.get("state"), "text": redact(str(r.get("text") or "")), "at": r.get("at")}
            for r in _outbox() if inbox.parse_time(r.get("at")).timestamp() > cutoff][-20:]


_flusher: dict[str, Any] = {}


def start_flusher() -> None:
    if _flusher.get("thread"):
        return

    def loop() -> None:
        while True:
            time.sleep(OUTBOX_RETRY_S)
            try:
                if any(r.get("state") == "queued" for r in _outbox()):
                    flush_outbox()
            except Exception:
                pass
    thread = threading.Thread(target=loop, name="cos-outbox", daemon=True)
    thread.start()
    _flusher["thread"] = thread


_turns_cache: dict[str, Any] = {}


def cos_turns(base: Path | None = None) -> list[dict[str, Any]]:
    """The CoS chat turns, re-read and re-redacted only when the transcript changed."""
    path = cos_transcript()
    if not path or not path.is_file():
        return []
    st = path.stat()
    sig = (str(path), st.st_size, st.st_mtime)
    if _turns_cache.get("sig") == sig:
        return _turns_cache["turns"]
    turns = visible_turns(tail_lines(path), base=base)
    _turns_cache.update(sig=sig, turns=turns)
    return turns


def cos_view(base: Path | None = None) -> dict[str, Any]:
    turns = cos_turns(base)
    status = cos_status()
    outbox = outbox_view()
    digest = hashlib.sha1(json.dumps([turns[-1]["id"] if turns else "", len(turns), status, outbox],
                                     sort_keys=True).encode()).hexdigest()[:16]
    return {"version": digest, "status": status, "turns": turns, "outbox": outbox}


def workers_view(base: Path | None = None) -> dict[str, Any]:
    rows = workers(base)
    digest = hashlib.sha1(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:16]
    return {"version": digest, "workers": rows}


# --- files ---------------------------------------------------------------------------------------------------------

def worktrees_dir() -> Path:
    forced = os.environ.get("SWITCHBOARD_WORKTREES_DIR")
    if forced:
        return Path(forced)
    try:
        import review_surface  # noqa: PLC0415
        return review_surface.worktrees_dir(root())
    except Exception:
        return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "switchboard" / "worktrees"


def _under(path: Path, parent: Path) -> bool:
    a = os.path.normcase(os.path.abspath(str(path)))
    b = os.path.normcase(os.path.abspath(str(parent))).rstrip("\\/")
    return a == b or a.startswith(b + os.sep)


def live_checkouts() -> list[Path]:
    """Worktrees of tasks that are live in the ledger: a mid-task note is still only there."""
    trees = worktrees_dir()
    out = []
    for row in ledger_rows():
        if str(row.get("status")) in ("done", "failed", "cancelled"):
            continue
        wt = Path(str(row.get("worktree") or ""))
        try:
            if str(wt) not in ("", ".") and wt.is_dir() and _under(wt.resolve(), trees.resolve()):
                out.append(wt.resolve())
        except OSError:
            continue
    return out


class Target:
    """A file the phone asked for: its checkout root and vault-relative path."""

    def __init__(self, checkout: Path, rel: str, kind: str = "") -> None:
        self.checkout = Path(checkout)
        self.rel = rel.replace("\\", "/").lstrip("/")
        self.kind = kind or kind_of(self.rel)

    @property
    def path(self) -> Path:
        return self.checkout / self.rel


def kind_of(rel: str) -> str:
    ext = Path(rel).suffix.lower()
    if ext == ".md":
        return "note"
    if ext in IMAGE_TYPES:
        return "image"
    if ext == ".pdf":
        return "pdf"
    if ext in (".html", ".htm"):
        return "compare"
    return "other"


NOTE_URL = re.compile(r"^https?://(?:127\.0\.0\.1|(?:obsidian\.)?localhost)(?::\d+)?/(n|c)/([0-9a-f]{6,40})/?$", re.I)
OPEN_URL = re.compile(r"^https?://(?:127\.0\.0\.1|(?:obsidian\.)?localhost)(?::\d+)?/(?:open|view)\?(.*)$", re.I)
ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|/)")


def _unc(text: str) -> bool:
    """A network path (\\\\server\\share, //server/share, \\\\?\\...): touching it would make the laptop connect out
    and offer its Windows sign-in, so it is refused before any filesystem call."""
    return str(text).replace("\\", "/").startswith("//")


def _from_absolute(raw: str) -> Target | None:
    if _unc(raw) or "\x00" in raw:
        return None
    base = root().resolve()
    plain = Path(os.path.abspath(raw))
    roots = [base, *live_checkouts(), worktrees_dir()]
    if not any(_under(plain, r) for r in roots):
        return None   # checked on the plain path first: nothing outside the vault is ever opened
    try:
        path = plain.resolve()
    except (OSError, ValueError):
        return None
    if _under(path, base):
        return Target(base, path.relative_to(base).as_posix())
    for checkout in live_checkouts():
        if _under(path, checkout):
            rel = path.relative_to(checkout).as_posix()
            return Target(base, rel) if (base / rel).is_file() else Target(checkout, rel)
    trees = worktrees_dir().resolve()
    if _under(path, trees):
        # A finished task's worktree: its files are on main now, at the same relative path.
        parts = path.relative_to(trees).parts
        if len(parts) > 1:
            return Target(base, Path(*parts[1:]).as_posix())
    return None


def resolve(ref: str) -> Target | str:
    """A link or path from a CoS turn, report or inbox card, as a vault file. Returns a Target, "browser" for a
    link the phone opens in its own browser, or "" when it is no file the phone can show."""
    ref = (ref or "").strip().strip("<>()[]\"'")
    if not ref or len(ref) > 2000:
        return ""
    low = ref.lower()
    if re.match(r"^https://(?:www\.)?claude\.ai/", low):
        return "browser"
    m = NOTE_URL.match(ref)
    if m:
        import review_surface  # noqa: PLC0415
        kind, link_id = m.group(1).lower(), m.group(2).lower()
        if kind == "n":
            rel = review_surface.note_for_link_id(link_id, root())
            if rel:
                return Target(root(), rel if rel.endswith(".md") else rel + ".md", "note")
            try:
                live = review_surface.live_note_for_link_id(link_id, root())
            except Exception:
                live = None
            if live:
                vault_rel, _live_file, checkout = live
                return Target(Path(checkout).resolve(), str(vault_rel), "note")
            return ""
        got = review_surface.compare_page_for_link_id(link_id, root())
        if not got:
            return ""
        page_path, checkout = got
        try:
            rel = Path(page_path).resolve().relative_to(Path(checkout).resolve()).as_posix()
        except ValueError:
            return ""
        return Target(Path(checkout).resolve(), rel, "compare")
    m = OPEN_URL.match(ref)
    if m:
        rel = (parse_qs(m.group(1)).get("file") or [""])[0]
        return resolve(rel) if rel else ""
    if low.startswith("obsidian://"):
        query = parse_qs(urlsplit(ref).query)
        if (query.get("vault") or ["switchboard"])[0] != "switchboard":
            return ""
        rel = (query.get("file") or [""])[0]
        if not rel:
            return ""
        if not Path(rel).suffix:
            rel += ".md"
        return Target(root(), rel)
    if low.startswith("file://"):
        raw = unquote(urlsplit(ref).path)
        if re.match(r"^/[A-Za-z]:/", raw):
            raw = raw[1:]
        return _from_absolute(raw) or ""
    if low.startswith(("http://", "https://")):
        return "browser"
    if _unc(ref):
        return ""
    if ABSOLUTE.match(ref):
        return _from_absolute(ref) or ""
    rel = ref.replace("\\", "/")
    if not Path(rel).suffix:
        rel += ".md"
    return Target(root(), rel)


def _git_ignored(checkout: Path, rel: str) -> bool:
    if os.environ.get("PHONE_NO_GIT") == "1":
        return False
    try:
        out = subprocess.run(["git", "-C", str(checkout), "check-ignore", "-q", "--", rel], capture_output=True,
                             timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return True
    return out.returncode != 1   # 0: ignored; 128: git failed, which counts as ignored (fail closed)


def _git_tracked(checkout: Path, rel: str) -> bool:
    """A PDF is served only when git tracks it: PDF text is hard to check, and a statement or form dropped into a
    folder is usually untracked."""
    if os.environ.get("PHONE_NO_GIT") == "1":
        return True
    try:
        out = subprocess.run(["git", "-C", str(checkout), "ls-files", "--error-unmatch", "--", rel],
                             capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0


def named_in_reports(rel: str) -> bool:
    """True when a worker report (a ledger summary or a report turn in CoS) or a CoS reply names this whole path.
    The owner's own messages, phone ones included, never count."""
    needle = re.escape(rel.replace("\\", "/").lower())
    pat = re.compile(r"(?:^|[\s(\[<`'\"/])" + needle + r"(?=$|[\s)\]>`'\".,;:])")
    texts = [str(r.get("summary") or "") for r in ledger_rows()[-200:]]
    texts += [t["text"] for t in cos_turns() if t.get("role") in ("assistant", "report")]
    return any(pat.search(text.replace("\\", "/").lower()) for text in texts)


def refusal(target: Target) -> str:
    """Why the phone may not see this file, or "" when it may."""
    rel = target.rel
    parts = tuple(p.lower() for p in rel.split("/") if p)
    if not parts or any(p in ("..", ".") or ":" in p for p in parts):
        return "path"
    if parts[0] in BLOCKED_TOP or parts[:2] in BLOCKED_PAIRS:
        return "private folder"
    try:
        private = {s.casefold() for s in private_slugs()}
    except Exception:
        return "private workstream list unreadable"
    loose = re.sub(r"[-_./]+", " ", rel)
    if any(s in rel.casefold() for s in private) or names_private(loose) or redact(rel) != rel:
        return "private name"
    # Every file of a private workstream, its tracked CONTEXT.md and config.yaml included.
    if parts[0] == "workstreams" and len(parts) > 1:
        slug = parts[2] if parts[1] == "_archive" and len(parts) > 2 else parts[1]
        if slug.casefold() in private:
            return "private workstream"
    hidden = [p for p in parts[:-1] if p.startswith(".")]
    in_amp = parts[:2] == (".amp", "in") and hidden == [".amp"]
    if hidden and not in_amp:
        return "hidden folder"
    kind = kind_of(rel)
    if kind == "other":
        return "file type"
    if kind == "compare" and (len(parts) < 2 or parts[-2] != "compare"):
        return "file type"
    if in_amp and kind == "pdf":
        return "scratch file"
    checkout = target.checkout.resolve()
    try:
        real = target.path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return "missing"
    if not _under(real, checkout) or not real.is_file():
        return "outside the vault"
    if real.relative_to(checkout).as_posix().lower() != "/".join(parts):
        return "link"
    if real.stat().st_size > FILE_MAX:
        return "too large"
    if in_amp:
        if not named_in_reports(rel):
            return "scratch file no report names"
    elif _git_ignored(checkout, rel):
        return "gitignored"
    if kind == "pdf" and not _git_tracked(checkout, rel):
        return "PDF git does not track"
    if kind in ("note", "compare") or (kind == "pdf" and real.stat().st_size <= PDF_SCAN_MAX):
        if holds_private(real.read_bytes()):
            return "holds a private identifier or key"
        side = real.with_suffix(".md")
        if kind == "compare" and side.is_file() and holds_private(side.read_bytes()):
            return "holds a private identifier or key"
    elif kind == "pdf":
        return "PDF too large to check"
    return ""


# --- rendering -----------------------------------------------------------------------------------------------------

def esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def view_href(ref: str) -> str:
    return "/view?ref=" + quote(ref, safe="")


def file_href(target: Target) -> str:
    return "/file?ref=" + quote(str(target.path), safe="")


def _near(note: Target, link: str) -> Target | None:
    """A link inside a note: vault-relative first (Obsidian's habit), then relative to the note's folder."""
    link = unquote(link.split("#", 1)[0].split("|", 1)[0].strip())
    if not link or ":" in link or "\x00" in link or _unc(link):
        return None
    for rel in (link.lstrip("/"), (Path(note.rel).parent / link).as_posix()):
        rel = os.path.normpath(rel).replace("\\", "/")
        if rel.startswith(".."):
            continue
        for cand in (rel, rel + ".md"):
            target = Target(note.checkout, cand)
            if target.path.is_file():
                return target
    return None


def inline(text: str, note: Target) -> str:
    """Inline Markdown to escaped HTML: images, wikilinks, links, code, bold, italic. Everything else is text."""
    tokens: list[str] = []

    def keep(markup: str) -> str:
        tokens.append(markup)
        return f"\x00{len(tokens) - 1}\x00"

    def image(target: Target | None, alt: str) -> str:
        if not target or target.kind != "image" or refusal(target):
            return keep(f'<span class="refused">{esc(REFUSED)}</span>')
        return keep(f'<a href="{esc(view_href(str(target.path)))}"><img src="{esc(file_href(target))}" '
                    f'alt="{esc(alt)}"></a>')

    text = text.replace("\x00", "")
    text = re.sub(r"`([^`]+)`", lambda m: keep(f"<code>{esc(m.group(1))}</code>"), text)
    text = re.sub(r"!\[\[([^\]]+)\]\]", lambda m: image(_near(note, m.group(1)), Path(m.group(1)).stem), text)
    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", lambda m: image(_near(note, m.group(2)), m.group(1)), text)

    def wiki(m: re.Match[str]) -> str:
        target, _, label = m.group(1).partition("|")
        found = _near(note, target)
        label = label or Path(target).stem
        ok = found is not None and not refusal(found)
        return keep(f'<a href="{esc(view_href(str(found.path)))}">{esc(label)}</a>') if ok else esc(label)
    text = re.sub(r"\[\[([^\]]+)\]\]", wiki, text)

    def link(m: re.Match[str]) -> str:
        label, href = m.group(1), m.group(2)
        if re.match(r"^(https?|obsidian|file)://", href, re.I):
            dest = href if href.lower().startswith("https://claude.ai/") else view_href(href)
        else:
            found = _near(note, href)
            dest = view_href(str(found.path)) if found is not None and not refusal(found) else ""
        return keep(f'<a href="{esc(dest)}">{esc(label)}</a>') if dest else esc(label)
    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, text)
    text = re.sub(r"(?<![\w\"=/])((?:https?|obsidian)://[^\s<>()\"]+)", lambda m: keep(f'<a href="{esc(view_href(m.group(1)))}">{esc(m.group(1))}</a>'), text)
    text = esc(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: tokens[int(m.group(1))], text)


def markdown_html(text: str, note: Target) -> str:
    """A small, safe Markdown renderer: no raw HTML passes, every character is escaped."""
    text = redact(text, limit=NOTE_MAX)
    lines = [ln[:LINE_MAX] for ln in text.replace("\r\n", "\n").split("\n")]
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
        lines = lines[end + 1:] if end else lines
    out: list[str] = []
    para: list[str] = []
    lists: list[str] = []
    i = 0

    def flush() -> None:
        if para:
            out.append(f"<p>{'<br>'.join(inline(p, note) for p in para)}</p>")
            para.clear()

    def close_lists() -> None:
        while lists:
            out.append(f"</{lists.pop()}>")

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            flush()
            close_lists()
            block = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                block.append(lines[i])
                i += 1
            out.append(f"<pre><code>{esc(chr(10).join(block))}</code></pre>")
            i += 1
            continue
        if not stripped:
            flush()
            close_lists()
            i += 1
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if m:
            flush()
            close_lists()
            level = len(m.group(1))
            out.append(f"<h{level}>{inline(m.group(2), note)}</h{level}>")
            i += 1
            continue
        if stripped.startswith("|") and i + 1 < len(lines) and re.match(r"^\|?\s*:?-{3,}", lines[i + 1].strip()):
            flush()
            close_lists()
            head = [c.strip() for c in stripped.strip("|").split("|")]
            rows = []
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            body = "".join("<tr>" + "".join(f"<td>{inline(c, note)}</td>" for c in r) + "</tr>" for r in rows)
            out.append('<div class="tablewrap"><table><thead><tr>' + "".join(f"<th>{inline(c, note)}</th>" for c in head)
                       + f"</tr></thead><tbody>{body}</tbody></table></div>")
            continue
        m = re.match(r"^(\s*)([-+]|\*|\d+[.)])\s+(.*)$", line)
        if m:
            flush()
            tag = "ol" if m.group(2)[0].isdigit() else "ul"
            depth = min(len(m.group(1).replace("\t", "    ")) // 2, 4)
            while len(lists) > depth + 1:
                out.append(f"</{lists.pop()}>")
            if len(lists) == depth + 1 and lists[-1] != tag:
                out.append(f"</{lists.pop()}>")
            while len(lists) < depth + 1:
                out.append(f"<{tag}>")
                lists.append(tag)
            item = re.sub(r"^\[( |x|X)\]\s+", lambda c: "☑ " if c.group(1).strip() else "☐ ", m.group(3))
            out.append(f"<li>{inline(item, note)}</li>")
            i += 1
            continue
        if stripped.startswith(">"):
            flush()
            close_lists()
            quoted = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quoted.append(lines[i].strip()[1:].strip())
                i += 1
            out.append("<blockquote>" + "<br>".join(inline(q, note) for q in quoted) + "</blockquote>")
            continue
        if re.fullmatch(r"-{3,}", stripped):
            flush()
            close_lists()
            out.append("<hr>")
            i += 1
            continue
        close_lists()
        para.append(stripped)
        i += 1
    flush()
    close_lists()
    return "".join(out)


def compare_items(target: Target) -> tuple[str, list[tuple[str, Target | None]]]:
    """(title, [(label, image)]) of a compare page, from the Obsidian compare note beside it when there is one,
    else from the page's own <img> tags."""
    note = Target(target.checkout, Path(target.rel).with_suffix(".md").as_posix())
    items: list[tuple[str, Target | None]] = []
    title = Path(target.rel).stem.replace("-", " ")
    if note.path.is_file():
        text = note.path.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"^#\s+(.+)$", text, re.M)
        title = m.group(1).strip() if m else title
        section = text.split("## Each image", 1)
        if len(section) == 2:
            for line in section[1].splitlines():
                m = re.match(r"^\s*\d+\.\s+(.+?):\s*!?\[\[([^\]]+)\]\]", line)
                if m:
                    items.append((m.group(1), _near(note, m.group(2))))
        if not items:
            for m in re.finditer(r"!\[\[([^\]]+)\]\]", text):
                items.append((Path(m.group(1)).stem, _near(note, m.group(1))))
        return title, items
    page_text = target.path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"<title>([^<]*)</title>", page_text, re.I)
    title = html.unescape(m.group(1)).strip() if m else title
    for m in re.finditer(r"<img\b[^>]*>", page_text, re.I):
        tag = m.group(0)
        src = re.search(r'src="([^"]+)"', tag)
        alt = re.search(r'alt="([^"]*)"', tag)
        if src and not src.group(1).startswith("data:"):
            items.append((html.unescape(alt.group(1)) if alt else Path(src.group(1)).stem,
                          _near(target, html.unescape(src.group(1)))))
    return title, items


def compare_html(target: Target) -> tuple[str, str]:
    title, items = compare_items(target)
    title = redact(title)
    slides = []
    for n, (label, img) in enumerate(items, 1):
        label = redact(label)
        if img is None or img.kind != "image" or refusal(img):
            body = f'<p class="refused">{esc(REFUSED)}</p>'
        else:
            body = (f'<a href="{esc(view_href(str(img.path)))}"><img src="{esc(file_href(img))}" '
                    f'alt="{esc(label)}"></a>')
        slides.append(f'<figure class="slide">{body}<figcaption><b>{n} of {len(items)}</b> · {esc(label)}'
                      f'</figcaption></figure>')
    if not slides:
        slides.append(f'<p class="refused">{esc(REFUSED)}</p>')
    return title, (f'<h1>{esc(title)}</h1><p class="hint">Swipe for the next image. Tap one to zoom.</p>'
                   f'<div class="carousel">{"".join(slides)}</div>')


VIEW_CSS = """
:root{--bg:#f6f5f2;--card:#fff;--ink:#1c1b19;--muted:#6b6862;--line:#e4e1db;--accent:#1f5f8b;
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
@media (prefers-color-scheme:dark){:root{--bg:#161514;--card:#201f1d;--ink:#eeebe6;--muted:#a39f97;--line:#34322e;
--accent:#7fb7de}}
html{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-size:17px;line-height:1.5}
main{max-width:760px;margin:0 auto;padding:14px 16px 48px}a{color:var(--accent)}
h1{font-size:22px;line-height:1.25}h2{font-size:20px}h3{font-size:18px}h4,h5,h6{font-size:16px}
img{max-width:100%;height:auto;border-radius:8px}
pre{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px;overflow-x:auto;font-size:14px}
code{font-family:ui-monospace,Consolas,monospace;font-size:.9em;background:var(--card);border-radius:4px;padding:0 3px}
pre code{padding:0;background:none}
blockquote{margin:10px 0;padding:6px 12px;border-left:3px solid var(--line);color:var(--muted)}
.tablewrap{overflow-x:auto}table{border-collapse:collapse;font-size:15px}
td,th{border:1px solid var(--line);padding:6px 8px;vertical-align:top}th{background:var(--card)}
td img{max-width:220px}
.refused{color:var(--muted);font-style:italic}.hint{color:var(--muted);font-size:14px}
.path{color:var(--muted);font-size:13px;word-break:break-all}
.carousel{display:flex;overflow-x:auto;scroll-snap-type:x mandatory;gap:12px}
.slide{flex:0 0 100%;scroll-snap-align:center;margin:0}
.slide img{width:100%;max-height:72vh;object-fit:contain;background:var(--card)}
figcaption{font-size:15px;margin-top:6px}.single img{width:100%}
"""


def page(title: str, body: str) -> bytes:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><meta name="referrer" content="same-origin">'
            f'<title>{esc(title)}</title><link rel="stylesheet" href="/view.css"></head><body><main>{body}</main>'
            f"</body></html>").encode("utf-8")


def refused_page() -> bytes:
    return page(REFUSED, f'<h1>{esc(REFUSED)}</h1><p class="hint">This file stays on the laptop.</p>')


def render_view(target: Target) -> bytes:
    """HTML for a note, a compare page or an image. (PDFs go to the app's own PDF viewer through /file.)"""
    if target.kind == "note":
        text = target.path.read_text(encoding="utf-8", errors="replace")
        return page(redact(Path(target.rel).stem), f'<p class="path">{esc(target.rel)}</p>' + markdown_html(text, target))
    if target.kind == "compare":
        title, body = compare_html(target)
        return page(title, body)
    if target.kind == "image":
        name = Path(target.rel).name
        return page(name, f'<p class="path">{esc(target.rel)}</p><div class="single">'
                          f'<img src="{esc(file_href(target))}" alt="{esc(name)}"></div>')
    return refused_page()


def resolve_payload(ref: str) -> dict[str, Any]:
    """What the app should do with a tapped link: open the viewer, the PDF viewer, the phone browser, or say no."""
    got = resolve(ref)
    if got == "browser":
        return {"kind": "browser"}
    if not isinstance(got, Target) or refusal(got):
        return {"kind": "refused", "message": REFUSED}
    if got.kind == "pdf":
        return {"kind": "pdf", "url": file_href(got), "name": Path(got.rel).name}
    return {"kind": got.kind, "url": view_href(str(got.path)), "name": Path(got.rel).name}


LINK_IN_TEXT = re.compile(r"(?:https?://(?:127\.0\.0\.1|(?:obsidian\.)?localhost)(?::\d+)?/[^\s<>()\"']+|obsidian://[^\s<>()\"']+|https://claude\.ai/[^\s<>()\"']+)")


def linkify(escaped: str) -> str:
    """Escaped text with CoS's note, compare and artifact links turned into anchors the app opens in its viewer."""
    def anchor(m: re.Match[str]) -> str:
        url = html.unescape(m.group(0))
        href = url if url.startswith("https://claude.ai/") else view_href(url)
        return f'<a href="{esc(href)}">{m.group(0)}</a>'
    return LINK_IN_TEXT.sub(anchor, escaped)

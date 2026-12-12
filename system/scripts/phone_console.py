#!/usr/bin/env python3
"""phone_console.py: what the Switchboard app (switchboard Remote up to 1.1) reads and sends besides the inbox (Dec 9 2026).

A browser view is hard to read and type on a phone, so the app is a native console: a CoS chat tab, a Workers tab
and a viewer for the notes, compare pages, images and PDFs CoS links (they otherwise open only on the laptop).

inbox_server.py serves all of this on the same tailnet-only port (8443) behind the same three checks as the inbox:
the laptop's tailnet Host, the Tailscale login header `tailscale serve` adds, and the paired phone's cookie. This
module holds the logic, so it can be tested without a server:

* CoS chat. The CoS session's own transcript (Claude Code's JSONL, read from its tail only), user and assistant
  text only: no tool calls, no tool results, no system reminders. Every turn goes through `redact` first.
* Sending to CoS. The owner's message is typed into the CoS tab through the inject guard
  (lib/cmux-inject-guard.sh, `cig_safe_send`), which never types over a draft or into a running turn. When the guard
  holds it, the message waits in a small outbox in the private inbox folder (outside Dropbox) and a background loop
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
cannot be read, text is withheld rather than shown. `redact_shown` also masks secret values in what the chats and the
Workers tab show.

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
import phone_uploads  # noqa: E402
import phone_files  # noqa: E402

TAIL_BYTES = 6 * 1024 * 1024        # the CoS transcript runs to hundreds of MB; only its tail is read
TURNS_MAX = 80                      # what an app before 1.4 gets
HISTORY_MAX = 400                   # turns kept for paging back (Switchboard 1.4)
PAGE = 50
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

# Folders whose .html pages are review pages the phone shows (review_surface.REVIEW_PAGE_DIRS).
REVIEW_PAGE_DIRS = frozenset({"compare", "assets", "artifacts", "reviews"})
PAGE_BODY_MAX = 15 * 1024 * 1024    # what the app's viewer reads of one page (it stops at 16 MB)
REMOTE_IMAGE_MAX = 8 * 1024 * 1024
# Hosted images a review page may show through /remote-img (a README's own GitHub screenshots and badges).
REMOTE_IMAGE_HOSTS = frozenset({"raw.githubusercontent.com", "camo.githubusercontent.com", "github.com",
                                "user-images.githubusercontent.com", "private-user-images.githubusercontent.com",
                                "avatars.githubusercontent.com", "objects.githubusercontent.com"})
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}
BLOCKED_TOP = {"local", "people", ".state", ".git", ".obsidian", ".claude", ".agents", ".graphify-out", "graphify-out"}  # legacy graphify-out kept until the first rebuild renames it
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


_ids_cache: dict[str, Any] = {}
_ids_lock = threading.Lock()


def _identifier_list(base: Path):
    """The private identifier list, kept while its file is unchanged (size and mtime). Dec 9 2026:
    every CoS feed build read the list once per chat turn (78 times) and, because each load is a new object, lost
    its hash memo, so one build ran about 2,200 PBKDF2 hashes and took 5 to 14 s. Held requests rebuild every second,
    which starved the server: answers and sends took 30 to 55 s. A file that changes, disappears or cannot be read
    goes back through load_list, which still fails closed."""
    import private_identifiers  # noqa: PLC0415
    path = private_identifiers.list_path(base)
    try:
        st = os.stat(path)
        stamp = (str(path), st.st_size, st.st_mtime_ns)
    except OSError:
        stamp = None
    with _ids_lock:
        if stamp is not None and _ids_cache.get("stamp") == stamp:
            return private_identifiers, _ids_cache["list"]
    listed = private_identifiers.load_list(base)
    with _ids_lock:
        if stamp is not None and listed is not None:
            _ids_cache.update(stamp=stamp, list=listed)
        else:
            _ids_cache.clear()
    return private_identifiers, listed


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


def redact_shown(text: str, base: Path | None = None, limit: int = TEXT_MAX) -> str:
    """`redact`, then secret values masked (`mask_values`: card and account numbers, sign-in codes, hex keys, the value
    after "password is"): what the Workers tab and the CoS and worker chats show. `redact` alone stays for path
    checks, where masking would refuse a file name with a long hex run."""
    out = redact(text, base, limit)
    return out if out == WITHHELD_TEXT else mask_values(out)


# Nothing is hidden from the owner's own paired phones. Inbox cards and to-dos keep their real titles and context
# on the paired phones, private workstreams included. The one limit: no secret values on any surface (passwords,
# keys, MFA codes, full account or card numbers, the street address): the value is masked and the step stays.
CARD_NUMBER = re.compile(r"(?<![\w-])\d(?:[ -]?\d){11,}(?![\w-])")
LABELLED_NUMBER = re.compile(r"\b((?:account|acct|card|routing|iban|member|policy)\s*(?:number|no\.?|#)?\s*(?:is\s+|:\s*)?)"
                             r"[\d][\d -]{3,}\d\b", re.I)
SIGNIN_CODE = re.compile(r"\b((?:code|otp|2fa|mfa|passcode|pin|token|authy)\s*(?:is\s+|:\s*|#\s*)?)\d{4,8}\b", re.I)
HEX_KEY = re.compile(r"\b[0-9a-f]{32,}\b", re.I)
SECRET_AFTER = re.compile(r"\b((?:password|passcode|passphrase|pin|api key|secret|token)\s+(?:is|to|=|:)\s*)\S+", re.I)


def mask_values(text: str) -> str:
    """Secret values out, words kept: card and account numbers, labelled numbers, sign-in codes, hex keys, and the
    value after "password is" or "token to"."""
    text = CARD_NUMBER.sub("[number hidden]", str(text or ""))
    text = LABELLED_NUMBER.sub(lambda m: m.group(1) + "[number hidden]", text)
    text = HEX_KEY.sub("[hidden]", text)
    text = SECRET_AFTER.sub(lambda m: m.group(1) + "[hidden]", text)
    return SIGNIN_CODE.sub(lambda m: m.group(1) + "[code hidden]", text)


def phone_text(text: str, base: Path | None = None, limit: int = TEXT_MAX) -> str:
    """Card and to-do text for the phone under the Dec 11 ruling: the real words, private workstream names included,
    with keys, private identifier values (the street address, account numbers) and sign-in codes masked. Fails
    closed to WITHHELD_TEXT only when the identifier list exists but cannot be read."""
    text = str(text or "")[:limit]
    if not text.strip():
        return ""
    return mask_values(redact_owner(text, base, limit))


def redact_owner(text: str, base: Path | None = None, limit: int = NOTE_MAX) -> str:
    """Text of a people/ profile or a private workstream note the owner let the phone show (phone_files.owner_scope):
    keys hidden and private identifier lines withheld, as in `redact`, but private workstream names stay. Fails
    closed when the identifier list exists but cannot be read."""
    base = base or root()
    text = scrub_keys(str(text or "")[:limit])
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


# Image bytes only: a data: blob of any other type is text the scan must see, and the run stops at the first
# character that is not base64 (a security review found "\s" let the match run on into plain text).
_DATA_URI = re.compile(rb"data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+(?:\r?\n[A-Za-z0-9+/=]+)*")
_verdict_lock = threading.Lock()
VERDICTS_KEEP = 400
_scan_seen: dict[tuple[str, str], bool] = {}
_scan_lock = threading.Lock()
SCAN_KEEP = 200


def _verdicts_path() -> Path:
    import inbox_server  # noqa: PLC0415
    return inbox_server.private_dir() / "scan-verdicts.json"


def holds_private_file(real: Path, base: Path | None = None, raw: bytes | None = None) -> bool:
    """holds_private for a file the viewer serves, fast enough for a 15 MB review page.

    The identifier check hashes every candidate word run once (PBKDF2), about 11 s for a 180 KB page and minutes
    for an 8 MB one, longer than the app waits. Two changes, neither weaker: an HTML page's base64 data: blobs are
    image bytes, not text, so they are left out of the scan; and the identifier verdict is kept per content hash
    and identifier-list version in the inbox's private folder, so a page is checked once, not on every open. The
    key and private-workstream checks still run on every open, and anything unreadable fails closed."""
    base = base or root()
    raw = real.read_bytes() if raw is None else raw   # page_body scans the very bytes it serves
    if real.suffix.lower() in (".html", ".htm"):
        raw = _DATA_URI.sub(b"data:", raw)
    if raw[:4] == b"%PDF":
        return holds_private(raw, base)
    text = raw.decode("utf-8", "replace")
    digest = hashlib.sha256(raw).hexdigest()
    # The key and private-name scan is kept per content hash and private-name list too: scrub_keys alone took 2.3 s
    # on a 3.8 MB page, on every open, so a page over about 7 MB never fit the viewer's budget.
    try:
        marks = hashlib.sha1("\n".join(p.pattern for p in private_markers(base)).encode()).hexdigest()
    except PrivateListUnreadable:
        return True
    with _scan_lock:
        named = _scan_seen.get((digest, marks))
    if named is None:
        named = scrub_keys(text) != text or names_private(text, base)
        with _scan_lock:
            _scan_seen[(digest, marks)] = named
            while len(_scan_seen) > SCAN_KEEP:
                _scan_seen.pop(next(iter(_scan_seen)))
    if named:
        return True
    try:
        mod, listed = _identifier_list(base)
        st = os.stat(mod.list_path(base))
        stamp = f"{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        stamp = "none"
    except Exception:
        return True
    if listed is None:
        return False
    key = digest + ":" + stamp
    with _verdict_lock:
        try:
            seen = json.loads(_verdicts_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            seen = {}
    if isinstance(seen, dict) and isinstance(seen.get(key), bool):
        return seen[key]
    verdict = bool(listed.kinds_in(text))
    with _verdict_lock:
        try:
            seen = json.loads(_verdicts_path().read_text(encoding="utf-8"))
            seen = seen if isinstance(seen, dict) else {}
        except (OSError, ValueError):
            seen = {}
        seen[key] = verdict
        seen = dict(list(seen.items())[-VERDICTS_KEEP:])
        try:
            _verdicts_path().parent.mkdir(parents=True, exist_ok=True)
            tmp = _verdicts_path().with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(seen), encoding="utf-8")
            tmp.replace(_verdicts_path())
        except OSError:
            pass
    return verdict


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
    # (Dec 10 11:37 PM PT): the scan stats one file in each of ~700 project folders, and every
    # request thread whose 60 s cache had just expired ran it at once; under memory pressure three sat in stat() past
    # 120 s and tripped the stall guard. The known file is checked first (one stat), a full scan runs at most every
    # 10 minutes, and only one thread scans while the others use the last answer.
    key = f"transcript:{session_id}"
    with _cache_lock:
        hit = _cache.get(key)
    known = hit[1] if hit else None
    fresh = hit is not None and hit[0] > time.time() - TRANSCRIPT_RESCAN_S
    if known is not None and fresh:
        try:
            if known.is_file():
                return known
        except OSError:
            pass
    if hit is not None and hit[0] > time.time() - 60 and known is None:
        return None
    if not (_scan_lock.acquire(timeout=10) if hit is None else _scan_lock.acquire(blocking=False)):
        return known   # another scan runs (a hung one never holds a new session's lookup past 10 s)
    try:
        best = find()
        with _cache_lock:
            _cache[key] = (time.time(), best)
        return best
    finally:
        _scan_lock.release()


TRANSCRIPT_RESCAN_S = 600
_scan_lock = threading.Lock()


_tail_cache: dict[str, dict[str, Any]] = {}
_tail_lock = threading.Lock()
TAIL_ROWS_MAX = 6000
# Parsed transcript tails kept in memory: each is up to TAIL_ROWS_MAX rows from a 6 MB tail, tens of MB as Python
# objects. 40 let a day of opened worker chats grow the server until Windows paged it out.
TAIL_CACHE_KEEP = 6


def _parse_rows(data: bytes) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def tail_lines(path: Path, limit: int = TAIL_BYTES) -> list[dict[str, Any]]:
    """The parsed JSON lines in the last `limit` bytes of a transcript (the first, cut line is dropped).

    Read by byte offset ("CoS is still updated very slowly compared to Wmux"): the first read takes
    the tail, and every later one reads only the bytes appended since, up to the last complete line, so a held request
    polling every 250 ms costs one stat and the new lines. A file that shrank or was replaced is read again."""
    try:
        st = path.stat()
    except OSError:
        return []
    key = f"{path}|{limit}"
    with _tail_lock:
        hit = _tail_cache.get(key)
        if hit and hit["size"] == st.st_size and hit["mtime"] == st.st_mtime:
            return hit["rows"]
        grow = hit is not None and st.st_size >= hit["offset"] and hit.get("ino") == getattr(st, "st_ino", 0) \
            and st.st_size - hit["offset"] <= limit
    with path.open("rb") as fh:
        if grow and hit["offset"] > 0:
            # A file rewritten in place to a larger size: the byte before the old offset is no longer a line end.
            fh.seek(hit["offset"] - 1)
            grow = fh.read(1) == b"\n"
        if grow:
            fh.seek(hit["offset"])
            data = fh.read(st.st_size - hit["offset"])
            first_cut = False
            rows = list(hit["rows"])
        else:
            start = max(0, st.st_size - limit)
            fh.seek(start)
            data = fh.read(st.st_size - start)
            first_cut = start > 0
            rows = []
    end = data.rfind(b"\n") + 1          # only whole lines; a line still being written waits for its newline
    body, consumed = data[:end], end
    if first_cut:
        cut = body.find(b"\n") + 1
        body = body[cut:]
    rows.extend(_parse_rows(body))
    if len(rows) > TAIL_ROWS_MAX:
        rows = rows[-TAIL_ROWS_MAX:]
    offset = (hit["offset"] if grow else max(0, st.st_size - limit)) + consumed
    with _tail_lock:
        _tail_cache[key] = {"size": st.st_size, "mtime": st.st_mtime, "offset": offset, "rows": rows,
                            "ino": getattr(st, "st_ino", 0)}
        while len(_tail_cache) > TAIL_CACHE_KEEP:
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


def file_card_lines(content: list[Any]) -> str:
    """The files a SendUserFile call in this message sent, as Markdown links the app opens in its viewer (it asks
    the laptop through /api/resolve, which still decides what the phone may see), so the link opens on the phone. Only the caption and the file name show; the link target is the file:// URL."""
    lines: list[str] = []
    for b in content:
        if not (isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "SendUserFile"):
            continue
        args = b.get("input") if isinstance(b.get("input"), dict) else {}
        files = [str(f) for f in (args.get("files") or []) if isinstance(f, str)][:10]
        caption = str(args.get("caption") or "").strip()[:300]
        if not files:
            continue
        if caption:
            lines.append(f"📎 {caption}")
        for f in files:
            raw = f.replace("\\", "/")
            url = "file:///" + quote(raw.lstrip("/"), safe="/:")
            name = Path(raw).name.replace("[", "(").replace("]", ")")
            lines.append(f"- [{name}]({url})")
    return "\n".join(lines)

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
            turn = {"id": str(row.get("uuid") or len(out)), "role": role, "text": text,
                    "at": str(row.get("timestamp") or "")}
            if role == "user":   # a phone message with images: the app shows thumbnails instead of the path lines
                turn["text"], images = phone_uploads.split_images(text)
                if images:
                    turn["images"] = images
            out.append(turn)
            continue
        if not isinstance(content, list):
            continue
        tools = [str(b.get("name") or "") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
        text = "\n\n".join(str(b.get("text") or "").strip() for b in content
                           if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip())
        cards = file_card_lines(content)
        if cards:   # a file card CoS sent shows as a link the app opens
            text = (text + "\n\n" + cards).strip()
        if tools and not assistant_only:
            # One quiet line per run of tool calls between messages ("Ran 3 commands · Edited 2 files"), as wmux
            # shows them; never the commands, their output or the files themselves.
            if out and out[-1]["role"] == "activity":
                out[-1]["_tools"].extend(tools)
            else:
                out.append({"id": str(row.get("uuid") or len(out)) + "-act", "role": "activity", "text": "",
                            "at": str(row.get("timestamp") or ""), "_tools": list(tools)})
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
        if turn["role"] == "activity":
            turn["text"] = activity_line(turn.pop("_tools", []))
            continue
        text = turn["text"][:TEXT_MAX * 2]
        turn["text"] = _redact_turn(fold_code(text) if turn["role"] != "user" else text, base)
    return out


_redacted: dict[tuple, str] = {}
_redacted_lock = threading.Lock()
REDACTED_KEEP = 400


def _redact_turn(text: str, base: Path | None = None) -> str:
    """redact, remembered per text while both privacy lists are unchanged. CoS writes its
    transcript many times a minute, and every write re-redacted all 80 turns (0.2 s warm, 3 s cold); now only new
    turns are. The key holds the private workstream patterns and the identifier list's file stamp, so a list change
    redacts everything again. When either list cannot be read, redact runs uncached and fails closed."""
    base = base or root()
    try:
        pats = private_markers(base)
        _identifier_list(base)
    except Exception:
        return redact_shown(text, base)
    with _ids_lock:
        stamp = _ids_cache.get("stamp")
    if stamp is None:
        return redact_shown(text, base)
    key = (hashlib.sha1(text.encode("utf-8", "replace")).hexdigest(), str(base), stamp,
           tuple(p.pattern for p in pats))
    with _redacted_lock:
        hit = _redacted.get(key)
    if hit is not None:
        return hit
    value = redact_shown(text, base)
    with _redacted_lock:
        _redacted[key] = value
        while len(_redacted) > REDACTED_KEEP:
            _redacted.pop(next(iter(_redacted)))
    return value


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


ACTIVITY_KINDS = (
    (re.compile(r"^(Bash|PowerShell|BashOutput|KillShell|Monitor)$"), "Ran {n} command", "Ran {n} commands"),
    (re.compile(r"^(Write|Edit|MultiEdit|NotebookEdit)$"), "Edited {n} file", "Edited {n} files"),
    (re.compile(r"^(Read|Grep|Glob|LS)$"), "Read {n} file", "Read {n} files"),
    (re.compile(r"^(WebFetch|WebSearch)$|chrome|browser", re.I), "Browsed {n} page", "Browsed {n} pages"),
    (re.compile(r"^(Agent|Task|Workflow)$"), "Ran {n} subagent", "Ran {n} subagents"),
    (re.compile(r"^mcp__"), "Used {n} connector", "Used {n} connectors"),
)


def activity_line(tools: list[str]) -> str:
    """"Ran 3 commands · Edited 2 files" for a run of tool calls; anything else counts as tools."""
    counts: dict[str, list[Any]] = {}
    for name in tools:
        for pat, one, many in ACTIVITY_KINDS:
            if pat.search(name):
                counts.setdefault(one, [0, one, many])[0] += 1
                break
        else:
            counts.setdefault("tool", [0, "Used {n} tool", "Used {n} tools"])[0] += 1
    return " · ".join((one if n == 1 else many).format(n=n) for n, one, many in counts.values())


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
    import bounded_run  # noqa: PLC0415  a timeout ends node and anything it started
    out = bounded_run.run([*argv, *args], timeout, env={**os.environ, **extra})
    if out is None or out.returncode != 0:
        return None
    try:
        return json.loads(out.stdout)
    except ValueError:
        return None


def _wmux_status(args: list[str], timeout: float = 8.0) -> bool:
    """True when the wmux CLI ran `args` and exited 0."""
    import mux  # noqa: PLC0415
    argv, extra = mux.wmux_cli()
    if not argv:
        return False
    import bounded_run  # noqa: PLC0415
    out = bounded_run.run([*argv, *args], timeout, env={**os.environ, **extra})
    return out is not None and out.returncode == 0


# --- Page Up and Page Down for a wmux pane (Switchboard 1.5.9) -------------------------------------------------------
# On 1.5.8 the phone's wmux tab could not scroll, even with the page keys. Claude Code draws on the terminal's
# full-screen (alternate) screen, which has no history for the phone to scroll; its own transcript scrolls with Page Up
# and Page Down. 1.5.8 typed them through wmux's phone socket, and the laptop's wmux logged none of them. Here the
# laptop types them itself with
# `wmux send-key`, the path checked to scroll a real Claude Code pane, and only when that pane really is on the
# alternate screen (a shell pane gets nothing typed: the phone scrolls its own copy instead).

WMUX_SURFACE = re.compile(r"surf-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
WMUX_SCROLL_KEYS = {"up": "pageup", "down": "pagedown"}
WMUX_BUFFER_S = 3.0   # a swipe types up to ~8 pages a second; the pane's screen is read once per few seconds
# Each step is bounded so the whole answer (lock wait + read + key, under 10 s) comes back before the app stops
# waiting (15 s): a key the app gave up on is never sent a second time over wmux's own connection.
WMUX_LOCK_S, WMUX_CLI_S = 3.0, 3.0
_wmux_buffer: dict[str, tuple[float, str]] = {}
_wmux_key_lock = threading.Lock()   # one key at a time (the page sends one at a time, so in its order)


def _wmux_pane_buffer(surface: str) -> str:
    """"alternate" or "normal" for a live pane (cached for WMUX_BUFFER_S), "gone" when wmux says it has no such
    pane, "busy" when the wmux CLI is missing, slow or answered something else."""
    now = time.monotonic()
    hit = _wmux_buffer.get(surface)
    if hit and now - hit[0] < WMUX_BUFFER_S:
        return hit[1]
    _wmux_buffer.pop(surface, None)
    import mux  # noqa: PLC0415
    import bounded_run  # noqa: PLC0415
    argv, extra = mux.wmux_cli()
    if not argv:
        return "busy"
    how, out = bounded_run.run_status([*argv, "read-screen", "--surface", surface, "--lines", "1"], WMUX_CLI_S,
                                      env={**os.environ, **extra})
    if how != "ok" or out is None:
        return "busy"
    if out.returncode != 0:
        return "gone"
    try:
        buffer = json.loads(out.stdout).get("buffer")
    except (ValueError, AttributeError):
        return "busy"
    if buffer not in ("alternate", "normal"):
        return "busy"
    _wmux_buffer[surface] = (now, buffer)
    return buffer


def _note_wmux_key(record: dict[str, Any]) -> None:
    """One line per phone scroll key in phone-wmux-keys.jsonl: when, which pane, which way, what happened."""
    try:
        path = root() / "phone-wmux-keys.jsonl"
        if path.exists() and path.stat().st_size > 512 * 1024:
            path.replace(path.with_suffix(".jsonl.1"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **record}) + "\n")
    except OSError:
        pass


def wmux_scroll(surface: str, direction: str) -> dict[str, Any]:
    """Page Up ("up") or Page Down ("down") typed into a wmux pane by the laptop, for the phone's wmux tab.

    {"ok": True, "state": "sent"} when the key was typed into a full-screen pane; {"ok": True, "state": "normal"}
    when the pane is a normal screen (nothing typed: the phone scrolls its own copy); otherwise ok False with a
    "refused", "gone" (no such pane) or "failed" (wmux busy or missing, or the key was not taken) state and a
    sentence for the phone. Never retried: a key that may have gone is never sent again."""
    surface = str(surface or "")
    key = WMUX_SCROLL_KEYS.get(str(direction or ""))
    if not WMUX_SURFACE.fullmatch(surface) or not key:
        return {"ok": False, "state": "refused", "text": "That is not a wmux pane and a page key."}
    if not _wmux_key_lock.acquire(timeout=WMUX_LOCK_S):
        _note_wmux_key({"surface": surface, "dir": direction, "state": "failed", "why": "queue"})
        return {"ok": False, "state": "failed", "text": "The laptop is still typing the last keys."}
    try:
        buffer = _wmux_pane_buffer(surface)
        if buffer == "gone":
            _note_wmux_key({"surface": surface, "dir": direction, "state": "gone"})
            return {"ok": False, "state": "gone", "text": "The laptop's wmux has no such pane open."}
        if buffer == "busy":
            _note_wmux_key({"surface": surface, "dir": direction, "state": "failed", "why": "read"})
            return {"ok": False, "state": "failed", "text": "The laptop's wmux did not answer."}
        if buffer != "alternate":
            _note_wmux_key({"surface": surface, "dir": direction, "state": "normal"})
            return {"ok": True, "state": "normal", "text": "A normal screen: the phone scrolls its own copy."}
        sent = _wmux_status(["send-key", key, "--surface", surface], timeout=WMUX_CLI_S)
        _note_wmux_key({"surface": surface, "dir": direction, "state": "sent" if sent else "failed"})
        if not sent:
            _wmux_buffer.pop(surface, None)
            return {"ok": False, "state": "failed", "text": "The laptop's wmux did not take the key."}
        return {"ok": True, "state": "sent", "text": "Page Up" if direction == "up" else "Page Down"}
    finally:
        _wmux_key_lock.release()


_cache: dict[str, tuple[float, Any]] = {}
_cache_lock = threading.Lock()


_build_locks: dict[str, threading.Lock] = {}


def cached(key: str, seconds: float, make):
    """`make` at most once per `seconds`, and one build per key at a time: a thread that finds the entry expired
    while another builds it waits for that build, then takes its result if it is new enough (under
    memory pressure on Dec 10 2026 every held request rebuilt the same wmux and transcript reads at once, and the
    pile-up tripped the stall guard). Nobody gets a value older than the `seconds` they asked for."""
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.time() - seconds:
            return hit[1]
        build = _build_locks.setdefault(key, threading.Lock())
    with build:
        with _cache_lock:
            hit = _cache.get(key)
            if hit and hit[0] > time.time() - seconds:
                return hit[1]
        value = make()
        with _cache_lock:
            _cache[key] = (time.time(), value)
        return value


_last_good: dict[str, tuple[float, Any]] = {}
LAST_GOOD_S = 600   # how long a good wmux read stands in for a failed one


def _keep_good(key: str, value: Any, good: bool) -> Any:
    """The value when the read was good (and remember it), else the last good one from the last LAST_GOOD_S.
    Dec 10 2026 ("CoS is just not loading"): while the inject guard typed a phone message into CoS,
    wmux answered slowly, a 5 s workspace read timed out, and the empty answer was cached for 20 s, again and again:
    no CoS session, so no CoS turns on the phone and the header read "CoS is unknown"."""
    with _cache_lock:
        if good:
            _last_good[key] = (time.time(), value)
            return value
        hit = _last_good.get(key)
    if hit and hit[0] > time.time() - LAST_GOOD_S:
        return hit[1]
    return value


def _read_agent_states() -> dict[str, Any]:
    data = _wmux_json(["agent-state"])
    good = isinstance(data, dict) and isinstance(data.get("states"), list)
    if not good:
        _note_problem("agent-state", "wmux agent-state did not answer; using the last good read")
    return _keep_good("agent-state", data if good else {}, good)


def agent_states() -> dict[str, dict[str, Any]]:
    """wmux agent-state rows keyed by Claude session id."""
    forced = os.environ.get("PHONE_AGENT_STATE_FILE")
    data = inbox.load_json(Path(forced), {}) if forced else cached("agent-state", 2, _read_agent_states)
    rows = (data or {}).get("states") or []
    return {str(r.get("sessionId")): r for r in rows if isinstance(r, dict) and r.get("sessionId")}


_noted: dict[str, float] = {}


def _note_problem(key: str, line: str, every: float = 600) -> None:
    """One log line per problem per 10 minutes (never names a tab or a session)."""
    now = time.time()
    with _cache_lock:
        if _noted.get(key, 0) > now - every:
            return
        _noted[key] = now
    inbox.log(f"phone console: {line}")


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


def cos_target(fresh: bool = False) -> dict[str, str]:
    """{"ref", "session"} of the live CoS tab. `fresh` (for typing) never takes a read older than 20 s: the longer
    idle cache is for showing the chat only, so a message never goes to a tab ref that moved (code review)."""
    if os.environ.get("PHONE_COS_REF") is not None:
        return {"ref": os.environ.get("PHONE_COS_REF", ""), "session": os.environ.get("PHONE_COS_SESSION", "")}

    def read() -> dict[str, str]:
        found = {"ref": "", "session": ""}
        tabs: list[dict[str, Any]] = []
        try:
            import owner_tabs  # noqa: PLC0415
            tabs = owner_tabs.cmux_workspaces()
            if tabs:
                tab = owner_tabs.cos_tab(tabs, owner_tabs.agents_by_workspace(), owner_tabs.configured_agent())
                found = {"ref": str(tab.get("ref") or ""), "session": str(tab.get("thread_id") or "")}
        except Exception:
            tabs = []
        if found["ref"] and found["session"]:
            return _keep_good("cos", found, True)
        if not tabs:
            _note_problem("cos-tabs", "the wmux tab list did not answer; using the last good CoS tab")
        kept = _keep_good("cos", found, False)
        if kept.get("session"):
            return kept
        # Nothing good yet: the CoS session the CoS tab registered (owner_tabs claim-cos), while its transcript is
        # fresh. Enough to show the chat; typing into CoS still needs a tab ref from a good read.
        try:
            import owner_tabs  # noqa: PLC0415
            sid = owner_tabs.registered_cos_session(owner_tabs.read_registration())
        except Exception:
            sid = ""
        return {"ref": found["ref"], "session": found["session"] or sid}
    # The CoS tab rarely moves. While no phone has CoS open (the background watch asks every 50 s), a good read stands
    # for COS_IDLE_S, so the server is not starting the wmux CLI every 20 s around the clock.
    return cached("cos", (20 if fresh or in_demand() else COS_IDLE_S) if _last_good.get("cos") else 3, read)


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
    """CoS's state from wmux; when wmux has no row for the session, from its transcript: written in the last
    STATUS_FRESH_S means working, else idle. "unknown" only when no CoS session is found at all."""
    session = cos_target().get("session", "")
    row = agent_states().get(session) if session else None
    state = str((row or {}).get("state") or "")
    if state not in ("working", "idle", "blocked") and session:
        path = cos_transcript()
        try:
            age = time.time() - path.stat().st_mtime if path else None
        except OSError:
            age = None
        if age is not None:
            state = "working" if age < STATUS_FRESH_S else "idle"
    if not session:
        return {"state": "none", "label": "not found on the laptop"}
    label = {"working": "working", "idle": "idle", "blocked": "waiting on a prompt"}.get(state, "connected")
    return {"state": state or "unknown", "label": label}


STATUS_FRESH_S = 20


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
            "summary": "" if private else inbox.plain(redact_shown(summary, base))[:220],
            "age": _age(row.get("started_at") or row.get("launched_at") or row.get("created_at")),
            "task_status": str(row.get("status") or ""),
            "blocked_reason": "" if private else inbox.plain(redact_shown(str((st or {}).get("blockedReason") or ""), base))[:200],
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
    report = "" if summary.lower() in ("", "started", "queued", "launching") else redact_shown(summary.replace(" ⏎ ", "\n"), base)
    path = transcript_for(session)
    messages = visible_turns(tail_lines(path, 2 * 1024 * 1024), limit=12, base=base, assistant_only=True) if path else []
    return {"ref": ref, "emoji": emoji, "name": name, "report": report, "status": str(row.get("status") or ""),
            "messages": messages}


# --- sending to CoS ------------------------------------------------------------------------------------------------

class _OutboxLock:
    """The outbox's lock across threads and processes (code review). `inbox.py answer` and the Inbox
    echo can queue a message from their own process; without a file lock, their read-modify-write could write back a
    row the server had just deleted, and it could be typed. Held only for a read and a write, never while typing."""

    WAIT_S = 15.0

    def __init__(self) -> None:
        self._thread = threading.Lock()
        self._fh: Any = None

    def __enter__(self) -> "_OutboxLock":
        self._thread.acquire()
        try:
            path = outbox_path().with_name("cos-outbox.lock")
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(path, "a+b")
            deadline = time.monotonic() + self.WAIT_S
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt  # noqa: PLC0415
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl  # noqa: PLC0415
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        fh.close()
                        raise TimeoutError("the phone outbox stayed locked") from None
                    time.sleep(0.02)
            self._fh = fh
        except BaseException:
            self._thread.release()
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        fh, self._fh = self._fh, None
        try:
            if fh is not None:
                if os.name == "nt":
                    import msvcrt  # noqa: PLC0415
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl  # noqa: PLC0415
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            if fh is not None:
                fh.close()
            self._thread.release()


_outbox_lock = _OutboxLock()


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
    try:
        ref = cos_target(fresh=True).get("ref", "")
    except Exception as error:  # noqa: BLE001  nothing was typed yet, so it is safe to try again later
        _note_problem("send-target", f"phone console: finding the CoS tab failed ({type(error).__name__}); held")
        return HELD
    if not ref:
        return HELD
    guard = SCRIPTS / "lib" / "cmux-inject-guard.sh"
    import bounded_run  # noqa: PLC0415  a timeout ends bash, the shim and node, so _typing_lock always frees
    try:
        how, proc = bounded_run.run_status(["bash", "-c", 'source "$1" >/dev/null 2>&1; cig_safe_send "$2" "$3" 4 1',
                                            "_", str(guard), ref, text], 60)
    except Exception as error:  # noqa: BLE001  it may have typed: the transcript decides (prove_outbox)
        inbox.log(f"phone console: typing into CoS failed ({type(error).__name__}); checking the transcript")
        return UNSURE
    if how == "timeout":
        return UNSURE
    if proc is None:
        return HELD   # the guard never started, so nothing was typed
    if proc.returncode == 0:
        return SENT
    if proc.returncode == 3:
        return UNSURE
    return HELD


# The outbox file is read and written under _outbox_lock, held only briefly. Typing into CoS (up to a minute) runs
# under _typing_lock instead, so a phone send never waits behind the flusher: when typing is busy, it queues.
_typing_lock = threading.Lock()
_typing_row: dict[str, str] = {}   # the id of the row being typed into CoS right now, if any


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


# A paired device sends at most this many messages to CoS an hour (security review: a stolen
# phone past its lock could otherwise type into CoS without limit). Inbox echo lines do not count.
SEND_PER_HOUR = 60
_send_times: list[float] = []
CLIENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{6,64}")


def queue_for_cos(text: str, images: list[str] | None = None, echo: bool = False,
                  client_id: str = "") -> dict[str, Any]:
    """Switchboard 1.2: queue the message and answer at once; a background thread types it in.
    The phone used to wait out the whole guarded send (two safety reads 1.3 s apart, typing and its check: about
    5 to 7 s with CoS idle), which read as "it did not go through". The guard itself is unchanged.

    `images` are the server's own "Image from the phone: <path>" lines, added after the owner's
    text is cleaned, each after the " ⏎ " new-line marker."""
    message = clean_message(text)
    extra = [clean_message(line) for line in (images or []) if line]
    if extra:
        message = " ⏎ ".join(([message] if message else []) + extra)
    if not message:
        return {"state": "empty"}
    client_id = client_id if isinstance(client_id, str) and CLIENT_ID_RE.fullmatch(client_id or "") else ""
    with _outbox_lock:
        rows = _outbox()
        if client_id:
            # The same message sent again after a lost reply (a network switch, a server restart): the app keeps its
            # client id, so the second Send answers with the first row and CoS never gets it twice.
            same = next((r for r in rows if r.get("client_id") == client_id and r.get("state") != "deleted"), None)
            if same:
                return {"state": "accepted", "id": same["id"], "dup": True}
        if not echo:
            now_s = time.time()
            _send_times[:] = [t for t in _send_times if now_s - t < 3600]
            if len(_send_times) >= SEND_PER_HOUR:
                return {"state": "limited"}
        # Echo callback lines have their own cap, so a busy CoS never lets them crowd out the owner's own sends.
        if sum(1 for r in rows if r.get("state") == "queued" and bool(r.get("echo")) == echo) >= OUTBOX_MAX:
            return {"state": "full"}
        row = {"id": uuid.uuid4().hex[:12], "text": message, "state": "queued",
               "at": inbox.iso(datetime.now(timezone.utc)), "tries": 0}
        if echo:
            row["echo"] = True   # an [INBOX ANSWER] callback (inbox_echo.py): typed like a message, never shown
        if client_id:
            row["client_id"] = client_id
        rows.append(row)
        _save_outbox(rows)
        if not echo:
            _send_times.append(time.time())   # counted once it is queued: a "full" refusal costs no quota
    inbox.log("phone console: " + ("Inbox answers queued for CoS" if echo else
                                   "message to CoS from a paired device, accepted"))

    _deliver_soon(row["id"])
    return {"state": "accepted", "id": row["id"]}


def _deliver_soon(row_id: str) -> None:
    """Type a just-queued row in a background thread, so the phone's request answers at once."""
    def deliver() -> None:
        # Another thread may be typing and just about to let go: wait for it (bounded) rather than for the
        # 10-second flusher, while this row is still queued.
        for _ in range(240):
            if _typing_lock.locked():
                time.sleep(0.25)
                continue
            flush_outbox()
            if not any(r.get("id") == row_id and r.get("state") == "queued" for r in _outbox()) \
                    or not _typing_lock.locked():
                return
    threading.Thread(target=deliver, name="cos-send", daemon=True).start()


# --- deleting and retrying unsent messages -------------------------------------------------------
# Unsent messages to CoS can be deleted from the phone. A message that never reached CoS can be deleted from the phone; a deleted row becomes a tombstone
# (state "deleted", text cleared) that no path ever types, proves, retries or shows. A delivered message is part of
# the CoS transcript and cannot be deleted. Retry is offered only where it cannot double-send: a message the
# transcript shows missing (unconfirmed) or one that expired in the queue.

DELETABLE = ("queued", "sending", "typed", "checking", "unconfirmed", "expired")
TYPING_MAX_S = 65   # a guarded send is bounded at 60 s (bounded_run), so "sending" younger than this may be typing
RETRYABLE = ("unconfirmed", "expired")
MAYBE_IN_COS = ("sending", "typed", "checking")   # typed into CoS, proof still pending
# Tonight's failed copies (8:05, 8:14 and 9:09 PM PT, Dec 10), cleared once the server runs this code, with no app
# update: every unconfirmed or expired row sent before the owner's ask. Rows after it are left to the owner.
CLEAR_BEFORE = "2026-12-11T06:05:00Z"


def _tombstone(row: dict[str, Any], why: str) -> None:
    row["state"] = "deleted"
    row["deleted_at"] = inbox.iso(datetime.now(timezone.utc))
    row["deleted_why"] = why
    row["text"] = ""   # the owner's words go with it


def _refusal(row: dict[str, Any] | None) -> str:
    """Why this row cannot be deleted now, or "" when it can."""
    if row is None:
        return ""
    if row.get("echo"):
        return "That line is not a message you sent."
    state = str(row.get("state") or "")
    if state == "delivered":
        return "Delivered messages are part of CoS history and can't be deleted."
    if state == "sending" and (_typing_row.get("id") == row.get("id") or time.time() - inbox.parse_time(
            row.get("sending_at") or row.get("at")).timestamp() < TYPING_MAX_S):
        # This process or another one (inbox.py answer) may be typing it: typing is bounded at 60 s.
        return "It is being typed into CoS right now. Try again in a few seconds."
    if state not in DELETABLE and state not in ("deleted", "superseded"):
        return "This message can't be deleted."
    return ""


def delete_outbox(row_id: str) -> dict[str, Any]:
    """Delete one phone message that never reached CoS. Idempotent: an id already deleted or gone answers deleted.
    The transcript is read first, so a message that did land turns delivered and is refused (code review)."""
    prove_outbox(cos_idle=False)
    with _outbox_lock:
        rows = _outbox()
        row = next((r for r in rows if r.get("id") == row_id), None)
        why = _refusal(row)
        if why:
            return {"state": "refused", "text": why}
        if row is None or row.get("state") in ("deleted", "superseded"):
            return {"state": "deleted", "count": 0}
        maybe = row.get("state") in MAYBE_IN_COS
        _tombstone(row, "owner")
        _save_outbox(rows)
    inbox.log("phone console: a message that never reached CoS was deleted from a paired device")
    out: dict[str, Any] = {"state": "deleted", "count": 1}
    if maybe:
        out["text"] = "Deleted from the phone. It was already typed into CoS, so CoS may still have it."
    return out


def clear_unsent(ids: list[str] | None) -> dict[str, Any]:
    """The CoS tab's "Clear unsent messages": delete the messages the app listed in its confirm (code review: never
    more than the count it showed), each one only if it never reached CoS and is not being typed this second."""
    wanted = {str(i) for i in (ids or [])}
    prove_outbox(cos_idle=False)
    with _outbox_lock:
        rows = _outbox()
        hit = [r for r in rows if str(r.get("id")) in wanted and not r.get("echo") and r.get("state") in DELETABLE
               and not _refusal(r)]
        for row in hit:
            _tombstone(row, "owner-clear")
        if hit:
            _save_outbox(rows)
        busy = any(str(r.get("id")) in wanted and r.get("state") == "sending" and _refusal(r) for r in rows)
        landed = sum(1 for r in rows if str(r.get("id")) in wanted and r.get("state") == "delivered")
    if hit:
        inbox.log(f"phone console: {len(hit)} message(s) that never reached CoS cleared from a paired device")
    out: dict[str, Any] = {"state": "deleted", "count": len(hit)}
    notes = []
    if landed:
        notes.append(f"{landed} had reached CoS after all and stayed.")
    if busy:
        notes.append("One is being typed into CoS right now and was left alone.")
    if notes:
        out["text"] = (f"Deleted {len(hit)}. " if hit else "") + " ".join(notes)
    return out


def retry_outbox(row_id: str) -> dict[str, Any]:
    """Send a missing or expired message again: a new queued row with the same text, at the current time, and the
    old row deleted. The transcript is read first, so a copy that landed late counts and nothing is sent twice."""
    prove_outbox(cos_idle=False)   # never retries on its own here; only settles what landed
    with _outbox_lock:
        rows = _outbox()
        row = next((r for r in rows if r.get("id") == row_id), None)
        if row is not None and row.get("state") == "deleted" and row.get("deleted_why") == "retried":
            return {"state": "refused", "text": "It was already sent again."}
        if row is None or row.get("state") == "deleted":
            return {"state": "refused", "text": "That message was deleted."}
        state = str(row.get("state") or "")
        if state == "delivered":
            return {"state": "refused", "text": "CoS has it after all, so it was not sent again."}
        if state not in RETRYABLE or row.get("echo"):
            return {"state": "refused", "text": "It is still on its way. Wait for it to land or fail first."}
        if sum(1 for r in rows if r.get("state") == "queued" and not r.get("echo")) >= OUTBOX_MAX:
            return {"state": "full", "text": "Too many messages are waiting for CoS. Try again shortly."}
        new = {"id": uuid.uuid4().hex[:12], "text": str(row.get("text") or ""), "state": "queued",
               "at": inbox.iso(datetime.now(timezone.utc)), "tries": 0, "retry_of": row_id}
        _tombstone(row, "retried")
        rows.append(new)
        _save_outbox(rows)
    inbox.log("phone console: a missing message to CoS was sent again from a paired device")
    _deliver_soon(new["id"])
    return {"state": "accepted", "id": new["id"]}


def sweep_before(cutoff: str = CLEAR_BEFORE) -> int:
    """Delete unconfirmed and expired rows sent before `cutoff` (the one-time clear of Dec 10's failed copies)."""
    limit = inbox.parse_time(cutoff).timestamp()
    with _outbox_lock:
        rows = _outbox()
        hit = [r for r in rows if r.get("state") in RETRYABLE and not r.get("echo") and r.get("at")
               and 0 < inbox.parse_time(r.get("at")).timestamp() < limit]
        for row in hit:
            _tombstone(row, "cleared-dec-10")
        if hit:
            _save_outbox(rows)
    return len(hit)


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


def _claim(row_id: str) -> bool:
    """queued -> sending, atomically, for the one row about to be typed. False when the row is gone or no longer
    queued (the owner deleted it between _next_queued and here), so a deleted message is never
    typed."""
    with _outbox_lock:
        rows = _outbox()
        row = next((r for r in rows if r.get("id") == row_id), None)
        if row is None or row.get("state") != "queued":
            return False
        row["state"] = "sending"   # each attempt: the stuck-row watchdog and the proof wait count from here
        row["sending_at"] = inbox.iso(datetime.now(timezone.utc))
        _typing_row["id"] = row_id
        _save_outbox(rows)
        return True


def settle_sending() -> int:
    """At server start: a row left "sending" was being typed when the last server stopped, so it may have landed.
    It turns "unconfirmed" and is never typed again (code review: a restart mid-send typed it twice)."""
    with _outbox_lock:
        rows = _outbox()
        hit = [r for r in rows if r.get("state") == "sending"]
        now = inbox.iso(datetime.now(timezone.utc))
        for row in hit:
            row["state"] = "checking"   # prove_outbox reads the transcript: delivered, or retried once when safe
            row["typed_at"] = now       # this attempt's wait starts now, never an earlier attempt's (code review)
        if hit:
            _save_outbox(rows)
    return len(hit)


# --- proof from the CoS transcript -------------------------------------------------------------
# A message once marked Delivered never reached CoS, and two that did reach it were marked "CoS did not confirm". The inject guard's exit code is a
# guess; the CoS transcript is the record. A row is "delivered" only once its text is there: a user turn, or Claude
# Code's queue entry for a message typed during a running turn (queue-operation enqueue, attachment queued_command).

PROOF_WAIT_S = 90          # after typing, how long the text may take to show before it counts as missing
PROOF_SKEW_S = 5           # a transcript line this much older than the row still counts (clock skew only)
RETRY_MAX = 1              # automatic retries of a message missing from the transcript
RETRY_FRESH_S = 30 * 60    # never retry a message older than this on its own: the owner may have moved on
STUCK_SENDING_S = 150      # "sending" with no typing under way this long: a send that died (bounded at 60 s)
MATCH_CHARS = 60
SPILL_MARK = re.compile(r"\s*…\s*\[full message, \d+ characters.*$", re.S)
# Claude Code 2.1.3xx records a long paste in the transcript wrapped as `<pasted_content id="46c5">…</pasted_content
# id="46c5">`. The match below never saw past the tag, so a long phone message read as missing, was queued once
# more, and CoS got it twice.
PASTE_TAG = re.compile(r"</?pasted_content\b[^>]*>")
NOTE_STATES = ("queued", "sending", "typed", "checking", "unconfirmed", "expired")


def _norm(text: str) -> str:
    return " ".join(str(text or "").split())


def _landed_texts(path: Path | None = None) -> list[tuple[float, str, bool]]:
    """(time, normalized text, spilled) for each owner-side line in the CoS transcript tail."""
    path = path or cos_transcript()
    if not path:
        return []
    out = []
    for r in tail_lines(path):
        kind, texts = r.get("type"), []
        if kind == "user" and not r.get("isSidechain") and not r.get("isMeta"):
            content = (r.get("message") or {}).get("content")
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                texts += [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        elif kind == "queue-operation" and r.get("operation") == "enqueue":
            texts.append(str(r.get("content") or ""))
        elif kind == "attachment" and isinstance(r.get("attachment"), dict) \
                and r["attachment"].get("type") == "queued_command":
            texts.append(str(r["attachment"].get("prompt") or ""))
        for text in texts:
            text = PASTE_TAG.sub(" ", text)
            spilled = bool(SPILL_MARK.search(text))
            norm = _norm(SPILL_MARK.sub("", text)) if spilled else _norm(text)
            if norm:
                out.append((inbox.parse_time(r.get("timestamp")).timestamp(), norm, spilled, kind))
    return _one_per_message(out)


QUEUE_FOLLOW_S = 30 * 60   # a queued message's later attachment or user line, counted as the same message


def _one_per_message(lines: list[tuple[float, str, bool, str]]) -> list[tuple[float, str, bool]]:
    """One message typed during a turn writes an enqueue line, then a queued_command attachment (and sometimes a
    user line) with the same text. Each enqueue absorbs the first following line of each other kind with the same
    text, so one landed copy never proves two rows (code review)."""
    keep, absorbed = [], set()
    for i, (ts, text, spilled, kind) in enumerate(lines):
        if i in absorbed:
            continue
        keep.append((ts, text, spilled))
        if kind != "queue-operation":
            continue
        took: set[str] = set()
        for j in range(i + 1, len(lines)):
            tj, xj, _, kj = lines[j]
            if tj - ts > QUEUE_FOLLOW_S:
                break
            if j not in absorbed and kj not in took and kj != "queue-operation" and xj == text:
                absorbed.add(j)
                took.add(kj)
                if len(took) == 2:
                    break
    return keep


def _same_message(row_text: str, landed: str, spilled: bool) -> bool:
    """The typed text against a transcript line: equal, or the same opening when either side is long or the line
    was spilled to a file by wmux (" … [full message, N characters: …]")."""
    mine = _norm(row_text)
    if not mine:
        return False
    if mine == landed:
        return True
    k = min(MATCH_CHARS, len(mine))
    if spilled or len(mine) > MATCH_CHARS:
        return len(landed) >= k and landed[:k] == mine[:k]
    return False


def prove_outbox(path: Path | None = None, cos_idle: bool | None = None) -> dict[str, int]:
    """Settle typed, checking, unconfirmed and stuck rows against the CoS transcript. Each transcript line proves
    at most one row, newest row first, so a resend never also proves the copy it replaced. A row still missing after
    PROOF_WAIT_S goes back to the queue once (RETRY_MAX), only while CoS is idle (a message typed during a turn is
    in Claude Code's queue, which the transcript records at once) and only when no copy of the text landed later.
    The guard then retypes it only into an empty box, so a leftover draft holds it instead of sending it twice."""
    counts = {"delivered": 0, "retry": 0, "missing": 0, "superseded": 0}
    landed = _landed_texts(path)
    now = time.time()
    typing = _typing_lock.locked()

    def ts(value: Any) -> float:
        return inbox.parse_time(value).timestamp()

    def matches(row: dict[str, Any], used: set[int], exact: float | None = None) -> int | None:
        # A line can only be this row's if it was written after the row existed (a few seconds of skew allowed):
        # an earlier identical line belongs to an earlier send (code review: "yes" twice).
        since = ts(row.get("at")) - PROOF_SKEW_S
        return next((i for i, (lt, text, spilled) in enumerate(landed)
                     if i not in used and lt >= since and (exact is None or abs(lt - exact) < 1)
                     and _same_message(str(row.get("text") or ""), text, spilled)), None)

    with _outbox_lock:
        rows = _outbox()
        changed = False
        used: set[int] = set()
        # Rows already proven claim their own line first, so it can never prove another row.
        for row in rows:
            if row.get("state") == "delivered" and row.get("proven_at") and not row.get("echo"):
                hit = matches(row, used, exact=ts(row.get("proven_at")))
                if hit is not None:
                    used.add(hit)
        for row in sorted(rows, key=lambda r: ts(r.get("at")), reverse=True):
            state = row.get("state")
            if state == "sending" and not typing and \
                    now - ts(row.get("sending_at") or row.get("typed_at") or row.get("at")) > STUCK_SENDING_S:
                state = row["state"] = "checking"
                row["typed_at"] = inbox.iso(datetime.now(timezone.utc))
                changed = True
            retrying = state == "queued" and int(row.get("retries", 0)) > 0
            if row.get("echo") or not (retrying or state in ("typed", "checking", "unconfirmed", "delivered")):
                continue
            if state == "delivered" and row.get("proven_at"):
                continue
            hit = matches(row, used)
            if hit is not None:
                used.add(hit)
                row["state"] = "delivered"
                row["proven_at"] = inbox.iso(datetime.fromtimestamp(landed[hit][0], timezone.utc))
                changed = True
                counts["delivered"] += 1
                continue
            if state in ("delivered", "unconfirmed") or retrying:
                continue   # delivered: an older row whose line scrolled out of the tail; queued: the flusher has it
            typed = ts(row.get("typed_at") or row.get("at"))
            if now - typed < PROOF_WAIT_S:
                continue
            fresh = now - ts(row.get("at")) < RETRY_FRESH_S
            if fresh and cos_idle is not False and int(row.get("retries", 0)) < RETRY_MAX:
                if cos_idle is None:
                    continue   # CoS's state unknown: wait for a read that says idle
                row["state"] = "queued"
                row["retries"] = int(row.get("retries", 0)) + 1
                changed = True
                counts["retry"] += 1
            elif not fresh or int(row.get("retries", 0)) >= RETRY_MAX:
                row["state"] = "unconfirmed"
                changed = True
                counts["missing"] += 1
        # A missing row whose same text was sent again later and landed is history, not a warning.
        for row in rows:
            if row.get("state") != "unconfirmed":
                continue
            at = inbox.parse_time(row.get("at")).timestamp()
            if any(o is not row and o.get("state") == "delivered" and inbox.parse_time(o.get("at")).timestamp() > at
                   and _norm(o.get("text")) == _norm(row.get("text")) for o in rows):
                row["state"] = "superseded"
                changed = True
                counts["superseded"] += 1
        if changed:
            _save_outbox(rows)
    if counts["retry"]:
        inbox.log(f"phone console: {counts['retry']} message(s) missing from CoS after typing, queued once more")
    if counts["missing"]:
        inbox.log(f"phone console: {counts['missing']} message(s) not in the CoS transcript; the app says so")
    return counts


def _mark(row_id: str, outcome: str) -> None:
    """After one typing attempt. The guard's word is never the proof (Dec 10 2026: a message marked
    Delivered never reached CoS, and two that did were marked unconfirmed): SENT is "typed" and UNSURE is "checking"
    until prove_outbox finds the text in the CoS transcript."""
    with _outbox_lock:
        rows = _outbox()
        now = inbox.iso(datetime.now(timezone.utc))
        for row in rows:
            if row.get("id") == row_id and row.get("state") != "deleted":
                row["tries"] = int(row.get("tries", 0)) + 1
                if outcome != HELD:   # it left the queue: a later requeue starts with no old reason (code review)
                    for key in HELD_FIELDS:
                        row.pop(key, None)
                if outcome == SENT:
                    row["state"] = "typed"
                    row["typed_at"] = now
                elif outcome == UNSURE:
                    row["state"] = "checking"
                    row["typed_at"] = now
                else:
                    row["state"] = "queued"   # held: nothing was typed, so it waits for the next try
        _save_outbox(rows)


def flush_outbox() -> int:
    """Deliver queued messages in order; stop at the first one the guard holds or cannot confirm. Returns how many
    landed. When another thread is already typing, returns 0 at once (that thread delivers in order)."""
    if not _typing_lock.acquire(blocking=False):
        return 0
    try:
        landed, held_id = flush_locked()
    finally:
        _typing_lock.release()
    if landed:
        inbox.log(f"phone console: {landed} queued message(s) reached CoS")
    if held_id:
        try:
            _note_held(held_id)
        except Exception as error:  # noqa: BLE001  the message still waits and retries; only the reason is missing
            _note_problem("held-why", f"phone console: reading why a message waits failed ({type(error).__name__})")
    return landed


def flush_locked() -> tuple[int, str]:
    """flush_outbox's loop, for a caller that already holds _typing_lock. Returns (landed, id of a held row)."""
    landed = 0
    held_id = ""
    while True:
        row = _next_queued()
        if row is None:
            break
        if int(row.get("retries", 0)) > 0:
            # A retry: the first copy may have landed since (a draft left in the box, submitted by hand).
            prove_outbox(cos_idle=False)
            if next((r.get("state") for r in _outbox() if r.get("id") == row.get("id")), "") != "queued":
                continue
        started = time.monotonic()
        if not _claim(str(row.get("id"))):   # a restart from here leaves it "checking", never retyped blind
            continue   # deleted (or taken) since _next_queued read it: never typed
        try:
            outcome = _type_into_cos(str(row.get("text") or ""))
        except Exception as error:  # noqa: BLE001  an error here left the row "sending" for
            # 20 minutes, shown as Delivered, while later messages went ahead of it. The transcript decides.
            inbox.log(f"phone console: a send failed mid-way ({type(error).__name__}); checking the transcript")
            outcome = UNSURE
        finally:
            _typing_row.pop("id", None)
        _mark(str(row.get("id")), outcome)
        inbox.log(f"phone console: guard {outcome} in {int((time.monotonic() - started) * 1000)} ms")
        if outcome != SENT:
            if outcome == HELD:
                held_id = str(row.get("id"))
            break
        landed += 1
    return landed, held_id


# --- why a message waits ----------------------------------------------------------------------------------------------
# A phone message once waited nine minutes while the phone said "CoS is busy": CoS was idle, but the CoS box on the
# laptop held unsent text, so the guard (rightly) never typed over it. Now each held try records why (busy, a draft in the
# box, a prompt, an unreadable box). A draft that stays unchanged for DRAFT_ALERT_S pushes one alert to the phone, the
# CoS header says so, and the turn carries the reason for apps that show it. A draft that keeps changing is someone
# typing there, so it never pushes. The guard is unchanged: nothing ever types over or clears the box.

HELD_CHECK_S = 30       # at most one extra screen read per waiting message this often
DRAFT_ALERT_S = 180     # an unchanged draft holding a phone message this long pushes once
HELD_NOTE = {"busy": "Waiting, CoS is busy",
             "draft": "Waiting: unsent text is in the CoS box on the laptop",
             "dialog": "Waiting: CoS has a dialog open. Answer it in the CoS tab",
             "unreadable": "Waiting: the laptop can't read the CoS box"}
DRAFT_STATUS = "unsent text in its box on the laptop"
# One plain line.
DRAFT_ACTIVITY = "Waiting: unsent text is in the CoS box on the laptop. Yours goes in after it."

# One screen read, classified the way the guard does. A draft is reported only as a checksum, so an unchanged draft
# can be told from typing; its text is never printed, stored or logged.
_HELD_SCRIPT = r'''source "$1" >/dev/null 2>&1 || { echo unknown; exit 0; }
s="$(CIG_READ_LINES=200 cig_read "$2")"
[[ -n "$s" ]] || { echo unreadable; exit 0; }
printf '%s\n' "$s" | awk 'NF { nb++; l = tolower($0); if (l ~ /enter to (confirm|select|continue)|esc to (cancel|go back|close)/) f = nb
  if ($0 ~ /^[[:space:]]*──────────/) r = nb } END { exit !(f && nb - f < 3 && r < f) }' && { echo dialog; exit 0; }
printf '%s\n' "$s" | screen_is_busy && { echo busy; exit 0; }
case "$(printf '%s\n' "$s" | cig_composer_state)" in
  claude-text)
    d="$(printf '%s\n' "$s" | cig_claude_draft)"
    if cig_own_paste "$2" "$d"; then echo own-paste
    else echo "draft $(printf '%s' "$d" | cksum | cut -d' ' -f1)"; fi ;;
  amp-text) echo draft ;;
  amp-empty|claude-empty) echo empty ;;
  *) echo unknown ;;
esac'''


def _held_reason() -> tuple[str, str]:
    """(why, draft checksum) for a message the guard just held: busy | draft | dialog | unreadable."""
    if os.environ.get("PHONE_SEND_DRY") == "1" or os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        why, _, sig = (os.environ.get("PHONE_HELD_WHY") or "busy").partition(":")
        return why, sig
    try:
        if cos_status().get("state") == "blocked":
            return "dialog", ""
    except Exception:  # noqa: BLE001  the screen read below still answers
        pass
    try:
        ref = cos_target().get("ref", "")
    except Exception:  # noqa: BLE001
        ref = ""
    if not ref:
        return "unreadable", ""
    import bounded_run  # noqa: PLC0415
    how, proc = bounded_run.run_status(["bash", "-c", _HELD_SCRIPT, "_", str(SCRIPTS / "lib" / "cmux-inject-guard.sh"),
                                        ref], 30)
    if how != "ok" or proc is None:
        return "unreadable", ""
    word, _, sig = (proc.stdout or "").strip().partition(" ")
    if word == "dialog":   # a Claude Code dialog at the bottom of the pane: put it on the phone now
        try:
            import cos_dialog  # noqa: PLC0415
            threading.Thread(target=cos_dialog.check, name="cos-dialog-now", daemon=True).start()
        except Exception:  # noqa: BLE001
            pass
        return "dialog", ""
    if word == "draft":
        return "draft", sig.strip()
    if word in ("unreadable", "unknown"):
        return "unreadable", ""
    return "busy", ""   # busy, the guard's own paste (it submits that itself) or a box that just emptied


def _push_draft(waiting: int) -> str:
    """One phone alert: a message is waiting behind unsent text in the CoS box. Returns app_push's result."""
    try:
        import app_push  # noqa: PLC0415
        return str(app_push.add("cos-draft", held=waiting).get("result") or "")
    except Exception as error:  # noqa: BLE001
        return "error:" + type(error).__name__


# The box's state between checks lives only in memory: the draft checksum would let a short draft ("ok", "yes") be
# guessed back, so it never goes into the outbox file (code review). A server restart just starts the clock again.
_box: dict[str, Any] = {"checked": 0.0, "sig": "", "since": 0.0, "why": ""}
HELD_FIELDS = ("held_why", "held_since", "draft_alerted_at")


def _note_held(row_id: str = "") -> None:
    """After a held try: record why on every queued row (an Inbox echo line can be the one ahead of a phone message,
    code review), and push once when the same draft has held the oldest phone message for DRAFT_ALERT_S."""
    now = time.time()
    if not any(r.get("state") == "queued" for r in _outbox()):
        return
    if now - float(_box.get("checked") or 0) < HELD_CHECK_S:
        # No new screen read yet: a message queued since the last one takes the reason that read found.
        why = str(_box.get("why") or "")
        if why:
            with _outbox_lock:
                rows = _outbox()
                fresh = [r for r in rows if r.get("state") == "queued" and not r.get("held_why")]
                for row in fresh:
                    row["held_why"], row["held_since"] = why, inbox.iso(datetime.now(timezone.utc))
                if fresh:
                    _save_outbox(rows)
        return
    _box["checked"] = now
    why, sig = _held_reason()
    _box["why"] = why
    if why == "draft" and sig:
        if sig != _box.get("sig"):
            _box["sig"], _box["since"] = sig, now
    else:
        _box["sig"], _box["since"] = "", 0.0
    # An empty checksum (an Amp box) cannot tell typing from a left draft, so it never pushes.
    stale = bool(_box["sig"]) and now - float(_box["since"]) >= DRAFT_ALERT_S
    alert_id, waiting = "", 0
    with _outbox_lock:
        rows = _outbox()
        stamp = inbox.iso(datetime.now(timezone.utc))
        queued = [r for r in rows if r.get("state") == "queued"]
        for row in queued:
            if row.get("held_why") != why:
                row["held_why"], row["held_since"] = why, stamp
        first = next((r for r in queued if not r.get("echo")), None)
        if why == "draft" and stale and first is not None and not first.get("draft_alerted_at"):
            first["draft_alerted_at"] = stamp   # claimed under the lock: a second thread never pushes it again
            alert_id = str(first.get("id"))
        waiting = sum(1 for r in queued if not r.get("echo"))
        _save_outbox(rows)
    if not alert_id:
        return
    result = _push_draft(waiting)
    inbox.log(f"phone console: a phone message has waited {DRAFT_ALERT_S // 60} min behind unsent text in the CoS "
              f"box; alert {result}")
    if not result.startswith("error"):
        return
    with _outbox_lock:   # the push failed: release the claim, so the next check tries again
        rows = _outbox()
        for r in rows:
            if r.get("id") == alert_id:
                r.pop("draft_alerted_at", None)
        _save_outbox(rows)


def held_draft() -> bool:
    """Whether the oldest waiting phone message is held by unsent text in the CoS box."""
    first = next((r for r in _outbox() if r.get("state") == "queued" and not r.get("echo")), None)
    return bool(first and first.get("held_why") == "draft")


LEGACY_STATE = {"sending": "queued", "checking": "queued", "typed": "delivered"}   # what apps before 1.5.3 know


def outbox_view(timeline: bool = False) -> list[dict[str, Any]]:
    """Recent phone messages and their state, for the app (text included: it is the owner's own).

    `timeline` (Switchboard 1.5.3): every state as it is (queued, sending, typed, checking, delivered, unconfirmed,
    expired). Older apps get the states they know, and never a missing or expired row: those go into the turns at
    their own time instead (outbox_turns), because those apps draw outbox rows below every turn, which pinned three
    old messages under the CoS replies that came after them."""
    cutoff = datetime.now(timezone.utc).timestamp() - 24 * 3600
    out = []
    for r in _outbox():
        if inbox.parse_time(r.get("at")).timestamp() <= cutoff or r.get("echo") \
                or r.get("state") in ("superseded", "deleted"):
            continue
        state = str(r.get("state") or "")
        if not timeline:
            if state in ("unconfirmed", "expired"):
                continue
            state = LEGACY_STATE.get(state, state)
        text, images = phone_uploads.split_images(str(r.get("text") or ""))
        item = {"id": r.get("id"), "state": state, "text": redact(text), "at": r.get("at"), "images": images}
        if r.get("state") == "queued" and r.get("held_why") in HELD_NOTE:
            item["why"], item["note"] = r["held_why"], HELD_NOTE[r["held_why"]]   # apps from 1.5.7 show the note
        out.append(item)
    return out[-20:]


LEGACY_NOTE = {"unconfirmed": "Not in CoS. Send it again if you still need it.",
               "expired": "Not delivered: CoS stayed busy."}


def outbox_turns(turns: list[dict[str, Any]], timeline: bool) -> list[dict[str, Any]]:
    """The owner's phone messages that CoS has not shown yet, as the owner's own turns at the time they sent them ("Sort chat by time"). 1.5.3 gets every waiting state with a `pending` word for its note; older apps get only the
    missing and expired ones, with the note in the text. A delivered message is CoS's own user turn already."""
    states = NOTE_STATES if timeline else ("unconfirmed", "expired")
    first = inbox.parse_time(turns[0]["at"]) if turns else None
    cutoff = datetime.now(timezone.utc).timestamp() - 24 * 3600
    extra = []
    for r in _outbox():
        state = str(r.get("state") or "")
        if r.get("echo") or state not in states:
            continue
        at = inbox.parse_time(r.get("at"))
        if at.timestamp() <= cutoff or (first is not None and at < first and state not in ("queued", "sending",
                                                                                              "typed", "checking")):
            continue
        text, images = phone_uploads.split_images(str(r.get("text") or ""))
        turn = {"id": "ob-" + str(r.get("id")), "role": "user", "text": redact(text), "at": str(r.get("at") or "")}
        if images:
            turn["images"] = images
        if timeline:
            turn["pending"] = state
            turn["outbox_id"] = str(r.get("id"))
            why = r.get("held_why") if state == "queued" else None
            if why in HELD_NOTE:
                turn["pending_why"], turn["pending_note"] = why, HELD_NOTE[why]
        else:
            turn["text"] = (turn["text"] + "\n\n*" + LEGACY_NOTE[state] + "*").strip()
        extra.append(turn)
        if timeline and turn.get("pending_why") == "draft":
            # A laptop line under the message (apps that show activity lines), so "Waiting, CoS is busy" under the
            # bubble is never the only word on it.
            extra.append({"id": "ob-held-" + str(r.get("id")), "role": "activity", "text": DRAFT_ACTIVITY,
                          "at": turn["at"]})
    if not extra:
        return turns
    return sorted(turns + extra, key=lambda t: inbox.parse_time(t.get("at")).timestamp())


_flusher: dict[str, Any] = {}


def cos_is_idle() -> bool | None:
    """True or False from the CoS watch's status when fresh, else one wmux read; None when unknown."""
    with _watch_cond:
        status = _watch.get("status") if _watch.get("at", 0) > time.time() - WATCH_FRESH_S else None
    if status is None:
        try:
            status = cos_status()
        except Exception:  # noqa: BLE001
            return None
    state = str((status or {}).get("state") or "")
    if (status or {}).get("typing") == "1" or state in ("working", "blocked"):
        return False
    return True if state == "idle" else None


def start_flusher() -> None:
    if _flusher.get("thread"):
        return
    try:
        if settle_sending():
            inbox.log("phone console: a message being typed when the server stopped is checked against the "
                      "CoS transcript")
    except Exception:  # noqa: BLE001  the flusher still starts
        pass
    try:
        cleared = sweep_before()
        if cleared:
            inbox.log(f"phone console: {cleared} failed message(s) from Dec 10 cleared from the CoS chat")
    except Exception:  # noqa: BLE001  the flusher still starts
        pass

    def loop() -> None:
        while True:
            time.sleep(OUTBOX_RETRY_S)
            try:
                rows = _outbox()
                if any(r.get("state") in ("typed", "checking", "sending", "unconfirmed") for r in rows):
                    prove_outbox(cos_idle=cos_is_idle())
                    rows = _outbox()
                if any(r.get("state") == "queued" for r in rows):
                    flush_outbox()
            except Exception as error:  # noqa: BLE001  the loop never dies
                _note_problem("flusher", f"phone console: outbox pass failed ({type(error).__name__})")
    thread = threading.Thread(target=loop, name="cos-outbox", daemon=True)
    thread.start()
    _flusher["thread"] = thread


_turns_cache: dict[str, Any] = {}
_path_turns: dict[str, tuple[Any, list[dict[str, Any]]]] = {}
_path_turns_lock = threading.Lock()


def turns_for(path: Path | None, base: Path | None = None) -> list[dict[str, Any]]:
    """A session's chat turns (with activity lines), re-read and re-redacted only when its transcript changed."""
    if not path or not path.is_file():
        return []
    st = path.stat()
    sig = (st.st_size, st.st_mtime, str(base or ""))
    with _path_turns_lock:
        hit = _path_turns.get(str(path))
        if hit and hit[0] == sig:
            return hit[1]
    turns = visible_turns(tail_lines(path), limit=HISTORY_MAX, base=base)
    with _path_turns_lock:
        _path_turns[str(path)] = (sig, turns)
        while len(_path_turns) > 12:
            _path_turns.pop(next(iter(_path_turns)))
    return turns


def cos_turns(base: Path | None = None) -> list[dict[str, Any]]:
    """The CoS chat turns, re-read and re-redacted only when the transcript changed."""
    path = cos_transcript()
    if not path or not path.is_file():
        return []
    st = path.stat()
    sig = (str(path), st.st_size, st.st_mtime)
    if _turns_cache.get("sig") == sig:
        return _turns_cache["turns"]
    turns = [t for t in turns_for(path, base) if not INBOX_ECHO_LEAD.match(t.get("text") or "")]
    _turns_cache.update(sig=sig, turns=turns)
    return turns


INBOX_ECHO_LEAD = re.compile(r"^\s*\[INBOX ANSWER\]")


def page_of(turns: list[dict[str, Any]], n: int, activity: bool, before: str = "") -> tuple[list[dict[str, Any]], bool]:
    """The last n turns (before the turn `before`, when given), activity lines only for apps that show them."""
    shown_turns = turns if activity else [t for t in turns if t.get("role") != "activity"]
    if before:
        idx = next((i for i, t in enumerate(shown_turns) if t.get("id") == before), None)
        shown_turns = shown_turns[:idx] if idx is not None else []
    n = max(1, min(n, HISTORY_MAX))
    return shown_turns[-n:], len(shown_turns) > n


_watch: dict[str, Any] = {}
_watch_cond = threading.Condition()
# The watch runs only while a device has a CoS view open (Dec 10 2026, "Looks like switchboard still
# can't reach"): it used to start `wmux agent-state` (node) every 2 s and the tab list every 20 s around the clock,
# about 2,000 program starts an hour with nobody looking. That kept memory tight, Windows paged the server out, and
# the first request after a quiet spell took 23 s. A CoS request marks demand; DEMAND_S after the last one the
# thread stops reading wmux and the transcript until the next.
DEMAND_S = 90
COS_IDLE_S = 300
_demand = {"at": 0.0}
_watch_wake = threading.Event()


def note_demand() -> None:
    """A device opened or polled a CoS view: keep the watch running, and wake it at once if it was resting."""
    was = in_demand()
    _demand["at"] = time.time()
    if not was:
        _watch_wake.set()


def in_demand() -> bool:
    return time.time() - _demand["at"] < DEMAND_S
WATCH_EVERY_S = 0.25
WATCH_FRESH_S = 30
STATUS_EVERY_S = 2.0


def _cos_parts(base: Path | None = None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    turns, status = cos_turns(base), cos_status()
    # The same "thinking…/responding…" status the watch builds, so the version does not flip when it takes over.
    return turns, (_writing(status) if base is None else status)


TURN_OPEN_S = 600


def _writing(status: dict[str, str], path: Path | None = None) -> dict[str, str]:
    """What the agent is doing inside an open turn, for a typing-style bubble and the header. Read from the transcript's last entry:
    after the owner's message, a tool call or a tool result, "thinking…"; after a text reply while the turn is still
    open, "responding…". A message newer than the last reply also counts as an open turn when wmux is slow to say
    so (within TURN_OPEN_S). Claude Code writes each text block only once it is complete, so the words of a reply
    show when it lands; this is what fills the gap."""
    path = path or cos_transcript()
    rows = tail_lines(path) if path else []
    last = next((r for r in reversed(rows) if r.get("type") in ("user", "assistant") and not r.get("isSidechain")
                 and not r.get("isMeta")), None)
    if not last:
        return status
    content = (last.get("message") or {}).get("content")
    blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
    tail = blocks[-1] if blocks and isinstance(blocks[-1], dict) else {}
    if status.get("state") != "working":
        if last.get("type") == "user" and tail.get("type") != "tool_result":
            age = (datetime.now(timezone.utc) - inbox.parse_time(last.get("timestamp"))).total_seconds()
            if 0 <= age < TURN_OPEN_S and status.get("state") in ("idle", "", "unknown", None):
                return {**status, "state": "working", "label": "thinking…", "activity": "thinking", "typing": "1"}
        return status
    activity = "responding" if last.get("type") == "assistant" and tail.get("type") == "text" else "thinking"
    return {**status, "label": f"{activity}…", "activity": activity, "typing": "1"}


WATCH_WAKE_WAIT_S = 3.0
_watch_stop = threading.Event()   # tests only: ends the watch thread


def start_cos_watch() -> None:
    """Keep the CoS turns and status built in the background ("CoS is taking too long to load", then
    "CoS is still updated very slowly compared to Wmux"). Every WATCH_EVERY_S the thread stats the transcript and
    reads only new bytes; the wmux reads (tab list, agent state) run every STATUS_EVERY_S. A change wakes every held
    phone request at once through _watch_cond, so a CoS reply reaches the phone within the network's round trip of
    reaching the transcript. A request finds no build younger than WATCH_FRESH_S only when this thread is stuck, and
    then builds inline as before."""
    if _watch.get("thread"):
        return

    def loop() -> None:
        status: dict[str, str] = {}
        status_at = 0.0
        last_sig: Any = None
        while not _watch_stop.is_set():
            if not in_demand():
                _watch_wake.wait(1.0)   # resting: no wmux, no transcript reads until a device asks for CoS
                _watch_wake.clear()
                continue
            started = time.time()
            try:
                path = cos_transcript()
                try:
                    st = path.stat() if path else None
                    sig = (str(path), st.st_size, st.st_mtime) if st else None
                except OSError:
                    sig = None
                if started - status_at >= STATUS_EVERY_S or sig != last_sig:
                    status = _writing(cos_status())
                    status_at = started
                turns = cos_turns()
                key = (turns[-1]["id"] if turns else "", len(turns), json.dumps(status, sort_keys=True))
                with _watch_cond:
                    changed = key != _watch.get("key")
                    was_fresh = _watch.get("at", 0) > started - WATCH_FRESH_S
                    _watch.update(turns=turns, status=status, at=time.time(), took=time.time() - started)
                    if changed:
                        _watch["key"] = key
                        _watch["seq"] = int(_watch.get("seq", 0)) + 1
                    if changed or not was_fresh:   # also the first build after resting: a request may be waiting on it
                        _watch_cond.notify_all()
                last_sig = sig
            except Exception as error:  # noqa: BLE001  the thread never dies; the request path still works
                _note_problem("watch", f"CoS feed build failed ({type(error).__name__})")
            time.sleep(WATCH_EVERY_S)
    thread = threading.Thread(target=loop, name="cos-watch", daemon=True)
    thread.start()
    _watch["thread"] = thread


def wait_cos_change(seq: int, timeout: float) -> int:
    """Block until the watch builds something new after `seq` (or `timeout` seconds); returns the current seq."""
    with _watch_cond:
        if int(_watch.get("seq", 0)) == seq:
            _watch_cond.wait(timeout)
        return int(_watch.get("seq", 0))


def watch_seq() -> int:
    with _watch_cond:
        return int(_watch.get("seq", 0))


def wake_cos_watch() -> None:
    """The outbox changed (a delete, retry or clear): wake every held CoS request so each device redraws at once."""
    with _watch_cond:
        _watch["seq"] = int(_watch.get("seq", 0)) + 1
        _watch_cond.notify_all()


_lag: list[int] = []
_lag_seen: set[str] = set()


def note_delivery(view: dict[str, Any], waiting_since: float = 0.0) -> None:
    """Log how long the newest CoS turn took from the transcript to a device (once per turn): the live-stream number
    (target under 2 s). Only reply turns count; the time is the turn's own transcript timestamp."""
    turns = view.get("turns") or []
    last = next((t for t in reversed(turns) if t.get("role") == "assistant"), None)
    if not last or last["id"] in _lag_seen:
        return
    written = inbox.parse_time(last.get("at"))
    if written.year < 2000 or written.timestamp() < waiting_since:
        return   # the device was not waiting when CoS wrote it (the tab opened later): not a stream timing
    ms = int((datetime.now(timezone.utc) - written).total_seconds() * 1000)
    _lag_seen.add(last["id"])
    if 0 <= ms < 120_000:
        _lag.append(ms)
        del _lag[:-50]
        inbox.log(f"phone console: a CoS reply reached a device {ms} ms after CoS wrote it")


def cos_view(base: Path | None = None, n: int = TURNS_MAX, activity: bool = False,
             timeline: bool = False) -> dict[str, Any]:
    """The CoS chat. `timeline` (Switchboard 1.5.3) puts the owner's unshown phone messages among the turns at their
    own times with their state, instead of leaving the app to draw them below everything."""
    if any(r.get("state") in ("typed", "checking") for r in _outbox()):
        try:
            prove_outbox(cos_idle=None)   # a landed message shows once, with no pending copy beside it
        except Exception as error:  # noqa: BLE001  the chat still shows
            _note_problem("prove", f"phone console: transcript proof failed ({type(error).__name__})")
    with _watch_cond:
        snap = dict(_watch) if base is None and _watch.get("at", 0) > time.time() - WATCH_FRESH_S else {}
        if not snap and base is None and in_demand() and _watch.get("thread"):
            # The watch was resting and the request woke it: wait briefly for its build rather than starting the
            # same wmux reads twice (code review).
            deadline = time.time() + WATCH_WAKE_WAIT_S
            while not snap and time.time() < deadline:
                _watch_cond.wait(max(0.05, deadline - time.time()))
                if _watch.get("at", 0) > time.time() - WATCH_FRESH_S:
                    snap = dict(_watch)
    if snap:
        turns, status = snap["turns"], snap["status"]
    else:
        turns, status = _cos_parts(base)
    if status.get("state") not in ("working", "blocked") and held_draft():
        # The header reads "CoS · Unsent text in its box on the laptop" (every app shows a label for an unknown state).
        status = {**status, "state": "draft", "label": DRAFT_STATUS}
    turns = outbox_turns(merge_echo(turns, activity), timeline)
    turns, has_older = page_of(turns, n, activity)
    outbox = outbox_view(timeline)
    digest = hashlib.sha1(json.dumps([turns[-1]["id"] if turns else "", len(turns), status, outbox],
                                     sort_keys=True).encode()).hexdigest()[:16]
    out = {"version": digest, "status": status, "turns": turns, "outbox": outbox, "has_older": has_older}
    try:
        import cos_dialog  # noqa: PLC0415  a dialog in the CoS pane, its options as buttons
        dialog = cos_dialog.current()
        if dialog:
            out["dialog"] = dialog
            out["version"] = hashlib.sha1((digest + dialog["id"] + str(dialog["cursor"])).encode()).hexdigest()[:16]
    except Exception:  # noqa: BLE001  the chat still shows
        pass
    return out


def cos_older(before: str, n: int = PAGE, activity: bool = True, timeline: bool = False) -> dict[str, Any]:
    turns, has_older = page_of(outbox_turns(merge_echo(cos_turns(), activity), timeline), n, activity, before)
    return {"turns": turns, "has_older": has_older}


def merge_echo(turns: list[dict[str, Any]], activity: bool) -> list[dict[str, Any]]:
    """The owner's Inbox sends as the owner's own turns at their times ("Show the sends from Inbox in the main
    CoS thread"): role "inbox" for apps that label them, "user" before 1.4."""
    try:
        import inbox_echo  # noqa: PLC0415
        echoes = inbox_echo.timeline()
    except Exception:  # noqa: BLE001  the chat shows without them
        return turns
    if not echoes:
        return turns
    first = inbox.parse_time(turns[0]["at"]) if turns else None
    extra = []
    for e in echoes:
        at = inbox.parse_time(e.get("at"))
        if first is not None and at < first:
            continue
        extra.append({"id": "inbox-" + str(e.get("id")), "role": "inbox" if activity else "user",
                      "text": redact(str(e.get("text") or "")), "at": str(e.get("at") or ""),
                      **({"images": e["images"]} if e.get("images") else {})})
    if not extra:
        return turns
    return sorted(turns + extra, key=lambda t: inbox.parse_time(t.get("at")))


# --- a worker's session as a chat ("I need the CoS and workers tab to replicate the outputs from
# Wmux") -----------------------------------------------------------------------------------------------------------

def session_target(ref: str, base: Path | None = None) -> dict[str, Any] | None:
    """{ref, session, task_id, title, private, status} for a wmux tab, or None when no such tab."""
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
    private = names_private(f"{slug} {name}", base)
    task_id = "" if is_cos else str(row.get("id") or "")
    return {"ref": ref, "session": session, "task_id": task_id if re.fullmatch(r"rt-[0-9a-f]{12}", task_id) else "",
            "title": "Private workstream" if private else f"{emoji} {name}".strip(), "private": private,
            "status": str(row.get("status") or ""), "is_cos": is_cos, "workstream_name": name}


def session_view(ref: str, n: int = PAGE, activity: bool = True, before: str = "") -> dict[str, Any] | None:
    target = session_target(ref)
    if target is None:
        return None
    if target["private"]:
        return {"version": "private", "status": {"state": "", "label": ""}, "turns": [], "has_older": False,
                "title": target["title"], "can_send": False}
    path = transcript_for(target["session"])
    turns, has_older = page_of(turns_for(path), n, activity, before)
    st = agent_states().get(target["session"]) if target["session"] else None
    state = str((st or {}).get("state") or "")
    label = {"working": "working", "idle": "idle", "blocked": "waiting on you"}.get(state, "")
    status = _writing({"state": state, "label": label}, path) if state == "working" and path else {"state": state, "label": label}
    digest = hashlib.sha1(json.dumps([turns[-1]["id"] if turns else "", len(turns), status],
                                     sort_keys=True).encode()).hexdigest()[:16]
    return {"version": digest, "status": status, "turns": turns, "has_older": has_older, "title": target["title"],
            "can_send": bool(target["task_id"])}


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


NOTE_URL = re.compile(r"^https?://(?:127\.0\.0\.1|(?:obsidian\.)?localhost)(?::\d+)?/(n|v|c)/([0-9a-f]{6,40})/?$", re.I)
OPEN_URL = re.compile(r"^https?://(?:127\.0\.0\.1|(?:obsidian\.)?localhost)(?::\d+)?/(?:open|view)\?(.*)$", re.I)
ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|/)")


def _unc(text: str) -> bool:
    """A network path (\\\\server\\share, //server/share, \\\\?\\...): touching it would make the laptop connect out
    and offer its Windows sign-in, so it is refused before any filesystem call."""
    return str(text).replace("\\", "/").startswith("//")


# --- full-message files ----------------------------------------------------------------------------------------------
#
# Every link CoS shows opens on the phone. A long report or steer
# reaches CoS as " … [full message, N characters: C:\Users\…\.switchboard\messages\wmux-<n>.md: read that file …]". The
# rest of ~/.switchboard stays hard-denied (keys live there); only a plain message file in its messages folder opens, as a
# note, and only once a CoS reply or a report in the CoS chat names it (every send over 300 characters spills there,
# steers and briefs too, and the names are guessable timestamps), after the same identifier and key scan every note
# gets.

MESSAGE_FILE = re.compile(r"[A-Za-z][A-Za-z0-9]{0,15}-[0-9]{6,20}\.md", re.ASCII)


def messages_dir() -> Path:
    """The folder wmux spills long sends into: the writer's setting (cmux-shim.py spill_dir) when set."""
    spill = os.environ.get("SWITCHBOARD_WMUX_SPILL_DIR")
    if spill:
        return Path(spill)
    return Path(os.environ.get("SWITCHBOARD_STATE_HOME") or Path.home() / ".switchboard") / "messages"


def _message_target(plain: Path) -> Target | None:
    """A full-message file named exactly <sender>-<digits>.md directly in the messages folder, else None."""
    if not MESSAGE_FILE.fullmatch(plain.name):
        return None
    folder = messages_dir()
    if os.path.normcase(os.path.abspath(str(plain.parent))) != os.path.normcase(os.path.abspath(str(folder))):
        return None
    return Target(folder, plain.name, "note")


def is_message_target(target: Target) -> bool:
    try:
        return (os.path.normcase(os.path.abspath(str(target.checkout))) ==
                os.path.normcase(os.path.abspath(str(messages_dir()))))
    except (OSError, ValueError):
        return False


def _message_refusal(target: Target) -> str:
    """Why a full-message file may not open: a name or kind other than <sender>-<digits>.md, no CoS reply or report
    naming it, a link, too big, or a key or private identifier in it."""
    if "/" in target.rel or not MESSAGE_FILE.fullmatch(target.rel) or target.kind != "note":
        return "path"
    if not named_in_reports(f"{messages_dir().name}/{target.rel}"):
        return "message file no report names"
    path = target.path
    try:
        if path.is_symlink():
            return "link"
        real = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return "missing"
    if not real.is_file() or not _under(real, messages_dir().resolve()):
        return "outside the vault"
    if real.name.lower() != target.rel.lower():
        return "link"
    if real.stat().st_size > FILE_MAX:
        return "too large"
    if holds_private_file(real):
        return "holds a private identifier or key"
    return ""


def _from_absolute(raw: str) -> Target | None:
    if _unc(raw) or "\x00" in raw:
        return None
    message = _message_target(Path(os.path.abspath(raw)))
    if message is not None:
        return message
    base = root().resolve()
    plain = Path(os.path.abspath(raw))
    artifacts = phone_files.artifact_roots()
    roots = [base, *live_checkouts(), worktrees_dir(), *artifacts]
    if not any(_under(plain, r) for r in roots):
        return None   # checked on the plain path first: nothing outside the vault is ever opened
    try:
        path = plain.resolve()
    except (OSError, ValueError):
        return None
    if _under(path, base):
        return Target(base, path.relative_to(base).as_posix())
    for art in artifacts:   # a named switchboard artifact folder (phone_files.artifact_roots), such as ios-ports
        if _under(path, art) and _under(plain, art):
            return Target(art, path.relative_to(art).as_posix())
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


def landed_or_live(rel: str, kind: str = "") -> Target:
    """A vault-relative file: main's copy when it is there, else the newest copy in a live task's worktree (an "Open on
    phone" link to a page still in a worker's worktree used to make the phone say the laptop did not answer). The caller still applies `refusal`, so the worktree copy passes the
    same gates as main's. Neither copy: main's Target, which `refusal` calls "missing"."""
    base = root()
    rel = rel.replace("\\", "/").lstrip("/")
    if (base / rel).is_file():
        return Target(base, rel, kind)
    best: tuple[float, Path] | None = None
    for checkout in live_checkouts():
        try:
            path = checkout / rel
            if path.is_file():
                mtime = path.stat().st_mtime
                if best is None or mtime > best[0]:
                    best = (mtime, checkout)
        except (OSError, ValueError):
            continue
    return Target(best[1], rel, kind) if best else Target(base, rel, kind)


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
        if kind in ("n", "v"):   # /v/ is the desktop note view (note_view.py), /n/ its Edit in Obsidian link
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
        return landed_or_live(rel)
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
    if "/" not in rel and not (root() / rel).is_file():
        # A bare file name a report writes ("Note: 2026-12-10-x.md"): the newest listed file with that name.
        found = phone_files.by_file_name(rel)
        if found:
            return Target(root(), found)
    return landed_or_live(rel)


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
    if is_message_target(target):
        return _message_refusal(target)
    if target.checkout.resolve() == root().resolve() and phone_files.owner_scope(rel):
        return _owner_refusal(target)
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
    if kind == "compare" and not any(p in REVIEW_PAGE_DIRS for p in parts[:-1]):
        return "file type"   # review pages only: compare/, assets/, artifacts/, reviews/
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
    denied = phone_files.hard_deny(real) or phone_files.hard_deny(target.path)
    if denied:
        return denied
    if real.stat().st_size > FILE_MAX:
        return "too large"
    if any(_under(checkout, art) for art in phone_files.artifact_roots()):
        # A named artifact folder outside the vault has no git to ask: notes and images only, each still scanned.
        if kind not in ("note", "image"):
            return "file type"
        if kind == "note" and holds_private(real.read_bytes()):
            return "holds a private identifier or key"
        return ""
    if in_amp:
        if not named_in_reports(rel):
            return "scratch file no report names"
    elif _git_ignored(checkout, rel):
        return "gitignored"
    if kind == "pdf" and not _git_tracked(checkout, rel):
        return "PDF git does not track"
    if kind in ("note", "compare") or (kind == "pdf" and real.stat().st_size <= PDF_SCAN_MAX):
        if holds_private_file(real):
            return "holds a private identifier or key"
        side = real.with_suffix(".md")
        if kind == "compare" and side.is_file() and holds_private_file(side):
            return "holds a private identifier or key"
    elif kind == "pdf":
        return "PDF too large to check"
    return ""


def _owner_refusal(target: Target) -> str:
    """A people/ profile or private workstream note the owner let the phone show: a real note inside the vault, no
    link out, not hard-denied. Gitignored by design, and its identifier lines are withheld when rendered."""
    checkout = target.checkout.resolve()
    try:
        real = target.path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return "missing"
    if not _under(real, checkout) or not real.is_file():
        return "outside the vault"
    if real.relative_to(checkout).as_posix().lower() != target.rel.lower():
        return "link"
    denied = phone_files.hard_deny(real)
    if denied:
        return denied
    if not phone_files.owner_name_ok(target.rel):
        return "private identifier"   # the path itself is printed on the page and in the share name
    if real.stat().st_size > FILE_MAX:
        return "too large"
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


class Links:
    """How the note renderer links images and other files. These defaults are the phone's: text redacted, every
    file checked by ``refusal``, images through /file and links through /view. The desktop note view
    (note_view.py, served by the link server at /v/<id>) passes its own, so the laptop and the phone render a
    note the same way."""

    redact = True

    def allowed(self, target: Target) -> bool:
        return not refusal(target)

    def view(self, ref: str) -> str:
        return ref if ref.lower().startswith("https://claude.ai/") else view_href(ref)

    def image(self, target: Target) -> str:
        return file_href(target)

    def bare(self, url: str) -> str:
        """A bare URL in the text (the phone sends every one, claude.ai included, through /view)."""
        return view_href(url)


PHONE_LINKS = Links()


def inline(text: str, note: Target, links: Links | None = None) -> str:
    """Inline Markdown to escaped HTML: images, wikilinks, links, code, bold, italic. Everything else is text."""
    links = links or PHONE_LINKS
    tokens: list[str] = []

    def keep(markup: str) -> str:
        tokens.append(markup)
        return f"\x00{len(tokens) - 1}\x00"

    def image(target: Target | None, alt: str) -> str:
        if not target or target.kind != "image" or not links.allowed(target):
            return keep(f'<span class="refused">{esc(REFUSED)}</span>')
        src = links.image(target)
        if not src:
            return keep(f'<span class="refused">{esc(alt or Path(target.rel).name)}</span>')
        img = f'<img src="{esc(src)}" alt="{esc(alt)}">'
        href = links.view(str(target.path))
        return keep(f'<a href="{esc(href)}">{img}</a>' if href else img)

    text = text.replace("\x00", "")
    text = re.sub(r"`([^`]+)`", lambda m: keep(f"<code>{esc(m.group(1))}</code>"), text)
    text = re.sub(r"!\[\[([^\]]+)\]\]", lambda m: image(_near(note, m.group(1)), Path(m.group(1)).stem), text)
    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", lambda m: image(_near(note, m.group(2)), m.group(1)), text)

    def wiki(m: re.Match[str]) -> str:
        target, _, label = m.group(1).partition("|")
        found = _near(note, target)
        label = label or Path(target).stem
        ok = found is not None and links.allowed(found)
        return keep(f'<a href="{esc(links.view(str(found.path)))}">{esc(label)}</a>') if ok else esc(label)
    text = re.sub(r"\[\[([^\]]+)\]\]", wiki, text)

    def link(m: re.Match[str]) -> str:
        label, href = m.group(1), m.group(2)
        if re.match(r"^(https?|obsidian|file)://", href, re.I):
            dest = links.view(href)
        else:
            found = _near(note, href)
            dest = links.view(str(found.path)) if found is not None and links.allowed(found) else ""
        return keep(f'<a href="{esc(dest)}">{esc(label)}</a>') if dest else esc(label)
    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, text)
    text = re.sub(r"(?<![\w\"=/])((?:https?|obsidian)://[^\s<>()\"]+)", lambda m: keep(f'<a href="{esc(links.bare(m.group(1)))}">{esc(m.group(1))}</a>'), text)
    text = esc(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: tokens[int(m.group(1))], text)


def markdown_html(text: str, note: Target, links: Links | None = None) -> str:
    """A small, safe Markdown renderer: no raw HTML passes, every character is escaped."""
    links = links or PHONE_LINKS
    if links.redact:
        text = redact_owner(text) if phone_files.owner_scope(note.rel) else redact(text, limit=NOTE_MAX)
    else:
        text = text[:NOTE_MAX]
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
            out.append(f"<p>{'<br>'.join(inline(p, note, links) for p in para)}</p>")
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
            out.append(f"<h{level}>{inline(m.group(2), note, links)}</h{level}>")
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
            body = "".join("<tr>" + "".join(f"<td>{inline(c, note, links)}</td>" for c in r) + "</tr>" for r in rows)
            out.append('<div class="tablewrap"><table><thead><tr>' + "".join(f"<th>{inline(c, note, links)}</th>" for c in head)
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
            out.append(f"<li>{inline(item, note, links)}</li>")
            i += 1
            continue
        if stripped.startswith(">"):
            flush()
            close_lists()
            quoted = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quoted.append(lines[i].strip()[1:].strip())
                i += 1
            out.append("<blockquote>" + "<br>".join(inline(q, note, links) for q in quoted) + "</blockquote>")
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
        # Newer notes list each image as a Markdown link, "1. Label: [a.png](dir/a.png)"; older notes use an Obsidian
        # link, "1. Label: [[a.png]]". Both count (the phone showed every compare page as "Not available on the phone"
        # when only the older form was read).
        section = text.split("## Each image", 1)
        if len(section) == 2:
            for line in section[1].splitlines():
                m = re.match(r"^\s*\d+\.\s+(.+?):\s*(?:!?\[\[([^\]]+)\]\]|!?\[[^\]]*\]\(<?([^)>]+)>?\))", line)
                if m:
                    items.append((m.group(1), _near(note, m.group(2) or m.group(3))))
        if not items:
            for m in re.finditer(r"!\[\[([^\]]+)\]\]|!\[([^\]]*)\]\(<?([^)>]+)>?\)", text):
                link = m.group(1) or m.group(3)
                items.append((m.group(2) or Path(link).stem, _near(note, link)))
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
        if is_message_target(target):
            return page("Full message", markdown_html(text, target))
        title = redact_owner(Path(target.rel).stem) if phone_files.owner_scope(target.rel) else redact(Path(target.rel).stem)
        return page(title, f'<p class="path">{esc(target.rel)}</p>' + markdown_html(text, target))
    if target.kind == "compare":
        title, body = compare_html(target)
        return page(title, body)   # (a page with no compare note is served by page_body instead)
    if target.kind == "image":
        name = Path(target.rel).name
        return page(name, f'<p class="path">{esc(target.rel)}</p><div class="single">'
                          f'<img src="{esc(file_href(target))}" alt="{esc(name)}"></div>')
    return refused_page()



# --- review pages as they are ---------------------------------------------------------------------
#
# A review page link from the laptop opens on the phone. A compare page image_compare built (a compare note sits beside it) still opens as the
# swipeable image carousel above. Any other review page (the README before and after, the Pictures cleanup pilot)
# opens as the page itself: its local images inlined when the phone may see them, its GitHub images through
# /remote-img, served under a sandbox policy that lets it fetch nothing else and reach no cookie or API.

def faithful(target: Target) -> bool:
    """True for a review page shown as it is: an .html page with no compare note beside it."""
    return target.kind == "compare" and not target.path.with_suffix(".md").is_file()


def page_csp(origin: str) -> str:
    # No scripts: the app's viewer runs none anyway, and a script could navigate the page away with what it read.
    return ("default-src 'none'; style-src 'unsafe-inline'; "
            f"img-src data: blob: {origin}; font-src data:; media-src data: blob:; connect-src 'none'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; sandbox")


def remote_href(url: str) -> str:
    return "/remote-img?u=" + quote(url, safe="")


def remote_ok(url: str) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port   # raises on a port out of range: one bad <img> must never fail the whole page
    except ValueError:
        return False
    return (parts.scheme == "https" and (parts.hostname or "").lower() in REMOTE_IMAGE_HOSTS
            and port in (None, 443) and not parts.username and not parts.password and len(url) <= 2000)


_IMG_SRC = re.compile(r'(<img\b[^>]*?\bsrc\s*=\s*)(["\'])(https://[^"\'<>\s]+)\2', re.I)
_page_cache: dict[tuple, bytes] = {}
_page_lock = threading.Lock()


def page_body(target: Target) -> bytes:
    """The review page as the phone shows it (see above). Cached per file version; never over PAGE_BODY_MAX."""
    real = target.path.resolve()
    raw = real.read_bytes()
    key = (str(real).lower(), hashlib.sha256(raw).hexdigest())
    with _page_lock:
        if key in _page_cache:
            return _page_cache[key]
    if holds_private_file(real, target.checkout, raw):   # the bytes served are the bytes scanned (a page rewritten
        return refused_page()                            # after refusal() checked it is checked again here)
    import image_compare  # noqa: PLC0415
    text = raw.decode("utf-8", errors="replace")

    def allow(path: Path) -> bool:
        img = _from_absolute(str(path))
        return isinstance(img, Target) and kind_of(img.rel) == "image" and not refusal(img)

    budget = max(0, PAGE_BODY_MAX - len(text.encode("utf-8")))
    text = image_compare.inline_images(text, real.parent, only_images=True, allow=allow, max_total=budget)
    text = _IMG_SRC.sub(lambda m: m.group(1) + m.group(2) + (html.escape(remote_href(html.unescape(m.group(3))))
                        if remote_ok(html.unescape(m.group(3))) else m.group(3)) + m.group(2), text)
    body = text.encode("utf-8")
    if len(body) > PAGE_BODY_MAX:
        body = page("Too large for the phone", '<h1>Too large for the phone</h1><p class="hint">This page is over '
                    '15 MB. It opens on the laptop.</p>')
    with _page_lock:
        _page_cache.clear()   # one page at a time: these run to 15 MB
        _page_cache[key] = body
    return body


_remote_lock = threading.Lock()


def _remote_dir() -> Path:
    import inbox_server  # noqa: PLC0415
    return inbox_server.private_dir() / "remote-img"


def remote_image(url: str) -> tuple[str, bytes] | None:
    """(content type, bytes) of an allowlisted hosted image, fetched once and kept a week; None for anything else.
    Redirects are followed only to allowlisted hosts; only image types under REMOTE_IMAGE_MAX are kept."""
    if not remote_ok(url):
        return None
    import urllib.request  # noqa: PLC0415
    name = hashlib.sha256(url.encode("utf-8")).hexdigest()
    folder = _remote_dir()
    meta, blob = folder / (name + ".json"), folder / (name + ".bin")
    try:
        if blob.is_file() and blob.stat().st_mtime > time.time() - 7 * 86400:
            return str(json.loads(meta.read_text(encoding="utf-8"))["type"]), blob.read_bytes()
    except (OSError, ValueError, KeyError):
        pass

    class Guard(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802, ANN001
            if not remote_ok(newurl):
                return None
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(Guard)
    req = urllib.request.Request(url, headers={"User-Agent": "switchboard-viewer", "Accept": "image/*"})
    try:
        with opener.open(req, timeout=15) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            data = resp.read(REMOTE_IMAGE_MAX + 1)
    except Exception:  # noqa: BLE001 - offline, a refused redirect, a 404: the image shows as missing
        return None
    if not ctype.startswith("image/") or len(data) > REMOTE_IMAGE_MAX:
        return None
    with _remote_lock:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(data)
            meta.write_text(json.dumps({"type": ctype}), encoding="utf-8")
        except OSError:
            pass
    return ctype, data

# The phone never waits on a slow check: the first privacy scan of
# a 3.8 MB review page in a worker's worktree took 21 s, and the app gives up at 20 s with "The laptop didn't answer
# in time". `refusal_within` answers within CHECK_BUDGET_S; a check still running carries on in the background (its
# verdict is cached by holds_private_file), and the phone gets a plain page saying so. Every app version opens a
# "note" answer in its viewer, so the notice needs no app update.
CHECK_BUDGET_S = 2.0
CHECKS_MAX = 8
NOT_LANDED = "This page has not landed yet"
STILL_CHECKING = "Still checking this page"
_checks: dict[tuple[str, str], dict[str, Any]] = {}
_checks_lock = threading.Lock()


def _run_check(key: tuple[str, str], job: dict[str, Any], target: Target) -> None:
    try:
        job["result"] = refusal(target)
    except Exception as error:  # noqa: BLE001  a check that fails refuses
        job["result"] = f"check failed ({type(error).__name__})"
    finally:
        job["done"].set()
        with _checks_lock:
            if _checks.get(key) is job:
                _checks.pop(key, None)


def refusal_within(target: Target, budget: float | None = None) -> str | None:
    """refusal(target), or None when it has not finished within `budget` seconds (CHECK_BUDGET_S). The check keeps
    running in the background, one per file, so the next open gets the cached verdict. None also when CHECKS_MAX
    checks already run: the phone is told to try again, never shown the file."""
    budget = CHECK_BUDGET_S if budget is None else budget
    key = (str(target.checkout), target.rel)
    with _checks_lock:
        job = _checks.get(key)
        if job is None:
            if len(_checks) >= CHECKS_MAX:
                return None
            job = {"done": threading.Event(), "result": None}
            _checks[key] = job
            try:
                threading.Thread(target=_run_check, args=(key, job, target), name="phone-file-check",
                                 daemon=True).start()
            except RuntimeError:   # no thread to run it on: refuse, and never leave the file stuck
                _checks.pop(key, None)
                return "check could not start"
    if job["done"].wait(budget):
        return str(job["result"] or "")
    return None


def notice_page(title: str) -> bytes:
    """A plain page for a file the phone cannot show yet: not landed, or still being checked."""
    hint = ("It is not on main and no running task has it. Open the link again once its task finishes."
            if title == NOT_LANDED else "The laptop is checking it for keys and private details. Open the link "
            "again in a minute.")
    return page(title, f'<h1>{esc(title)}</h1><p class="hint">{esc(hint)}</p>')


def resolve_payload(ref: str) -> dict[str, Any]:
    """What the app should do with a tapped link: open the viewer, the PDF viewer, the phone browser, or say no.
    Answers within about CHECK_BUDGET_S: a file not landed, or one whose check is still running, opens the viewer
    on a plain notice page (served by /view) instead of keeping the phone waiting."""
    got = resolve(ref)
    if got == "browser":
        return {"kind": "browser"}
    if not isinstance(got, Target):
        return {"kind": "refused", "message": REFUSED}
    why = refusal_within(got)
    if why is None or why == "missing":
        # No file name before the check has passed: a /c/ or /n/ link names a path the phone never saw.
        return {"kind": "note", "url": view_href(ref), "name": "",
                "message": STILL_CHECKING if why is None else NOT_LANDED}
    if why:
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

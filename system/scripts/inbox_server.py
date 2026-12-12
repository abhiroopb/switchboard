#!/usr/bin/env python3
"""inbox_server.py: the phone inbox page, served on 127.0.0.1 and reached only through its own tailscale serve port.

The page shows the same live asks as `inbox.py list`, as cards: a one-line summary, the options as labelled
buttons with the default or lean marked and the exact reply each sends, and the context folded below. A tap opens
a confirm screen that repeats the exact reply and what it does; only its Send button changes anything. A follow-up
step card also has "Dismiss, it is done", which opens its own confirm screen;
only its Dismiss button closes the step (inbox.dismiss: CoS Review record and to-do, nothing sent to a worker).

Safety, from the security review in that note:

* Own origin. The server binds 127.0.0.1:9791 only; `tailscale serve --bg --https=8443 http://127.0.0.1:9791`
  (the owner runs it, in remote-access-setup.ps1) publishes it to the tailnet on its own HTTPS port, never as a path
  beside the wmux console, so nothing on this page can reach wmux's Control scope. Funnel stays off; the drift
  check (remote_access_check.py) knows this handler and alerts on any other.
* Two checks on every request but /healthz: the Tailscale-User-Login header serve adds, and a paired-phone cookie
  (`__Host-` prefix, Secure, HttpOnly, SameSite=Strict). Only a SHA-256 of the cookie is kept, in the private
  folder outside Dropbox (%LOCALAPPDATA%\\switchboard\\inbox), which agents may not read or write (settings deny,
  guardrail rule 15). The cookie matters because any local program can reach the loopback port and fake the header.
* Host and Origin are checked: the Host must be this laptop's tailnet name, and every POST must come from that
  origin. A DNS-rebinding page or a cross-site form gets 403.
* No JavaScript. The content policy allows no script at all; folding uses <details>. Ask text is escaped, never
  rendered as HTML, so a worker cannot add a button or a link.
* Buttons carry an option letter, never text. The server looks the option up in the live item and shows the exact
  reply on the confirm screen; the Send form carries a one-time token kept in memory only (10 minutes, one use),
  bound to the item's version, so a stale or replayed tap sends nothing. At send time the item is re-read and an
  answered, finished or changed ask is refused.
* Every send goes through `inbox.deliver`, the same `router-dispatch.sh --origin cos --steer` path CoS uses
  (`--record-only` for drop and hold choices). Free text ("Other answer") is the owner's only and goes the same way.

Pairing happens at the laptop only: `python inbox_server.py pair` in the owner's own PowerShell (it refuses agent shells
and needs a keyboard) prints a one-time code, valid 10 minutes, and the page address. On the phone, with Tailscale
on, open https://<laptop>.<tailnet>.ts.net:8443/pair and type the code.

Commands::

    python3 system/scripts/inbox_server.py serve [--port 9791]   # foreground
    python3 system/scripts/inbox_server.py ensure                 # start detached when paired or pairing; else no-op
    python3 system/scripts/inbox_server.py status                 # exit 0 when it answers
    python3 system/scripts/inbox_server.py pair [--label Phone]   # the owner only, at the laptop
    python3 system/scripts/inbox_server.py devices                # paired phones (labels and dates only)
    python3 system/scripts/inbox_server.py revoke <label|all>     # the owner only
    python3 system/scripts/inbox_server.py render --out page.html [--demo]   # a static copy for screenshots

Environment: INBOX_PORT (9791), INBOX_PRIVATE_DIR (tests), INBOX_HOST (the tailnet name; read from
`tailscale status --json` otherwise), INBOX_TS_PORT (8443), SWITCHBOARD_INBOX=off (ensure does nothing).
"""
from __future__ import annotations

import argparse
import hashlib
import gzip
import hmac
import faulthandler
import html
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
# The files this server runs, hashed when it starts. `ensure` hashes them again and restarts an idle server of the
# same checkout whose code changed (a fix that landed on main kept waiting for a PROTOCOL bump).
CODE_FILES = ("inbox_server.py", "inbox.py", "inbox_closure.py", "phone_console.py", "app_push.py", "owner_tabs.py",
              "private_identifiers.py", "owner_reminders.py", "owner_time.py", "phone_uploads.py", "inbox_format.py",
              "inbox_echo.py", "cos_review_asks.py", "cos_phone_push.py", "bounded_run.py", "inbox_more.py",
              "cos_decisions.py", "phone_files.py", "inbox_todo.py", "inbox_cards.py", "phone_workers.py",
              "phone_read.py", "cos_dialog.py", "phone_feed.py")


def code_fingerprint() -> str:
    digest = hashlib.sha256()
    for name in CODE_FILES:
        try:
            digest.update(name.encode() + b"\0" + (SCRIPTS / name).read_bytes() + b"\0")
        except OSError:
            digest.update(name.encode() + b"\0missing\0")
    return digest.hexdigest()[:16]


RUNNING_CODE = code_fingerprint()
import app_push  # noqa: E402
import bounded_run  # noqa: E402
import inbox  # noqa: E402
import phone_console  # noqa: E402
import phone_uploads  # noqa: E402
import phone_files  # noqa: E402
import phone_workers  # noqa: E402
import phone_read  # noqa: E402
import inbox_echo  # noqa: E402
import inbox_cards  # noqa: E402
import inbox_todo  # noqa: E402

HOST = "127.0.0.1"
PORT = int(os.environ.get("INBOX_PORT") or 9791)
TS_PORT = int(os.environ.get("INBOX_TS_PORT") or 8443)
# 2: /api/events and the pre-filled pair link; ensure replaces older.
# 3: the Switchboard app's (switchboard Remote up to 1.1) CoS chat, Workers and file viewer (/api/cos, /api/workers, /api/worker, /api/resolve,
#    /view, /file; phone_console.py).
# 4: Switchboard 1.2: the native inbox (/api/inbox, /api/inbox/answer, /api/inbox/dismiss), sends
#    that answer at once and deliver in the background, and named devices (DEVICE_LABELS).
# 5: Switchboard 1.2.2: follow-up steps fold into a Later row once seen (/api/inbox/later), answers
#    carry a client id and survive a restart, /healthz/code for restart on a code change.
# 6: owner reminders: reminder cards with Done and Snooze in /api/inbox, and the device's zone
#    (X-Switchboard-TZ, Switchboard 1.3) recorded for owner_time.
# 7: Switchboard 1.3.1: image attachments (/api/upload, /api/upload/thumb, /api/upload/image and an
#    "images" list on sends, answers and new workers), refusals that say why, and no 403 burst when `tailscale
#    status` is slow.
# 8: Switchboard 1.4: real options with bodies and the lean's reason, owner-step actions
#    (/api/inbox/act), Needs you / Done for you / Dismissed, swipes (/api/inbox/swipe), the CoS stream (byte-offset
#    tail, held requests woken at once), activity lines and older pages (/api/cos/older), each worker's session as a
#    chat (/api/session, /api/session/older, /api/session/send), and Inbox sends echoed to CoS (inbox_echo.py).
# 9: code cards: a question item may carry "code" {"site", "expires_at", "open"} and a composer with
#    mode "code"; a typed answer to it goes to signin_code.py's one-time hand-off and the steer only says it is ready.
#    Switchboard 1.4.1 already sends it through its free-text composer; a later app shows the code field and countdown.
# 10: the To-do section: /api/inbox carries "todos" (the owner's own open to-dos, inbox_todo.py) and
#    counts.todo; Done on one is /api/inbox/act with a "t:" key, and POST /api/inbox/todo adds one. Apps up to 1.5.5
#    get the same to-dos in the quiet Later row (`later`), whose sheet has a Done button each.
# 11: Workers Running, Finished and Queue: /api/workers carries `running`, `finished`, `queue` and
#    `cap` (phone_workers.py), GET /api/workers/report a finished task's full report, POST /api/workers/dismiss hides
#    or unhides one row on every device. Apps up to 1.5.5 ignore the new keys.
# 12: read points (Switchboard 1.6.0): GET /api/read?chat=cos and POST /api/read {"chat", "id", "at"}
#    share where the owner stopped reading a chat between their devices (phone_read.py). Older apps never call them.
PROTOCOL = "switchboard-inbox 12"
# The companion app's protocol names are fixed by the published app, so they are written in pieces here: the app's
# JSON POSTs carry APP_HEADER (a cross-site form cannot set a custom header), and pairing sets COOKIE.
APP_HEADER = "X-" + "PM" + "OS-App"
POLL_MAX = 25                     # seconds /api/cos, /api/workers and /api/inbox hold a request open when nothing changed
HELD = threading.BoundedSemaphore(10)  # held console requests at once (two devices, three tabs each); past that, at once
# The devices the inbox pairs. The same
# two names as the wmux console allows; the drift check flags any other label.
# SWITCHBOARD_INBOX_DEVICES (comma separated) names them; the default is one phone and one tablet.
DEVICE_LABELS = tuple(d.strip() for d in (os.environ.get("SWITCHBOARD_INBOX_DEVICES") or "Phone,Tablet").split(",")
                      if d.strip())[:4] or ("Phone",)
JOBS_MAX = 40                     # answer jobs kept in memory for the app to read their outcome
COOKIE = "__Host-" + "pm" + "os_inbox"
COOKIE_DAYS = 90
CODE_MINUTES = 10
CODE_ATTEMPTS = 5
TOKEN_SECONDS = 600
AGENT_VARS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AMP_THREAD_ID", "SWITCHBOARD_WORKER_ID", "SWITCHBOARD_WORKER_TASK_ID",
              "SWITCHBOARD_SCHEDULED_JOB")
CSP = ("default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; "
       "base-uri 'none'")
GZIP_MIN = 64 * 1024
# JSON feeds compress from 1 KB: on a slow link the Inbox would not load while its notification had
# arrived. /api/inbox went out as about 110 KB of plain JSON, which gzips to about 18 KB. Android's HttpURLConnection asks for gzip and inflates it on its own, so every Switchboard
# version gets it with no app change.
GZIP_JSON_MIN = 1024
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
# The link scheme the companion Android app registers for pairing: <scheme>://pair?... The app keeps the scheme it
# shipped with, so it is written in two pieces here.
APP_SCHEME = "pm" + "osinbox"
ZONE_HEADER = "X-Switchboard-TZ"   # the device's IANA zone (Switchboard 1.3+): owner_time.record_report
WAIT_MAX = 50                     # seconds /api/events holds a request open when nothing is new
# /api/feed: the phone feed posts in the background (code review: it read as the owner on the phone, so every CoS
# push went to the phone while the owner sat at the computer).
ACTIVE_SKIP = {"/api/events", "/healthz", "/healthz/code", "/pair", "/app.css", "/view.css", "/api/feed"}  # not owner use
APP_FEEDS = {"/api/inbox", "/api/cos", "/api/workers", "/api/worker", "/api/session", "/api/workstreams",
             "/api/workers/report"}
ACTIVE_EVERY = 15                 # seconds between phone-activity notes (cos_phone_push.note_phone_activity)
ACTIVE_LAST = [0.0]


# --- private state (outside Dropbox) -------------------------------------------------------------------------------

def private_dir() -> Path:
    forced = os.environ.get("INBOX_PRIVATE_DIR")
    if forced:
        return Path(forced)
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "switchboard" / "inbox"
    return Path.home() / ".local" / "share" / "switchboard" / "inbox"


def _read(name: str, default: Any) -> Any:
    return inbox.load_json(private_dir() / name, default)


def _write(name: str, data: Any) -> None:
    folder = private_dir()
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(folder, 0o700)
    inbox.write_json(folder / name, data)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def devices(strict: bool = False) -> list[dict[str, Any]]:
    """The paired devices. `strict` raises OSError when the file exists but cannot be read, so a request can answer
    503 ("try again") rather than 401: the app takes a 401 as "unpaired", and re-pairing needs the laptop
    (app review: one 401 from a momentary file lock would unpair the phone for the rest of a trip)."""
    data = inbox.load_json_strict(private_dir() / "devices.json", []) if strict else _read("devices.json", [])
    return [d for d in data if isinstance(d, dict) and d.get("hash")] if isinstance(data, list) else []


def agent_shell() -> list[str]:
    return [v for v in AGENT_VARS if os.environ.get(v)]


# --- the tailnet name ----------------------------------------------------------------------------------------------

_host_cache: dict[str, Any] = {}


def tailscale_exe() -> str:
    if os.name == "nt":
        path = Path(os.environ.get("ProgramFiles") or "C:/Program Files") / "Tailscale" / "tailscale.exe"
        if path.exists():
            return str(path)
    return "tailscale"


_host_lock = threading.Lock()
HOST_NAME = re.compile(r"^[a-z0-9-]+\.[a-z0-9-]+\.ts\.net$")


def _status_name() -> str:
    try:
        out = subprocess.run([tailscale_exe(), "status", "--json"], capture_output=True, text=True, timeout=10,
                             stdin=subprocess.DEVNULL)
        name = str((json.loads(out.stdout).get("Self") or {}).get("DNSName") or "").lower().rstrip(".")
    except Exception:   # noqa: BLE001 - no tailscale, a timeout, or JSON that is not an object: no name this time
        return ""
    return name if HOST_NAME.match(name) else ""


def tailnet_host() -> str:
    """This laptop's tailnet name (laptop.tailnet-name.ts.net), read-only from `tailscale status --json`.

    a `tailscale status`
    that failed or took over 10 s used to be cached as "" for 5 minutes, and every app request in that window got
    403 "tailnet only". A failed read now keeps the last good name (in memory and in host.json, so a restart under
    load keeps it too) and retries after 30 s; one thread asks at a time while the others use the last good name."""
    forced = os.environ.get("INBOX_HOST")
    if forced:
        return forced.lower().rstrip(".")
    now = time.time()
    good = str(_host_cache.get("name") or "")
    if good and _host_cache.get("at", 0) > now - 300:
        return good
    if not good:
        saved = _read("host.json", {})
        good = str(saved.get("name") or "") if isinstance(saved, dict) else ""
        good = good if HOST_NAME.match(good) else ""
        if good:
            _host_cache.update(name=good, at=0)
    if _host_cache.get("tried", 0) > now - 30 or not _host_lock.acquire(blocking=not good):
        return good   # another thread is asking, or a failed ask was moments ago
    try:
        if _host_cache.get("name") and _host_cache.get("at", 0) > time.time() - 300:
            return str(_host_cache["name"])   # the thread we waited for just read it
        if _host_cache.get("tried", 0) > time.time() - 30:
            return str(_host_cache.get("name") or "")   # it just failed: queued requests do not each wait 10 s more
        name = _status_name()
        _host_cache["tried"] = time.time()
        if name:
            if name != good:
                try:
                    _write("host.json", {"name": name})
                except OSError:
                    pass
            _host_cache.update(name=name, at=time.time())
            return name
        if good:
            _note_once("host", "phone inbox: tailscale status did not answer; kept the last good tailnet name")
        return good
    finally:
        _host_lock.release()


_noted: dict[str, float] = {}


def _note_once(key: str, line: str, every: float = 600) -> None:
    """A log line at most once per `every` seconds per key (refusals can come every second from a held poll)."""
    now = time.time()
    if _noted.get(key, 0) > now - every:
        return
    _noted[key] = now
    try:
        inbox.log(line)
    except Exception:  # noqa: BLE001
        pass


def sandbox_http() -> bool:
    """The test harness (inbox_testbed.py): a sandboxed server reached over `adb reverse` by the debug app, on
    127.0.0.1 in plain http with no `tailscale serve` in front. Only with all three switches and never on the live
    port (live_port_refusal refuses that port under the sandbox anyway); the live server is https behind Tailscale."""
    return (os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and os.environ.get("INBOX_HOST") == "127.0.0.1"
            and os.environ.get("INBOX_TEST_HTTP") == "1" and TS_PORT != 8443)


def page_origin() -> str:
    if sandbox_http():
        return f"http://127.0.0.1:{TS_PORT}"
    return f"https://{tailnet_host()}:{TS_PORT}"


# --- one-time tokens and results (memory only) ---------------------------------------------------------------------

_tokens: dict[str, dict[str, Any]] = {}
_results: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
_pair_lock = threading.Lock()


def issue_token(item: dict[str, Any], reply: str, record_only: bool, label: str, action: str = "send") -> str:
    token = secrets.token_urlsafe(24)
    with _lock:
        now = time.time()
        for key in [k for k, v in _tokens.items() if v["expires"] < now]:
            _tokens.pop(key, None)
        _tokens[token] = {"key": item["key"], "version": item["version"], "reply": reply, "record_only": record_only,
                          "label": label, "action": action, "expires": now + TOKEN_SECONDS}
    return token


def spend_token(token: str) -> dict[str, Any] | None:
    with _lock:
        entry = _tokens.pop(token, None)
    return entry if entry and entry["expires"] >= time.time() else None


# --- the native inbox (Switchboard 1.2) ----------------------------------------------------------------------------
# An answer from the app is accepted at once and delivered in a background thread (inbox.deliver runs the same
# router-dispatch.sh --steer as the page, which takes seconds). While it runs, the ask is hidden from every device's
# list, so an answer on the phone clears the Tab too; the job's outcome is in /api/inbox under "answers".

_jobs: dict[str, dict[str, Any]] = {}


def _emoji(slug: str) -> str:
    if not slug:
        return "📥"
    try:
        import owner_tabs  # noqa: PLC0415
        return owner_tabs.owner_title(slug).split(" ", 1)[0] or "📁"
    except Exception:
        return "📁"


def ask_line(item: dict[str, Any]) -> str:
    """The card's one line: the summary without its "<Name> asks:" lead, which the card header already shows."""
    summary = str(item.get("summary") or "")
    name = str(item.get("workstream_name") or "")
    if name and summary.startswith(name) and ": " in summary:
        summary = summary.split(": ", 1)[1]
    return summary


def api_item(item: dict[str, Any]) -> dict[str, Any]:
    out = _api_item(item)
    for o, d in zip(out["options"], out.pop("options_detail")):
        o.update(d)
    return out


def _api_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "key": item["key"], "version": item["version"], "kind": item["kind"],
        "emoji": {"reminder": "⏰", "nudge": "💡"}.get(item["kind"]) or _emoji(str(item.get("workstream") or "")),
        "workstream_name": item.get("workstream_name") or "", "ask": ask_line(item), "summary": item.get("summary") or "",
        "context": item.get("context") or "", "note": item.get("note") or "", "age": item.get("age") or "",
        "state": item.get("state") or "", "tab": item.get("tab") or "", "continues": bool(item.get("continues")),
        "options": [{"letter": o["letter"], "label": o["label"], "sentence": o["sentence"], "reply": o["reply"],
                     "lean": bool(o["lean"]), "default": bool(o["default"]), "record_only": bool(o["record_only"]),
                     "effect": inbox.option_effect(item, o), "chosen": bool(o.get("chosen"))} for o in item["options"]],
        "dismissable": item["kind"] == "followup",
        # Switchboard 1.4 (protocol 8): the detail CoS gives in chat.
        "section": item.get("section") or "needs_you", "situation": item.get("situation") or ask_line(item),
        "body": item.get("body") or item.get("context") or "", "title": item.get("title") or "",
        "links": item.get("links") or [], "actions": item.get("actions") or [],
        "composer": item.get("composer") or {"enabled": item["kind"] != "reminder", "hint": "Answer in your own words"},
        "swipe": item.get("swipe") or {"dismiss": True, "later": True},
        "group": item.get("group") or "", "group_title": item.get("group_title") or "",
        "settled_minutes": item.get("settled_minutes"),
        # Protocol 10: the card's stable id (one per task and question), and on a "You answered"
        # card what was chosen ("a"), by whom (owner, cos, unknown) and whether its task is still live.
        "card_id": inbox_cards.card_id(str(item["key"])), "chosen": item.get("chosen") or "",
        "answered_by": item.get("answered_by") or "", "task_live": bool(item.get("task_live", True)),
        # Protocol 9: a code card (ask-cos.sh --code): {"site", "expires_at", "open"}, or null.
        "code": item.get("code") or None,
        "options_detail": [{"letter": o["letter"], "body": o.get("body") or o["sentence"], "reason": o.get("reason") or "",
                            "owner_only": bool(o.get("owner_only")), "needs_work": bool(o.get("needs_work", not o["record_only"]))}
                           for o in item["options"]],
    }


SENT_HIDE_S = 600       # an answered ask stays hidden this long while the ledger catches up
FAILED_SHOW_S = 600     # a "Not sent" line shows this long, or until a later answer to the same ask


def _answered(j: dict[str, Any]) -> bool:
    # An answer cut off by a restart may still land (its router-dispatch.sh runs on): it hides the ask like a sent
    # one, so it is never answered twice before the ledger shows the outcome (code review).
    return j["state"] == "sending" or (j["state"] == "sent" or j.get("unconfirmed")) and time.time() - j["at"] < SENT_HIDE_S


def _busy_keys() -> set[tuple[str, str]]:
    """(key, version) of asks answered from a device: hidden while the answer runs and for a while after it went
    through (the ledger may lag). By version, so a follow-up that comes back changed shows again."""
    with _lock:
        return {(j["key"], j.get("version", "")) for j in _jobs.values() if _answered(j)}


def answers_view() -> list[dict[str, Any]]:
    """Recent answer jobs, newest first: what the app shows as sent (accepted, delivering), delivered or not
    delivered. A failed line goes once a later answer to the same ask exists, or after FAILED_SHOW_S."""
    with _lock:
        now = time.time()
        rows = sorted(_jobs.values(), key=lambda j: j["at"], reverse=True)
        rows = [j for j in rows if j["state"] != "failed" or (
            now - j["at"] < FAILED_SHOW_S and not any(o["key"] == j["key"] and o["at"] > j["at"] for o in rows))][:10]
        return [{**{k: j[k] for k in ("id", "key", "state", "text", "workstream_name", "label")},
                 "client_id": j.get("client_id") or ""} for j in rows]


# Answer jobs live in the private folder too, so a restart never loses one: an answer that was still
# sending when the server stopped reads "not confirmed" instead of vanishing, and a retry with the same client id
# finds its job instead of sending twice.
JOBS_FILE = "answer-jobs.json"
JOBS_KEEP_S = 24 * 3600
CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _save_jobs() -> None:
    """Write the jobs (call with _lock held). A write that fails never fails the answer."""
    cutoff = time.time() - JOBS_KEEP_S
    try:
        _write(JOBS_FILE, [j for j in _jobs.values() if j["at"] > cutoff])
    except OSError:
        pass


def load_jobs() -> None:
    """At start: last run's jobs; one still sending then may or may not have gone through."""
    rows = _read(JOBS_FILE, [])
    cutoff = time.time() - JOBS_KEEP_S
    with _lock:
        for j in rows if isinstance(rows, list) else []:
            if not isinstance(j, dict) or not j.get("id") or not isinstance(j.get("at"), (int, float)) or j["at"] < cutoff:
                continue
            if j.get("state") == "sending":
                j.update(state="failed", unconfirmed=True, at=time.time(),
                         text=f"Not confirmed: the laptop restarted while sending to "
                              f"{j.get('workstream_name') or 'the worker'}. Check CoS before sending again.")
            _jobs[str(j["id"])] = {k: j.get(k) for k in ("id", "key", "version", "state", "at", "workstream_name",
                                                          "label", "text", "client_id", "unconfirmed")}


def job_for_client(client_id: str) -> dict[str, Any] | None:
    if not client_id:
        return None
    with _lock:
        return next((dict(j) for j in _jobs.values() if j.get("client_id") == client_id), None)


# A job still "sending" or "starting" after this long is stuck, not busy: the steer and launch
# calls are bounded at 3 minutes, so only a thread that died mid-way leaves one, and it must never block every code
# restart for the rest of a trip.
BUSY_STALE_S = 600


def busy_count(now: float | None = None) -> int:
    """Work a restart would cut short: answers sending, workers starting, a message being typed into CoS, and Inbox
    answers waiting in the echo batch for CoS (held up to 30 s in memory; a restart would drop them)."""
    now = time.time() if now is None else now
    with _lock:
        n = sum(1 for j in _jobs.values() if j["state"] == "sending" and now - j["at"] < BUSY_STALE_S)
    with _launch_lock:
        n += sum(1 for j in _launches.values() if j["state"] == "starting" and now - j["at"] < BUSY_STALE_S)
    try:
        n += len(inbox_echo._pending)  # noqa: SLF001
    except (NameError, TypeError):
        pass
    return n + (1 if phone_console._typing_lock.locked() else 0)


_collect_cache: dict[str, Any] = {}
_collect_lock = threading.Lock()
_collect_build = threading.Lock()


def collect_cached(wait: bool = False) -> dict[str, Any]:
    """inbox.collect, rebuilt only when a file it reads changed or a minute passed. Held requests ask every second
    on each device; at 0.3 s a build that kept the laptop busy and answers waited."""
    sig = inbox.inputs_signature()
    with _collect_lock:
        if _collect_cache.get("sig") == sig:
            return _collect_cache["data"]
        stale = _collect_cache.get("data")
    # One build at a time (Dec 10 11:33 PM PT: with 700 MB free, several request threads each read
    # the to-do list and the identifier list at once, one sat past 120 s and the stall guard restarted the server).
    # While a build runs, other requests get the last good inbox at once; only the very first build waits, and a
    # check against an item's version (`wait`: answers and swipes) waits for the fresh one (second review).
    if stale is not None and not wait:
        if not _collect_build.acquire(blocking=False):
            return stale
    else:
        _collect_build.acquire()
    try:
        with _collect_lock:
            if _collect_cache.get("sig") == sig:
                return _collect_cache["data"]
        data = inbox.collect()
        with _collect_lock:
            _collect_cache.update(sig=sig, data=data)
        return data
    finally:
        _collect_build.release()


# The Inbox's time budget (the Inbox on a phone once stayed at "loading"
# for minutes). With about 1 GB free (an emulator and a Gradle build running), one
# Inbox build took minutes; every app request and every /api/events reply waited behind it, and each held poll rebuilt
# the whole view (1.7 s warm, the redaction pass included) every second. Now one build runs at a time in the
# background and its result is kept until an input changes; a request waits at most VIEW_BUDGET_S for a build, then
# gets the last good Inbox marked `stale` (the app shows it as not up to date), or a 503 "busy" with a clear line and
# its own retry when there is none yet. Never "Loading…" with no end.
VIEW_BUDGET_S = 8.0               # longest an app request waits for a fresh Inbox build
VIEW_MAX_AGE_S = 30.0             # a kept view is rebuilt at least this often, inputs unchanged or not
# Answer first, rebuild behind, so a slow build never leaves the Inbox loading. A kept view whose inputs moved or that aged past VIEW_MAX_AGE_S goes
# out at once while the one background build runs; the held poll brings the new one a second after it lands. Only an
# owner action here (an answer, a swipe, a to-do) still waits up to VIEW_BUDGET_S, so the card they acted on never comes
# back. A view older than VIEW_STALE_S (every build failing) is marked `stale`. The last good view is also kept on
# disk (VIEW_DISK_FILE), so the first request after a restart (about 10 a day when code lands, each cold build 12 to
# 14 s) gets it at once instead of a 503 "busy".
VIEW_STALE_S = 120.0
VIEW_DISK_FILE = "inbox-view-cache.json"
VIEW_SAVE_EVERY_S = 300.0         # to-do ages move the version every minute; the disk copy needs no more than this
_view_saved = {"at": 0.0}
_view_cache: dict[str, Any] = {}
_view_lock = threading.Lock()
_view_state: dict[str, Any] = {"thread": None, "event": None, "gen": 0, "error": ""}


class InboxBusy(Exception):
    """No Inbox is ready within the budget and none was built before (the first build after a start)."""


def invalidate_view() -> None:
    """An owner action changed the Inbox (an answer, a swipe, a to-do): the next request builds it fresh."""
    with _view_lock:
        _view_state["gen"] += 1


def _file_sig(name: str) -> tuple[str, int, int]:
    try:
        st = os.stat(inbox.state_dir() / name)
        return name, st.st_size, st.st_mtime_ns
    except OSError:
        return name, -1, -1


def _view_key() -> tuple:
    """What inbox_view reads beyond collect(): answer jobs, swipes, Later, sent lines, plus owner actions here."""
    with _view_lock:
        gen = _view_state["gen"]
    return (inbox.inputs_signature(), tuple(sorted(_busy_keys())),
            json.dumps(answers_view(), sort_keys=True, ensure_ascii=False),
            _file_sig(inbox.SWIPES_FILE), _file_sig(inbox.LATER_FILE), _file_sig(inbox.SENT_FILE), gen)


def _build_view(event: threading.Event) -> None:
    started = time.time()
    try:
        key = _view_key()   # read before the build: a change during it makes the next request build again
        stamp = phone_workers._stamp_text(phone_console.root())   # the privacy lists this build redacts under
        view = inbox_view()
        steady = stamp is not None and phone_workers._stamp_text(phone_console.root()) == stamp
        with _view_lock:
            changed = (_view_cache.get("view") or {}).get("version") != view.get("version")
            _view_cache.update(key=key, at=time.time(), view=view, took=time.time() - started)
            _view_state["error"] = ""
        if steady and changed and time.time() - _view_saved["at"] >= VIEW_SAVE_EVERY_S:
            _save_view(view, stamp)
    except Exception as error:  # noqa: BLE001  the last good view stays; the next request tries again
        with _view_lock:
            _view_state["error"] = type(error).__name__
        _note_once("view-build", f"phone inbox: Inbox build failed ({type(error).__name__})")
    finally:
        took = time.time() - started
        if took > VIEW_BUDGET_S:
            _note_once("view-slow", f"phone inbox: an Inbox build took {took:.0f} s "
                       f"(over the {VIEW_BUDGET_S:g} s budget); requests got the last good Inbox meanwhile")
        event.set()


def _kick_view_build() -> threading.Event:
    """Start the one background build, or join the one already running."""
    with _view_lock:
        thread = _view_state["thread"]
        if thread is not None and thread.is_alive():
            return _view_state["event"]
        event = threading.Event()
        thread = threading.Thread(target=_build_view, args=(event,), name="inbox-view-build", daemon=True)
        _view_state.update(thread=thread, event=event)
        thread.start()
        return event


def _save_view(view: dict[str, Any], stamp: str | None = None) -> None:
    """The last good view on disk for the next start (phone-safe text only, as sent). Written only when its version
    changes; a failed write costs only the next start's head start. A test writes only into its own INBOX_STATE_DIR,
    never the live state folder."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and not os.environ.get("INBOX_STATE_DIR"):
        return
    try:
        inbox.write_json(inbox.state_dir() / VIEW_DISK_FILE, {"at": time.time(), "view": view, "stamp": stamp})
        _view_saved["at"] = time.time()
    except Exception as error:  # noqa: BLE001
        _note_once("view-save", f"phone inbox: kept Inbox not saved ({type(error).__name__})")


def load_saved_view() -> bool:
    """At start: the last good view from disk becomes the kept view (key None, so the first request rebuilds behind
    it). Never one from a different protocol, never one over a day old, and never the live one under a test.
    Its key ends with the owner-action generation, so an answer right after a start still waits for a fresh build
    instead of getting the saved view with that card in it (code review)."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and not os.environ.get("INBOX_STATE_DIR"):
        return False
    try:
        saved = json.loads((inbox.state_dir() / VIEW_DISK_FILE).read_text(encoding="utf-8"))
        view, at = saved["view"], float(saved["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if not isinstance(view, dict) or view.get("protocol") != protocol_version(PROTOCOL) or time.time() - at > 86400:
        return False
    if not _saved_under_current_lists(saved.get("stamp"), at):
        return False
    with _view_lock:
        if _view_cache.get("view") is None:
            _view_cache.update(key=("saved", _view_state["gen"]), at=at, view=view, took=0.0)
    return True


def _saved_under_current_lists(stamp: Any, at: float) -> bool:
    """A saved Inbox is served only under the privacy lists it was masked under (security review:
    an identifier added after a save must reach text already shown). A copy with no stamp (saved before stamps
    existed) is refused: file times cannot vouch for it, because Dropbox keeps a list's original edit time when it
    syncs it down (code review). That costs one cold build, once."""
    current = phone_workers._stamp_text(phone_console.root())
    return current is not None and stamp is not None and stamp == current


def _owner_acted(kept_key: Any, key: Any) -> bool:
    """The owner-action generation (the key's last part) moved since the kept view was built."""
    return isinstance(kept_key, tuple) and isinstance(key, tuple) and bool(kept_key) and bool(key) \
        and kept_key[-1] != key[-1]


def _marked_stale(kept: dict[str, Any]) -> dict[str, Any]:
    stale = dict(kept["view"])
    stale["stale"] = True
    stale["stale_at"] = datetime.fromtimestamp(kept["at"], timezone.utc).isoformat(timespec="seconds")
    return stale


def inbox_view_fast(budget: float | None = None) -> dict[str, Any]:
    """The Inbox at once: the kept view, with a background build started when its inputs moved or it aged (marked
    `stale`, with `stale_at`, past VIEW_STALE_S). After an owner action, a fresh build if it lands within `budget`
    seconds, else the kept view marked `stale`. With no view at all, InboxBusy (or the build's failure)."""
    budget = VIEW_BUDGET_S if budget is None else budget
    key = _view_key()
    with _view_lock:
        kept = dict(_view_cache)
    if kept.get("view") is not None and kept.get("key") == key and time.time() - kept["at"] < VIEW_MAX_AGE_S:
        return kept["view"]
    if kept.get("view") is not None and not _owner_acted(kept.get("key"), key):
        _kick_view_build()
        return kept["view"] if time.time() - kept["at"] < VIEW_STALE_S else _marked_stale(kept)
    # Fresh means built from this request's inputs: a build already running when the owner answered or swiped
    # carries the old key, so the request waits for (or starts) the next one within the same budget (code review).
    deadline = time.time() + budget
    while True:
        _kick_view_build().wait(max(0.0, deadline - time.time()))
        with _view_lock:
            kept = dict(_view_cache)
            failed = _view_state.get("error")
        if kept.get("key") == key and kept.get("view") is not None:
            return kept["view"]
        if failed or time.time() >= deadline:   # a failed build is not retried in a loop here
            break
    if kept.get("view") is None:
        if failed:   # every build fails: say so, never "still building" for ever (code review)
            raise RuntimeError(f"Inbox build failed ({failed})")
        raise InboxBusy()
    return _marked_stale(kept)


# Fields the apps never read when another is set: Android and iOS show `body`, falling back to
# `context` only when `body` is blank, and the headline is `situation`, falling back to `summary` only when it is
# blank. Dropped from the /api/inbox reply (about 9 KB of 110); the view itself keeps them for the page and the CLI.
LEAN_DROP = (("context", "body"), ("summary", "situation"))
LEAN_SECTIONS = ("asks", "steps", "done", "dismissed", "todos", "later")


def lean_view(view: dict[str, Any]) -> dict[str, Any]:
    """A copy of the view for the wire, without fields the apps fall back to only when their twin is blank."""
    out = dict(view)
    for section in LEAN_SECTIONS:
        items = view.get(section)
        if not isinstance(items, list):
            continue
        lean = []
        for item in items:
            if isinstance(item, dict):
                item = {k: v for k, v in item.items()
                        if not any(k == drop and str(item.get(twin) or "").strip() for drop, twin in LEAN_DROP)}
            lean.append(item)
        out[section] = lean
    return out


def inbox_view(*, seen: bool = False) -> dict[str, Any]:
    """The app's Inbox. `seen`: a device is showing it (the app asks only while its Inbox tab is open), so steps on
    screen start their SEEN_LATER_MINUTES clock and then move to the quiet Later row."""
    busy = _busy_keys()
    data = collect_cached()
    busy |= _busy_keys()
    swiped = inbox.swipes()
    at = inbox.now()
    state_of = {i["key"]: inbox.swipe_state(i["key"], swiped, at)
                or (inbox.swipe_state(i["feed_key"], swiped, at) if i.get("feed_key") else "")
                for i in data["items"] + data.get("done", [])}
    # A report marked read stays read only until its task reports again (code review: Done cards are keyed by task).
    for d in data.get("done", []):
        row = swiped.get(d["key"]) or {}
        if state_of.get(d["key"]) == "dismissed" and row and inbox.parse_time(row.get("at")) < inbox.parse_time(d.get("at")):
            state_of[d["key"]] = ""
    live_all = [i for i in data["items"] if (i["key"], i["version"]) not in busy]
    # Needs you is the CoS list, item for item (older items leave "needs you",
    # and worker tasks never mix with CoS tasks): open worker questions, open CoS
    # rulings and go asks, and reminders that went out. Worker progress (a question that went with its default) goes
    # to Done for you, and a task whose only open item is the owner's follow-up step shows its report there. Follow-up
    # steps and due to-dos stay on the to-do list, and CoS's own chat asks stay in the CoS tab. `steps` and `later`
    # stay in the reply, empty, for apps up to 1.4.1.
    needs_keys = {i["key"] for i in inbox.needs_you({"items": live_all})}
    defaulted = [i for i in live_all if i.get("group") == "defaulted"]
    # Questions the owner answered: Done for you, with what the owner chose and by whom.
    answered = [i for i in data.get("answered", []) if (i["key"], i["version"]) not in busy]
    state_of.update({i["key"]: inbox.swipe_state(i["key"], swiped, at) for i in answered})
    shown_keys = needs_keys | {i["key"] for i in defaulted} | {i["key"] for i in answered}
    dismissed = [i for i in live_all + answered if state_of.get(i["key"]) == "dismissed" and i["key"] in shown_keys
                 and i["kind"] not in ("reminder", "nudge")]
    # A question the worker continues on by default stays in Needs you while its task is live, marked "Going with
    # (b) ..." with its options to change it. Once the task ends it moves to Done.
    going = [i for i in defaulted if i.get("task_live") and not state_of.get(i["key"])]
    asks = [phone_safe(api_item(i)) for i in live_all if i["key"] in needs_keys and not state_of.get(i["key"])] \
        + [going_safe(phone_safe(api_item(i))) for i in going]
    answers = answers_view()
    # No "Not in this list: ..." line under Needs you: its counts all live in the To-do section now. Every app version
    # prints `folded` when it is not blank, so the key stays, empty, and the empty state reads only "Nothing waiting
    # on you" and its subtitle. phone_folded() stays for the CLI and tests.
    folded = ""
    digest = hashlib.sha1(json.dumps([[a["key"], a["version"]] for a in asks] + [answers, folded], sort_keys=True,
                                     ensure_ascii=False).encode()).hexdigest()[:16]
    at_of = {i["key"]: str(i.get("at") or "") for i in data.get("done", []) + defaulted + answered}
    reports = [i for i in (api_item(d) for d in data.get("done", []) if not state_of.get(d["key"])) if shown_done(i)]
    went = [done_safe(phone_safe(api_item(i))) for i in defaulted
            if not i.get("task_live") and not state_of.get(i["key"])]
    chose = [phone_safe(api_item(i)) for i in answered if not state_of.get(i["key"])]
    done = sorted(reports + went + chose, key=lambda i: at_of.get(i["key"], ""), reverse=True)
    done, trimmed = bound_done(done, at_of, at)
    gone = []
    for i in dismissed:
        row = phone_safe(api_item(i))
        row["dismissed_at"] = str((swiped.get(i["key"]) or {}).get("at") or "")
        gone.append(row)
    # The To-do section: the owner's own open to-dos. One being closed from a device hides at once.
    todos = [t for t in inbox_todo.todos() if (t["key"], t["version"]) not in busy]
    view = {"protocol": protocol_version(PROTOCOL), "asks": asks, "steps": [], "done": done,
            "dismissed": gone, "todos": todos, "todos_error": inbox_todo.last_error(),
            # Apps up to 1.5.5 have no To-do section: they show these in the quiet Later row under Needs you.
            "later": inbox_todo.later_copy(todos), "later_line": inbox_todo.later_line(todos),
            "answers": answers, "folded": folded, "sent": inbox.sent_lately(), "generated_at": data["generated_at"]}
    # The one-section rule (inbox_cards.py): every card in exactly one section; a card that left every section with
    # no answer, dismiss, snooze or task end is kept in Done for you and logged. Sets the counts from what is shown.
    try:
        inbox_cards.reconcile(view, {
            "at": at, "busy": {inbox_cards.card_id(k) for k, _ in busy},
            "later": {k for k, s in state_of.items() if s == "later"},
            "terminal": set(data.get("terminal") or ()), "generated_at": data["generated_at"],
            "dismissed": {k for k, s in state_of.items() if s == "dismissed"} | {
                k for k, row in swiped.items() if k.startswith("k:") and row.get("state") == "dismissed"},
            "newer_question": set(data.get("newer_question") or ()),
            "aged": set(data.get("aged") or ()) | trimmed,
            "answered_by": {inbox_cards.card_id(i["key"]): i.get("answered_by") for i in answered}})
    except Exception as error:  # noqa: BLE001  the view still goes out; the rule is logged as not checked
        _note_once("cards", f"phone inbox: card check failed ({type(error).__name__})")
        view["counts"] = {"needs_you": len(asks), "done_for_you": len(done), "dismissed": len(gone), "todo": len(todos)}
    # The To-do count is the to-dos on its main view, never the "N more on your list" summary card.
    view["counts"]["todo"] = inbox_todo.count(view["todos"])
    view["counts"]["todo_more"] = next((t.get("more_count", 0) for t in view["todos"] if t["key"] == inbox_todo.MORE_KEY), 0)
    # The badge and the push count: cards that wait on the owner. "Going with default" cards sit in Needs you but
    # wait on nobody, so the section count (counts.needs_you) can be higher.
    view["counts"]["waiting"] = sum(1 for a in view["asks"] if a.get("group") != "defaulted")
    view["version"] = hashlib.sha1(json.dumps(
        [digest, [[d["key"], d["version"]] for d in view["done"]], [a["key"] for a in view["asks"]],
         [g["key"] for g in view["dismissed"]], [[t["key"], t["version"], t["age"]] for t in view["todos"]]],
        ensure_ascii=False).encode()).hexdigest()[:16]
    return view


# Done for you, bounded (a list of 100+ cards is too long to read): the last
# DONE_HOURS, newest first, at most DONE_SHOW cards. A "You answered" card whose task still runs always stays, so the owner can
# still change the answer, is placed first. Cards left out are reported to the card check as aged out, so it never "keeps" them.
DONE_HOURS = 48
DONE_SHOW = 30


def bound_done(done: list[dict[str, Any]], at_of: dict[str, str], at: datetime) -> tuple[list[dict[str, Any]], set[str]]:
    """(cards shown, card ids left out). A "You answered" card whose task still runs (its options can still redirect
    the worker) always stays, whatever its age; then the newest of the rest inside the window, up to DONE_SHOW."""
    cutoff = at - timedelta(hours=DONE_HOURS)
    live = [i for i in done if i.get("group") == "answered" and i.get("task_live") and i.get("options")]
    recent = [i for i in done if i not in live and inbox.parse_time(at_of.get(i["key"]) or "") >= cutoff]
    picked = {id(i) for i in live} | {id(i) for i in recent[:max(0, DONE_SHOW - len(live))]}
    keep = [i for i in done if id(i) in picked]
    dropped = {inbox_cards.card_id(str(i["key"])) for i in done if id(i) not in picked}
    return keep, dropped


def going_safe(item: dict[str, Any]) -> dict[str, Any]:
    """A question the worker continues on by default, as a Needs you card: still answerable, marked so."""
    item["group"], item["group_title"] = "defaulted", "Going with default"
    went = re.match(r"^The worker went on with its default(.*?)\. Your answer", str(item.get("note") or ""))
    item["note"] = (f"Going with{went.group(1) or ' its default'}: the worker carries on with it. "
                    "Tap another option to change it.")
    return item


def done_safe(item: dict[str, Any]) -> dict[str, Any]:
    """A question that went with its default, as a Done for you card: what the worker did, still changeable."""
    item["group"], item["group_title"] = "defaulted", "Went with default"
    return item


def phone_folded(data: dict[str, Any], items: list[dict[str, Any]]) -> str:
    """The folded line under Needs you: what lives elsewhere now, then the older and settled counts."""
    steps = sum(1 for i in items if inbox.is_step(i))
    todos = sum(1 for i in items if i.get("group") == "todo")
    cos = sum(1 for i in items if i.get("group") == "cos")
    parts = []
    if steps:
        parts.append(f"{steps} follow-up step{'s' if steps != 1 else ''} on your to-do list")
    if todos:
        parts.append(f"{todos} to-do{'s' if todos != 1 else ''} due today or yesterday on your list")
    if cos:
        parts.append(f"{cos} CoS chat ask{'s' if cos != 1 else ''} in the CoS tab")
    rest = inbox.folded_line(data["folded"])
    return ", ".join(p for p in parts + [rest] if p)


def settled_group(item: dict[str, Any]) -> bool:
    """A question that already went with its default: shown so the owner can change it, never counted as open."""
    return item.get("group") == "defaulted"


def settled_or_live(key: str, version: str) -> dict[str, Any] | None:
    """The live item for an answer. A worker question that went with its default while the owner was typing is answered on its
    "went with default" card: same task, same letters, so the owner's answer still reaches the worker as a steer (or a
    continuation). Any other changed item is refused as before."""
    pool = card_pool()
    item = pool.get(key)
    if item and item["version"] == version:
        why = inbox_cards.refusal(key, version, item)
        if not why:
            return item
        inbox.log(f"phone inbox: answer refused: {why}")
        return None
    if key.startswith("q:") and not item:
        settled = pool.get("g:" + key[2:])
        if settled and settled.get("source_version") == version:
            return settled
    # A late, replayed or mismatched answer never attaches to another card or a newer state of this one:
    # refused and logged, ids only.
    inbox.log(f"phone inbox: answer refused for {inbox_cards.card_id(key)} ({key.split(':', 1)[0]}:): "
              + ("its version changed" if item else "that card is not showing"))
    return None


def card_pool() -> dict[str, dict[str, Any]]:
    """Every answerable card by key, from the shared build (code review: find_live ran a whole uncached build per
    tap, outside the one-build lock, so a slow build timed the app out and the answer then landed anyway)."""
    data = collect_cached(wait=True)
    return {i["key"]: i for i in data["items"] + data.get("answered", [])}


def refusal_text(key: str) -> str:
    """The 409 line for an answer that was not applied: names what happened to the card when it is known."""
    cid = inbox_cards.card_id(key)
    for item in card_pool().values():
        if inbox_cards.card_id(item["key"]) == cid and item["key"] != key:
            if item["key"].startswith("a:"):
                return "You already answered this. Change it on its card in Done for you. Nothing was sent."
            return "This question changed. Check it and answer again. Nothing was sent."
    return "That ask changed or was answered. Nothing was sent."


def explicit_later() -> set[str]:
    """Steps an older app put off with its Later button (inbox.mark_later), never the seen clock."""
    try:
        return {k for k, v in inbox._later_state()["later"].items() if isinstance(v, dict)}
    except Exception:  # noqa: BLE001
        return set()


PHONE_FIELDS = ("summary", "situation", "body", "context", "ask", "title", "note", "state")


def phone_safe(item: dict[str, Any]) -> dict[str, Any]:
    """Every Needs-you card as the phone gets it: its real words, private workstreams included, with secret values masked
    (phone_console.phone_text: keys, private identifier values such as the street address or an account number, and
    sign-in codes). Options and actions keep working for every card."""
    item["sensitive"] = False
    for field in PHONE_FIELDS:
        if item.get(field):
            item[field] = phone_console.phone_text(str(item[field]))
    for o in item.get("options") or []:
        for field in ("label", "sentence", "body", "reason"):
            if o.get(field):
                o[field] = phone_console.phone_text(str(o[field]))
    for a in item.get("actions") or []:
        a["body"] = phone_console.phone_text(str(a.get("body") or ""))
    return item


def shown_done(item: dict[str, Any]) -> bool:
    """A Done for you report as the phone shows it: every workstream, private ones included, with its
    text masked for secret values only."""
    for field in ("title", "situation", "body", "summary", "context", "ask"):
        item[field] = phone_console.phone_text(str(item.get(field) or ""))
    return True


WAITING_LINES = 6


def _generic(item: dict[str, Any]) -> bool:
    """A card whose words stay off the notification: only one
    whose text cannot be checked (the identifier list exists but is unreadable). Topic words such as a bank or a
    mortgage stay; secret values are masked by phone_console.phone_text before any line is built."""
    words = " ".join(str(item.get(k) or "") for k in ("summary", "situation", "workstream_name"))
    try:
        return phone_console.phone_text(words) == phone_console.WITHHELD_TEXT
    except Exception:  # noqa: BLE001
        return True


def push_name(item: dict[str, Any] | None) -> str:
    """The workstream name a Later return push may show: "" for a private or sensitive card."""
    if not item or _generic(item):
        return ""
    return str(item.get("workstream_name") or "")


def push_line(item: dict[str, Any] | None) -> str:
    """The Later return push's words for this card: its ask in one line, or "" when the card is sensitive."""
    if not item or _generic(item):
        return ""
    return _short(fmt_you(phone_console.phone_text(ask_line(item))), 90)


def fmt_you(text: str) -> str:
    import inbox_format  # noqa: PLC0415
    return inbox_format.second_person(text)


def _short(text: str, limit: int = 90) -> str:
    text = inbox.plain(re.sub(r"\*\*|__", "", str(text or "")))
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


def generic_line(item: dict[str, Any]) -> str:
    """A sensitive card's notification line: its workstream's name, or no name at all when that is private."""
    name = str(item.get("workstream_name") or "")
    return f"{name} needs you" if name else "A task needs you"


def waiting_summary() -> dict[str, Any]:
    """What the ongoing Switchboard notification says: one item: its name and ask as the title, a one-line summary and the
    recommended pick as the text, with Open, Later 3h and the pick as actions; several: "Needs you: N" with one line
    each; none: "All clear · connected". A sensitive card says only "<workstream> needs you". The app keeps every
    action behind its lock; `recommended` is offered only when the pick needs no typing and is not the owner's own
    step."""
    try:
        view = inbox_view_fast(budget=3.0)
    except Exception:  # noqa: BLE001  the notification keeps its last words (InboxBusy included)
        return {}
    items = [i for i in view["asks"] + view["steps"] if not settled_group(i)]
    if not items:
        return {"count": 0, "title": "All clear · connected", "text": "", "lines": [], "key": "", "version": "",
                "recommended": None}
    lines = []
    for i in items[:WAITING_LINES]:
        name = i.get("workstream_name") or "switchboard"
        lines.append(generic_line(i) if _generic(i) else f"{name}: {_short(fmt_you(ask_line(i)), 80)}")
    if len(items) > WAITING_LINES:
        lines.append(f"and {len(items) - WAITING_LINES} more")
    if len(items) > 1:
        return {"count": len(items), "title": f"Needs you: {len(items)}", "text": " · ".join(lines[:2]),
                "lines": lines, "key": "", "version": "", "recommended": None}
    one = items[0]
    name = one.get("workstream_name") or "switchboard"
    if _generic(one):
        return {"count": 1, "title": generic_line(one), "text": "Open Switchboard to see it.", "lines": lines,
                "key": one["key"], "version": one["version"], "recommended": None}
    pick = next((o for o in one["options"] if o.get("lean")), None) or \
        next((o for o in one["options"] if o.get("default")), None)
    text = _short(one.get("situation") or "", 110)
    if pick:
        text = (text + " · " if text else "") + f"Recommended: {_short(pick['label'], 50)}"
    recommended = {"letter": pick["letter"], "label": _short(pick["label"], 40)} \
        if pick and not pick.get("owner_only") else None
    return {"count": 1, "title": f"{name}: {_short(fmt_you(ask_line(one)), 70)}", "text": text, "lines": lines,
            "key": one["key"], "version": one["version"], "recommended": recommended}


ECHO_ANSWER_MAX = 1200   # the owner's answer reaches CoS whole (it used to be cut at 300 mid-word)


def echo_safe(text: str, limit: int = 300) -> str:
    """Worker or app text inside an [INBOX ANSWER] line: one line, no bracketed callback tags, no line markers."""
    text = re.sub(r"\s*⏎\s*|[\r\n]+", " ", str(text or ""))
    # No brackets at all (security review: one pass of tag removal can be nested around), so no callback tag forms.
    text = text.translate(str.maketrans({"[": "(", "]": ")", "<": "(", ">": ")"}))
    return " ".join(text.split())[:limit]


def image_ids(body: dict[str, Any]) -> list[str]:
    raw = body.get("images")
    return [str(i) for i in raw if isinstance(i, str)][:10] if isinstance(raw, list) else []


def echo(item: dict[str, Any], answer: str, images: list[str], paths: list[str], tell: bool = True) -> None:
    """The send in the CoS chat and, batched, as an [INBOX ANSWER] line in CoS (inbox_echo.py). Never fails a send.
    Swipes and Later show in the chat only (tell=False): nothing was sent, so CoS has nothing to act on."""
    name = "A private task" if _generic(item) else echo_safe(str(item.get("workstream_name") or "switchboard"))
    paths = [echo_safe(line) for line in paths]
    title = echo_safe(ask_line(item) or str(item.get("summary") or "")) if name != "A private task" else "its question"
    answer = echo_safe(answer, ECHO_ANSWER_MAX)
    if grant_text(title):
        title = "its question"
    if grant_text(answer):
        answer = "an answer that names a grant (see the Inbox)"
    tell = tell and not inbox.tells_cos(item)     # that answer already went to CoS as a message, whole
    try:
        inbox_echo.record(name, title, answer, images, paths, tell_cos=tell)
    except Exception as error:  # noqa: BLE001
        _note_once("echo", f"phone inbox: echo not recorded ({type(error).__name__})")


def code_answer(item: dict[str, Any], text: str, has_images: bool, client_id: str) -> tuple[int, dict[str, Any]]:
    """A code typed on a code card (ask-cos.sh --code). The code goes to
    signin_code.py's one-time hand-off outside Dropbox; the steer, the job, the echo and every log carry only "the code
    for <site> is ready". Refused once the window closed, when the worker has stopped, or with an image."""
    try:
        import signin_code  # noqa: PLC0415  optional: the code hand-off is not part of every install
    except ImportError:
        return 400, {"state": "refused", "text": "Code cards are not set up on this install. Nothing was sent."}
    code = item.get("code") or {}
    site = str(code.get("site") or "")
    if has_images:
        return 400, {"state": "refused", "text": "A code card takes the code only. Nothing was sent."}
    if not code.get("open") or inbox.parse_time(code.get("expires_at")) <= inbox.now():
        return 409, {"state": "gone", "text": f"The code window for {site} closed. Nothing was sent; the worker asks "
                                              "again if it still needs one."}
    if item.get("continues"):
        return 409, {"state": "gone", "text": "That worker has stopped, so the code was not sent."}
    put = signin_code.put(str(item.get("task_id") or ""), str(item.get("qid") or ""), text, site=site, via="phone-inbox")
    if not put["ok"]:
        return 400, {"state": "refused", "text": f"Not sent: {put['why']}."}
    out = start_answer(item, action="send", reply=put["line"], label=f"Code for {site} (hidden)", client_id=client_id,
                       echo_answer=f"Code for {site} sent to the worker (hidden)")
    return (202 if out["state"] == "accepted" else 409), out


def start_answer(item: dict[str, Any], *, action: str, reply: str = "", record_only: bool = False,
                 label: str = "", client_id: str = "", echo_answer: str = "", echo_images: list[str] | None = None,
                 echo_paths: list[str] | None = None) -> dict[str, Any]:
    """Accept an answer (or a dismiss) and deliver it in the background. Refuses a second answer to the same ask; the
    same client id again (the app retrying after a slow reply) gets its first job back, never a second send."""
    with _lock:
        again = next((j for j in _jobs.values() if client_id and j.get("client_id") == client_id), None)
        if again:
            return {"state": "accepted", "id": again["id"], "again": True}
        # One answer per ask and version, from either device: a second tap while the first is sending, or after it
        # went through while the ledger still lags, is refused (code review).
        if any(j["key"] == item["key"] and (j["state"] == "sending" or j.get("version") == item["version"])
               and _answered(j) for j in _jobs.values()):
            return {"state": "busy", "text": "That ask was already answered. Nothing more was sent."}
        who = item.get("workstream_name") or "the worker"
        job = {"id": secrets.token_urlsafe(9), "key": item["key"], "version": item["version"], "state": "sending",
               "at": time.time(), "client_id": client_id,
               "workstream_name": item.get("workstream_name") or "", "label": label,
               "text": (f"Sent: closing the step for {who}." if action == "dismiss"
                        else f"Sent to {who}: {label}. Delivering…")}
        _jobs[job["id"]] = job
        done = [k for k, j in _jobs.items() if j["state"] != "sending"]
        while len(_jobs) > JOBS_MAX and done:
            oldest = min(done, key=lambda k: _jobs[k]["at"])
            done.remove(oldest)
            _jobs.pop(oldest)
        _save_jobs()

    def run() -> None:
        started = time.time()
        try:
            if action == "dismiss":
                out = inbox.dismiss(item, via="phone-inbox")
                text = (f"Closed as done: {item['workstream_name']}." if out["ok"]
                        else f"Not closed: {inbox.plain(out['message'])}")
            else:
                out = inbox.deliver(item, reply, record_only=record_only, via="phone-inbox", label=label)
                message = inbox.plain(out["message"])
                if item.get("kind") in ("reminder", "nudge"):   # the to-do list or the nudge ledger answers, no worker
                    text = f"{message} {inbox.plain(item.get('summary') or '')}".strip() if out["ok"] \
                        else f"Not done: {message}"
                elif not out["ok"]:
                    text = f"Not delivered to {item['workstream_name']}: {message}"
                elif "queued" in str(out.get("state") or ""):
                    text = f"Queued for {item['workstream_name']}: {label}. It reaches the worker when it starts."
                elif record_only:
                    text = f"Recorded for {item['workstream_name']}: {label}."
                else:
                    text = f"Delivered to {item['workstream_name']}: {label}."
        except Exception as error:  # noqa: BLE001  the app gets a line, never a hung "sending"
            out, text = {"ok": False}, f"Not delivered: {type(error).__name__}"
        with _lock:
            # A steer that timed out may still land (code review): "unconfirmed" keeps the ask hidden and refuses a
            # second send for SENT_HIDE_S, as _answered() intends.
            job.update(state="sent" if out.get("ok") else "failed", text=text,
                       unconfirmed=out.get("state") == "unconfirmed")
            _save_jobs()
        if out.get("ok") and item.get("kind") != "session":
            echo(item, echo_answer or label or "Done", echo_images or [], echo_paths or [])
        inbox.log(f"phone inbox: answer {'delivered' if out.get('ok') else 'failed'} in {int((time.time() - started) * 1000)} ms")
    threading.Thread(target=run, name="inbox-answer", daemon=True).start()
    return {"state": "accepted", "id": job["id"]}


def start_todo(item: dict[str, Any], action: str, client_id: str) -> dict[str, Any]:
    """Close (action "done") or add (action "add") one of the owner's to-dos in the background, as an answer job: the
    app reads its outcome in `answers`, a restart reads it as not confirmed, and the same client id never acts twice.
    Logged in inbox.log by id only, and echoed in the CoS chat (not as a callback: CoS has nothing to act on)."""
    title = str(item.get("title") or "")
    shown_title = phone_console.redact(title, limit=200)   # the job line reaches both devices and answer-jobs.json
    with _lock:
        again = next((j for j in _jobs.values() if client_id and j.get("client_id") == client_id), None)
        if again:
            return {"state": "accepted", "id": again["id"], "again": True}
        # One Done per to-do and version, also after it went through while the list still lags (code review).
        if any(j["key"] == item["key"] and (j["state"] == "sending" or j.get("version") == item["version"])
               and _answered(j) for j in _jobs.values()):
            return {"state": "busy", "text": "That to-do is already being updated."}
        job = {"id": secrets.token_urlsafe(9), "key": item["key"], "version": item["version"], "state": "sending",
               "at": time.time(), "client_id": client_id, "workstream_name": "To-do",
               "label": "Done" if action == "done" else "Add",
               "text": (f"Marking done: {shown_title}" if action == "done" else f"Adding to your to-do list: {shown_title}")[:200]}
        _jobs[job["id"]] = job
        finished = [k for k, j in _jobs.items() if j["state"] != "sending"]
        while len(_jobs) > JOBS_MAX and finished:
            oldest = min(finished, key=lambda k: _jobs[k]["at"])
            finished.remove(oldest)
            _jobs.pop(oldest)
        _save_jobs()

    def run() -> None:
        started = time.time()
        try:
            out = inbox_todo.complete(item, "phone-inbox") if action == "done" else inbox_todo.add(title, "phone-inbox")
        except Exception as error:  # noqa: BLE001  the app gets a line, never a hung "sending"
            out = {"ok": False, "message": type(error).__name__}
        if action == "done":
            text = f"Done: {shown_title}" if out["ok"] else f"Not marked done: {inbox.plain(out['message'])}"
        else:
            text = f"Added: {shown_title}" if out["ok"] and not str(out.get("message")).startswith("Already") \
                else (f"Already on your list: {shown_title}" if out["ok"] else "Not added: " + inbox.plain(
                    phone_console.redact(str(out["message"]), limit=200)))
        with _lock:
            job.update(state="sent" if out.get("ok") else "failed", text=text[:200])
            _save_jobs()
        if out.get("ok"):
            echo(item, "Marked the to-do done" if action == "done" else "Added to the to-do list", [], [], tell=False)
        ref = str(item.get("todo_id") or out.get("id") or "")[:8]
        inbox.log(f"phone inbox: to-do {action} {ref} {'ok' if out.get('ok') else 'failed'} in "
                  f"{int((time.time() - started) * 1000)} ms")
    threading.Thread(target=run, name="inbox-todo", daemon=True).start()
    return {"state": "accepted", "id": job["id"]}


# --- new worker from the phone (a "+" button on the Workers tab opens a new worker) ---------------------------------
# One request runs router-dispatch.sh --origin cos, exactly as CoS dispatches, so the queue, the worker cap, the guards
# and the report back to CoS all apply. Paired devices only (the page gates), the app asks for a confirm and needs to
# be unlocked, at most LAUNCH_PER_HOUR an hour (kept in the private folder), each launch logged without its brief, and
# lines that carry a grant only the owner's own words in CoS can give are refused.

LAUNCH_PER_HOUR = 5
BRIEF_MAX = 4000
_launches: dict[str, dict[str, Any]] = {}
_launch_lock = threading.Lock()
# A header-shaped line that grants something (a browser, a workstream, a guardrail or push exception) or a switch.
GRANT_LINE = re.compile(
    r"^\s*(?:[>*\-#]\s*)*(?:browser|workstream|grant(?:ed)?|approv\w*|owner[\s-]*named|rule[\s-]*\d+\w*|"
    r"force[\s-]*push\w*|allow\w*|permission\w*|override\w*|exception)\b[^:\n]{0,60}:", re.I | re.M)
GRANT_WORDS = re.compile(
    r"owner[\s-]*named|force[\s-]*push|--force\b|--no-verify\b|rule[\s-]*14\s*grant|SWITCHBOARD_[A-Z0-9_]+\s*=|"
    r"\bworkstream\s*:|\bbrowser\s*:|\bgrant\s*:|"   # anywhere: dispatch.py reads a Workstream: line mid-text too
    r"\[(?:ROUTER REPORT|WORKSPACE REPORT|WORKER QUESTION|NEXT-UP AUTOPOST|PHONE PUSH FLUSH)\]", re.I)


LINE_BREAKS = re.compile("[\r\x0b\x0c\x85\u2028\u2029]")


def phone_text(text: str) -> str:
    """Text from a device with every kind of line break as a plain newline, so a line the checks see is the line the
    router, the guards and the worker see."""
    return LINE_BREAKS.sub("\n", text.replace("\r\n", "\n"))


def grant_text(text: str) -> bool:
    """True when the text carries a grant, a switch or a directive, also after Unicode folding (full-width letters,
    zero-width and other format characters, lookalike hyphens): security review."""
    import unicodedata  # noqa: PLC0415
    # The phone's " ⏎ " marker stands for a new line (review): "ok ⏎ Approved: deploy" must be read
    # as a line that starts with "Approved:", the way the worker would read it.
    plain = phone_text(text).replace("\u23ce", "\n")
    folded = "".join(c for c in unicodedata.normalize("NFKC", plain) if unicodedata.category(c) != "Cf")
    folded = re.sub("[\u2010-\u2015\u2212\u00ad]", "-", folded)
    folded = re.sub("[\u00a0\u2000-\u200a\u202f\u205f\u3000]", " ", folded)
    return any(r.search(t) for r in (GRANT_LINE, GRANT_WORDS) for t in (plain, folded, " ".join(folded.split())))


def launch_refusal(brief: str) -> str:
    """Why a brief from the phone is refused, or ''. Grants and switches need the owner's own words in CoS."""
    if not brief.strip():
        return "Write what the worker should do."
    if len(brief) > BRIEF_MAX:
        return f"The brief is too long (at most {BRIEF_MAX} characters)."
    if grant_text(brief):
        return ("This brief has a line that grants something (a browser, a workstream, a guardrail or push exception). "
                "Those need your words in CoS. Pick the workstream with the picker and leave grants out.")
    return ""


def launch_workstreams() -> list[dict[str, str]]:
    """Active, non-private workstreams for the picker, by emoji and name."""
    base = phone_console.root()
    try:
        private = phone_console.private_slugs(base)
    except Exception:
        return []   # a privacy list that cannot be read hides the picker, never shows a private name
    out = []
    for cfg in sorted((base / "workstreams").glob("*/config.yaml")):
        slug = cfg.parent.name
        if slug.startswith(("_", ".")) or slug in private:
            continue
        text = cfg.read_text(encoding="utf-8", errors="replace")
        status = re.search(r"^status:\s*['\"]?([\w-]+)", text, re.M)
        if status and status.group(1).lower() in ("done", "cancelled", "closed", "archived", "resolved", "paused"):
            continue
        title = _emoji(slug)
        try:
            import owner_tabs  # noqa: PLC0415
            name = owner_tabs.owner_name(slug, base)
        except Exception:
            name = slug.replace("-", " ").title()
        out.append({"slug": slug, "emoji": title, "name": name})
    return out


def _launch_times() -> list[float]:
    data = _read("phone-launches.json", [])
    cutoff = time.time() - 3600
    return [float(t) for t in (data if isinstance(data, list) else []) if isinstance(t, (int, float)) and t > cutoff]


def launch_prompt(brief: str, slug: str, device: str, images: list[str] | None = None) -> str:
    """The router prompt for a phone launch. Browser: none (security review): a brief from a device never inherits
    the signed-in browser through the web-step trigger. Attached images follow the brief, one server-made line each
    (the brief was checked for grants; these lines carry only a path the server chose), so the worker can Read them."""
    attached = ("\n\n" + "\n".join(images)) if images else ""
    return ((f"Workstream: {slug}\n" if slug else "") + "Browser: none\n" + phone_text(brief).strip() + attached +
            f"\n\n(Started from the Switchboard app on the {device or 'phone'}.)")


def start_launch(brief: str, slug: str, device: str, images: list[str] | None = None) -> dict[str, Any]:
    why = launch_refusal(brief)
    if why:
        return {"state": "refused", "text": why}
    picked = None
    if slug:
        picked = next((w for w in launch_workstreams() if w["slug"] == slug), None)
        if not picked:
            return {"state": "refused", "text": "That workstream is not one the phone can start."}
    with _launch_lock:
        times = _launch_times()
        if len(times) >= LAUNCH_PER_HOUR:
            return {"state": "limited", "text": f"{LAUNCH_PER_HOUR} workers were started from the phone in the last "
                                                f"hour. Try again later or ask CoS."}
        _write("phone-launches.json", times + [time.time()])
        job = {"id": secrets.token_urlsafe(9), "state": "starting", "at": time.time(),
               "emoji": picked["emoji"] if picked else "✨", "name": picked["name"] if picked else "New worker",
               "text": "Starting…"}
        _launches[job["id"]] = job
        while len(_launches) > 10:
            _launches.pop(min(_launches, key=lambda k: _launches[k]["at"]))
    inbox.log(f"phone launch: {slug or 'auto'} from {device or 'a paired device'}")   # never the brief
    # Browser: none (security review): a brief from a device never inherits the signed-in browser through the
    # web-step trigger; a worker that needs one asks CoS, and the owner says so there.
    prompt = launch_prompt(brief, slug, device, images)

    def run() -> None:
        state, text = "failed", "The router did not answer."
        if os.environ.get("INBOX_DRY_RUN") == "1":
            state, text = "started", f"dry run: would start {job['name']}"
        else:
            cmd = ["bash", str(inbox.root() / "system" / "scripts" / "router-dispatch.sh"), "--origin", "cos", prompt]
            try:
                # bounded_run: a plain subprocess.run timeout could leave this thread, and the
                # job's "starting" that blocks every code restart, waiting on dispatch.py for good.
                status_run, proc = bounded_run.run_status(cmd, 180, cwd=str(inbox.root()))
                if proc is None:
                    raise subprocess.TimeoutExpired(cmd, 180) if status_run == "timeout" else OSError("no start")
                result: dict[str, Any] = {}
                for line in reversed((proc.stdout or "").strip().splitlines()):
                    try:
                        result = json.loads(line)
                        break
                    except ValueError:
                        continue
                message = str(result.get("message") or "")
                ok = proc.returncode == 0 and bool(result) and str(result.get("status") or "") not in ("rejected", "failed", "error")
                state = "started" if ok else "failed"
                text = inbox.plain(phone_console.redact(message))[:300] or ("Started." if ok else "Not started.")
            except (OSError, subprocess.TimeoutExpired) as error:
                text = f"Not started: {type(error).__name__}"
        with _launch_lock:
            job.update(state=state, text=text)
        inbox.log(f"phone launch: {state}")
    threading.Thread(target=run, name="phone-launch", daemon=True).start()
    return {"state": "accepted", "id": job["id"]}


def launches_view() -> list[dict[str, Any]]:
    """Phone launches of the last 30 minutes, newest first, for the Workers list until their tab shows up."""
    cutoff = time.time() - 1800
    with _launch_lock:
        rows = sorted((j for j in _launches.values() if j["at"] > cutoff), key=lambda j: j["at"], reverse=True)
        return [{k: j[k] for k in ("id", "state", "emoji", "name", "text")} for j in rows]


def workers_and_launches() -> dict[str, Any]:
    """/api/workers: every wmux tab (`workers`), phone launches, and from protocol 11 the Running, Finished and Queue
    lists (phone_workers). The app computes elapsed and remaining time itself, so the version moves
    only when a list changes, never once a minute."""
    data = phone_console.workers_view()
    launches = launches_view()
    data["launches"] = launches
    try:
        lists = phone_workers.latest(data.get("workers") or [])
    except Exception as error:  # noqa: BLE001
        inbox.log(f"phone workers: {type(error).__name__}")
        lists = {}
    for key in ("running", "finished", "queue", "cap"):
        if key in lists:
            data[key] = lists[key]
    extra = {k: lists.get(k) for k in ("running", "finished", "queue")}
    data["version"] = hashlib.sha1((data.get("version", "") + json.dumps([launches, extra], sort_keys=True,
                                                                          ensure_ascii=False)).encode()).hexdigest()[:16]
    return data


def warm_workers() -> None:
    """At start, in the background: the kept Workers lists from disk, the wmux tab read (about 1.4 s cold) and the
    first rebuild, so the first /api/workers after a code restart answers from memory."""
    def run() -> None:
        try:
            workers_and_launches()
        except Exception as error:  # noqa: BLE001  the first request builds instead
            inbox.log(f"phone workers: warm-up failed ({type(error).__name__})")
    threading.Thread(target=run, name="phone-workers-warm", daemon=True).start()


# --- rendering -----------------------------------------------------------------------------------------------------

def _int(raw: Any, default: int) -> int:
    try:
        return max(1, min(int(raw), 400))
    except (TypeError, ValueError):
        return default


def esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


CSS = """
:root{--bg:#f6f5f2;--card:#fff;--ink:#1c1b19;--muted:#6b6862;--line:#e4e1db;--accent:#1f5f8b;--lean:#2f7d4f;
--def:#8a5a00;--warn:#a33b2b;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
@media (prefers-color-scheme:dark){:root{--bg:#161514;--card:#201f1d;--ink:#eeebe6;--muted:#a39f97;--line:#34322e;
--accent:#7fb7de;--lean:#7ccf9c;--def:#e3b25c;--warn:#f08b7a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-size:16px;line-height:1.4}
main{max-width:560px;margin:0 auto;padding:12px 12px 40px}
header{display:flex;justify-content:space-between;align-items:baseline;padding:4px 2px 10px}
header h1{font-size:18px;margin:0}header a,header span{color:var(--muted);font-size:13px;text-decoration:none}
.flash{border-radius:10px;padding:10px 12px;margin:0 0 12px;background:var(--card);border:1px solid var(--line)}
.flash.ok{border-color:var(--lean)}.flash.bad{border-color:var(--warn)}
h2.section{font-size:13px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:18px 2px 8px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin:0 0 12px}
.ws{font-size:12px;color:var(--muted);margin:0 0 4px;display:flex;gap:6px;align-items:center}
.kind{border:1px solid var(--line);border-radius:999px;padding:0 7px;font-size:11px}
.summary{font-size:17px;font-weight:650;margin:0 0 12px;line-height:1.3}
.options{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px}
.opt{display:block;border:1px solid var(--line);border-radius:12px;padding:10px 12px;color:inherit;text-decoration:none}
.opt:active{background:var(--bg)}.opt.lean{border-color:var(--lean)}.opt.default{border-color:var(--def)}
.opt .top{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}
.letter{font-weight:700;color:var(--accent);min-width:1.1em}.label{font-weight:650}
.badge{font-size:11px;font-weight:650;border-radius:999px;padding:1px 7px;color:#fff}
.badge.lean{background:var(--lean)}.badge.default{background:var(--def)}
.sentence{display:block;margin:4px 0 6px 1.6em;color:var(--ink)}
.sends{display:block;margin-left:1.6em;font-size:12px;color:var(--muted)}
.sends code{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:var(--ink);word-break:break-word}
details{margin-top:10px}summary{cursor:pointer;color:var(--muted);font-size:13px}
details p{margin:6px 0;font-size:14px}.ctx a{color:var(--accent)}
textarea{width:100%;min-height:80px;font:inherit;border:1px solid var(--line);border-radius:10px;padding:8px;
background:var(--bg);color:var(--ink)}
button,.btn{font:inherit;font-weight:650;border:0;border-radius:10px;padding:12px 16px;background:var(--accent);
color:#fff;text-decoration:none;display:inline-block}
.btn.secondary{background:transparent;color:var(--muted);border:1px solid var(--line)}
.row{display:flex;gap:10px;margin-top:14px}.folded{color:var(--muted);font-size:13px;margin:16px 2px}
.empty{color:var(--muted);text-align:center;padding:30px 0}
input.code{font:inherit;font-size:22px;letter-spacing:.15em;width:100%;padding:10px;border-radius:10px;
border:1px solid var(--line);background:var(--bg);color:var(--ink)}
.reply{border:1px dashed var(--line);border-radius:10px;padding:10px;margin:10px 0;font-family:ui-monospace,Consolas,monospace;
font-size:14px;word-break:break-word}
"""


def page(title: str, body: str, *, refresh: bool = False, inline_css: bool = False) -> bytes:
    head = '<meta http-equiv="refresh" content="120">' if refresh else ""
    style = f"<style>{CSS}</style>" if inline_css else '<link rel="stylesheet" href="/app.css">'
    doc = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
           f'content="width=device-width,initial-scale=1"><meta name="referrer" content="same-origin">{head}'
           f"<title>{esc(title)}</title>{style}</head><body><main>{body}</main></body></html>")
    return doc.encode("utf-8")


def effect(item: dict[str, Any], option: dict[str, Any]) -> str:
    return inbox.option_effect(item, option)


def card(item: dict[str, Any], number: int, *, live: bool = True) -> str:
    opts = []
    for opt in item["options"]:
        cls = " ".join(c for c, on in (("lean", opt["lean"]), ("default", opt["default"])) if on)
        badges = "".join(f'<span class="badge {c}">{c.capitalize()}</span>'
                         for c, on in (("default", opt["default"]), ("lean", opt["lean"])) if on)
        href = (f"/confirm?k={esc(quote(item['key'], safe=''))}&amp;v={esc(item['version'])}&amp;o={opt['letter']}"
                if live else "#")
        opts.append(
            f'<li><a class="opt {cls}" href="{href}"><span class="top"><span class="letter">{number}{opt["letter"]}</span>'
            f'<span class="label">{esc(opt["label"])}</span>{badges}</span>'
            f'<span class="sentence">{esc(opt["sentence"])}</span>'
            f'<span class="sends">Sends <code>{esc(opt["reply"])}</code> · {esc(effect(item, opt))}</span></a></li>')
    # Note, compare and artifact links become anchors; the app opens them in its own viewer.
    ctx = [f"<p>{phone_console.linkify(esc(item['context']))}</p>"] if item.get("context") else []
    ctx.append(f"<p>{esc(item['kind'].capitalize())} · {esc(item['age'])} · {esc(item['state'])}</p>")
    if item.get("tab"):
        console = f"https://{esc(tailnet_host())}/" if tailnet_host() else ""
        link = f' · <a href="{console}">Open the wmux console</a>' if console and live else ""
        ctx.append(f"<p>Tab: {esc(item['tab'])}{link}</p>")
    if item.get("note"):
        ctx.append(f"<p>{phone_console.linkify(esc(item['note']))}</p>")
    other = ""
    if live:
        other = (f'<details><summary>Other answer…</summary><form method="post" action="/confirm">'
                 f'<input type="hidden" name="k" value="{esc(item["key"])}"><input type="hidden" name="v" value="{esc(item["version"])}"><textarea name="text" maxlength="2000" '
                 f'placeholder="Your answer, in your words"></textarea><div class="row"><button>Review</button></div>'
                 f"</form></details>")
    else:
        other = "<details><summary>Other answer…</summary></details>"
    if item["kind"] == "followup":
        # A step already done closes from the card, after a confirm screen.
        href = (f"/dismiss?k={esc(quote(item['key'], safe=''))}&amp;v={esc(item['version'])}" if live else "#")
        other += f'<div class="row"><a class="btn secondary" href="{href}">Dismiss, it is done</a></div>'
    return (f'<article class="card"><p class="ws"><span>{esc(item["workstream_name"])}</span>'
            f'<span class="kind">{esc(item["kind"])}</span><span>{esc(item["age"])}</span></p>'
            f'<h3 class="summary">{esc(item["summary"])}</h3><ol class="options">{"".join(opts)}</ol>{other}'
            f'<details class="ctx"><summary>Context</summary>{"".join(ctx)}</details></article>')


def inbox_body(data: dict[str, Any], *, flash: str = "", flash_ok: bool = True, live: bool = True) -> str:
    asks = inbox.needs_you(data)     # the same live asks as the CoS list and Switchboard
    steps = [i for i in data["items"] if inbox.is_step(i)]
    stamp = inbox.pt_label(inbox.parse_time(data["generated_at"]))
    parts = [f'<header><h1>Waiting on you</h1><span>{esc(stamp)} · <a href="/">Refresh</a></span></header>']
    if flash:
        parts.append(f'<p class="flash {"ok" if flash_ok else "bad"}">{esc(flash)}</p>')
    parts.append(f'<h2 class="section">{len(asks)} live ask{"s" if len(asks) != 1 else ""}</h2>')
    if not asks:
        parts.append('<p class="empty">Nothing is waiting on you.</p>')
    parts += [card(item, n, live=live) for n, item in enumerate(asks, 1)]
    if steps:
        inner = "".join(card(item, n, live=live) for n, item in enumerate(steps, len(asks) + 1))
        parts.append(f'<details><summary>Your follow-up steps ({len(steps)}), also on your to-do list</summary>{inner}</details>')
    folded = inbox.folded_line(data["folded"])
    if folded:
        parts.append(f'<p class="folded">Folded: {esc(folded)}.</p>')
    sent = inbox.sent_lately()
    if sent:
        rows = "".join(f"<p>{esc(line)}</p>" for line in sent)
        parts.append(f'<details class="ctx"><summary>Sent in the last day ({len(sent)})</summary>{rows}</details>')
    return "".join(parts)


def confirm_body(item: dict[str, Any], label: str, reply: str, what: str, token: str) -> str:
    return (f'<header><h1>Send this?</h1><span><a href="/">Back</a></span></header>'
            f'<article class="card"><p class="ws"><span>{esc(item["workstream_name"])}</span>'
            f'<span class="kind">{esc(item["kind"])}</span></p><h3 class="summary">{esc(item["summary"])}</h3>'
            f'<p><b>{esc(label)}</b></p><p>Exact reply:</p><div class="reply">{esc(reply)}</div>'
            f'<p>{esc(what[:1].upper() + what[1:])}.</p>'
            f'<form method="post" action="/send"><input type="hidden" name="token" value="{esc(token)}">'
            f'<div class="row"><button>Send</button><a class="btn secondary" href="/">Cancel</a></div></form></article>')


def dismiss_body(item: dict[str, Any], token: str) -> str:
    return (f'<header><h1>Dismiss this step?</h1><span><a href="/">Back</a></span></header>'
            f'<article class="card"><p class="ws"><span>{esc(item["workstream_name"])}</span>'
            f'<span class="kind">{esc(item["kind"])}</span></p><h3 class="summary">{esc(item["summary"])}</h3>'
            f'<p>This closes the step as done: it leaves this page, the CoS list and CoS Review, and its to-do closes. '
            f'Nothing is sent to a worker.</p>'
            f'<form method="post" action="/send"><input type="hidden" name="token" value="{esc(token)}">'
            f'<div class="row"><button>Dismiss</button><a class="btn secondary" href="/">Cancel</a></div></form></article>')


def clean_code(raw: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(raw or "").upper())[:8]


def pair_body(message: str = "", code: str = "") -> str:
    """The pair form. With `code` (from the laptop's QR code or one-time link) the code is filled in, so pairing is
    one tap on Pair and nothing is typed. The POST, its Origin check and the 5-try limit stay as they were."""
    note = f'<p class="flash bad">{esc(message)}</p>' if message else ""
    code = clean_code(code)
    shown = f"{code[:4]}-{code[4:]}" if len(code) == 8 else code
    lead = ("<p>The code from the laptop is filled in. Check it matches the laptop, then tap Pair.</p>" if code else
            "<p>Type the code that <code>inbox_server.py pair</code> shows on the laptop.</p>")
    return ('<header><h1>Pair this phone</h1></header>' + note +
            f'<article class="card">{lead}'
            '<form method="post" action="/pair"><input class="code" name="code" autocomplete="one-time-code" '
            f'autocapitalize="characters" value="{esc(shown)}"><div class="row"><button>Pair</button></div></form>'
            '</article>')


# --- the server ----------------------------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "switchboard-inbox"
    sys_version = ""
    timeout = 75   # an idle local connection never holds a thread for long (held polls end at WAIT_MAX seconds)

    def log_message(self, fmt: str, *args: Any) -> None:  # no request lines (they name items); errors only
        return

    def handle_one_request(self) -> None:
        """Each request is timed while it runs, so the stall guard can name one that never ends."""
        key = threading.get_ident()
        INFLIGHT[key] = [time.monotonic(), "?"]   # monotonic: a wall-clock jump never makes a request look stuck
        try:
            super().handle_one_request()
        finally:
            INFLIGHT.pop(key, None)

    def parse_request(self) -> bool:
        ok = super().parse_request()
        entry = INFLIGHT.get(threading.get_ident())
        if entry is not None:
            entry[1] = urlsplit(self.path or "").path[:40]   # the route only, never a query
        return ok

    # -- responses
    def send_bytes(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8",
                   extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        is_json = ctype.startswith("application/json")
        if (extra or {}).get("Content-Encoding") != "gzip" and len(body) > (GZIP_JSON_MIN if is_json else GZIP_MIN) and \
                "gzip" in (self.headers.get("Accept-Encoding") or "").lower() and (is_json or ctype.startswith("text/")):
            body = gzip.compress(body, 6)   # a 15 MB review page on mobile data
            extra = dict(extra or {})
            extra.update({"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
        self.send_header("Content-Length", str(len(body)))
        if "Content-Security-Policy" not in (extra or {}):   # a review page brings its own, stricter in what it fetches
            self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        if "Referrer-Policy" not in (extra or {}):   # a review page sends no-referrer (a GET only, never a POST)
            self.send_header("Referrer-Policy", "same-origin")   # no-referrer would send Origin: null on POST
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def redirect(self, where: str, extra: dict[str, str] | None = None) -> None:
        self.send_bytes(303, b"", extra={"Location": where, **(extra or {})})

    def deny(self, why: str = "Not allowed") -> None:
        self.send_bytes(403, page("Not allowed", f'<p class="flash bad">{esc(why)}</p>'))

    # -- checks
    def host_ok(self) -> bool:
        return not self.host_problem()

    def host_problem(self) -> str:
        """'' when the request names this laptop's tailnet address, else a short reason for the log and the app."""
        if sandbox_http():
            host = (self.headers.get("Host") or "").lower().strip()
            return "" if host == f"127.0.0.1:{TS_PORT}" and not self.headers.get("X-Forwarded-Host") else "wrong host"
        want = tailnet_host()
        if not want:
            return "no tailnet name"
        for header in ("Host", "X-Forwarded-Host"):
            value = (self.headers.get(header) or "").lower().strip()
            if header == "X-Forwarded-Host" and not value:
                continue
            if value not in (want, f"{want}:{TS_PORT}"):
                return "wrong host"
        return ""

    def tailnet_refusal(self) -> str:
        """Why the tailnet gates refuse this request ('' when they pass), logged once per reason every 10 minutes
        with the route's first segment only (never a query, a key or an item)."""
        why = self.host_problem() or ("" if self.login() else "no Tailscale login")
        if why:
            route = "/" + re.sub(r"[^a-z0-9_-]", "", urlsplit(self.path).path.strip("/").split("/")[0].lower())[:20]
            _note_once("refused:" + why, f"phone inbox: refused {route}: {why}")
        return why

    def login(self) -> str:
        if sandbox_http():
            return "switchboard-test@sandbox.invalid"
        return (self.headers.get("Tailscale-User-Login") or "").strip().lower()

    def origin_ok(self) -> bool:
        origin = (self.headers.get("Origin") or "").lower().rstrip("/")
        return origin == page_origin().lower()

    def cookie_value(self) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                return value
        return ""

    def paired_device(self) -> dict[str, Any] | None:
        value = self.cookie_value()
        login = self.login()
        if not value or not login:
            return None
        digest = _hash(value)
        try:
            rows = devices(strict=True)
        except OSError:
            self.devices_unreadable = True
            _note_once("devices-unreadable", "phone inbox: the paired-devices list could not be read; answered 503")
            return None
        for device in rows:
            if hmac.compare_digest(str(device["hash"]), digest) and device.get("login") == login:
                self.note_zone(device)
                self.note_active(device)
                return device
        return None

    devices_unreadable = False

    def send_unpaired(self, html_reply: bool = False) -> None:
        """401 for a device that is not paired; 503 when the paired list could not be read this time."""
        if self.devices_unreadable:
            if html_reply:
                self.send_bytes(503, b"The laptop is busy. Try again in a moment.", "text/plain; charset=utf-8")
            else:
                self.send_json(503, {"error": "busy, try again"})
            return
        if html_reply:
            self.send_bytes(401, phone_console.refused_page())
        else:
            self.send_json(401, {"error": "not paired"})

    def note_active(self, device: dict[str, Any]) -> None:
        """The owner is using Switchboard right now, so a phone push must not wait on laptop idle (notifications once stopped because every ask was dropped as
        "at the laptop" while the owner answered from the phone). Counts a POST (an answer, a send, an action, a launch, an upload)
        and an app feed opened fresh (APP_FEEDS with no `v`: the app opening a tab or a pull to refresh). Never the
        background watch (/api/events), a held re-poll, the browser page (it reloads itself every 2 minutes), images
        or files, so a Tab or a browser left open on the desk does not count. Recorded through
        cos_phone_push.note_phone_activity: the device label and route only. Never raises."""
        try:
            url = urlsplit(self.path)
            if url.path in ACTIVE_SKIP:
                return
            if self.command == "GET" and (url.path not in APP_FEEDS or "v" in parse_qs(url.query)):
                return   # only the app opening a tab (no `v`); never the self-reloading page, images or files
            if self.command not in ("GET", "POST"):
                return
            now = time.time()
            if now - ACTIVE_LAST[0] < ACTIVE_EVERY:
                return
            ACTIVE_LAST[0] = now
            import cos_phone_push  # noqa: PLC0415
            cos_phone_push.note_phone_activity(Path(inbox.root()), str(device.get("label") or "device"), url.path)
        except Exception:  # noqa: BLE001  presence never breaks a request
            pass

    def note_zone(self, device: dict[str, Any]) -> None:
        """Switchboard 1.3 sends the device's IANA zone (X-Switchboard-TZ) with every request; a paired device's is
        recorded through owner_time.record_report, which keeps only the zone name and the time, writes at most every
        few minutes while it stays the same, and never raises."""
        zone = str(self.headers.get(ZONE_HEADER) or "").strip()
        if not zone or zone == getattr(self, "_zone_noted", ""):
            return
        self._zone_noted = zone
        try:
            import owner_time  # noqa: PLC0415
            out = owner_time.record_report(zone, str(device.get("label") or "device"))
            if out.get("result") == "changed":
                inbox.log(f"phone inbox: owner zone now {out.get('local')} ({device.get('label') or 'device'})")
        except Exception:  # noqa: BLE001  a zone report never breaks a request
            pass

    def form(self) -> dict[str, str]:
        try:
            length = max(0, min(int(self.headers.get("Content-Length") or 0), 8192))
        except ValueError:
            length = 0
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}

    def gate(self, *, post: bool, need_device: bool = True) -> bool:
        why = self.tailnet_refusal()
        if why and why != "no Tailscale login":
            self.deny("Open the inbox through its tailnet address.")
            return False
        if why:
            self.deny("The inbox answers only over Tailscale.")
            return False
        if post and not self.origin_ok():
            self.deny("This form did not come from the inbox page.")
            return False
        if need_device and not self.paired_device():
            if self.devices_unreadable:
                self.send_unpaired(html_reply=True)
            else:
                self.redirect("/pair")
            return False
        return True

    # -- routes
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path == "/healthz":
            if DRAINING.is_set():   # the stall guard is handing over: `ensure` must not take this server as healthy
                self.send_bytes(503, b"restarting", "text/plain; charset=utf-8")
                return
            self.send_bytes(200, PROTOCOL.encode(), "text/plain; charset=utf-8")
            return
        if url.path == "/healthz/code":   # for `ensure`: which code runs and whether a restart would cut work short
            # Laptop only (security review): another tailnet device never reads the process id, code
            # hash or busy count. The Host is the sender's to write, so a request `tailscale serve` forwarded (it adds
            # these headers; `ensure`'s own probe never sends them) is refused whatever Host it names (review pass 9).
            host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
            proxied = any(self.headers.get(h) for h in ("Tailscale-User-Login", "X-Forwarded-For", "X-Forwarded-Host"))
            if host not in ("127.0.0.1", "localhost") or proxied:
                self.send_bytes(404, b"not found", "text/plain; charset=utf-8")
                return
            self.send_json(200, {"protocol": PROTOCOL, "code": RUNNING_CODE, "busy": busy_count(), "pid": os.getpid()})
            return
        if url.path in ("/app.css", "/view.css"):
            if not self.host_ok():
                self.deny()
                return
            css = CSS if url.path == "/app.css" else phone_console.VIEW_CSS
            self.send_bytes(200, css.encode(), "text/css; charset=utf-8")
            return
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/pair":
            if self.gate(post=False, need_device=False):
                self.send_bytes(200, page("Pair this phone", pair_body(code=query.get("code", ""))))
            return
        if url.path == "/api/events":
            self.api_events(query)
            return
        if url.path in ("/api/cos", "/api/workers", "/api/worker", "/api/resolve", "/api/inbox", "/api/workstreams",
                        "/api/cos/older", "/api/session", "/api/session/older", "/api/workers/report"):
            if self.api_gate():
                self.api_console(url.path, query)
            return
        if url.path == "/api/read":   # Switchboard 1.6.0: where the owner stopped reading a chat
            if self.api_gate():
                got = phone_read.get(query.get("chat", ""))
                self.send_json(400 if got is None else 200, {"error": "bad chat"} if got is None else got)
            return
        if url.path in ("/view", "/file"):
            if self.api_gate(html_reply=True):
                self.serve_file(url.path, query.get("ref", ""))
            return
        if url.path == "/remote-img":   # a review page's GitHub image, allowlisted hosts only
            if self.api_gate():
                got = phone_console.remote_image(query.get("u", ""))
                if not got:
                    self.send_bytes(404, b"not found", "text/plain; charset=utf-8")
                    return
                self.send_bytes(200, got[1], got[0], extra={
                    "Content-Disposition": "inline", "Content-Security-Policy": "default-src 'none'; sandbox",
                    "Cache-Control": "private, max-age=86400"})
            return
        if url.path in ("/api/files", "/api/files/share"):   # Switchboard 1.5.4: the Files view and the share button
            if self.api_gate():
                self.api_files(url.path, query)
            return
        if url.path in ("/api/upload/thumb", "/api/upload/image"):
            if self.api_gate():
                found = phone_uploads.path_for(query.get("id", ""), thumb=url.path.endswith("thumb"))
                if not found:
                    self.send_json(404, {"error": "no such image"})
                    return
                self.send_bytes(200, found.read_bytes(), "image/jpeg",
                                extra={"Content-Disposition": "inline",
                                       "Content-Security-Policy": "default-src 'none'; sandbox"})
            return
        if not self.gate(post=False):
            return
        if url.path == "/":
            result = _results.get(query.get("r", ""), {})
            data = collect_cached()   # the page reloads itself every 2 minutes
            body = inbox_body(data, flash=result.get("text", ""), flash_ok=result.get("ok", True))
            self.send_bytes(200, page("Waiting on you", body, refresh=not result))
            return
        if url.path == "/confirm":
            item = inbox.find_live(query.get("k", ""))
            option = next((o for o in (item or {}).get("options", []) if o["letter"] == query.get("o")), None)
            if item and item["version"] != query.get("v"):   # the page was older than the ask: never remap a letter
                self.redirect("/?r=" + self.note(False, "That ask changed since this page loaded. Nothing was sent; look again."))
                return
            if not item or not option:
                self.redirect("/?r=" + self.note(False, "That ask was answered or is no longer live. Nothing was sent."))
                return
            token = issue_token(item, option["reply"], option["record_only"], option["label"])
            self.send_bytes(200, page("Send this?", confirm_body(item, f"{option['letter']} · {option['label']}",
                                                                 option["reply"], effect(item, option), token)))
            return
        if url.path == "/dismiss":
            item = inbox.find_live(query.get("k", ""))
            if item and item["version"] != query.get("v"):
                self.redirect("/?r=" + self.note(False, "That step changed since this page loaded. Nothing was closed; look again."))
                return
            if not item or item["kind"] != "followup":
                self.redirect("/?r=" + self.note(False, "That step was already closed or is no longer live. Nothing was closed."))
                return
            token = issue_token(item, "", False, "Dismiss", action="dismiss")
            self.send_bytes(200, page("Dismiss this step?", dismiss_body(item, token)))
            return
        self.send_bytes(404, page("Not found", '<p class="flash bad">Not found.</p>'))

    def do_POST(self) -> None:
        if urlsplit(self.path).path in ("/api/wmux/scroll", "/api/read", "/api/feed"):   # none changes an Inbox view
            self._do_post()
            return
        invalidate_view()   # before the reply too, so the app's next GET can never read the pre-action view
        try:
            self._do_post()
        finally:   # an answer, swipe, to-do or Later changes the Inbox: the next request builds it fresh
            invalidate_view()

    def _do_post(self) -> None:
        url = urlsplit(self.path)
        if url.path == "/api/cos/send":
            self.api_send()
            return
        if url.path == "/api/cos/outbox":
            self.api_outbox()
            return
        if url.path == "/api/cos/dialog":
            self.api_cos_dialog()
            return
        if url.path in ("/api/inbox/answer", "/api/inbox/dismiss"):
            self.api_answer(dismiss=url.path.endswith("dismiss"))
            return
        if url.path == "/api/inbox/later":
            self.api_later()
            return
        if url.path == "/api/inbox/act":
            self.api_act()
            return
        if url.path == "/api/inbox/swipe":
            self.api_swipe()
            return
        if url.path == "/api/inbox/todo":
            self.api_todo_add()
            return
        if url.path == "/api/session/send":
            self.api_session_send()
            return
        if url.path == "/api/workers/new":
            self.api_launch()
            return
        if url.path == "/api/workers/dismiss":
            self.api_workers_dismiss()
            return
        if url.path == "/api/wmux/scroll":
            self.api_wmux_scroll()
            return
        if url.path == "/api/read":
            self.api_read()
            return
        if url.path == "/api/feed":   # Switchboard 1.7: the phone feed, log only (phone_feed.py)
            self.api_feed()
            return
        if url.path == "/api/upload":
            self.api_upload()
            return
        if url.path == "/pair":
            if self.gate(post=True, need_device=False):
                self.pair(self.form().get("code", ""))
            return
        if not self.gate(post=True):
            return
        fields = self.form()
        if url.path == "/confirm":
            item = inbox.find_live(fields.get("k", ""))
            text = " ".join(fields.get("text", "").split())[:2000]
            if item and item["version"] != fields.get("v"):
                item = None
            if not item or not text:
                self.redirect("/?r=" + self.note(False, "Nothing to send: the ask is gone or the answer was empty."))
                return
            if grant_text(text):
                self.redirect("/?r=" + self.note(False, "That answer has a line that grants something. Grants need "
                                                        "your words in CoS. Nothing was sent."))
                return
            # Names its question (code review): a change on q1's card after q2 was asked must not
            # answer q2. dispatch.py marks only the question a steer names.
            qid = str(item.get("qid") or "") if re.fullmatch(r"q\d+", str(item.get("qid") or "")) else ""
            reply = (f"Answer to your question {qid}: {text}" if qid else f"Answer to your question: {text}") \
                if item["kind"] == "question" else f"Answer from the phone: {text}"
            what = "starts a worker to continue" if item["continues"] else "goes to the running worker"
            token = issue_token(item, reply, False, "Your answer")
            self.send_bytes(200, page("Send this?", confirm_body(item, "Your answer", reply, what, token)))
            return
        if url.path == "/send":
            entry = spend_token(fields.get("token", ""))
            if not entry:
                self.redirect("/?r=" + self.note(False, "That confirm screen expired or was already used. Nothing was sent."))
                return
            item = inbox.find_live(entry["key"])
            if not item or item["version"] != entry["version"]:
                self.redirect("/?r=" + self.note(False, "That ask changed or was answered since you opened it. Nothing was sent."))
                return
            if entry.get("action") == "dismiss":
                out = inbox.dismiss(item, via="phone-inbox")
                text = (f"Closed as done: {item['workstream_name']}." if out["ok"]
                        else f"Not closed: {inbox.plain(out['message'])}")
                self.redirect("/?r=" + self.note(out["ok"], text))
                return
            out = inbox.deliver(item, entry["reply"], record_only=entry["record_only"], via="phone-inbox",
                                label=entry["label"])
            message = inbox.plain(out["message"])   # the router's message can carry task ids
            text = (f"Sent to {item['workstream_name']}: {entry['label']}. {message}" if out["ok"]
                    else f"Not sent to {item['workstream_name']}: {message}")
            self.redirect("/?r=" + self.note(out["ok"], text))
            return
        self.send_bytes(404, page("Not found", '<p class="flash bad">Not found.</p>'))

    def send_json(self, code: int, data: dict[str, Any]) -> None:
        self.send_bytes(code, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8")

    def api_events(self, query: dict[str, str]) -> None:
        """New push events for the Inbox app (app_push.py), held open up to `wait` seconds (max 50) until one
        arrives. Same gates as the page (tailnet host, Tailscale login, paired-phone cookie), answered as JSON with
        401 instead of a redirect. `after` is the last event id the app has seen; without it the app learns the
        current id and gets no backlog. Events carry no task id and no reply: a tap only opens the inbox."""
        why = self.tailnet_refusal()
        if why:
            self.send_json(403, {"error": "tailnet only", "why": why})
            return
        if not self.paired_device():
            self.send_unpaired()
            return
        try:
            seen = int(query.get("after", "-1"))
        except ValueError:
            seen = -1
        try:
            wait = max(0, min(int(query.get("wait", "0")), WAIT_MAX))
        except ValueError:
            wait = 0
        root = app_push.repo_root(os.environ.get("SWITCHBOARD_APP_PUSH_ROOT") or inbox.root())
        try:
            if seen < 0:
                self.send_json(200, {"latest": app_push.latest_id(root), "events": [], "asks": self.ask_count(),
                                     "waiting": waiting_summary()})
                return
            deadline = time.time() + wait
            events = app_push.after(seen, root)
            while not events and time.time() < deadline:
                time.sleep(1.0)
                if not self.paired_device():   # revoked while held: stop at once
                    self.send_unpaired()
                    return
                events = app_push.after(seen, root)
        except app_push.Unreadable:
            self.send_json(503, {"error": "events unreadable, try again"})   # never "nothing new": no replay
            return
        latest = max([seen] + [e["id"] for e in events])
        self.send_json(200, {"latest": latest, "events": events, "asks": self.ask_count(), "waiting": waiting_summary()})

    # -- the Switchboard app (switchboard Remote up to 1.1): CoS chat, Workers, files (phone_console.py) -----------------------

    def api_gate(self, *, html_reply: bool = False) -> bool:
        """The page's three checks (tailnet Host, Tailscale login, paired cookie), answered as JSON or a plain
        refusal page instead of a redirect."""
        why = self.tailnet_refusal()
        if why:
            if html_reply:
                self.send_bytes(403, phone_console.refused_page())
            else:
                self.send_json(403, {"error": "tailnet only", "why": why})
            return False
        if not self.paired_device():
            if html_reply:
                self.send_unpaired(html_reply=True)
            else:
                self.send_unpaired()
            return False
        return True

    def held(self, query: dict[str, str], make, waiter=None) -> dict[str, Any]:
        """make now, or, when the app already has version `v`, once it changes (at most `wait` seconds, max 25).
        `waiter(seq, timeout)` blocks until the source changes (the CoS stream), so a new CoS turn
        answers the held request at once instead of at the next one-second check."""
        try:
            wait = max(0, min(int(query.get("wait", "0")), POLL_MAX))
        except ValueError:
            wait = 0
        seen = query.get("v", "")
        seq = phone_console.watch_seq() if waiter else 0
        data = make()
        if not seen or data.get("version") != seen or not wait or not HELD.acquire(blocking=False):
            return data
        try:
            deadline = time.time() + wait
            checked = time.time()
            while data.get("version") == seen and time.time() < deadline:
                if waiter:
                    seq = waiter(seq, min(1.0, max(0.05, deadline - time.time())))
                else:
                    time.sleep(1.0)
                if time.time() - checked >= 1.0:
                    checked = time.time()
                    if not self.paired_device():
                        return {"unpaired": True}
                data = make()
            return data
        finally:
            HELD.release()

    def api_console(self, path: str, query: dict[str, str]) -> None:
        try:
            if path in ("/api/cos", "/api/cos/older"):
                phone_console.note_demand()   # the CoS watch runs only while a device shows CoS
            if path == "/api/cos":
                n, activity = _int(query.get("n"), phone_console.TURNS_MAX), query.get("activity") == "1"
                timeline = query.get("timeline") == "1"   # Switchboard 1.5.3: phone messages placed by time
                waiting_since = time.time()
                data = self.held(query, lambda: phone_console.cos_view(n=n, activity=activity, timeline=timeline),
                                 phone_console.wait_cos_change)
                if query.get("v") and data.get("version") != query.get("v"):
                    phone_console.note_delivery(data, waiting_since)
            elif path == "/api/cos/older":
                data = phone_console.cos_older(query.get("before", ""), _int(query.get("n"), phone_console.PAGE),
                                               timeline=query.get("timeline") == "1")
                data["version"] = "older"
            elif path in ("/api/session", "/api/session/older"):
                ref = query.get("ref", "")
                n = _int(query.get("n"), phone_console.PAGE)
                if path.endswith("older"):
                    data = phone_console.session_view(ref, n, True, query.get("before", "")) or {}
                    data = {"turns": data.get("turns", []), "has_older": data.get("has_older", False), "version": "older"} \
                        if data else {}
                else:
                    data = self.held(query, lambda: phone_console.session_view(ref, n, True) or {})
                if not data:
                    self.send_json(404, {"error": "no such tab"})
                    return
            elif path == "/api/workers":
                data = self.held(query, workers_and_launches)
                if not data.get("unpaired"):
                    data = phone_workers.lean(data)   # without fields the apps never read
            elif path == "/api/workers/report":   # protocol 11: a finished task's full report and review note
                data = phone_workers.report(query.get("id", "")) or {}
                if not data:
                    self.send_json(404, {"error": "no such task"})
                    return
            elif path == "/api/workstreams":
                data = {"workstreams": launch_workstreams(), "per_hour": LAUNCH_PER_HOUR}
            elif path == "/api/inbox":
                try:
                    data = self.held(query, inbox_view_fast)
                    if not data.get("unpaired"):
                        data = lean_view(data)
                except InboxBusy:   # the first build after a start is still running: a clear line, the app retries
                    self.send_json(503, {"error": "busy, try again", "why": "the laptop is still building the Inbox"})
                    return
            elif path == "/api/worker":
                data = phone_console.worker_detail(query.get("ref", "")) or {}
                if not data:
                    self.send_json(404, {"error": "no such tab"})
                    return
            else:
                data = phone_console.resolve_payload(query.get("ref", ""))
            if data.get("unpaired"):   # unpaired while the request was held: a 401, never an empty feed
                self.send_unpaired()
                return
        except Exception as error:  # noqa: BLE001
            inbox.log(f"phone console: {path} failed ({type(error).__name__})")
            self.send_json(503, {"error": "try again"})
            return
        if not data:
            self.send_unpaired()
            return
        self.send_json(200, data)

    def app_body(self) -> dict[str, Any] | None:
        """The JSON body of an app POST, after the page gates, the app header, a JSON type and this page's exact
        Origin (port included: a page on wmux's port 443 is refused). None when refused (the reply is already sent)."""
        if not self.api_gate():
            return None
        if self.headers.get(APP_HEADER) != "1" or not (self.headers.get("Content-Type") or "").startswith("application/json"):
            self.send_json(403, {"error": "app only"})
            return None
        if not self.origin_ok():
            self.send_json(403, {"error": "wrong origin"})
            return None
        try:
            length = max(0, int(self.headers.get("Content-Length") or 0))
        except ValueError:
            length = 0
        if length > 16384:
            self.send_json(413, {"error": "too long"})
            return None
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except (ValueError, UnicodeError):
            body = {}
        return body if isinstance(body, dict) else {}

    def api_upload(self) -> None:
        """POST /api/upload, the image bytes as the body (image/jpeg, image/png or image/webp): the same gates as an
        app write (paired cookie, app header, this page's exact Origin), at most phone_uploads.MAX_BYTES. The laptop
        re-encodes it with no metadata and answers {"id", "width", "height"}; a send names it by that id."""
        if not self.api_gate():
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if self.headers.get(APP_HEADER) != "1" or ctype not in ("image/jpeg", "image/png", "image/webp"):
            self.send_json(403, {"error": "app only"})
            return
        if not self.origin_ok():
            self.send_json(403, {"error": "wrong origin"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > phone_uploads.MAX_BYTES:
            self.send_json(413 if length > 0 else 400, {"state": "refused", "text": "The image is too large or empty."})
            return
        raw = self.rfile.read(length)
        try:
            out = phone_uploads.store(raw)
        except phone_uploads.Refused as error:
            self.send_json(400, {"state": "refused", "text": str(error)})
            return
        except OSError:
            self.send_json(503, {"state": "failed", "text": "The laptop could not save the image. Try again."})
            return
        _note_once("upload", "phone upload: an image was attached from a paired device", every=60)
        # "path": the wmux tab's one composer types it into the focused pane, so an agent there can
        # read the photo. The paired phone already belongs to the owner; the path names only the upload folder.
        self.send_json(200, {"state": "stored", "id": out["id"], "width": out["width"], "height": out["height"],
                             "path": out["path"]})

    def image_lines(self, body: dict[str, Any]) -> list[str] | None:
        """The "Image from the phone: <path>" lines for the ids a send names; None when refused (reply sent)."""
        lines, why = phone_uploads.lines_for(body.get("images"))
        if why:
            self.send_json(400, {"state": "refused", "text": why})
            return None
        return lines

    def api_send(self) -> None:
        """POST /api/cos/send {"text": "...", "images": [id, ...]}: queue the owner's message for CoS and answer at
        once ("accepted"); a background thread types it in through the inject guard (about 5 seconds when CoS is
        idle). The app reads "in CoS" from the outbox in /api/cos. JSON only, with the app's header and this page's
        own Origin. Each attached image adds one line naming its path on the laptop, so CoS can Read it."""
        body = self.app_body()
        if body is None:
            return
        text = body.get("text") if isinstance(body.get("text"), str) else ""
        images = self.image_lines(body)
        if images is None:
            return
        if not text.strip() and not images:
            self.send_json(400, {"error": "empty"})
            return
        out = phone_console.queue_for_cos(text, images, client_id=str(body.get("client_id") or ""))
        state = out.get("state")
        if state == "limited":
            out["text"] = f"{phone_console.SEND_PER_HOUR} messages in the last hour. Wait a little, or use RustDesk."
        self.send_json(200 if state == "accepted" else 429 if state == "limited" else 400, out)

    def api_cos_dialog(self) -> None:
        """POST /api/cos/dialog {"id": "<dialog id>", "option": <0-based index>} (Switchboard 1.7.0):
        press that option of the dialog up in the CoS pane. cos_dialog.answer re-reads the screen and refuses unless
        the same dialog is still there; only arrow keys and Enter are ever sent."""
        body = self.app_body()
        if body is None:
            return
        try:
            index = int(body.get("option"))
        except (TypeError, ValueError):
            self.send_json(400, {"ok": False, "state": "refused", "text": "No option was picked."})
            return
        import cos_dialog  # noqa: PLC0415
        try:
            out = cos_dialog.answer(str(body.get("id") or ""), index)
        except Exception as error:  # noqa: BLE001  a key may have gone: the phone says so, never "cannot reach"
            inbox.log(f"cos dialog: answer failed ({type(error).__name__})")
            out = {"ok": False, "state": "unsure",
                   "text": "The laptop hit an error partway. Check the CoS tab before tapping again."}
        code = 200 if out.get("ok") else {"refused": 400, "gone": 409, "unsure": 202}.get(str(out.get("state")), 502)
        self.send_json(code, out)

    def api_outbox(self) -> None:
        """POST /api/cos/outbox {"action": "delete" | "retry", "id": "<outbox id>"} or {"action": "clear", "ids": [...]}
        Delete
        a phone message that never reached CoS, send a missing one again, or clear every unsent one. A delivered
        message is refused: it is CoS history. Same gates as a send: paired cookie, app header, this page's Origin."""
        body = self.app_body()
        if body is None:
            return
        action, row_id = str(body.get("action") or ""), str(body.get("id") or "")
        if action == "clear":
            ids = body.get("ids")
            if not isinstance(ids, list) or not all(isinstance(i, str) and re.fullmatch(r"[0-9a-f]{12}", i) for i in ids) \
                    or len(ids) > 60:
                self.send_json(400, {"state": "refused", "text": "Unknown messages."})
                return
            out = phone_console.clear_unsent(ids)
        elif action in ("clear-box", "stash-send", "stash-discard"):
            # Save and clear unsent text in the CoS box so a phone message can go in, then send or drop the saved copy
            # (cos_box_stash.py, an optional module this kit does not ship). Same gates as a send.
            try:
                import cos_box_stash  # noqa: PLC0415
            except ImportError:
                self.send_json(400, {"state": "refused", "text": "Clearing the CoS box is not set up on this install."})
                return
            if row_id and not re.fullmatch(r"[0-9a-f]{12}", row_id):
                self.send_json(400, {"state": "refused", "text": "Unknown saved text."})
                return
            if action == "clear-box":
                started = cos_box_stash.start("phone")
                out = {"state": "accepted" if started else "refused",
                       **({} if started else {"text": "Already clearing the CoS box."})}
            elif action == "stash-send":
                out = cos_box_stash.send_saved(row_id)
            else:
                out = cos_box_stash.discard_saved(row_id)
        elif action in ("delete", "retry") and re.fullmatch(r"[0-9a-f]{12}", row_id):
            out = phone_console.delete_outbox(row_id) if action == "delete" else phone_console.retry_outbox(row_id)
        else:
            self.send_json(400, {"state": "refused", "text": "Unknown action."})
            return
        phone_console.wake_cos_watch()
        self.send_json(200 if out.get("state") in ("deleted", "accepted") else 409, out)

    def api_launch(self) -> None:
        """POST /api/workers/new {"brief", "workstream"}: start a worker through router-dispatch.sh, as CoS does."""
        body = self.app_body()
        if body is None:
            return
        images = self.image_lines(body)
        if images is None:
            return
        device = (self.paired_device() or {}).get("label") or ""
        out = start_launch(str(body.get("brief") or ""), str(body.get("workstream") or ""), str(device), images)
        self.send_json({"accepted": 202, "limited": 429}.get(out["state"], 400), out)

    def api_workers_dismiss(self) -> None:
        """POST /api/workers/dismiss {"id": "rt-…", "action": "dismiss" | "undo"} (protocol 11): hide one Workers row
        on every paired device, or show it again. It never stops, cancels or steers the task."""
        body = self.app_body()
        if body is None:
            return
        action = str(body.get("action") or "")
        if action not in ("dismiss", "undo"):
            self.send_json(400, {"state": "refused", "text": "Unknown action."})
            return
        out = phone_workers.set_dismissed(str(body.get("id") or ""), action == "dismiss")
        self.send_json(200 if out.get("ok") else 400, out)

    def api_read(self) -> None:
        """POST /api/read {"chat": "cos" | "w:<ref>", "id", "at"} (Switchboard 1.6.0): the newest
        turn the owner saw or sent in that chat on this device. The stored point only moves forward (phone_read.py),
        so the phone and the tablet open at the same place."""
        body = self.app_body()
        if body is None:
            return
        device = self.paired_device() or {}
        out = phone_read.put(str(body.get("chat") or ""), str(body.get("id") or ""), str(body.get("at") or ""),
                             str(device.get("label") or ""))
        self.send_json(200 if out.get("ok") else 400, out)

    def api_feed(self) -> None:
        """POST /api/feed {"items": [...], "health": {...}} (Switchboard 1.7): notifications from the apps the owner
        allowed on the phone, and the app's own health numbers. Stored in the private folder for 14 days, never
        forwarded or logged as text, no cards or pushes (phone_feed.py)."""
        body = self.app_body()
        if body is None:
            return
        import phone_feed  # noqa: PLC0415
        device = self.paired_device() or {}
        # The rate limit counts per paired device (its cookie hash); the label names it in the stored rows.
        code, out = phone_feed.receive(body, str(device.get("hash") or device.get("label") or ""),
                                       label=str(device.get("label") or ""))
        self.send_json(code, out)

    def api_wmux_scroll(self) -> None:
        """POST /api/wmux/scroll {"surface": "surf-…", "dir": "up" | "down"} (Switchboard 1.5.9):
        Page Up or Page Down typed into that wmux pane by the laptop, only when the pane is on the full-screen screen
        (Claude Code). Nothing else can be typed through it (phone_console.wmux_scroll)."""
        body = self.app_body()
        if body is None:
            return
        out = phone_console.wmux_scroll(str(body.get("surface") or ""), str(body.get("dir") or ""))
        code = 200 if out.get("ok") else {"refused": 400, "gone": 409}.get(str(out.get("state")), 502)
        self.send_json(code, out)

    def api_answer(self, *, dismiss: bool) -> None:
        """POST /api/inbox/answer {"key", "version", "letter"} or {"key", "version", "text"}, and
        POST /api/inbox/dismiss {"key", "version"}. The app shows the exact reply on its confirm sheet first; here the
        option is looked up by letter in the live item (never taken from the app), the version must match, and the
        answer is accepted at once and delivered in the background."""
        body = self.app_body()
        if body is None:
            return
        client_id = str(body.get("client_id") or "")
        client_id = client_id if CLIENT_ID.match(client_id) else ""
        again = job_for_client(client_id)
        if again:   # the app's retry after a slow reply: the first job stands, nothing is sent twice
            self.send_json(202, {"state": "accepted", "id": again["id"], "again": True})
            return
        item = settled_or_live(str(body.get("key") or ""), str(body.get("version") or ""))
        if not item:
            self.send_json(409, {"state": "gone", "text": refusal_text(str(body.get("key") or ""))})
            return
        if dismiss:
            if item["kind"] != "followup":
                self.send_json(400, {"state": "refused", "text": "Only a follow-up step can be dismissed."})
                return
            self.send_json(202, start_answer(item, action="dismiss", label="Dismissed, done", client_id=client_id,
                                             echo_answer="Done: you did this step"))
            return
        images = self.image_lines(body)
        if images is None:
            return
        # Image lines join with the " ⏎ " marker switchboard reads as a new line (a steer is typed into a tab).
        attached = "".join(" ⏎ " + line for line in images)
        shown = f" (+{len(images)} image{'s' if len(images) > 1 else ''})" if images else ""
        letter = str(body.get("letter") or "")
        text = " ".join(str(body.get("text") or "").split())[:2000]
        if letter:
            option = next((o for o in item["options"] if o["letter"] == letter), None)
            if not option:
                self.send_json(409, {"state": "gone", "text": "That option is no longer on the ask. Nothing was sent."})
                return
            # An image goes with the steer, so a record-only option (nothing to deliver) cannot carry one.
            if images and option["record_only"]:
                self.send_json(400, {"state": "refused", "text": "That option only records your choice, so an image "
                                                                 "cannot go with it. Type an answer instead."})
                return
            out = start_answer(item, action="send", reply=option["reply"] + attached, record_only=option["record_only"],
                               label=f"{option['letter']} · {option['label']}{shown}", client_id=client_id,
                               echo_answer=f"Choose {option['letter']} · {option['label']}",
                               echo_images=image_ids(body), echo_paths=images)
        elif (text or images) and item.get("code"):
            self.send_json(*code_answer(item, text, bool(images), client_id))
            return
        elif (text or images) and item["kind"] in ("reminder", "nudge"):
            self.send_json(400, {"state": "refused", "text": f"A {item['kind']} takes its buttons only. Nothing was sent."})
            return
        elif text or images:
            if grant_text(text):
                self.send_json(400, {"state": "refused", "text": "That answer has a line that grants something. "
                                     "Grants need your words in CoS. Nothing was sent."})
                return
            text = text or "(see the image)"
            # Names its question (code review): a change on q1's card after q2 was asked must not
            # answer q2. dispatch.py marks only the question a steer names.
            qid = str(item.get("qid") or "") if re.fullmatch(r"q\d+", str(item.get("qid") or "")) else ""
            reply = (f"Answer to your question {qid}: {text}" if qid else f"Answer to your question: {text}") \
                if item["kind"] == "question" else f"Answer from the phone: {text}"
            out = start_answer(item, action="send", reply=reply + attached, label=f"Your answer{shown}",
                               client_id=client_id, echo_answer=text, echo_images=image_ids(body), echo_paths=images)
        else:
            self.send_json(400, {"state": "empty", "text": "Nothing to send."})
            return
        self.send_json(202 if out["state"] == "accepted" else 409, out)

    def api_act(self) -> None:
        try:
            self._api_act()
        except Exception as error:  # noqa: BLE001  always a JSON answer, never a dropped connection
            _note_once("api_act", f"phone inbox: api_act failed ({type(error).__name__})")
            self.send_json(503, {"state": "failed", "text": "The laptop could not do that. Try again."})

    def _api_act(self) -> None:
        """POST /api/inbox/act {"key", "version", "action", "client_id"}: a button that is not a choice (Switchboard
        1.4). The action must be one the live item offers. done: a step you did (it closes, or the worker carries on
        when the step says so); do_it: a worker does it for you (a continuation steer); not_needed: closes it and
        starts nothing (record-only); snooze: back in 3 hours with a notification; mark_read: a report leaves Done for
        you. The words sent are built here from the live item, never taken from the app."""
        body = self.app_body()
        if body is None:
            return
        client_id = str(body.get("client_id") or "")
        client_id = client_id if CLIENT_ID.match(client_id) else ""
        again = job_for_client(client_id)
        if again:
            self.send_json(202, {"state": "accepted", "id": again["id"], "again": True})
            return
        key, action = str(body.get("key") or ""), str(body.get("action") or "")
        if key.startswith("t:"):
            self.todo_done(key, action, str(body.get("version") or ""), client_id)
            return
        data = collect_cached(wait=True)
        item = next((i for i in data["items"] + data.get("done", []) + data.get("answered", []) if i["key"] == key), None)
        if not item or item["version"] != str(body.get("version") or ""):
            self.send_json(409, {"state": "gone", "text": "That item changed or was answered. Nothing was sent."})
            return
        if action not in {a.get("id") for a in item.get("actions") or []}:
            self.send_json(400, {"state": "refused", "text": "That button is not on this item. Nothing was sent."})
            return
        if action in ("snooze", "mark_read"):
            self.send_json(200, inbox.swipe(key, "later" if action == "snooze" else "dismiss",
                                            label=push_name(item), line=push_line(item)))
            echo(item, "Later: back in 3 hours" if action == "snooze" else "Marked read", [], [], tell=False)
            return
        step = inbox.plain(str(item.get("step") or item.get("context") or item.get("summary") or ""))
        who = item.get("workstream_name") or "the worker"
        if item["kind"] == "followup" and action == "done" and not inbox.WORKER_AFTER.search(step):
            out = start_answer(item, action="dismiss", label="Done", client_id=client_id,
                               echo_answer="Done: you did this step")
        elif action == "done":
            out = start_answer(item, action="send", label="Done, carry on", client_id=client_id,
                               reply=f"The owner did this step: {step} Carry on from there.",
                               echo_answer="Done: you did this step. The worker carries on.")
        elif action == "do_it":
            work = next((o for o in item["options"] if not o.get("record_only")), None)
            reply = work["reply"] if work and item["kind"] != "followup" else \
                f"Do this step for the owner: {step} If a part needs the owner's own hands, ask through ask-cos."
            out = start_answer(item, action="send", reply=reply, label="Do it for me", client_id=client_id,
                               echo_answer="Do it for me: a worker does this step")
        elif action == "not_needed":
            drop = next((o for o in item["options"] if o.get("record_only")), None)
            if item["kind"] == "followup" or not drop:
                if item["kind"] == "followup":
                    out = start_answer(item, action="dismiss", label="Not needed", client_id=client_id,
                                       echo_answer="Not needed")
                else:
                    out = inbox.swipe(key, "dismiss", label=push_name(item), line=push_line(item))
                    out["text"] = "Not needed: it left the list. CoS still has it."
                    self.send_json(200, out)
                    echo(item, "Not needed", [], [], tell=False)
                    return
            else:
                out = start_answer(item, action="send", reply=drop["reply"], record_only=True, label="Not needed",
                                   client_id=client_id, echo_answer="Not needed")
        else:
            self.send_json(400, {"state": "refused", "text": f"Unknown button for {who}."})
            return
        self.send_json(202 if out["state"] == "accepted" else 409, out)

    def todo_done(self, key: str, action: str, version: str, client_id: str) -> None:
        """Done on a to-do (a "t:" key): closes it through todo_cli.py complete, in the background
        like every answer, and the same client id again gets its first job back."""
        item = inbox_todo.find(key)
        if not item or item["version"] != version:
            self.send_json(409, {"state": "gone", "text": "That to-do changed or is already done. Nothing was changed."})
            return
        if action != "done":
            self.send_json(400, {"state": "refused", "text": "A to-do takes Done only. Nothing was changed."})
            return
        if not item.get("todo_id"):   # the "N more on your list" summary card (code review)
            self.send_json(400, {"state": "refused", "text": "That card is a summary, not a to-do. Nothing was changed."})
            return
        out = start_todo(item, "done", client_id)
        self.send_json(202 if out["state"] == "accepted" else 409, out)

    def api_todo_add(self) -> None:
        try:
            self._api_todo_add()
        except Exception as error:  # noqa: BLE001  always a JSON answer, never a dropped connection
            _note_once("api_todo_add", f"phone inbox: api_todo_add failed ({type(error).__name__})")
            self.send_json(503, {"state": "failed", "text": "The laptop could not do that. Try again."})

    def _api_todo_add(self) -> None:
        """POST /api/inbox/todo {"text", "client_id"}: the owner adds the owner's own to-do (typed or dictated). One line,
        at most 200 characters; a line that carries a grant or a directive is refused like any typed answer."""
        body = self.app_body()
        if body is None:
            return
        client_id = str(body.get("client_id") or "")
        client_id = client_id if CLIENT_ID.match(client_id) else ""
        again = job_for_client(client_id)
        if again:
            self.send_json(202, {"state": "accepted", "id": again["id"], "again": True})
            return
        raw = phone_text(str(body.get("text") or ""))
        title = inbox_todo.clean_title(raw)
        if not title:
            self.send_json(400, {"state": "refused", "text": "Type or say the to-do first. Nothing was added."})
            return
        if len(raw.strip()) > 600:
            self.send_json(400, {"state": "refused", "text": "That is long for a to-do: keep it to a line. Nothing was added."})
            return
        if grant_text(raw):
            self.send_json(400, {"state": "refused", "text": "A to-do cannot carry a grant or a directive. Nothing was added."})
            return
        item = {"key": "t:new:" + hashlib.sha1(title.encode("utf-8")).hexdigest()[:12], "version": "new",
                "kind": "todo", "workstream_name": "To-do", "summary": title, "title": title, "todo_id": ""}
        out = start_todo(item, "add", client_id)
        self.send_json(202 if out["state"] == "accepted" else 409, out)

    def api_swipe(self) -> None:
        try:
            self._api_swipe()
        except Exception as error:  # noqa: BLE001  always a JSON answer, never a dropped connection
            _note_once("api_swipe", f"phone inbox: api_swipe failed ({type(error).__name__})")
            self.send_json(503, {"state": "failed", "text": "The laptop could not do that. Try again."})

    def _api_swipe(self) -> None:
        """POST /api/inbox/swipe {"key", "action": dismiss|later|undo}: display state only. A dismissed question is
        never answered by it: it stays answerable under Dismissed and its worker keeps going on its default."""
        body = self.app_body()
        if body is None:
            return
        key, action = str(body.get("key") or ""), str(body.get("action") or "")
        if action not in ("dismiss", "later", "undo") or not re.fullmatch(r"[a-z]:[\w:.-]{1,200}", key):
            self.send_json(400, {"state": "refused", "text": "Unknown swipe."})
            return
        data = collect_cached(wait=True)
        item = next((i for i in data["items"] + data.get("done", []) + data.get("answered", []) if i["key"] == key), None)
        if item is None and key.startswith("k:") and action == "dismiss":   # a kept card (inbox_cards.py)
            self.send_json(200, inbox.swipe(key, action))
            return
        if item is None and action != "undo":
            self.send_json(409, {"state": "gone", "text": "That item is no longer in the list."})
            return
        if item and action in ("dismiss", "later") and not (item.get("swipe") or {}).get(action, True):
            self.send_json(400, {"state": "refused", "text": "That card cannot be put off."})
            return
        out = inbox.swipe(key, action, label=push_name(item), line=push_line(item))
        if item and action != "undo":
            echo(item, "Dismissed" if action == "dismiss" else "Later: back in 3 hours", [], [], tell=False)
        self.send_json(200, out)

    def api_session_send(self) -> None:
        try:
            self._api_session_send()
        except Exception as error:  # noqa: BLE001  always a JSON answer, never a dropped connection
            _note_once("api_session_send", f"phone inbox: api_session_send failed ({type(error).__name__})")
            self.send_json(503, {"state": "failed", "text": "The laptop could not do that. Try again."})

    def _api_session_send(self) -> None:
        """POST /api/session/send {"ref", "text", "images", "client_id"}: a message to a worker from its chat. It goes
        as a same-task steer through router-dispatch.sh, as CoS sends one; CoS's own tab uses /api/cos/send. Lines
        that grant something are refused, as on New worker."""
        body = self.app_body()
        if body is None:
            return
        client_id = str(body.get("client_id") or "")
        client_id = client_id if CLIENT_ID.match(client_id) else ""
        again = job_for_client(client_id)
        if again:
            self.send_json(202, {"state": "accepted", "id": again["id"], "again": True})
            return
        target = phone_console.session_target(str(body.get("ref") or ""))
        if not target or not target["task_id"] or target["private"]:
            self.send_json(400, {"state": "refused", "text": "This tab has no worker task to message."})
            return
        if target["status"] not in inbox.LIVE_ROW and target["status"] != "blocked":
            # A finished task's tab: a message would start a new worker, which goes through New worker or CoS.
            self.send_json(400, {"state": "refused", "text": "This worker has finished. Start a new one with New "
                                                             "worker, or ask CoS."})
            return
        images = self.image_lines(body)
        if images is None:
            return
        text = " ".join(str(body.get("text") or "").split())[:2000]
        if grant_text(text):
            self.send_json(400, {"state": "refused", "text": "That message has a line that grants something. "
                                 "Grants need your words in CoS. Nothing was sent."})
            return
        if not text and not images:
            self.send_json(400, {"state": "empty", "text": "Nothing to send."})
            return
        item = {"key": "s:" + secrets.token_hex(6), "version": "1", "kind": "session", "task_id": target["task_id"],
                "workstream_name": target["workstream_name"], "summary": target["title"], "options": []}
        reply = f"Message from the owner (phone): {text or '(see the image)'}" + "".join(" ⏎ " + l for l in images)
        self.send_json(202, start_answer(item, action="send", reply=reply, label="Your message", client_id=client_id))

    def api_later(self) -> None:
        """POST /api/inbox/later {"key", "version"}: the owner put a follow-up step off. It leaves the cards for the
        quiet Later row; it stays on the to-do list and in CoS. Nothing is sent and nothing closes."""
        body = self.app_body()
        if body is None:
            return
        item = inbox.find_live(str(body.get("key") or ""))
        if not item or item["version"] != str(body.get("version") or ""):
            self.send_json(409, {"state": "gone", "text": "That step changed or was closed."})
            return
        if item["kind"] not in inbox.STEP_KINDS:
            self.send_json(400, {"state": "refused", "text": "Only a follow-up step can wait for later."})
            return
        try:
            inbox.mark_later(item)
        except OSError:
            self.send_json(503, {"state": "failed", "text": "The laptop could not save that. Try again."})
            return
        self.send_json(200, {"state": "later", "text": f"Later: {item.get('workstream_name') or 'the step'}. "
                                                       f"It stays on your to-do list."})

    def api_files(self, path: str, query: dict[str, str]) -> None:
        try:
            if path == "/api/files":
                self.send_json(200, phone_files.listing(query.get("q", "")))
                return
            data = phone_files.share_payload(query.get("ref", ""))
            self.send_json(200 if data.get("kind") != "refused" else 403, data)
        except Exception as exc:   # a broken note or list never takes the server down
            _note_once("files-error", f"files view failed: {type(exc).__name__}")
            self.send_json(500, {"error": "The laptop could not read the files list."})

    def serve_file(self, path: str, ref: str) -> None:
        """/view: a note, compare page or image as a page; /file: an image's or PDF's bytes. Only what
        phone_console.refusal allows; anything else gets the same "Not available on the phone" page."""
        target = phone_console.resolve(ref)
        if not isinstance(target, phone_console.Target):
            self.send_bytes(403, phone_console.refused_page())
            return
        # Never a silent timeout: a page not on main nor in a live worktree, or one whose privacy
        # check is still running, gets a plain page within about two seconds.
        why = phone_console.refusal_within(target)
        if why is None or why == "missing":
            title = phone_console.STILL_CHECKING if why is None else phone_console.NOT_LANDED
            if path == "/view":
                self.send_bytes(200 if why is None else 404, phone_console.notice_page(title))
            else:
                self.send_bytes(503 if why is None else 404, title.encode(), "text/plain; charset=utf-8")
            return
        if why:
            self.send_bytes(403, phone_console.refused_page())
            return
        if path == "/view":
            if target.kind == "pdf":
                self.send_bytes(403, phone_console.refused_page())   # PDFs open in the app's own viewer
                return
            if phone_console.faithful(target):
                body = phone_console.page_body(target)
                phone_files.log_open(target.rel)
                self.send_bytes(200, body, extra={"Content-Security-Policy": phone_console.page_csp(page_origin()),
                                                  "Referrer-Policy": "no-referrer"})
                return
            body = phone_console.render_view(target)
            phone_files.log_open(target.rel)
            self.send_bytes(200, body)
            return
        ext = target.path.suffix.lower()
        ctype = phone_console.IMAGE_TYPES.get(ext) or ("application/pdf" if ext == ".pdf" else "")
        if not ctype:
            self.send_bytes(403, phone_console.refused_page())
            return
        if target.kind == "pdf":   # images also load inside a note page: the note's own /view line covers them
            phone_files.log_open(target.rel)
        self.send_bytes(200, target.path.read_bytes(), ctype,
                        extra={"Content-Disposition": "inline", "Content-Security-Policy": "default-src 'none'; sandbox"})

    @staticmethod
    def ask_count() -> int:
        try:   # never waits on a build: the last list built, or -1 before the first
            with _collect_lock:
                data = _collect_cache.get("data")
            if data is None:
                _kick_view_build()
                return -1
            return sum(1 for i in data["items"] if not inbox.is_step(i))
        except Exception:
            return -1

    def note(self, ok: bool, text: str) -> str:
        rid = secrets.token_urlsafe(8)
        with _lock:
            _results[rid] = {"ok": ok, "text": text}
            while len(_results) > 50:
                _results.pop(next(iter(_results)))
        return rid

    def pair(self, code: str) -> None:
        with _pair_lock:   # parallel guesses must not all read attempts=0
            self._pair(code)

    def _pair(self, code: str) -> None:
        pending = _read("pairing.json", {})
        code = re.sub(r"[^A-Z0-9]", "", code.upper())
        if not isinstance(pending, dict) or not pending.get("hash"):
            self.send_bytes(400, page("Pair", pair_body("No pairing is waiting. Run the pair command at the laptop.")))
            return
        if inbox.parse_time(pending.get("expires_at")) < datetime.now(timezone.utc) or int(pending.get("attempts", 0)) >= CODE_ATTEMPTS:
            _write("pairing.json", {})
            self.send_bytes(400, page("Pair", pair_body("That code expired. Run the pair command again.")))
            return
        if not hmac.compare_digest(_hash(code), str(pending["hash"])):
            pending["attempts"] = int(pending.get("attempts", 0)) + 1
            _write("pairing.json", pending)
            self.send_bytes(400, page("Pair", pair_body("That code is not right.")))
            return
        value = secrets.token_urlsafe(32)
        now = inbox.iso(datetime.now(timezone.utc))
        rows = [d for d in devices() if d.get("label") != pending.get("label")]
        rows.append({"label": pending.get("label") or "Phone", "login": self.login(), "hash": _hash(value),
                     "paired_at": now})
        _write("devices.json", rows)
        _write("pairing.json", {})
        inbox.log(f"phone inbox paired: {pending.get('label') or 'Phone'}")
        cookie = f"{COOKIE}={value}; Max-Age={COOKIE_DAYS * 86400}; Path=/; Secure; HttpOnly; SameSite=Strict"
        self.redirect("/", {"Set-Cookie": cookie})


class ExclusiveServer(ThreadingHTTPServer):
    """No address reuse: on Windows SO_REUSEADDR lets a second process bind the same port and take the phone's
    requests (security review). SO_EXCLUSIVEADDRUSE refuses any other bind while this one lives."""
    allow_reuse_address = False

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that hung up mid-reply (a health check past its timeout, the app leaving a held request) is
        normal: no traceback in inbox-server.log for it. Anything else is printed as before."""
        if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def listener_info(port: int) -> tuple[int, str] | None:
    """(pid, command line) of the process listening on <port>, read in one call; (0, '') when nothing listens,
    None when unknown (not Windows, or PowerShell failed)."""
    if os.name != "nt":
        return None
    script = (f"$c = Get-NetTCPConnection -LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue | "
              "Select-Object -First 1; if ($c) { $p = $c.OwningProcess; "
              "\"$p`t\" + (Get-CimInstance Win32_Process -Filter \"ProcessId=$p\").CommandLine }")
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                             capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    pid, _, cmd = (out.stdout or "").strip().partition("\t")
    return (int(pid), cmd.strip()) if pid.isdigit() else (0, "")


def listener_command(port: int) -> str | None:
    """The command line of the process listening on 127.0.0.1:<port>, '' when nothing listens, None when unknown."""
    info = listener_info(port)
    return None if info is None else info[1]


def listener_problem(port: int = PORT) -> str:
    """Why the inbox port is held by something other than this server, or ''."""
    cmd = listener_command(port)
    if not cmd:
        return ""
    if "inbox_server.py" in cmd and " serve" in cmd:
        return ""
    return f"something other than the phone inbox server is listening on port {port}"


# --- the stall guard ---------------------------------------------------------------------------
# Dec 10 2026, 7:13 and 7:17 PM PT: the server held its port but answered nothing for 20 s and more, with 7 CLOSE_WAIT
# sockets (requests the phone had given up on), so Switchboard read "can't reach the laptop". The guard makes such a
# stall leave evidence and end on its own:
#   * every STALL_EVERY_S it asks its own /healthz (STALL_TIMEOUT_S); STALL_MISSES misses in a row, or STUCK_MAX
#     requests running past STUCK_S, and it writes every thread's stack to inbox-server.log, then restarts through
#     its scheduled task (the task's `ensure` starts a fresh server once this one has left the port);
#   * faulthandler writes every thread's stack to inbox-server.log if no Python code runs for HANG_DUMP_S (a frozen
#     process, which nothing inside it can see).
# A gap in the guard's own clock (the laptop slept) starts the count over. Kill switch SWITCHBOARD_INBOX_STALL_GUARD=off.
INFLIGHT: dict[int, list[Any]] = {}
DRAINING = threading.Event()
GUARD_FILE = "stall-guard.json"
GUARD_GAP_S = 15 * 60           # a second stall this soon after a restart alerts instead of restarting again
STALL_EVERY_S = 20
STALL_TIMEOUT_S = 5.0
STALL_MISSES = 2
STUCK_S = WAIT_MAX + 70         # no request runs this long: held polls end at WAIT_MAX, sockets time out at 75 s
STUCK_MAX = 3
STUCK_SKIP = ("/file", "/view", "/api/upload")   # a large file to a slow phone may take long on its own
HANG_DUMP_S = 120
TASK_NAME = r"\switchboard\com.switchboard.phone-inbox"


def stack_dump() -> str:
    """Every thread's stack (file, line, function), names only: no locals, no request data."""
    names = {t.ident: t.name for t in threading.enumerate()}
    lines: list[str] = []
    for ident, frame in sys._current_frames().items():  # noqa: SLF001
        lines.append(f"--- thread {names.get(ident, ident)}")
        lines.extend(f"    {fs.filename.rsplit(os.sep, 1)[-1]}:{fs.lineno} {fs.name}"
                     for fs in traceback.extract_stack(frame))
    return "\n".join(lines)


def stuck_requests(now: float | None = None) -> list[tuple[int, float, str]]:
    """(thread id, seconds, route) of each request running past STUCK_S, on the monotonic clock."""
    now = time.monotonic() if now is None else now
    return [(ident, now - started, route) for ident, (started, route) in list(INFLIGHT.items())
            if now - started > STUCK_S and not str(route).startswith(STUCK_SKIP)]


def _log_stacks(why: str) -> None:
    try:
        sys.stderr.write(f"\n=== {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} phone inbox stall: {why}\n"
                         + stack_dump() + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001  evidence never breaks the guard
        pass


def guard_restarted_recently(now: float | None = None) -> bool:
    data = _read(GUARD_FILE, {})
    at = float(data.get("at", 0) or 0) if isinstance(data, dict) else 0.0
    return 0 < (time.time() if now is None else now) - at < GUARD_GAP_S


def note_guard_restart() -> None:
    try:
        _write(GUARD_FILE, {"at": time.time()})
    except OSError:
        pass


SERVER_LOG_MAX = 2_000_000


def rotate_server_log() -> None:
    """Keep inbox-server.log under about 2 MB (code review): the running server holds it open, so the
    nightly rotate-logs.sh cannot rename it, and a stall can add 45 stack dumps. Called by `serve` before it opens
    anything; `ensure` started it with the log as stderr, so on Windows the rename may still fail, and then the file
    is trimmed in place to its last 1 MB instead."""
    path = inbox.root() / "system" / "state" / "logs" / "inbox-server.log"
    try:
        if path.stat().st_size <= SERVER_LOG_MAX:
            return
    except OSError:
        return
    try:
        os.replace(path, path.with_name(path.name + ".1"))
        return
    except OSError:
        pass
    try:
        with path.open("r+b") as f:
            f.seek(-1_000_000, os.SEEK_END)
            tail = f.read()
            f.seek(0)
            f.write(b"[trimmed to the last 1 MB]\n" + tail[tail.find(b"\n") + 1:])
            f.truncate()
    except OSError:
        return
    try:
        # The stderr handle `ensure` gave this process still points past the old end: without this the next line lands
        # there and the file grows back to its old size, the gap full of NUL bytes (code review pass 7).
        os.lseek(sys.stderr.fileno(), 0, os.SEEK_END)
    except (OSError, ValueError, AttributeError):
        pass


def restart_through_task() -> str:
    """Ask Task Scheduler to run the phone-inbox task (its `ensure` starts a fresh server once this one is gone)."""
    if os.name != "nt" or os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return "no scheduler"
    try:
        # The task ignores a new run while one is running (IgnoreNew), so a /Run that lands during a tick's `ensure`
        # would do nothing and leave the phone with no server for up to 10 minutes (code review).
        # Wait for that tick to finish first, up to 90 s.
        deadline = time.time() + 90   # a deadline, not a count: each query can take 15 s while the laptop pages
        while time.time() < deadline:
            query = bounded_run.run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "CSV", "/NH"],
                                    max(1, min(15, int(deadline - time.time()))))
            if query is None or query.returncode != 0 or '"Running"' not in (query.stdout or ""):
                break
            time.sleep(2)
        out = subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME], capture_output=True, text=True, timeout=20,
                             stdin=subprocess.DEVNULL)
        return "task started" if out.returncode == 0 else f"task refused ({out.returncode})"
    except (OSError, subprocess.SubprocessError) as error:
        return f"task error ({type(error).__name__})"


class StallGuard:
    """Counts self-check misses and stuck requests; `step()` returns "ok", "miss", "stuck" or "restart"."""

    def __init__(self, probe, every: float = STALL_EVERY_S) -> None:
        self.probe = probe          # () -> bool, True when /healthz answered in time
        self.every = every
        self.misses = 0
        self.dumped = False
        self.stuck_before: set[int] = set()
        self.last = time.time()

    def step(self, now: float | None = None, mono: float | None = None) -> str:
        now = time.time() if now is None else now
        gap = now - self.last > self.every * 3   # the laptop slept, or this thread was not scheduled: start over
        self.last = now
        if gap:
            # Requests in flight across a standby only look old (code review): judge nothing on this step.
            self.misses = 0
            self.stuck_before = set()
            return "ok"
        stuck = {ident for ident, _, _ in stuck_requests(mono)}
        if self.probe():
            self.misses = 0
            # Only the same requests stuck on two checks in a row count, so a burst of resumes never restarts it.
            held = stuck & self.stuck_before
            self.stuck_before = stuck
            if len(held) >= STUCK_MAX:
                return "restart"
            if stuck and not self.dumped:
                self.dumped = True
                return "stuck"
            if not stuck:
                self.dumped = False
            return "ok"
        self.stuck_before = stuck
        self.misses += 1
        return "restart" if self.misses >= STALL_MISSES else "miss"


CARD_SWEEP_S = 60


def start_card_sweep() -> None:
    """The one-section rule's periodic check (inbox_cards.py): builds the Inbox every CARD_SWEEP_S even with no
    device asking, so a card that left every section is kept and logged within a minute, not at the next look.
    Kill switch SWITCHBOARD_INBOX_CARD_SWEEP=off."""
    if os.environ.get("SWITCHBOARD_INBOX_CARD_SWEEP", "").lower() == "off":
        return

    def loop() -> None:
        first = True
        while True:
            if not first:
                time.sleep(CARD_SWEEP_S)
            first = False   # the first build runs at start, so the app's first request finds an Inbox ready
            try:
                # Through the one background build: never two builds at once, and its result
                # is the view requests get, so a device rarely waits on a build of its own.
                _kick_view_build().wait()
            except Exception as error:  # noqa: BLE001  the next pass tries again
                _note_once("card-sweep", f"phone inbox: card sweep failed ({type(error).__name__})")

    threading.Thread(target=loop, name="card-sweep", daemon=True).start()


def start_stall_guard(port: int) -> None:
    if os.environ.get("SWITCHBOARD_INBOX_STALL_GUARD", "").lower() == "off":
        return
    dump_file = sys.stderr if sys.stderr and hasattr(sys.stderr, "fileno") else None

    def arm() -> None:
        if dump_file is None:
            return
        try:
            faulthandler.dump_traceback_later(HANG_DUMP_S, repeat=False, file=dump_file)
        except (ValueError, OSError, RuntimeError):
            pass

    guard = StallGuard(lambda: health(port, STALL_TIMEOUT_S) == PROTOCOL)
    held = {"alerted": False}

    def loop() -> None:
        while True:
            arm()
            time.sleep(STALL_EVERY_S)
            try:
                result = guard.step()
            except Exception as error:  # noqa: BLE001  the guard never dies on its own error
                _note_once("guard", f"phone inbox: stall guard error ({type(error).__name__})")
                continue
            if result == "ok":
                held["alerted"] = False
                continue
            stuck = stuck_requests()
            routes = ", ".join(sorted({r for _, _, r in stuck})) or "none"
            if result == "stuck":
                inbox.log(f"phone inbox: {len(stuck)} request(s) running past {STUCK_S} s ({routes}); stacks in inbox-server.log")
                _log_stacks(f"{len(stuck)} stuck request(s): {routes}")
                continue
            if result == "miss":
                inbox.log(f"phone inbox: self-check got no answer in {STALL_TIMEOUT_S:g} s; stacks in inbox-server.log")
                _log_stacks("self-check missed")
                continue
            hung = guard.misses >= STALL_MISSES     # /healthz itself stopped answering
            why = f"{STALL_MISSES} self-checks missed" if hung else f"{len(stuck)} requests stuck ({routes})"
            if guard_restarted_recently():
                # The cause outlived a restart (memory pressure, say): restarting every minute helps nobody. Keep
                # the evidence, tell the owner once, and leave it to the 10-minute ensure (code review).
                if not held["alerted"]:   # one dump per incident, never one every 20 s
                    _log_stacks(f"stalled again within {GUARD_GAP_S // 60} minutes of a restart: {why}")
                    held["alerted"] = True
                    alert_down(f"the server stalled again soon after a restart ({why})")
                continue
            _log_stacks(f"restarting: {why}")
            note_guard_restart()
            DRAINING.set()   # /healthz refuses from here, so `ensure` replaces this server instead of keeping it
            how = restart_through_task()
            inbox.log(f"phone inbox: stalled ({why}); restarting through its scheduled task: {how}")
            if not hung and how != "task started":
                DRAINING.clear()   # it still answers: keep serving rather than leave the phone with nothing
                continue
            os._exit(3)   # leave the port now: the task's ensure starts a fresh server

    threading.Thread(target=loop, name="stall-guard", daemon=True).start()


def serve(port: int) -> int:
    refusal = live_port_refusal(port)
    if refusal:
        print(f"phone inbox: {refusal}", file=sys.stderr)
        return 1
    rotate_server_log()   # on Windows this process's stderr holds the log, so this trims in place (ensure rotated it)
    server = ExclusiveServer((HOST, port), Handler)
    server.daemon_threads = True
    start_stall_guard(port)
    load_saved_view()                # the last good Inbox answers while the first build runs
    start_card_sweep()               # the one-section rule's minute check
    import phone_feed  # noqa: PLC0415
    phone_feed.start_purge()         # the phone feed's 14-day limit holds with no phone posting
    phone_console.start_flusher()   # queued phone messages reach CoS once the inject guard lets them through
    phone_console.start_cos_watch()  # the CoS feed is built in the background; requests read it from memory
    try:
        import cos_dialog  # noqa: PLC0415  a dialog in the CoS pane reaches the phone
        cos_dialog.start_watch()
    except Exception as error:  # noqa: BLE001
        inbox.log(f"cos dialog: the watch did not start ({type(error).__name__})")
    phone_files.warm()               # Switchboard 1.5.4: the Files list builds before the first tap
    warm_workers()                   # the Workers lists and wmux tabs before the first tap
    inbox_echo.start()               # Inbox sends reach CoS as batched [INBOX ANSWER] lines
    load_jobs()
    inbox.log(f"phone inbox serving on http://{HOST}:{port} (code {RUNNING_CODE})")
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


def health(port: int, timeout: float = 1.5, path: str = "/healthz") -> str:
    """The /healthz body ("switchboard-inbox <n>"), or "" when nothing answers. Reads to the end of the reply: the handler
    writes the headers and the body separately, and on Windows the first recv holds only the headers, so a single
    recv never saw the body and `ensure` started a second server every tick (Dec 8 2026)."""
    try:
        with socket.create_connection((HOST, port), timeout=timeout) as sock:
            sock.sendall(f"GET {path} HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n".encode())
            data = b""
            while len(data) < 8192:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
    except OSError:
        return ""
    head, _, body = data.partition(b"\r\n\r\n")
    return body.decode("utf-8", "replace").strip() if b" 200 " in head.split(b"\r\n", 1)[0] else ""


def answers(port: int, timeout: float = 1.5) -> bool:
    return health(port, timeout) == PROTOCOL


PROBE_TIMEOUT_S = 5.0   # the health probe's wait ("GET 9791 with a 5 s timeout")
PROBE_GAP_S = 3.0


def busy_listener(port: int) -> str:
    """What /healthz says once given longer (a busy server, not a dead one), or "". a 1.5 s miss
    made `ensure` start a second server, which died on the port (WinError 10048) after logging "started". Two
    PROBE_TIMEOUT_S probes PROBE_GAP_S apart; both missing means the server is hung."""
    for attempt in range(2):
        if attempt:
            time.sleep(PROBE_GAP_S)
        seen = health(port, PROBE_TIMEOUT_S)
        if seen:
            return seen
    return ""


def port_free(port: int) -> bool:
    """True when nothing holds 127.0.0.1:<port> (a test bind, closed at once), so a fresh server can take it."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def stop_hung(port: int) -> str:
    """Stop our own `serve` that holds the port but missed both probes (Dec 10 2026: it held the port
    and answered nothing, and `ensure` left it running, so the phone could not reach CoS until CoS restarted it by
    hand). Only a listener whose command line is this script's `serve` is stopped, with its child processes.
    Returns "stopped", "" when no such listener, or why it could not."""
    info = listener_info(port)
    pid, cmd = info if info else (0, "")
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" and port == 9791:
        return ""   # a test never stops the live server
    # Only this checkout's own server (code review): a worktree's ensure never stops main's, and the other way round.
    if not pid or pid == os.getpid() or not same_script(cmd) or " serve" not in cmd:
        return ""
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, timeout=20,
                       stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return "the hung inbox server could not be stopped"
    for _ in range(40):
        if port_free(port):
            inbox.log(f"phone inbox: the server held port {port} but missed two {PROBE_TIMEOUT_S:g} s health probes; "
                      "stopped it to start a fresh one")
            return "stopped"
        time.sleep(0.25)
    return "the hung inbox server is still on the port"


def alert_down(why: str) -> None:
    """One phone event (sent once the server answers again) and a log line, only when a restart failed."""
    inbox.log(f"phone inbox: restart failed: {why}")
    try:
        import app_push  # noqa: PLC0415
        app_push._append(app_push.repo_root(inbox.root()), "inbox-server",  # noqa: SLF001  one writer
                         {"title": "Switchboard server did not restart",
                          "body": "The laptop's Switchboard server stopped answering and a restart failed. "
                                  "CoS can restart it: Start-ScheduledTask '\\switchboard\\com.switchboard.phone-inbox'.",
                          "priority": "high"})
    except Exception:  # noqa: BLE001  the log line stands
        pass


def protocol_version(text: str) -> int:
    m = re.fullmatch(r"switchboard-inbox (\d+)", text or "")
    return int(m.group(1)) if m else 0


def replace_older(port: int, seen: str = "") -> str:
    """Stop an older inbox server (a lower PROTOCOL number) so the current code can take the port: new code lands on
    main while the old server keeps running, and nothing else would ever restart it. A newer server is left alone,
    so a stale checkout never fights it. Only the process whose command line is this script's `serve`, read in the
    same call as its pid, is stopped. Returns what happened, for the ensure log."""
    seen = seen or health(port)
    old = protocol_version(seen)
    if not old or old >= protocol_version(PROTOCOL):
        return ""
    info = listener_info(port)
    pid, cmd = info if info else (0, "")
    if "inbox_server.py" not in cmd or " serve" not in cmd or not pid or pid == os.getpid():
        return f"an older inbox server ({seen}) holds port {port} and could not be stopped"
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return f"an older inbox server ({seen}) could not be stopped"
    for _ in range(40):
        if not health(port, 0.3):
            inbox.log(f"phone inbox: replaced an older server ({seen})")
            return "replaced"
        time.sleep(0.25)
    return f"an older inbox server ({seen}) is still on port {port}"


def code_status(port: int) -> dict[str, Any]:
    """The running server's /healthz/code, or {} (nothing answers, or a server older than protocol 5)."""
    try:
        data = json.loads(health(port, 2.0, "/healthz/code") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def main_checkout() -> bool:
    """This file sits in the main switchboard checkout (its .git is a folder), not in a worker's worktree (a .git file)."""
    return (Path(__file__).resolve().parents[2] / ".git").is_dir()


def same_script(cmd: str) -> bool:
    """The listener runs this very file (this checkout), so its code is ours to update. Main's copy also owns a
    server a worker's worktree started by mistake (code review): it could never be stopped or
    updated otherwise, and every tick would start a server that died on the port."""
    norm = lambda s: os.path.normcase(str(s)).replace("/", "\\")
    if norm(Path(__file__).resolve()) in norm(cmd):
        return True
    return main_checkout() and bool(re.search(r"\\switchboard\\worktrees\\rt-[0-9a-f]{12}\\system\\scripts\\inbox_server\.py",
                                              norm(cmd)))


def restart_for_code(port: int) -> str:
    """Stop the running server when its code differs from the files on disk, it is idle, and it runs from this same
    checkout (a worktree's ensure never stops main's server). '' when nothing to do; "busy" defers to the next tick;
    "replaced" when stopped. fixes that landed waited for a PROTOCOL bump to go live."""
    status = code_status(port)
    if not status.get("code") or status.get("code") == code_fingerprint():
        return ""
    if int(status.get("busy") or 0):
        inbox.log("phone inbox: code changed, restart waits while an answer or message is in flight")
        return "busy"
    info = listener_info(port)
    pid, cmd = info if info else (0, "")
    if not pid or pid == os.getpid() or " serve" not in cmd or not same_script(cmd):
        return ""
    # Ask again right before the stop (listener_info takes seconds): still the same server, still idle, still old.
    again = code_status(port)
    if again.get("pid") not in (None, pid) or again.get("code") != status.get("code") or int(again.get("busy") or 0):
        return "busy" if int(again.get("busy") or 0) else ""
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return "the server with older code could not be stopped"
    for _ in range(40):
        if not health(port, 0.3):
            inbox.log(f"phone inbox: restarted for a code change ({status.get('code')} -> {code_fingerprint()})")
            return "replaced"
        time.sleep(0.25)
    return "the server with older code is still on the port"


def live_port_refusal(port: int) -> str:
    """Only the main checkout serves the live port: a worker's worktree is dropped when its task
    lands, which would take the phone's server with it."""
    if port == 9791 and not main_checkout() and os.environ.get("SWITCHBOARD_TEST_SANDBOX") != "1":
        return "the live port belongs to the main checkout's server; run this from there"
    return ""


def command_ensure(args: argparse.Namespace) -> int:
    if os.environ.get("SWITCHBOARD_INBOX", "").lower() == "off":
        print("phone inbox: off (SWITCHBOARD_INBOX=off)")
        return 0
    refusal = live_port_refusal(args.port)
    if refusal:
        print(f"phone inbox: {refusal}", file=sys.stderr)
        return 1
    pending = _read("pairing.json", {})
    if not devices() and not (isinstance(pending, dict) and pending.get("hash")):
        print("phone inbox: no paired phone and no pairing waiting, so not started")
        return 0
    problem = listener_problem(args.port)
    if problem:
        print(f"phone inbox: {problem}; not trusting it. Find and stop that program before pairing.", file=sys.stderr)
        return 1
    try:
        phone_uploads.prune()   # attached images past their 30 days or the size cap, every 10-minute tick
    except OSError:
        pass
    restarted = ""
    if answers(args.port):
        restarted = restart_for_code(args.port)
        if restarted in ("", "busy"):
            print(f"phone inbox: already serving on http://{HOST}:{args.port}"
                  + ("; new code waits until it is idle" if restarted == "busy" else ""))
            return 0
        if restarted != "replaced":
            print(f"phone inbox: {restarted}", file=sys.stderr)
            return 1
    slow = "" if restarted == "replaced" or health(args.port) else busy_listener(args.port)
    if slow.startswith("switchboard-inbox ") and protocol_version(slow) >= protocol_version(PROTOCOL):
        # An inbox server answered, only slowly: never start a second one beside it (it would die on the port).
        print(f"phone inbox: already serving on http://{HOST}:{args.port} (slow to answer; left running)")
        return 0
    hung = "" if slow or restarted == "replaced" else stop_hung(args.port)
    if hung and hung != "stopped":
        print(f"phone inbox: {hung}", file=sys.stderr)
        alert_down(hung)
        return 1
    if hung == "stopped":
        restarted = "replaced"
    replaced = "" if restarted == "replaced" or not (slow or health(args.port, 6.0)) else replace_older(args.port, slow)
    if replaced and replaced != "replaced":
        print(f"phone inbox: {replaced}", file=sys.stderr)
        return 1
    if not replaced and (slow or health(args.port)).startswith("switchboard-inbox "):
        print(f"phone inbox: a newer inbox server is already serving on port {args.port}; leaving it")
        return 0
    cmd = [sys.executable, str(Path(__file__).resolve()), "serve", "--port", str(args.port)]
    log_path = inbox.root() / "system" / "state" / "logs" / "inbox-server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rotate_server_log()   # before this process opens it: a rename works when no old server holds the file
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "close_fds": True,
                              "cwd": str(inbox.root())}
    with log_path.open("a", encoding="utf-8") as err:
        kwargs["stderr"] = err
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(cmd, **kwargs)
    for _ in range(40):
        if answers(args.port, 0.5):
            problem = listener_problem(args.port)
            if problem:
                print(f"phone inbox: {problem}", file=sys.stderr)
                return 1
            print(f"phone inbox: started on http://{HOST}:{args.port}")
            return 0
        time.sleep(0.25)
    print("phone inbox: did not answer after starting; see system/state/logs/inbox-server.log", file=sys.stderr)
    if restarted == "replaced":
        alert_down("the fresh server did not answer after starting")
    return 1


def command_pair(args: argparse.Namespace) -> int:
    found = agent_shell()
    if found or not sys.stdin.isatty():
        print("Pairing is the owner's, at the laptop, in your own PowerShell window "
              f"({'agent shell: ' + ', '.join(found) if found else 'no keyboard attached'}).", file=sys.stderr)
        return 2
    host = tailnet_host()
    if not host:
        print("Tailscale is not signed in on this laptop, so the phone cannot reach the inbox yet.", file=sys.stderr)
        return 1
    confirm = input(f"Pair a phone named {args.label!r} with the inbox at https://{host}:{TS_PORT}? Type yes: ")
    if confirm.strip().lower() != "yes":
        print("Not paired.")
        return 1
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    expires = datetime.now(timezone.utc) + timedelta(minutes=CODE_MINUTES)
    _write("pairing.json", {"hash": _hash(code), "expires_at": inbox.iso(expires), "attempts": 0, "label": args.label})
    rc = command_ensure(argparse.Namespace(port=args.port))
    app_link, web_link = pair_links(host, code)
    print()
    if print_qr(app_link):
        print(f"  1. On the {args.label}, open the switchboard Inbox app and tap Scan, then point it at this QR code.")
    else:
        print(f"  1. On the {args.label}, open the switchboard Inbox app and tap Scan (QR printing needs: pip install segno).")
    print(f"  2. Check the app shows {code[:4]}-{code[4:]}, then tap Pair. Nothing to type. Good for {CODE_MINUTES} minutes.")
    print(f"  Without the app: open {web_link} on the phone, or https://{host}:{TS_PORT}/pair and type the code.")
    print("  Revoke a lost phone with: inbox_server.py revoke <name>")
    return rc


def pair_links(host: str, code: str) -> tuple[str, str]:
    """(app link, browser link) for one pairing code. Both carry only the one-time code (10 minutes, 5 tries)."""
    return (f"{APP_SCHEME}://pair?host={quote(host, safe='')}&port={TS_PORT}&code={code}",
            f"https://{host}:{TS_PORT}/pair?code={code}")


def print_qr(text: str) -> bool:
    """Print `text` as a QR code in the terminal. False when segno is missing or the terminal cannot draw it."""
    try:
        import segno  # noqa: PLC0415
        segno.make(text, error="m").terminal(compact=True, border=2)
        return True
    except Exception:
        return False


def command_devices(args: argparse.Namespace) -> int:
    rows = devices()
    if not rows:
        print("No phone is paired with the inbox.")
    for d in rows:
        print(f"{d.get('label')}: paired {d.get('paired_at')} as {d.get('login')}")
    return 0


def command_revoke(args: argparse.Namespace) -> int:
    if agent_shell():
        print("Revoking is the owner's, in your own PowerShell window.", file=sys.stderr)
        return 2
    rows = devices()
    keep = [] if args.label == "all" else [d for d in rows if d.get("label") != args.label]
    _write("devices.json", keep)
    print(f"Revoked {len(rows) - len(keep)} phone(s). It takes effect on the next request; no restart needed.")
    return 0


def command_status(args: argparse.Namespace) -> int:
    up = answers(args.port)
    print(f"phone inbox: {'serving' if up else 'not running'} on http://{HOST}:{args.port}; "
          f"{len(devices())} phone(s) paired; tailnet page https://{tailnet_host() or '<not signed in>'}:{TS_PORT}")
    return 0 if up else 1


FIXTURES = Path(__file__).resolve().parent / "fixtures"


def demo_data() -> dict[str, Any]:
    """The page's items from the invented demo ledger and feed (no real asks), at a fixed time."""
    import tempfile
    saved = {k: os.environ.get(k) for k in ("RUNNING_TASKS_FILE", "INBOX_FEED_FILE", "INBOX_NOW", "INBOX_STATE_DIR")}
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(RUNNING_TASKS_FILE=str(FIXTURES / "inbox-demo-ledger.json"),
                          INBOX_FEED_FILE=str(FIXTURES / "inbox-demo-feed.json"),
                          INBOX_NOW="2026-12-09T02:45:00Z", INBOX_STATE_DIR=tmp)
        try:
            return inbox.collect()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def command_render(args: argparse.Namespace) -> int:
    """A static copy of the page for screenshots: inline style, no links that do anything."""
    data = demo_data() if args.demo else inbox.collect()
    if args.confirm:
        item = data["items"][0]
        opt = next(o for o in item["options"] if o["lean"] or o["default"]) if any(
            o["lean"] or o["default"] for o in item["options"]) else item["options"][0]
        body = confirm_body(item, f"{opt['letter']} · {opt['label']}", opt["reply"], effect(item, opt), "preview")
    else:
        body = inbox_body(data, live=False)
    Path(args.out).write_bytes(page("Waiting on you", body, inline_css=True))
    print(args.out)
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    for name, func in (("serve", None), ("ensure", command_ensure), ("status", command_status), ("pair", command_pair),
                       ("devices", command_devices)):
        p = sub.add_parser(name)
        p.add_argument("--port", type=int, default=PORT)
        if name == "pair":
            p.add_argument("--label", default=DEVICE_LABELS[0], choices=DEVICE_LABELS)
        p.set_defaults(func=func or (lambda a: serve(a.port)))
    rv = sub.add_parser("revoke")
    rv.add_argument("label")
    rv.set_defaults(func=command_revoke)
    rd = sub.add_parser("render")
    rd.add_argument("--out", required=True)
    rd.add_argument("--demo", action="store_true", help="the invented items in fixtures/inbox-demo-*.json, not the live ones")
    rd.add_argument("--confirm", action="store_true", help="the confirm screen for the first item")
    rd.set_defaults(func=command_render)
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

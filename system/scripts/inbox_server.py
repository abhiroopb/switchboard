#!/usr/bin/env python3
"""inbox_server.py: the phone inbox page, served on 127.0.0.1 and reached only through its own tailscale serve port.

The page shows the same live asks as `inbox.py list`, as cards: a one-line summary, the options as labelled
buttons with the default or lean marked and the exact reply each sends, and the context folded below. A tap opens
a confirm screen that repeats the exact reply and what it does; only its Send button changes anything. A follow-up
step card also has "Dismiss, it is done" (rt-0e76a278cda6), which opens its own confirm screen;
only its Dismiss button closes the step (inbox.dismiss: CoS Review record and to-do, nothing sent to a worker).

Safety, from its security review (rt-9ec7257b48de):

* Own origin. The server binds 127.0.0.1:9791 only; `tailscale serve --bg --https=8443 http://127.0.0.1:9791`
  (the owner runs it once) publishes it to the tailnet on its own HTTPS port, never as a path
  beside the wmux console, so nothing on this page can reach wmux's Control scope. Funnel stays off.
* Two checks on every request but /healthz: the Tailscale-User-Login header serve adds, and a paired-phone cookie
  (`__Host-` prefix, Secure, HttpOnly, SameSite=Strict). Only a SHA-256 of the cookie is kept, in a private
  folder outside any synced folder (%LOCALAPPDATA%\\switchboard\\inbox), which agents may not read or write (settings
  deny and a guardrail rule). The cookie matters because any local program can reach the loopback port and fake the header.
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

Pairing happens at the laptop only: `python inbox_server.py pair` in {{OWNER_FIRST}}'s own PowerShell (it refuses agent shells
and needs a keyboard) prints a one-time code, valid 10 minutes, and the page address. On the phone, with Tailscale
on, open https://<laptop>.<tailnet>.ts.net:8443/pair and type the code.

Commands::

    python3 system/scripts/inbox_server.py serve [--port 9791]   # foreground
    python3 system/scripts/inbox_server.py ensure                 # start detached when paired or pairing; else no-op
    python3 system/scripts/inbox_server.py status                 # exit 0 when it answers
    python3 system/scripts/inbox_server.py pair [--label Phone]   # {{OWNER_FIRST}} only, at the laptop
    python3 system/scripts/inbox_server.py devices                # paired phones (labels and dates only)
    python3 system/scripts/inbox_server.py revoke <label|all>     # {{OWNER_FIRST}} only
    python3 system/scripts/inbox_server.py render --out page.html [--demo]   # a static copy for screenshots

Environment: INBOX_PORT (9791), INBOX_PRIVATE_DIR (tests), INBOX_HOST (the tailnet name; read from
`tailscale status --json` otherwise), INBOX_TS_PORT (8443), SWITCHBOARD_INBOX=off (ensure does nothing).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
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
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import app_push  # noqa: E402
import inbox  # noqa: E402
import phone_console  # noqa: E402

HOST = "127.0.0.1"
PORT = int(os.environ.get("INBOX_PORT") or 9791)
TS_PORT = int(os.environ.get("INBOX_TS_PORT") or 8443)
# 2: /api/events and the pre-filled pair link (rt-8b37fec7be6f); ensure replaces older.
# 3: the switchboard Remote app's CoS chat, Workers and file viewer (/api/cos, /api/workers, /api/worker, /api/resolve,
#    /view, /file; phone_console.py, rt-3c03453d8fe8).
PROTOCOL = "switchboard-inbox 3"
APP_HEADER = "X-SWITCHBOARD-App"         # the app's JSON POSTs carry it: a cross-site form cannot set a custom header
POLL_MAX = 25                     # seconds /api/cos and /api/workers hold a request open when nothing changed
HELD = threading.BoundedSemaphore(6)   # held console requests at once; past that a request answers at once
COOKIE = "__Host-switchboard_inbox"
COOKIE_DAYS = 90
CODE_MINUTES = 10
CODE_ATTEMPTS = 5
TOKEN_SECONDS = 600
AGENT_VARS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AMP_THREAD_ID", "SWITCHBOARD_WORKER_ID", "SWITCHBOARD_WORKER_TASK_ID",
              "SWITCHBOARD_SCHEDULED_JOB")
CSP = ("default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; "
       "base-uri 'none'")
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
# The link scheme the Switchboard Remote Android app registers for pairing (rt-8b37fec7be6f): <scheme>://pair?...
# The app keeps the scheme it shipped with, so it is written in two pieces here.
APP_SCHEME = "pm" + "osinbox"
WAIT_MAX = 50                     # seconds /api/events holds a request open when nothing is new


# --- private state (outside any synced folder) -------------------------------------------------------------------------------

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


def devices() -> list[dict[str, Any]]:
    data = _read("devices.json", [])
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


def tailnet_host() -> str:
    """This laptop's tailnet name (<laptop>.<tailnet>.ts.net), read-only from `tailscale status --json`."""
    forced = os.environ.get("INBOX_HOST")
    if forced:
        return forced.lower().rstrip(".")
    if _host_cache.get("at", 0) > time.time() - 300:
        return _host_cache["name"]
    name = ""
    try:
        out = subprocess.run([tailscale_exe(), "status", "--json"], capture_output=True, text=True, timeout=10)
        name = str((json.loads(out.stdout).get("Self") or {}).get("DNSName") or "").lower().rstrip(".")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    _host_cache.update(name=name, at=time.time())
    return name


def page_origin() -> str:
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


# --- rendering -----------------------------------------------------------------------------------------------------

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
    # Note, compare and artifact links become anchors; the app opens them in its own viewer (rt-3c03453d8fe8).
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
        # rt-0e76a278cda6: a step already done closes from the card, after a confirm screen.
        href = (f"/dismiss?k={esc(quote(item['key'], safe=''))}&amp;v={esc(item['version'])}" if live else "#")
        other += f'<div class="row"><a class="btn secondary" href="{href}">Dismiss, it is done</a></div>'
    return (f'<article class="card"><p class="ws"><span>{esc(item["workstream_name"])}</span>'
            f'<span class="kind">{esc(item["kind"])}</span><span>{esc(item["age"])}</span></p>'
            f'<h3 class="summary">{esc(item["summary"])}</h3><ol class="options">{"".join(opts)}</ol>{other}'
            f'<details class="ctx"><summary>Context</summary>{"".join(ctx)}</details></article>')


def inbox_body(data: dict[str, Any], *, flash: str = "", flash_ok: bool = True, live: bool = True) -> str:
    asks = [i for i in data["items"] if i["kind"] not in inbox.STEP_KINDS]
    steps = [i for i in data["items"] if i["kind"] in inbox.STEP_KINDS]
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

    # -- responses
    def send_bytes(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8",
                   extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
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
        want = tailnet_host()
        if not want:
            return False
        for header in ("Host", "X-Forwarded-Host"):
            value = (self.headers.get(header) or "").lower().strip()
            if header == "X-Forwarded-Host" and not value:
                continue
            if value not in (want, f"{want}:{TS_PORT}"):
                return False
        return True

    def login(self) -> str:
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
        for device in devices():
            if hmac.compare_digest(str(device["hash"]), digest) and device.get("login") == login:
                return device
        return None

    def form(self) -> dict[str, str]:
        try:
            length = max(0, min(int(self.headers.get("Content-Length") or 0), 8192))
        except ValueError:
            length = 0
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}

    def gate(self, *, post: bool, need_device: bool = True) -> bool:
        if not self.host_ok():
            self.deny("Open the inbox through its tailnet address.")
            return False
        if not self.login():
            self.deny("The inbox answers only over Tailscale.")
            return False
        if post and not self.origin_ok():
            self.deny("This form did not come from the inbox page.")
            return False
        if need_device and not self.paired_device():
            self.redirect("/pair")
            return False
        return True

    # -- routes
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path == "/healthz":
            self.send_bytes(200, PROTOCOL.encode(), "text/plain; charset=utf-8")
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
        if url.path in ("/api/cos", "/api/workers", "/api/worker", "/api/resolve"):
            if self.api_gate():
                self.api_console(url.path, query)
            return
        if url.path in ("/view", "/file"):
            if self.api_gate(html_reply=True):
                self.serve_file(url.path, query.get("ref", ""))
            return
        if not self.gate(post=False):
            return
        if url.path == "/":
            result = _results.get(query.get("r", ""), {})
            data = inbox.collect()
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
        url = urlsplit(self.path)
        if url.path == "/api/cos/send":
            self.api_send()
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
            reply = f"Answer to your question: {text}" if item["kind"] == "question" else text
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
        if not self.host_ok() or not self.login():
            self.send_json(403, {"error": "tailnet only"})
            return
        if not self.paired_device():
            self.send_json(401, {"error": "not paired"})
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
                self.send_json(200, {"latest": app_push.latest_id(root), "events": [], "asks": self.ask_count()})
                return
            deadline = time.time() + wait
            events = app_push.after(seen, root)
            while not events and time.time() < deadline:
                time.sleep(1.0)
                if not self.paired_device():   # revoked while held: stop at once
                    self.send_json(401, {"error": "not paired"})
                    return
                events = app_push.after(seen, root)
        except app_push.Unreadable:
            self.send_json(503, {"error": "events unreadable, try again"})   # never "nothing new": no replay
            return
        latest = max([seen] + [e["id"] for e in events])
        self.send_json(200, {"latest": latest, "events": events, "asks": self.ask_count()})

    # -- the switchboard Remote app: CoS chat, Workers, files (phone_console.py, rt-3c03453d8fe8) -----------------------

    def api_gate(self, *, html_reply: bool = False) -> bool:
        """The page's three checks (tailnet Host, Tailscale login, paired cookie), answered as JSON or a plain
        refusal page instead of a redirect."""
        if not self.host_ok() or not self.login():
            if html_reply:
                self.send_bytes(403, phone_console.refused_page())
            else:
                self.send_json(403, {"error": "tailnet only"})
            return False
        if not self.paired_device():
            if html_reply:
                self.send_bytes(401, phone_console.refused_page())
            else:
                self.send_json(401, {"error": "not paired"})
            return False
        return True

    def held(self, query: dict[str, str], make) -> dict[str, Any]:
        """make() now, or, when the app already has version `v`, once it changes (at most `wait` seconds, max 25)."""
        try:
            wait = max(0, min(int(query.get("wait", "0")), POLL_MAX))
        except ValueError:
            wait = 0
        seen = query.get("v", "")
        data = make()
        if not seen or data.get("version") != seen or not wait or not HELD.acquire(blocking=False):
            return data
        try:
            deadline = time.time() + wait
            while data.get("version") == seen and time.time() < deadline:
                time.sleep(1.0)
                if not self.paired_device():
                    return {}
                data = make()
            return data
        finally:
            HELD.release()

    def api_console(self, path: str, query: dict[str, str]) -> None:
        try:
            if path == "/api/cos":
                data = self.held(query, phone_console.cos_view)
            elif path == "/api/workers":
                data = self.held(query, phone_console.workers_view)
            elif path == "/api/worker":
                data = phone_console.worker_detail(query.get("ref", "")) or {}
                if not data:
                    self.send_json(404, {"error": "no such tab"})
                    return
            else:
                data = phone_console.resolve_payload(query.get("ref", ""))
        except Exception as error:  # noqa: BLE001
            inbox.log(f"phone console: {path} failed ({type(error).__name__})")
            self.send_json(503, {"error": "try again"})
            return
        if not data:
            self.send_json(401, {"error": "not paired"})
            return
        self.send_json(200, data)

    def api_send(self) -> None:
        """POST /api/cos/send {"text": "..."}: the owner's message into CoS through the inject guard, or queued.
        JSON only, with the app's header and this page's own Origin (the app sends it)."""
        if not self.api_gate():
            return
        if self.headers.get(APP_HEADER) != "1" or not (self.headers.get("Content-Type") or "").startswith("application/json"):
            self.send_json(403, {"error": "app only"})
            return
        if not self.origin_ok():   # exact origin, port included: a page on wmux's port 443 is refused
            self.send_json(403, {"error": "wrong origin"})
            return
        try:
            length = max(0, int(self.headers.get("Content-Length") or 0))
        except ValueError:
            length = 0
        if length > 16384:
            self.send_json(413, {"error": "too long"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except (ValueError, UnicodeError):
            body = {}
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str) or not text.strip():
            self.send_json(400, {"error": "empty"})
            return
        out = phone_console.send_to_cos(text)
        self.send_json(200 if out.get("state") in ("delivered", "queued", "unconfirmed") else 400, out)

    def serve_file(self, path: str, ref: str) -> None:
        """/view: a note, compare page or image as a page; /file: an image's or PDF's bytes. Only what
        phone_console.refusal allows; anything else gets the same "Not available on the phone" page."""
        target = phone_console.resolve(ref)
        if not isinstance(target, phone_console.Target) or phone_console.refusal(target):
            self.send_bytes(403, phone_console.refused_page())
            return
        if path == "/view":
            if target.kind == "pdf":
                self.send_bytes(403, phone_console.refused_page())   # PDFs open in the app's own viewer
                return
            self.send_bytes(200, phone_console.render_view(target))
            return
        ext = target.path.suffix.lower()
        ctype = phone_console.IMAGE_TYPES.get(ext) or ("application/pdf" if ext == ".pdf" else "")
        if not ctype:
            self.send_bytes(403, phone_console.refused_page())
            return
        self.send_bytes(200, target.path.read_bytes(), ctype,
                        extra={"Content-Disposition": "inline", "Content-Security-Policy": "default-src 'none'; sandbox"})

    @staticmethod
    def ask_count() -> int:
        try:
            return sum(1 for i in inbox.collect()["items"] if i["kind"] not in inbox.STEP_KINDS)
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
    requests (security review, rt-9ec7257b48de). SO_EXCLUSIVEADDRUSE refuses any other bind while this one lives."""
    allow_reuse_address = False

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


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


def serve(port: int) -> int:
    server = ExclusiveServer((HOST, port), Handler)
    server.daemon_threads = True
    phone_console.start_flusher()   # queued phone messages reach CoS once the inject guard lets them through
    inbox.log(f"phone inbox serving on http://{HOST}:{port}")
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


def health(port: int, timeout: float = 1.5) -> str:
    """The /healthz body ("switchboard-inbox <n>"), or "" when nothing answers. Reads to the end of the reply: the handler
    writes the headers and the body separately, and on Windows the first recv() holds only the headers, so a single
    recv() never saw the body and `ensure` started a second server every tick (rt-8b37fec7be6f)."""
    try:
        with socket.create_connection((HOST, port), timeout=timeout) as sock:
            sock.sendall(b"GET /healthz HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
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


def protocol_version(text: str) -> int:
    m = re.fullmatch(r"switchboard-inbox (\d+)", text or "")
    return int(m.group(1)) if m else 0


def replace_older(port: int) -> str:
    """Stop an older inbox server (a lower PROTOCOL number) so the current code can take the port: new code lands on
    main while the old server keeps running, and nothing else would ever restart it. A newer server is left alone,
    so a stale checkout never fights it. Only the process whose command line is this script's `serve`, read in the
    same call as its pid, is stopped. Returns what happened, for the ensure log."""
    seen = health(port)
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


def command_ensure(args: argparse.Namespace) -> int:
    if os.environ.get("SWITCHBOARD_INBOX", "").lower() == "off":
        print("phone inbox: off (SWITCHBOARD_INBOX=off)")
        return 0
    pending = _read("pairing.json", {})
    if not devices() and not (isinstance(pending, dict) and pending.get("hash")):
        print("phone inbox: no paired phone and no pairing waiting, so not started")
        return 0
    problem = listener_problem(args.port)
    if problem:
        print(f"phone inbox: {problem}; not trusting it. Find and stop that program before pairing.", file=sys.stderr)
        return 1
    if answers(args.port):
        print(f"phone inbox: already serving on http://{HOST}:{args.port}")
        return 0
    replaced = replace_older(args.port)
    if replaced and replaced != "replaced":
        print(f"phone inbox: {replaced}", file=sys.stderr)
        return 1
    if not replaced and health(args.port).startswith("switchboard-inbox "):
        print(f"phone inbox: a newer inbox server is already serving on port {args.port}; leaving it")
        return 0
    cmd = [sys.executable, str(Path(__file__).resolve()), "serve", "--port", str(args.port)]
    log_path = inbox.root() / "system" / "state" / "logs" / "inbox-server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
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
    return 1


def command_pair(args: argparse.Namespace) -> int:
    found = agent_shell()
    if found or not sys.stdin.isatty():
        print("Pairing is {{OWNER_FIRST}}'s, at the laptop, in your own PowerShell window "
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
        print(f"  1. On the {args.label}, open the Switchboard Remote app and tap Scan, then point it at this QR code.")
    else:
        print(f"  1. On the {args.label}, open the Switchboard Remote app and tap Scan (QR printing needs: pip install segno).")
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
        print("Revoking is {{OWNER_FIRST}}'s, in your own PowerShell window.", file=sys.stderr)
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
            p.add_argument("--label", default="Phone")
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

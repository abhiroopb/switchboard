#!/usr/bin/env python3
"""Cheap guards for Claude in Chrome (the Claude extension in the owner's main Brave).

Claude in Chrome stays in the main Brave profile and is the signed-in path. The extension
talks to Claude Code over native messaging, so none of owner_browser.py's controls (the
lease, the signedInNeed log, the cookie-script refusal) sit in its path. This file puts
the cheap ones back as a Claude Code PreToolUse hook on `mcp__claude-in-chrome__*`
(wired in system/claude-marketplace/plugins/switchboard/hooks/hooks.json):

  - logs every call (tool, decision, host names only, the stated need) to
    <main>/.state/claude-in-chrome.jsonl; never a full URL, page text, or tab title
  - refuses scheduled jobs and SWITCHBOARD_TEST_SANDBOX runs
  - refuses a worker that started with no signed-in need (no web step in its brief, no
    `Browser: signed-in <reason>` line, nothing inherited, no workstream config line)
  - refuses bank, email, payment, password-manager, private-topic, and Claude
    account hosts unless the brief carries `Browser: owner-named <host> ...: <owner's
    words>`; in an owner tab (no worker env) the same hosts become a permission prompt.
    Google's own sign-in and consent host (accounts.google.com) is allowed: Google sign-in
    on the owner's account is a worker step
  - refuses the Cloudflare Access and login-method settings the owner keeps dashboard-only,
    whatever the brief says (an owner tab gets a permission prompt)
  - refuses typing or sending a key- or token-shaped value or a card number (an owner tab
    gets a permission prompt): workers sign in with Brave's saved sign-ins, never by value
  - refuses browser-internal pages (brave://, chrome://, chrome-extension://, file://)
  - refuses page scripts that touch cookies, web storage, IndexedDB, credentials, or
    password fields
  - fails closed: an error in the guard refuses the call

Limits: it sees only what a tool call names. A click that follows a link to a bank, or
a page the owner already had open, carries no URL to check. Sites are matched by host
suffix, so a custom domain a bank uses for sign-in needs adding to
local/claude-in-chrome-sensitive-domains.txt (one host per line, # comments).

Launch side: dispatch.py launch_command_for adds `--chrome` to a Claude worker only when
SWITCHBOARD_CLAUDE_IN_CHROME=on for the machine and a signed-in need is stated, so every other
worker starts without the extension (the docs warn about context cost and Windows
named-pipe conflicts between sessions). The need comes from, in order: the brief's own
`Browser: signed-in` line (after a steer continuation's one-line preamble), a web step in the
brief, the line or web step in the brief of a task it continues, or `browser_signed_in:
<reason>` in the workstream's config.yaml, for a workstream whose work routinely needs the
owner's sign-ins. A continuation never inherits `Browser: owner-named`: bank and email hosts
stay per brief.

Web steps: web steps are the worker's, so a
brief that asks for one gets the signed-in browser without CoS writing the `Browser:` line.
`web_step` reads the brief's own text, skipping `>` quoted lines and fenced blocks, and fires
on a site action: sign in, log in or sign up on or to something, create an account on a site,
"in the browser" or "on the website", or an action verb (set up, enable, change, create,
generate, rotate, revoke, connect, ...) in the same sentence as a web surface (dashboard,
console, admin page, account settings, portal, web UI, website). A clause that negates it ("no
browser", "never the dashboard") and switchboard's own pages (CoS, the command center, localhost,
Obsidian) do not count. A URL alone never fires it, because briefs link PRs and Docs that have
their own CLI. Safety does not rest on the trigger: it only loads the extension, and this guard
still refuses every listed host, typed secret, and restricted setting. Opt-outs: a flush-left
`Browser: none` line in the brief's header block (no signed-in browser at all, nothing
inherited), or SWITCHBOARD_WEB_STEP_CHROME=off for the machine.
Earlier, a continuation's preamble pushed the line out of the header block and many
briefs never carried it, so most tasks that used the owner DevTools path started without
the extension, and each new DevTools connection raised the Allow dialog the owner had to
click (rt-6d3221dc7705).

  python3 system/scripts/claude_in_chrome_guard.py pre-tool-use < hook.json
  python3 system/scripts/claude_in_chrome_guard.py status
  python3 system/scripts/claude_in_chrome_guard.py set on|off
  python3 system/scripts/claude_in_chrome_guard.py check-url <url>
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

TOOL_PREFIX = "mcp__claude-in-chrome__"
KEY = "SWITCHBOARD_CLAUDE_IN_CHROME"
NEED_ENV = "SWITCHBOARD_CHROME_NEED"
# A stated signed-in need on a machine whose extension switch is off: the worker gets no --chrome, and this
# is what lets owner_browser.py's owner entry serve it (rt-35e2b67933be).
SIGNED_IN_ENV = "SWITCHBOARD_BROWSER_SIGNED_IN"
NAMED_ENV = "SWITCHBOARD_CHROME_OWNER_NAMED"
WORDS_ENV = "SWITCHBOARD_CHROME_OWNER_WORDS"
NATIVE_HOST = "com.anthropic.claude_code_browser_extension"
BRAVE_HOSTS_KEY = r"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts"
LOCAL_DOMAINS_FILE = "claude-in-chrome-sensitive-domains.txt"

# Host suffixes an agent never reaches without the owner naming the task. Generic on
# purpose: the owner's own institutions go in local/ (gitignored), never in this file.
SENSITIVE_DOMAINS: dict[str, tuple[str, ...]] = {
    "email": (
        "mail.google.com", "gmail.com", "inbox.google.com", "outlook.live.com", "outlook.office.com",
        "outlook.office365.com", "outlook.com", "hotmail.com", "live.com", "mail.yahoo.com",
        "proton.me", "protonmail.com", "icloud.com", "mail.aol.com", "fastmail.com", "hey.com",
    ),
    # accounts.google.com, Google's sign-in and consent host, is left out on purpose: Google sign-in on the
    # owner's account is a worker step. Google's security, password, and payment pages stay listed.
    "account security": (
        "myaccount.google.com", "passwords.google.com", "pay.google.com",
        "payments.google.com", "account.microsoft.com", "login.live.com", "login.microsoftonline.com",
        "appleid.apple.com", "account.apple.com", "account.brave.com",
    ),
    "password manager": (
        "1password.com", "1password.eu", "bitwarden.com", "lastpass.com", "dashlane.com",
        "keepersecurity.com", "nordpass.com",
    ),
    "claude account": (
        "claude.ai", "claude.com", "console.anthropic.com", "platform.claude.com",
    ),
    "bank or money": (
        "chase.com", "bankofamerica.com", "wellsfargo.com", "citi.com", "citibank.com",
        "capitalone.com", "usbank.com", "pnc.com", "truist.com", "tdbank.com", "ally.com",
        "discover.com", "americanexpress.com", "barclaysus.com", "synchrony.com",
        "schwab.com", "fidelity.com", "vanguard.com", "etrade.com", "morganstanley.com",
        "merrilledge.com", "ml.com", "robinhood.com", "sofi.com", "marcus.com", "chime.com",
        "coinbase.com", "kraken.com", "paypal.com", "venmo.com", "zellepay.com", "wise.com",
        "stripe.com", "revolut.com", "monzo.com",
        "empower.com", "personalcapital.com", "monarchmoney.com",
        "irs.gov", "ssa.gov", "treasurydirect.gov", "turbotax.intuit.com", "creditkarma.com",
        "experian.com", "equifax.com", "transunion.com",
    ),
    # Purchases, payments, and payment details stay the owner's (hard limits).
    "payment": (
        "checkout.stripe.com", "buy.stripe.com", "billing.stripe.com", "invoice.stripe.com", "link.com",
        "pay.amazon.com", "klarna.com", "affirm.com", "checkout.shopify.com",
    ),
}
# Settings no agent changes in any browser, whatever the brief says: the owner keeps the Cloudflare Access apps,
# policies, and login methods dashboard-only, and
# who belongs to the Cloudflare account is account security. API tokens stay open: editing a token is a web step,
# but no agent gives a token Access permissions (that rule binds by text; the guard cannot see a permission pick).
# (host, path pattern or "" for the whole host, what it is). The path is matched on the decoded, lowercased URL tail.
RESTRICTED_AREAS: tuple[tuple[str, str, str], ...] = (
    ("one.dash.cloudflare.com", "", "Cloudflare Zero Trust (Access apps, policies, and login methods)"),
    ("dash.cloudflare.com", r"(?:^|/)(?:one|zero-trust|access|teams)(?:[/?#&]|$)|login[-_]?methods?|/authentication\b",
     "Cloudflare Access and login-method settings"),
    ("dash.cloudflare.com", r"(?:^|/)members(?:[/?#&]|$)", "Cloudflare account members"),
)
# The left lookbehind keeps a long dotless run linear (code review: unanchored, 35k letters took 15 s,
# past the 10 s hook timeout, and a timed-out hook lets the call run).
AREA_RE = re.compile(r"(?<![a-z0-9.-])([a-z0-9.-]+\.[a-z]{2,})((?:[/?#][^\s'\"<>]*)?)", re.I)
# A tool input string longer than this is refused before any regex runs, so no input can outlast the hook timeout.
MAX_INPUT_CHARS = 12000
# Values a worker never types or sends: it signs in with Brave's saved sign-ins and Google sign-in, never by value,
# and payment details stay the owner's.
KEY_VALUE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-(?:or-v1-[a-f0-9]{32,}|ant-[A-Za-z0-9_-]{20,}|proj-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{32,})|"
    r"[sr]k_(?:live|test)_[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|"
    r"xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|GOCSPX-[A-Za-z0-9_-]{20,}|"
    r"hf_[A-Za-z0-9]{30,}|tskey-[A-Za-z0-9-]{16,}|glpat-[A-Za-z0-9_-]{20,}|ya29\.[A-Za-z0-9_-]{20,})|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
# Only in typed text: an OAuth callback URL carries an id_token, and a long status id can pass the card checksum.
JWT_RE = re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
INTERNAL_SCHEMES = ("brave", "chrome", "chrome-extension", "chrome-untrusted", "devtools", "edge",
                    "about", "file", "view-source", "javascript", "data")
# Page script only (javascript_tool, browser_batch). Broad on purpose:
# `document?.cookie`, a property descriptor, or `'local'+'Storage'` all still name cookie or
# Storage. A cookie banner is dismissed with a click instead.
SECRET_RE = re.compile(r"cookie|Storage\b|indexedDB|credentials|PasswordCredential|password", re.I)
SCRIPT_TOOLS = ("javascript_tool", "browser_batch")
TEXT_KEYS = ("url", "text", "value", "query")
DOMAIN_TOKEN_RE = re.compile(r"(?<![@\w.-])[a-z0-9-]+(?:\.[a-z0-9-]+)+")
# Browsers read any run of / or \ after a special scheme as the start of the host, and even
# none (`https:chase.com`), so the slashes are optional here.
URL_RE = re.compile(r"\b([a-z][a-z0-9+.-]*):([\\/]*)([^\s/'\"<>?#\\)]*)", re.I)
SPECIAL_SCHEMES = ("http", "https", "ws", "wss", "ftp")
# Only in the brief's header block (the lines before the first blank line), flush left, so a
# quoted email or pasted page further down cannot grant access.
BRIEF_SIGNED_IN_RE = re.compile(r"^Browser:[ \t]*signed-in\b[ \t:,.(\-]*(?P<need>.*?)\)?[ \t]*$", re.I | re.M)
BRIEF_NAMED_RE = re.compile(r"^Browser:[ \t]*owner-named[ \t]+(?P<hosts>[^:\n]+?)[ \t]*:[ \t]*(?P<words>.+?)[ \t]*$", re.I | re.M)
HOST_TOKEN_RE = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,}$")
# dispatch.py command_steer's continuation preamble: a one-line block ahead of the real brief.
CONTINUATION_RE = re.compile(r"^Steer on rt-[0-9a-z]+\b[^\n]*\bcontinued (because|from its newest continuation "
                             r"rt-[0-9a-z]+)\b[^\n]*$", re.I)  # both preambles command_steer in dispatch.py writes
CONFIG_KEY = "browser_signed_in"
WEB_STEP_KEY = "SWITCHBOARD_WEB_STEP_CHROME"
BRIEF_NONE_RE = re.compile(r"^Browser:[ \t]*(?:none|off|no[- ]browser)\b", re.I | re.M)
_WEB_VERB = (r"(?:sign(?:s|ed|ing)?[- ]?(?:in|up)|log(?:s|ged|ging)?[- ]?in|enable|disable|turn(?:s|ed)? (?:on|off)|toggle|"
             r"set(?:s|ting)? up|setup|configure|create|generate|rotate|revoke|regenerate|reset|change|edit|"
             r"remove|connect|link|authori[sz]e|approve|invite|verify|register|claim|cancel|download|export|"
             r"open|visit|go to|navigate to|check|look up)")
_WEB_NOUN = (r"(?<![\w-])(?:dashboard|(?<!browser )(?<!powershell )(?<!terminal )(?<!hidden )(?<!debug )(?<!devtools )console(?![.(_])(?! (?:output|logs?|window|errors?|messages?|app))|"
             r"admin (?:page|panel|portal|ui|site|console)|account (?:settings|page|portal|dashboard)|"
             r"(?:settings|billing|sign[- ]?up|sign[- ]?in|log[- ]?in|api keys?|tokens?) page|"
             r"web ?(?:ui|app|page|portal|site|interface|console)|website|portal|api (?:keys?|tokens?))")
# Verb then surface in one sentence, or surface then verb in one clause (no comma between, so a list of surfaces
# followed by "a sign-up" does not count). A verb glued to a hyphen ("login-method") is a noun, not a step.
_WEB_ACTION_RE = re.compile(rf"\b{_WEB_VERB}(?![\w-])[^.?!;\n]{{0,80}}?\b{_WEB_NOUN}|"
                            rf"\b{_WEB_NOUN}\b[^.?!;,\n]{{0,40}}?\b{_WEB_VERB}(?![\w-])", re.I)
_SENTENCE_END = re.compile(r"[.?!;](?=\s|$)|\n")
# Spaced verbs only: "a new-IP sign-in to the account" is a noun, not a step.
_WEB_PHRASE_RE = re.compile(r"\b(?:sign(?:ing)? ?(?:in|up) +(?:to|for|on|at|into)\b|log(?:ging)? ?in +(?:to|on|at)\b|"
                            r"log ?into\b|create an? (?:new )?(?:\w+ )?account (?:on|at|with)\b|in the browser\b|"
                            r"on the (?:web ?site|site|web)\b|through the (?:web ?site|web|browser)\b)", re.I)
_WEB_NEGATION_RE = re.compile(r"\b(?:no|not|never|without|don'?t|do not|instead of|avoid|skip)\b", re.I)
_WEB_INTERNAL_RE = re.compile(r"switchboard|\bcos\b|command[- ]center|localhost|127\.0\.0\.1|obsidian|phone page|"
                              r"review (?:app|page|dashboard)|the kit\b|\bmy (?:web ?site|site)\b|personal[- ]website|"
                              r"remote console|credential manager", re.I)


# ── Machine switch ─────────────────────────────────────────────────────

def _env_file(env: Mapping[str, str]) -> Path:
    from comms_triage_setting import env_file
    return env_file(env)


def _local_dir(env: Mapping[str, str]) -> Path:
    from comms_triage_setting import local_dir
    return local_dir(env)


def _setting(env: Mapping[str, str], key: str) -> str:
    """A machine setting: the process env first, then local/machines/<MACHINE>.env; "" when unset."""
    value = env.get(key)
    if value is None:
        try:
            for line in _env_file(env).read_text(encoding="utf-8-sig").splitlines():
                name, _, raw = line.partition("=")
                if name.strip() == key:
                    value = raw.strip().strip("\"'")
        except (OSError, UnicodeDecodeError):
            value = None
    return (value or "").strip().lower()


def enabled(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return _setting(env, KEY) == "on"


def web_step_enabled(env: Mapping[str, str] | None = None) -> bool:
    """The web-step trigger is on unless SWITCHBOARD_WEB_STEP_CHROME=off for the machine."""
    env = os.environ if env is None else env
    return _setting(env, WEB_STEP_KEY) != "off"


def set_switch(value: str, env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    path = _env_file(env)
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        lines = []
    lines = [line for line in lines if line.partition("=")[0].strip() != KEY]
    if value == "on":
        lines.append(f"{KEY}=on")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def native_host(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Whether `claude --chrome` has registered its bridge for Brave, and what the manifest allows."""
    env = os.environ if env is None else env
    if env.get("SWITCHBOARD_CHROME_NATIVE_HOST_MANIFEST"):  # tests
        manifest_path = env["SWITCHBOARD_CHROME_NATIVE_HOST_MANIFEST"]
    elif os.name != "nt":
        return {"registered": False, "reason": "not Windows"}
    else:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, BRAVE_HOSTS_KEY + "\\" + NATIVE_HOST) as key:
                manifest_path = str(winreg.QueryValueEx(key, "")[0])
        except OSError:
            return {"registered": False, "reason": "no Brave native messaging host"}
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {"registered": True, "manifest": manifest_path, "manifest_readable": False}
    return {"registered": True, "manifest": manifest_path, "manifest_readable": True,
            "allowed_origins": manifest.get("allowed_origins", []), "path": manifest.get("path", "")}


# ── Brief parsing and the launch line ──────────────────────────────────

def _clean(text: str, limit: int) -> str:
    # The Windows launch line is typed through the wmux shim, which reads \r \n \t as keys,
    # so the value is printable ASCII with no backslash.
    import unicodedata
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[\x00-\x1f\x7f\\]", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def header_block(prompt: str) -> str:
    """The brief's leading lines, up to the first blank line. A steer continuation's one-line preamble
    ("Steer on rt-... continued because ...:") is skipped, so the brief under it keeps its header."""
    blocks = re.split(r"\r?\n[ \t]*\r?\n", (prompt or "").lstrip("\r\n"), 2)
    if len(blocks) > 1 and CONTINUATION_RE.match(blocks[0].strip()):
        return blocks[1]
    return blocks[0]


# Lines that introduce pasted material: everything after one is someone else's words (code review).
_PASTE_WORDS = ("forwarded", "pasted", "quoted", "original message")
_PASTE_HEADERS = ("from:", "subject:", "sent:", "to:")
_PASTE_TAILS = ("email:", "e-mail:", "message:", "page:", "thread:", "reply:", "dm:", "said:", "says:", "reads:")


def _starts_paste(line: str) -> bool:
    low = line.strip().lower()
    return (any(w in low for w in _PASTE_WORDS) or low.startswith(_PASTE_HEADERS) or low.endswith(_PASTE_TAILS))


def _own_text(prompt: str) -> str:
    """The brief's own words: `>` quoted lines, fenced blocks, and everything after a line that introduces pasted
    material ("Owner forwarded this email:", "From: ...") dropped, so a pasted email or page decides nothing."""
    keep, fenced = [], False
    for line in (prompt or "").splitlines():
        if not fenced and _starts_paste(line):
            break
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if not fenced and not line.lstrip().startswith(">"):
            keep.append(line)
    return "\n".join(keep)


def web_step(prompt: str) -> str:
    """The first site action the brief asks for, cleaned, or "" (see the module docstring, "Web steps")."""
    text = _own_text(prompt)
    for regex in (_WEB_PHRASE_RE, _WEB_ACTION_RE):
        for match in regex.finditer(text):
            start = max([m.end() for m in _SENTENCE_END.finditer(text[:match.start()])] or [0])
            end_match = _SENTENCE_END.search(text[match.end():])
            end = match.end() + (end_match.start() if end_match else len(text) - match.end())
            clause = text[start:match.end()]
            if _WEB_NEGATION_RE.search(clause) or _WEB_INTERNAL_RE.search(text[start:end]):
                continue
            return _clean(text[start:end], 120)
    return ""


def parse_brief(prompt: str) -> dict[str, Any]:
    need, hosts, words = "", [], ""
    head = header_block(prompt)
    match = BRIEF_SIGNED_IN_RE.search(head)
    if match:
        need = _clean(match.group("need"), 160) or "signed-in (no reason given)"
    named = BRIEF_NAMED_RE.search(head)
    if named:
        for token in re.split(r"[\s,]+", named.group("hosts").lower()):
            token = token.strip().strip(".")
            if HOST_TOKEN_RE.match(token):
                hosts.append(token)
        words = _clean(named.group("words"), 200) if hosts else ""
    return {"need": need, "owner_named": hosts, "owner_words": words, "none": bool(BRIEF_NONE_RE.search(head)),
            "web_step": web_step(prompt)}


def brief_need(prompt: str, auto: bool) -> str:
    """A brief's signed-in need: its `Browser: signed-in` line, else (with the trigger on) its web step."""
    brief = parse_brief(prompt)
    if brief["need"]:
        return brief["need"]
    if auto and not brief["none"] and brief["web_step"]:
        return _clean("web step: " + brief["web_step"], 160)
    return ""


def workstream_need(config_text: str) -> str:
    """`browser_signed_in: <reason>` from a workstream config.yaml (top level), cleaned; "" when absent."""
    for line in (config_text or "").splitlines():
        name, sep, value = line.partition(":")
        if sep and name == CONFIG_KEY:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return _clean(value, 140)
    return ""


def launch_parts(row: Mapping[str, Any], env: Mapping[str, str] | None = None,
                 parent_prompts: Iterable[str] = (), config_need: str = "") -> tuple[dict[str, str], str]:
    """Env additions and the chrome flag for a Claude worker launch. Every worker that does not
    get `--chrome` gets `--no-chrome`, so turning on /chrome "Enabled by default" never loads
    the extension into all workers. `parent_prompts` are the briefs of the tasks this row
    continues, nearest first; `config_need` is the workstream's `browser_signed_in` reason.

    With the extension switch off, a stated need still travels as SWITCHBOARD_BROWSER_SIGNED_IN (and --no-chrome), so the
    owner's DevTools entry serves that worker and refuses every worker with no stated need (rt-35e2b67933be)."""
    env = os.environ if env is None else env
    if row.get("delivery") == "digest":
        return {}, " --no-chrome"
    brief = parse_brief(str(row.get("prompt") or ""))
    if brief["none"] and not brief["need"]:  # `Browser: none`: no signed-in browser, nothing inherited
        return {}, " --no-chrome"
    # Only where the extension is on: elsewhere a web step would send the worker to the DevTools Allow path.
    auto = enabled(env) and web_step_enabled(env)
    need = brief_need(str(row.get("prompt") or ""), auto)
    for parent in parent_prompts:
        if need:
            break
        need = brief_need(str(parent or ""), auto)
    if not need and config_need:
        need = _clean("workstream config: " + config_need, 160)
    if not need:
        return {}, " --no-chrome"
    if not enabled(env):
        return {SIGNED_IN_ENV: need}, " --no-chrome"
    extra = {NEED_ENV: need}
    if brief["owner_named"]:
        extra[NAMED_ENV] = ",".join(brief["owner_named"])
        extra[WORDS_ENV] = brief["owner_words"]
    return extra, " --chrome"


# ── The hook ───────────────────────────────────────────────────────────

def local_domains(env: Mapping[str, str]) -> list[str]:
    try:
        text = (_local_dir(env) / LOCAL_DOMAINS_FILE).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return []
    return [line.split("#", 1)[0].strip().lower() for line in text.splitlines() if line.split("#", 1)[0].strip()]


def sensitive_kind(host: str, env: Mapping[str, str]) -> str:
    host = host.lower().rstrip(".")
    for kind, domains in SENSITIVE_DOMAINS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return kind
    if any(host == d or host.endswith("." + d) for d in local_domains(env)):
        return "owner-listed"
    return ""


def _strings(value: Any, key: str = "") -> Iterable[tuple[str, str]]:
    if isinstance(value, str):
        yield key, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(v, str(k))
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v, key)


def strip_controls(text: str) -> str:
    """Browsers drop tabs, newlines, and other C0 characters from a URL before parsing it."""
    return re.sub(r"[\x00-\x1f\x7f]", "", text)


def normalize_host(authority: str) -> str:
    """The host a browser would reach: percent-escapes decoded, userinfo, port, brackets, and
    trailing dots dropped, unicode full stops folded, IDNA-encoded, lowercased."""
    import unicodedata
    from urllib.parse import unquote
    host = re.split(r"[\\/?#]", strip_controls(unquote(authority)), 1)[0]
    host = host.rsplit("@", 1)[-1]
    host = host[1:].split("]", 1)[0] if host.startswith("[") else host.split(":", 1)[0]
    host = unicodedata.normalize("NFKC", host)
    host = re.sub("[。．｡]", ".", host).strip().rstrip(".").lower()
    try:
        host = host.encode("idna").decode("ascii") if host else host
    except UnicodeError:
        pass  # a host IDNA cannot encode is not one of the listed ASCII domains
    return host


def targets(tool_input: Any) -> tuple[list[str], list[str]]:
    """(hosts, refused schemes) named anywhere in the tool input. A `url` value whose scheme
    the guard cannot map to a host counts as refused, so the call fails closed."""
    import unicodedata
    hosts, internal = [], []
    for key, text in _strings(tool_input):
        is_url = key.lower() == "url"
        if is_url:
            text = unicodedata.normalize("NFKC", strip_controls(text))
            if text.strip().lower() == "about:blank":  # a harmless reset target
                continue
        if key.lower() in TEXT_KEYS:
            # Backstop: a domain typed into the address bar or written
            # oddly still counts. An email address (`me@<mail host>`) is not a destination.
            folded = re.sub("[。．｡]", ".", unicodedata.normalize("NFKC", strip_controls(text))).lower()
            hosts.extend(DOMAIN_TOKEN_RE.findall(folded))
        for match in URL_RE.finditer(text):
            scheme, slashes, authority = match.group(1).lower(), match.group(2), match.group(3)
            at_start = match.start() == len(text) - len(text.lstrip())
            if scheme in SPECIAL_SCHEMES:
                hosts.append(authority)
            # about:, javascript:, and data: count only as a navigation target, never inside page script.
            elif scheme in INTERNAL_SCHEMES and (slashes or (is_url and at_start)):
                internal.append(scheme)
        if not is_url:
            continue
        raw = text.strip()
        scheme_match = re.match(r"^([a-z][a-z0-9+.-]*):(.*)$", raw, re.I | re.S)
        if raw[:1] in ("/", "\\"):  # protocol-relative //host
            hosts.append(raw.lstrip("/\\"))
        elif scheme_match and re.match(r"\d", scheme_match.group(2)):  # host:port with no scheme
            hosts.append(raw)
        elif scheme_match:
            scheme = scheme_match.group(1).lower()
            if scheme not in SPECIAL_SCHEMES and scheme not in INTERNAL_SCHEMES:
                internal.append(scheme)  # blob:, intent:, mailto:, and the rest have no host to check
        elif raw:
            hosts.append(raw)  # a bare host
    cleaned = []
    for authority in hosts:
        host = normalize_host(authority)
        if host and host not in cleaned:
            cleaned.append(host)
    return cleaned, sorted(set(internal))


def restricted_area(tool_input: Any) -> str:
    """What restricted setting a tool input names (RESTRICTED_AREAS), or ""."""
    import unicodedata
    from urllib.parse import unquote
    for _, text in _strings(tool_input):
        folded = re.sub("[。．｡]", ".", unicodedata.normalize("NFKC", strip_controls(unquote(unquote(text))))).lower()
        for match in AREA_RE.finditer(folded.replace("\\", "/")):
            host = normalize_host(match.group(1))
            for area_host, path_re, what in RESTRICTED_AREAS:
                if host == area_host or host.endswith("." + area_host):
                    if not path_re or re.search(path_re, match.group(2) or ""):
                        return what
    return ""


GOOGLE_SIGN_IN_HOST = "accounts.google.com"
# Google's sign-in host is open only on its sign-in and consent paths (code review: the same host serves
# DisplayUnlockCaptcha, which loosens account security, and forwards to myaccount.google.com).
GOOGLE_SIGN_IN_PATH_RE = re.compile(r"^/(?:o/oauth2|signin|v3/signin|servicelogin|accountchooser|interactivelogin|"
                                    r"b/\d+/(?:servicelogin|accountchooser))(?:[/?#]|$)", re.I)
# A Google consent that grants mail access is email access, which stays the owner's (security review).
MAIL_SCOPE_RE = re.compile(r"gmail|mail\.google\.com|/auth/mail\b", re.I)
FORWARD_KEYS = ("continue", "followup", "redirect_uri", "next", "service", "return_to")


def google_sign_in_problem(tool_input: Any, env: Mapping[str, str]) -> tuple[str, str]:
    """(kind, target) for a URL on Google's sign-in host that is more than sign-in or consent, else ("", ""):
    "account security" off the sign-in paths, "email consent" for a Gmail or mail scope, the kind of a listed host
    a continue or redirect value forwards to, or "restricted" for a restricted setting. Only a URL the call names is
    visible: a page reached by a click carries none, so the rules in the launch prompt still bind."""
    import unicodedata
    from urllib.parse import parse_qs, unquote, urlsplit
    for _, text in _strings(tool_input):
        folded = unicodedata.normalize("NFKC", strip_controls(text)).replace("\\", "/")
        for match in re.finditer(r"(?:https?:)?/*accounts\.google\.com(?![a-z0-9.-])[^\s'\"<>]*", folded, re.I):
            raw = match.group(0)
            url = raw if re.match(r"https?:", raw, re.I) else "https://" + raw.lstrip("/")
            parts = urlsplit(url)
            if not GOOGLE_SIGN_IN_PATH_RE.match(unquote(parts.path) or "/"):
                return "account security", GOOGLE_SIGN_IN_HOST
            query = parse_qs(parts.query + "&" + unquote(parts.query))
            scopes = " ".join(v for k, vs in query.items() if k.lower() == "scope" for v in vs)
            if MAIL_SCOPE_RE.search(scopes):
                return "email consent", "mail.google.com"
            for key, values in query.items():
                if key.lower() not in FORWARD_KEYS:
                    continue
                for value in values:
                    forward = {"url": unquote(value)}
                    area = restricted_area(forward)
                    if area:
                        return "restricted", area
                    for host in targets(forward)[0]:
                        kind = sensitive_kind(host, env)
                        if kind and host != GOOGLE_SIGN_IN_HOST:
                            return kind, host
    return "", ""


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def typed_secret(tool_input: Any) -> str:
    """"a key or token" or "a card number" when the input carries one, else "". Cards and JWTs count only in typed
    text (`text`, `value`), never in a URL."""
    for key, text in _strings(tool_input):
        if KEY_VALUE_RE.search(text):
            return "a key or token"
        if key.lower() not in ("text", "value"):
            continue
        if JWT_RE.search(text):
            return "a key or token"
        for match in CARD_RE.finditer(text):
            digits = re.sub(r"\D", "", match.group(0))
            if 13 <= len(digits) <= 19 and _luhn(digits):
                return "a card number"
    return ""


def is_scheduled(env: Mapping[str, str], cwd: str) -> bool:
    if env.get("SWITCHBOARD_SCHEDULED_JOB") == "1" or env.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
        return True
    if env.get("SWITCHBOARD_WORKSTREAM_SLUG") == "scheduled-jobs":
        return True
    return "routines/scheduled-jobs" in cwd.replace("\\", "/")


def decide(event: Mapping[str, Any], env: Mapping[str, str]) -> tuple[str, str, dict[str, Any]]:
    """("allow" | "ask" | "deny", reason, log fields)."""
    tool = str(event.get("tool_name") or "")
    tool_input = event.get("tool_input") or {}
    worker = bool(env.get("SWITCHBOARD_WORKER_TASK_ID"))
    need = env.get(NEED_ENV, "")
    fields: dict[str, Any] = {"tool": tool[len(TOOL_PREFIX):], "worker": worker,
                              "task": env.get("SWITCHBOARD_WORKER_TASK_ID", ""), "workstream": env.get("SWITCHBOARD_WORKSTREAM_SLUG", ""),
                              "session": str(event.get("session_id") or "")}
    if env.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return "deny", "SWITCHBOARD_TEST_SANDBOX is set, so no test reaches the owner's Brave.", fields
    if is_scheduled(env, str(event.get("cwd") or "")):
        return "deny", ("scheduled jobs never use the owner's Brave, because nobody may be watching. "
                        "Use mcp__chrome-devtools-headless__* instead."), fields
    if worker and not need:
        return "deny", ("this worker's brief has no web step and no `Browser: signed-in <reason>` line, so it has no "
                        "stated need for the owner's signed-in Brave. Use mcp__chrome-devtools__* (agent profile), or ask "
                        "CoS with ask-cos.sh for a signed-in relaunch."), fields
    fields["need"] = need[:160] if worker else "owner tab"
    if any(len(text) > MAX_INPUT_CHARS for _, text in _strings(tool_input)):
        return "deny", (f"one value in this call is over {MAX_INPUT_CHARS} characters, longer than the guard checks; "
                        "split it into smaller calls."), fields
    hosts, internal = targets(tool_input)
    fields["hosts"] = hosts
    if internal:
        return "deny", f"browser-internal or unchecked pages ({', '.join(internal)}) are off limits in the owner's Brave; use an http or https URL.", fields
    if fields["tool"] in SCRIPT_TOOLS:
        for _, text in _strings(tool_input):
            if SECRET_RE.search(text):
                return "deny", ("page scripts may not name cookies, web storage, IndexedDB, or saved credentials "
                                "in the owner's Brave; dismiss a cookie banner with a click instead."), fields
    area = restricted_area(tool_input)
    if area:
        fields["restricted"] = area
        if worker:
            return "deny", (f"{area} stay the owner's, changed in the dashboard by the owner only; no brief opens them. "
                            "Say what needs changing in your report."), fields
        return "ask", f"{area} are dashboard-only for the owner. Allow Claude in Chrome to open them for this call?", fields
    secret = typed_secret(tool_input)
    if secret:
        fields["typed_secret"] = secret
        if worker:
            return "deny", (f"this call carries {secret}. Workers sign in with Brave's saved sign-ins or Google sign-in, "
                            "never by typing a password, key, or token, and payment details stay the owner's. A key a "
                            "site shows goes to the owner through the add-command line in ask-cos.sh, never typed or "
                            "pasted by an agent."), fields
        return "ask", f"This call types {secret} in the owner's Brave. Allow it?", fields
    named = [h for h in (env.get(NAMED_ENV, "").lower().split(",")) if h]
    kind, target = google_sign_in_problem(tool_input, env) if GOOGLE_SIGN_IN_HOST in hosts else ("", "")
    if kind == "restricted":
        fields["restricted"] = target
        if worker:
            return "deny", f"this Google sign-in forwards to {target}, which stay the owner's.", fields
        return "ask", f"This Google sign-in forwards to {target}. Allow it for this call?", fields
    if kind:
        fields["sensitive"] = kind
        if worker and not any(target == n or target.endswith("." + n) for n in named):
            what = ("asks for Gmail or mail access, which is email access" if kind == "email consent" else
                    f"goes past sign-in and consent to {target}, a {kind} page")
            return "deny", (f"this Google sign-in {what}: agents reach it only when the owner names the task. CoS adds "
                            f"`Browser: owner-named {target}: <the owner's words>`; ask through ask-cos.sh."), fields
        if not worker:
            return "ask", f"This Google sign-in reaches {target} ({kind}). Allow it for this call?", fields
        fields["owner_words"] = env.get(WORDS_ENV, "")[:200]
    for host in hosts:
        kind = sensitive_kind(host, env)
        if not kind:
            continue
        fields["sensitive"] = kind
        if worker and any(host == n or host.endswith("." + n) for n in named):
            fields["owner_words"] = env.get(WORDS_ENV, "")[:200]
            continue
        if worker:
            return "deny", (f"{host} is a {kind} site, which agents reach only when the owner names the task. CoS "
                            "adds `Browser: owner-named <host>: <the owner's words>` to the brief after the owner says so; "
                            "ask through ask-cos.sh."), fields
        return "ask", f"{host} is a {kind} site. Allow Claude in Chrome to act there for this call?", fields
    return "allow", "", fields


def log(env: Mapping[str, str], decision: str, fields: Mapping[str, Any]) -> None:
    try:
        path = _local_dir(env).parent / ".state" / "claude-in-chrome.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                 "decision": decision, **fields}) + "\n")
    except Exception:  # logging never decides a call
        pass


def hook(stdin: str, env: Mapping[str, str]) -> dict[str, Any] | None:
    try:
        event = json.loads(stdin or "{}")
    except ValueError:  # only Claude in Chrome calls reach this hook, so an unreadable one is refused
        event = {"tool_name": TOOL_PREFIX + "unknown", "__unreadable": True}
    if not isinstance(event, dict):
        event = {"tool_name": TOOL_PREFIX + "unknown", "__unreadable": True}
    tool = str(event.get("tool_name") or "")
    if not tool.startswith(TOOL_PREFIX):
        return None
    if event.get("__unreadable"):
        log(env, "deny", {"tool": "unknown", "error": "unreadable hook input"})
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": "claude-in-chrome guard: unreadable hook input, so the call is refused."}}
    try:
        decision, reason, fields = decide(event, env)
    except Exception as exc:  # fail closed
        decision, reason, fields = "deny", f"the guard failed ({type(exc).__name__}), so it refuses the call.", {"tool": tool}
    log(env, decision, fields if decision == "allow" else {**fields, "why": reason[:240]})
    if decision == "allow":
        return None
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": f"claude-in-chrome guard: {reason}"}}


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else ""
    if command == "pre-tool-use":
        try:
            out = hook(sys.stdin.buffer.read().decode("utf-8", "replace"), os.environ)
            if out:
                print(json.dumps(out))
            return 0
        except BaseException as exc:  # exit 2 blocks the call even if stdout is lost
            print(f"claude-in-chrome guard failed ({type(exc).__name__}), so the call is refused.", file=sys.stderr)
            return 2
    if command == "status":
        print(json.dumps({"switch": "on" if enabled() else "off", "native_host": native_host()}, indent=1))
        return 0
    if command == "set" and len(argv) == 3 and argv[2] in ("on", "off"):
        if argv[2] == "on" and not native_host().get("registered"):
            print("refused: no Brave native messaging host yet. The owner runs `claude --chrome` once, accepts its "
                  "dialog, and restarts Brave first.", file=sys.stderr)
            return 2
        print(set_switch(argv[2]))
        return 0
    if command == "check-url" and len(argv) == 3:
        hosts, internal = targets({"url": argv[2]})
        print(json.dumps({"hosts": hosts, "internal": internal,
                          "sensitive": {h: sensitive_kind(h, os.environ) for h in hosts}}))
        return 0
    print("usage: claude_in_chrome_guard.py pre-tool-use|status|set on|off|check-url <url>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

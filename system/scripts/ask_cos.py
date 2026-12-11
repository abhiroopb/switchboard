#!/usr/bin/env python3
"""ask_cos.py: a worker's mid-task question, delivered to CoS, never asked in the worker tab.

Questions come back to the owner in CoS: the owner never has to look at a worker tab.
A worker that needs a ruling mid-task runs

  bash system/scripts/ask-cos.sh --task-id <rt-id> --option "<a>" --option "<b>" \\
       --default a "<question>"

and keeps working on its default. This script:

  1. records the question on the task's ledger row (`worker_questions`, newest last);
  2. sends CoS one line that starts `[WORKER QUESTION]`, naming the workstream, the
     question, the options, the default the worker is continuing on, and the exact
     steer command for the answer;
  3. delivers through `owner_tabs.agent_message` (cmux agent message on macOS, the
     wmux shim on Windows), which never types over a draft in the CoS composer or
     into an open dialog; a mid-turn Claude CoS reads the message at its next step.
     When CoS refuses (a draft, a dialog, no CoS tab), a detached retry loop tries
     again every ASK_COS_RETRY_SECONDS for ASK_COS_RETRY_MINUTES, so the worker
     never waits;
  4. prints JSON and exits 0 whatever happened: the worker continues on its default.

The answer comes back as a same-task steer: CoS runs
`bash system/scripts/router-dispatch.sh --origin cos --steer <rt-id> '<answer>'`, which
dispatch.py delivers into the live worker. `answered` on the question is set when
that steer lands (`ask_cos.py answered`), or by CoS by hand.

Browser questions
never reach the owner when a rule already answers them:

  - a question whose options only choose between browser tools or profiles (a throwaway Chrome, a skill's
    own browser, the sanctioned headless MCP, the agent profile) is answered here with the sanctioned
    option, recorded on the row as auto-answered, and never sent; the worker reads the answer from the JSON;
  - an ask to click Allow on Brave's remote debugging dialog is refused for a worker started with Claude in
    Chrome (SWITCHBOARD_CHROME_NEED), which needs no Allow click, until its owner-browser call logged why the
    extension cannot do the step (`extensionUnavailable`, decision "fallback" in owner-browser.jsonl).

Sign-ins are the worker's on a machine with Claude in Chrome: a question that asks who signs in, the
owner or the worker, is answered here with the worker's option (Brave's saved sign-in or Google sign-in), and an ask
whose default is the owner signing in is refused, unless the question names a hard limit that stays the owner's: a
passkey, 2FA or Windows Hello prompt, a site with no saved sign-in and no Google sign-in, a purchase or payment
details, an external send or post, a bank, brokerage, email, password-manager or private-topic site, a bot check,
the Cloudflare Access and login-method settings, or a new account that needs a password. Passwords and key values
themselves, the hard limits, and the Allow click stay the owner's.

Asks to save a key or password carry exactly the line
`python3 system/scripts/low_risk_secrets.py add-command <name> [--user <sign-in name>] [--from "<where>"]` prints:
on Windows `cmdkey /generic:switchboard-<name> /user:<user> /pass`, run in the owner's own PowerShell window, plus at most
one line on where to copy the value from. An ask that walks through the Credential Manager dialog, offers another way,
puts the value in the line, or asks the owner to paste a value into chat is refused here (store_ask_problem) with that
rule, and the worker asks again.

An Allow ask that does reach CoS is marked `allow_ask` on the row, and its line tells CoS that the owner's yes, sent
back as the steer, writes a one-time grant (dispatch.py `allow_grant_on_steer`): owner_browser.py refuses a worker's
attach that would raise the dialog without one (rt-35e2b67933be).

Test overrides: ASK_COS_DRY_RUN=1 (record, never send), ASK_COS_TARGET (a CoS ref).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import no_window  # noqa: E402
import owner_tabs  # noqa: E402

SENDER = "switchboard worker question"
PREFIX = "[WORKER QUESTION]"
RETRY_SECONDS = float(os.environ.get("ASK_COS_RETRY_SECONDS") or 30)
RETRY_MINUTES = float(os.environ.get("ASK_COS_RETRY_MINUTES") or 5)   # then the CoS outbox holds it (cos_outbox.py)
LETTERS = "abcdefghij"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def ledger():
    return owner_tabs._ledger()


def log(line: str) -> None:
    path = owner_tabs.REPO_ROOT / "system" / "state" / "logs" / "ask-cos.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{now_iso()} {line}\n")
    except OSError:
        pass


# The owner's first name, as workers write it in questions (the same setting owner_action_capture.py reads).
# (?<!\w) rather than \b, so it also matches a raw kit's placeholder; empty means workers say only "the owner".
OWNER_FIRST = os.environ.get("SWITCHBOARD_OWNER_FIRST", "{{OWNER_FIRST}}").strip()
OWNER_FIRST_RE = r"(?<!\w)" + re.escape(OWNER_FIRST) + r"(?!\w)" if OWNER_FIRST else r"(?!)"

BROWSER_TERMS = re.compile(r"headless|chrom(e|ium)\b|brave|browser|\bprofile\b|devtools|playwright|puppeteer|"
                           r"inspector|\bmcp\b", re.I)
OWNER_STEP = re.compile(r"sign(s|ed)?[- ]?(in|out)\b|log(s|ged)?[- ]?in\b|password|autofill|remote[- ]debugging|"
                        r"click(s|ed)? allow|allow (dialog|prompt)|relaunch|bank|e-?mail|the owner|\b(2fa|mfa|otp|sso)\b|"
                        r"\byou(r|rs)?\b|" + OWNER_FIRST_RE + r"|statement|credit card|brokerage|restart|delete|remove|wipe|reset",
                        re.I)
NEGATED_STEP = re.compile(r"\b(never|no|not|without)( an?| any)? (sign[- ]?ins?|log[- ]?ins?|passwords?)\b", re.I)
SANCTIONED = re.compile(r"sanctioned|chrome-devtools-headless|headless mcp|mcp (headless )?browser|mcp__chrome-devtools|"
                        r"agent profile|no new (browser )?profile|existing headless", re.I)
UNSANCTIONED = re.compile(r"throwaway|fresh|(?<!no )new (browser |automation )?profile|its own|own (headless )?chrome|"
                          r"own browser|playwright|puppeteer|temporary profile|temp profile", re.I)
ALLOW_ASK = re.compile(r"remote[- ]debugging|debugging (permission|prompt|dialog)|devtools (allow|dialog|prompt)|"
                       r"\ballow\b[^.?!\n]{0,60}\b(devtools|debugging)\b|\b(devtools|debugging)\b[^.?!\n]{0,60}\ballow\b",
                       re.I)
EXTENSION_ENV = "SWITCHBOARD_CHROME_NEED"
BROWSER_RULE = ("Browser tools are not the owner's call: use the sanctioned browser for this machine "
                "(mcp__chrome-devtools-headless__ for headless pages and screenshots, mcp__chrome-devtools__ for the "
                "agent profile, Claude in Chrome for signed-in pages) and never start another browser or profile.")
ALLOW_REFUSED = ("Not sent: this worker has Claude in Chrome, the signed-in path that needs no Allow click. Do this "
                 "step with the mcp__claude-in-chrome__ tools. If the extension cannot do it (not connected, another "
                 "session holds it, a native dialog froze its tab, the page blocks it), call the "
                 "mcp__chrome-devtools-owner__ tool with `extensionUnavailable` saying which; after that an Allow "
                 "ask goes through.")


# Who signs in (see the module docstring).
_SIGN = r"(?:sign(?:s|ed|ing)?[- ]?(?:in|on)|log(?:s|ged|ging)?[- ]?(?:in|on)|authenticat\w*)"
OWNER_SIGNS_IN = re.compile(rf"(?:{OWNER_FIRST_RE}|\b(?:the owner|owner|you|he|they)\b)[^.?!\n]{{0,30}}\b{_SIGN}\b|"
                            rf"\b{_SIGN}\b[^.?!\n]{{0,20}}\b(?:yourself|himself|by hand)\b", re.I)
WORKER_SIGNS_IN = re.compile(rf"\b(?:worker|agent|i|we|switchboard|claude(?: in chrome)?|it)\b[^.?!\n]{{0,30}}\b{_SIGN}\b|"
                             r"\bsaved (?:sign[- ]?in|password|login)s?\b|\bautofill\b|\bgoogle sign[- ]?in\b|"
                             r"sign in with google", re.I)
SIGNIN_TOPIC = re.compile(rf"\b{_SIGN}\b|\bwho (?:does|handles) the (?:sign|log)", re.I)
HARD_LIMIT = re.compile(
    r"passkey|\b2fa\b|2-step|two[- ](?:factor|step)|\bmfa\b|\botp\b|one[- ]time (?:code|password)|verification code|"
    r"security key|windows hello|authenticator|\b(?:sms|text(?:ed)?) code|captcha|bot check|press (?:&|and) hold|"
    r"purchase|\bbuy\b|\bpay(?:s|ing|ment)?\b|credit card|card (?:number|details)|checkout|billing|subscri(?:be|ption)|"
    r"\bbank|brokerage|\be-?mail\b|gmail|outlook|password manager|1password|bitwarden|account security|"
    r"security settings|cloudflare access|login methods?|create (?:a |an )?(?:new )?account|sign[- ]?up with (?:a )?password|"
    r"new password|no saved|not saved|isn'?t saved|no google sign[- ]?in|\bsend\b|\bpost\b|"
    # push approvals, security questions, and root or platform accounts (code review, 2026-12-09)
    r"approve\b[^.?!\n]{0,30}\b(?:phone|device|tablet|watch)|\bpush\b|prompt on (?:your|his|the) (?:phone|device)|"
    r"security question|recovery|root account|apple ?id|apple developer|microsoft account|\bsso\b|single sign-on", re.I)
SIGNIN_RULE = ("Sign-ins are the worker's: sign in yourself through Claude in Chrome with Brave's saved "
               "sign-in or Google sign-in on the owner's account, and never read, type, copy, or export a password, "
               "cookie, or key value.")
SIGNIN_REFUSED = ("Not sent: sign-ins are the worker's, so an ask cannot default to the owner signing in. "
                  "Sign in yourself through Claude in Chrome with Brave's saved sign-in or Google sign-in. Ask the "
                  "owner only for a hard limit, and name it in the question: a passkey, 2FA or Windows Hello prompt, a site "
                  "with no saved sign-in and no Google sign-in, a purchase or payment details, a send or post, a bank, "
                  "email, password-manager or private-topic site, a bot check, the Cloudflare Access or login-method "
                  "settings, or a new account that needs a password.")


# Names too common to mark a question as a bank or email one ("Google sign-in", "the link", "live").
_BRAND_STOP = {"live", "hey", "link", "ml", "wise", "ally", "discover", "chime", "empower", "marcus", "google",
               "intuit", "proton", "brave"}


def sensitive_brand(text: str, guard: Any, env: dict[str, str]) -> bool:
    """Whether the text names a bank, money, email, payment, password-manager, or private-topic site from the guard's
    lists (by host or by its name, "Apple" for appleid.apple.com), or a host the owner listed in
    local/claude-in-chrome-sensitive-domains.txt."""
    domains = [d for kind, ds in guard.SENSITIVE_DOMAINS.items() if kind != "claude account"
               for d in ds] + list(guard.local_domains(env))
    names = ({d.split(".")[-2] for d in domains if d.count(".") >= 1} | {"apple", "microsoft"}) - _BRAND_STOP
    lowered = text.lower()
    return any(d in lowered for d in domains) or any(re.search(rf"\b{re.escape(n)}\b", lowered) for n in names)


def signin_rule(question: str, options: list[str], default: str,
                env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """The sign-in rule's answer, or None when the owner should be asked (also off a Claude in Chrome machine).

    {"action": "answer", ...} when the options choose who signs in and one has the worker do it;
    {"action": "refuse", ...} when the default has the owner sign in; both only with no hard limit named."""
    env = dict(os.environ) if env is None else env
    try:
        import claude_in_chrome_guard
        if not claude_in_chrome_guard.enabled(env):
            return None
    except Exception:  # noqa: BLE001  an unreadable switch leaves the ask as it was
        return None
    text = " ".join([question, *options, default])
    if not SIGNIN_TOPIC.search(text) or HARD_LIMIT.search(text) or sensitive_brand(text, claude_in_chrome_guard, env):
        return None
    owner_opts = [i for i, o in enumerate(options) if OWNER_SIGNS_IN.search(o)]
    worker_opts = [i for i, o in enumerate(options) if WORKER_SIGNS_IN.search(o) and not OWNER_SIGNS_IN.search(o)]
    if owner_opts and len(worker_opts) == 1:
        letter = LETTERS[worker_opts[0]]
        return {"action": "answer", "option": letter, "by": "sign-in rule",
                "answer": f"({letter}) {options[worker_opts[0]]}. {SIGNIN_RULE}"}
    if default and OWNER_SIGNS_IN.search(default):
        return {"action": "refuse", "reason": SIGNIN_REFUSED, "by": "sign-in rule"}
    return None


def fallback_logged(task_id: str, env: dict[str, str] | None = None) -> bool:
    """Whether this task's owner-browser call logged why Claude in Chrome could not do the step."""
    try:
        import owner_browser
        path = owner_browser.state_dir(env) / "owner-browser.jsonl"
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                if '"fallback"' in line and task_id in line:
                    row = json.loads(line)
                    if row.get("decision") == "fallback" and row.get("task") == task_id:
                        return True
    except Exception:  # noqa: BLE001  unreadable means not logged
        return False
    return False


def browser_rule(task_id: str, question: str, options: list[str], default: str,
                 env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """The answer a browser rule already gives, or None when the owner should be asked.

    {"action": "refuse", "reason": ...} for an Allow ask the extension makes needless;
    {"action": "answer", "answer": ..., "option": letter} for a choice between browser tools only, with exactly one
    sanctioned option and no sign-in, bank, deletion, or owner step anywhere in the question or its options."""
    env = dict(os.environ) if env is None else env
    text = " ".join([question, *options])
    if ALLOW_ASK.search(text):
        if str(env.get(EXTENSION_ENV) or "").strip() and not fallback_logged(task_id, env):
            return {"action": "refuse", "reason": ALLOW_REFUSED}
        return None
    if len(options) < 2 or not BROWSER_TERMS.search(question):
        return None
    if OWNER_STEP.search(NEGATED_STEP.sub("", question)):  # a sign-in, a bank, the owner's own step: theirs to answer
        return None
    if not all(BROWSER_TERMS.search(o) for o in options) or any(OWNER_STEP.search(o) for o in options):
        return None
    picks = [i for i, o in enumerate(options) if SANCTIONED.search(o) and not UNSANCTIONED.search(o)]
    if len(picks) != 1:  # no single sanctioned option: the rule does not answer it, so the owner is asked
        return None
    letter = LETTERS[picks[0]]
    return {"action": "answer", "option": letter, "answer": f"({letter}) {options[picks[0]]}. {BROWSER_RULE}"}


# Asks to save a key or password. The ask is the one line
# `python3 system/scripts/low_risk_secrets.py add-command <name> [--user <sign-in>] [--from "<where>"]` prints, a
# cmdkey line the owner runs in their own PowerShell window, plus at most one line on where to copy the value from.
STORE_ASK = re.compile(r"\bcmdkey\b|credential manager|low_risk_secrets|\bkeymgr\b|\bvaultcmd\b", re.I)
STORE_GUI = re.compile(r"control panel|windows credentials|generic credential|keymgr|credential manager"
                       r"(?:\s+(?:app|dialog|window|ui|gui))?\s*(?:>|→|->)|open (?:the )?credential manager|"
                       r"credential manager,? (?:then|and) (?:click|open|select|choose|add|go)\b", re.I)
STORE_LINE = re.compile(r"^cmdkey /generic:switchboard-[a-z0-9][a-z0-9._-]* /user:[^\s\"'`$;|&<>]+ /pass$")
STORE_INLINE_VALUE = re.compile(r"\bcmdkey\b[^\n]*/pass:\S", re.I)
# A value the owner would type into chat. "key" alone is too common ("key findings"), so only the secret nouns count.
SECRET_NOUN = r"(?:password|passphrase|passcode|api[ -]?key|access key|secret key|key value|the key itself|token|secret)s?"
STORE_PASTE = re.compile(
    rf"\b(?:paste|send|type|give|share|tell|post|drop)\s+(?:me|us|cos|it to me)\b[^.?!\n]{{0,40}}\b{SECRET_NOUN}\b|"
    rf"\b(?:paste|send|type|give|share|post|drop)\b[^.?!\n]{{0,40}}\b{SECRET_NOUN}\b[^.?!\n]{{0,40}}"
    r"\b(?:here|in (?:the )?(?:chat|thread|reply|cos(?: thread)?)|to me|into (?:the )?(?:chat|cos))\b|"
    rf"\bwhat(?:'s| is| was)\b[^.?!\n]{{0,40}}\b{SECRET_NOUN}\b[^\n]{{0,60}}\breply with\b|"
    rf"\breply with (?:it|the|your)\b[^.?!\n]{{0,30}}\b{SECRET_NOUN}\b", re.I)
STORE_VERB = re.compile(r"\b(?:save|add|store|put|enter|create|re-?save)\b", re.I)
STORE_ALTERNATIVE = re.compile(r"low_risk_secrets\.py\"? add\b|\$n='|Read-Host -AsSecureString|--powershell", re.I)
STORE_REFUSED = ("Not sent: an ask to save a key or password shows the owner only the one line "
                 "`python3 system/scripts/low_risk_secrets.py add-command <name>` prints (a cmdkey line they run in "
                 "their own PowerShell window; add --user <sign-in name> for a sign-in), plus at most one line on where "
                 "to copy the value from (--from \"<where>\"). No Credential Manager dialog steps, no alternatives, no "
                 "value in the line, and never a request to paste it in chat. Ask again with that line.")


# A Windows credential backup (rt-aae04be9671a) is a
# Back up Credentials or Restore Credentials step in the same window, never a save of one key, so its dialog steps
# are the ask. It passes only when nothing in it saves or edits a key: no cmdkey line, no switchboard- entry name, no
# add-a-credential or edit step, no other way to save one (code review, rt-aae04be9671a).
BACKUP_ASK = re.compile(r"\b(?:back ?up|restore) credentials\b", re.I)
BACKUP_ASK_SAVES = re.compile(r"\bcmdkey\b|\bswitchboard-|add a (?:generic |windows )?credential|generic credential|"
                              r"low_risk_secrets|\bkeymgr\b|\bvaultcmd\b|\bedit\b|as the password|"
                              r"\$n='|Read-Host|--powershell", re.I)


def store_ask_problem(question: str, options: list[str]) -> str | None:
    """Why an ask to save a key or password breaks the one-command rule, or None (also for any other ask)."""
    text = "\n".join([question, *options])
    if STORE_PASTE.search(text):
        return "it asks the owner to paste a key or password into chat"
    if not STORE_ASK.search(text):
        return None
    if BACKUP_ASK.search(text) and not BACKUP_ASK_SAVES.search(text):
        return None
    if STORE_INLINE_VALUE.search(text):
        return "its cmdkey line carries the value (/pass:<value>)"
    if STORE_GUI.search(text):
        return "it walks through the Credential Manager dialog"
    if STORE_ALTERNATIVE.search(text):
        return "it offers another way to save the value"
    # A question is one line, so the command is cmdkey and its /switches, not the sentence after it.
    lines = [m.group(0).strip().rstrip(".,") for m in re.finditer(r"\bcmdkey(?:\.exe)?(?:[ \t]+/[^\s`'\"]+)+", text, re.I)]
    saves = [l for l in lines if re.search(r"/(?:generic|add|pass)\b", l, re.I)]
    if any(not STORE_LINE.match(l) for l in saves):
        return "its cmdkey line is not `cmdkey /generic:switchboard-<name> /user:<user> /pass`"
    if len({l for l in saves}) > 1:
        return "it gives more than one save command"
    if not saves and STORE_VERB.search(text) and re.search(r"credential manager|cmdkey", text, re.I):
        return "it asks the owner to save a key without the one cmdkey line"
    return None


def is_allow_ask(question: str, options: list[str]) -> bool:
    """An ask to click Allow on Brave's remote debugging dialog."""
    return bool(ALLOW_ASK.search(" ".join([question, *options])))


ALLOW_HINT = ("This is an Allow ask: if the owner says yes, send yes back as the steer, "
              "which writes a one-time Allow grant for this task; a no or no answer keeps Brave closed to it.")


def question_line(task: dict[str, Any], qid: str, question: str, options: list[str], default: str) -> str:
    slug = str(task.get("workstream") or "")
    name = owner_tabs.owner_name(slug) if slug else "a worker"
    opts = "; ".join(f"({LETTERS[i]}) {opt}" for i, opt in enumerate(options))
    text = f"{PREFIX} {name} worker ({task['id']}, {qid}) asks: {question.strip()}"
    if opts:
        text += f" Options: {opts}."
    if default:
        text += f" Default: {default}; the worker is continuing on it."
    if is_allow_ask(question, options):
        text += f" {ALLOW_HINT}"
    text += (f" Ask the owner in CoS, then send the answer back with "
             f"bash system/scripts/router-dispatch.sh --origin cos --steer {task['id']} '<answer>'")
    return " ".join(text.split())   # one line: the wmux transport submits on a raw newline


def update_question(task_id: str, qid: str, **fields: Any) -> dict[str, Any] | None:
    def mutate(payload):
        row = ledger().find_task(payload, task_id)
        if row is None:
            return None
        for q in row.get("worker_questions") or []:
            if q.get("id") == qid:
                q.update(fields)
                row["updated_at"] = ledger().now_iso()
                return dict(q)
        return None
    return ledger().locked_mutation(mutate)


def cos_ref() -> str:
    forced = os.environ.get("ASK_COS_TARGET")
    if forced:
        return forced
    return str(owner_tabs.cos_tab(owner_tabs.cmux_workspaces(), owner_tabs.agents_by_workspace(),
                                  owner_tabs.configured_agent()).get("ref") or "")


def send_once(line: str) -> dict[str, Any]:
    if os.environ.get("ASK_COS_DRY_RUN") == "1":
        return {"ok": False, "reason": "dry run"}
    ref = cos_ref()
    if not ref:
        return {"ok": False, "reason": "no CoS tab open"}
    return {**owner_tabs.agent_message(ref, line, SENDER), "ref": ref}


def outbox_key(task_id: str, qid: str) -> str:
    return f"question-{task_id}-{qid}"


def park_undelivered(task: dict[str, Any], entry: dict[str, Any], line: str, reason: str) -> str:
    """A refused ask is never only a log line: it goes to the CoS
    outbox, which the CoS prompt hook shows on the next CoS prompt, and the owner gets a desktop
    notice. Dry runs park nothing."""
    if os.environ.get("ASK_COS_DRY_RUN") == "1":
        return "dry run"
    try:
        import cos_outbox
        got = cos_outbox.park(outbox_key(task["id"], entry["id"]), line, sender=SENDER, kind="worker-question",
                              reason=reason, meta={"task_id": task["id"], "qid": entry["id"]})
        update_question(task["id"], entry["id"], parked_at=now_iso(), outbox=got["key"])
        if got.get("new"):
            name = owner_tabs.owner_name(str(task.get("workstream") or "")) if task.get("workstream") else "A worker"
            cos_outbox.notify_owner("switchboard: worker question waiting",
                                    f"{name} asks: {entry.get('question', '')[:140]} (CoS could not be reached: "
                                    f"{reason[:80]}; it shows on the next CoS prompt)")
        return "parked"
    except Exception as exc:  # noqa: BLE001  the worker never fails over this
        return f"park failed ({type(exc).__name__})"


def spawn_retry(task_id: str, qid: str) -> None:
    cmd = [sys.executable, str(Path(__file__).resolve()), "retry", "--task-id", task_id, "--qid", qid]
    # A hidden console on Windows, never DETACHED_PROCESS (no_window.py).
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                              **no_window.detached_kwargs()}
    subprocess.Popen(cmd, **kwargs)


def capture_owner_action(call) -> None:
    """An open question is an owner action, so it sits on the to-do list until answered. The worker never waits on this and never fails over it."""
    try:
        import owner_action_capture
        log(f"owner action {json.dumps(call(owner_action_capture))}")
    except Exception as exc:  # noqa: BLE001
        log(f"owner action capture failed ({type(exc).__name__})")


def command_ask(args: argparse.Namespace) -> int:
    question = " ".join(args.question).strip()
    task = ledger().find_task(ledger().load_payload(), args.task_id)
    if task is None or not question:
        print(json.dumps({"asked": False, "reason": "no ledger row" if task is None else "empty question",
                          "task_id": args.task_id}))
        return 0
    default = args.default or ""
    if default and len(default) == 1 and default.lower() in LETTERS[:len(args.option)]:
        default = f"({default.lower()}) {args.option[LETTERS.index(default.lower())]}"
    store_problem = store_ask_problem(question, list(args.option))
    if store_problem:
        log(f"{args.task_id} save-a-key ask refused: {store_problem}")
        print(json.dumps({"asked": False, "refused": True, "task_id": args.task_id,
                          "reason": f"{STORE_REFUSED} ({store_problem})"}))
        return 0
    rule = (browser_rule(args.task_id, question, list(args.option), default)
            or signin_rule(question, list(args.option), default))
    if rule and rule["action"] == "refuse":
        log(f"{args.task_id} {rule.get('by', 'browser')} ask refused: " + (
            "the default has the owner sign in" if rule.get("by") == "sign-in rule"
            else "Allow ask from a worker with Claude in Chrome and no logged fallback"))
        print(json.dumps({"asked": False, "refused": True, "task_id": args.task_id, "reason": rule["reason"]}))
        return 0

    def add(payload):
        row = ledger().find_task(payload, args.task_id)
        if row is None:
            return None
        questions = row.setdefault("worker_questions", [])
        qid = f"q{len(questions) + 1}"
        entry = {"id": qid, "asked_at": ledger().now_iso(), "question": question, "options": list(args.option),
                 "default": default, "delivered": False, "answered": False}
        if args.summary.strip():   # the phone inbox's one-line summary (inbox.py; rt-9ec7257b48de)
            entry["summary"] = " ".join(args.summary.split())[:160]
        if is_allow_ask(question, list(args.option)):
            entry["allow_ask"] = True  # a yes steer writes the one-time Allow grant (rt-35e2b67933be)
        if rule:  # a browser rule answers it: recorded for the audit trail, never sent to CoS or the to-do list
            entry.update(answered=True, answered_at=ledger().now_iso(), answer=rule["answer"],
                         auto_answer=rule.get("by", "browser rule"))
        questions.append(entry)
        row["updated_at"] = ledger().now_iso()
        return dict(entry)

    entry = ledger().locked_mutation(add)
    if entry is None:
        print(json.dumps({"asked": False, "reason": "ledger row vanished", "task_id": args.task_id}))
        return 0
    if rule:
        by = rule.get("by", "browser rule")
        log(f"{args.task_id} {entry['id']} auto-answered by the {by}: {rule['answer'][:120]}")
        print(json.dumps({"asked": False, "auto_answered": True, "task_id": args.task_id, "qid": entry["id"],
                          "answer": rule["answer"],
                          "next": ("continue on this answer; CoS and the owner are not asked who signs in"
                                   if by == "sign-in rule" else
                                   "continue on this answer; CoS and the owner are not asked about browser tools")}))
        return 0
    line = question_line(task, entry["id"], question, list(args.option), default)
    update_question(args.task_id, entry["id"], line=line)
    sent = send_once(line)
    if sent.get("ok"):
        update_question(args.task_id, entry["id"], delivered=True, delivered_at=now_iso(), cos_ref=sent.get("ref"))
        log(f"{args.task_id} {entry['id']} delivered to {sent.get('ref')}")
    else:
        update_question(args.task_id, entry["id"], last_refusal=sent.get("reason"))
        parked = park_undelivered(task, entry, line, str(sent.get("reason") or ""))
        log(f"{args.task_id} {entry['id']} not delivered yet ({sent.get('reason')}); parked in the CoS outbox "
            f"({parked}), retrying in the background")
        if os.environ.get("ASK_COS_DRY_RUN") != "1" and not args.no_retry:
            spawn_retry(args.task_id, entry["id"])
    capture_owner_action(lambda capture: capture.capture_question_soon(task, entry))
    print(json.dumps({"asked": True, "task_id": args.task_id, "qid": entry["id"], "delivered": bool(sent.get("ok")),
                      "reason": sent.get("reason"), "default": default, "line": line,
                      "next": "continue on the default; the answer arrives as a steer in this thread"}))
    return 0


def command_retry(args: argparse.Namespace) -> int:
    deadline = time.monotonic() + RETRY_MINUTES * 60
    while time.monotonic() < deadline:
        time.sleep(RETRY_SECONDS)
        task = ledger().find_task(ledger().load_payload(), args.task_id)
        q = next((q for q in (task or {}).get("worker_questions") or [] if q.get("id") == args.qid), None)
        if task is None or q is None or q.get("delivered") or q.get("answered"):
            return 0
        if task.get("status") not in ("routing", "active"):
            return 0   # the worker reported; its report carries the default it chose
        import cos_outbox
        key = outbox_key(args.task_id, args.qid)
        parked = cos_outbox.has(key)
        if parked and cos_outbox.claim(key) is None:
            return 0   # the CoS prompt hook took it
        sent = send_once(str(q.get("line") or ""))
        if sent.get("ok"):
            if parked:
                cos_outbox.drop(key)
            update_question(args.task_id, args.qid, delivered=True, delivered_at=now_iso(), cos_ref=sent.get("ref"))
            log(f"{args.task_id} {args.qid} delivered to {sent.get('ref')} on retry")
            return 0
        if parked:
            cos_outbox.release(key, str(sent.get("reason") or ""))
        update_question(args.task_id, args.qid, last_refusal=sent.get("reason"))
    update_question(args.task_id, args.qid, delivery_gave_up_at=now_iso())
    log(f"{args.task_id} {args.qid} not typed after {RETRY_MINUTES:g} minutes; it stays in the CoS outbox for the next CoS prompt")
    return 0


def command_answered(args: argparse.Namespace) -> int:
    task = ledger().find_task(ledger().load_payload(), args.task_id)
    open_q = [q for q in (task or {}).get("worker_questions") or [] if not q.get("answered")]
    qid = args.qid or (open_q[-1]["id"] if open_q else "")
    out = update_question(args.task_id, qid, answered=True, answered_at=now_iso(), answer=args.answer) if qid else None
    capture_owner_action(lambda capture: capture.sync_task(args.task_id))
    print(json.dumps({"answered": bool(out), "task_id": args.task_id, "qid": qid}))
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    ask = sub.add_parser("ask")
    ask.add_argument("--task-id", required=True)
    ask.add_argument("--option", action="append", default=[], help="one option per flag, (a), (b), ... in order")
    ask.add_argument("--default", default="", help="the option letter or text the worker continues on")
    ask.add_argument("--no-retry", action="store_true")
    ask.add_argument("--summary", default="", help="what is being decided, in plain words with no ids (the inbox's summary line)")
    ask.add_argument("question", nargs="+")
    ask.set_defaults(func=command_ask)
    retry = sub.add_parser("retry")
    retry.add_argument("--task-id", required=True)
    retry.add_argument("--qid", required=True)
    retry.set_defaults(func=command_retry)
    answered = sub.add_parser("answered")
    answered.add_argument("--task-id", required=True)
    answered.add_argument("--qid", default="")
    answered.add_argument("--answer", default="")
    answered.set_defaults(func=command_answered)
    if argv and argv[0] not in ("ask", "retry", "answered", "-h", "--help"):
        argv = ["ask", *argv]   # `ask_cos.py --task-id ... "question"` is the ask form
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    no_window.install()
    sys.exit(main(sys.argv[1:]))

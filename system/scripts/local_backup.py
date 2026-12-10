#!/usr/bin/env python3
"""Nightly backup of ~/.claude, ~/.switchboard and the owner files into local/backups/<hostname>/<date>/.

local/ sits inside the switchboard repo, gitignored and left out of the kit, so a
synced repo folder (such as Dropbox) carries the copy off the laptop. One dated backup:

    local/backups/<hostname>/<YYYY-MM-DD>/
        manifest.json    counts, sizes, SHA-256 of every file and archive
        LEFT-OUT.txt     what was left out, why, and how to get each one back
        claude.zip       ~/.claude
        switchboard.zip        ~/.switchboard
        owner.zip        local/agents-local.md, local/user-lens.yaml, local/machines/, local/skills/
        repo.bundle      git bundle of all refs (.git never syncs through Dropbox)

Commands (run from anywhere; all paths resolve to the main checkout):

    python3 system/scripts/local_backup.py run             take a backup now
    python3 system/scripts/local_backup.py run --if-due    the scheduled form: skip when today's copy exists
    python3 system/scripts/local_backup.py list            backups on disk, with sizes
    python3 system/scripts/local_backup.py verify          re-check the newest backup
    python3 system/scripts/local_backup.py restore         show what a restore would do
    python3 system/scripts/local_backup.py restore --apply restore; newer local files are kept
    python3 system/scripts/local_backup.py restore-git --into <folder>
    python3 system/scripts/local_backup.py health --alert  CoS line on failure or age over 48 h
    python3 system/scripts/local_backup.py scrub           list members older backups hold that today's rules leave out
    python3 system/scripts/local_backup.py scrub --apply   remove them from those backups (archive and manifest)

Rules:
  * Secrets stay out. Credential files are never read into a backup. Other files
    are scanned for token patterns: a transcript keeps its text with the token
    replaced by [REDACTED:<kind>]; any other file with a hit is left out whole.
    A transcript also loses any run of plain lowercase words that reads like a recovery
    phrase. Every value stored in ~/.switchboard/secrets or in a switchboard-* Windows Credential Manager entry
    (rt-5bf8364a0596) is also replaced with [REDACTED:known-secret] in transcripts, and any other file holding one is left out whole (rt-2da6001bf910). A plain
    password that was never stored has no shape to match, so it is still not caught.
  * Every backup is built in a .staging folder, verified member by member, then
    renamed into place. A refused or crashed run publishes nothing and deletes nothing.
    When local/backups sits in Dropbox or OneDrive, the staging folder is built outside it
    (%LOCALAPPDATA%\\switchboard\\backup-staging on Windows), so the sync client never sees, and
    never holds, a half-built copy. If the folder still cannot be renamed in, the files move
    in one by one, manifest.json last, so the dated folder reads as a backup only once whole.
    One case publishes on purpose: when only the git bundle fails, the verified home
    copy still goes out, with no repo.bundle, marked partial, and the run still counts
    as failed and alerts CoS. It prunes nothing, and a later run that day replaces it.
  * Retention runs only after a verified backup: 14 newest daily copies, then the
    newest copy of each of the 8 next weeks. It only touches this host's folder.
  * A restore never overwrites a local file newer than the backup copy, and a
    replaced older file goes to <root>/.pre-restore-<stamp>/ first.
  * The git history is scanned for token shapes every night. A hit withholds the
    bundle and alerts CoS, because a bundle cannot be redacted.
  * A run that would publish an empty or collapsed copy (a wrong folder, a wiped
    home) fails instead, so one bad night cannot push out good copies.
  * One process plus four git calls (log, bundle, verify, list-heads). No per-file
    forks: Windows has a process leak.

Standard library only and importable on its own, because the kit's install.py
loads this file before the destination exists. Guide: docs/backup-and-restore.md.
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from datetime import date as date_cls, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

SCHEMA = 1
DAILY_KEEP = 14
WEEKLY_KEEP = 8
ALERT_AGE_HOURS = 48
ALERT_REPEAT_HOURS = 24
LOCK_STALE_HOURS = 6  # a .run.lock older than this was left by a killed run
SHRINK_LIMIT = 0.5  # a root under half its previous file count is refused
MTIME_SLOP = 2.0  # seconds; zip and filesystem clocks round
MAX_PLAIN_BYTES = 64 * 1024 * 1024  # non-transcript files larger than this are listed, not copied
STATE_FILE = "system/state/local-backup.json"
BUNDLE_NAME = "repo.bundle"
OWNER_ROOT = "owner"
ROOT_NAMES = ("claude", "switchboard", OWNER_ROOT)
# The only paths read under local/. Named one by one, so local/backups is never walked
# and a new folder there stays out until someone adds it here.
OWNER_PATHS = ("agents-local.md", "user-lens.yaml", "machines", "skills")
OWNER_SCRATCH_DIR = "switchboard-local"  # stands in for local/ under an explicit home
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ZIP_TIME_FLOOR = (1980, 1, 1, 0, 0, 0)

# ---------------------------------------------------------------- what stays out

RECOVERY = {
    "claude-login": "Sign in again: run claude, then /login. Nothing else depends on this file.",
    "google-connector": "Run: switchboard login google. It opens the consent page and writes a new token.",
    "google-client": "Download the OAuth client JSON again from Google Cloud Console (APIs & Services, Credentials), "
                     "save it to ~/.switchboard/connectors/google-oauth-client.json, then run: switchboard login google.",
    "slack-connector": "Run: switchboard login slack.",
    "dropbox-connector": "Run: switchboard login dropbox --app-key <KEY>. The app key is on the app's page at "
                         "https://www.dropbox.com/developers/apps.",
    "secret-file": "Copy it from its source or issue a new one. It holds a credential, so it never goes to Dropbox.",
    "secret-content": "The file matched a token pattern (listed), so it was left out whole. Copy it by hand after "
                      "removing the token, or recreate it.",
    "env-secret": "The line was removed from the backed-up env file. Add KEY=VALUE back to ~/.switchboard/env by hand; "
                  "issue a new value from the service if the old one is gone.",
    "shell-snapshot": "Nothing to do. Claude Code writes new shell snapshots. These can hold exported secrets.",
    "plugin-cache": "Run: bash system/scripts/install-claude-code.sh. Plugins and marketplaces download again.",
    "transient": "Nothing to do. Claude Code or switchboard recreates this as it runs.",
    "undo-history": "Not recoverable. It is Claude Code's per-session edit undo history.",
    "secure-store": "Nothing to do. Files in ~/.switchboard/secure stay on this machine and never go to Dropbox, and they are never "
                    "opened by a backup.",
    "secrets-folder": "Files in ~/.switchboard/secrets (the low-risk password store, API keys and tokens) stay on this machine and "
                      "never go to Dropbox, and they are never opened by a backup. Windows Credential Manager entries (switchboard-*) "
                      "stay in Windows too. On a new machine, save each key or password again with the one line "
                      "python system/scripts/low_risk_secrets.py add-command <name> prints, and issue each key or token "
                      "again from its service.",
    "transcripts-off": "SWITCHBOARD_BACKUP_TRANSCRIPTS=off is set. Remove that line from ~/.switchboard/env to back them up again.",
    "history-secret": "Commit history holds a token shape, so repo.bundle was left out of this backup. Remove it from "
                      "history, or set SWITCHBOARD_BACKUP_ALLOW_HISTORY=on in ~/.switchboard/env if it is a false alarm.",
    "too-large": "Copy it by hand if you need it. It is over the 64 MB limit for a non-transcript file.",
    "unreadable": "The file was locked or vanished during the run. The next night's run picks it up.",
    "claude-json": "Run: bash system/scripts/install-claude-code.sh for MCP servers, then sign in to Claude Code. "
                   "Project trust prompts come back once each.",
    "figma-token": "Issue a new personal access token in Figma (Settings, Security), then save it to ~/.figma-token.",
    "amp-secrets": "Recreate ~/.config/amp/secrets.env from each service's settings page.",
    "gcal-credentials": "Run the gcal skill's sign-in again, or use: switchboard login google.",
    "gdrive-credentials": "Run the gdrive skill's sign-in again, or use: switchboard login google.",
}

# First path segment under ~/.claude (or a longer prefix) -> recovery key.
CLAUDE_SKIP_PREFIXES = {
    ".credentials.json": "claude-login",
    "shell-snapshots": "shell-snapshot",
    "plugins/marketplaces": "plugin-cache",
    "plugins/cache": "plugin-cache",
    "plugins/plugin-directory-cache-v2.json": "plugin-cache",
    "security": "transient",  # plugin virtualenv, pip scratch, per-session warning state (over 400 MB)
    "cache": "transient",
    "downloads": "transient",
    "backups": "transient",
    "bridge-spawn": "transient",
    "session-env": "transient",
    "sessions": "transient",
    "state": "transient",
    "telemetry": "transient",
    "debug": "transient",
    "statsig": "transient",
    "paste-cache": "transient",
    "image-cache": "transient",
    "ide": "transient",
    "file-history": "undo-history",
}
SWITCHBOARD_SKIP_PREFIXES = {
    "connectors/google-token.json": "google-connector",
    "connectors/google-oauth-client.json": "google-client",
    "connectors/slack-token.json": "slack-connector",
    "connectors/dropbox-token.json": "dropbox-connector",
    "connectors": "secret-file",
    "secure": "secure-store",
    "secrets": "secrets-folder",  # the low-risk password store and API keys (rt-71409e743802)
    "logs": "transient",
    "verify-logs": "transient",
    "wmux-session-store.json": "transient",
    "wmux-sidecar.json": "transient",
}
SKIP_PREFIXES = {"claude": CLAUDE_SKIP_PREFIXES, "switchboard": SWITCHBOARD_SKIP_PREFIXES, OWNER_ROOT: {}}

TRANSIENT_NAME_RE = re.compile(r"^(\.last-.*|\.pre-restore-.*|\.session-.*\.tmp|\.sidecar-.*\.tmp|.*\.lock|\.DS_Store|Thumbs\.db)$")
# File names that hold a credential by their nature. skills/ is exempt from the
# token-name rule (design-token files), and the content scan still reads it.
SECRET_NAME_RE = re.compile(
    r"^(\.?credentials(\..*)?|.*credentials.*\.json|\.netrc|\.env(\..*)?|secrets?\.env|auth\.json|oauth.*\.json"
    r"|.*\.pem|.*\.key|.*\.p12|.*\.pfx|id_(rsa|ed25519|ecdsa|dsa)|cookies(\.sqlite)?|\.figma-token)$", re.I)
# A copy of ~/.claude.json holds the account record and MCP environment values. The
# file itself is never read, and a saved copy elsewhere stays out with it.
CLAUDE_JSON_RE = re.compile(r"^(\.claude\.json.*|claude\.before-.*\.json)$", re.I)
TOKEN_NAME_RE = re.compile(r"(^|[-_.])(token|tokens|secret|secrets)([-_.].*)?\.json$", re.I)
ENV_NAME_RE = re.compile(r"^env(\.(bak|clobbered)[-.].*)?$")
ENV_SECRET_KEY_RE = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL|AUTH)", re.I)

# (name, pattern). Group 1, when present, is the only part replaced, so JSON stays valid.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = tuple((n, re.compile(p)) for n, p in (
    ("anthropic-key", rb"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{20,}"),
    ("openai-key", rb"(?<![A-Za-z0-9_-])sk-(?:proj-)?[A-Za-z0-9_-]{32,}"),
    ("slack-token", rb"(?<![A-Za-z0-9])xox[abeoprs]-[A-Za-z0-9-]{10,}"),
    ("github-token", rb"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
    ("google-token", rb"(?<![A-Za-z0-9])ya29\.[A-Za-z0-9_-]{20,}"),
    ("google-refresh-token", rb"(?<![A-Za-z0-9/])1//[0-9A-Za-z_-]{30,}"),
    ("google-api-key", rb"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}"),
    ("google-client-secret", rb"(?<![A-Za-z0-9])GOCSPX-[A-Za-z0-9_-]{20,}"),
    ("aws-key", rb"(?<![A-Z0-9])A(?:KIA|SIA)[0-9A-Z]{16}"),
    ("aws-secret", rb"(?i:aws_?secret(?:_?access)?_?key)[\"'\\]*\s*[=:]\s*[\"'\\]*([A-Za-z0-9/+=]{40})"),
    ("figma-token", rb"(?<![A-Za-z0-9])figd_[A-Za-z0-9_-]{20,}"),
    ("jwt", rb"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    # Bounded to key characters, so an unterminated key cannot swallow the rest of a JSONL line.
    # A backslash only as part of an escaped newline: stopping on half of \" would break the JSON.
    ("private-key", rb"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:[A-Za-z0-9+/=\s]|\\{1,4}[nr]){0,8192}(?:-----END [A-Z ]*PRIVATE KEY-----)?"),
    ("json-credential", rb"\\?[\"'](?:refresh_token|access_token|id_token|client_secret|api_key|apiKey|password)\\?[\"']"
                        rb"\s*:\s*\\?[\"']([^\"'\s\\]{16,})"),
    ("bearer-token", rb"(?i:bearer)\s+([A-Za-z0-9._~+/-]{24,})"),
    ("basic-auth", rb"(?i:authorization)[\"'\\]*\s*:\s*[\"'\\]*(?i:basic)\s+([A-Za-z0-9+/=]{12,})"),
    ("password-field", rb"(?<![A-Za-z0-9_])(?i:password|passwd|pwd)[\"'\\]*\s*[=:]\s*[\"'\\]*([^\s\"'\\,;{}\[\]]{6,})"),
    # The value must hold a digit, so TOKEN = some_function_name is not a hit. The
    # lookbehind stops a base64 blob in a transcript from costing a rescan per byte.
    ("assigned-secret", rb"(?<![A-Za-z0-9_])(?i:[A-Z0-9_]{0,40}(?:API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD)[A-Z0-9_]{0,40})[\"'\\]*\s*[=:]\s*[\"'\\]*"
                        rb"((?=[A-Za-z_+=-]{0,256}[0-9])[A-Za-z0-9_+=-]{20,})"),
    # A folder listing can print one from a filename.
    ("ssn-shape", rb"(?<![\d-])(?:\d{3}-\d{2}-\d{4}|\d{3} \d{2} \d{4})(?![\d-])"),
))
# Shape-only patterns: code and docs in a skill trip them, and skills are copies from the repo.
GENERIC_KINDS = {"assigned-secret", "json-credential", "bearer-token", "basic-auth", "password-field", "ssn-shape"}
# Too loose to leave a whole file out over ("password: required"), and harmless to redact in a chat log.
TRANSCRIPT_ONLY_KINDS = {"password-field", "ssn-shape"}
# A literal each pattern needs, so most lines skip the regex: a substring test is
# far cheaper than a lookbehind regex on a megabyte transcript line. Lowercase needles
# are tested against the lowercased line.
NEEDLES: dict[str, tuple[bytes, ...]] = {
    "anthropic-key": (b"sk-ant-",), "openai-key": (b"sk-",), "slack-token": (b"xox",),
    "github-token": (b"gho_", b"ghp_", b"ghu_", b"ghs_", b"ghr_", b"github_pat_"), "google-token": (b"ya29.",),
    "google-refresh-token": (b"1//",), "google-api-key": (b"AIza",), "google-client-secret": (b"GOCSPX-",),
    "aws-key": (b"AKIA", b"ASIA"), "figma-token": (b"figd_",), "jwt": (b"eyJ",), "private-key": (b"PRIVATE KEY",),
    "ssn-shape": (b"-", b" "),
}
LOWER_NEEDLES: dict[str, tuple[bytes, ...]] = {
    "json-credential": (b"refresh_token", b"access_token", b"id_token", b"client_secret", b"api_key", b"apikey", b"password"),
    "bearer-token": (b"bearer",),
    "basic-auth": (b"authorization",),
    "password-field": (b"password", b"passwd", b"pwd"),
    "aws-secret": (b"aws_secret", b"awssecret", b"aws_access", b"secret_access"),
    "assigned-secret": (b"apikey", b"api_key", b"secret", b"token", b"password", b"passwd"),
}


# A recovery phrase has no token shape: it is 12 to 24 plain lowercase words. Prose is too, so a run
# only counts if a stretch of WORD_RUN_MIN words has almost no function words, barely repeats, and
# is not an alphabetical list. No wordlist ships here, so the check covers any phrase scheme.
# A separator is whitespace, an escaped newline, or a list number ("1. word 2. word"). A comma isn't:
# on real transcripts nearly every hit was a comma-separated keyword list in a skill description.
# A word may follow an escaped newline, which is why that case comes before the lookbehind on a backslash.
WORD_RUN_KIND = "word-run"
WORD_RUN_MIN = 12
WORD_RUN_RE = re.compile(
    rb"(?:(?<=\\[nrt])|(?<![A-Za-z0-9_'\\/.:@#$%&=+-]))"
    rb"[a-z]{3,10}(?:(?:\s|\\[nrt]|(?<!\d)\d{1,2}(?!\d)[.):]?)+[a-z]{3,10}){" + str(WORD_RUN_MIN - 1).encode() + rb",}"
    rb"(?![A-Za-z0-9_'\\/-])")
WORD_RUN_TOKEN_RE = re.compile(rb"\\[nrt]|[a-z]{3,10}")
WORD_RUN_COMMON = frozenset(
    b"the and for that this with you was but not have from they will would there their what which when were been "
    b"has had can should could does did just your our its how why she her him his them then than these those "
    b"because while are any all".split())


def word_run_spans(data: bytes) -> list[tuple[int, int]]:
    """Byte ranges that read like a recovery phrase, merged, in order."""
    spans: list[tuple[int, int]] = []
    if len(data) < WORD_RUN_MIN * 4 - 1:
        return spans
    for run in WORD_RUN_RE.finditer(data):
        words = [m for m in WORD_RUN_TOKEN_RE.finditer(data, run.start(), run.end()) if m.group(0)[:1] != b"\\"]
        for i in range(len(words) - WORD_RUN_MIN + 1):
            window = [m.group(0) for m in words[i:i + WORD_RUN_MIN]]
            if (sum(w in WORD_RUN_COMMON for w in window) > 1 or len(set(window)) < WORD_RUN_MIN - 2
                    or window == sorted(window)):
                continue
            start, end = words[i].start(), words[i + WORD_RUN_MIN - 1].end()
            if spans and start <= spans[-1][1]:
                spans[-1] = (spans[-1][0], end)
            else:
                spans.append((start, end))
    return spans


def candidates(data: bytes) -> list[tuple[str, re.Pattern[bytes]]]:
    """The patterns whose needed literal is in this text."""
    lowered = data.lower()
    out = []
    for name, pat in SECRET_PATTERNS:
        needles = NEEDLES.get(name)
        if needles is not None:
            if any(n in data for n in needles):
                out.append((name, pat))
        elif any(n in lowered for n in LOWER_NEEDLES[name]):
            out.append((name, pat))
    return out

CANNOT_RESTORE = (
    "Sign-ins and tokens: Claude Code login, Google, Slack and Dropbox connector tokens, Figma token, anything in secrets.env. "
    "Each one is issued again by its service.",
    "~/.claude.json: MCP server list, account record and project trust prompts live there and it is not backed up. "
    "install-claude-code.sh re-registers the MCP servers.",
    "Claude Code undo history (file-history), shell snapshots, session state, and plugin caches (they download again).",
    "Text a transcript's token pattern replaced stays [REDACTED:<kind>] in the restored copy.",
    "Anything changed after the backup ran, up to about a day of work.",
    "Project memory is keyed by folder path. If switchboard moves to a different folder, rename the matching folder under "
    "~/.claude/projects or Claude Code starts that project's memory empty.",
    "Scheduled tasks, launchd agents, PATH edits and installed programs live outside these folders: install-all.sh "
    "rebuilds them.",
    "people/, notes/, workstreams/ and the rest of the repo, apart from the four owner paths in local/, are not in "
    "this backup: Dropbox carries those files, and the bundle carries committed history only.",
)


class BackupError(RuntimeError):
    pass


# ---------------------------------------------------------------- paths

def main_checkout(start: Path) -> Path:
    """The main checkout, read from the .git file with no git process.

    In a linked worktree .git is a file naming <main>/.git/worktrees/<id>."""
    git_path = start / ".git"
    if git_path.is_file():
        try:
            text = git_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return start
        if text.startswith("gitdir:"):
            gitdir = Path(text.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (start / gitdir).resolve()
            if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                return gitdir.parent.parent.parent
    return start


def default_repo() -> Path:
    return main_checkout(Path(__file__).resolve().parents[2])


def backups_root(repo: Path) -> Path:
    return repo / "local" / "backups"


def host_name() -> str:
    raw = (socket.gethostname() or platform.node() or "unknown-host").strip().lower()
    raw = raw.removesuffix(".local")
    return re.sub(r"[^a-z0-9._-]+", "-", raw) or "unknown-host"


def os_name() -> str:
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")


def home_roots(home: Path | None = None, env: dict[str, str] | None = None, repo: Path | None = None) -> dict[str, Path]:
    """Where each root lives. An explicit home ignores every override and the repo, so a
    scratch run or restore can never reach the real folders. The owner files live in the
    switchboard folder, so with no home and no repo that root is absent."""
    if home is not None:
        return {"claude": home / ".claude", "switchboard": home / ".switchboard", OWNER_ROOT: home / OWNER_SCRATCH_DIR}
    env = os.environ if env is None else env
    base = Path.home()
    roots = {"claude": Path(env.get("CLAUDE_CONFIG_DIR") or base / ".claude"),
             "switchboard": Path(env.get("SWITCHBOARD_STATE_HOME") or base / ".switchboard")}
    if repo is not None:
        roots[OWNER_ROOT] = repo / "local"
    return roots


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(text: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# A busy folder on Windows. A nightly run can build a verified copy in its staging folder and
# then fail the final rename with WinError 5, Access is denied, after its retries: something has a file inside the fresh folder open
# without delete sharing (Dropbox hashing new files, an antivirus scan, the search indexer),
# and Windows refuses to rename a folder while that holds. WinError 32 (in use by another
# process) is the same refusal. Both are retried with the trash helper's busy-folder pattern
# (switchboard-trash.py, BUSY_WAIT_S): pauses of 1, 2, 3 and 5 s, then 5 s each, for about 20 s.
# When the holder is a sync client (Dropbox, OneDrive) the wait runs on to the trash helper's
# Dropbox wait, because a sync client lets go once it has read the new files; 15.5 s was not
# always enough. When the wait runs out, the error names the program holding the folder,
# from the Windows Restart Manager.
RENAME_BUSY_WINERRORS = (5, 32)
RENAME_WAIT_S = 20.0          # SWITCHBOARD_BACKUP_RENAME_WAIT_S overrides
RENAME_SYNC_WAIT_S = 90.0     # when the holder is a sync client; SWITCHBOARD_BACKUP_RENAME_SYNC_WAIT_S overrides
RENAME_WAIT_MAX_S = 1800.0    # an override is capped at 30 minutes
RENAME_PAUSES_S = (1, 2, 3, 5)
SYNC_CLIENTS = re.compile(r"dropbox|onedrive|google ?drive|icloud", re.I)
IS_WINDOWS = os.name == "nt"


def _wait_setting(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return min(max(0.0, value), RENAME_WAIT_MAX_S) if value == value else default   # NaN: default


def busy_refusal(exc: BaseException) -> bool:
    """True for the two Windows refusals a holder that lets go soon causes."""
    return IS_WINDOWS and isinstance(exc, OSError) and getattr(exc, "winerror", None) in RENAME_BUSY_WINERRORS


def folder_holders(folder: Path, limit: int = 200) -> list[str] | None:
    """Programs with a file under `folder` open, as 'Name (pid N)', from the Windows Restart
    Manager. None when it cannot tell (not Windows, the API failed). Restart Manager sees files
    only, so a program holding just the folder itself is not listed."""
    if not IS_WINDOWS:
        return None
    files: list[str] = [str(folder)] if os.path.isfile(folder) else []
    try:
        for base, _dirs, names in os.walk(folder):
            files += [os.path.join(base, n) for n in names]
            if len(files) >= limit:
                break
    except OSError:
        return None
    files = files[:limit]
    if not files:
        return []
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None

    class UniqueProcess(ctypes.Structure):
        _fields_ = [("dwProcessId", wintypes.DWORD), ("ProcessStartTime", wintypes.FILETIME)]

    class ProcessInfo(ctypes.Structure):
        _fields_ = [("Process", UniqueProcess), ("strAppName", wintypes.WCHAR * 256),
                    ("strServiceShortName", wintypes.WCHAR * 64), ("ApplicationType", ctypes.c_int),
                    ("AppStatus", wintypes.ULONG), ("TSSessionId", wintypes.DWORD), ("bRestartable", wintypes.BOOL)]
    try:
        rm = ctypes.WinDLL("rstrtmgr")
    except OSError:
        return None
    session, key = wintypes.DWORD(), ctypes.create_unicode_buffer(64)
    if rm.RmStartSession(ctypes.byref(session), 0, key) != 0:
        return None
    try:
        paths = (wintypes.LPCWSTR * len(files))(*files)
        if rm.RmRegisterResources(session, len(paths), paths, 0, None, 0, None) != 0:
            return None
        needed, count, reasons = wintypes.UINT(0), wintypes.UINT(0), wintypes.DWORD(0)
        result = rm.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), None, ctypes.byref(reasons))
        if result == 0:
            return []
        for _ in range(3):   # ERROR_MORE_DATA (234): read the holders; a holder that appears in between asks again
            if result != 234:
                return None
            info = (ProcessInfo * max(needed.value, 1))()
            count = wintypes.UINT(len(info))
            result = rm.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), info, ctypes.byref(reasons))
            if result == 0:
                break
        else:
            return None
        if result != 0:
            return None
        found = []
        for row in info[:count.value]:
            name = row.strAppName or row.strServiceShortName or "a program"
            found.append(f"{name} (pid {row.Process.dwProcessId})")
        return sorted(set(found))
    except (OSError, ValueError):
        return None
    finally:
        rm.RmEndSession(session)


def in_sync_folder(path: Path, env: dict[str, str] | None = None) -> bool:
    """True when `path` sits in a Dropbox folder (an ancestor holds Dropbox's `.dropbox` marker
    or `.dropbox.cache` folder, as switchboard-trash.py checks) or under a OneDrive root."""
    env = os.environ if env is None else env
    full = Path(os.path.abspath(path))
    for parent in full.parents:
        if (parent / ".dropbox").is_file() or (parent / ".dropbox.cache").is_dir():
            return True
    for key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        root = env.get(key)
        if root and os.path.normcase(str(full)).startswith(os.path.normcase(os.path.abspath(root)) + os.sep):
            return True
    return False


def holder_text(holders: list[str] | None) -> str:
    if holders:
        return "held by " + ", ".join(holders[:5])
    if holders == []:
        return ("no program had a file inside it open, so a program held the folder itself "
                "(Dropbox and other sync clients watch folders), which Windows cannot name")
    return "the holder could not be named (Restart Manager unavailable)"


def rename_retry(src: Path, dst: Path, wait: float | None = None, sync_wait: float | None = None,
                 holders: Callable[[Path], list[str] | None] | None = None,
                 sleep: Callable[[float], None] | None = None, clock: Callable[[], float] | None = None) -> None:
    """Rename, retrying WinError 5 and 32 while another program holds the folder on Windows
    (the trash helper's busy-folder pattern). Any other error fails at once. When the wait
    runs out, the error names the holder."""
    wait = _wait_setting("SWITCHBOARD_BACKUP_RENAME_WAIT_S", RENAME_WAIT_S) if wait is None else wait
    sync_wait = (_wait_setting("SWITCHBOARD_BACKUP_RENAME_SYNC_WAIT_S", RENAME_SYNC_WAIT_S)
                 if sync_wait is None else sync_wait)
    holders, sleep, clock = holders or folder_holders, sleep or time.sleep, clock or time.monotonic
    started, tries, named, limit, sync_folder = clock(), 0, None, wait, None
    while True:
        tries += 1
        try:
            os.rename(src, dst)
            if tries > 1:
                print(f"local_backup: renamed {src.name} to {dst.name} after {tries} tries over "
                      f"{int(clock() - started)} s ({holder_text(named)})", file=sys.stderr)
            return
        except OSError as exc:
            if not busy_refusal(exc):
                raise
            if sync_folder is None:
                sync_folder = in_sync_folder(src)
            waited = clock() - started
            if tries == 1 or waited + RENAME_PAUSES_S[-1] >= limit:
                named = holders(src)   # first, and again just before giving up, since the holder can change
            # A sync client named as the holder, or no named holder inside a synced folder (Dropbox can
            # hold the folder itself, which the Restart Manager cannot see), gets the sync client's wait.
            synced = bool(named and any(SYNC_CLIENTS.search(h) for h in named)) or (not named and bool(sync_folder))
            limit = max(wait, sync_wait) if synced else wait
            pause = min(RENAME_PAUSES_S[min(tries - 1, len(RENAME_PAUSES_S) - 1)], limit - waited)
            if pause <= 0:
                error = PermissionError(exc.errno, f"{exc.strerror}; {src.name} could not be renamed to {dst.name} "
                                        f"after {tries} tries over {int(waited)} s, {holder_text(named)}")
                error.winerror = getattr(exc, "winerror", None)   # type: ignore[attr-defined]
                raise error from exc
            if tries == 1:
                print(f"local_backup: {src.name} is busy ({holder_text(named)}); retrying the rename for up to "
                      f"{int(limit)} s", file=sys.stderr)
            sleep(pause)


def remove_tree(path: Path, attempts: int = 5) -> None:
    """Delete a folder, retrying while a sync client holds a file on Windows."""
    def clear_readonly(func: Callable, target: str, _exc: Any) -> None:
        os.chmod(target, 0o700)
        func(target)
    for i in range(attempts):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=clear_readonly)
            else:
                shutil.rmtree(path, onerror=clear_readonly)
            return
        except FileNotFoundError:
            return
        except OSError:
            if os.name != "nt" or i == attempts - 1:
                raise
            time.sleep(0.5 * 2 ** i)


# Build outside the sync folder (rt-f99070d02378). A nightly run built a verified copy in
# local/backups/<host>/.staging-<day>-<pid> and then failed the final rename after 21 tries over
# 90 s, held by Dropbox: Dropbox reads every new file in a synced folder, and a 1.5 GB archive
# took longer than the wait. So when local/backups sits in a sync folder, the copy
# is built in a local folder the sync client never watches and moved in at the end. On the same
# volume that is one rename of a folder nobody holds; on another volume, or if the rename is still
# refused, the files move in one at a time, manifest.json last (publish_files).
STAGING_ENV = "SWITCHBOARD_BACKUP_STAGING_DIR"
MANIFEST_NAME = "manifest.json"


def local_cache_dir(env: dict[str, str] | None = None) -> Path:
    """This machine's unsynced per-user folder for switchboard scratch."""
    env = os.environ if env is None else env
    if IS_WINDOWS:
        return Path(env.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "switchboard"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "switchboard"
    return Path(env.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "switchboard"


def staging_parent(host_dir: Path, host: str, override: str | None = None,
                   env: dict[str, str] | None = None) -> Path:
    """Where the .staging folder is built: SWITCHBOARD_BACKUP_STAGING_DIR/<host> when set, a local
    folder outside the sync client when host_dir sits in Dropbox or OneDrive, else host_dir."""
    if override:
        return Path(override).expanduser() / host
    if in_sync_folder(host_dir, env):
        return local_cache_dir(env) / "backup-staging" / host
    return host_dir


def cross_device(exc: BaseException) -> bool:
    """A rename refused because the two paths sit on different volumes."""
    return isinstance(exc, OSError) and (getattr(exc, "winerror", None) == 17 or exc.errno == errno.EXDEV)


def move_file(src: Path, dst: Path) -> bool:
    """Move one file, retrying a busy refusal; copy then delete across volumes. True when copied."""
    try:
        rename_retry(src, dst)
        return False
    except OSError as exc:
        if not cross_device(exc):
            raise
    part = dst.with_name(f".{dst.name}.part")
    try:
        shutil.copyfile(src, part)
        rename_retry(part, dst)   # the sync client may be reading the fresh .part file
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
        raise
    src.unlink()
    return True


def publish_files(staging: Path, final: Path, reuse: bool = False) -> bool:
    """Move the staging files into `final` one at a time, manifest.json last, so the dated folder
    reads as a backup only once every member is in. `reuse` fills an incomplete dated folder
    (no readable manifest) in place. True when any file was copied rather than renamed."""
    names = sorted((p.name for p in staging.iterdir() if p.is_file()), key=lambda n: (n == MANIFEST_NAME, n))
    if reuse:
        (final / MANIFEST_NAME).unlink(missing_ok=True)
        for extra in final.iterdir():
            if extra.is_file() and extra.name not in names:
                extra.unlink()   # a stale member, such as a repo.bundle this copy does not have
    final.mkdir(exist_ok=reuse)
    copied = False
    for name in names:
        if reuse:
            (final / name).unlink(missing_ok=True)
        copied = move_file(staging / name, final / name) or copied
    return copied


def publish(staging: Path, final: Path, reuse: bool = False) -> str:
    """Put the verified staging folder at its dated name: one folder rename when it goes through,
    else file by file. Returns 'folder' or 'files' (or 'files-copied' across volumes)."""
    if not reuse:
        try:
            rename_retry(staging, final)
            return "folder"
        except OSError as exc:
            if final.exists():
                raise
            print(f"local_backup: moving {staging.name} into {final.name} file by file ({exc})", file=sys.stderr)
    return "files-copied" if publish_files(staging, final, reuse) else "files"


# ---------------------------------------------------------------- scanning

def decode_wide(data: bytes) -> bytes | None:
    """UTF-8 for a UTF-16 file, else None. PowerShell 5.1's > writes UTF-16, and every
    pattern here is bytes, so a wide file would otherwise pass the scan clean."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace").encode("utf-8")
    head = data[:4096]
    if len(head) >= 8:
        if head[1::2].count(0) >= len(head) // 2 * 0.8:
            return data.decode("utf-16-le", "replace").encode("utf-8")
        if head[0::2].count(0) >= len(head) // 2 * 0.8:
            return data.decode("utf-16-be", "replace").encode("utf-8")
    return None


# Values stored in ~/.switchboard/secrets (rt-2da6001bf910) and switchboard-* Credential Manager entries (rt-5bf8364a0596). A plain password has no token shape, so the patterns above
# miss it when it is pasted into a chat or printed by a script. run_backup loads every stored value once, in memory
# only, and redact_line replaces each one with [REDACTED:known-secret]. A plain password that was never stored still
# has nothing to match; storing it (low_risk_secrets.py add) lets the next backup catch it.
KNOWN_SECRET_KIND = "known-secret"
KNOWN_SECRET_MARKER = b"[REDACTED:" + KNOWN_SECRET_KIND.encode() + b"]"
MIN_KNOWN_SECRET_LEN = 6
MAX_SECRET_FILE_BYTES = 256 * 1024
_KNOWN_SECRETS: tuple[bytes, ...] = ()


def credential_manager_values() -> list[str]:
    """Every switchboard-* value in Windows Credential Manager (rt-5bf8364a0596), through low_risk_secrets, which masks
    each one in this process's output as it reads it. Empty off Windows or when the read fails. Never printed."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import low_risk_secrets  # noqa: PLC0415 - only the backup run needs it
        return low_risk_secrets.credential_values()
    except Exception:  # noqa: BLE001 - redaction falls back to the folder's values
        return []


def known_secret_values(folder: Path, extra: list[str] | tuple[str, ...] = ()) -> tuple[bytes, ...]:
    """Every value in the files of folder, plus extra (Credential Manager values), longest first, in each form a
    transcript may hold it. Never printed.

    A line with no = or : counts whole (a key file holds the key alone); a name=value or name: value line counts by
    its value, and NAME= with nothing after is a blank template line. Comments and values shorter than
    MIN_KNOWN_SECRET_LEN are skipped, because a short value would mask ordinary words."""
    found: set[bytes] = set()

    def add(part: str) -> None:
        if len(part) < MIN_KNOWN_SECRET_LEN:
            return
        found.add(part.encode("utf-8"))
        for ascii_only in (False, True):  # the forms a JSON transcript writes it in
            found.add(json.dumps(part, ensure_ascii=ascii_only)[1:-1].encode("utf-8"))
        found.add(urllib.parse.quote(part, safe="").encode("ascii"))  # in a URL or a form body
        found.add(urllib.parse.quote_plus(part, safe="").encode("ascii"))

    for value in extra:
        add(value.strip())
    try:
        files = sorted(p for p in folder.iterdir() if p.is_file())
    except OSError:
        return tuple(sorted(found, key=len, reverse=True))
    for path in files:
        try:
            raw = path.read_bytes()[:MAX_SECRET_FILE_BYTES]
        except OSError:
            continue
        text = (decode_wide(raw) or raw).decode("utf-8", "replace").lstrip("﻿")
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            pair = re.match(r"^[^=:]*?\s*[=:]\s*(.*)$", line)
            parts = [pair.group(1).strip().strip("\"'")] if pair else [line]
            for part in parts:
                add(part)
    return tuple(sorted(found, key=len, reverse=True))


def set_known_secrets(values: tuple[bytes, ...]) -> None:
    global _KNOWN_SECRETS
    _KNOWN_SECRETS = values


def known_secret_hit(data: bytes) -> bool:
    return any(value in data for value in _KNOWN_SECRETS)


def secret_kinds(data: bytes, transcript: bool = False) -> list[str]:
    view = decode_wide(data) or data
    kinds = [name for name, pat in candidates(view)
             if (transcript or name not in TRANSCRIPT_ONLY_KINDS) and pat.search(view)]
    if known_secret_hit(view):
        kinds.append(KNOWN_SECRET_KIND)
    if transcript and word_run_spans(view):
        kinds.append(WORD_RUN_KIND)
    return kinds


def redact_line(line: bytes) -> tuple[bytes, list[str]]:
    """Replace every token on one line. Returns the new line and the kinds found."""
    found: list[str] = []
    if _KNOWN_SECRETS and known_secret_hit(line):
        for value in _KNOWN_SECRETS:  # longest first, so a value inside a longer one is not cut in half
            if value in line:
                line = line.replace(value, KNOWN_SECRET_MARKER)
        found.append(KNOWN_SECRET_KIND)
    for name, pat in candidates(line):
        if not pat.search(line):
            continue
        marker = b"[REDACTED:" + name.encode() + b"]"

        def swap(m: re.Match[bytes], marker: bytes = marker) -> bytes:
            if m.re.groups:
                start, end = m.span(1)
                base = m.start()
                whole = m.group(0)
                return whole[:start - base] + marker + whole[end - base:]
            return marker
        line = pat.sub(swap, line)
        found.append(name)
    spans = word_run_spans(line)
    if spans:
        marker = b"[REDACTED:" + WORD_RUN_KIND.encode() + b"]"
        for start, end in reversed(spans):
            line = line[:start] + marker + line[end:]
        found.append(WORD_RUN_KIND)
    return line, found


def redact_transcript_line(line: bytes) -> tuple[bytes, list[str]]:
    """redact_line, with a guarantee: a line that was valid JSON stays valid JSON.

    The patterns work on raw bytes and aim to keep JSON intact. If one ever does not, the
    line is parsed, each string is redacted decoded, and the line is written again."""
    clean, kinds = redact_line(line)
    if not kinds:
        return line, kinds
    try:
        json.loads(clean)
        return clean, kinds
    except ValueError:
        pass
    try:
        parsed = json.loads(line)
    except ValueError:
        return clean, kinds  # never was JSON, so there is nothing to keep valid

    def walk(node: Any) -> Any:
        if isinstance(node, str):
            return redact_line(node.encode("utf-8", "surrogatepass"))[0].decode("utf-8", "surrogatepass")
        if isinstance(node, list):
            return [walk(item) for item in node]
        if isinstance(node, dict):
            return {key: walk(value) for key, value in node.items()}
        return node
    ending = line[len(line.rstrip(b"\r\n")):]
    return json.dumps(walk(parsed), ensure_ascii=False).encode("utf-8", "surrogatepass") + ending, kinds


def scrub_env(data: bytes) -> tuple[bytes, list[str]]:
    """Keep env settings, drop any line whose key or value looks like a secret."""
    kept: list[bytes] = []
    dropped: list[str] = []
    for number, raw in enumerate((decode_wide(data) or data).splitlines(keepends=True), 1):
        stripped = raw.strip()
        if not stripped or stripped == b"#":
            kept.append(raw)
            continue
        # Every line is scanned: a commented-out KEY=token is still a token.
        hit = bool(secret_kinds(raw, transcript=True))
        if stripped.startswith(b"#") or b"=" not in stripped:
            if hit:
                dropped.append(f"(comment or bare text on line {number})")
            else:
                kept.append(raw)
            continue
        key, _, value = stripped.partition(b"=")
        key_text = key.decode("utf-8", "replace").strip().removeprefix("export ").strip()
        if hit or (ENV_SECRET_KEY_RE.search(key_text) and value.strip()):
            # The key is recorded by name, so a token standing in its place stays out.
            dropped.append(f"(key on line {number})" if secret_kinds(key, transcript=True) else key_text)
            continue
        kept.append(raw)
    return b"".join(kept), dropped


def is_transcript(root: str, rel: str) -> bool:
    if root != "claude" or not rel.endswith(".jsonl"):
        return False
    return rel == "history.jsonl" or rel.startswith("projects/")


def skip_reason(root: str, rel: str) -> str | None:
    """Recovery key when a path is left out by rule, else None. rel uses forward slashes."""
    # Longest prefix wins, so connectors/google-token.json beats connectors.
    for prefix in sorted(SKIP_PREFIXES[root], key=len, reverse=True):
        if rel == prefix or rel.startswith(prefix + "/"):
            return SKIP_PREFIXES[root][prefix]
    name = PurePosixPath(rel).name
    if rel.split("/", 1)[0].startswith(".pre-restore-") or TRANSIENT_NAME_RE.match(name):
        return "transient"
    if CLAUDE_JSON_RE.match(name):
        return "claude-json"
    if SECRET_NAME_RE.match(name):
        return "secret-file"
    if TOKEN_NAME_RE.search(name) and not rel.startswith("skills/"):
        return "secret-file"
    return None


def is_link(entry: os.DirEntry) -> bool:
    """A symlink or a Windows junction. Never followed, so a skill link cannot pull
    the repo into the backup and a loop cannot hang it."""
    if entry.is_symlink():
        return True
    try:
        return bool(getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


def walk(root: Path, only: tuple[str, ...] | None = None) -> Iterable[tuple[str, os.DirEntry | None, str]]:
    """Yield (rel, entry, kind) for each file and link. kind is file, link or error.
    With only, top-level names outside it are not even opened."""
    stack = [(root, "")]
    while stack:
        folder, prefix = stack.pop()
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            yield prefix.rstrip("/") or ".", None, "error"
            continue
        for entry in entries:
            if only is not None and not prefix and entry.name.lower() not in only:
                continue
            rel = prefix + entry.name
            if is_link(entry):
                yield rel, entry, "link"
            elif entry.is_dir(follow_symlinks=False):
                stack.append((Path(entry.path), rel + "/"))
            elif entry.is_file(follow_symlinks=False):
                yield rel, entry, "file"


def member_info(arc: str, mtime: float) -> zipfile.ZipInfo:
    stamp = time.localtime(mtime)[:6]
    if stamp < ZIP_TIME_FLOOR:
        stamp = ZIP_TIME_FLOOR
    info = zipfile.ZipInfo(arc, date_time=stamp)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    return info


def env_setting(roots: dict[str, Path], key: str) -> str | None:
    """A setting from the environment, else from ~/.switchboard/env."""
    value = os.environ.get(key)
    if value is None:
        try:
            for line in (roots["switchboard"] / "env").read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.strip().startswith(f"{key}="):
                    value = line.split("=", 1)[1].strip()
        except OSError:
            pass
    return value


def transcripts_enabled(roots: dict[str, Path]) -> bool:
    """SWITCHBOARD_BACKUP_TRANSCRIPTS=off leaves transcripts out."""
    return (env_setting(roots, "SWITCHBOARD_BACKUP_TRANSCRIPTS") or "on").lower() not in ("off", "0", "no", "false")


# ---------------------------------------------------------------- archive

class LeftOut:
    """Collects left-out paths: credentials one by one, plain folders as one row."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self._folders: dict[tuple[str, str, str], dict[str, Any]] = {}

    def add(self, root: str, rel: str, recovery: str, size: int = 0, kinds: list[str] | None = None) -> None:
        if recovery in ("transient", "plugin-cache", "undo-history", "shell-snapshot", "transcripts-off"):
            top = "/".join(rel.split("/")[:2]) if rel.startswith("plugins/") else rel.split("/")[0]
            row = self._folders.setdefault((root, top, recovery), {
                "root": root, "path": top, "recovery": recovery, "files": 0, "bytes": 0})
            row["files"] += 1
            row["bytes"] += size
            return
        row = {"root": root, "path": rel, "recovery": recovery, "files": 1, "bytes": size}
        if kinds:
            row["kinds"] = sorted(set(kinds))
        self.rows.append(row)

    def all(self) -> list[dict[str, Any]]:
        return self.rows + list(self._folders.values())


def write_archive(root_name: str, source: Path, target: Path, left: LeftOut, include_transcripts: bool) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    links: list[dict[str, str]] = []
    redacted_files = redactions = 0
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
        if not source.is_dir():
            return {"source": str(source), "missing": True, "files": [], "links": [], "redacted_files": 0, "redactions": 0}
        for rel, entry, kind in walk(source, OWNER_PATHS if root_name == OWNER_ROOT else None):
            if kind == "error":
                if rel == ".":
                    raise BackupError(f"{source} cannot be read")
                left.add(root_name, rel, "unreadable")
                continue
            reason = skip_reason(root_name, rel)
            if kind == "link":
                if reason is None:
                    try:
                        links.append({"path": rel, "target": os.readlink(entry.path)})
                    except OSError:
                        left.add(root_name, rel, "unreadable")
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                left.add(root_name, rel, "unreadable")
                continue
            if reason:
                left.add(root_name, rel, reason, st.st_size)
                continue
            transcript = is_transcript(root_name, rel)
            if transcript and not include_transcripts:
                left.add(root_name, "transcripts", "transcripts-off", st.st_size)
                continue
            if not transcript and st.st_size > MAX_PLAIN_BYTES:
                left.add(root_name, rel, "too-large", st.st_size)
                continue
            try:
                row = copy_member(archive, root_name, rel, Path(entry.path), st, transcript, left)
            except OSError:
                left.add(root_name, rel, "unreadable", st.st_size)
                continue
            if row:
                files.append(row)
                if row.get("redactions"):
                    redacted_files += 1
                    redactions += row["redactions"]
    return {"source": str(source), "files": files, "links": links,
            "redacted_files": redacted_files, "redactions": redactions}


def copy_member(archive: zipfile.ZipFile, root_name: str, rel: str, path: Path, st: os.stat_result,
                transcript: bool, left: LeftOut) -> dict[str, Any] | None:
    digest = hashlib.sha256()
    size = 0
    count = 0
    if transcript:
        # Line by line: a transcript can run to tens of MB, and memory can be short.
        with path.open("rb") as src, archive.open(member_info(rel, st.st_mtime), "w", force_zip64=True) as out:
            for line in src:
                clean, kinds = redact_transcript_line(line)
                count += len(kinds)
                digest.update(clean)
                size += len(clean)
                out.write(clean)
    else:
        data = path.read_bytes()
        if root_name == "switchboard" and ENV_NAME_RE.match(PurePosixPath(rel).name):
            data, dropped = scrub_env(data)
            for key in dropped:
                left.rows.append({"root": root_name, "path": f"{rel} line {key}", "recovery": "env-secret",
                                  "files": 0, "bytes": 0})
        else:
            kinds = secret_kinds(data)
            # A skill's code and docs trip the shape-only patterns. Its JSON files do not get
            # that pass, so a token.json with a real refresh_token stays out.
            if rel.startswith(("skills/", "plugins/")) and not rel.lower().endswith(".json"):
                kinds = [k for k in kinds if k not in GENERIC_KINDS]
            # Everything under machines/ is an env file, whatever its name: a secret-looking
            # key leaves it out whole. A restore replaces the file, so a scrubbed copy
            # would lose the line.
            if root_name == OWNER_ROOT and rel.lower().startswith("machines/"):
                kinds += [f"env key {key}" for key in scrub_env(data)[1]]
            # A session's saved tool output is chat text too, and a text file can't be redacted by line.
            if root_name == "claude" and rel.startswith("projects/") and word_run_spans(decode_wide(data) or data):
                kinds.append(WORD_RUN_KIND)
            if kinds:
                left.add(root_name, rel, "secret-content", st.st_size, kinds)
                return None
        digest.update(data)
        size = len(data)
        archive.writestr(member_info(rel, st.st_mtime), data)
    row: dict[str, Any] = {"p": rel, "s": size, "h": digest.hexdigest(), "m": st.st_mtime}
    if count:
        row["redactions"] = count
    return row


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------- git bundle

def git_exe() -> str | None:
    found = shutil.which("git")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432")):
        if base and (Path(base) / "Git/cmd/git.exe").is_file():
            return str(Path(base) / "Git/cmd/git.exe")
    return None


# Children get their own hidden console on Windows. Task Scheduler stops a task by killing
# its root (conhost --headless) once the wall-clock limit passes, which counts time asleep.
# A run that starts in a brief Modern Standby wake can freeze for hours; at wake the limit
# has passed, conhost dies, Python lives on, and every git it starts inherits the dead
# console and fails with 0xC0000142 (STATUS_DLL_INIT_FAILED).
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SCAN_RETRY_WAIT = 20  # seconds before the one retry of the history scan
SLEPT_WARN_MINUTES = 60  # a run this long was probably frozen by sleep
SCAN_TIMEOUT_SECONDS = 30 * 60  # a hung git log is killed, so the retry runs and the lock is freed


def run_git(args: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    exe = git_exe()
    if not exe:
        raise BackupError("git not found")
    return subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                          encoding="utf-8", errors="replace", creationflags=NO_WINDOW)


# Reviewed false alarms in history, as (commit, path, kind). A matching shape anywhere else still
# withholds the bundle. Add an entry only after reviewing the commit.
HISTORY_FALSE_ALARMS: set[tuple[str, str, str]] = set()


def scan_history(repo: Path, attempts: int = 2, wait: float | None = None) -> list[dict[str, str]]:
    """Token shapes added anywhere in history. A git log that fails to run is tried once
    more after a short wait: a process that cannot start right after wake, or under memory
    pressure, often starts a moment later."""
    wait = SCAN_RETRY_WAIT if wait is None else wait
    for attempt in range(1, attempts + 1):
        try:
            return _scan_history_once(repo)
        except (BackupError, OSError) as exc:
            if attempt == attempts or str(exc) == "git not found":
                if attempt > 1:
                    raise BackupError(f"{exc} (after {attempt} tries)") from exc
                raise
            time.sleep(wait)
    raise BackupError("history scan did not run")  # unreachable: attempts >= 1


def _scan_history_once(repo: Path) -> list[dict[str, str]]:
    """Token shapes added anywhere in history, stashes included. One streaming git log.

    Only the high-confidence shapes: a bundle cannot be redacted, so a hit withholds
    it, and a fixture that merely looks like an assignment must not do that."""
    exe = git_exe()
    if not exe:
        raise BackupError("git not found")
    strong = [(n, p) for n, p in SECRET_PATTERNS if n not in GENERIC_KINDS]
    with subprocess.Popen([exe, "-C", str(repo), "log", "--all", "-p", "--diff-merges=first-parent", "--no-color",
                           "--no-ext-diff", "--format=commit %H"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                          creationflags=NO_WINDOW) as proc:
        fired = threading.Event()

        def stop() -> None:
            fired.set()
            proc.kill()

        watchdog = threading.Timer(SCAN_TIMEOUT_SECONDS, stop)
        watchdog.daemon = True
        watchdog.start()
        try:
            hits = list(_scan_lines(proc.stdout, strong))
        finally:
            watchdog.cancel()
    if fired.is_set():
        raise BackupError(f"git log was stopped after {SCAN_TIMEOUT_SECONDS // 60} minutes")
    if proc.returncode:
        raise BackupError(f"git log failed with exit code {proc.returncode}")
    return hits


def _scan_lines(stream: Iterable[bytes], strong: list[tuple[str, re.Pattern[bytes]]]) -> Iterable[dict[str, str]]:
    commit = path = ""
    found = 0
    for line in stream:
        if line.startswith(b"commit "):
            commit = line[7:47].decode("ascii", "replace")
        elif line.startswith(b"+++ b/"):
            path = line[6:].strip().decode("utf-8", "replace")
        elif line.startswith(b"+"):
            for name, pat in strong:
                needles = NEEDLES.get(name)
                if needles and not any(n in line for n in needles):
                    continue
                if pat.search(line) and found < 50 and (commit, path, name) not in HISTORY_FALSE_ALARMS:
                    found += 1
                    yield {"kind": name, "commit": commit, "path": path}


def write_bundle(repo: Path, target: Path, allow_history: bool = False) -> dict[str, Any]:
    """git bundle of all refs, verified. .git is not synced, so this is the only offsite history."""
    if not (repo / ".git").exists():
        return {"skipped": f"{repo} has no .git"}
    if not git_exe():
        return {"error": "git not found"}
    try:
        hits = scan_history(repo)
    except (BackupError, OSError) as exc:
        return {"error": f"history scan failed: {exc}"}
    if hits and not allow_history:
        first = hits[0]
        return {"error": f"git history holds a token shape, so the bundle was withheld: {first['kind']} in {first['path']} "
                         f"at commit {first['commit'][:10]} ({len(hits)} hit(s)). Remove it from history, or set "
                         "SWITCHBOARD_BACKUP_ALLOW_HISTORY=on if it is a false alarm", "history_hits": hits}
    made = run_git(["-C", str(repo), "bundle", "create", "--quiet", str(target), "--all"])
    if made.returncode or not target.exists():
        return {"error": f"git bundle create failed: {(made.stderr or made.stdout).strip()[:300]}"}
    checked = run_git(["-C", str(repo), "bundle", "verify", "--quiet", str(target)])
    if checked.returncode:
        return {"error": f"git bundle verify failed: {(checked.stderr or checked.stdout).strip()[:300]}"}
    heads = run_git(["bundle", "list-heads", str(target)]).stdout.splitlines()
    head = next((line.split()[0] for line in heads if line.endswith(" HEAD")), "")
    return {"file": BUNDLE_NAME, "bytes": target.stat().st_size, "sha256": sha256_file(target),
            "refs": len(heads), "head": head, "verified": True, "history_hits": hits}


# ---------------------------------------------------------------- run

def outside_rows(home: Path | None) -> list[dict[str, Any]]:
    """Credentials outside the two folders. Named here so the list is complete; never read."""
    base = home if home is not None else Path.home()
    rows = [(".claude.json", "claude-json"), (".figma-token", "figma-token"),
            (".config/amp/secrets.env", "amp-secrets"), (".config/gcal-skill/credentials.json", "gcal-credentials"),
            (".config/gdrive-skill/credentials.json", "gdrive-credentials")]
    return [{"root": "home", "path": rel, "recovery": key, "files": 1, "bytes": 0}
            for rel, key in rows if (base / rel).exists()]


def left_out_text(manifest: dict[str, Any]) -> str:
    lines = [f"Left out of the backup taken {manifest['finished_at']} on {manifest['host']}.",
             "No secret value appears in this file or anywhere in this backup folder, except that the token scan",
             "is pattern-based: a password typed in plain words in a transcript would not be caught.", ""]
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in manifest["left_out"]:
        groups.setdefault(row["recovery"], []).append(row)
    order = [k for k in RECOVERY if k in groups]
    for key in order:
        lines.append(f"How to get it back: {RECOVERY[key]}")
        for row in groups[key]:
            note = f"{row['files']} files, {fmt_bytes(row['bytes'])}" if row.get("files", 0) > 1 else fmt_bytes(row.get("bytes", 0))
            kinds = f" (matched {', '.join(row['kinds'])})" if row.get("kinds") else ""
            lines.append(f"  - {row['root']}: {row['path']}  [{note}]{kinds}")
        lines.append("")
    redacted = [f"{name}: {info['redacted_files']} files, {info['redactions']} tokens"
                for name, info in manifest["roots"].items() if info.get("redactions")]
    if redacted:
        lines += ["Transcripts kept with tokens replaced by [REDACTED:<kind>]: " + "; ".join(redacted), ""]
    lines.append("What a restore cannot bring back:")
    lines += [f"  - {item}" for item in CANNOT_RESTORE]
    return "\n".join(lines) + "\n"


def select_keep(names: Iterable[str], daily: int = DAILY_KEEP, weekly: int = WEEKLY_KEEP) -> set[str]:
    """Newest `daily` dates, then the newest date of each of the next `weekly` ISO weeks."""
    dates = sorted({n for n in names if DATE_RE.match(n)}, reverse=True)
    keep = set(dates[:daily])
    weeks: dict[tuple[int, int], str] = {}
    for name in dates[daily:]:
        try:
            year, week, _ = date_cls.fromisoformat(name).isocalendar()
        except ValueError:
            keep.add(name)  # odd name: leave it alone
            continue
        if (year, week) not in weeks and len(weeks) < weekly:
            weeks[(year, week)] = name
    return keep | set(weeks.values())


def prune(host_dir: Path, daily: int = DAILY_KEEP, weekly: int = WEEKLY_KEEP) -> list[str]:
    """Delete dated backups outside the keep set. Only dated folders in this one host folder."""
    names = [p.name for p in host_dir.iterdir() if p.is_dir() and DATE_RE.match(p.name)]
    keep = select_keep(names, daily, weekly)
    removed = []
    for name in sorted(set(names) - keep):
        # Renamed first, so a delete that a sync client interrupts cannot leave a dated
        # folder that reads as a backup. clear_stale_staging finishes it on a later run.
        # .pruned-, never .replaced-: recover_replaced puts a stranded .replaced- copy back.
        doomed = host_dir / f".pruned-{name}-{os.getpid()}"
        rename_retry(host_dir / name, doomed)
        removed.append(name)
        remove_tree(doomed)
    return removed


REPLACED_RE = re.compile(r"^\.replaced-(\d{4}-\d{2}-\d{2})-\d+$")


def stranded(path: Path) -> bool:
    """A .replaced-<date>-<pid> copy that is good while <date> is missing or broken: a same-day rerun
    moved it aside and could not put it back. It may be the only copy of that day, so it is never swept."""
    match = REPLACED_RE.match(path.name)
    if not match or verify_dir(path, quick=True):
        return False
    dated = path.parent / match.group(1)
    return not dated.is_dir() or bool(verify_dir(dated, quick=True))


def recover_replaced(host_dir: Path) -> list[str]:
    """Put each stranded copy back under its date, moving a broken dated folder aside first.
    Runs under the lock, so no live run owns these folders. A copy that cannot go back stays."""
    restored = []
    for path in sorted(host_dir.glob(".replaced-*")):
        if not path.is_dir() or not stranded(path):
            continue
        dated = host_dir / REPLACED_RE.match(path.name).group(1)   # type: ignore[union-attr]
        if dated.exists():
            rename_retry(dated, host_dir / f".pruned-{dated.name}-{os.getpid()}")
        rename_retry(path, dated)
        restored.append(dated.name)
    return restored


def clear_stale_staging(host_dir: Path, older_than_hours: float = 24) -> None:
    cutoff = time.time() - older_than_hours * 3600
    for path in host_dir.glob(".*-*"):
        if (path.is_dir() and path.name.startswith((".staging-", ".replaced-", ".pruned-"))
                and path.stat().st_mtime < cutoff and not stranded(path)):
            remove_tree(path)


def pid_alive(pid: int) -> bool:
    """True when a process with this id is running. Never signals it: on Windows
    os.kill(pid, 0) sends CTRL_C_EVENT, so ask the kernel for its exit code instead."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def lock_is_live(host_dir: Path, now: float | None = None) -> bool:
    """A run holds the lock now: the file is younger than LOCK_STALE_HOURS and the pid
    it names still runs. The task's 2-hour limit kills a run before its finally block,
    so a lock can outlive its run; the pid tells, and the age covers an older lock with none."""
    lock = host_dir / ".run.lock"
    try:
        age = (time.time() if now is None else now) - lock.stat().st_mtime
        text = lock.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return False
    if age > LOCK_STALE_HOURS * 3600:
        return False
    pid = text.split()[0] if text else ""
    return pid_alive(int(pid)) if pid.isdigit() else True


def take_lock(host_dir: Path) -> Path:
    lock = host_dir / ".run.lock"
    if lock.exists() and not lock_is_live(host_dir):
        lock.unlink(missing_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise BackupError(f"another backup is running ({lock})") from exc
    try:
        os.write(fd, f"{os.getpid()} {iso(now_utc())}\n".encode())
    finally:
        os.close(fd)
    return lock


def newest_manifest(host_dir: Path) -> dict[str, Any] | None:
    for name in sorted((p.name for p in host_dir.iterdir() if p.is_dir() and DATE_RE.match(p.name)), reverse=True):
        try:
            return read_manifest(host_dir / name)
        except (OSError, ValueError):
            continue
    return None


def check_not_collapsed(root_info: dict[str, Any], previous: dict[str, Any] | None) -> None:
    """Refuse a copy that looks like a wrong folder or a wiped home. The earlier copies
    are the only way back from either, and a published empty copy would count toward
    retention and pass every later check."""
    # The owner files live in the repo, so they say nothing about a wiped home.
    total = sum(info["files"] for name, info in root_info.items() if name != OWNER_ROOT)
    if total == 0:
        raise BackupError("no files found in ~/.claude or ~/.switchboard, so nothing was published (check CLAUDE_CONFIG_DIR "
                          "and SWITCHBOARD_STATE_HOME)")
    if not previous:
        return
    for name, info in root_info.items():
        before = previous.get("roots", {}).get(name, {}).get("files", 0)
        if before and info.get("missing"):
            raise BackupError(f"{info['source']} is missing, and the last copy had {before} files from it; nothing was "
                              "published. Use run --allow-shrink if this is intended")
        if before >= 20 and info["files"] < before * SHRINK_LIMIT:
            raise BackupError(f"{name} fell from {before} files to {info['files']}, so nothing was published. Use "
                              "run --allow-shrink if this is intended")


def slept_note(started: datetime, finished: datetime) -> str | None:
    """A run this long was probably frozen by sleep (Modern Standby), which explains its age and any odd failure."""
    minutes = (finished - started).total_seconds() / 60
    if minutes < SLEPT_WARN_MINUTES:
        return None
    return (f"the run took {int(minutes // 60)}h {int(minutes % 60)}m of wall time, so the machine probably slept during it; "
            "a normal run takes a few minutes")


def not_due_reason(repo: Path, host: str, day: str) -> str | None:
    """Why a scheduled run (run --if-due) has nothing to do, or None when it is due.

    The task fires at 02:30 and again after each sign-in, because Task Scheduler never
    catches up a start it skipped while nobody was signed in (a Windows Update restart
    overnight). So one full copy per calendar day: a partial copy, a broken
    one, or none at all means the run is due."""
    host_dir = backups_root(repo) / host
    if lock_is_live(host_dir):
        return "another backup is running"
    folder = host_dir / day
    if not folder.is_dir():
        return None
    try:
        manifest = read_manifest(folder)
    except (OSError, ValueError):
        return None
    if manifest.get("partial") or (manifest.get("git_bundle") or {}).get("error"):
        return None
    if verify_dir(folder, quick=True):
        return None  # a copy that fails its check (an archive gone or cut short) is no copy
    return f"today's copy ({day}) already exists"


def run_backup(repo: Path, home: Path | None = None, day: str | None = None, host: str | None = None,
               fail_after_archives: bool = False, allow_shrink: bool = False,
               staging_dir: Path | None = None) -> dict[str, Any]:
    """`staging_dir` is the folder the .staging copy is built in; by default staging_parent picks
    it. A run with an explicit home (a test or scratch run) never builds in the real local folder."""
    started = now_utc()
    host = host or host_name()
    day = day or datetime.now().strftime("%Y-%m-%d")
    roots = home_roots(home, repo=repo)
    host_dir = backups_root(repo) / host
    host_dir.mkdir(parents=True, exist_ok=True)
    if staging_dir is None:
        staging_dir = host_dir if home is not None else staging_parent(
            host_dir, host, env_setting(roots, STAGING_ENV))
    lock = take_lock(host_dir)
    staging = staging_dir / f".staging-{day}-{os.getpid()}"
    warnings: list[str] = []
    try:
        try:
            for name in recover_replaced(host_dir):
                warnings.append(f"the {name} copy a failed rerun left aside was put back")
        except OSError as exc:
            warnings.append(f"a copy left aside by a failed rerun could not be put back yet: {exc}")
        for folder in dict.fromkeys((host_dir, staging_dir)):
            try:
                clear_stale_staging(folder)
            except OSError as exc:
                warnings.append(f"stale staging not cleared: {exc}")
        previous = newest_manifest(host_dir)
        staging_dir.mkdir(parents=True, exist_ok=True)
        staging.mkdir()
        left = LeftOut()
        include_transcripts = transcripts_enabled(roots)
        # A test run passes its own home and never reads the real Credential Manager.
        set_known_secrets(known_secret_values(roots["switchboard"] / "secrets",
                                              credential_manager_values() if home is None else ()))
        root_info: dict[str, Any] = {}
        all_files: dict[str, list[dict[str, Any]]] = {}
        for name in ROOT_NAMES:
            archive = staging / f"{name}.zip"
            info = write_archive(name, roots[name], archive, left, include_transcripts)
            all_files[name] = info.pop("files")
            root_info[name] = {**info, "archive": archive.name, "archive_bytes": archive.stat().st_size,
                               "archive_sha256": sha256_file(archive), "files": len(all_files[name]),
                               "bytes": sum(f["s"] for f in all_files[name])}
        warnings += [f"owner file left out: {row['path']} ({row['recovery']}, see LEFT-OUT.txt)"
                     for row in left.rows if row["root"] == OWNER_ROOT]
        current = {row["p"] for row in all_files[OWNER_ROOT]}
        left_paths = {row["path"] for row in left.rows if row["root"] == OWNER_ROOT}
        warnings += [f"owner file gone since the last backup: {row['p']}"
                     for row in ((previous or {}).get("files") or {}).get(OWNER_ROOT, [])
                     if row["p"] not in current and row["p"] not in left_paths]
        if not allow_shrink:
            check_not_collapsed(root_info, previous)
        if fail_after_archives:
            raise BackupError("test failure after archives")
        archives_done = now_utc()
        allow_history = (env_setting(roots, "SWITCHBOARD_BACKUP_ALLOW_HISTORY") or "off").lower() in ("on", "1", "yes", "true")
        bundle = write_bundle(repo, staging / BUNDLE_NAME, allow_history=allow_history)
        if bundle.get("skipped") and previous and (previous.get("git_bundle") or {}).get("file"):
            bundle = {"error": f"the last copy had a git bundle, and now {bundle['skipped']}"}
        if bundle.get("error") and (host_dir / day).exists():
            # A same-day rerun must not trade a good bundle for none.
            raise BackupError(f"{bundle['error']}; the earlier copy from {day} stays")
        manifest = {
            "schema": SCHEMA, "host": host, "platform": os_name(), "date": day, "started_at": iso(started),
            "archives_done_at": iso(archives_done), "finished_at": iso(now_utc()), "switchboard_root": str(repo),
            "transcripts": include_transcripts, "partial": bool(bundle.get("error")),
            "roots": root_info, "files": all_files, "git_bundle": bundle,
            "left_out": left.all() + outside_rows(home),
            "totals": {"files": sum(len(v) for v in all_files.values()),
                       "bytes": sum(i["bytes"] for i in root_info.values()),
                       "archive_bytes": sum(i["archive_bytes"] for i in root_info.values()) + int(bundle.get("bytes", 0))},
            "retention": {"daily": DAILY_KEEP, "weekly": WEEKLY_KEEP},
        }
        atomic_write(staging / "manifest.json", json.dumps(manifest, indent=1) + "\n")
        atomic_write(staging / "LEFT-OUT.txt", left_out_text(manifest))
        problems = verify_dir(staging)
        if problems:
            raise BackupError("verification failed: " + "; ".join(problems[:5]))
        final = host_dir / day
        replaced, reuse = None, False
        if final.exists():
            replaced = host_dir / f".replaced-{day}-{os.getpid()}"
            try:
                rename_retry(final, replaced)
            except OSError:
                if not verify_dir(final, quick=True):
                    raise   # a good copy that cannot be moved aside stays, and this run fails
                # An incomplete copy (a file-by-file move cut short) holds nothing worth keeping.
                replaced, reuse = None, True
        try:
            how = publish(staging, final, reuse)
            if how != "folder":
                problems = verify_dir(final, quick=how == "files")
                if problems:
                    # Renamed with the busy wait, so the folder reads as incomplete, never as good.
                    rename_retry(final / MANIFEST_NAME, final / f".{MANIFEST_NAME}.failed")
                    raise BackupError("verification after the move failed: " + "; ".join(problems[:5]))
                warnings.append(f"the copy moved into {day} file by file ({how}), because the folder rename was refused")
        except (OSError, BackupError) as exc:
            if replaced:
                try:
                    if final.exists():
                        remove_tree(final)   # a file-by-file move cut short
                    rename_retry(replaced, final)  # the earlier backup goes back
                except OSError as back:
                    raise BackupError(f"{exc}; the earlier {day} copy could not be put back ({back}), so it stays in "
                                      f"{replaced.name} and the next run restores it") from exc
            raise
        # The copy is published. Nothing below can undo that, so a sync client holding a
        # file is a warning, and the next run clears it. A failed bundle prunes nothing:
        # nights with no history must not push out copies that have it.
        removed: list[str] = []
        try:
            if replaced:
                remove_tree(replaced)
            if not bundle.get("error"):
                removed = prune(host_dir)
        except OSError as exc:
            warnings.append(f"cleanup incomplete: {exc}")
        note = slept_note(started, now_utc())
        if note:
            warnings.append(note)
        result = {"status": "failed" if bundle.get("error") else "ok", "path": str(final), "date": day, "host": host,
                  "totals": manifest["totals"], "pruned": removed, "git_bundle": bundle, "warnings": warnings,
                  "left_out_rows": len(manifest["left_out"]), "roots": {
                      n: {"files": i["files"], "bytes": i["bytes"], "archive_bytes": i["archive_bytes"],
                          "redacted_files": i["redacted_files"], "redactions": i["redactions"]}
                      for n, i in root_info.items()}}
        if bundle.get("error"):
            # Say what did go out, so a folder dated today is not read as a full copy.
            result["partial"] = True
            result["error"] = (f"{bundle['error']}; the home folders were still published to {day} as a partial copy "
                               "with no repo.bundle, and nothing was pruned")
        return result
    finally:
        set_known_secrets(())
        try:
            if staging.exists():
                remove_tree(staging)
        except OSError:
            pass  # clear_stale_staging removes it on a later run
        try:
            lock.unlink(missing_ok=True)
        except OSError:
            pass  # a lock over 6 hours old counts as stale


# ---------------------------------------------------------------- verify and find

def read_manifest(backup: Path) -> dict[str, Any]:
    return json.loads((backup / "manifest.json").read_text(encoding="utf-8"))


def verify_dir(backup: Path, quick: bool = False, git_check: bool = False) -> list[str]:
    """Problems with a backup folder; empty means good. quick checks shape and sizes only."""
    try:
        manifest = read_manifest(backup)
    except (OSError, ValueError) as exc:
        return [f"manifest unreadable: {exc}"]
    problems: list[str] = []
    for name, info in manifest.get("roots", {}).items():
        archive = backup / info.get("archive", f"{name}.zip")
        if not archive.is_file():
            problems.append(f"{archive.name} missing")
            continue
        if archive.stat().st_size != info.get("archive_bytes"):
            problems.append(f"{archive.name} size differs from the manifest")
            continue
        if quick:
            continue
        if sha256_file(archive) != info.get("archive_sha256"):
            problems.append(f"{archive.name} hash differs from the manifest")
            continue
        try:
            with zipfile.ZipFile(archive) as handle:
                names = set(handle.namelist())
                for row in manifest.get("files", {}).get(name, []):
                    if row["p"] not in names:
                        problems.append(f"{name}:{row['p']} missing from the archive")
                        continue
                    digest = hashlib.sha256()
                    with handle.open(row["p"]) as member:
                        for chunk in iter(lambda: member.read(1024 * 1024), b""):
                            digest.update(chunk)
                    if digest.hexdigest() != row["h"]:
                        problems.append(f"{name}:{row['p']} hash differs from the manifest")
        except (OSError, zipfile.BadZipFile) as exc:
            problems.append(f"{archive.name} unreadable: {exc}")
    bundle = manifest.get("git_bundle") or {}
    if bundle.get("file"):
        path = backup / bundle["file"]
        if not path.is_file() or path.stat().st_size != bundle.get("bytes"):
            problems.append(f"{bundle['file']} missing or wrong size")
        elif not quick and sha256_file(path) != bundle.get("sha256"):
            problems.append(f"{bundle['file']} hash differs from the manifest")
        elif git_check and git_exe():
            heads = run_git(["bundle", "list-heads", str(path)])
            if heads.returncode:
                problems.append(f"{bundle['file']} does not read as a git bundle")
    return problems


def list_backups(root: Path) -> list[dict[str, Any]]:
    """Every published backup under one local/backups folder, newest first."""
    found: list[dict[str, Any]] = []
    if not root.is_dir():
        return found
    for host_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        for folder in sorted(p for p in host_dir.iterdir() if p.is_dir() and DATE_RE.match(p.name)):
            try:
                manifest = read_manifest(folder)
            except (OSError, ValueError):
                found.append({"path": folder, "host": host_dir.name, "date": folder.name, "finished_at": None,
                              "platform": "", "files": 0, "bytes": 0, "archive_bytes": 0, "broken": True})
                continue
            totals = manifest.get("totals", {})
            found.append({"path": folder, "host": manifest.get("host", host_dir.name), "date": folder.name,
                          "finished_at": manifest.get("finished_at"), "platform": manifest.get("platform", ""),
                          "files": totals.get("files", 0), "bytes": totals.get("bytes", 0),
                          "archive_bytes": totals.get("archive_bytes", 0), "broken": False,
                          "partial": bool(manifest.get("partial") or (manifest.get("git_bundle") or {}).get("error"))})
    return sorted(found, key=lambda r: (r["finished_at"] or "", r["date"]), reverse=True)


def rank(rows: list[dict[str, Any]], host: str | None = None, os_label: str | None = None) -> list[dict[str, Any]]:
    """This host first, then this OS, then the rest; newest first inside each group."""
    host = host or host_name()
    os_label = os_label or os_name()
    usable = [r for r in rows if not r.get("broken")]
    return ([r for r in usable if r["host"] == host]
            + [r for r in usable if r["host"] != host and r["platform"] == os_label]
            + [r for r in usable if r["host"] != host and r["platform"] != os_label])


def resolve_backup(ref: str | None, repo: Path, host: str | None = None) -> Path:
    """latest (or None), a date, or a path. Raises BackupError with a plain message."""
    if ref and ref != "latest":
        as_path = Path(ref)
        if as_path.is_dir():
            return as_path
    rows = list_backups(backups_root(repo))
    if host:
        rows = [r for r in rows if r["host"] == host]
    if ref and ref != "latest":
        rows = [r for r in rows if r["date"] == ref]
    ranked = rank(rows)
    if not ranked:
        raise BackupError(f"no backup found under {backups_root(repo)}" + (f" for {ref}" if ref else ""))
    return Path(ranked[0]["path"])


# ---------------------------------------------------------------- restore

# Files full of this machine's paths: skipped when the backup came from another OS.
OTHER_OS_SKIP = {"claude": ("settings.json", "CLAUDE.md", "plugins/installed_plugins.json",
                            "plugins/known_marketplaces.json"),
                 "switchboard": ("env",)}


def safe_target(base: Path, rel: str) -> Path:
    parts = PurePosixPath(rel).parts
    # A colon is a normal filename character on a Mac and a drive or stream on Windows.
    bad_colon = os.name == "nt" and ":" in rel
    if (not parts or bad_colon or rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", rel)
            or any(p in ("..", "") or "\\" in p for p in parts)):
        raise BackupError(f"unsafe path in manifest: {rel!r}")
    return base.joinpath(*parts)


def path_is_link(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return os.path.islink(path) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def link_in_the_way(base: Path, target: Path, cache: dict[Path, bool]) -> bool:
    """True when a folder between the root and the target is a link or junction. Writing
    through one would land outside the root, for example in the repo a skill links to."""
    for parent in target.relative_to(base).parents:
        folder = base / parent
        if folder == base:
            continue
        if folder not in cache:
            cache[folder] = path_is_link(folder)
        if cache[folder]:
            return True
    return path_is_link(target)


def merge_env(local: bytes, restored: bytes) -> bytes:
    """Restored values win, and every key only the local file has stays. The backup's env
    file had its secret lines removed, so replacing the file would lose them."""
    def key_of(line: bytes) -> bytes | None:
        text = line.strip()
        return None if not text or text.startswith(b"#") or b"=" not in text else text.split(b"=", 1)[0].strip()
    restored_keys = {key_of(line) for line in restored.splitlines()} - {None}
    extra = [line for line in local.splitlines() if key_of(line) and key_of(line) not in restored_keys]
    body = restored if restored.endswith(b"\n") or not restored else restored + b"\n"
    return body + b"".join(line + b"\n" for line in extra)


def restore_plan(backup: Path, roots: dict[str, Path], allow_other_os: bool = True) -> dict[str, Any]:
    """What a restore would do. Same file: nothing. Local newer or same age: kept."""
    manifest = read_manifest(backup)
    other_os = manifest.get("platform") != os_name()
    out: dict[str, list[dict[str, Any]]] = {"new": [], "replace_older": [], "keep_newer": [], "same": [], "skip_other_os": [],
                                            "skip_unsafe": [], "skip_link": []}
    cache: dict[Path, bool] = {}
    no_target: list[str] = []
    for name, rows in manifest.get("files", {}).items():
        if name not in roots:
            if rows:
                no_target.append(name)
            continue
        for row in rows:
            try:
                target = safe_target(roots[name], row["p"])
            except BackupError:
                out["skip_unsafe"].append({"root": name, "path": row["p"], "row": row})
                continue
            item = {"root": name, "path": row["p"], "target": target, "row": row}
            if other_os and row["p"] in OTHER_OS_SKIP.get(name, ()):
                out["skip_other_os"].append(item)
                continue
            if link_in_the_way(roots[name], target, cache):
                out["skip_link"].append(item)
                continue
            try:
                st = target.stat()
            except OSError:
                out["new"].append(item)
                continue
            if st.st_size == row["s"] and sha256_file(target) == row["h"]:
                out["same"].append(item)
            elif st.st_mtime >= row["m"] - MTIME_SLOP:
                out["keep_newer"].append(item)
            else:
                out["replace_older"].append(item)
    return {"backup": str(backup), "manifest": manifest, "other_os": other_os, "no_target": no_target, **out}


def plan_counts(plan: dict[str, Any]) -> dict[str, int]:
    return {k: len(plan[k]) for k in ("new", "replace_older", "keep_newer", "same", "skip_other_os", "skip_unsafe", "skip_link")}


def plan_skips(plan: dict[str, Any]) -> list[str]:
    """Plain lines for everything a restore will not write, beyond the newer-file rule."""
    lines = [f"{i['root']}:{i['path']} not restored: a link or junction is in the way" for i in plan["skip_link"]]
    lines += [f"{i['root']}:{i['path']} not restored: the name is not valid on this machine" for i in plan["skip_unsafe"]]
    lines += [f"{name} files not restored: no switchboard folder was named" for name in plan["no_target"]]
    for name, info in plan["manifest"].get("roots", {}).items():
        lines += [f"{name}:{l['path']} was a link to {l['target']} and is not recreated" for l in info.get("links", [])]
    return lines


def apply_restore(plan: dict[str, Any], roots: dict[str, Path]) -> dict[str, Any]:
    backup = Path(plan["backup"])
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    problems: list[str] = []
    restored = safety = 0
    archives: dict[str, zipfile.ZipFile] = {}
    try:
        for item in plan["new"] + plan["replace_older"]:
            name, row, target = item["root"], item["row"], item["target"]
            handle = archives.get(name)
            if handle is None:
                handle = archives[name] = zipfile.ZipFile(backup / plan["manifest"]["roots"][name]["archive"])
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.restore-{os.getpid()}")
            digest = hashlib.sha256()
            try:
                with handle.open(row["p"]) as src, tmp.open("wb") as dst:
                    for chunk in iter(lambda: src.read(1024 * 1024), b""):
                        digest.update(chunk)
                        dst.write(chunk)
                if digest.hexdigest() != row["h"]:
                    problems.append(f"{name}:{row['p']} failed its hash check; left alone")
                    continue
                merged = False
                if target.exists():
                    # Checked again right before the write: a file edited since the plan stays.
                    if target.stat().st_mtime >= row["m"] - MTIME_SLOP:
                        continue
                    copy = roots[name] / f".pre-restore-{stamp}" / PurePosixPath(row["p"])
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, copy)
                    safety += 1
                    if name == "switchboard" and row["p"] == "env":
                        tmp.write_bytes(merge_env(target.read_bytes(), tmp.read_bytes()))
                        merged = True
                os.replace(tmp, target)
                if not merged:
                    os.utime(target, (row["m"], row["m"]))
                restored += 1
            except (OSError, KeyError, zipfile.BadZipFile) as exc:
                problems.append(f"{name}:{row['p']}: {exc}")
            finally:
                tmp.unlink(missing_ok=True)
    finally:
        for handle in archives.values():
            handle.close()
    return {"restored": restored, "safety_copies": safety, "safety_folder": f".pre-restore-{stamp}" if safety else None,
            "problems": problems}


def restore_git(bundle: Path, into: Path) -> dict[str, Any]:
    """Put a bundle's refs into a folder with no .git, keeping its files untouched.

    A Dropbox copy of the repo arrives with every file and no .git, so this brings
    history back without a checkout: init, fetch all refs, point the index at HEAD."""
    if (into / ".git").exists():
        raise BackupError(f"{into} already has .git; restore into an empty folder instead: git clone {bundle} <folder>")
    into.mkdir(parents=True, exist_ok=True)
    for args in (["-C", str(into), "init", "-q", "-b", "main"],
                 ["-C", str(into), "config", "core.autocrlf", "false"],
                 ["-C", str(into), "fetch", "-q", "--update-head-ok", str(bundle), "+refs/*:refs/*"],
                 ["-C", str(into), "reset", "-q"]):
        done = run_git(args)
        if done.returncode:
            raise BackupError(f"git {' '.join(args[2:4])} failed: {(done.stderr or done.stdout).strip()[:300]}")
    return {"into": str(into), "bundle": str(bundle)}


# ---------------------------------------------------------------- reinstall

def dropbox_roots(home: Path, env: dict[str, str]) -> list[Path]:
    roots: list[Path] = []
    for folder in (env.get("APPDATA"), env.get("LOCALAPPDATA"), str(home / ".dropbox"), str(home / "AppData/Roaming/Dropbox"),
                   str(home / "AppData/Local/Dropbox")):
        if not folder:
            continue
        info = Path(folder) / ("info.json" if Path(folder).name.lower() in (".dropbox", "dropbox") else "Dropbox/info.json")
        try:
            data = json.loads(info.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        roots += [Path(acct["path"]) for acct in data.values() if isinstance(acct, dict) and acct.get("path")]
    roots += [home / "Dropbox", home / "Library" / "CloudStorage" / "Dropbox"]
    return list(dict.fromkeys(roots))


def search_folders(destination: Path | None, home: Path | None = None, env: dict[str, str] | None = None) -> list[Path]:
    """Where a reinstall looks: the destination, the recorded install, then Dropbox."""
    env = os.environ if env is None else env
    base = home if home is not None else Path.home()
    folders: list[Path] = []
    if destination is not None:
        folders.append(backups_root(destination))
    if env.get("SWITCHBOARD_ROOT"):
        folders.append(backups_root(Path(env["SWITCHBOARD_ROOT"])))
    env_file = Path(env.get("SWITCHBOARD_STATE_HOME") or base / ".switchboard") / "env"
    try:
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("SWITCHBOARD_ROOT=") and line.split("=", 1)[1].strip():
                folders.append(backups_root(Path(line.split("=", 1)[1].strip())))
    except OSError:
        pass
    for root in dropbox_roots(base, env):
        folders.append(backups_root(root / "Development" / "switchboard"))
    return list(dict.fromkeys(folders))


def find_for_install(destination: Path | None, home: Path | None = None, env: dict[str, str] | None = None) -> tuple[list[dict[str, Any]], list[Path]]:
    folders = search_folders(destination, home, env)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for folder in folders:
        for row in list_backups(folder):
            key = os.path.normcase(str(row["path"]))
            if key not in seen:
                seen.add(key)
                rows.append(row)
    rows.sort(key=lambda r: (r["finished_at"] or "", r["date"]), reverse=True)
    return rows, folders


def restore_command(backup: Path, script: Path | None = None, repo: Path | None = None) -> str:
    # The script may be the kit's copy, whose own folder is not the install, so the
    # command names where the owner files go.
    target = f' --repo "{repo.as_posix()}"' if repo is not None else ""
    return f'python3 "{(script or Path(__file__).resolve()).as_posix()}"{target} restore --backup "{backup.as_posix()}" --apply'


def installer_offer(destination: Path | None, answer: str = "ask", dry_run: bool = False,
                    log: Callable[[str], None] = print, stdin: Any = None, home: Path | None = None,
                    env: dict[str, str] | None = None, script: Path | None = None) -> dict[str, Any]:
    """The reinstall step, called by the kit's install.py before it writes anything.

    Finds backups, checks the best one member by member, shows what a restore would
    do, and restores only on a yes. Newer local files stay in every case."""
    rows, folders = find_for_install(destination, home, env)
    if not rows:
        log("backup: none found. Looked in: " + "; ".join(str(f) for f in folders))
        log("backup: this is a clean install with no settings to bring back. If you expected one, stop now and "
            "check that Dropbox finished syncing the folder above.")
        return {"found": False, "searched": [str(f) for f in folders]}
    chosen = None
    for row in rank(rows):
        problems = verify_dir(Path(row["path"]))
        if not problems:
            chosen = row
            break
        log(f"backup: {row['path']} failed its check ({problems[0]}); trying the next one")
    if chosen is None:
        log(f"backup: {len(rows)} found and none passed its check. Nothing restored. Newest: {rows[0]['path']}")
        return {"found": True, "valid": False}
    backup = Path(chosen["path"])
    roots = home_roots(home, env, destination)
    plan = restore_plan(backup, roots)
    counts = plan_counts(plan)
    bundle = plan["manifest"].get("git_bundle") or {}
    log(f"backup: newest usable is {chosen['host']} {chosen['date']} ({chosen['finished_at']}) at {backup}")
    log(f"backup: manifest check passed: {chosen['files']} files, {fmt_bytes(chosen['archive_bytes'])} on disk, "
        + (f"git bundle with {bundle['refs']} refs" if bundle.get("file") else "no git bundle"))
    log(f"backup: a restore adds {counts['new']} files, replaces {counts['replace_older']} older files, keeps "
        f"{counts['keep_newer']} newer local files, and skips {counts['same']} identical files.")
    for line in plan_skips(plan)[:20]:
        log(f"backup: {line}")
    if plan["other_os"]:
        log(f"backup: this copy came from {plan['manifest'].get('platform')}, so {counts['skip_other_os']} files "
            "full of that machine's paths are skipped (env, settings.json, CLAUDE.md, plugin lists).")
    command = restore_command(backup, script, destination)
    result = {"found": True, "valid": True, "backup": str(backup), "counts": counts, "restored": 0, "command": command}
    if dry_run:
        log(f"backup: nothing restored by this run. To restore: {command}")
        return result
    stream = sys.stdin if stdin is None else stdin
    if answer == "ask":
        # isatty alone is not enough: on Windows the NUL device reports True. End of
        # input with no line at all also means nobody is there to answer.
        reply = ""
        if getattr(stream, "isatty", lambda: False)() or stdin is not None:
            log("backup: restore it now? Newer local files are never overwritten. [y/N]: ")
            reply = stream.readline()
        if not reply:
            log(f"backup: no terminal to ask on, so nothing was restored. To restore: {command}")
            log("backup: an installing agent asks the owner, then reruns with --restore-backup yes.")
            return result
        answer = "yes" if reply.strip().lower() in ("y", "yes") else "no"
    if answer != "yes":
        log(f"backup: not restored. To restore later: {command}")
        return result
    done = apply_restore(plan, roots)
    result.update(restored=done["restored"], problems=done["problems"], safety_folder=done["safety_folder"])
    log(f"backup: restored {done['restored']} files" + (
        f"; {done['safety_copies']} replaced files saved under {done['safety_folder']}" if done["safety_copies"] else ""))
    for problem in done["problems"][:20]:
        log(f"backup: problem: {problem}")
    log(f"backup: what was left out and how to get each one back: {backup / 'LEFT-OUT.txt'}")
    if bundle.get("file"):
        log(f'backup: commit history, for a folder with no .git: python3 "{(script or Path(__file__).resolve()).as_posix()}" '
            f'restore-git --backup "{backup.as_posix()}" --into "<switchboard folder>"')
    return result


# ---------------------------------------------------------------- health and alerts

def read_state(repo: Path) -> dict[str, Any]:
    try:
        return json.loads((repo / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(repo: Path, state: dict[str, Any]) -> None:
    atomic_write(repo / STATE_FILE, json.dumps(state, indent=1) + "\n")


def health(repo: Path, host: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """ok, or a reason a person should act on: last run failed, too old, never ran, broken."""
    now = now or now_utc()
    host = host or host_name()
    state = read_state(repo)
    rows = [r for r in list_backups(backups_root(repo)) if r["host"] == host]
    newest = next((r for r in rows if not r.get("broken")), None)
    # A laptop that slept for days starts the missed run at wake, and the 6-hour check can
    # land minutes into it (alert at 11:35, copy done at 11:54). Old but being
    # replaced right now is not something to act on; a lock older than LOCK_STALE_HOURS is.
    running = lock_is_live(backups_root(repo) / host, now.timestamp())
    if state.get("last_status") == "failed":
        reason = f"the last backup run failed: {state.get('last_error') or 'no detail'}"
        out = {"status": "failed", "reason": reason}
    elif newest is None:
        since = parse_iso(state.get("first_seen_at")) or now
        hours = (now - since).total_seconds() / 3600
        out = {"status": "stale" if hours > ALERT_AGE_HOURS else "none",
               "reason": f"no backup exists yet, {hours:.0f} hours after this check first ran"}
        if out["status"] == "stale" and running:
            out = {"status": "running", "reason": "no backup exists yet, and the first one is running now"}
    else:
        finished = parse_iso(newest["finished_at"])
        hours = (now - finished).total_seconds() / 3600 if finished else 1e9
        problems = verify_dir(Path(newest["path"]), quick=True)
        if problems:
            out = {"status": "broken", "reason": f"the newest backup ({newest['date']}) failed its check: {problems[0]}"}
        elif hours > ALERT_AGE_HOURS and running:
            out = {"status": "running", "reason": f"the newest backup ({newest['date']}) is {hours:.0f} hours old, "
                                                   "and a new one is running now"}
        elif hours > ALERT_AGE_HOURS:
            out = {"status": "stale", "reason": f"the newest backup ({newest['date']}) is {hours:.0f} hours old, over the {ALERT_AGE_HOURS}-hour limit"}
        else:
            out = {"status": "ok", "reason": f"newest backup {newest['date']}, {hours:.1f} hours old"}
    out["newest"] = {k: str(v) for k, v in newest.items()} if newest else None
    out["copies"] = len(rows)
    out["bytes_on_disk"] = sum(r["archive_bytes"] for r in rows)
    return out


def send_cos_alert(repo: Path, text: str) -> bool:
    """One urgent CoS line through report-to-cos.sh, the path check-state-inventory.py uses.

    True once report-to-cos.sh has taken the line: a busy CoS gets it from the waiter, and
    a retry here would only add a second task. One task id per day, because that script
    delivers a duplicate id once."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return False
    stamp = datetime.now().strftime("%Y%m%d")
    env = {k: v for k, v in os.environ.items() if not k.startswith("SWITCHBOARD_WORKER")}
    env["REPORT_TO_COS_NO_HOOKS"] = "1"
    cmd = ["bash", str(repo / "system/scripts/report-to-cos.sh"), "--task-id", f"local-backup-{stamp}", "--origin", "cos",
           "--workstream", "switchboard-maintenance", "--status", "blocked", "--urgent", "--create-if-missing", text]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=180, stdin=subprocess.DEVNULL,
                              creationflags=NO_WINDOW)
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def alert_text(reason: str) -> str:
    return (f"switchboard backup needs a look: {reason}. "
            "Options: (a) run python3 system/scripts/local_backup.py run now and read its error; "
            "(b) wait for the 02:30 PT run. Lean: a because the next night may fail the same way.")


def alert_if_needed(repo: Path, report: dict[str, Any], send: Callable[[Path, str], bool] = send_cos_alert,
                    now: datetime | None = None) -> bool:
    """Send one CoS line per problem, repeated at most daily; an ok result clears it."""
    now = now or now_utc()
    state = read_state(repo)
    state.setdefault("first_seen_at", iso(now))
    if report["status"] in ("ok", "none"):
        state.pop("alert_status", None)
        state.pop("alert_sent_at", None)
        write_state(repo, state)
        return False
    if report["status"] == "running":
        # Wait for it: the run either clears this (ok) or records its own failure.
        write_state(repo, state)
        return False
    last = parse_iso(state.get("alert_sent_at"))
    if state.get("alert_status") == report["status"] and last and (now - last) < timedelta(hours=ALERT_REPEAT_HOURS):
        write_state(repo, state)
        return False
    # Stamped before the send: the job's time limit can kill this process mid-send, and
    # a lost stamp would send it again on every tick.
    state["alert_status"] = report["status"]
    state["alert_sent_at"] = iso(now)
    write_state(repo, state)
    sent = send(repo, alert_text(report["reason"]))
    if not sent:
        state = read_state(repo)
        state.pop("alert_status", None)
        state.pop("alert_sent_at", None)
        write_state(repo, state)
    return sent


def record_run(repo: Path, result: dict[str, Any] | None, error: str | None) -> None:
    state = read_state(repo)
    state.setdefault("first_seen_at", iso(now_utc()))
    state["last_run_at"] = iso(now_utc())
    state["last_status"] = "failed" if error else "ok"
    state["last_error"] = error
    if result:
        state["last_path"] = result["path"]
        state["last_totals"] = result["totals"]
        state["last_warnings"] = result.get("warnings") or []
    write_state(repo, state)


# ---------------------------------------------------------------- CLI

# ---------------------------------------------------------------- scrub

# Kinds that must never sit in a published backup. scrub removes them from copies made before the rule existed
# (rt-71409e743802: ~/.switchboard/secrets once went into every copy in the sync folder for about a week).
SCRUB_KINDS = frozenset({"secrets-folder", "secure-store", "secret-file", "claude-login", "google-connector",
                         "google-client", "slack-connector", "dropbox-connector", "claude-json"})


def scrub_plan(repo: Path) -> list[dict[str, Any]]:
    """Published archives holding members today's rules leave out as a secret: one row per archive, names only."""
    rows: list[dict[str, Any]] = []
    for row in list_backups(backups_root(repo)):
        if row.get("broken"):
            continue
        backup = Path(row["path"])
        manifest = read_manifest(backup)
        for name, info in manifest.get("roots", {}).items():
            if name not in SKIP_PREFIXES:
                continue
            archive = backup / info.get("archive", f"{name}.zip")
            if not archive.is_file():
                continue
            with zipfile.ZipFile(archive) as handle:
                drop = {n: skip_reason(name, n.rstrip("/")) for n in handle.namelist()}
            drop = {n: k for n, k in drop.items() if k in SCRUB_KINDS}
            if drop:
                rows.append({"backup": backup, "root": name, "archive": archive, "members": drop})
    return rows


def scrub_archive(item: dict[str, Any]) -> list[str]:
    """Rewrite one archive without its dropped members, check every kept member against the manifest, then swap the
    archive, manifest and LEFT-OUT.txt in. Returns problems; empty means the backup verifies after the swap."""
    backup, name, archive, drop = item["backup"], item["root"], item["archive"], item["members"]
    manifest = read_manifest(backup)
    info = manifest["roots"][name]
    fd, tmp_name = tempfile.mkstemp(prefix=f".{archive.name}.scrub-", dir=str(backup))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with zipfile.ZipFile(archive) as src, \
                zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as dst:
            for member in src.infolist():
                if member.filename in drop:
                    continue
                fresh = zipfile.ZipInfo(member.filename, member.date_time)
                fresh.compress_type = zipfile.ZIP_DEFLATED
                fresh.external_attr = member.external_attr
                with src.open(member) as fin, dst.open(fresh, "w", force_zip64=True) as fout:
                    shutil.copyfileobj(fin, fout, 1024 * 1024)
        rows = manifest.get("files", {}).get(name, [])
        kept = [r for r in rows if r["p"] not in drop]
        gone = [r for r in rows if r["p"] in drop]
        with zipfile.ZipFile(tmp) as check:
            names = set(check.namelist())
            for r in kept:
                if r["p"] not in names:
                    return [f"{name}:{r['p']} missing after the rewrite; nothing changed"]
                if hashlib.sha256(check.read(r["p"])).hexdigest() != r["h"]:
                    return [f"{name}:{r['p']} hash differs after the rewrite; nothing changed"]
            if names & set(drop):
                return ["a dropped member is still in the rewrite; nothing changed"]
        dropped_bytes = sum(int(r.get("s", 0)) for r in gone)
        manifest["files"][name] = kept
        old_archive_bytes = int(info.get("archive_bytes", 0))
        info.update({"archive_bytes": tmp.stat().st_size, "archive_sha256": sha256_file(tmp),
                     "files": len(kept), "bytes": max(0, int(info.get("bytes", 0)) - dropped_bytes)})
        by_kind: dict[str, list[str]] = {}
        for member, kind in drop.items():
            by_kind.setdefault(kind, []).append(member)
        for kind, members in sorted(by_kind.items()):
            top = sorted({m.split("/", 1)[0] for m in members})
            manifest["left_out"].append({"root": name, "path": ", ".join(top), "recovery": kind, "files": len(members),
                                         "bytes": sum(int(r.get("s", 0)) for r in gone if r["p"] in members),
                                         "scrubbed_at": iso(now_utc())})
        totals = manifest.get("totals", {})
        totals["files"] = sum(len(v) for v in manifest["files"].values())
        totals["bytes"] = sum(int(i.get("bytes", 0)) for i in manifest["roots"].values())
        totals["archive_bytes"] = int(totals.get("archive_bytes", 0)) - old_archive_bytes + info["archive_bytes"]
        os.replace(tmp, archive)
        atomic_write(backup / "manifest.json", json.dumps(manifest, indent=1) + "\n")
        atomic_write(backup / "LEFT-OUT.txt", left_out_text(manifest))
    finally:
        tmp.unlink(missing_ok=True)
    return verify_dir(backup)


def cmd_scrub(args: argparse.Namespace) -> int:
    plan = scrub_plan(args.repo)
    if not plan:
        print("no published backup holds a member today's rules leave out")
        return 0
    if args.apply:
        busy = sorted({str(item["backup"].parent.name) for item in plan if lock_is_live(item["backup"].parent)})
        if busy:
            print(f"a backup run is going for {', '.join(busy)}: nothing changed. Run scrub --apply after it finishes.")
            return 1
    failed = 0
    for item in plan:
        kinds = sorted(set(item["members"].values()))
        tops = sorted({m.split("/", 1)[0] for m in item["members"]})
        line = f"{item['backup']}  {item['archive'].name}: {len(item['members'])} members ({', '.join(tops)}; {', '.join(kinds)})"
        if not args.apply:
            print(line)
            continue
        problems = scrub_archive(item)
        failed += bool(problems)
        print(line + ("  removed, verified" if not problems else "  PROBLEM: " + "; ".join(problems[:3])))
    if not args.apply:
        print("nothing changed. Add --apply to remove them. Dropbox keeps earlier versions of a changed file in its "
              "version history for its retention window.")
    return 1 if failed else 0


def cmd_run(args: argparse.Namespace) -> int:
    repo = args.repo
    started = now_utc()
    day = args.date
    if args.if_due:
        day = day or datetime.now().strftime("%Y-%m-%d")  # the same date for the check and the run
        reason = not_due_reason(repo, args.host, day)
        if reason:
            # Nothing ran, so the last real run's status and warnings stay as they are.
            print(json.dumps({"status": "skipped", "date": day, "reason": reason, "at": iso(started)}))
            return 0
    try:
        result = run_backup(repo, home=args.home, day=day, host=args.host, allow_shrink=args.allow_shrink)
        error = result.get("error")
    except Exception as exc:  # every failure becomes a recorded status and a CoS line
        result, error = None, f"{type(exc).__name__}: {exc}"
    note = slept_note(started, now_utc())
    if error and note:
        error = f"{error} ({note})"
    record_run(repo, result, error)
    if error and not args.no_alert:
        alert_if_needed(repo, {"status": "failed", "reason": f"the last backup run failed: {error}"})
    print(json.dumps(result or {"status": "failed", "error": error}, indent=1))
    return 1 if error else 0


def cmd_list(args: argparse.Namespace) -> int:
    rows = list_backups(backups_root(args.repo))
    if not rows:
        print(f"no backups under {backups_root(args.repo)}")
    for row in rows:
        mark = "BROKEN" if row.get("broken") else f"{row['files']} files, {fmt_bytes(row['bytes'])} source, {fmt_bytes(row['archive_bytes'])} on disk"
        if row.get("partial"):
            mark += ", PARTIAL (no repo.bundle)"
        print(f"{row['host']}  {row['date']}  {mark}  {row['path']}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    backup = resolve_backup(args.backup, args.repo, args.host)
    problems = verify_dir(backup, quick=args.quick, git_check=not args.quick)
    print(f"{backup}: " + ("ok" if not problems else f"{len(problems)} problem(s)"))
    for problem in problems[:50]:
        print(f"  {problem}")
    return 1 if problems else 0


def cmd_restore(args: argparse.Namespace) -> int:
    backup = resolve_backup(args.backup, args.repo, args.host)
    problems = verify_dir(backup)
    if problems:
        print(f"{backup} failed its check, nothing restored:", *problems[:20], sep="\n  ")
        return 1
    roots = home_roots(args.home, repo=args.repo)
    plan = restore_plan(backup, roots)
    counts = plan_counts(plan)
    print(f"backup: {backup}")
    print(f"into: {roots['claude']}, {roots['switchboard']} and {roots[OWNER_ROOT]}")
    print(f"adds {counts['new']}, replaces {counts['replace_older']} older, keeps {counts['keep_newer']} newer local, "
          f"{counts['same']} identical, {counts['skip_other_os']} skipped (other OS)")
    for line in plan_skips(plan)[:50]:
        print(f"  {line}")
    if plan["other_os"]:
        print(f"this copy came from {plan['manifest'].get('platform')}: machine-path files are skipped")
    if not args.apply:
        print("nothing changed. Add --apply to restore.")
        return 0
    done = apply_restore(plan, roots)
    print(f"restored {done['restored']} files" + (
        f"; {done['safety_copies']} replaced files saved under {done['safety_folder']}" if done["safety_copies"] else ""))
    for problem in done["problems"][:50]:
        print(f"  problem: {problem}")
    print(f"left out, and how to get each one back: {backup / 'LEFT-OUT.txt'}")
    return 1 if done["problems"] else 0


def cmd_restore_git(args: argparse.Namespace) -> int:
    backup = resolve_backup(args.backup, args.repo, args.host)
    bundle = backup / BUNDLE_NAME
    if not bundle.is_file():
        print(f"{backup} has no {BUNDLE_NAME}")
        return 1
    restore_git(bundle, args.into)
    print(f"history restored into {args.into} from {bundle}")
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    report = health(args.repo, args.host)
    sent = alert_if_needed(args.repo, report) if args.alert else False
    print(json.dumps({**report, "alert_sent": sent}, indent=1))
    # Under --alert a problem is handled by the alert, so the scheduler logs no task error.
    return 0 if args.alert or report["status"] in ("ok", "none", "running") else 1


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, default=None, help="switchboard folder (default: the main checkout)")
    parser.add_argument("--home", type=Path, default=None, help="read and restore under this home instead of the real one")
    parser.add_argument("--host", default=None, help="host folder under local/backups (default: this machine, then the rest)")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--date", default=None)
    run.add_argument("--no-alert", action="store_true")
    run.add_argument("--allow-shrink", action="store_true", help="publish even if a folder lost over half its files")
    run.add_argument("--if-due", action="store_true",
                     help="scheduled runs: do nothing when today's full copy exists or another run is going")
    run.set_defaults(func=cmd_run)
    sub.add_parser("list").set_defaults(func=cmd_list)
    verify = sub.add_parser("verify")
    verify.add_argument("--backup", default="latest", help="latest, a date, or a folder")
    verify.add_argument("--quick", action="store_true")
    verify.set_defaults(func=cmd_verify)
    restore = sub.add_parser("restore")
    restore.add_argument("--backup", default="latest", help="latest, a date, or a folder")
    restore.add_argument("--apply", action="store_true")
    restore.set_defaults(func=cmd_restore)
    git = sub.add_parser("restore-git")
    git.add_argument("--backup", default="latest")
    git.add_argument("--into", type=Path, required=True)
    git.set_defaults(func=cmd_restore_git)
    scrub = sub.add_parser("scrub", help="remove members today's rules leave out from older backups")
    scrub.add_argument("--apply", action="store_true")
    scrub.set_defaults(func=cmd_scrub)
    check = sub.add_parser("health")
    check.add_argument("--alert", action="store_true")
    check.set_defaults(func=cmd_health)
    args = parser.parse_args(argv)
    args.repo = args.repo or default_repo()
    if args.command == "run" and args.host is None:
        args.host = host_name()
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return args.func(args)
    except BackupError as exc:
        print(f"backup: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

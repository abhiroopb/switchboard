#!/usr/bin/env python3
"""Claude Code PreToolUse hook: the shell-expressible subset of switchboard-guardrails.

Mirrors rules 1-4 of system/amp-plugins/switchboard-guardrails.ts, and holds the shell rules below, for the Bash and the
PowerShell tool alike (rt-e53e98e5b7be; before, PowerShell skipped rules 1-4).
On PowerShell, rule 3 refuses a recursive Remove-Item outside temp and build output with the Recycle Bin route
(system/scripts/switchboard-trash.py); with --with-plugin, Bash rule 3 is left to the plugin bridge, which moves those
deletes to the Recycle Bin instead of asking. Rule 12 refuses any agent save, change or delete of a switchboard-* credential. Rule 15 refuses a worker answering an ask in the owner's name,
including writing a force-push grant (force_push_grant.py grant, or code calling its writers): dispatch.py
writes grants from CoS's steer.
  1. deny `git add -A` / `--all` / `add .`
  2. deny a `git push` that can overwrite or delete remote history: --force / -f (in any short-flag cluster),
     --force-with-lease, a +refspec on any ref or tag (`git push origin +main`, the gap found Dec 9, 2026), --mirror,
     --delete / -d, a :ref refspec, --prune, --no-verify, and inline config that forces pushes; through git -C/-c,
     git.exe, `bash -c`, `pwsh -Command`, `cmd /c` and $(...). The parser and the owner's one-time grant live in
     system/scripts/force_push_grant.py (rt-a798f62b6aa6): with a `Force-push grant: <repo> <refs>: <words>` line
     from CoS, dispatch.py writes a 30-minute, single-use grant and the worker may run exactly that push; every
     decision is logged to .state/force-push.jsonl. Tests: system/scripts/test_force_push_guard.py
  3. ask before `rm -rf` outside /tmp, $TMPDIR, node_modules, dist/build and
     outside this switchboard checkout (deletes inside the repo are pre-approved)
  4. deny `switchboard slack <write>` whose text does not open with the
     bot prefix `:robot_face:`
  5. deny `organize.py --execute` without an approved plan, or on any copy of
     the script that predates the plan fix (rule 9c in the plugin, on the
     PowerShell tool too). Tests: system/scripts/test_organize_execute_guard.py
  6. deny `switchboard mail send…` from a worker session or worktree, on the
     PowerShell tool too, and a raw Gmail API send from any session. The connector
     runs the full check (system/scripts/gmail_send_guard.py); this layer reads the
     worker markers from the harness's environment, so a command cannot strip them.
     Tests: system/scripts/test_gmail_send_guard.py
  7. (retired) the Downloads read block: agents may read and search files in
     Downloads, text and binary, because the owner needs agents to read content there.
  8. deny printing the environment with values, a secret-named variable, or the wmux
     pipe token. Listing names is fine. Tests: system/scripts/test_sensitive_read_guard.py
  9. deny `amp login`/`logout`, and any amp call (in the command or in a script file it runs)
     next to an override of HOME, USERPROFILE, APPDATA, LOCALAPPDATA or an XDG folder, and on
     Windows any amp call while Amp's key file is missing: each starts Amp's device sign-in,
     which opens a tab in the owner's browser. Bash and PowerShell.
     Tests: system/scripts/test_amp_auth_guard.py
 10. deny a local `git clone` (in the command or a script it runs) whose source or destination is in
     Dropbox, unless it passes --no-hardlinks (or --no-local, --shared, a file:// URL): the hard links
     it makes are files Dropbox cannot sync. Bash and PowerShell.
     Tests: system/scripts/test_dropbox_hardlink_guard.py
 11. the paid Gemini key goes through system/scripts/gemini-run.sh only (rt-f326dcd62574): deny reading,
     copying, or printing ~/.switchboard/secrets/gemini-api-key.txt (an existence check is fine), setting or
     printing GEMINI_API_KEY or GOOGLE_API_KEY, calling generativelanguage.googleapis.com directly, and
     running the gemini CLI directly (only --version and --help), also behind timeout, xargs, winpty, and
     `bash -c`. Bash and PowerShell; Read and Grep of the key file are denied natively in .claude/settings.json.
     Fails closed: if the hook itself errors on a call that names the key, the call is denied.
     Tests: system/scripts/test_gemini_key_guard.py

Everything else in the plugin (Gmail send confirm modal, calendar, browser lease,
CoS delivery gate, Slack MCP prefix injection) needs the Amp plugin API and is
Amp-only; see adapters/README.md.

Wire-up: ~/.claude/settings.json -> hooks.PreToolUse (matcher "Bash|PowerShell"), command
`python3 "<main checkout>/.claude/hooks/switchboard-guardrails.py" --with-plugin`, written by install-claude-skills.py from
claude_hooks in system/config/claude-skills-manifest.yaml on every skill sync (rt-e53e98e5b7be). Not the repo
.claude/settings.json: worker tabs start in workstreams/<slug> and never load it, so no rule ran in a worker.
Claude passes the tool call as JSON on stdin; this prints a permissionDecision
on stdout. Any other tool, malformed input, or an unmatched command allows.

Self-test:  python3 .claude/hooks/switchboard-guardrails.py --self-test
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys

SEGMENT_SPLIT_RE = re.compile(r"\s*(?:\|\||&&|[;|&]|\n)\s*")
GIT_ADD_ALL_RE = re.compile(r"^git\s+add\s+(?:-A\b|--all\b|\.(?:\s|$))")
GIT_PUSH_FORCE_RE = re.compile(r"^git\s+push\b[^\n]*(?:--force\b|--no-verify\b|\s-f\b)")
# Rule 2's fallback when system/scripts/force_push_grant.py can't be loaded: wider than the old regex, and it fails
# closed (a plus-sign or deleting refspec, --mirror, --delete, --prune, any -f or -d cluster, git's global options).
GIT_PUSH_FALLBACK_RE = re.compile(
    r"^git\b(?:\s+-\S+(?:\s+(?!push\b)\S+)?)*\s+push\b[^\n]*?(?:\s--(?:forc|mir|del|pru|no-v)|\s-[a-zA-Z]*[fd]|"
    r"\s[\"']?[+:]\S)")
# Pre-filter on the text with quotes, escapes and backticks removed, so `g''it p''ush` still reaches the parser.
GIT_PUSH_HINT_RE = re.compile(r"push|mirror|hookspath|\s-e(?:n|c|\s|$)", re.I)
HINT_STRIP_RE = re.compile(r"[\"'`\\^]")
FORCE_PUSH_FILES_RE = re.compile(r"force-push-grants\.json|force-push\.jsonl", re.I)
SLACK_WRITE_RE = re.compile(
    r"^switchboard\s+slack\s+((?:post|send|reply|update|edit)[a-z-]*|write-canvas)\b", re.I
)
GMAIL_SEND_START_RE = re.compile(
    r"^(?:&\s*)?(?:(?:env\b(?:\s+-i|\s+-u\s+\S+|\s+\w+=\S*)*|time|nohup|command|exec)\s+)*(?:\w+=\S*\s+)*"
    r"""(?:(?:bash|sh|zsh|dash|pwsh|powershell|cmd)(?:\.exe)?\s+(?:[-/]\w+\s+)*["']?)?"""
    r"""(?:(?:python[\d.]*|py)(?:\.exe)?\s+(?:-\S+\s+(?:utf8\s+)?)*)?["']?(?:[^\s"']*[\\/])?(?:switchboard(?:\.cmd|\.exe)?|switchboard-shim\.py)["']?\s+"""
    r"mail\s+(?:--timeout(?:=|\s+)\S+\s+)*send(?:-[a-z]+)*(?![\w-])",
    re.I,
)
GMAIL_FLAG_SET_RE = re.compile(r"""^(?:\w+=\S*\s+)*(?:python[\d.]*|py)(?:\.exe)?\s+(?:-\S+\s+(?:utf8\s+)?)*["']?\S*gmail_send_guard\.py["']?\s+--set\b""", re.I)
GMAIL_RAW_SEND_RE = re.compile(r"googleapis\.com/\S*/(?:messages|drafts)/send\b", re.I)
SLACK_BOT_PREFIX = ":robot_face:"
SLACK_PREFIX_INLINE_RE = re.compile(r"""(?:^|["'])[ \t]*""" + re.escape(SLACK_BOT_PREFIX) + r"[ \t]+\S")
RM_RE = re.compile(r"^rm\s+(.+)$")
ARG_RE = re.compile(r""""(?:\\.|[^"])*"|'[^']*'|\S+""")
# The file organizer only runs from an approved plan. A flag check is not
# enough, because an old restored copy ignores --manifest and runs its plain execute anyway, so the
# script itself is checked too. Mirrors system/amp-plugins/switchboard/organize-execute.ts.
ORGANIZE_SAFE_MARKER = "PLAIN_EXECUTE_REFUSAL"
# An old copy runs `execute_flag = "--execute" in sys.argv` as code at the start of a line. A guard or
# test that quotes it in a string (this hook, organize-execute.ts, their tests) is not a copy, so a plain
# substring match is too wide: it blocked every run that named this hook file.
ORGANIZE_OLD_LINE_RE = re.compile(r"""^[ \t]*execute_flag\s*=\s*\(?\s*["']--execute["']\s+in\s+sys\.argv\b""", re.M)
ORGANIZE_NAME_RE = re.compile(r"(?:^|[\\/])organize(?:[_.-][\w.-]*)?\.py(?:\.\w+)?$", re.I)
ORGANIZE_OLD_CALL_RE = re.compile(r"scan_and_organize\(\s*(?:execute\s*=\s*)?True")
ORGANIZE_ASSIGN_RE = re.compile(r"""(?:^|[\s;&])\$?(\w+)\s*=\s*["']?([^"'\s;&|]*organize[^"'\s;&|]*\.py)""", re.I)
ORGANIZE_HEREDOC_RE = re.compile(r"""<<-?\s*["']?(\w+)["']?[^\n]*\n.*?\n\s*\1[ \t]*(?=\n|$)""", re.S)
# Commands that only read or quote their arguments, so naming the script isn't running it.
ORGANIZE_READ_ONLY = {
    "cat", "grep", "egrep", "rg", "echo", "printf", "less", "more", "head", "tail", "sed", "awk", "git", "gh", "ls", "dir", "wc", "diff",
    "type", "get-content", "gc", "select-string", "sls", "write-output", "write-host", "code", "vim", "nano", "stat", "file", "cp", "mv",
}
ORGANIZE_SHELLS = {"bash", "sh", "zsh", "dash", "pwsh", "powershell", "cmd"}
ORGANIZE_EVALUATORS = {"invoke-expression", "iex", "start-process", "saps", "start"}
ORGANIZE_FIX = (
    "Preview with no flags, have the owner review the plan, run `--approve <plan> --approved-by <name>`, "
    "then `--execute --manifest <plan>`. The organizing-downloads skill has the steps."
)

# Inline code passed to an interpreter (-c, -e, a heredoc). Mirrored in system/amp-plugins/switchboard/sensitive-reads.ts.
INTERPRETER_RE = re.compile(r"(?:^|[\s&;|(\"'\\/])(?:python[\dw.]*|py|node|bun|deno|ruby|perl|pwsh|powershell)(?:\.exe)?[\"']?(?=\s)[^\n]*(?:\s-c\b|\s-e\b|\s-command\b|<<)|\[(?:system\.)?io\.file\]::read", re.I)

# wmux puts its pipe token in every shell it starts, so a plain `env` writes it into the transcript.
ENV_SECRET_NAME = r"\w*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL)\w*"
ENV_HINT_RE = re.compile(r"\benv\b|printenv|\bexport\b|\bdeclare\b|\btypeset\b|\bset\b|environ|environment|process\.env|getenv|pipe-token|wmux|token|secret|passw|api_?key|credential", re.I)
ENV_REDIRECT_RE = re.compile(r"\s*\d?>>?\s*\S+")
ENV_DUMP_RE = re.compile(
    r"^(?:(?:/usr/bin/)?env(?:\.exe)?(?:\s+(?:-0|--null))?|printenv(?:\.exe)?|export(?:\s+-p)?|declare\s+-[xp]+|typeset\s+-x|set"
    r"|(?:get-childitem|gci|ls|dir|get-item|gi)\s+(?:-path\s+|-literalpath\s+)?[\"']?env:[\\/]?\*?[\"']?"
    r"|cmd(?:\.exe)?\s+/c\s+set)$",
    re.I,
)
# `env | grep -i proxy` shows only what it names. A pattern like wmux, token, or `.` isn't narrowing.
ENV_NARROWING_GREP_RE = re.compile(r"^(?:grep|egrep|rg|select-string|sls|findstr)(?:\s+-\w+)*\s+[\"']?[\w-]{3,}[\"']?\s*$", re.I)
ENV_SECRETISH_RE = re.compile(r"wmux|token|secret|pass|key|auth|cred", re.I)
ENV_INLINE_DUMP_RE = re.compile(r"\bprint\(\s*(?:dict\()?os\.environ\)?\s*\)|json\.dumps\(\s*dict\(os\.environ\)|os\.environ\.items\(\)|console\.log\(\s*process\.env\s*\)|JSON\.stringify\(\s*process\.env\b", re.I)
ENV_INLINE_PRINT_RE = re.compile(r"\bprint\(|console\.log\(|\.write\(", re.I)
ENV_INLINE_SECRET_RE = re.compile(rf"""os\.environ(?:\.get)?[\[(]\s*["']{ENV_SECRET_NAME}|os\.getenv\(\s*["']{ENV_SECRET_NAME}|process\.env\.{ENV_SECRET_NAME}""", re.I)
ENV_PS_INLINE_RE = re.compile(rf"""\[(?:System\.)?Environment\]::GetEnvironmentVariables\(\s*\)(?!\s*\.Keys)|\[(?:System\.)?Environment\]::GetEnvironmentVariable\(\s*["']{ENV_SECRET_NAME}""", re.I)
ENV_NAMES_ONLY_RE = re.compile(
    r"\|\s*cut\s+-d\s*['\"]?=['\"]?\s+-f\s*1\b|\|\s*sed\s+['\"]?s/=\.\*//|\|\s*awk\s+-F\s*['\"]?=['\"]?\s+['\"]\{\s*print\s+\$1\s*\}"
    r"|\|\s*(?:select-object|select)\s+(?:-expandproperty\s+|-property\s+)?(?:name|key)\s*(?:\||$)"
    r"|\|\s*(?:foreach-object|foreach|%)\s+(?:name|key|\{\s*\$_\.(?:name|key)\s*\})|\)\.(?:name|key)\b",
    re.I,
)
# Bash names are upper case by convention, so `$token` in a loop isn't one. $MAX_TOKENS and $TOKENS are counts.
ENV_SECRET_VAR_RE = re.compile(
    r"\$\{?(?!MAX_)[A-Z0-9_]*(?:TOKEN(?!S)|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL)[A-Z0-9_]*\}?"
    r"|(?i:\$env:(?!MAX_)\w*(?:TOKEN(?!S)|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL)\w*)"
)
ENV_PRINTERS = frozenset(("echo", "printf", "write-output", "write-host"))
ENV_READERS = frozenset(("cat", "type", "more", "less", "head", "tail", "get-content", "gc", "strings", "xxd", "get-item", "gi"))
WMUX_TOKEN_FILE_RE = re.compile(r"wmux(?:-[\w-]+)?[\\/]+pipe-token$", re.I)
ENV_FIX = "Read one named variable that isn't a secret, or list names only: `env | cut -d= -f1` or `(Get-ChildItem Env:).Name`."


def deny(reason: str) -> dict:
    return {"permissionDecision": "deny", "permissionDecisionReason": reason}


def ask(reason: str) -> dict:
    return {"permissionDecision": "ask", "permissionDecisionReason": reason}


def command_segments(cmd: str) -> list[str]:
    """Each shell command start in a compound command (`a && b; c | d`)."""
    return [s.strip() for s in SEGMENT_SPLIT_RE.split(cmd) if s.strip()]


def _is_temp_or_build(target: str, cmd: str) -> bool:
    if target in ("/tmp", "/private/tmp") or target.startswith(("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/", "$TMPDIR", "${TMPDIR}")):
        return True
    var = re.match(r"^\$\{?(\w+)\}?(?:/|$)", target)
    if var and re.search(r"\b" + re.escape(var.group(1)) + r"=[\"']?\$\(\s*mktemp\b", cmd):
        return True
    return target.startswith(("./node_modules", "node_modules")) or target.endswith(("/dist", "/build"))


def _inside_project(target: str, project_dir: str, cwd: str) -> bool:
    if not project_dir:
        return False
    if target == project_dir or target.startswith(project_dir + "/"):
        return True
    home = os.path.expanduser("~")
    if home and project_dir.startswith(home) and target.startswith("~"):
        return os.path.expanduser(target) == project_dir or os.path.expanduser(target).startswith(project_dir + "/")
    relative = not target.startswith(("/", "~", "$")) and ".." not in target
    return relative and (cwd == project_dir or cwd.startswith(project_dir + "/"))


def rm_rf_unsafe_targets(cmd: str, project_dir: str, cwd: str) -> list[str]:
    unsafe: list[str] = []
    for seg in command_segments(cmd):
        m = RM_RE.match(seg)
        if not m:
            continue
        args = ARG_RE.findall(m.group(1))
        flags = [a for a in args if a.startswith("-")]
        recursive = any(f == "--recursive" or (re.match(r"^-[^-]", f) and "r" in f.lower()) for f in flags)
        force = any(f == "--force" or (re.match(r"^-[^-]", f) and "f" in f.lower()) for f in flags)
        if not (recursive and force):
            continue
        for raw in (a for a in args if not a.startswith("-")):
            target = raw.strip("\"'")
            if not (_is_temp_or_build(target, cmd) or _inside_project(target, project_dir, cwd)):
                unsafe.append(target)
    return unsafe


# Rule 3 on the PowerShell tool (rt-e53e98e5b7be). On Bash the plugin bridge rewrites an `rm -rf` outside temp and
# build output to system/scripts/switchboard-trash.py, so what git cannot restore goes to the Recycle Bin. PowerShell has no
# such rewrite, so a recursive Remove-Item (rm, ri, del, erase, rd, rmdir are its aliases there) of anything but a temp
# folder or build output is refused with that script as the way to do it. -WhatIf only describes, so it passes.
PS_REMOVE_WORDS = {"remove-item", "rm", "ri", "del", "erase", "rd", "rmdir"}
PS_REMOVE_VALUE_PARAMS = ("filter", "include", "exclude", "credential", "stream")
PS_TEMP_RE = re.compile(r"^(?:\$env:(?:temp|tmp)|%te?mp%|\$\{env:(?:temp|tmp)\})(?:[\\/]|$)|[\\/]appdata[\\/]local[\\/]temp(?:[\\/]|$)"
                        r"|^(?:\$env:localappdata|%localappdata%|\$\{env:localappdata\})[\\/]temp(?:[\\/]|$)"
                        r"|^(?:/tmp|/private/tmp|/var/folders)(?:/|$)|^\[System\.IO\.Path\]::GetTempPath\(\)", re.I)
PS_DELETE_FIX = ("Recursive deletes outside temp folders and build output go to the Recycle Bin: run "
                 "`python3 system/scripts/switchboard-trash.py -rf <paths>` (or `rm -rf <paths>` on the Bash tool, which does "
                 "the same), so anything git cannot restore can be put back.")


def _ps_param(token: str) -> tuple[str, str]:
    """`-Recurse:$true` -> ("recurse", "$true"); a non-parameter -> ("", "")."""
    if not re.match(r"^-[A-Za-z]", token):
        return "", ""
    name, _, value = token[1:].partition(":")
    return name.lower(), value


PS_BUILD_NAMES = {"dist", "build", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
PS_DIRECTORY_DELETE_RE = re.compile(r"\[(?:System\.)?IO\.Directory\]::Delete\s*\(\s*([^,()]+?)\s*,\s*(?:\$true|1)\b", re.I)


def ps_recursive_delete_targets(command: str, project_dir: str = "", cwd: str = "") -> list[str]:
    """Targets of recursive deletes on PowerShell that are not temp or build output ("(piped input)" when none is
    named). Unlike Bash, a folder inside the project is refused too: PowerShell has no Recycle Bin rewrite, and the
    repo holds gitignored data git cannot restore (local/, people/). project_dir and cwd are kept for the caller. Covers Remove-Item and its aliases (also module-qualified and inside a
    { } script block), `cmd /c rd /s`, and [IO.Directory]::Delete(path, $true)."""
    unsafe: list[str] = []

    def judge(target: str) -> None:
        norm = target.replace("\\", "/").rstrip("/")
        if PS_TEMP_RE.search(target) or norm.rsplit("/", 1)[-1].lower() in PS_BUILD_NAMES \
                or _is_temp_or_build(norm, command):
            return
        unsafe.append(target)

    for match in PS_DIRECTORY_DELETE_RE.finditer(command):
        judge(match.group(1).strip().strip("\"'"))
    # Script blocks hold commands too: `ForEach-Object { Remove-Item $_ -Recurse }`. ${env:TEMP} keeps its braces.
    blocks = re.sub(r"(?<!\$)\{|\}(?=[\s;)|]|$)", " ; ", command)
    for seg in command_segments(blocks):
        args = [a.strip("\"'") for a in ARG_RE.findall(seg)]
        while args and args[0] in ("&", "."):
            args = args[1:]
        via_cmd = False
        if len(args) > 2 and args[0].lower() in ("cmd", "cmd.exe") and args[1].lower() in ("/c", "/k"):
            args, via_cmd = args[2:], True
            if len(args) == 1 and " " in args[0]:   # cmd /c "rmdir /S /Q C:\x": one quoted string
                args = [a.strip("\"'") for a in ARG_RE.findall(args[0])]
        if args:
            args[0] = re.sub(r"^[\w.]+\\", "", args[0])   # Microsoft.PowerShell.Management\Remove-Item
        if not args or args[0].lower() not in PS_REMOVE_WORDS:
            continue
        recurse, whatif, targets, skip = False, False, [], False
        for token in args[1:]:
            if skip:
                skip = False
                continue
            if via_cmd and token.startswith("/"):
                recurse = recurse or token.lower() == "/s"
                continue
            name, value = _ps_param(token)
            if name:
                if "recurse".startswith(name):
                    recurse = value.lower() not in ("$false", "0")
                elif name in ("whatif", "wi") or (len(name) >= 2 and "whatif".startswith(name)):
                    whatif = value.lower() not in ("$false", "0")
                elif any(p.startswith(name) for p in PS_REMOVE_VALUE_PARAMS) and len(name) >= 2 and not value:
                    skip = True
                elif any(p.startswith(name) for p in ("path", "literalpath", "lp")) and not value:
                    continue   # the next word is the path; it is read as a target below
                elif name in ("r", "rf", "fr") or re.fullmatch(r"r?f?r?", name):   # rm -rf typed from habit
                    recurse = recurse or "r" in name
                continue
            targets.extend(t for t in re.split(r"\s*,\s*", token) if t)
        if not recurse or whatif:
            continue
        if not targets:
            unsafe.append("(piped input)")
            continue
        for target in targets:
            judge(target)
    return unsafe


def _resolve_organize_script(raw: str, cwd: str) -> str:
    home = os.path.expanduser("~")
    path = re.sub(r"\$env:USERPROFILE|%USERPROFILE%|\$\{?HOME\}?", lambda _: home, raw, flags=re.I)
    if path.startswith("~"):
        path = os.path.expanduser(path)
    msys = re.match(r"^/([a-zA-Z])/(.*)$", path)
    if msys and os.name == "nt":
        path = f"{msys.group(1)}:/{msys.group(2)}"
    return path if os.path.isabs(path) else os.path.join(cwd or os.getcwd(), path)


def _parse_shell(command: str) -> list[list[str]]:
    """Commands as token lists. Quoted text stays one token, so a sentence that mentions the script is one argument."""
    segments: list[list[str]] = [[]]
    token: list[str] = []
    has_token = False
    quote = ""

    def flush() -> None:
        nonlocal token, has_token
        if has_token:
            segments[-1].append("".join(token))
        token, has_token = [], False

    for ch in command:
        if quote:
            if ch == quote:
                quote = ""
            else:
                token.append(ch)
        elif ch in "\"'":
            quote, has_token = ch, True
        elif ch in ";|&\n(){}":
            flush()
            segments.append([])
        elif ch.isspace():
            flush()
        else:
            token.append(ch)
            has_token = True
    flush()
    return [seg for seg in segments if seg]


def _command_word(token: str) -> str:
    return re.sub(r"\.exe$", "", re.split(r"[\\/]", token)[-1].lower())


def _script_problem(path: str, cwd: str) -> str | None:
    try:
        with open(_resolve_organize_script(path, cwd), encoding="utf-8", errors="ignore") as f:
            if ORGANIZE_SAFE_MARKER not in f.read():
                return "this copy of organize.py predates the approved-plan fix and would ignore --manifest."
    except OSError:
        return "this copy of organize.py could not be read, so it could not be checked."
    return None


def _old_copy_under_other_name(token: str, cwd: str) -> bool:
    if not token.lower().endswith(".py"):
        return False
    try:
        with open(_resolve_organize_script(token, cwd), encoding="utf-8", errors="ignore") as f:
            return bool(ORGANIZE_OLD_LINE_RE.search(f.read()))
    except OSError:
        return False


def _is_old_copy(path: str, cwd: str) -> bool:
    """An unfixed copy may unpack archives even on a preview, so no run of it is safe. An unreadable file isn't proof."""
    return _old_copy_under_other_name(path, cwd)


def _organize_segments_violation(command: str, cwd: str, variables: dict[str, str], depth: int = 0) -> str | None:
    for tokens in _parse_shell(command):
        # Skip environment prefixes and PowerShell's assignment form to find the command itself.
        start = 0
        while start < len(tokens) and (re.match(r"^\w+=", tokens[start]) or tokens[start] == "=" or (start + 1 < len(tokens) and tokens[start + 1] == "=")):
            start += 1
        if start >= len(tokens):
            continue
        word = _command_word(tokens[start])
        rest = tokens[start + 1:]
        if word in ("cd", "set-location", "sl", "chdir", "pushd", "push-location") and rest:
            cwd = _resolve_organize_script(rest[0], cwd)
            continue
        if word in ORGANIZE_READ_ONLY:
            continue
        if depth < 3:
            payload = None
            if word in ORGANIZE_SHELLS and rest and re.match(r"^(?:-\w*c|-c(?:ommand)?|/c)$", rest[0], re.I):
                payload = " ".join(rest[1:])
            elif word in ORGANIZE_EVALUATORS:
                payload = " ".join(t for t in rest if t.lower() not in ("-argumentlist", "-filepath", "-command", "-nonewwindow", "-wait"))
            if payload is not None:
                problem = _organize_segments_violation(payload, cwd, variables, depth + 1)
                if problem:
                    return problem
                continue
        if re.match(r"^python[\dw.]*$|^py$", word) and "-c" in rest:
            code = " ".join(rest[rest.index("-c") + 1:])
            if "organize" in code and "--execute" in code:
                return "running organize.py from `python -c` bypasses the approved plan."
        if re.match(r"^python[\dw.]*$|^py$", word):
            if "-m" in rest:
                module = rest[rest.index("-m") + 1:rest.index("-m") + 2]
                if module and module[0].lower().startswith("organize"):
                    if any(t.replace("\\", "") == "--execute" for t in rest):
                        return "running organize as a module bypasses the approved plan."
                    if _old_copy_under_other_name(module[0] + ".py", cwd):
                        return "this copy of organize.py predates the approved-plan fix, and no run of it is safe."
            if any(_old_copy_under_other_name(t, cwd) for t in rest):
                return "this copy of organize.py predates the approved-plan fix, and no run of it is safe."
        resolved = [variables.get(re.sub(r"^\$\{?(\w+)\}?$", r"\1", t), t) for t in tokens]
        scripts = [t for t in resolved if ORGANIZE_NAME_RE.search(t)]
        executes = any(t.replace("\\", "") == "--execute" for t in resolved)
        if executes and not scripts and any(_old_copy_under_other_name(t, cwd) for t in resolved):
            return "this script is an old copy of organize.py under another name, and it would ignore --manifest."
        if not scripts:
            continue
        if _is_old_copy(scripts[0], cwd):
            return "this copy of organize.py predates the approved-plan fix, and no run of it is safe."
        has_manifest = any(t == "--manifest" or t.lower().startswith("--manifest=") for t in resolved)
        if not has_manifest:
            if executes:
                return "`organize.py --execute` needs `--manifest <approved plan>`."
            if any(re.match(r"^\$\w+$|^@\w+$", t) for t in resolved[resolved.index(scripts[0]) + 1:]):
                return "organize.py's flags are in a variable, so they could not be checked."
        elif executes:
            problem = _script_problem(scripts[0], cwd)
            if problem:
                return problem
    return None


def organize_execute_violation(command: str, cwd: str = "") -> str | None:
    """Why this command may not run the file organizer, or None. Only real runs count, never mentions in text."""
    flat = re.sub(r"[\\`]\r?\n\s*", " ", command)
    if ORGANIZE_OLD_CALL_RE.search(flat) and re.search(r"(?:^|[\s&;|\"'\\/])(?:python[\dw.]*|py)(?:\.exe)?[\"']?\s", flat, re.I):
        return "calling scan_and_organize(execute=True) bypasses the approved plan."
    body = ORGANIZE_HEREDOC_RE.sub("", flat)
    variables = {m.group(1): m.group(2) for m in ORGANIZE_ASSIGN_RE.finditer(body)}
    return _organize_segments_violation(body, cwd, variables)


def _worker_session(cwd: str) -> bool:
    if any(value and (key.startswith("SWITCHBOARD_WORKER") or key == "SWITCHBOARD_WORKTREE") for key, value in os.environ.items()):
        return True
    folder = os.path.abspath(cwd or os.getcwd())
    while True:
        dot_git = os.path.join(folder, ".git")
        if os.path.exists(dot_git):
            return os.path.isfile(dot_git)
        parent = os.path.dirname(folder)
        if parent == folder:
            return False
        folder = parent


def gmail_send_violation(command: str, cwd: str = "") -> str | None:
    """Only the subcommand at a command start counts, so a report or note that quotes the send
    command stays allowed. The connector still decides for every session this lets through."""
    if GMAIL_RAW_SEND_RE.search(command):
        return "a raw Gmail API send skips the send guard. Use `switchboard mail send` from CoS or Launchpad."
    segments = command_segments(command)
    if any(GMAIL_FLAG_SET_RE.match(s) for s in segments) and _worker_session(cwd):
        return "a worker never changes the machine's email send flag. The owner decides that."
    if any(GMAIL_SEND_START_RE.match(s) for s in segments) and _worker_session(cwd):
        return ("workers never send email. Park the text as a Gmail draft with `switchboard mail draft` "
                "and show it verbatim in the report; CoS sends it on the owner's word.")
    return None


# Rule 9: Amp with a substitute home, or signed out, starts its device sign-in and opens a browser tab
# (a tool run that sets HOME and USERPROFILE to a temp folder opens sign-in tabs in the owner's
# browser). Tests: system/scripts/test_amp_auth_guard.py
# An amp call: the binary by path, a quoted "amp" argv entry, or lowercase `amp <subcommand>`
# (prose such as "Amp session" never counts).
AMP_SUBCOMMANDS = r"(?:-x\b|--\w|-\s|skills?\b|threads?\b|login\b|logout\b|usage\b|tools\b|mcp\b|permissions\b|plugins?\b|config\b|update\b|review\b)"
AMP_CALL_RE = re.compile(
    r"""\.amp[\\/]+bin[\\/]+amp\b|\bamp\.exe\b|\[\s*["']amp["']\s*,|which\(\s*["']amp["']\s*\)"""
    r"""|(?:^|[\s;&|(`"'])amp\s+""" + AMP_SUBCOMMANDS,
    re.M,
)
AMP_SIGN_IN_RE = re.compile(r"""(?:^|[\s;&|(`"'])amp(?:\.exe)?["']?\s+(?:login|logout)\b""", re.M)
HOME_VARS = r"(?:HOME|USERPROFILE|HOMEPATH|HOMEDRIVE|XDG_DATA_HOME|XDG_CONFIG_HOME|APPDATA|LOCALAPPDATA)"
# Variable names are case-sensitive, so a key map's "home" never counts, and `HOME="${HOME:-x}"`
# (keep the real value) is not an override.
HOME_OVERRIDE_RE = re.compile(
    r"(?<![\w$.:])(?P<v>" + HOME_VARS + r")=(?!=)(?![\"']?\$\{?(?P=v)\b)"   # shell VAR=, Python kwarg HOME=...
    r"|(?i:\$env:)" + HOME_VARS + r"\s*=(?!=)"                               # PowerShell
    r"""|["']""" + HOME_VARS + r"""["']\s*(?:\]\s*=(?!=)|:)"""                # env['HOME'] = ..., {'HOME': ...}
    r"|\benv\b[^\n;|&]*\s-u\s*" + HOME_VARS + r"\b"                          # env -u HOME
    r"|\b(?:putenv|setdefault|update)\(\s*[\"']?" + HOME_VARS + r"\b",
)
AMP_NEAR_LINES = 15  # an override counts only this close to the amp call
SCRIPT_RUNNERS = frozenset(("python", "python3", "py", "bash", "sh", "node", "bun", "pwsh", "powershell", "deno"))
AMP_SCAN_EXEMPT = frozenset(("test_amp_auth_guard.py", "switchboard-guardrails.py"))
SCRIPT_EXT_RE = re.compile(r"\.(?:py|sh|js|mjs|cjs|ts|ps1)$", re.I)
AMP_FIX = ("Run amp with the real home and point the test at a temp project folder (cwd) instead, or ask the "
           "owner through ask-cos.sh. Never sign in to anything.")


def _amp_secrets_present() -> bool:
    """Amp keeps its key in a file on Windows; macOS may use the keychain, so only Windows is checked."""
    if os.name != "nt":
        return True
    data = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.isfile(os.path.join(data, "amp", "secrets.json"))


def _amp_text_problem(text: str, sign_in: bool = True) -> str | None:
    if sign_in and AMP_SIGN_IN_RE.search(text):
        return "agents never run `amp login` or `amp logout`: Amp's sign-in opens a browser tab in the owner's browser."
    lines = text.splitlines()
    calls = [i for i, line in enumerate(lines) if AMP_CALL_RE.search(line)]
    overrides = [i for i, line in enumerate(lines) if HOME_OVERRIDE_RE.search(line)] if calls else []
    if any(abs(c - o) <= AMP_NEAR_LINES for c in calls for o in overrides):
        return ("amp with an overridden HOME, USERPROFILE, APPDATA, or XDG folder finds no stored key, starts its "
                "device sign-in, and opens a browser tab in the owner's browser.")
    return None


def _scripts_run(command: str, cwd: str) -> list[str]:
    """Script files a command runs through an interpreter, resolved against any `cd` earlier in it."""
    found: list[str] = []
    here = cwd
    for seg in _parse_shell(command):
        while len(seg) > 1 and re.match(r"^\w+=", seg[0]):   # VAR=value bash script.sh
            seg = seg[1:]
        word = _command_word(seg[0])
        if word == "cd" and len(seg) > 1:
            here = _resolve_organize_script(os.path.expandvars(seg[1]), here)
            continue
        if word not in SCRIPT_RUNNERS and not re.match(r"python[\d.]+$", word):
            continue
        for token in seg[1:]:
            if token.startswith("-"):
                continue
            if SCRIPT_EXT_RE.search(token):
                found.append(_resolve_organize_script(os.path.expandvars(token), here))
            break
    return found


def amp_auth_violation(command: str, cwd: str = "") -> str | None:
    for seg in _parse_shell(command):  # tokens, so a commit message that mentions `amp login` stays allowed
        words = [t for t in seg if not re.match(r"^\w+=", t)]
        while words and _command_word(words[0]) in ("env", "timeout", "nohup", "command", "exec", "&") or (words and re.match(r"^-|^\d+[smh]?$", words[0])):
            words = words[1:]
        if len(words) > 1 and _command_word(words[0]) == "amp" and words[1].lower() in ("login", "logout"):
            return "agents never run `amp login` or `amp logout`: Amp's sign-in opens a browser tab in the owner's browser."
    problem = _amp_text_problem(command, sign_in=False)
    if problem:
        return problem
    for path in _scripts_run(command, cwd):
        if os.path.basename(path) in AMP_SCAN_EXEMPT:  # its own tests quote the commands it refuses
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                problem = _amp_text_problem(f.read(400_000))
        except OSError:
            continue
        if problem:
            return f"{os.path.basename(path)} runs " + problem
    if AMP_CALL_RE.search(command) and not _amp_secrets_present():
        return "Amp is signed out on this machine, so any amp call starts a sign-in that opens a browser tab."
    return None


CLONE_FIX = ("Add `--no-hardlinks` (or clone a `file://` URL), or clone from and into folders outside Dropbox "
             "such as %LOCALAPPDATA%\\switchboard. A local clone hard-links every git object, and Dropbox cannot sync a "
             "hard-linked file: it lists each one as 'give Dropbox permission to access it'. "
             "Repair existing links with system/scripts/dropbox_hardlinks.py.")
CLONE_SAFE_FLAGS = {"--no-hardlinks", "--no-local", "--shared", "-s"}
CLONE_LINE_RE = re.compile(r"\bgit\b[^\n]*\bclone\b")
GIT_GLOBAL_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
CLONE_OPTS_WITH_VALUE = {"-o", "--origin", "-b", "--branch", "-u", "--upload-pack", "--reference", "--reference-if-able",
                         "--separate-git-dir", "--depth", "--shallow-since", "--shallow-exclude", "-j", "--jobs",
                         "--template", "-c", "--config", "--filter", "--server-option", "--bundle-uri", "--ref-format"}


CD_WORDS = ("cd", "set-location", "sl", "chdir", "pushd", "push-location")
CLONE_WRAPPERS = ("env", "command", "exec", "nohup", "time", "timeout", "&")


def _norm_path(path: str) -> str:
    """Lower-case forward-slash form with `..` folded; Git Bash /c/Users becomes c:/users."""
    p = os.path.expandvars(os.path.expanduser(path)).replace("\\", "/")
    m = re.match(r"^/([a-zA-Z])(/|$)", p)
    if m:
        p = f"{m.group(1)}:/{p[3:]}"
    p = os.path.normpath(p).replace("\\", "/") if p else p
    return p.rstrip("/").lower()


def dropbox_roots() -> list[str]:
    """Dropbox folders on this machine: SWITCHBOARD_DROPBOX_ROOTS (os.pathsep list) when set, else Dropbox's info.json
    and ~/Dropbox."""
    override = os.environ.get("SWITCHBOARD_DROPBOX_ROOTS")
    if override is not None:
        return [_norm_path(p) for p in override.split(os.pathsep) if p.strip()]
    roots = [os.path.join(os.path.expanduser("~"), "Dropbox")]
    for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA")):
        if not base:
            continue
        try:
            with open(os.path.join(base, "Dropbox", "info.json"), encoding="utf-8") as f:
                info = json.load(f)
            roots += [v["path"] for v in info.values() if isinstance(v, dict) and isinstance(v.get("path"), str)]
        except (OSError, ValueError, AttributeError):
            continue
    return list(dict.fromkeys(_norm_path(r) for r in roots))


def _absolute(path: str, base: str) -> str:
    p = _norm_path(path)
    return p if re.match(r"^(?:[a-z]:/|/)", p) else _norm_path(os.path.join(base or os.getcwd(), path))


def _in_dropbox(path: str, base: str, roots: list[str]) -> bool:
    p = _absolute(path, base)
    return any(p == r or p.startswith(r + "/") for r in roots)


def _unresolved(path: str) -> bool:
    expanded = os.path.expandvars(path)
    return "$" in expanded or bool(re.search(r"%\w+%", expanded))


def _clone_problem(tokens: list[str], cwd: str, roots: list[str]) -> str | None:
    """Why this tokenized `git clone` would hard-link files that Dropbox syncs, or None."""
    words = list(tokens)
    while words and (re.match(r"^\w+=", words[0]) or _command_word(words[0]) in CLONE_WRAPPERS
                     or re.match(r"^-|^\d+(?:\.\d+)?[smhd]?$", words[0])):
        words = words[1:]
    if not words or _command_word(words[0]) != "git":
        return None
    base, i = cwd, 1
    while i < len(words) and words[i].startswith("-"):
        if words[i] == "-C" and i + 1 < len(words):
            base = _absolute(words[i + 1], base)
        i += 2 if words[i] in GIT_GLOBAL_WITH_VALUE else 1
    if i >= len(words) or words[i] != "clone":
        return None
    args, positional, j = words[i + 1:], [], 0
    while j < len(args):
        token = args[j]
        if token.split("=", 1)[0] in CLONE_SAFE_FLAGS or re.match(r"^-[a-zA-Z]*s[a-zA-Z]*$", token):
            return None
        if token == "--":
            positional += args[j + 1:]
            break
        if token.startswith("-"):
            j += 2 if token in CLONE_OPTS_WITH_VALUE else 1
            continue
        positional.append(token)
        j += 1
    if not positional:
        return None
    source = positional[0]
    if re.match(r"^[a-z][\w+.-]*://", source, re.I) or re.match(r"^[\w.-]+@[\w.-]+:", source):
        return None   # a URL or user@host:path; only plain local paths hard-link (file:// does not)
    dest = positional[1] if len(positional) > 1 else re.sub(r"(\.git)?/*$", "", source.replace("\\", "/")).rsplit("/", 1)[-1]
    if _unresolved(source) or _in_dropbox(source, base, roots):
        return f"`git clone {source}` hard-links the source repo's objects, and the source is (or may be) in Dropbox."
    if not _unresolved(dest) and _in_dropbox(dest, base, roots):
        return f"`git clone` into {dest} hard-links its objects inside Dropbox."
    return None


def git_clone_hardlink_violation(command: str, cwd: str = "", roots: list[str] | None = None) -> str | None:
    """A local `git clone` (in the command or a script it runs) that would put hard links where Dropbox syncs."""
    scripts = _scripts_run(command, cwd)
    if "clone" not in command and not scripts:
        return None
    roots = dropbox_roots() if roots is None else roots
    if not roots:
        return None
    here = cwd
    for seg in _parse_shell(ORGANIZE_HEREDOC_RE.sub("", command)):   # text a heredoc writes is not run here
        if seg and _command_word(seg[0]) in CD_WORDS and len(seg) > 1:
            here = _resolve_organize_script(os.path.expandvars(seg[1]), here)
            continue
        problem = _clone_problem(seg, here, roots)
        if problem:
            return problem
    for path in scripts:
        if os.path.basename(path) in CLONE_SCAN_EXEMPT:
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                text = ORGANIZE_HEREDOC_RE.sub("", f.read(400_000))
        except (OSError, ValueError):
            continue
        for line in text.splitlines():
            if not CLONE_LINE_RE.search(line) or line.lstrip().startswith("#"):
                continue
            for seg in _parse_shell(line):
                problem = _clone_problem(seg, here, roots)   # a script runs from the caller's folder
                if problem:
                    return f"{os.path.basename(path)} runs " + problem
    return None


CLONE_SCAN_EXEMPT = {"switchboard-guardrails.py", "test_dropbox_hardlink_guard.py"}


def _split_unquoted(text: str, separators: tuple[str, ...] = ("&&", "||", ";", "\n")) -> list[str]:
    """Split where a separator sits outside quotes, so a commit message holding `; env;` stays one statement."""
    parts: list[str] = []
    buffer: list[str] = []
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            quote = "" if ch == quote else quote
            buffer.append(ch)
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            buffer.append(ch)
            i += 1
            continue
        sep = next((s for s in separators if text.startswith(s, i)), None)
        if sep:
            parts.append("".join(buffer))
            buffer = []
            i += len(sep)
        else:
            buffer.append(ch)
            i += 1
    parts.append("".join(buffer))
    return [p.strip() for p in parts if p.strip()]


def _shell_payload(rest: list[str]) -> str | None:
    """What a shell was told to run, past any flags in front of -c. None when it runs a script file."""
    for i, token in enumerate(rest):
        if re.match(r"^(?:-\w*c|-c(?:ommand)?|/c)$", token, re.I):
            return " ".join(rest[i + 1:])
        if not token.startswith(("-", "/")):
            return None
    return None


def env_dump_violation(command: str, depth: int = 0) -> str | None:
    """Why this command would print secret values from the environment, or None. A names-only view is fine."""
    if not ENV_HINT_RE.search(command):
        return None
    flat = re.sub(r"[\\`]\r?\n\s*", " ", command)
    if INTERPRETER_RE.search(flat) and (ENV_INLINE_DUMP_RE.search(flat) or (ENV_INLINE_PRINT_RE.search(flat) and ENV_INLINE_SECRET_RE.search(flat))):
        return "this prints a secret from the environment."
    for statement in _split_unquoted(ORGANIZE_HEREDOC_RE.sub("", flat)):
        if ENV_NAMES_ONLY_RE.search(statement):
            continue
        stages = _split_unquoted(statement, ("|",))
        first = ENV_REDIRECT_RE.sub("", stages[0]).strip()
        first = first.lstrip("(").rstrip(")").strip()
        parsed = _parse_shell(first)
        tokens = parsed[0] if parsed else []
        start = 0
        while start < len(tokens) and re.match(r"^\w+=", tokens[start]):
            start += 1
        tokens = tokens[start:]
        if not tokens:
            continue
        word, rest = _command_word(tokens[0]), tokens[1:]
        if word in ORGANIZE_SHELLS and depth < 3:
            payload = _shell_payload(rest)
            if payload is not None:
                problem = env_dump_violation(payload, depth + 1)
                if problem:
                    return problem
                continue
        if ENV_DUMP_RE.match(first):
            narrowed = len(stages) > 1 and ENV_NARROWING_GREP_RE.match(stages[1]) and not ENV_SECRETISH_RE.search(stages[1])
            if not narrowed:
                return "this prints every environment variable with its value."
            continue
        if word == "wmux" and rest[:1] == ["token"] or word in ("wmux.cmd",) and rest[:1] == ["token"]:
            return "this prints the wmux pipe token."
        if word in ENV_READERS and any(WMUX_TOKEN_FILE_RE.search(t) for t in rest):
            return "this prints the wmux pipe token."
        if word in ORGANIZE_READ_ONLY - ENV_PRINTERS - ENV_READERS or word in ("git", "gh"):
            continue
        if word in ENV_PRINTERS and any(ENV_SECRET_VAR_RE.search(t) for t in rest):
            return "this prints a secret from the environment."
        if word == "printenv" and any(re.fullmatch(ENV_SECRET_NAME, t, re.I) and not re.search(r"MAX_|TOKENS", t, re.I) for t in rest):
            return "this prints a secret from the environment."
        if len(tokens) == 1 and ENV_SECRET_VAR_RE.fullmatch(tokens[0]):
            return "this prints a secret from the environment."
        if word in ENV_READERS and any(re.fullmatch(rf"env:{ENV_SECRET_NAME}", t, re.I) for t in rest):
            return "this prints a secret from the environment."
        if ENV_PS_INLINE_RE.search(statement):
            return "this prints a secret from the environment."
    return None

# Rule 11: the paid Gemini key is used only through system/scripts/gemini-run.sh, which caps spending
# (system/scripts/gemini_budget.py) and keeps the key out of argv, logs, and model tools (rt-f326dcd62574).
# Each also matches the 8.3 short names a Windows shell accepts for the same file (switchboard~1, GEMINI~1.TXT; rt-2da6001bf910).
GEMINI_KEY_FILE_RE = re.compile(r"gemini-api-key\.txt|gemini~\d+\.txt", re.I)
SECRETS_DIR_RE = re.compile(r"(?:\.switchboard|switchboard~\d+)[\\/]+secrets", re.I)
SWITCHBOARD_HOME_DIR_RE = re.compile(r"(?:\.switchboard|switchboard~\d+)(?:[\\/]+secrets)?[\\/]*$", re.I)
GEMINI_KEY_VAR_RE = re.compile(r"\b(?:GEMINI_API_KEY|GOOGLE_API_KEY)\b")
GEMINI_API_HOST_RE = re.compile(r"generativelanguage\.googleapis\.com", re.I)
GEMINI_EXISTENCE_WORDS = {"test", "[", "[[", "ls", "stat", "test-path", "dir", "wc"}
GEMINI_CODE_SEARCH_WORDS = {"grep", "rg", "git", "select-string", "sls", "findstr"}
GEMINI_RECURSIVE_WORDS = GEMINI_CODE_SEARCH_WORDS | {"find", "get-childitem", "gci", "tree", "du"}
GEMINI_CLI_WORDS = {"gemini", "gemini.cmd", "gemini.ps1"}
GEMINI_CLI_OK_ARGS = {"--version", "-v", "--help", "-h"}
GEMINI_PREFIX_WORDS = {"&", "env", "time", "nohup", "command", "exec", "sudo", "winpty", "xargs", "nice", "stdbuf",
                       "start", "start-process", "call", "npx", "pnpx", "bunx", "node", "node.exe"}
GEMINI_SHELL_WORDS = {"bash", "sh", "zsh", "dash", "pwsh", "powershell", "cmd"}
GEMINI_FIX = ("Use the wrapper: `bash system/scripts/gemini-run.sh -m <model> -p \"<prompt>\"` from the switchboard repo. "
              "It reads the key itself, never shows it, enforces the spending cap in system/config/gemini-budget.json, "
              "and records each call in local/gemini-usage/. `bash system/scripts/gemini-run.sh doctor` shows the setup.")


def _gemini_words(segment: str) -> list[str]:
    words = [w.strip("\"'`()") for w in segment.split()]
    words = [w for w in words if w]
    while words:
        head = words[0].lower()
        if re.match(r"^\$?(?:env:)?\w+=", words[0]):  # leading VAR=value assignments
            words.pop(0)
        elif head == "timeout":  # timeout [-k N] [--kill-after=N] [-s SIG] DURATION
            words.pop(0)
            while words and words[0].startswith("-"):
                flag = words.pop(0)
                if flag in ("-k", "-s", "--signal", "--kill-after") and words:
                    words.pop(0)
            if words and re.match(r"^\d", words[0]):
                words.pop(0)
        elif _command_word(head) in GEMINI_PREFIX_WORDS and len(words) > 1 and not words[1].startswith("-c"):
            words.pop(0)
            while words and words[0].startswith("-") and words[0] not in ("-p", "--prompt"):
                words.pop(0)
        else:
            break
    return words


def _shell_payloads(words: list[str]) -> list[str]:
    """The script text of `bash -c '...'`, `pwsh -Command ...`, `cmd /c ...`."""
    if not words or _command_word(words[0]) not in GEMINI_SHELL_WORDS:
        return []
    for i, w in enumerate(words[1:], start=1):
        if w.lower() in ("-c", "-command", "/c", "/k", "-encodedcommand"):
            return [" ".join(words[i + 1:])]
    return []


def gemini_key_violation(command: str, depth: int = 0) -> str | None:
    if GEMINI_API_HOST_RE.search(command):
        return "switchboard calls the Gemini API only through the wrapper, never with curl or a script of its own."
    if re.search(r"@google[\\/]gemini-cli|gemini-cli[\\/]+bundle", command, re.I):
        return "agents run Gemini only through system/scripts/gemini-run.sh, which applies the spending cap and tool policy."
    for segment in command_segments(command):
        raw_words = [w.strip("\"'`()") for w in segment.split() if w.strip("\"'`()")]
        words = _gemini_words(segment)
        if not words:
            continue
        word = _command_word(words[0])
        wrapper = any(w.endswith("gemini-run.sh") for w in words[:2])
        if depth < 3:
            for payload in _shell_payloads(words):
                problem = gemini_key_violation(payload, depth + 1)
                if problem:
                    return problem
        # The key file by name (outside a code search of the repo), or a wildcard or whole-folder read of the
        # secrets folder. Other files there are refused by the plugin's secrets gate (hooks/secrets-gate.ts).
        names_file = bool(GEMINI_KEY_FILE_RE.search(segment)) and (
            word not in GEMINI_CODE_SEARCH_WORDS or bool(SECRETS_DIR_RE.search(segment)))
        names_file = names_file or any(
            SECRETS_DIR_RE.search(w) and (re.search(r"[*?\[]", w) or re.search(r"secrets[\\/]*$", w))
            for w in raw_words[1:])
        if names_file and not (word in GEMINI_EXISTENCE_WORDS and "<" not in segment):
            return "the Gemini key file is read only by system/scripts/gemini-run.sh."
        if word in GEMINI_RECURSIVE_WORDS and any(SWITCHBOARD_HOME_DIR_RE.search(w) for w in raw_words[1:]):
            return "a search across ~/.switchboard would read the Gemini key file; search a named file instead."
        if GEMINI_KEY_VAR_RE.search(segment) and word not in GEMINI_CODE_SEARCH_WORDS and not wrapper:
            return "GEMINI_API_KEY is set and read only inside system/scripts/gemini-run.sh."
        cli_args = {w.lower() for w in words[1:]}
        if word in GEMINI_CLI_WORDS and not (cli_args and cli_args <= GEMINI_CLI_OK_ARGS):
            return "agents run Gemini only through system/scripts/gemini-run.sh, which applies the spending cap and tool policy."
    return None


def gemini_key_read_decision(tool: str, tool_input: dict) -> dict | None:
    """Read and Grep: the key file, and a Grep across ~/.switchboard or its secrets folder. The harness routes Read and
    Grep here only if a matcher names them; the native deny rule in .claude/settings.json covers them normally."""
    if tool not in ("Read", "Grep"):
        return None
    paths = [str(tool_input.get(k) or "") for k in ("file_path", "path", "glob")]
    switchboard_folder = tool == "Grep" and bool(SWITCHBOARD_HOME_DIR_RE.search(paths[1]))
    if switchboard_folder or any(GEMINI_KEY_FILE_RE.search(p) for p in paths):
        return deny(f"Blocked by switchboard-guardrails: the Gemini key file is read only by system/scripts/gemini-run.sh. {GEMINI_FIX}")
    return None


def sensitive_read_decision(tool: str, tool_input: dict, cwd: str) -> dict | None:
    """The environment read guard for the shell tools. Reading files in Downloads is allowed."""
    if tool in ("Bash", "PowerShell"):
        command = tool_input.get("command")
        if isinstance(command, str):
            problem = gemini_key_violation(command)
            if problem:
                return deny(f"Blocked by switchboard-guardrails: {problem} {GEMINI_FIX}")
            problem = env_dump_violation(command)
            if problem:
                return deny(f"Blocked by switchboard-guardrails: {problem} {ENV_FIX}")
    return gemini_key_read_decision(tool, tool_input)


# Rule 12: only the owner saves, changes or deletes a switchboard-* credential (Windows Credential Manager). Two
# copies of one key, one in each Windows credential store, once left Windows serving the stale one; so agents and
# scripts only read these entries, through low_risk_secrets.get(), and the owner saves each with one cmdkey line.
# low_risk_secrets.py is the one sanctioned writer (its own migrate and set commands, run by the owner).
SWITCHBOARD_CRED_TARGET_RE = re.compile(r"switchboard-(?:[a-z0-9][\w.-]*|\*)", re.I)
# Its own tests too: they make a real-API round trip on a throwaway target outside switchboard-*.
SWITCHBOARD_CRED_WRITER_FILES = frozenset(("low_risk_secrets.py", "test_low_risk_secrets.py"))
CF_KEY_WRITER_RE = re.compile(
    r"CredWrite|CredDelete|CredRename|New-StoredCredential|Remove-StoredCredential|set_password|delete_password"
    r"|PasswordVault|Add-Credential|Set-Secret|[\"']cmdkey(?:\.exe)?[\"']", re.I)
# One or two slashes: Git Bash needs //generic so it does not turn /generic into a path.
CF_KEY_SAVE_ARG_RE = re.compile(r"^/{1,2}(?:generic|add|delete|ras|smartcard)\b", re.I)
CF_KEY_SCAN_EXEMPT = frozenset(("switchboard-guardrails.py",))
CF_KEY_WRAPPERS = {"env", "timeout", "nohup", "command", "exec", "time", "&", "sudo", "winpty"}
# Words whose arguments are code that runs: a shell or interpreter given inline code, or an evaluator.
CF_KEY_INLINE_FLAGS = {"-c", "-e", "-command", "/c", "//c", "/k", "//k", "-encodedcommand", "-ec"}
CF_KEY_SHELLS = {"bash", "sh", "zsh", "dash", "pwsh", "powershell", "cmd", "python", "python3", "py", "node", "bun",
                 "deno", "ruby", "perl", "wsl"}
CF_KEY_EVALUATORS = {"iex", "invoke-expression", "start-process", "saps", "start", "invoke-command", "icm"}
CF_KEY_HEREDOC_RE = re.compile(r"<<-?[ \t]*[\"']?(\w+)[\"']?([^\n]*)\n(.*?)\n[ \t]*\1[ \t]*(?=\n|$)", re.S)
CF_KEY_WORD_RE = re.compile(r"[^\s'\"`(),;{}\[\]]+")
CF_KEY_FIX = ("Only the owner saves Switchboard credentials, with the one line "
              "`python3 system/scripts/low_risk_secrets.py add-command <name>` prints, such as "
              "`cmdkey /generic:switchboard-weather-api /user:weather-api /pass` (it prompts for the value), run in "
              "their own PowerShell. Send just that line through ask-cos.sh; scripts read the values through "
              "low_risk_secrets.get() and never save them.")


def _cf_cmdkey_saves(text: str, target_re: re.Pattern = SWITCHBOARD_CRED_TARGET_RE) -> bool:
    """A cmdkey call in text that adds, saves, or deletes a switchboard-* credential."""
    words = CF_KEY_WORD_RE.findall(text)
    for i, word in enumerate(words):
        if re.sub(r"\.exe$", "", word.replace("\\", "/").rsplit("/", 1)[-1].lower()) != "cmdkey":
            continue
        for arg in words[i + 1:i + 6]:
            if CF_KEY_SAVE_ARG_RE.match(arg) and target_re.search(arg):
                return True
    return False


def _cf_code_problem(code: str, target_re: re.Pattern = SWITCHBOARD_CRED_TARGET_RE) -> str | None:
    if _cf_cmdkey_saves(code, target_re):
        return "agents never save, change, or delete a switchboard-* credential."
    if target_re.search(code) and CF_KEY_WRITER_RE.search(code):
        return "this code writes a switchboard-* credential; agents never save, change, or delete those."
    return None


def _cf_inline_code(seg: list[str]) -> str | None:
    """The code a command runs inline (cmdkey itself, `bash -c`, `pwsh -Command`, `cmd //c`, iex), else None.
    Arguments to any other command (a commit message, a report line) are text, never code."""
    words = [w for w in seg if not re.match(r"^\w+=", w)]
    while words and (_command_word(words[0]) in CF_KEY_WRAPPERS or re.match(r"^-|^\d+[smh]?$", words[0])):
        words = words[1:]
    if not words:
        return None
    word = re.sub(r"\.exe$", "", _command_word(words[0]))
    if word == "cmdkey":
        return " ".join(words)
    if word in CF_KEY_EVALUATORS:
        return " ".join(words[1:])
    if word in CF_KEY_SHELLS or re.match(r"python[\d.]+$", word):
        rest = words[1:]
        for i, arg in enumerate(rest):
            if arg.lower() in CF_KEY_INLINE_FLAGS:
                return " ".join(rest[i + 1:])
        if word in ("pwsh", "powershell") and rest and not any(a.lower() in ("-file", "-f") for a in rest):
            first = next((a for a in rest if not a.startswith("-")), "")
            if first and not first.lower().endswith(".ps1"):
                return " ".join(rest)
    return None


def credential_write_violation(command: str, cwd: str = "") -> str | None:
    if "cmdkey" not in command.lower() and not SWITCHBOARD_CRED_TARGET_RE.search(command) and not _scripts_run(command, cwd):
        return None
    heredocs = []

    def keep_head(match: re.Match) -> str:
        heredocs.append((command[:match.start()].rsplit("\n", 1)[-1], match.group(3)))
        return match.group(2)
    outer = CF_KEY_HEREDOC_RE.sub(keep_head, command)
    try:
        segments = _parse_shell(outer)
    except Exception:  # noqa: BLE001 - an unparsable command is checked as plain words
        segments = [outer.split()]
    for seg in segments:
        code = _cf_inline_code(seg)
        problem = _cf_code_problem(code) if code else None
        if problem:
            return problem
    for head, body in heredocs:  # `python - <<EOF ... EOF` runs its body; `cat > notes.md <<EOF` does not
        head_words = _parse_shell(head)[-1:] or [[]]
        word = re.sub(r"\.exe$", "", _command_word(head_words[0][0])) if head_words[0] else ""
        if word in CF_KEY_SHELLS or word in CF_KEY_EVALUATORS or re.match(r"python[\d.]+$", word):
            problem = _cf_code_problem(body)
            if problem:
                return problem
    for path in _scripts_run(command, cwd):
        if os.path.basename(path) in CF_KEY_SCAN_EXEMPT or os.path.basename(path).startswith("test_credential_write"):
            continue  # the guard and its tests quote the writers they refuse
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                text = f.read(400_000)
        except OSError:
            continue
        # A script file quotes the owner's cmdkey line in help text and messages, so only a real writer call next to
        # a switchboard-* name counts. low_risk_secrets.py is the one sanctioned writer.
        problem = None
        if os.path.basename(path) not in SWITCHBOARD_CRED_WRITER_FILES and \
                SWITCHBOARD_CRED_TARGET_RE.search(text) and CF_KEY_WRITER_RE.search(text):
            problem = "this script writes a switchboard-* credential; agents never save, change, or delete those."
        if problem:
            return f"{os.path.basename(path)}: {problem}"
    return None




# Shell-reading helpers rule 15 and rule 2 share: command words, write forms, heredocs and $(...).
SHELL_WRITE_WORDS = {"cp", "mv", "rm", "del", "erase", "copy", "move", "ren", "rename", "tee", "dd", "truncate",
                     "install", "ln", "mklink", "robocopy", "xcopy", "set-content", "sc", "add-content", "ac",
                     "out-file", "copy-item", "cpi", "move-item", "mi", "remove-item", "ri", "rmdir", "rd", "new-item",
                     "ni", "rename-item", "rni", "clear-content", "clc", "set-itemproperty", "unlink", "shred"}
SHELL_WRITE_TOKEN_RE = re.compile(r"(?<![-=<])>{1,2}|::(?:Write|Append|Copy|Move|Delete|Replace|Create|Open)\w*", re.I)
CODE_WRITE_RE = re.compile(r"Set-Content|Out-File|Add-Content|Copy-Item|Move-Item|Remove-Item|New-Item|"
                           r"write_text|write_bytes|open\([^)]*['\"][wa+]|os\.(?:replace|rename|remove|unlink)|"
                           r"shutil\.(?:copy|move)|writeFile|::Write|::Copy|::Move|[^-<>=]>{1,2}\s*\S", re.I)
POSIX_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
PS_SHELLS = {"pwsh", "powershell"}
CODE_RUNNERS = {"python", "python3", "py", "node", "bun", "deno", "ruby", "perl"}
CMD_PREFIX_WORDS = {"env", "sudo", "nohup", "command", "exec", "call", "time", "&", ".", "!", "xargs", "nice", "doas"}
RUN_SCRIPT_EXT_RE = re.compile(r"\.(?:py|sh|bash|js|mjs|cjs|ts|ps1|psm1|cmd|bat)$", re.I)


def _inner_commands(text: str) -> list[str]:
    """Command text inside $(...) and backticks, which runs even inside a quoted argument."""
    return re.findall(r"\$\(([^()]*)\)", text) + re.findall(r"`([^`\n]+)`", text)


def _is_code_runner(word: str) -> bool:
    return word in CODE_RUNNERS or bool(re.match(r"python[\d.]+$", word))


def _split_heredocs(text: str) -> tuple[str, list[tuple[str, str]]]:
    """The command with heredoc bodies taken out, plus (introducing line, body) pairs. Here-strings become one token."""
    text = re.sub(r"@(['\"])\r?\n(.*?)\r?\n\1@", lambda m: "'" + re.sub(r"[\s'\"]+", " ", m.group(2)) + "'", text, flags=re.S)
    lines, out, bodies, i = text.split("\n"), [], [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        m = None if "<<<" in line else re.search(r"<<-?\s*(['\"]?)([\w.-]+)\1", line)
        if m:
            body, i = [], i + 1
            while i < len(lines) and lines[i].strip() != m.group(2):
                body.append(lines[i])
                i += 1
            bodies.append((line, "\n".join(body)))
        i += 1
    return "\n".join(out), bodies


# Rule 15: asks are answered by the owner, never by a worker (rt-9ec7257b48de; security review of the phone inbox,
# 2026-12-07, rt-aa399c98c903: "a worker can already answer its own ask"). A worker that ran the reply path would
# turn its own question, or another task's, into the owner's answer: a steer, a recorded decision, an answered
# question, a CoS Review reply, an inbox code or a phone inbox pairing. Only CoS, Launchpad and the paired phone do
# those. Read-only forms stay open to workers (`inbox.py list` and `json`, `inbox_server.py status`, `devices` and
# `render`, any `--help`). Script files a worker runs, inline code and heredocs are checked too.
OWNER_ANSWER_SCRIPTS = {
    "cos_review_reply.py": None,                       # every run answers an item
    # cap-decide: CoS's call past a limit cap: a worker never decides its own or another's cap.
    "dispatch.py": {"decide", "steer", "decision", "cap-decide"},
    "ask_cos.py": {"answered"},
    "inbox.py": {"answer", "done", "dismiss"},   # done/dismiss close the owner's own follow-up steps (rt-0e76a278cda6)
    "inbox_server.py": {"pair", "serve", "ensure", "revoke"},
    "cos-ack.sh": {"--rule"},
    # The owner's force-push grant (rt-a798f62b6aa6) is the owner's yes: dispatch.py writes it from CoS's steer line,
    # and a worker never writes one.
    "force_push_grant.py": {"grant"},
}
OWNER_ANSWER_CODE_RE = re.compile(
    r"force_push_grant(?:\.py)?[\"',\s]+grant\b|\b(?:write_grant|grant_from_steer)\s*\(|"
    r"\bforce_push_grant\s*\.\s*save\s*\(|\bfrom\s+force_push_grant\s+import\b[^\n]*\b(?:save|write_grant)\b|"
    r"cos_review_reply(?:\.py)?\b|router-dispatch\.sh[^\n]*--steer\b|dispatch\.py[\"',\s]+(?:cap-decide|decide|steer)\b|[\"']cap-decide[\"'][\s\S]{0,400}?\bdispatch\s*\.\s*main\s*\(|"
    r"\bdispatch\s*\.\s*(?:command_cap_decide|_cap_decide|cap_narrow|settle_cap)\s*\(|"
    r"ask_cos\.py[\"',\s]+answered\b|inbox\.py[\"',\s]+(?:answer|done|dismiss)\b|inbox_server(?:\.py)?[\"',\s]+(?:pair|serve|ensure|revoke)\b|"
    r"\binbox\.(?:deliver|command_answer|dismiss|command_done)\s*\(|\binbox_server\.(?:pair|serve|issue_code|Handler)\b|"
    r"\bmark_worker_question_answered\s*\(|\bcommand_answered\s*\(|:9791\b|\.ts\.net:8443\b|"
    # A dialog in the CoS pane is answered only by the owner's tap (security review: a worker could call the
    # dialog module's answer path and approve whatever CoS holds, a guardrail ask included).
    r"\bcos_dialog\s*\.\s*(?:answer|deliver_item)\s*\(|\bfrom\s+cos_dialog\s+import\b[^\n]*\b(?:answer|deliver_item)\b", re.I)
OWNER_ANSWER_SCAN_EXEMPT = frozenset((
    "switchboard-guardrails.py", "inbox.py", "inbox_server.py", "cos_review_reply.py", "dispatch.py", "ask_cos.py",
    "router-dispatch.sh", "cos-ack.sh", "test_inbox.py", "test_inbox_server.py", "test_owner_answer_guard.py",
    "test_dispatch.py", "test_cos_review_reply.py", "test_ask_cos.py", "report-to-cos.sh", "ask-cos.sh",
    "owner_browser.py", "test_owner_browser.py", "force_push_grant.py", "test_force_push_guard.py",
    # The dialog tests drive the answer path against a fake pane, under SWITCHBOARD_TEST_SANDBOX=1 only. The phone
    # feed module and its test name the feed folder.
    "test_cos_dialog.py", "phone_feed.py", "test_phone_feed.py"))
# The grant module under another name (`import force_push_grant as f` ... `f.save(...)`): importing it and calling a
# writer, in one piece of code, is writing a grant.
GRANT_IMPORT_RE = re.compile(r"\bimport\s+force_push_grant\b|"
                             r"\bfrom\s+force_push_grant\s+import\b|"
                             r"import_module\(\s*[\"']force_push_grant|"
                             r"spec_from_file_location\([^)]*force_push_grant", re.I)
GRANT_WRITER_CALL_RE = re.compile(r"\.\s*(?:save|write_grant|grant_from_steer)\s*\(|\b(?:save|write_grant|grant_from_steer)\s*\(")
# cos_dialog under another name (`import cos_dialog as d`, or by import_module) followed by its answer path.
DIALOG_IMPORT_RE = re.compile(r"\bimport\s+cos_dialog\b|import_module\(\s*[\"']cos_dialog|"
                              r"spec_from_file_location\([^)]*cos_dialog", re.I)
DIALOG_ANSWER_CALL_RE = re.compile(r"\.\s*(?:answer|deliver_item)\s*\(|\bgetattr\s*\([^)]*[\"'](?:answer|deliver_item)[\"']")


def _owner_code(text: str):
    """Code (or a command) that answers in the owner's name: rule 15's patterns, or the grant module's writers."""
    found = OWNER_ANSWER_CODE_RE.search(text)
    if found:
        return found
    return (GRANT_IMPORT_RE.search(text) and GRANT_WRITER_CALL_RE.search(text)) or \
        (DIALOG_IMPORT_RE.search(text) and DIALOG_ANSWER_CALL_RE.search(text))


# The private folder by its path, in pieces (os.path.join(..., "switchboard", "inbox")), or by its two file names.
# The phone feed's stored notifications too (security review): other people's message text, never an agent's to
# read. Only phone_feed.py's own verbs (summary, health, purge) print counts from it.
INBOX_PRIVATE_RE = re.compile(r"switchboard[\\/]+inbox(?:[\\/]|\b)|switchboard[\"']?\s*[,+]\s*[\"']?inbox\b|"
                              r"\binbox[\"']?\s*[,+/\\]+\s*[\"']?(?:devices|pairing)\.json\b|"
                              r"phone-feed\b|\bphone_feed\s*\.\s*(?:folder|_load_counts)\s*\(|"
                              r"\bfrom\s+phone_feed\s+import\b[^\n]*\bfolder\b", re.I)
# Interpreter options that take the next word as their value, so that word is not the script.
OPTION_VALUES = {"-x", "-w", "-o", "--opt-level", "-r", "--require", "--import", "--loader", "-i", "--config"}
NET_WORDS = {"curl", "wget", "invoke-webrequest", "iwr", "invoke-restmethod", "irm", "http", "xh"}
OWNER_ANSWER_FIX = ("Asks are answered by the owner, through CoS, Launchpad or the paired phone inbox. A worker asks "
                    "with ask-cos.sh and keeps working on its default; it never steers, decides or answers a task, "
                    "its own included, and never pairs or drives the phone inbox.")


def _owner_answer_tokens(seg: list[str], depth: int, scripts: list[str], here: str) -> str | None:
    i = 0
    while i < len(seg) and (re.match(r"^\w+=", seg[i]) or _command_word(seg[i]) in CMD_PREFIX_WORDS):
        i += 1
    seg = seg[i:]
    if not seg:
        return None
    word, args = _command_word(seg[0]), seg[1:]
    lower = [a.lower() for a in args]
    if word in ("git", "report-to-cos.sh", "ask-cos.sh"):
        return None
    if any(INBOX_PRIVATE_RE.search(a) for a in seg):
        return ("the phone inbox's pairing files and the phone feed's stored notifications are the inbox server's "
                "alone; agents never read or change them (phone_feed.py summary prints the counts).")
    if word in ("echo", "printf", "grep", "rg", "cat", "head", "tail", "less", "select-string", "sls", "write-host",
                "write-output"):
        return None
    payload = ""
    if word == "cmd" and any(t in ("/c", "/k") for t in lower):
        payload = " ".join(args[lower.index("/c" if "/c" in lower else "/k") + 1:])
    elif word in POSIX_SHELLS and "-c" in lower:
        payload = " ".join(args[lower.index("-c") + 1:])
    elif word in PS_SHELLS:
        for k, t in enumerate(lower):
            if t in ("-c", "-command", "-cmd") and k + 1 < len(args):
                payload = " ".join(args[k + 1:])
                break
            if t in ("-e", "-ec", "-enc", "-encodedcommand"):
                return "an encoded PowerShell command can't be checked; run it in plain text."
    elif word in ("invoke-expression", "iex", "eval", "invoke-command", "icm", "start-process", "saps", "start", "xargs"):
        payload = " ".join(a for a in args if not a.startswith("-"))
    if payload:
        return _owner_answer_command(payload, depth + 1, scripts, here)
    # Input redirected into a shell or interpreter (`bash < x.sh`, `python <x.py`), or a sourced file.
    for k, t in enumerate(args):
        if t == "<" and k + 1 < len(args):
            scripts.append(_resolve_organize_script(os.path.expandvars(args[k + 1]), here))
        elif t.startswith("<") and len(t) > 1 and not t.startswith("<<"):
            scripts.append(_resolve_organize_script(os.path.expandvars(t[1:]), here))
    if word == "source" and args:
        scripts.append(_resolve_organize_script(os.path.expandvars(args[0]), here))
    if _is_code_runner(word):
        for k, t in enumerate(lower):
            if t in ("-c", "-e", "--eval", "-p") and k + 1 < len(args):
                return "this code answers an ask in the owner's name." if _owner_code(args[k + 1]) else None
    if word in NET_WORDS and any(re.search(r":9791\b|\.ts\.net:8443\b", a) for a in args):
        return "the phone inbox answers only the owner's paired phone."
    # The program: the command word itself, or the script an interpreter runs.
    program, rest = word, args
    if word in SCRIPT_RUNNERS or _is_code_runner(word) or word == "uv":
        k = 0
        while k < len(args) and (args[k].startswith("-") or args[k] == "<") and args[k].lower() not in ("-m",):
            k += 2 if args[k].lower() in OPTION_VALUES or args[k] == "<" else 1
        if k < len(args) and args[k].lower() == "-m" and k + 1 < len(args):
            program, rest = args[k + 1].split(".")[-1] + ".py", args[k + 2:]
        elif k < len(args):
            program, rest = _command_word(args[k]), args[k + 1:]
            if RUN_SCRIPT_EXT_RE.search(args[k]):
                scripts.append(_resolve_organize_script(os.path.expandvars(args[k]), here))
    elif RUN_SCRIPT_EXT_RE.search(seg[0]):
        scripts.append(_resolve_organize_script(os.path.expandvars(seg[0]), here))
    rest_lower = [a.lower() for a in rest]
    if any(a in ("-h", "--help") for a in rest_lower) and len(rest_lower) <= 2:
        return None
    if program == "router-dispatch.sh" and "--steer" in rest_lower:
        return "`router-dispatch.sh --steer` answers a task in the owner's name."
    if program in OWNER_ANSWER_SCRIPTS:
        verbs = OWNER_ANSWER_SCRIPTS[program]
        if verbs is None:
            return f"`{program}` answers an ask in the owner's name."
        if program == "cos-ack.sh":
            if any(a == "--rule" or a.startswith("--rule=") for a in rest_lower):
                return "`cos-ack.sh --rule` records a ruling in the owner's name."
            return None
        first = next((a for a in rest_lower if not a.startswith("-")), "")
        if first in verbs:
            return f"`{program} {first}` answers an ask in the owner's name."
    return None


def _owner_answer_command(command: str, depth: int = 0, scripts: list[str] | None = None, here: str = "") -> str | None:
    if depth > 5:
        return "this command nests too deep to check; run it in plain text."
    scripts = scripts if scripts is not None else []
    text, bodies = _split_heredocs(command)
    for intro, body in bodies:
        first = next(iter(_parse_shell(intro)), [""])
        word = _command_word(next((t for t in first if not re.match(r"^\w+=", t)), ""))
        if (word in POSIX_SHELLS or word in PS_SHELLS or _is_code_runner(word)) and _owner_code(body):
            return "this script answers an ask in the owner's name."
    for inner in _inner_commands(text):
        problem = _owner_answer_command(inner, depth + 1, scripts, here)
        if problem:
            return problem
    segments = _parse_shell(text)
    for seg in segments:
        if _command_word(seg[0]) == "cd" and len(seg) > 1:
            here = _resolve_organize_script(os.path.expandvars(seg[1]), here)
            continue
        # A shell or interpreter reading commands from a pipe (`echo '...' | bash`, `bash -s`, `python -`): what it
        # runs is somewhere in this command line, so the whole line is checked.
        rest = [t for t in seg if not re.match(r"^\w+=", t)]
        word = _command_word(rest[0]) if rest else ""
        if (word in POSIX_SHELLS or word in PS_SHELLS or _is_code_runner(word)) and \
                all(t.startswith("-") for t in rest[1:]) and "|" in text and \
                _owner_code(" ".join(text.split())):
            return "this command pipes code that answers an ask into a shell."
        problem = _owner_answer_tokens(seg, depth, scripts, here)
        if problem:
            return problem
    return None


# A worker's own dispatch or steer carrying the owner's grant line (code review, rt-e53e98e5b7be): dispatch.py writes
# a force-push grant from that line, so a worker must never be the one to send it, whatever --origin it claims.
GRANT_DISPATCH_RE = re.compile(r"router-dispatch|dispatch\.py|owner_tabs\.py", re.I)
GRANT_LINE_ANY_RE = re.compile(r"force[- ]?push[- ]grant\s*:", re.I)
# A worker clearing its own markers (code review, second pass): the grant writers, and other rules, tell a worker from
# CoS by them, and a command that unsets them and changes folder looks like CoS to every check inside the process.
# The hook's own environment keeps them, so the refusal lives here. Scripts switchboard ships that clear them for a child
# (report-to-cos.sh) do so inside the script, out of this check's sight.
_MARKER = r"(?:SWITCHBOARD_WORKER\w*|SWITCHBOARD_WORKTREE)"
WORKER_ENV_STRIP_RE = re.compile(
    r"\benv\b[^\n;|&]*\s(?:-u\s*|--unset[= ])" + _MARKER + r"\b"           # env -u SWITCHBOARD_WORKTREE
    r"|\benv\s+(?:-[a-z]*i\b|--ignore-environment\b|-\s)"                     # env -i: everything goes
    r"|\bunset\s+[^\n;|&]*\b" + _MARKER + r"\b"                                # unset SWITCHBOARD_WORKER_ID
    r"|(?:^|[\s;&|(])" + _MARKER + r"=(?=\s|$|[;&|)]|''|\"\")"                  # SWITCHBOARD_WORKTREE= cmd
    r"|\b(?:remove-item|ri|rm|del|erase|clear-item|clv|set-item|si)\b[^\n;|]*\benv:\\?" + _MARKER + r"\b"
    r"|\$env:" + _MARKER + r"\s*=(?!=)"                                         # $env:SWITCHBOARD_WORKTREE = $null
    r"|setenvironmentvariable\s*\(\s*['\"]" + _MARKER + r"['\"]"              # [Environment]::SetEnvironmentVariable
    r"|\bpop\s*\(\s*['\"]" + _MARKER + r"['\"]|\bdel\s+os\.environ\s*\[\s*['\"]" + _MARKER,  # os.environ.pop / del
    re.I)


def owner_answer_violation(command: str, cwd: str = "") -> str | None:
    if not _worker_session(cwd):
        return None
    if WORKER_ENV_STRIP_RE.search(command):
        return ("a worker cannot clear its own worker markers (SWITCHBOARD_WORKER_*, SWITCHBOARD_WORKTREE): switchboard tells a worker "
                "from CoS by them. Run the command with them in place.")
    unquoted = re.sub(r"[\"'`\\]", "", command)   # `Force-push gr''ant:` is the same line
    if GRANT_DISPATCH_RE.search(command) and GRANT_LINE_ANY_RE.search(unquoted):
        return ("a worker cannot send a dispatch or steer with a `Force-push grant:` line; only CoS writes that "
                "line, after the owner's yes. Ask through ask-cos.sh instead.")
    scripts: list[str] = []
    problem = _owner_answer_command(command, 0, scripts, cwd)
    if problem:
        return problem
    for path in scripts[:12]:
        name = os.path.basename(path)
        if name in OWNER_ANSWER_SCAN_EXEMPT:
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                text = f.read(400_000)
        except OSError:
            continue
        code = "\n".join(line for line in text.splitlines() if not line.strip().startswith(("#", "//")))
        # Whole statements, not single lines: a subprocess list over several lines still names both pieces.
        if _owner_code(code) or _owner_code(" ".join(code.split())) or \
                INBOX_PRIVATE_RE.search(code):
            return (f"{name} answers an ask in the owner's name, or reaches the phone inbox's pairing files or the "
                    "phone feed's stored notifications.")
    return None


_FORCE_PUSH_PENDING: list = []


def _force_push_module():
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location(
        "force_push_grant", os.path.join(here, "..", "..", "system", "scripts", "force_push_grant.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def force_push_violation(command: str, cwd: str = "", segments: list[str] | None = None) -> str | None:
    """Rule 2 (rt-a798f62b6aa6): a `git push` that can overwrite or delete remote history, read by the parser of
    record in system/scripts/force_push_grant.py (a +refspec on any ref or tag, --force and its abbreviations, -f in a
    cluster, --force-with-lease, --mirror, --delete, :ref, --prune, --no-verify, git -C/-c, shell wrappers). A worker
    holding the owner's one-time `Force-push grant:` may run exactly the push it names; the module logs every
    decision. The grant files are written only by dispatch.py, so a shell write to them is refused for everyone."""
    if FORCE_PUSH_FILES_RE.search(command) and (
            SHELL_WRITE_TOKEN_RE.search(command) or CODE_WRITE_RE.search(command) or
            any(_command_word(t) in SHELL_WRITE_WORDS for seg in _parse_shell(command) for t in seg[:1])):
        return ("the force-push grants and log are written only by dispatch.py and the guard; no shell command "
                "writes, copies, moves or deletes them.")
    if not GIT_PUSH_HINT_RE.search(HINT_STRIP_RE.sub("", command)):
        return None
    try:
        mod = _force_push_module()
        result = mod.check(command, cwd, consume_grant=False)
        if result.get("allowed") and result.get("grant"):
            _FORCE_PUSH_PENDING.append((mod, result["grant"]))   # used once every other rule has passed
    except Exception:
        segments = segments if segments is not None else command_segments(command)
        if any(GIT_PUSH_FALLBACK_RE.match(s) or GIT_PUSH_FORCE_RE.match(s) for s in segments):
            return ("this `git push` can overwrite or delete remote history, and the force-push check could not run. "
                    "Ask the owner before bypassing safety.")
        return None
    if result.get("destructive") and not result.get("allowed"):
        return f"{result.get('reason')} {mod.FIX}"
    return None


def bridge_rewrites_deletes(env: dict | None = None) -> bool:
    """True while the switchboard plugin bridge can run its Recycle Bin rewrite: Bun is on PATH and neither the bridge nor
    switchboard-guardrails is switched off in the plugin config. Otherwise Bash rule 3 keeps its ask (code review,
    rt-e53e98e5b7be): `--with-plugin` alone would leave an outside `rm -rf` with no check at all."""
    env = os.environ if env is None else env
    if not shutil.which("bun"):
        return False
    path = env.get("SWITCHBOARD_PLUGIN_CONFIG") or os.path.join(os.path.expanduser("~"), ".claude", "switchboard-plugin-config.json")
    try:
        with open(path, encoding="utf-8") as f:
            config = json.load(f)
    except (OSError, ValueError):
        return True  # no config file: every plugin runs
    return not (isinstance(config, dict) and (config.get("switchboard-bridge.disabled") is True
                                              or config.get("switchboard-guardrails.disabled") is True))


def decide(command: str, project_dir: str = "", cwd: str = "", tool: str = "Bash", plugin: bool = False) -> dict | None:
    """Every shell rule (see _decide). A force-push grant the command matched is used only when nothing refused it, so
    a refusal by another rule never burns the owner's one-time grant (code review, rt-a798f62b6aa6)."""
    _FORCE_PUSH_PENDING.clear()
    result = _decide(command, project_dir, cwd, tool, plugin)
    if result is None:
        for mod, grant in _FORCE_PUSH_PENDING:
            try:
                ok = mod.consume(grant["task"], grant["id"], grant["command"])
            except Exception:
                ok = False
            if not ok:
                return deny("Blocked by switchboard-guardrails: the force-push grant for this push is used or expired. "
                            "Ask the owner through ask-cos.sh for a new one.")
    _FORCE_PUSH_PENDING.clear()
    return result


def _decide(command: str, project_dir: str = "", cwd: str = "", tool: str = "Bash", plugin: bool = False) -> dict | None:
    """Every shell rule, for the Bash and the PowerShell tool alike (rt-e53e98e5b7be). Only rule 3 differs: on Bash it
    asks before an `rm -rf` outside the project, unless the switchboard plugin runs in this session (`plugin`), whose bridge
    rewrites that delete to the Recycle Bin instead of asking; on PowerShell a recursive Remove-Item outside temp and
    build output is refused with the Recycle Bin route."""
    violation = organize_execute_violation(command, cwd)
    if violation:
        return deny(f"Blocked by switchboard-guardrails: {violation} {ORGANIZE_FIX}")
    violation = gmail_send_violation(command, cwd)
    if violation:
        return deny(f"Blocked by switchboard-guardrails: {violation}")
    violation = amp_auth_violation(command, cwd)
    if violation:
        return deny(f"Blocked by switchboard-guardrails: {violation} {AMP_FIX}")
    violation = git_clone_hardlink_violation(command, cwd)
    if violation:
        return deny(f"Blocked by switchboard-guardrails: {violation} {CLONE_FIX}")
    violation = credential_write_violation(command, cwd)
    if violation:
        return deny(f"Blocked by switchboard-guardrails: {violation} {CF_KEY_FIX}")
    violation = owner_answer_violation(command, cwd)
    if violation:
        return deny(f"Blocked by switchboard-guardrails: {violation} {OWNER_ANSWER_FIX}")
    # PowerShell's call operator (`& git push -f`) and a .exe suffix still name the same program.
    segments = [re.sub(r"^(?:&\s+|\.\s+)?([\w-]+)\.exe\b", r"\1", re.sub(r"^&\s+", "", s), flags=re.I)
                for s in command_segments(command)]
    if any(GIT_ADD_ALL_RE.match(s) for s in segments):
        return deny("Blocked by switchboard-guardrails: never use `git add -A`/`--all`/`add .`. Stage explicit paths instead.")
    violation = force_push_violation(command, cwd, segments)
    if violation:
        return deny(f"Blocked by switchboard-guardrails: {violation}")
    if any(SLACK_WRITE_RE.match(s) for s in segments) and not SLACK_PREFIX_INLINE_RE.search(command):
        return deny(f"Blocked by switchboard-guardrails: bot-authored Slack text must open with `{SLACK_BOT_PREFIX} ` on the same line (AGENTS.md Bot Attribution Prefix).")
    if tool == "PowerShell":
        unsafe = ps_recursive_delete_targets(command, project_dir, cwd)
        if unsafe:
            return deny(f"Blocked by switchboard-guardrails: a recursive Remove-Item of {', '.join(unsafe)} deletes for good. "
                        f"{PS_DELETE_FIX}")
        return None
    if plugin:   # the bridge's rm-guard moves these to the Recycle Bin; an ask here would stall a worker for nothing
        return None
    unsafe = rm_rf_unsafe_targets(command, project_dir, cwd)
    if unsafe:
        return ask(f"switchboard-guardrails: confirm destructive delete of {', '.join(unsafe)}")
    return None


POLL_LOOP_RE = re.compile(r"\b(?:while|until|for)\b[^\n]*?;\s*do\b(?P<body>.*?)\bdone\b", re.S)
POLL_SLEEP_RE = re.compile(r"(?:^|[;&|\s(])sleep\s+(?P<n>\d+(?:\.\d+)?)(?P<unit>[smh]?)\b")
POLL_LOOP_SECONDS = 60
POLL_LOOP_NOTE = (
    "switchboard-guardrails: this loop starts programs on every pass (its test and sleep, every {n}). On Windows "
    "every program start is expensive (some graphics drivers leak kernel memory on each one), so a wait loop "
    "like this one costs hundreds of starts an hour. To wait for a file, a log line, or a process, use the "
    "Monitor tool, or run the long command itself with run_in_background and wait for its completion notice. "
    "The command runs as written.")


def poll_loop_note(command: str, windows: bool | None = None) -> str | None:
    """A shell wait loop that sleeps under a minute per pass, on Windows only. Advice, never a block."""
    if not (os.name == "nt" if windows is None else windows):
        return None
    for loop in POLL_LOOP_RE.finditer(command):
        for sleep in POLL_SLEEP_RE.finditer(loop.group("body")):
            seconds = float(sleep.group("n")) * {"": 1, "s": 1, "m": 60, "h": 3600}[sleep.group("unit")]
            if seconds < POLL_LOOP_SECONDS:
                unit = sleep.group("unit")
                return POLL_LOOP_NOTE.format(n=f"{sleep.group('n')}{unit}" if unit else f"{sleep.group('n')} s")
    return None


GEMINI_FAIL_CLOSED_RE = re.compile(r"gemini-api-key|GEMINI_API_KEY|GOOGLE_API_KEY|generativelanguage\.googleapis|(?:\.switchboard|switchboard~\d+)[\\/]+secrets", re.I)


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    raw = sys.stdin.read()
    try:
        return _main(raw)
    except Exception:  # rule 11 fails closed: a crash never lets a call that names the Gemini key through
        if GEMINI_FAIL_CLOSED_RE.search(raw):
            json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", **deny(
                f"Blocked by switchboard-guardrails: the guard could not check this call, and it names the Gemini key. {GEMINI_FIX}")}},
                sys.stdout)
            return 0
        raise


def _main(raw: str) -> int:
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return 0
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input") or {}
    # A worker's project is its whole worktree: its session starts in workstreams/<slug>, which is what Claude Code
    # passes as CLAUDE_PROJECT_DIR there.
    project_dir = os.environ.get("SWITCHBOARD_WORKTREE") or os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or ""
    cwd = str(payload.get("cwd") or "")
    decision = sensitive_read_decision(tool, tool_input, cwd) if isinstance(tool_input, dict) else None
    if decision is None:
        if tool not in ("Bash", "PowerShell"):
            return 0
        command = tool_input.get("command")
        if not isinstance(command, str):
            return 0
        decision = decide(command, project_dir.rstrip("/"), cwd, tool=tool,
                          plugin="--with-plugin" in sys.argv and bridge_rewrites_deletes())
        if tool == "Bash":
            if decision is None:
                note = poll_loop_note(command)
                if note:
                    json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": note}},
                              sys.stdout)
                    return 0
    if decision is None:
        return 0
    out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", **decision}}
    json.dump(out, sys.stdout)
    return 0


def self_test() -> int:
    import tempfile
    scratch = tempfile.mkdtemp(prefix="guardrails-self-test-")   # the force-push log and grants stay out of .state
    os.environ.update({"SWITCHBOARD_TEST_SANDBOX": "1", "SWITCHBOARD_FORCE_PUSH_LOG": os.path.join(scratch, "log.jsonl"),
                       "SWITCHBOARD_FORCE_PUSH_GRANT_FILE": os.path.join(scratch, "grants.json")})
    cases = [
        ("git status", None),
        ("git add -A", "deny"),
        ("git add --all && git commit -m x", "deny"),
        ("git add . ", "deny"),
        ("git add ./src/file.py", None),
        ("git push origin main", None),
        ("git push --force origin main", "deny"),
        ("git push -f", "deny"),
        ("git push --no-verify", "deny"),
        ("git push origin +main", "deny"),
        ("git push origin main +refs/tags/v1:refs/tags/v1", "deny"),
        ("git push --mirror origin", "deny"),
        ("git push origin :old-branch", "deny"),
        ("git -C ../repo push origin +main", "deny"),
        ("git push -u origin main", None),
        ("git commit -m 'never git push origin +main'", None),
        ("rm -rf /tmp/scratch", None),
        ("rm -rf node_modules", None),
        ("rm -rf ~/Documents/x", "ask"),
        ("rm -r build && rm -rf /opt/thing", "ask"),
        ("switchboard slack send --channel C1 --text 'hello'", "deny"),
        ("switchboard slack send --channel C1 --text ':robot_face: hello'", None),
        ("switchboard slack read --channel C1", None),
        ("python3 organize.py --execute", "deny"),
        ("python3 organize.py", None),
        ("grep 'organize.py --execute' notes.md", None),
        ("git commit -m 'note; python organize.py --execute is refused'", None),
    ]
    failures = 0
    for cmd, expected in cases:
        got = decide(cmd, project_dir="/switchboard", cwd="/switchboard")
        got_kind = got["permissionDecision"] if got else None
        status = "ok  " if got_kind == expected else "FAIL"
        failures += got_kind != expected
        print(f"{status} {cmd!r} -> {got_kind}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Stop a finished switchboard worker tab from taking on new work.

A worker can read cmux messages that arrive after it has reported done, act on
them, and duplicate the continuation CoS already dispatched for the same ask. cmux delivers a message to an
idle Claude tab through its Stop hook, so the worker wakes and runs tools as if
the task were still open.

Events (hooks.json):
  pre-tool-use         in a worker tab (SWITCHBOARD_WORKER_TASK_ID set) whose ledger row
                       is terminal, deny every tool except read-only ones and a
                       report-to-cos.sh retry, with a
                       reason that tells the model to reply in one line and stop.
                       Allowed through: a newer non-terminal row bound to this tab
                       (an adopted finished tab: same session or workspace ref),
                       and a turn the owner typed in this tab.
  user-prompt-submit   a typed prompt (cmux messages never fire this event) in a
                       finished worker tab: record it, so the owner can still work there.
                       The record covers that turn only: it names the transcript spot where
                       the turn began, and it lapses once the transcript shows the turn end. A later cmux message is denied again.
                       A typed delivery is not the owner: a guarded send and every wmux delivery are
                       typed, so they fire this event too. A prompt whose hash the mux recorded
                       for this pane (cmux-shim.py note_injected, ~/.switchboard/injected-prompts.jsonl,
                       the log gmail_send_guard.py reads) or one shaped like a callback
                       (`[ROUTER REPORT]`, `[AUTOMATION …]`, a spilled message's pointer line)
                       never lifts the block.

A report retry counts only for this tab's own task: exactly one `--task-id` naming it, and no
`--create-if-missing`. With no `--task-id`, report-to-cos.sh adds `--create-if-missing` itself, so a
closed worker could open and deliver a new row.

The ledger is read only, never written. Kill switch:
~/.claude/switchboard-plugin-config.json {"worker-closed.disabled": true}.
Never fails the hook (exit 0 always); prints only the PreToolUse decision.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

KILL_SWITCH = "worker-closed.disabled"
HOOK_DIR = Path(__file__).resolve().parent
TERMINAL = {"blocked", "deferred", "done", "failed", "cancelled"}
# TaskOutput and BashOutput read a background command's output (a report retry run in the background).
READ_ONLY_TOOLS = {"Read", "Grep", "Glob", "LS", "ToolSearch", "TaskOutput", "BashOutput"}
# Bash commands a finished worker may still run: a report retry (report-to-cos.sh
# replays a delivered=false or timed-out report) and a read of its own ledger row.
# Matched as the command itself, not as a substring: `rm -rf x; report-to-cos.sh`
# or `echo > f && report-to-cos.sh` used to pass because the name appeared somewhere in it.
ALLOWED_BASH = ("report-to-cos.sh", "running-task-state.py show")
# Read-only filters a report retry may pipe into, e.g. `... 2>&1 | tail -5`.
PIPE_FILTERS = {"tail", "head", "cat", "jq", "grep"}
PREFIX_WORDS = {"env", "command"}
INTERPRETERS = {"bash", "sh", "zsh", "python3", "python"}
# A typed delivery the mux recorded for this pane within this window is not the owner's prompt.
INJECTED_WINDOW_SECONDS = 24 * 3600


# The blanks around `2>&1` are the ASCII space and tab, the only ones bash splits
# words on here. Python's `\s` and `\S` also count NBSP, `\v` and `\r`, so `<nbsp>2>&1<nbsp>pwn.txt` was blanked
# while bash still read `>&1<nbsp>pwn.txt` as a redirect to a file.
_STDERR_TO_STDOUT = re.compile(r"(?<![^ \t])2>&1(?=[ \t]|$|\||&&)")
# A `$` the scan accepts outside single quotes: a plain `$NAME`, `${NAME}`, `$1` or `$?`;
# anything else (`${(e):-...}`, `${x:-...}`, `$[...]`, `$"..."`) is an expansion that zsh or bash
# evaluates a second time, so inside double quotes an escaped `\$(cmd)` could still run. A `[` after the name is a
# zsh subscript, which is evaluated too.
# The `[` test sat after a backtracking name, so for `$path[` the name gave back
# its last letter and `$pat` matched with `h[` left over. Each alternative now ends with a lookahead that also
# refuses a name character, so no shorter match exists. A digit run is refused the same way.
_PLAIN_DOLLAR = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*(?![A-Za-z0-9_\[])|\{[A-Za-z_][A-Za-z0-9_]*\}(?!\[)|[0-9](?![0-9\[])|\?(?!\[))")


def _split_unquoted(command: str) -> list[str] | None:
    """Split on unquoted `&&` and `|`. None when the command has any other shell control
    (`;`, `||`, `&`, `<`, `>` other than `2>&1`, newline, backticks, `$(`) outside single quotes."""
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    # Only a standalone `2>&1` token is blanked. As a bare substring it also hid
    # the redirect in `x2>&1-pager.md`, where bash reads `x2` plus `>&1-pager.md` and writes a file.
    text = _STDERR_TO_STDOUT.sub(" ", command)
    while i < len(text):
        ch = text[i]
        if quote == "'":
            quote = "" if ch == "'" else quote
        elif ch == "\\" and i + 1 < len(text):
            if text[i + 1] == "\n":
                # Bash drops a backslash-newline pair, so the words
                # on both sides join. This scan would keep the pair as text and miss `$` + `(`.
                return None
            buf.append(text[i:i + 2])
            i += 2
            continue
        elif ch == "`" or text.startswith("$(", i):
            return None
        elif ch == "$":
            plain = _PLAIN_DOLLAR.match(text, i)
            if not plain:
                return None
            # The whole `${NAME}` is one token, so its braces are not read as brace expansion below.
            buf.append(plain.group(0)); i = plain.end()
            continue
        elif ch == "#" and not quote:
            # An unquoted # starts a shell comment. An apostrophe in
            # a comment is not a quote, but this scan would read it as one and hide the next line.
            # Any unquoted # counts, not only one after a space. A # after
            # a `(` starts a comment in bash, and the old test missed it.
            return None
        elif quote == '"':
            quote = "" if ch == '"' else quote
        elif ch == "'" and buf and buf[-1] == "$":
            # $'...' is ANSI-C quoting, where \' is an escaped quote.
            # This scan would end the quote early and read the rest as quoted text.
            return None
        elif ch in "'\"":
            quote = ch
        elif text.startswith("&&", i):
            parts.append("".join(buf)); buf = []; i += 2
            continue
        elif text.startswith("||", i) or ch in ";&<>\n\r(){}*?[]":
            # A carriage return too. shlex splits a word on it, but bash and
            # zsh keep it inside the word, so `CMUX_A=1<CR>/path/report-to-cos.sh touch x` was read as an
            # assignment plus the script while the shell ran `touch`.
            # Unquoted parentheses too. They open arrays, subshells, and the
            # zsh forms `=(cmd)` and `*(e:cmd:)`, and a `(#` hides the rest of the line from this scan.
            # Unquoted braces and globs too. Brace expansion
            # and globs turn one word into several (`{--task-id,rt-other}`, `{--create-if-missing,x}`), which
            # shlex reads as one word.
            return None
        elif ch == "|":
            parts.append("".join(buf)); parts.append("|"); buf = []; i += 1
            continue
        buf.append(ch)
        i += 1
    if quote:
        return None
    parts.append("".join(buf))
    return parts


# Variables a retry may set in front of the script: exact name=value pairs only. Any VAR=value used to pass,
# so BASH_ENV, PYTHONPATH, PATH or SWITCHBOARD_REPO could point the allowed script at planted code. A list of allowed
# name prefixes is no safer: report-to-cos.sh runs "$CMUX_BIN" when CMUX_WORKSPACE_ID is set, removes the folder
# REPORT_TO_COS_LOCK_DIR names when it looks stale, and every *_DISABLED name is a guard's kill switch.
ALLOWED_ASSIGNMENTS = frozenset({"REPORT_TO_COS_NO_HOOKS=1", "SWITCHBOARD_NO_ROBOT=1"})


def _is_assignment(word: str) -> bool:
    return word in ALLOWED_ASSIGNMENTS


def _words(segment: str, strip: bool = True) -> list[str]:
    """The words of one segment. With strip, leading VAR=value words and interpreter wrappers go
    (the main command only). A `cd` or a pipe filter keeps every word, so `bash cd x` or
    `PATH=/tmp/evil tail` is never read as the bare command."""
    import shlex  # noqa: PLC0415
    try:
        words = shlex.split(segment)
    except ValueError:
        return []
    if not strip:
        return words
    # `env VAR=x bash script` is a normal retry form. The order is fixed
    # now. Prefix words (assignments, env, command) come first, then at most ONE interpreter, then the script.
    # Before, every assignment and wrapper word was stripped in any order, so `bash python3 system/scripts/x`
    # ran a local file named python3 and `bash CMUX_X=1 system/scripts/x` ran a file named CMUX_X=1.
    while words and (_is_assignment(words[0]) or words[0] in PREFIX_WORDS):
        words.pop(0)
    if words and words[0] in INTERPRETERS:
        words.pop(0)
    return words


def allowed_bash(command: str, cwd: str = "", task_id: str | None = None) -> bool:
    """True only for `[cd DIR &&] [VAR=x] [bash] .../report-to-cos.sh --task-id <this task> ...` or
    `.../running-task-state.py show ...`, optionally piped into a read-only filter. task_id defaults to
    SWITCHBOARD_WORKER_TASK_ID."""
    if task_id is None:
        task_id = os.environ.get("SWITCHBOARD_WORKER_TASK_ID") or ""
    parts = _split_unquoted(command)
    if not parts:
        return False
    # Pipes: parts look like [seg, "|", seg, "|", seg]; only the last && group may pipe.
    segments: list[str] = []
    piped: list[str] = []
    expect_filter = False
    for part in parts:
        if part == "|":
            piped.append("")
            expect_filter = True
        elif expect_filter:
            piped[-1] = part
            expect_filter = False
        elif piped:
            return False   # `... | tail && more`: nothing may follow a pipe
        else:
            segments.append(part)
    *setup, main = segments
    # The folder the main command runs in, after any `cd`. A relative script path means this folder's
    # system/scripts, so the folder has to be inside a switchboard checkout.
    here = os.path.realpath(cwd or os.getcwd())
    for seg in setup:
        words = _words(seg, strip=False)
        if len(words) != 2 or words[0] != "cd" or not _cd_target_ok(words[1]):
            return False
        # The same Windows form the check above used. The raw `/c/...` joined to
        # the current drive as `C:\c\...` and refused a valid Git Bash retry.
        here = os.path.realpath(os.path.join(here, _win_form(words[1])))
        if not _under_roots(here):
            return False
    for seg in piped:
        words = _words(seg, strip=False)
        if not words or not _trusted_filter(words[0]):
            return False
    words = _words(main)
    if not words:
        return False
    for allowed in ALLOWED_BASH:
        script, *sub = allowed.split()
        # The switchboard script itself (`system/scripts/<name>`, relative or absolute), never any file that shares
        # its name.
        if _is_switchboard_script(words[0], script, here) and words[1:1 + len(sub)] == sub:
            return script != "report-to-cos.sh" or _own_report(words[1:], task_id)
    return False


def _own_report(args: list[str], task_id: str) -> bool:
    """A report retry for this task only: exactly one --task-id, and it is this tab's, and no --create-if-missing.
    With no --task-id, report-to-cos.sh falls back to --create-if-missing and opens a new row."""
    if not task_id or "--create-if-missing" in args:
        return False
    ids: list[str] = []
    for i, arg in enumerate(args):
        if arg == "--task-id":
            ids.append(args[i + 1] if i + 1 < len(args) else "")
        elif arg.startswith("--task-id="):
            ids.append(arg.split("=", 1)[1])
    return ids == [task_id]


def default_roots() -> list[str]:
    """Candidate switchboard checkouts, best first: the configured repo, the repo this hook ships in (only when it
    really is one), the main checkout behind a worktree, then ~/Development/switchboard.
    HOOK_DIR.parents[4] is the repo only for the in-place plugin. From Claude's plugin cache it is ~/.claude/plugins, so the ledger read failed and the gate allowed every tool."""
    found = []
    for configured in (os.environ.get("SWITCHBOARD_REPO") or "", os.environ.get("SWITCHBOARD_ROOT") or ""):
        found.append(configured)
        # A configured repo can be a task worktree with no ledger of its own. The
        # main checkout behind it comes before the home folder, or a cache-installed hook read the home ledger.
        if configured:
            found.append(str(main_checkout(Path(configured))))
    in_place = HOOK_DIR.parents[4] if len(HOOK_DIR.parents) > 4 else None
    if in_place is not None and (in_place / "system" / "scripts").is_dir():
        found.append(str(in_place))
        found.append(str(main_checkout(in_place)))
    found.append(str(Path.home() / "Development" / "switchboard"))
    return [p for p in found if p]


def main_checkout(root: Path) -> Path:
    """The main checkout behind a task worktree (its .git file names main's .git/worktrees/<id>), else root."""
    try:
        git = root / ".git"
        if git.is_file():
            line = git.read_text(encoding="utf-8", errors="replace").strip()
            if line.startswith("gitdir:"):
                gitdir = Path(line.split(":", 1)[1].strip())
                gitdir = gitdir if gitdir.is_absolute() else root / gitdir
                if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                    return gitdir.parents[2]
    except OSError:
        pass
    return root


def switchboard_roots() -> list[str]:
    """Real paths of the checkouts a closed worker may run switchboard scripts from: the configured repo,
    the repo this hook ships in, and the worker's own worktree (set by the caller)."""
    found = default_roots() + EXTRA_ROOTS + worktree_roots()
    return [os.path.realpath(p) for p in found if p]


def worktree_roots() -> list[str]:
    """The worktree named in the hook's own environment (SWITCHBOARD_WORKTREE), and the main checkout that owns each
    worker worktree. Workers run main's report-to-cos.sh, and
    a Mac worker's hooks get no SWITCHBOARD_ROOT, so without this only the ~/Development/switchboard default named main. A
    main checkout counts only when its .git folder exists. Kept after default_roots, so the ledger lookup is
    unchanged."""
    trees = [t for t in [os.environ.get("SWITCHBOARD_WORKTREE") or ""] + EXTRA_ROOTS if t]
    found = list(trees)
    for tree in trees:
        owner = main_checkout(Path(tree))
        if owner != Path(tree) and (owner / ".git").is_dir():
            found.append(str(owner))
    return found


EXTRA_ROOTS: list[str] = []


def _win_form(word: str) -> str:
    """On Windows only: a literal backslash path as forward slashes, and Git Bash `/c/...` as `c:/...`.
    A Windows worker retries `bash "C:\\...\\report-to-cos.sh"`, which the
    "/" test refused. Elsewhere a backslash is part of a file name, so the word stays as it is."""
    if os.name != "nt":
        return word
    word = word.replace("\\", "/")
    if re.match(r"^/[A-Za-z](/|$)", word):
        word = f"{word[1]}:{word[2:] or '/'}"
    return word


def _is_absolute(path: str) -> bool:
    return path.startswith("/") or (os.name == "nt" and bool(re.match(r"^[A-Za-z]:/", path)))


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(a) == os.path.normcase(b)


def _under_roots(path: str) -> bool:
    real = os.path.normcase(os.path.realpath(path))
    return any(real == root or real.startswith(root + os.sep)
               for root in (os.path.normcase(r) for r in switchboard_roots()))


def _cd_target_ok(target: str) -> bool:
    """A `cd` may only go into a switchboard checkout. A relative target stays inside the current folder."""
    if any(ch in target for ch in "$*?[{`"):
        return False
    target = _win_form(target)
    # A `..` is refused for an absolute target too. Bash's logical `cd` folds
    # `link/..` by text, while realpath here follows the link, so the two could name different folders.
    if ".." in target.split("/"):
        return False
    if _is_absolute(target):
        return _under_roots(target)
    # `cd -` goes to $OLDPWD, which this scan cannot see.
    return not (target.startswith(("~", "-")) or "$" in target or ".." in target.split("/"))


def _is_switchboard_script(word: str, script: str, here: str = "") -> bool:
    """The switchboard script itself: the word, resolved against the tab's folder, is `system/scripts/<name>` at the
    top of a trusted checkout. Before, any path that merely ended in
    system/scripts/<name> passed, so /tmp/evil/system/scripts/report-to-cos.sh ran in a closed tab.
    A relative word used to pass when the folder was anywhere inside a checkout, so a copy
    under tests/fixtures/system/scripts ran. Now the resolved file must be the checkout's own script, and
    `./system/scripts/<name>` counts."""
    # The shell, not this scan, resolves the word. A bare name runs the copy on
    # PATH, not the one in the folder. `$VAR`, `~`, globs and braces expand to anything. A `..` is collapsed by
    # normpath here but by the kernel in the shell, which differs behind a symlink. None of these is the script.
    word = _win_form(word)
    if "/" not in word or any(ch in word for ch in "$~*?[{`") or ".." in word.split("/"):
        return False
    base = here or os.getcwd()
    candidate = word if _is_absolute(word) else os.path.join(base, word)
    folder, name = os.path.split(os.path.normpath(candidate))
    if not _same_path(name, script):
        return False
    real_folder = os.path.realpath(folder)
    return any(_same_path(real_folder, os.path.join(root, "system", "scripts")) for root in switchboard_roots())


def _trusted_filter(word: str) -> bool:
    """A filter by bare name or from the system bin folders, never a same-named file elsewhere."""
    name = os.path.basename(word)
    return name in PIPE_FILTERS and word in (name, f"/usr/bin/{name}", f"/bin/{name}", f"/opt/homebrew/bin/{name}")


def config_path() -> Path:
    override = os.environ.get("SWITCHBOARD_PLUGIN_CONFIG")
    return Path(override) if override else Path.home() / ".claude" / "switchboard-plugin-config.json"


def disabled() -> bool:
    try:
        return json.loads(config_path().read_text()).get(KILL_SWITCH) is True
    except (OSError, ValueError, AttributeError):
        return False


def ledger_path() -> Path:
    override = os.environ.get("RUNNING_TASKS_FILE")
    if override:
        return Path(override)
    roots = default_roots()
    # The checkout behind SWITCHBOARD_WORKTREE comes before the home folder, for the
    # ledger only. A hook in the plugin cache with just that variable set read the home ledger, found no row,
    # and let every tool through. It is not added to default_roots, which also decides which scripts are trusted.
    worktree = os.environ.get("SWITCHBOARD_WORKTREE") or ""
    if worktree:
        # The owner comes right after the configured repo and its main checkout, and
        # before the checkout the hook ships in. A plugin checkout that held its own ledger shadowed the owner's, so a
        # worker whose task was closed there found no row and was let through. Each configured root adds two entries.
        configured = sum(1 for name in ("SWITCHBOARD_REPO", "SWITCHBOARD_ROOT") if os.environ.get(name))
        roots = roots[:2 * configured] + [str(main_checkout(Path(worktree)))] + roots[2 * configured:]
    # The first root that holds a ledger wins. With none, the first root names the path (the read then fails).
    for root in roots:
        candidate = Path(root) / "system" / "state" / "running-tasks.json"
        if candidate.is_file():
            return candidate
    return Path(roots[0]) / "system" / "state" / "running-tasks.json"


def typed_dir() -> Path:
    override = os.environ.get("SWITCHBOARD_WORKER_CLOSED_DIR")
    return Path(override) if override else Path(tempfile.gettempdir()) / "switchboard-worker-closed"


def typed_marker(session: str) -> Path:
    safe = "".join(ch for ch in session if ch.isalnum() or ch in "-_")
    return typed_dir() / f"{safe}.typed"


def injected_key(text: str) -> str:
    """The hash cmux-shim.py records for a line it typed (gmail_send_guard.injected_key): ` ⏎ ` and
    whitespace do not count. Kept here because the hook runs from Claude's plugin copy, not the repo."""
    return hashlib.sha256(re.sub(r"[\s⏎]+", "", text).encode("utf-8")).hexdigest()


def injected_log() -> Path:
    return Path(os.environ.get("SWITCHBOARD_STATE_HOME") or Path.home() / ".switchboard") / "injected-prompts.jsonl"


def was_injected(prompt: str, now: float | None = None) -> bool:
    """True when the mux typed this exact text into this pane in the last day. An entry with no
    pane counts for every pane. No log yet means nothing was typed.

    A log that exists but cannot be read, or a
    damaged row that still holds this prompt's hash, counts as typed. The tab stays closed, the way
    gmail_send_guard.injected_times refuses on a damaged record. The way out is the kill switch
    (worker-closed.disabled in the plugin config) or a new task, never a guess about the log."""
    now = time.time() if now is None else now
    own = os.environ.get("WMUX_SURFACE_ID") or os.environ.get("CMUX_SURFACE_ID") or ""
    key = injected_key(prompt)
    try:
        # errors="replace": one bad byte must not hide every other row.
        lines = injected_log().read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    for line in reversed(lines):
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("not a record")
            if row.get("sha") != key:
                continue
            if own and row.get("surface") and row["surface"] != own:
                continue
            if -60 <= now - float(row["at"]) <= INJECTED_WINDOW_SECONDS:
                return True
        except (ValueError, KeyError, TypeError, AttributeError):
            if key in line:
                return True
            continue
    return False


def callback_shaped(prompt: str) -> bool:
    """Every callback and envelope the mux types opens with a bracket (`[ROUTER REPORT]`,
    `[WORKER QUESTION]`, `[AUTOMATION job=…]`, `[<emoji> <Name> · rt-…]`), harness text opens with a
    tag, and a spilled message's pointer line says so in its tail (gmail_send_guard._is_callback)."""
    return prompt.lstrip()[:1] in ("[", "<") or "[full message, " in prompt


def owner_typed(prompt: str) -> bool:
    return bool(prompt.strip()) and not callback_shaped(prompt) and not was_injected(prompt)


def closed_row(task_id: str, session: str) -> dict | None:
    """This tab's own row when it is terminal and no live row has taken the tab over."""
    try:
        rows = json.loads(ledger_path().read_text(encoding="utf-8")).get("tasks") or []
    except (OSError, ValueError, AttributeError):
        return None
    own = next((r for r in rows if isinstance(r, dict) and r.get("id") == task_id), None)
    if not own or str(own.get("status") or "") not in TERMINAL:
        return None
    ref = str(own.get("workspace_ref") or "")
    bound_rows = []
    for row in rows:
        if not isinstance(row, dict) or row.get("id") == task_id:
            continue
        bound = (session and session in {str(row.get("session_id") or ""), str(row.get("thread_id") or "")}) \
            or (ref and ref in {str(row.get("workspace_ref") or ""), str(row.get("adopting_ref") or "")})
        if bound:
            bound_rows.append(row)
    # An adopted tab names the last task it ran, not its first.
    latest = own
    for row in bound_rows:
        if str(row.get("status") or "") in TERMINAL and finished_epoch(row) > finished_epoch(latest):
            latest = row
    # A live row is compared with the LATEST finished task, not this
    # worker's own. With three tasks in one tab (A done, B stale and live, C done), B was only compared
    # with A and it opened the gate although C is the task that last ran there.
    latest_made = epoch(latest.get("created_at"))
    for row in bound_rows:
        if str(row.get("status") or "") in TERMINAL:
            continue
        # A live row created before the latest finished task did not take the tab over: it is a stale
        # row that shares the workspace ref. A row with no created_at
        # still counts, as before.
        row_made = epoch(row.get("created_at"))
        if row_made and latest_made and row_made < latest_made:
            continue
        return None
    return latest


def epoch(stamp: object) -> float:
    try:
        return datetime.fromisoformat(str(stamp or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def finished_epoch(row: dict) -> float:
    return epoch(row.get("finished_at") or row.get("updated_at"))


# stop_reason values that end an assistant turn. "tool_use" and "pause_turn" mean it goes on.
TURN_CONTINUES = {"tool_use", "pause_turn"}


def _user_text(message: dict) -> tuple[str, bool]:
    """(the text of a user row, whether the row holds a tool result). A tool result is part of the running turn."""
    content = message.get("content")
    if isinstance(content, str):
        return content, False
    text, has_result = [], False
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict):
            if block.get("type") == "tool_result":
                has_result = True
            elif block.get("type") == "text":
                text.append(str(block.get("text") or ""))
    return "\n".join(text), has_result


def turn_ended(transcript: str, offset: int) -> bool:
    """True when the transcript shows the typed turn over after byte `offset`: an assistant row with an ending
    stop_reason, an interruption row, or a new prompt after the assistant already answered. An unreadable
    transcript counts as ended, so the gate closes rather than stays open.

    Esc during a tool call leaves no end_turn row, so the typed turn never
    lapsed and the next cmux message ran its tools in the closed tab. The rows are split on newline only:
    splitlines() also cuts at U+2028 and U+0085, which JSON text may hold raw. A row that is not an object is
    skipped, since a bare `null` or number row used to crash the check and let the tool through."""
    try:
        with open(transcript, "rb") as handle:
            handle.seek(offset)
            tail = handle.read().decode("utf-8", "replace")
    except OSError:
        return True
    answered = False
    for line in tail.split("\n"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("isSidechain") or row.get("isMeta"):
            continue
        message = row.get("message")
        if not isinstance(message, dict):
            continue
        if row.get("type") == "assistant":
            answered = True
            reason = message.get("stop_reason")
            if reason and reason not in TURN_CONTINUES:
                return True
        elif row.get("type") == "user":
            if row.get("isCompactSummary"):
                continue   # an auto-compact summary is not a new prompt
            text, has_result = _user_text(message)
            if text.lstrip().startswith("[Request interrupted by user"):
                return True
            if text.lstrip().startswith("<"):
                continue   # harness text (a background task notice) can arrive in the middle of the owner's turn
            if answered and not has_result and text.strip():
                return True   # a later prompt (a cmux message) began a new turn
    return False


def typed_turn_open(marker: Path, row: dict) -> bool:
    """the owner typed in this tab after the task closed, and that typed turn is still running.

    Before, the marker was never cleared, so one typed prompt
    opened the tab for every later cmux message too. The marker now records where the transcript
    stood at the prompt, and it lapses when an assistant turn ends after that point. A marker with
    no transcript spot (older format, no transcript path) or one that cannot be read keeps the tab
    closed: with no turn to watch, nothing would ever end it."""
    try:
        if marker.stat().st_mtime <= finished_epoch(row):
            return False
    except OSError:
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or not data.get("transcript") or not isinstance(data.get("offset"), int):
        return False
    return not turn_ended(str(data["transcript"]), data["offset"])


def reason_text(row: dict) -> str:
    tid = str(row.get("id") or "")
    status = str(row.get("status") or "done")
    return (f"switchboard: task {tid} is already reported {status}; this worker tab takes no new work, and anything done "
            f"here now is lost or duplicates a continuation. Do not retry this tool or any other. The only command "
            f"still allowed is a retry of this task's own report: <repo>/system/scripts/report-to-cos.sh --task-id {tid} "
            f"... with the text in single quotes and no ;, || or redirection. Otherwise reply in one line: "
            f"\"{tid} is closed ({status}); a new ask goes through router-dispatch.sh --steer {tid}, which starts a "
            f"continuation.\" Then stop.")


def main(argv: list[str]) -> int:
    kind = argv[1] if len(argv) > 1 else ""
    try:
        # Bytes, decoded as UTF-8: Claude sends UTF-8, and a cp1252 read on Windows would hash a typed
        # delivery with a dash or a curly quote differently from the mux's log entry.
        raw = getattr(sys.stdin, "buffer", None)
        text = raw.read().decode("utf-8", "replace") if raw is not None else sys.stdin.read()
        payload = json.loads(text or "{}")
    except ValueError:
        payload = {}
    task_id = os.environ.get("SWITCHBOARD_WORKER_TASK_ID") or ""
    if not task_id or disabled():
        return 0
    session = str(payload.get("session_id") or os.environ.get("SWITCHBOARD_WORKER_SESSION_ID") or "")
    row = closed_row(task_id, session)
    if row is None:
        return 0
    # The worker's own worktree is a switchboard checkout too (a report retry runs from it).
    worktree = str(row.get("worktree") or "")
    # A wmux worker on Windows has a drive-letter worktree such as C:/tasks/w1.
    # The "/" test dropped it, so the worker's own report retry was denied.
    if worktree.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", worktree):
        EXTRA_ROOTS.append(worktree)
    marker = typed_marker(session) if session else None   # no session: no marker, never a shared one
    if kind == "user-prompt-submit":
        if marker is None:
            return 0
        prompt = str(payload.get("prompt") or "")
        if not owner_typed(prompt):
            # A mux message ends any owner turn still marked here. Before, the old
            # marker stayed, and when the owner's prompt got no assistant row (client killed, then resumed), turn_ended
            # never saw the turn finish and the callback ran its tools in the closed tab. Harness text that opens
            # with "<" does not count: a background task notice can arrive in the middle of the owner's own turn.
            if prompt.strip() and (prompt.lstrip()[:1] == "[" or "[full message, " in prompt or was_injected(prompt)):
                try:
                    marker.unlink()
                except OSError:
                    pass
            return 0
        record: dict = {"at": time.time()}
        transcript = str(payload.get("transcript_path") or "")
        if transcript:
            # A transcript that does not exist yet starts at byte 0. Before,
            # the marker kept no turn spot and the time-only rule opened the tab for every later message.
            try:
                offset = os.path.getsize(transcript)
            except OSError:
                offset = 0
            record.update(transcript=transcript, offset=offset)
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps(record), encoding="utf-8")
        except OSError:
            pass
        return 0
    if kind != "pre-tool-use":
        return 0
    tool = str(payload.get("tool_name") or "")
    if tool in READ_ONLY_TOOLS:
        return 0
    command = str((payload.get("tool_input") or {}).get("command") or "") if tool == "Bash" else ""
    # The retry the deny message names: the task the tab last ran, which is a newer task when one adopted the
    # tab. Before, only the first task's id passed.
    report_id = str(row.get("id") or task_id)
    if command and allowed_bash(command, str(payload.get("cwd") or ""), report_id):
        return 0
    if marker is not None and typed_turn_open(marker, row):
        return 0   # the owner typed in this tab after the task closed, and that turn is still running
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason_text(row)}}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except Exception:  # never fail the hook
        sys.exit(0)

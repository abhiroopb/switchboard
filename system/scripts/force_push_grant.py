#!/usr/bin/env python3
"""Force pushes: what counts as one, and the owner's one-time grant that lets a worker run exactly one.

Guardrail rule 2 refuses a `git push` that can overwrite or delete remote history. Until rt-a798f62b6aa6 it read only
`--force`, `-f` and `--no-verify`, so a plus-sign refspec (`git push origin +main`) went through, and with no
approval path an approved force push could only go out that way. This module is the parser of record for every
runtime: the Claude hook (.claude/hooks/switchboard-guardrails.py, Bash and PowerShell) imports it, and the Amp plugin
and the Claude plugin bridge (system/amp-plugins/switchboard/force-push.ts) ask its `check` command, keeping a copy of
the detection only as a fallback.

A push is destructive when it carries any of: --force or -f (also inside a short-flag cluster such as -fu),
--force-with-lease, a refspec with a leading + (any refspec, a tag included), --mirror, --delete or -d, a deleting
refspec (:ref), --prune, --no-verify, or config that forces, mirrors or redirects pushes (git -c, --config-env,
GIT_CONFIG_* variables, a -c alias). Git's abbreviations (--forc, --mir) count, and so do git -C, git.exe, a git
reached through a variable, env/nice/timeout/xargs prefixes, `bash -c`, a script piped into a shell, `pwsh -Command`
(abbreviated too, and powershell's positional command), `cmd /c`, Start-Process, Invoke-Expression, $(...), and code
passed to python or node. An argument the guard can't read (a brace expansion, a PowerShell splat, $'...' quoting, a
substitution that prints a + or a flag) fails closed. A `git config` that saves a forced push refspec, a mirror, a
pushing alias or a hooks path is refused too. Quoted text, commit messages and heredoc bodies are data, never commands,
unless they are fed to a shell.
Known limits: a variable set outside the command line is not read, a script file is
not opened, and anything that can write a file as this user can write the grant file under another spelling.

The owner's approval path: CoS puts one flush-left line `Force-push grant: <repo> <refs>: <the owner's words>` in a
steer or dispatch prompt. dispatch.py writes a single-use,
30-minute grant for that task as it delivers the text (or at the row's first launch). The hook then allows exactly
that push, in that worker, and refuses everything else:
  - <repo> is owner/name or a remote URL (a local path only for a local remote), and the push's destination must be it;
  - the refs it force-updates or deletes are exactly <refs> (`+main` or `main` a forced update of a branch,
    `+refs/tags/v1` of a tag, `:old` a delete);
  - the push names its remote and refspecs, with no inline config, and no --mirror, --prune, --no-verify, --all,
    --branches or --tags, whose refs no grant can name.
The first allowed push marks the grant used, once every other rule has passed; the same push may re-check for 60
seconds (the hook and the plugin bridge both check it). Every destructive push decision, allowed or refused, is logged
to .state/force-push.jsonl with credentials stripped from URLs.

  force_push_grant.py check --cwd DIR [--task-id RT]   the command on stdin; prints JSON, exit 0 (the plugin's call)
  force_push_grant.py grant --task-id RT --line "<the Force-push grant line>"   CoS only, a fallback to the steer line
  force_push_grant.py status [--task-id RT]

No worker writes a grant: write_grant refuses inside a worker session, a task worktree or a scheduled job, guardrail
rule 15 refuses a worker's `grant` call, its code that calls the writers, and a worker's dispatch or steer carrying the
line; .claude settings deny Edit of the grant file, and the hook refuses any shell write that names it.
Tests: system/scripts/test_force_push_guard.py, system/amp-plugins/switchboard/force-push.test.ts.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

GRANT_SECONDS = 1800
REUSE_SECONDS = 60
GRANT_FILE = "force-push-grants.json"
LOG_FILE = "force-push.jsonl"
# The steer line: flush left (leading spaces allowed), the label, the repo, the refs, a colon, then the owner's words.
GRANT_LINE_RE = re.compile(r"^[ \t]*force[- ]push grant:[ \t]*(\S+)[ \t]+(\S.*?):[ \t]+(\S.*?)[ \t]*$", re.I | re.M)
WORKER_ENV_KEYS = ("SWITCHBOARD_WORKER_TASK_ID", "SWITCHBOARD_WORKER_ID", "SWITCHBOARD_WORKER_ATTEMPT_ID", "SWITCHBOARD_WORKTREE")

# Destructive long options, matched by git's abbreviation rule (any prefix of the full name counts).
DESTRUCTIVE_LONG = ("force", "force-with-lease", "mirror", "delete", "prune", "no-verify")
# Options that name refs a grant cannot list.
WIDE_LONG = ("all", "branches", "tags")
# Push options that take the next word as their value when written without `=`.
PUSH_VALUE_OPTS = {"--repo", "-o", "--push-option", "--receive-pack", "--exec"}
GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--list-cmds"}
# Prefix commands, and their options that take a value.
PREFIX_WORDS = {"env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}, "sudo": {"-u", "-g", "-C", "-h", "-p"},
                "doas": {"-u", "-C"}, "nice": {"-n", "--adjustment"}, "timeout": {"-s", "--signal", "-k", "--kill-after"},
                "stdbuf": {"-i", "-o", "-e"}, "nohup": set(), "command": set(), "exec": {"-a"}, "time": {"-f", "-o"},
                "&": set(), ".": set(), "!": set(), "call": set(), "builtin": set(), "winpty": set(), "noglob": set(),
                "xargs": {"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s", "--arg-file", "--delimiter", "--max-args",
                          "--max-procs", "--max-lines", "--replace"}}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish", "mksh", "busybox"}
POWERSHELLS = {"pwsh", "powershell"}
PS_VALUE_PARAMS = ("-executionpolicy", "-ep", "-workingdirectory", "-wd", "-configurationname", "-outputformat", "-of",
                   "-inputformat", "-if", "-windowstyle", "-settingsfile", "-custompipename", "-psconsolefile")
INTERPRETERS_RE = re.compile(r"^(?:python[\d.]*|py|pythonw|node|bun|deno|ruby|perl|php|tclsh|osascript)$")
STARTERS = {"start-process", "saps", "start"}
EVALUATORS = {"invoke-expression", "iex", "eval", "invoke-command", "icm", "source"}
CD_WORDS = {"cd", "chdir", "pushd", "set-location", "sl", "push-location"}
GIT_CONFIG_ENV_RE = re.compile(r"^GIT_CONFIG_(?:COUNT|PARAMETERS|KEY_\d+|VALUE_\d+|GLOBAL|SYSTEM)$", re.I)
SENSITIVE_CONFIG_RE = re.compile(r"^(?:remote\..+\.(?:push|mirror|pushurl|url)|alias\..+|url\..+\.(?:pushinsteadof|"
                                 r"insteadof)|core\.hookspath|push\.default|remote\.pushdefault|branch\..+\.pushremote)$",
                                 re.I)
OBSCURED = "\x00"   # marks a token built from $'...' quoting
REASON_TEXT = {
    "force": "--force", "lease": "--force-with-lease", "plus": "a +refspec", "mirror": "--mirror",
    "delete": "--delete", "delete-refspec": "a :ref (delete) refspec", "prune": "--prune",
    "no-verify": "--no-verify", "config": "config that forces, mirrors or redirects pushes",
    "alias": "a git alias that pushes", "encoded": "an encoded PowerShell command",
    "obscured": "an argument the guard can't read", "stdin": "refspecs read from a pipe",
    "config-write": "a saved git config that forces, mirrors or redirects pushes, or skips hooks",
    "code": "a push run from code",
}


# ── Parsing ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _strip_heredocs(command: str) -> tuple[str, list[tuple[str, str]]]:
    """Heredoc bodies are data: drop them from the command text, and return (intro line, body) pairs."""
    bodies: list[tuple[str, str]] = []
    out: list[str] = []
    lines = command.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        tags = re.findall(r"<<-?[ \t]*(?:'(\w+)'|\"(\w+)\"|\\?(\w+))", line.replace("<<<", ""))
        i += 1
        for t in tags:
            tag = next(x for x in t if x)
            body: list[str] = []
            while i < len(lines) and lines[i].strip() != tag:
                body.append(lines[i])
                i += 1
            if i < len(lines):
                out.append(lines[i])   # the closing tag line, so a `)` after it still closes
                i += 1
            bodies.append((line, "\n".join(body)))
    return "\n".join(out), bodies


def _matching_paren(text: str, start: int) -> int:
    """Index of the `)` closing the `(` at START, honouring quotes; len(text) when unclosed."""
    depth, quote, i = 0, "", start
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"':
                i += 1
        elif ch in "\"'":
            quote = ch
        elif ch == "\\":
            i += 1
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(text)


def _closing_backtick(text: str, start: int) -> int:
    """Index of the backtick closing the one at START on the same line, or -1 (then it's a PowerShell escape)."""
    i = start + 1
    while i < len(text) and text[i] != "\n":
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "`":
            return i
        i += 1
    return -1


def substitutions(command: str) -> list[str]:
    """Command text inside $(...) and `...` outside single quotes: it runs, even inside a double-quoted argument."""
    found: list[str] = []
    quote, i = "", 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = ""
        elif ch == "\\":
            i += 1
        elif ch == "'" and not quote:
            quote = "'"
        elif ch == '"':
            quote = "" if quote == '"' else '"'
        elif ch == "$" and command[i + 1:i + 2] == "(":
            end = _matching_paren(command, i + 1)
            found.append(command[i + 2:end])
            i = end
        elif ch == "`":
            end = _closing_backtick(command, i)
            if end > 0:
                found.append(command[i + 1:end])
                i = end
        i += 1
    return found


def _segments(command: str) -> list[list[str]]:
    """Commands as token lists. Quoted text stays one token without its quotes; a $(...) or `...` substitution stays
    inside its token (substitutions() scans what it runs); an escape keeps the next character literally."""
    segments: list[list[str]] = [[]]
    token: list[str] = []
    has = False
    quote = ""

    def flush() -> None:
        nonlocal token, has
        if has:
            segments[-1].append("".join(token))
        token, has = [], False

    n, i = len(command), 0
    while i < n:
        ch = command[i]
        nxt = command[i + 1] if i + 1 < n else ""
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                token.append(ch)
        elif quote == '"':
            if ch == '"':
                quote = ""
            elif ch == "\\" and nxt in '"\\$`':
                token.append(nxt)
                i += 1
            elif ch == "$" and nxt == "(":
                end = _matching_paren(command, i + 1)
                token.append(command[i:end + 1])
                i = end
            else:
                token.append(ch)
        elif ch == "$" and nxt == "'":                 # $'\x2b...' : bash ANSI-C quoting, read as unknown
            end = command.find("'", i + 2)
            end = n if end < 0 else end
            token.append(OBSCURED + command[i + 2:end])
            has = True
            i = end
        elif ch in "\"'":
            quote, has = ch, True
        elif ch in "\\`" and (nxt == "\n" or (nxt == "\r" and command[i + 2:i + 3] == "\n")):
            i += 1 if nxt == "\n" else 2               # a Bash (\) or PowerShell (`) line continuation
        elif ch == "\\" and nxt and nxt in "+:-'\"\\ $`;&|(){}<>!#?~@,=":
            token.append(nxt)                          # a Bash escape: `\+main` is `+main`
            has = True
            i += 1
        elif ch == "`":
            end = _closing_backtick(command, i)
            if end > 0:                                # a Bash `...` substitution
                token.append(command[i:end + 1])
                has = True
                i = end
            elif nxt and not nxt.isspace():            # a PowerShell escape: `+main is +main
                token.append(nxt)
                has = True
                i += 1
        elif ch == "$" and nxt == "(":
            end = _matching_paren(command, i + 1)
            token.append(command[i:end + 1])
            has = True
            i = end
        elif (ch == "{" and nxt and not nxt.isspace() and nxt not in ";|&") or (ch == "}" and has):
            token.append(ch)                           # brace expansion ({+main,}): kept, and read as unknown
            has = True
        elif ch in ";|&\n(){}":
            flush()
            segments.append([])
        elif ch.isspace():
            flush()
        else:
            token.append(ch)
            has = True
        i += 1
    flush()
    return [s for s in segments if s]


def _word(token: str) -> str:
    return re.sub(r"\.(?:exe|cmd|bat|com)$", "", re.split(r"[\\/]", token.strip('"\''))[-1].lower())


def _abbrev(name: str, table) -> str | None:
    """The option a long name stands for, written in full or abbreviated the way git accepts it."""
    if not name:
        return None
    if name in table:
        return name
    hits = sorted(full for full in table if full.startswith(name))
    return hits[0] if hits else None


def _ref(ref: str) -> str:
    """A branch is compared by its short name; any other full ref (a tag) keeps its prefix."""
    ref = ref.strip()
    return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref


def _dst(spec: str) -> str:
    return _ref(spec.split(":", 1)[1] if ":" in spec else spec)


def _unreadable(arg: str) -> bool:
    """An argument whose value the guard can't read: a brace expansion, a splat, $'...', or a substitution that can
    print a + or a flag."""
    if OBSCURED in arg or "{" in arg or "}" in arg or arg.startswith("@"):
        return True
    for inner in re.findall(r"\$\(([^)]*)\)|`([^`]*)`", arg):
        text = "".join(inner)
        if re.search(r"\+|(?:^|\s)--?(?:f|d|force[\w-]*|mirror|delete|prune|no-verify)\b|(?:^|\s):", text):
            return True
    return False


def parse_push(args: list[str], cwd: str, git_config: list[str] | None = None, extra: list[str] | None = None) -> dict:
    """One `git push` (its arguments after `push`). Returns what it would do to the remote."""
    reasons: list[str] = list(extra or [])
    wide: list[str] = []
    positional: list[str] = []
    force = False
    delete_flag = False
    repo_opt = ""
    i = 0
    while i < len(args):
        a = args[i]
        if _unreadable(a):
            reasons.append("obscured")
        if a == "--":
            positional.extend(args[i + 1:])
            break
        if not a.startswith("-") or a == "-":
            positional.append(a)
            i += 1
            continue
        if a.startswith("--"):
            name, eq, value = a[2:].partition("=")
            name = name.lower()
            if "--" + name in PUSH_VALUE_OPTS and not eq:
                if name == "repo" and i + 1 < len(args):
                    repo_opt = args[i + 1]
                i += 2
                continue
            if name == "repo":
                repo_opt = value
                i += 1
                continue
            if name.startswith("no-") and not "no-verify".startswith(name):
                i += 1
                continue   # --no-force-with-lease, --no-thin: switches something off
            kind = _abbrev(name, DESTRUCTIVE_LONG)
            if kind in ("force", "force-with-lease"):
                force = True
                reasons.append("lease" if kind == "force-with-lease" and len(name) > 5 else "force")
            elif kind == "delete":
                delete_flag = True
                reasons.append("delete")
            elif kind:
                reasons.append(kind)
                if kind in ("mirror", "prune"):
                    wide.append(kind)
            else:
                w = _abbrev(name, WIDE_LONG) if len(name) >= 2 else None
                if w:
                    wide.append(w)
            i += 1
            continue
        # A short-flag cluster: -f, -fu, -uf, -d, -o<value>
        for k, ch in enumerate(a[1:]):
            if ch == "f":
                force = True
                reasons.append("force")
            elif ch == "d":
                delete_flag = True
                reasons.append("delete")
            elif ch == "o":
                if k == len(a) - 2:
                    i += 1   # -o VALUE
                break
        i += 1

    for item in git_config or []:
        key, _, value = item.partition("=")
        key = key.lower()
        if re.match(r"^remote\..+\.push$", key) and value.lstrip().startswith("+"):
            reasons.append("config")
        elif re.match(r"^remote\..+\.mirror$", key) and value.strip().lower() in ("", "true", "yes", "on", "1"):
            reasons.append("config")
            wide.append("mirror")
        elif key == "core.hookspath":
            reasons.append("config")   # skips the pre-push hook, like --no-verify
        elif key.startswith("alias.") and re.search(r"\bpush\b", value):
            reasons.append("alias")

    for spec in positional:
        if spec.startswith("+"):
            reasons.append("plus")   # anywhere: with --repo, git reads the first positional as the repository
    repo = positional[0] if positional else repo_opt
    specs = positional[1:] if positional else []
    changes: set[tuple[str, str]] = set()
    unknown = False
    k = 0
    while k < len(specs):
        spec = specs[k]
        if spec == "tag" and k + 1 < len(specs):
            spec = "refs/tags/" + specs[k + 1]
            k += 1
        k += 1
        plus = spec.startswith("+")
        body = spec[1:] if plus else spec
        if _unreadable(body):
            unknown = True
            continue
        if body in ("", ":"):
            if plus or force:
                unknown = True   # `+:` / `--force :`: every matching ref, which no grant can list
            continue
        if delete_flag:
            changes.add(("delete", _ref(body)))
        elif body.startswith(":"):
            reasons.append("delete-refspec")
            changes.add(("delete", _ref(body[1:])))
        elif plus or force:
            changes.add(("update", _dst(body)))
    if (force or delete_flag) and not specs:
        unknown = True   # the default refs (push.default, the upstream): not named in the command
    reasons = list(dict.fromkeys(reasons))
    destructive = bool(reasons)
    why_not = ""
    if destructive:
        blocking = [r for r in reasons if r in ("no-verify", "config", "alias", "obscured", "stdin", "code", "encoded")]
        if blocking:
            why_not = f"{REASON_TEXT[blocking[0]]} can't be matched to a grant"
        elif git_config:
            why_not = "inline git config can change where a push goes, so a granted push carries none"
        elif wide:
            why_not = f"--{wide[0]} touches refs the command does not name, and no grant covers it"
        elif repo_opt and positional:
            why_not = "the push names its remote twice (--repo and a repository), so it can't be matched to a grant"
        elif not repo:
            why_not = "the push must name its remote (git push <remote> <refspec>) to match a grant"
        elif unknown or not changes:
            why_not = "the push must name every ref it overwrites or deletes to match a grant"
    return {"destructive": destructive, "reasons": reasons, "repo": repo, "cwd": cwd, "changes": sorted(changes),
            "grantable": destructive and not why_not, "why_not": why_not}


def _blocked(kind: str, cwd: str) -> dict:
    return {"destructive": True, "reasons": [kind], "repo": "", "cwd": cwd, "changes": [], "grantable": False,
            "why_not": f"{REASON_TEXT[kind]} can't be matched to a grant"}


def _config_write(args: list[str]) -> bool:
    """`git config [set] KEY VALUE` that saves a forced push refspec, a mirror, a pushing alias or a hooks path."""
    if any(a.lower() in ("--get", "--get-all", "--get-regexp", "--list", "-l", "--unset", "--unset-all",
                         "--remove-section", "--show-origin", "get", "list", "unset") for a in args):
        return False
    pos = [a for a in args if not a.startswith("-")]
    if pos and pos[0].lower() in ("set", "add"):
        pos = pos[1:]
    if len(pos) < 2:
        return False
    key, value = pos[0].lower(), " ".join(pos[1:])
    return bool(re.match(r"^remote\..+\.push$", key) and value.lstrip().startswith("+")) or \
        bool(re.match(r"^remote\..+\.mirror$", key) and value.strip().lower() in ("true", "yes", "on", "1")) or \
        bool(key.startswith("alias.") and re.search(r"\bpush\b", value)) or key == "core.hookspath"


def _code_pushes(code: str, cwd: str, depth: int) -> list[dict]:
    """Pushes in code: the code flattened so a list-form call (['git', 'push', 'origin', '+main']) reads as a command
    line, read from every place it names git."""
    flat = re.sub(r"[\"'\[\](),{}]", " ", code)
    found: list[dict] = []
    for m in re.finditer(r"(?<![\w.-])git(?:\.exe)?(?![\w.-])", flat, re.I):
        found += find_pushes(flat[m.start():], cwd, depth + 1)
    return _mark(found, "code")


def _join(here: str, target: str) -> str:
    target = os.path.expanduser(target)
    return target if os.path.isabs(target) or re.match(r"^[A-Za-z]:", target) else os.path.join(here or os.getcwd(), target)


def _mark(pushes: list[dict], kind: str) -> list[dict]:
    return [{**p, "reasons": list(dict.fromkeys(p["reasons"] + [kind])), "grantable": False,
             "why_not": f"{REASON_TEXT[kind]} can't be matched to a grant"} for p in pushes]


def find_pushes(command: str, cwd: str = "", depth: int = 0) -> list[dict]:
    """Every `git push` in a command line, unwrapping prefixes, shells, PowerShell, cmd /c, Start-Process, code and
    substitutions. Heredoc bodies and quoted text are read only when a shell or interpreter runs them."""
    if depth > 5:
        return [_blocked("obscured", cwd)]
    text, bodies = _strip_heredocs(command)
    found: list[dict] = []
    for inner in substitutions(text):
        found += find_pushes(inner, cwd, depth + 1)
    stdin_shell = False
    here = cwd
    for seg in _segments(text):
        assigns: dict[str, str] = {}
        prefixes: set[str] = set()
        i = 0
        while i < len(seg):
            m = re.match(r"^(\w+)=", seg[i])
            if m:
                assigns[m.group(1)] = seg[i][m.end():]
                i += 1
                continue
            w = _word(seg[i])
            if w not in PREFIX_WORDS:
                break
            prefixes.add(w)
            i += 1
            while i < len(seg) and (seg[i].startswith("-") or (w == "timeout" and re.match(r"^\d", seg[i]))):
                takes = seg[i].split("=", 1)[0] in PREFIX_WORDS[w] and "=" not in seg[i]
                i += 2 if takes else 1
        seg = seg[i:]
        if not seg:
            continue
        word, args = _word(seg[0]), seg[1:]
        lower = [a.lower() for a in args]
        if word in CD_WORDS and args:
            target = next((a for a in args if not a.startswith("-")), "")
            if target:
                here = _join(here, target)
            continue
        payload = None
        if word in SHELLS:
            k = next((k for k, t in enumerate(lower) if re.match(r"^-[a-z]*c[a-z]*$", t)), -1)
            if "<<<" in args:   # a here-string: `bash <<< 'git push ...'`
                k2 = args.index("<<<")
                payload = args[k2 + 1] if k2 + 1 < len(args) else ""
            elif k >= 0:
                payload = args[k + 1] if k + 1 < len(args) else ""
            elif not any(not a.startswith("-") for a in args) or "-s" in lower:
                stdin_shell = True   # reads its commands from a pipe or a here-string
        elif word in POWERSHELLS:
            k = 0
            while k < len(args):
                t = lower[k]
                if len(t) >= 2 and ("-encodedcommand".startswith(t) or t == "-ec") and not \
                        "-executionpolicy".startswith(t):
                    found.append(_blocked("encoded", here))
                    break
                if len(t) >= 2 and "-command".startswith(t):
                    payload = " ".join(args[k + 1:])
                    break
                if (len(t) >= 2 and "-file".startswith(t)) or t == "-f":
                    break
                if t == "-":
                    stdin_shell = True
                    break
                if t.startswith("-"):
                    takes = any(p.startswith(t) for p in PS_VALUE_PARAMS) and len(t) >= 3 or t in PS_VALUE_PARAMS
                    k += 2 if takes else 1
                    continue
                if word == "powershell":   # Windows PowerShell 5.1: the first positional is -Command
                    payload = " ".join(args[k:])
                break
        elif word == "cmd":
            for k, t in enumerate(lower):
                if t in ("/c", "/k", "/r"):
                    payload = " ".join(args[k + 1:])
                    break
                if re.match(r"^/[ckr]\S", t):
                    payload = " ".join([args[k][2:], *args[k + 1:]])
                    break
        elif word in EVALUATORS:
            payload = " ".join(a for a in args if not a.startswith("-"))
        elif word in STARTERS:
            target, arglist, k = "", [], 0
            while k < len(args):
                t = lower[k]
                if t in ("-filepath", "-file") and k + 1 < len(args):
                    target, k = args[k + 1], k + 2
                    continue
                if t in ("-argumentlist", "-args") and k + 1 < len(args):
                    arglist.append(args[k + 1])
                    k += 2
                    continue
                if t.startswith("-"):
                    k += 1
                    continue
                if not target:
                    target = args[k]
                else:
                    arglist.append(args[k])
                k += 1
            pieces = [p for a in arglist for p in a.split(",") if p.strip()]
            payload = " ".join([target, *pieces]) if target else None
        elif INTERPRETERS_RE.match(word):
            for k, t in enumerate(lower):
                if t in ("-c", "-e", "--eval", "-p", "--print", "-command") and k + 1 < len(args):
                    found += _code_pushes(args[k + 1], here, depth)
                    break
            continue
        if payload is not None:
            found += find_pushes(payload, here, depth + 1)
            continue
        # git: the word itself, or a variable or substitution that stands for it (`$GIT push`, `"$(command -v git)" push`)
        is_git = word == "git" or (seg[0].startswith(("$", "%")) and lower[:1] in (["push"], ["config"])) or \
            (bool(lower) and lower[0] == "push" and bool(re.search(r"\bgit\b", seg[0], re.I)))
        if not is_git:
            continue
        git_cwd, config, k = here, [], 0
        config_env = any(GIT_CONFIG_ENV_RE.match(name) for name in assigns)
        while k < len(args) and args[k].startswith("-"):
            name, eq, value = args[k].partition("=")
            if name in GIT_VALUE_OPTS and not eq:
                value = args[k + 1] if k + 1 < len(args) else ""
                k += 2
            else:
                k += 1
            if name == "-C" and value:
                git_cwd = _join(git_cwd, value)
            elif name == "-c":
                config.append(value)
            elif name == "--config-env":
                config.append(value.split("=", 1)[0] + "=")
                if SENSITIVE_CONFIG_RE.match(value.split("=", 1)[0]):
                    config_env = True
        if k >= len(args):
            continue
        sub, rest = args[k].lower(), args[k + 1:]
        extra = ["config"] if config_env else []
        if "xargs" in prefixes:
            extra.append("stdin")
        alias = next((c.split("=", 1)[1] for c in config if c.lower().startswith(f"alias.{sub}=")), None)
        if alias is not None:
            if alias.lstrip().startswith("!"):
                found += _mark(find_pushes(alias.lstrip()[1:] + " " + " ".join(rest), git_cwd, depth + 1), "alias")
                continue
            alias_tokens = alias.split()
            if alias_tokens and alias_tokens[0].lower() == "push":
                found.append(parse_push(alias_tokens[1:] + rest, git_cwd, config, ["alias"]))
            continue
        if sub == "push":
            found.append(parse_push(rest, git_cwd, config, extra))
        elif sub == "config" and _config_write(rest):
            found.append(_blocked("config-write", git_cwd))
    if stdin_shell:
        # A shell reading its commands from a pipe or a here-string runs the quoted text elsewhere on the line.
        for piece in re.findall(r"'([^']*)'|\"([^\"]*)\"", text):
            body = "".join(piece)
            if re.search(r"push", body, re.I):
                found += find_pushes(body, cwd, depth + 1)
    for intro, body in bodies:
        first = next(iter(_segments(intro)), [""])
        w = _word(next((t for t in first if not re.match(r"^\w+=", t)), ""))
        if w in SHELLS or w in POWERSHELLS or w == "cmd":
            found += find_pushes(body, cwd, depth + 1)
        elif INTERPRETERS_RE.match(w):
            found += _code_pushes(body, cwd, depth)
    return found


def detect(command: str, cwd: str = "") -> list[dict]:
    """The destructive pushes, each once."""
    out, seen = [], set()
    for p in find_pushes(command, cwd):
        key = json.dumps(p, sort_keys=True)
        if p["destructive"] and key not in seen:
            seen.add(key)
            out.append(p)
    return out


# ── Repos ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def _git(cwd: str, *args: str) -> str:
    try:
        run = subprocess.run(["git", *(["-C", cwd] if cwd else []), *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return run.stdout.strip() if run.returncode == 0 else ""


def _looks_local(text: str) -> bool:
    return bool(re.match(r"^(?:[A-Za-z]:[\\/]|[\\/]|~|\.\.?(?:[\\/]|$)|file://)", text)) or "\\" in text


def _slug(url: str) -> str:
    url = re.sub(r"^[a-z+]+://", "", url.strip(), flags=re.I)
    url = re.sub(r"^[^@/]+@", "", url)            # user@ or a token
    url = re.sub(r"\.git$", "", url.rstrip("/"), flags=re.I)
    parts = [p for p in re.split(r"[/:]", url) if p]
    return "/".join(parts[-2:]).lower() if len(parts) >= 2 else ""


def _local_key(path: str) -> str:
    path = re.sub(r"^file://", "", path)
    return "local:" + os.path.normcase(os.path.normpath(os.path.expanduser(path))).replace("\\", "/").rstrip("/").lower()


def grant_repo_key(repo: str) -> str:
    """How a grant's <repo> is compared: owner/name (from owner/name or a URL), or local:<path>. "" when it is a bare
    name, which could be anyone's repo."""
    repo = repo.strip().strip("\"'")
    if _looks_local(repo):
        return _local_key(repo)
    if "://" in repo or re.match(r"^[^/\s]+@[^:/\s]+:", repo):
        return _slug(repo)
    repo = re.sub(r"\.git$", "", repo.rstrip("/"), flags=re.I).lower()
    return repo if repo.count("/") == 1 and all(repo.split("/")) else ""


def push_repo_keys(push: dict) -> set[str]:
    """The names the push's destination answers to: owner/name of its push URL, or local:<path> for a local remote."""
    repo, cwd = push.get("repo") or "", push.get("cwd") or ""
    url = repo
    if repo and not (_looks_local(repo) or "/" in repo or ":" in repo):
        url = _git(cwd, "remote", "get-url", "--push", repo)
    if not url:
        return set()
    if _looks_local(url):
        return {_local_key(url)}
    slug = _slug(url)
    return {slug} if slug else set()


def redact(text: str) -> str:
    return re.sub(r"(://)[^/@\s]+@", r"\1***@", str(text or ""))[:400]


# ── Grants ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def in_linked_worktree(cwd: str | os.PathLike | None = None) -> bool:
    folder = Path(cwd or os.getcwd()).resolve()
    for here in (folder, *folder.parents):
        marker = here / ".git"
        if marker.exists():
            return marker.is_file()
    return False


def writer_refusal(env: dict | None = None, cwd: str | os.PathLike | None = None) -> str | None:
    env = os.environ if env is None else env
    if any(str(env.get(k) or "").strip() for k in WORKER_ENV_KEYS) or in_linked_worktree(cwd):
        return "a worker cannot write a force-push grant, its own or another task's; dispatch.py writes it from CoS's steer"
    if env.get("SWITCHBOARD_SCHEDULED_JOB") == "1" or env.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
        return "a scheduled job cannot write a force-push grant"
    return None


def state_dir() -> Path:
    """Main's .state: a worktree's .state links there; the hook's own copy lives in main."""
    worktree = os.environ.get("SWITCHBOARD_WORKTREE")
    if worktree and (Path(worktree) / ".state").exists():
        return Path(worktree) / ".state"
    top = _git("", "rev-parse", "--show-toplevel")
    if top and (Path(top) / "system" / "scripts" / "force_push_grant.py").exists():
        return Path(top) / ".state"
    return Path(__file__).resolve().parents[2] / ".state"


def grants_path() -> Path:
    override = os.environ.get("SWITCHBOARD_FORCE_PUSH_GRANT_FILE")
    if override and os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return Path(override)
    return state_dir() / GRANT_FILE


def log_path() -> Path:
    override = os.environ.get("SWITCHBOARD_FORCE_PUSH_LOG")
    if override and os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return Path(override)
    return state_dir() / LOG_FILE


@contextlib.contextmanager
def _locked(path: Path, wait: float = 5.0):
    """One writer at a time: CoS writing a grant and a hook marking one used must not undo each other."""
    lock = path.with_name(path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + wait
    fd = None
    while fd is None:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 30:
                    lock.unlink()   # a crashed writer's lock
                    continue
            except OSError:
                pass
            if time.time() > deadline:
                raise TimeoutError("the force-push grant file is busy")
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):
            lock.unlink()


def load(path: Path | None = None) -> list[dict]:
    path = path or grants_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("grants") if isinstance(data, dict) else None
    return [g for g in rows if isinstance(g, dict)] if isinstance(rows, list) else []


def save(rows: list[dict], path: Path | None = None) -> None:
    path = path or grants_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps({"grants": rows[-50:]}, indent=2) + "\n", encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:   # Dropbox or an antivirus holding the file on Windows
            if attempt == 4:
                with contextlib.suppress(OSError):
                    tmp.unlink()
                raise
            time.sleep(0.1)


def parse_refs(text: str) -> list[tuple[str, str]]:
    """`+main dev :old +refs/tags/v1` → [update main, update dev, delete old, update refs/tags/v1]."""
    out: set[tuple[str, str]] = set()
    for tok in re.split(r"[\s,]+", text.strip()):
        tok = tok.strip("\"'`")
        if tok.startswith("+"):
            tok = tok[1:]
        if tok.startswith(":") and len(tok) > 1:
            out.add(("delete", _ref(tok[1:])))
        elif tok and tok != ":":
            out.add(("update", _dst(tok)))
    return sorted(out)


def grant_fields(text: str) -> tuple[str, list[tuple[str, str]], str] | None:
    """(repo, refs, words) from a flush-left `Force-push grant:` line, or None. The repo must be owner/name, a URL or a
    local path: a bare name could be anyone's repo."""
    m = GRANT_LINE_RE.search(str(text or ""))
    if not m:
        return None
    refs = parse_refs(m.group(2))
    words = " ".join(m.group(3).split())
    if not refs or len(words) < 2 or not grant_repo_key(m.group(1)):
        return None
    return m.group(1), refs, words


def write_grant(task_id: str, repo: str, refs: list[tuple[str, str]], words: str, now: float | None = None,
                path: Path | None = None, by: str = "cos", env: dict | None = None,
                cwd: str | os.PathLike | None = None, checked: bool = False) -> dict:
    refusal = None if checked else writer_refusal(env, cwd)
    if refusal:
        raise PermissionError(refusal)
    key = grant_repo_key(repo)
    if not task_id or not key or not refs or len(" ".join(str(words or "").split())) < 2:
        raise ValueError("a grant names its task, its repo as owner/name or a URL, and its refs, and quotes the "
                         "owner's words")
    now = time.time() if now is None else now
    grant = {"id": os.urandom(8).hex(), "task": task_id, "repo": repo, "repo_key": key, "changes": [list(c) for c in refs],
             "words": " ".join(str(words).split())[:300], "by": by[:120], "at": int(now),
             "expires": int(now + GRANT_SECONDS), "used_at": None, "used_command": None}
    path = path or grants_path()
    with _locked(path):
        save(load(path) + [grant], path)
    return grant


def grant_from_steer(task_id: str, text: str, by: str = "dispatch.py steer", now: float | None = None,
                     path: Path | None = None, env: dict | None = None, cwd: str | os.PathLike | None = None,
                     checked: bool = False) -> dict | None:
    fields = grant_fields(text)
    if not fields:
        return None
    repo, refs, words = fields
    return write_grant(task_id, repo, refs, words, now=now, path=path, by=by, env=env, cwd=cwd, checked=checked)


def _log(entry: dict) -> None:
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _scheduled() -> bool:
    return os.environ.get("SWITCHBOARD_SCHEDULED_JOB") == "1" or os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0"


def consume(task: str, grant_id: str, shown: str, now: float | None = None, path: Path | None = None) -> bool:
    """Mark a grant used by this push. True when it is now used by exactly this push (or already was, within 60 s)."""
    now = time.time() if now is None else now
    path = path or grants_path()
    with _locked(path):
        rows = load(path)
        for g in rows:
            if g.get("task") == task and grant_id and g.get("id") == grant_id:
                if g.get("used_at") is None and now < float(g.get("expires") or 0):
                    g["used_at"], g["used_command"] = int(now), shown
                    save(rows, path)
                    return True
                return g.get("used_command") == shown and now - float(g.get("used_at") or 0) <= REUSE_SECONDS
    return False


def check(command: str, cwd: str = "", task_id: str | None = None, now: float | None = None,
          path: Path | None = None, repo_keys=push_repo_keys, consume_grant: bool = True) -> dict:
    """The hook's decision for one command: {"destructive", "allowed", "reason", "grant"}. With consume_grant=False the
    caller uses the grant (consume()) once every other rule has passed."""
    pushes = detect(command, cwd)
    if not pushes:
        return {"destructive": False, "allowed": True, "reason": "", "grant": None}
    now = time.time() if now is None else now
    task = os.environ.get("SWITCHBOARD_WORKER_TASK_ID", "") if task_id is None else task_id
    shown = redact(" ".join(command.split()))
    what = ", ".join(dict.fromkeys(REASON_TEXT.get(r, r) for p in pushes for r in p["reasons"]))
    reason = f"this `git push` can overwrite or delete remote history ({what})."
    grant_used = None
    if len(pushes) > 1:
        reason += " One force push per command, so it can be matched to a grant."
    elif not pushes[0]["grantable"]:
        reason += f" {pushes[0]['why_not'][0].upper()}{pushes[0]['why_not'][1:]}."
    elif not task or _scheduled():
        reason += " Only a worker holding the owner's force-push grant may run one."
    else:
        push = pushes[0]
        keys = None
        changes = sorted(tuple(c) for c in push["changes"])
        for g in reversed(load(path or grants_path())):
            if g.get("task") != task or sorted(tuple(c) for c in g.get("changes") or []) != changes:
                continue
            used = g.get("used_at")
            fresh = used is None and now < float(g.get("expires") or 0)
            again = used is not None and now - float(used) <= REUSE_SECONDS and g.get("used_command") == shown
            if not (fresh or again):
                continue
            if keys is None:
                keys = repo_keys(push)
            if not g.get("repo_key") or g.get("repo_key") not in keys:
                continue
            grant_used = g
            break
        if grant_used is not None and consume_grant:
            try:
                if not consume(task, grant_used.get("id"), shown, now, path):
                    grant_used = None
            except (OSError, TimeoutError):
                grant_used = None
        if grant_used is None:
            reason += (" No open force-push grant for this task matches this repo and exactly these refs "
                       f"({', '.join(('delete ' if c[0] == 'delete' else '+') + c[1] for c in changes)}).")
    allowed = grant_used is not None
    _log({"at": int(now), "task": task or None, "decision": "allow" if allowed else "deny", "command": shown,
          "cwd": cwd, "reasons": [r for p in pushes for r in p["reasons"]],
          "changes": [list(c) for p in pushes for c in p["changes"]],
          "grant": ({"words": grant_used.get("words"), "by": grant_used.get("by"), "at": grant_used.get("at")}
                    if grant_used else None)})
    return {"destructive": True, "allowed": allowed, "reason": "" if allowed else reason,
            "grant": {"task": task, "id": grant_used.get("id"), "command": shown} if allowed else None}


FIX = ("Ask the owner through ask-cos.sh; with their yes, CoS steers this task with a flush-left line "
       "`Force-push grant: <owner/repo> <refs>: <the owner's words>` and dispatch.py writes a one-time, 30-minute "
       "grant for exactly that push.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--cwd", default="")
    c.add_argument("--task-id")
    g = sub.add_parser("grant")
    g.add_argument("--task-id", required=True)
    g.add_argument("--line", required=True)
    s = sub.add_parser("status")
    s.add_argument("--task-id")
    args = ap.parse_args(argv)
    if args.cmd == "check":
        own = os.environ.get("SWITCHBOARD_WORKER_TASK_ID", "")
        task = own if own else args.task_id   # a worker checks only its own grant
        result = check(sys.stdin.read(), args.cwd, task)
        if not result["allowed"]:
            result["reason"] = f"{result['reason']} {FIX}"
        print(json.dumps(result))
        return 0
    if args.cmd == "grant":
        try:
            grant = grant_from_steer(args.task_id, args.line, by="force_push_grant.py grant (cos)")
        except (ValueError, PermissionError, OSError, TimeoutError) as exc:
            print(f"refused: {exc}")
            return 2
        if not grant:
            print("refused: the line must read `Force-push grant: <owner/repo or URL> <refs>: <the owner's words>`")
            return 2
        print(f"granted: {args.task_id} may force-push {grant['repo']} "
              f"{' '.join(('+' if c[0] == 'update' else ':') + c[1] for c in grant['changes'])} once, until "
              f"{time.strftime('%H:%M:%S', time.localtime(grant['expires']))} local time")
        return 0
    now = time.time()
    rows = [r for r in load() if not args.task_id or r.get("task") == args.task_id]
    for r in rows:
        state = "used" if r.get("used_at") else ("open" if now < float(r.get("expires") or 0) else "expired")
        print(f"{r.get('task')} {r.get('repo')} {' '.join(c[0] + ':' + c[1] for c in r.get('changes') or [])} {state}")
    if not rows:
        print("no grants")
    return 0


if __name__ == "__main__":
    sys.exit(main())

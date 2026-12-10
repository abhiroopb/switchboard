#!/usr/bin/env python3
"""Compile switchboard Python with the oldest interpreter that runs it (the "floor"), so 3.12-only syntax never lands.

Why: a nested f-string that reuses its enclosing quote, such as
`f"{'' if not rows else f' (max {max(r['attempts'] for r in rows)})'}"`, parses on Python 3.12+ (PEP 701) only.
A caller whose python resolves to an older interpreter cannot even import the file, so every call from that caller
dies, while test runs on a newer python all pass. A backslash inside an f-string expression breaks the same way.

The floor interpreter is `$SWITCHBOARD_PY_FLOOR_PYTHON`, else /usr/bin/python3. On Windows, set SWITCHBOARD_PY_FLOOR_PYTHON to
the oldest python.exe any switchboard caller can resolve (`py -0p` lists the installs). With no floor interpreter, a token
check runs instead when this python is 3.12 or newer: it finds the two 3.12-only f-string forms (a quote reused inside
a replacement field, a backslash in one) with the tokenizer, so a machine with one python still keeps them out of
code that ships to older installs. On an older python with no floor the check is skipped (exit 0, says so), because
that python already refuses those forms when it imports the file.

Usage (exit codes: 0 pass or skipped, 4 a file fails on the floor, 2 could not run):

    python system/scripts/py_floor_check.py scan [--repo <root>]            # every tracked .py under CODE_ROOTS
    python system/scripts/py_floor_check.py check --task-id rt-... [--repo R] # only what task/<id> changed
    python system/scripts/py_floor_check.py check --worktree <path>
    python system/scripts/py_floor_check.py files <path>...

report-to-cos.sh runs `check --task-id` before a done report lands (the "Python floor check" gate) and refuses on
exit 4. Kill switch: SWITCHBOARD_PY_FLOOR_CHECK_DISABLED=1. test_py_floor_check.py runs `scan` over the repo.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_FLOOR = "/usr/bin/python3"
# Code that runs. outputs/ and workstreams/ hold one-off build scripts that run by hand on a current python.
CODE_ROOTS = ("system/", ".agents/", "daemon/")
SKIP_PARTS = ("/_retired/", "/__pycache__/", "/node_modules/")
TIMEOUT_S = 120

# Runs inside the floor interpreter. compile() builds the code object (it catches what ast.parse lets through, such as
# a top-level return) and never runs it or writes a .pyc. One JSON line per failure.
_PARSER = r"""
import json, sys
for path in sys.stdin.read().split("\0"):
    if not path:
        continue
    try:
        with open(path, "rb") as fh:
            compile(fh.read(), path, "exec", dont_inherit=True)
    except SyntaxError as e:
        print(json.dumps({"path": path, "line": e.lineno, "error": e.msg, "text": (e.text or "").strip()}))
    except (OSError, ValueError) as e:
        print(json.dumps({"path": path, "line": None, "error": type(e).__name__ + ": " + str(e), "text": ""}))
"""


def token_check_available() -> bool:
    """The tokenizer marks f-string parts (FSTRING_START and friends) from Python 3.12 on."""
    return sys.version_info >= (3, 12)


def _quote_of(text: str) -> str:
    """The opening quote of a string or f-string token (one quote character, or three) after any prefix letters."""
    body = text.lstrip("rRbBuUfF")
    return body[:3] if body[:3] in ("'''", '"""') else body[:1]


def pep701_forms(src: str) -> list[tuple[int, str]]:
    """(line, problem) for each 3.12-only f-string form in src, read with the 3.12+ tokenizer.

    Before 3.12 a replacement field ({...}) could not hold the enclosing f-string's quote character or a backslash.
    Only a single-character outer quote is checked for reuse: inside a triple-quoted f-string a single quote of the
    same kind was always allowed."""
    import tokenize
    found: list[tuple[int, str]] = []
    stack: list[list] = []   # per open f-string: [quote, brace depth inside it]
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(src).readline))
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return found
    for tok in tokens:
        in_field = bool(stack) and stack[-1][1] > 0
        if tok.type == tokenize.FSTRING_START:
            if in_field:
                q = _quote_of(tok.string)
                if any(len(o) == 1 and q[:1] == o for o, _ in stack):
                    found.append((tok.start[0], "f-string reuses an enclosing quote inside {...}"))
            stack.append([_quote_of(tok.string), 0])
        elif tok.type == tokenize.FSTRING_END:
            if stack:
                stack.pop()
        elif not stack:
            continue
        elif tok.type == tokenize.OP and tok.string == "{":
            stack[-1][1] += 1
        elif tok.type == tokenize.OP and tok.string == "}":
            stack[-1][1] = max(0, stack[-1][1] - 1)
        elif in_field and tok.type == tokenize.STRING:
            q = _quote_of(tok.string)
            if any(len(o) == 1 and q[:1] == o for o, _ in stack):
                found.append((tok.start[0], "string reuses an enclosing f-string quote inside {...}"))
            if "\\" in tok.string:
                found.append((tok.start[0], "backslash inside an f-string's {...}"))
        elif in_field and tok.type == tokenize.COMMENT:
            found.append((tok.start[0], "comment inside an f-string's {...}"))
    return sorted(set(found))


def token_check(root: Path, rels: list[str]) -> list[dict]:
    fails = []
    for rel in rels:
        path = root / rel
        try:
            src = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as e:
            fails.append({"path": rel, "line": None, "error": type(e).__name__ + ": " + str(e), "text": ""})
            continue
        lines = src.splitlines()
        for line, problem in pep701_forms(src):
            text = lines[line - 1].strip() if 0 < line <= len(lines) else ""
            fails.append({"path": rel.replace(os.sep, "/"), "line": line, "error": problem, "text": text})
    return fails


def floor_python() -> str | None:
    cand = os.environ.get("SWITCHBOARD_PY_FLOOR_PYTHON") or DEFAULT_FLOOR
    return cand if Path(cand).is_file() and os.access(cand, os.X_OK) else None


def floor_version(py: str) -> str:
    out = subprocess.run([py, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"],
                         capture_output=True, text=True, timeout=30)
    return out.stdout.strip() or "?"


def is_code(rel: str) -> bool:
    rel = rel.replace(os.sep, "/")
    return rel.endswith(".py") and rel.startswith(CODE_ROOTS) and not any(p in "/" + rel for p in SKIP_PARTS)


def git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.returncode}")
    return proc.stdout


def tracked_code(root: Path) -> list[str]:
    return sorted(p for p in git(root, "ls-files", "-z", "--", "*.py").split("\0") if p and is_code(p))


def task_worktree(repo: Path, task_id: str) -> Path:
    current, want = None, f"branch refs/heads/task/{task_id}"
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            current = line[len("worktree "):]
        elif line == want and current and Path(current).is_dir():
            return Path(current).resolve()
    raise LookupError(f"no worktree for task/{task_id}")


def changed_code(root: Path, base: str) -> list[str]:
    """Code files the worktree changed against its merge base, committed or not, untracked included."""
    base_sha = git(root, "merge-base", "HEAD", base).strip()
    names = git(root, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=d", base_sha).split("\0")
    names += git(root, "ls-files", "-z", "--others", "--exclude-standard").split("\0")
    return sorted({n for n in names if n and is_code(n) and (root / n).is_file()})


def compile_on_floor(py: str, root: Path, rels: list[str]) -> list[dict]:
    if not rels:
        return []
    proc = subprocess.run([py, "-I", "-c", _PARSER], input="\0".join(rels), capture_output=True, text=True,
                          cwd=str(root), timeout=TIMEOUT_S)
    if proc.returncode != 0:
        raise RuntimeError(f"floor interpreter exited {proc.returncode}: {proc.stderr.strip()[-400:]}")
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


def describe(fails: list[dict], version: str) -> str:
    lines = [f"{len(fails)} file(s) do not compile on Python {version} (the oldest python that runs switchboard):"]
    for f in fails:
        lines.append(f"  {f['path']}:{f['line']}: {f['error']}" + (f"\n      {f['text']}" if f["text"] else ""))
    lines.append("Fix: no reused quote or backslash inside an f-string's {...}. Hoist the expression into a local first.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--repo", default=None)
    c = sub.add_parser("check")
    c.add_argument("--task-id")
    c.add_argument("--worktree")
    c.add_argument("--repo", default=None)
    c.add_argument("--base", default="main")
    f = sub.add_parser("files")
    f.add_argument("paths", nargs="+")
    for p in (s, c, f):
        p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    py = floor_python()
    if not py and not token_check_available():
        print(f"skipped: no floor interpreter ({os.environ.get('SWITCHBOARD_PY_FLOOR_PYTHON') or DEFAULT_FLOOR} not found)")
        return 0
    try:
        if args.cmd == "files":
            root, rels = Path.cwd(), [str(Path(p)) for p in args.paths]
        else:
            repo = Path(args.repo or git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
            if args.cmd == "scan":
                root, rels = repo, tracked_code(repo)
            elif args.worktree:
                root = Path(args.worktree).expanduser().resolve()
                rels = changed_code(root, args.base)
            elif args.task_id:
                root = task_worktree(repo, args.task_id)
                rels = changed_code(root, args.base)
            else:
                ap.error("check needs --task-id or --worktree")
        if py:
            version = floor_version(py)
            fails = compile_on_floor(py, root, rels)
        else:
            version = "older than 3.12 (token check on %d.%d.%d; set SWITCHBOARD_PY_FLOOR_PYTHON for a full compile)" % sys.version_info[:3]
            py = "token-check"
            fails = token_check(root, rels)
    except LookupError as e:
        print(f"skipped: {e}")
        return 0
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        print(f"could not run: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"floor": py, "version": version, "checked": len(rels), "failures": fails}))
    elif fails:
        print(describe(fails, version))
    else:
        print(f"ok: {len(rels)} file(s) compile on Python {version}" + ("" if py == "token-check" else f" ({py})"))
    return 4 if fails else 0


if __name__ == "__main__":
    sys.exit(main())

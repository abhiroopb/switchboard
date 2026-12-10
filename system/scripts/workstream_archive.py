#!/usr/bin/env python3
"""Archive and restore a workstream folder as one committed action.

AGENTS.md: a workstream that turns Done moves to workstreams/_archive/ with a README
re-render in the same action, and `config.yaml status: done` is the archive trigger,
with CONTEXT's status line in step. Before this module the two archive paths
(command-center-action.sh archive and archive-workstream.sh) only moved the folder:

  * `command-center-action.sh archive <slug>` left the move uncommitted on main (two
    tracked files deleted, the archive folder untracked) and config.yaml at status: active,
    and it had to be fixed by hand.
  * Another uncommitted archive sat on main for days.

`archive` now sets config.yaml `status: done` and the CONTEXT status line to Done,
moves the folder, re-renders workstreams/README.md, and on the main checkout commits
exactly those paths (the old tracked files as deletions, the new ones as additions,
the README). In a task worktree nothing is committed: finish commits the branch.
Re-running it on an archived slug repairs a move that was left uncommitted.

`restore` is the reverse, used by the router when new work names an archived
workstream (reuse the archived owner, never scaffold a duplicate). The folder comes back to workstreams/<slug>, status active, and
the README lists it again. Live work stays where every tool looks for it; nothing
works inside _archive/.

Private workstreams (system/config/private-workstreams.txt) keep their rule in
_archive/: only CONTEXT.md and config.yaml are ever staged.

CLI:
  workstream_archive.py archive <slug> [--root DIR] [--no-commit] [--json]
  workstream_archive.py restore <slug> [--root DIR] [--no-commit] [--json]
  workstream_archive.py set-status <slug> <status> [--root DIR]
Exit 0 on success or a no-op, 1 when refused (a name conflict, no such workstream).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

README_REL = "workstreams/README.md"
ARCHIVE_DIR = "workstreams/_archive"
_DATED = re.compile(r"-\d{4}-\d{2}-\d{2}$")
# "## Status: Active, private (...)", "Status: Done", "**Status:** Paused - waiting".
_STATUS_LINE = re.compile(
    r"^(?P<prefix>[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*)?Status(?:\*\*)?[ \t]*:[ \t]*(?:\*\*[ \t]*)?)"
    r"(?P<word>[A-Za-z][A-Za-z -]*?)(?P<rest>(?:[ \t]*[,(;.:]| - | — |\*\*|[ \t]*\r?$).*)$",
    re.IGNORECASE | re.MULTILINE)
CONTEXT_WORD = {"done": "Done", "active": "Active", "paused": "Paused", "cancelled": "Cancelled",
                "resolved": "Resolved", "waiting": "Waiting"}


class Refused(Exception):
    """The action would overwrite or lose a file; nothing was changed."""


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")


def resolve_root(explicit: str = "") -> Path:
    """--root, else the checkout holding the cwd (never this script's own path)."""
    if explicit:
        return Path(explicit).resolve()
    top = _git(Path.cwd(), "rev-parse", "--show-toplevel")
    if top.returncode == 0 and top.stdout.strip():
        return Path(top.stdout.strip()).resolve()
    return Path.cwd().resolve()


def live_dir(root: Path, slug: str) -> Path:
    return root / "workstreams" / slug


def archived_dir(root: Path, slug: str) -> Path | None:
    """The archived folder for `slug`: _archive/<slug>, else the newest dated
    _archive/<slug>-YYYY-MM-DD that holds a CONTEXT.md. None when there is none."""
    archive = root / ARCHIVE_DIR
    exact = archive / slug
    if (exact / "CONTEXT.md").is_file():
        return exact
    try:
        dated = [d for d in archive.iterdir() if d.is_dir() and d.name.startswith(slug + "-")
                 and _DATED.fullmatch(d.name[len(slug):]) and (d / "CONTEXT.md").is_file()]
    except OSError:
        return None
    return max(dated, key=lambda d: d.name) if dated else None


def is_archived(root: Path, slug: str) -> bool:
    """True when `slug` has an archived folder and no live CONTEXT.md."""
    return bool(slug) and not (live_dir(root, slug) / "CONTEXT.md").is_file() and archived_dir(root, slug) is not None


# --- status edits --------------------------------------------------------------------------

def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def _write(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))   # LF kept as read; never text-mode CRLF on Windows


def set_config_status(folder: Path, status: str) -> bool:
    """config.yaml `status: <status>`; appended when absent. True when the file changed."""
    path = folder / "config.yaml"
    if not path.is_file():
        return False
    text = _read(path)
    line = f"status: {status}"
    if re.search(r"^status:.*$", text, re.MULTILINE):
        new = re.sub(r"^status:.*$", line, text, count=1, flags=re.MULTILINE)
    else:
        new = text + ("" if text.endswith("\n") or not text else "\n") + line + "\n"
    if new == text:
        return False
    _write(path, new)
    return True


def set_context_status(folder: Path, status: str) -> bool:
    """The first status line of CONTEXT.md names `status` ("## Status: Active, private (...)"
    becomes "## Status: Done, private (...)"). With no status line, one goes under the title."""
    path = folder / "CONTEXT.md"
    if not path.is_file():
        return False
    text = _read(path)
    word = CONTEXT_WORD.get(status.lower(), status.title())
    match = _STATUS_LINE.search(text)
    if match:
        if match.group("word").strip().lower() == word.lower():
            return False
        new = text[:match.start("word")] + word + text[match.end("word"):]
    else:
        eol = "\r\n" if "\r\n" in text else "\n"   # keep the file's own line endings
        lines = text.split(eol)
        at = next((i + 1 for i, l in enumerate(lines) if l.startswith("# ")), 0)
        lines[at:at] = ["", f"Status: {word}"] if at else [f"Status: {word}", ""]
        new = eol.join(lines)
    _write(path, new)
    return True


def set_status(root: Path, slug: str, status: str, folder: Path | None = None) -> dict:
    """config.yaml and the CONTEXT status line, in `folder` (a routines/ folder, say),
    else the live or archived workstream folder."""
    folder = folder or live_dir(root, slug)
    if not (folder / "config.yaml").is_file() and not (folder / "CONTEXT.md").is_file():
        folder = archived_dir(root, slug) or folder
    if not folder.is_dir():
        raise Refused(f"no workstream folder for {slug}")
    return {"config": set_config_status(folder, status), "context": set_context_status(folder, status),
            "folder": folder.resolve().as_posix()}


# --- moving --------------------------------------------------------------------------------

def _conflicts(src: Path, dst: Path) -> list[str]:
    """Files under src whose path already holds a file under dst."""
    out: list[str] = []
    if not dst.exists():
        return out
    for path in src.rglob("*"):
        if path.is_dir():
            continue
        target = dst / path.relative_to(src)
        if target.exists() or target.is_symlink():
            out.append(f"{dst.name}/{path.relative_to(src).as_posix()}")
    return out


def _move_tree(src: Path, dst: Path) -> None:
    """Move src to dst. When dst exists (gitignored leftovers such as private/ or inbox/
    kept the old folder alive), merge into it file by file; the caller has already
    checked that no file is overwritten."""
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(src, dst)
        except OSError:
            shutil.move(str(src), str(dst))
        return
    for path in sorted(src.rglob("*"), key=lambda p: len(p.parts)):
        if path.is_dir():
            continue
        target = dst / path.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(target))
    for folder in sorted((p for p in src.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            folder.rmdir()
        except OSError:
            pass
    try:
        src.rmdir()
    except OSError:
        pass


def _files(root: Path, rel: str) -> list[str]:
    """Paths git tracks under rel, plus untracked files there that no ignore rule hides."""
    tracked = _git(root, "ls-files", "-z", "--", rel)
    others = _git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", rel)
    names = [n for out in (tracked, others) if out.returncode == 0 for n in out.stdout.split("\0") if n]
    return list(dict.fromkeys(names))


def _render_readme(root: Path) -> bool:
    script = root / "system" / "scripts" / "render-workstreams-readme.py"
    if not script.is_file():
        script = SCRIPTS / "render-workstreams-readme.py"
    result = subprocess.run([sys.executable, str(script), "--root", str(root), "--write"],
                            capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=str(root))
    return result.returncode == 0


def _is_linked_worktree(root: Path) -> bool:
    try:
        from repo_paths import main_checkout
        return main_checkout(root).resolve() != root.resolve()
    except Exception:  # noqa: BLE001  (no git: treat as a plain folder, commit is skipped below)
        return False


def _private_filter(root: Path, rels: list[str]) -> list[str]:
    try:
        import private_workstreams
        private = private_workstreams.slugs(root)
    except Exception:  # noqa: BLE001  (an unreadable list must fail closed: stage nothing private)
        return [r for r in rels if PurePosixPath(r).name in {"CONTEXT.md", "config.yaml"} or r == README_REL]
    def undated(rel: str) -> str:
        # _archive/<slug>-YYYY-MM-DD keeps <slug>'s private rule.
        parts = rel.split("/")
        if len(parts) > 2 and parts[1] == "_archive" and _DATED.search(parts[2]):
            parts[2] = _DATED.sub("", parts[2])
        return "/".join(parts)
    return [r for r in rels if not private_workstreams.is_private_path(r, private)
            and not private_workstreams.is_private_path(undated(r), private)]


def _landing_lock(root: Path, wait_seconds: float):
    """dispatch.py's landing lock, waited for up to wait_seconds, so an archive commit
    never moves main under a landing's fast-forward. Returns an open handle or None."""
    try:
        import fcntl  # type: ignore[import-not-found]
    except ImportError:
        import flock_compat as fcntl  # type: ignore[no-redef]
    path = Path(os.environ.get("SWITCHBOARD_LOCKS_DIR") or root / ".amp" / "locks") / "landing.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except (BlockingIOError, OSError):
            if time.monotonic() >= deadline:
                handle.close()
                return None
            time.sleep(0.5)


def _git_paths(root: Path, rels: list[str], *args: str) -> subprocess.CompletedProcess:
    """git <args> with `rels` as NUL-separated pathspecs on stdin. A folder of 150 files
    passed on the command line overran Windows' 32K limit (WinError 206) after the move."""
    return subprocess.run(["git", "-C", str(root), *args, "--pathspec-from-file=-", "--pathspec-file-nul"],
                          input="\0".join(rels) + "\0", capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def _head_tree(root: Path, scope: list[str] | None) -> dict[str, str]:
    """{path: blob id} for every file HEAD holds under `scope`. Empty on any git error."""
    if not scope:
        return {}
    tree = _git(root, "ls-tree", "-r", "-z", "HEAD", "--", *scope)
    if tree.returncode:
        return {}
    out: dict[str, str] = {}
    for entry in tree.stdout.split("\0"):
        meta, sep, path = entry.partition("\t")
        fields = meta.split()
        if sep and len(fields) == 3 and fields[1] == "blob":
            out[path] = fields[2]
    return out


def _already_in_head(root: Path, on_disk: list[str], scope: list[str] | None,
                     tree: dict[str, str] | None = None) -> set[str]:
    """Files in `on_disk` whose exact bytes HEAD already holds under `scope` (a moved or
    unchanged file). Committing them adds nothing to history, so they skip the
    private-identifier pass. One archive moved 280,000 lines of
    message ids, about 4 ms a line through the PBKDF2 matcher, so the owner's done close
    hung for many minutes after the move. Blob ids come from git itself (filters applied the
    way `git add` would), so an edited file never matches. Any git error matches nothing:
    every file is scanned as before. Trade-off, on purpose: a value listed after its file was
    committed moves into _archive/ unchanged instead of being withheld at the new path. It is
    in history already, and auto-push's guard reads a move as added lines and still refuses it."""
    head_blobs = set((_head_tree(root, scope) if tree is None else tree).values())
    if not on_disk or not head_blobs:
        return set()
    hashed = subprocess.run(["git", "-C", str(root), "hash-object", "--stdin-paths"], input="\n".join(on_disk) + "\n",
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    ids = hashed.stdout.split()
    if hashed.returncode or len(ids) != len(on_disk):
        return set()
    return {rel for rel, blob in zip(on_disk, ids) if blob in head_blobs}


def _head_lines(root: Path, rels: list[str], scope: list[str] | None, tree: dict[str, str]) -> dict[str, set[bytes]]:
    """{rel: lines its HEAD copy holds}, for edited files. The HEAD copy is the same path,
    else the same path under another scope folder (workstreams/<slug>/CONTEXT.md for
    _archive/<slug>/CONTEXT.md). Those lines are already in history, so only new lines
    need the private-identifier check: a 234 KB CONTEXT.md is about 30 s of matching."""
    out: dict[str, set[bytes]] = {}
    folders = [f.rstrip("/") + "/" for f in scope or []]
    for rel in rels:
        suffix = next((rel[len(f):] for f in folders if rel.startswith(f)), None)
        candidates = [rel] + ([f + suffix for f in folders] if suffix else [])
        blob = next((tree[c] for c in candidates if c in tree), None)
        if blob is None:
            continue
        shown = subprocess.run(["git", "-C", str(root), "cat-file", "blob", blob], capture_output=True)
        if shown.returncode == 0:
            out[rel] = set(shown.stdout.split(b"\n"))
    return out


def commit_paths(root: Path, rels: list[str], message: str, scope: list[str] | None = None,
                 lock: bool = True) -> dict:
    """Commit exactly `rels` on the main checkout as the switchboard worker: new files added by
    explicit path, deletions recorded, listed private identifiers redacted first, anything
    else staged left alone. `scope` (folders) bounds the "anything to commit?" check. A task
    worktree never commits here."""
    rels = [r for r in _private_filter(root, sorted(set(rels))) if not r.startswith(":")]
    if not rels:
        return {"committed": False, "reason": "nothing to commit"}
    if _git(root, "rev-parse", "--is-inside-work-tree").returncode:
        return {"committed": False, "reason": f"{root} is not a git checkout"}
    if _is_linked_worktree(root):
        return {"committed": False, "reason": "task worktree; finish commits the branch"}
    # ls-files takes no --pathspec-from-file: list the few scope folders instead.
    tracked_out = _git(root, "ls-files", "-z", "--", *(scope or []), README_REL) if scope else _git(root, "ls-files", "-z")
    tracked = {n for n in tracked_out.stdout.split("\0") if n} if tracked_out.returncode == 0 else set()
    rels = [r for r in rels if r in tracked or (root / r).exists()]   # a path neither tracked nor on disk is an error
    changed = _git(root, "status", "--porcelain", "-z", "--", *(scope or [])) if scope else None
    if changed is not None and changed.returncode == 0 and not changed.stdout.strip("\0").strip() \
            and not _git(root, "diff", "--quiet", "HEAD", "--", README_REL).returncode:
        return {"committed": False, "reason": "already committed"}
    import owner_tabs
    import private_identifiers
    handle = _landing_lock(root, float(os.environ.get("SWITCHBOARD_ARCHIVE_LOCK_WAIT") or 60)) if lock else None
    if lock and handle is None:
        owner_tabs.note_own_write(root, [r for r in rels if (root / r).is_file()])
        return {"committed": False, "reason": "a landing held the lock for 60s; left for the next archive run"}
    try:
        on_disk = [r for r in rels if (root / r).is_file()]
        head_scope = [*scope, README_REL] if scope else None
        tree = _head_tree(root, head_scope)
        unchanged = _already_in_head(root, on_disk, head_scope, tree)
        scan = [r for r in on_disk if r not in unchanged]
        redacted = private_identifiers.redact_files(root, scan, _head_lines(root, scan, scope, tree))
        if redacted["status"] == "error":
            owner_tabs.note_own_write(root, on_disk)
            return {"committed": False, "reason": f"private identifier list unreadable; not committed "
                                                  f"({redacted.get('reason', '')})"[:200]}
        new = [r for r in rels if r not in tracked]
        if new:
            add = _git_paths(root, new, "add")
            if add.returncode:
                _git_paths(root, new, "reset", "-q")
                owner_tabs.note_own_write(root, on_disk)
                return {"committed": False, "reason": (add.stderr or add.stdout).strip()[:200] or "git add failed"}
        commit = _git_paths(root, rels, "-c", "user.name=switchboard worker", "-c", "user.email=switchboard-worker@local",
                            "commit", "-q", "-m", message)
        if commit.returncode:
            if new:
                _git_paths(root, new, "reset", "-q")
            owner_tabs.note_own_write(root, on_disk)
            return {"committed": False, "reason": (commit.stderr or commit.stdout).strip()[:200] or "git commit failed"}
        owner_tabs.forget_own_write(root, on_disk)
        return {"committed": True, "commit": _git(root, "rev-parse", "--short", "HEAD").stdout.strip(),
                **({"withheld": redacted["kinds"]} if redacted["status"] == "redacted" else {})}
    finally:
        if handle is not None:
            handle.close()


def archive(root: Path, slug: str, commit: bool = True, lock: bool = True) -> dict:
    """Set status done, move workstreams/<slug> to _archive/<slug>, re-render the README,
    commit. Idempotent: an archived slug gets its status and any uncommitted move fixed."""
    if not slug or slug.startswith("_") or "/" in slug or "\\" in slug:
        raise Refused(f"not a workstream slug: {slug!r}")
    src = live_dir(root, slug)
    dst = root / ARCHIVE_DIR / slug
    old_rels = _files(root, f"workstreams/{slug}")
    moved = False
    if src.is_dir():
        if (dst / "CONTEXT.md").is_file() and (src / "CONTEXT.md").is_file():
            raise Refused(f"both workstreams/{slug} and {ARCHIVE_DIR}/{slug} hold a CONTEXT.md; fold one into the "
                          f"other by hand, nothing was moved")
        clash = _conflicts(src, dst)
        if clash:
            raise Refused(f"{ARCHIVE_DIR}/{slug} already holds {', '.join(clash[:5])}; nothing was moved")
        _move_tree(src, dst)   # a leftover-only folder (private/, .signals/) merges into the archive
        moved = True
    else:
        found = archived_dir(root, slug)
        if found is None:
            raise Refused(f"no workstream {slug} in workstreams/ or {ARCHIVE_DIR}/")
        dst = found
    set_config_status(dst, "done")
    set_context_status(dst, "done")
    rendered = _render_readme(root)
    new_rels = _files(root, dst.relative_to(root).as_posix())
    out = {"slug": slug, "action": "archive", "moved": moved, "path": dst.relative_to(root).as_posix(),
           "readme_rendered": rendered}
    if commit:
        why = "moved to _archive, status done" if moved else "archive status and move committed"
        out["commit"] = commit_paths(root, [*old_rels, *new_rels, README_REL], f"{slug}: archive workstream ({why})",
                                     scope=[f"workstreams/{slug}", dst.relative_to(root).as_posix()], lock=lock)
    return out


def restore(root: Path, slug: str, commit: bool = True, lock: bool = True, why: str = "new work named it") -> dict:
    """Bring an archived workstream back to workstreams/<slug> with status active,
    re-render the README, commit. A live workstream is left as it is."""
    if (live_dir(root, slug) / "CONTEXT.md").is_file():
        return {"slug": slug, "action": "restore", "restored": False, "reason": "already live",
                "path": f"workstreams/{slug}"}
    src = archived_dir(root, slug)
    if src is None:
        raise Refused(f"no archived workstream {slug} in {ARCHIVE_DIR}/")
    dst = live_dir(root, slug)
    clash = _conflicts(src, dst)
    if clash:
        raise Refused(f"workstreams/{slug} already holds {', '.join(clash[:5])}; nothing was restored")
    old_rels = _files(root, src.relative_to(root).as_posix())
    _move_tree(src, dst)
    set_config_status(dst, "active")
    set_context_status(dst, "active")
    rendered = _render_readme(root)
    new_rels = _files(root, f"workstreams/{slug}")
    out = {"slug": slug, "action": "restore", "restored": True, "from": src.relative_to(root).as_posix(),
           "path": f"workstreams/{slug}", "readme_rendered": rendered}
    if commit:
        out["commit"] = commit_paths(root, [*old_rels, *new_rels, README_REL],
                                     f"{slug}: restore workstream from _archive ({why}), status active",
                                     scope=[f"workstreams/{slug}", src.relative_to(root).as_posix()], lock=lock)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("archive", "restore"):
        p = sub.add_parser(name)
        p.add_argument("slug")
        p.add_argument("--root", default="")
        p.add_argument("--no-commit", action="store_true")
        p.add_argument("--json", action="store_true")
    p = sub.add_parser("set-status")
    p.add_argument("slug")
    p.add_argument("status")
    p.add_argument("--root", default="")
    p.add_argument("--folder", default="", help="the folder to edit, when it is not workstreams/<slug>")
    args = parser.parse_args(argv)
    root = resolve_root(args.root)
    try:
        if args.cmd == "set-status":
            out = set_status(root, args.slug, args.status, Path(args.folder) if args.folder else None)
        elif args.cmd == "archive":
            out = archive(root, args.slug, commit=not args.no_commit)
        else:
            out = restore(root, args.slug, commit=not args.no_commit, why="restore command")
    except Refused as error:
        print(json.dumps({"slug": args.slug, "refused": str(error)}) if getattr(args, "json", False)
              else f"workstream_archive: refused: {error}", file=sys.stdout if getattr(args, "json", False) else sys.stderr)
        return 1
    if getattr(args, "json", False) or args.cmd == "set-status":
        print(json.dumps(out))
    else:
        commit = out.get("commit") or {}
        done = f"committed {commit.get('commit')}" if commit.get("committed") else f"not committed: {commit.get('reason')}"
        print(f"workstream_archive: {args.cmd} {args.slug} -> {out.get('path')} ({done if commit else 'no commit asked'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

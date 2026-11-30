#!/usr/bin/env python3
"""Find and break NTFS hard links on files that Dropbox syncs.

Why: Dropbox on Windows cannot sync a file that has more than one hard link. It lists the
file under Sync issues as "To sync this file, give Dropbox permission to access it", and
the "Open permissions" button hangs the window. The trigger was `git clone <local path>`
of a repo inside Dropbox (Development/switchboard): a local clone hard-links every loose
object, so the synced repo's .git/objects shared inodes with worker scratch clones.

    python3 system/scripts/dropbox_hardlinks.py scan <path> [<path> ...] [--list]
    python3 system/scripts/dropbox_hardlinks.py fix  <path> [<path> ...] [--dry-run]

scan prints JSON: how many files under each path have more than one link, grouped by
folder. fix gives each such file its own copy: same bytes, same mtime, same read-only
flag, at the same path. Nothing is deleted. The other links (the scratch clones) keep the
old copy; only its read-only flag is cleared, because Windows refuses to replace a
read-only file. Every replaced file is re-read and its hash checked against the original.

switchboard's own shared-state hard links (lib/winlink.py, main to worktree) are by design and
are never touched: fix refuses a path inside a switchboard checkout's system/ folder.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

TMP_SUFFIX = ".hardlink-split.tmp"


def linked_files(root: Path):
    """Yield every regular file under root (or root itself) with st_nlink > 1. Symlinks and
    junctions are not followed."""
    if root.is_file():
        candidates = [root]
    else:
        candidates = (Path(dp) / f for dp, _dns, fns in os.walk(root) for f in fns)
    for path in candidates:
        if path.name.endswith(TMP_SUFFIX):
            continue
        try:
            st = os.stat(path, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            yield path, st


def _group(path: Path, root: Path) -> str:
    try:
        rel = path.relative_to(root)
    except ValueError:
        return str(path.parent)
    parts = rel.parts[:-1]
    return "/".join(parts[:3]) if parts else "."


def scan(roots: list[Path], list_paths: bool = False) -> dict:
    out: dict = {"total": 0, "roots": {}}
    for root in roots:
        groups: collections.Counter = collections.Counter()
        paths = []
        for path, _st in linked_files(root):
            groups[_group(path, root)] += 1
            paths.append(str(path))
        entry = {"count": len(paths), "by_folder": dict(groups.most_common())}
        if list_paths:
            entry["paths"] = paths
        out["roots"][str(root)] = entry
        out["total"] += len(paths)
    return out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def protected(path: Path) -> bool:
    """A switchboard checkout's shared-state files are hard-linked on purpose (lib/winlink.py)."""
    resolved = path.resolve()
    for parent in resolved.parents:
        if (parent / "AGENTS.md").is_file() and (parent / "system" / "scripts" / "dispatch.py").is_file():
            try:
                rel = resolved.relative_to(parent)
            except ValueError:
                return False
            # dispatch links ignored files under these folders and at the root (dispatch.py share step)
            return bool(rel.parts) and (len(rel.parts) == 1 or rel.parts[0] in
                                        {"system", "people", "local", ".state", "notes", ".amp"})
    return False


def split_link(path: Path) -> bool:
    """Give path its own copy of its content. Returns False when it already has one link (its
    partner was split earlier in the same run). Raises on any mismatch, leaving path as it was."""
    st = os.stat(path, follow_symlinks=False)
    if st.st_nlink < 2:
        return False
    before = _sha256(path)
    read_only = not (st.st_mode & stat.S_IWRITE)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=TMP_SUFFIX)
    tmp = Path(tmp_name)
    try:
        with open(path, "rb") as src, os.fdopen(fd, "wb") as dst:
            for chunk in iter(lambda: src.read(1 << 20), b""):
                dst.write(chunk)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        if _sha256(tmp) != before:
            raise OSError(f"copy of {path} does not match")
        if read_only:
            os.chmod(path, st.st_mode | stat.S_IWRITE)   # Windows will not replace a read-only file
        os.replace(tmp, path)
    except BaseException:
        if read_only and path.exists() and os.stat(path).st_ino == st.st_ino:
            os.chmod(path, st.st_mode)   # the replace did not happen: put the flag back
        if tmp.exists():
            os.chmod(tmp, stat.S_IWRITE | stat.S_IREAD)
            tmp.unlink()   # only the copy this call made
        raise
    if read_only:
        os.chmod(path, st.st_mode & ~(stat.S_IWRITE | stat.S_IWGRP | stat.S_IWOTH))
    after = os.stat(path, follow_symlinks=False)
    if after.st_nlink != 1 or _sha256(path) != before:
        raise OSError(f"{path} still linked or changed after the split")
    return True


def fix(roots: list[Path], dry_run: bool = False) -> dict:
    done, skipped, failed = 0, [], []
    for root in roots:
        for path, _st in list(linked_files(root)):
            if protected(path):
                skipped.append(str(path))
                continue
            if dry_run:
                done += 1
                continue
            try:
                done += split_link(path)
            except OSError as error:
                failed.append({"path": str(path), "error": str(error)})
    return {"split": done, "dry_run": dry_run, "skipped_protected": len(skipped),
            "failed": failed, "remaining": scan(roots)["total"] if not dry_run else None}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("paths", nargs="+", type=Path)
    s.add_argument("--list", action="store_true", help="print every linked path")
    f = sub.add_parser("fix")
    f.add_argument("paths", nargs="+", type=Path)
    f.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "scan":
        print(json.dumps(scan(args.paths, args.list), indent=2))
        return 0
    result = fix(args.paths, args.dry_run)
    print(json.dumps(result, indent=2))
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())

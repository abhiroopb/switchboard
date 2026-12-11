#!/usr/bin/env python3
"""render-workstreams-readme.py from a task worktree, against main's checkout.

Covers the two cases rt-00000000021b fixed, plus the older ones
the merge already handled:
- an archive folder that exists only on main stays listed even when an active
  workstream shares its name (example-epsilon, dropped by the example-alpha render);
- a tracked workstream that main deleted without a commit, untouched by the
  branch, is not re-added (example-delta, re-added by the example-gamma render).
Hermetic: a throwaway git repo and linked worktree in a temp folder.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
SPEC = importlib.util.spec_from_file_location("render_workstreams_readme", SCRIPT_DIR / "render-workstreams-readme.py")
render = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(render)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def workstream(root: Path, rel: str, status: str = "active") -> None:
    folder = root / "workstreams" / rel
    folder.mkdir(parents=True, exist_ok=True)
    name = Path(rel).name
    (folder / "CONTEXT.md").write_text(f"# {name}\n")
    (folder / "config.yaml").write_text(f"name: {name}\nstatus: {status}\nnext_step: Do the next thing.\n")


class RenderFromWorktreeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.main = base / "main"
        self.main.mkdir()
        git(self.main, "init", "-q", "-b", "main")
        git(self.main, "config", "user.email", "test@example.invalid")
        git(self.main, "config", "user.name", "Test")
        git(self.main, "config", "core.autocrlf", "false")
        workstream(self.main, "alpha")
        workstream(self.main, "example-epsilon")
        workstream(self.main, "example-delta")
        workstream(self.main, "_archive/old-thing", status="done")
        git(self.main, "add", "-A")
        git(self.main, "commit", "-q", "-m", "seed")
        self.wt = base / "wt"
        git(self.main, "worktree", "add", "-q", "-b", "task/x", str(self.wt))
        render.main_checkout.__globals__["_MAIN_CACHE"].clear()

    def collect(self) -> tuple[set[str], list[str]]:
        metadata, archived = render.collect_metadata(self.wt)
        return {item["slug"] for item in metadata}, archived

    def test_main_only_archive_listed_beside_active_namesake(self) -> None:
        workstream(self.main, "_archive/example-epsilon", status="done")  # untracked, main only
        slugs, archived = self.collect()
        self.assertIn("example-epsilon", slugs)
        self.assertIn("example-epsilon", archived)
        self.assertIn("old-thing", archived)

    def test_uncommitted_delete_on_main_is_followed(self) -> None:
        for path in (self.main / "workstreams" / "example-delta").iterdir():
            path.unlink()
        (self.main / "workstreams" / "example-delta").rmdir()
        slugs, archived = self.collect()
        self.assertNotIn("example-delta", slugs)
        self.assertNotIn("example-delta", archived)
        self.assertIn("alpha", slugs)

    def test_branch_edit_wins_over_delete_on_main(self) -> None:
        for path in (self.main / "workstreams" / "example-delta").iterdir():
            path.unlink()
        (self.main / "workstreams" / "example-delta").rmdir()
        (self.wt / "workstreams" / "example-delta" / "CONTEXT.md").write_text("# example-delta\n\nEdited.\n")
        slugs, _ = self.collect()
        self.assertIn("example-delta", slugs)

    def test_branch_unarchive_is_not_relisted(self) -> None:
        git(self.wt, "mv", "workstreams/_archive/old-thing", "workstreams/old-thing")
        (self.wt / "workstreams" / "old-thing" / "config.yaml").write_text("name: old-thing\nstatus: active\nnext_step: Resume.\n")
        slugs, archived = self.collect()
        self.assertIn("old-thing", slugs)
        self.assertNotIn("old-thing", archived)

    def test_main_only_workstream_still_added_and_branch_delete_still_kept(self) -> None:
        workstream(self.main, "feedback-local")  # untracked, main only
        git(self.wt, "rm", "-q", "-r", "workstreams/alpha")
        slugs, _ = self.collect()
        self.assertIn("feedback-local", slugs)
        self.assertNotIn("alpha", slugs)

    def test_main_archives_after_the_branch_started(self) -> None:
        # Main moves on while the task runs: another task archives alpha and lands.
        git(self.main, "mv", "workstreams/alpha", "workstreams/_archive/alpha")
        git(self.main, "commit", "-q", "-m", "archive alpha")
        slugs, archived = self.collect()
        self.assertNotIn("alpha", slugs)
        self.assertIn("alpha", archived)

    def test_main_adds_a_workstream_after_the_branch_started(self) -> None:
        workstream(self.main, "beta")
        git(self.main, "add", "-A")
        git(self.main, "commit", "-q", "-m", "add beta")
        slugs, _ = self.collect()
        self.assertIn("beta", slugs)

    def test_archive_from_branch_listed(self) -> None:
        git(self.wt, "mv", "workstreams/example-epsilon", "workstreams/_archive/example-epsilon-2000-01-01")
        slugs, archived = self.collect()
        self.assertIn("example-epsilon-2000-01-01", archived)
        # main still has the active folder until the branch lands, and the
        # branch moved it away on purpose, so it is not re-added.
        self.assertNotIn("example-epsilon", slugs)


class RootWriteCommitTest(unittest.TestCase):
    """rt-000000000231: main's README sat uncommitted after hourly
    re-renders, and the Account Security landing was refused as a stray write.
    Wrong impls: derive the root from the script's own path (a worktree run of
    main's copy writes main); rewrite an unchanged README (fresh mtime every hour);
    write CRLF on Windows; commit from a task worktree or sweep other staged files
    into the README commit."""

    setUp = RenderFromWorktreeTest.setUp

    def _mark_switchboard(self, root: Path) -> None:
        (root / "system" / "scripts").mkdir(parents=True, exist_ok=True)

    def test_root_follows_the_cwd_checkout_not_the_script_path(self) -> None:
        self._mark_switchboard(self.wt)
        self.assertEqual(render.resolve_root(cwd=self.wt).resolve(), self.wt.resolve())
        self.assertEqual(render.resolve_root(str(self.main), cwd=self.wt).resolve(), self.main.resolve())
        outside = Path(self.tmp.name) / "elsewhere"
        outside.mkdir()
        self.assertEqual(render.resolve_root(cwd=outside), SCRIPT_DIR.parents[1])

    def test_a_worktree_run_of_another_checkouts_script_writes_the_worktree(self) -> None:
        self._mark_switchboard(self.wt)
        before = (self.main / "workstreams" / "README.md").exists()
        subprocess.run([sys.executable, str(SCRIPT_DIR / "render-workstreams-readme.py"), "--write"],
                       cwd=self.wt, check=True, capture_output=True, text=True)
        self.assertTrue((self.wt / "workstreams" / "README.md").is_file())
        self.assertEqual((self.main / "workstreams" / "README.md").exists(), before)
        self.assertEqual(git(self.main, "status", "--porcelain").strip(), "")

    def test_write_is_lf_and_skips_an_unchanged_readme(self) -> None:
        text = render.build_readme(self.main)
        self.assertTrue(render.write_readme(self.main, text))
        target = self.main / "workstreams" / "README.md"
        self.assertNotIn(b"\r\n", target.read_bytes())
        old = target.stat().st_mtime_ns - 10_000_000_000
        import os
        os.utime(target, ns=(old, old))
        self.assertFalse(render.write_readme(self.main, text))
        self.assertEqual(target.stat().st_mtime_ns, old)

    def test_commit_is_main_only_and_path_limited(self) -> None:
        render.write_readme(self.main, render.build_readme(self.main))
        (self.main / "other.txt").write_text("staged by someone\n")
        git(self.main, "add", "other.txt")
        outcome = render.commit_readme(self.main)
        self.assertTrue(outcome.get("committed"), outcome)
        self.assertEqual(git(self.main, "show", "--name-only", "--format=", "HEAD").split(), ["workstreams/README.md"])
        self.assertEqual(git(self.main, "status", "--porcelain").strip(), "A  other.txt")
        self.assertEqual(render.commit_readme(self.main)["reason"], "README matches HEAD")
        render.write_readme(self.wt, render.build_readme(self.wt))
        self.assertFalse(render.commit_readme(self.wt)["committed"])


class LandingLockTest(unittest.TestCase):
    """The hourly --commit never commits while a landing holds dispatch's landing
    lock (finish resets README just before its fast-forward), and a render it
    leaves uncommitted is registered as switchboard's own write."""

    setUp = RenderFromWorktreeTest.setUp

    def test_held_landing_lock_skips_the_commit_and_registers_the_render(self) -> None:
        import os
        try:
            import fcntl
        except ImportError:
            import flock_compat as fcntl
        render.write_readme(self.main, render.build_readme(self.main))
        locks = self.main / ".amp" / "locks"
        locks.mkdir(parents=True)
        with patch_env("SWITCHBOARD_LOCKS_DIR", str(locks)), (locks / "landing.lock").open("a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            try:
                outcome = render.commit_outside_landing(self.main)
            finally:
                fcntl.flock(held, fcntl.LOCK_UN)
            self.assertFalse(outcome["committed"], outcome)
            self.assertIn("landing is in progress", str(outcome["reason"]))
            render.register_uncommitted(self.main)
            import owner_tabs
            self.assertTrue(owner_tabs.is_own_write(self.main, render.README_REL))
            self.assertTrue(render.commit_outside_landing(self.main)["committed"])
        self.assertEqual(git(self.main, "status", "--porcelain", "--", "workstreams/README.md").strip(), "")
        self.assertFalse(owner_tabs.is_own_write(self.main, render.README_REL))   # forgotten once committed


class patch_env:
    def __init__(self, key: str, value: str) -> None:
        self.key, self.value = key, value

    def __enter__(self):
        import os
        self.old = os.environ.get(self.key)
        os.environ[self.key] = self.value
        return self

    def __exit__(self, *exc):
        import os
        if self.old is None:
            os.environ.pop(self.key, None)
        else:
            os.environ[self.key] = self.old


if __name__ == "__main__":
    unittest.main()

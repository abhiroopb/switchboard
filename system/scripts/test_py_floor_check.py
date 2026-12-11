#!/usr/bin/env python3
"""py_floor_check.py: switchboard code compiles on the oldest python that runs it.

The repo scan is the guard: it fails the moment a 3.12-only f-string lands in system/, .agents/ or daemon/.
Temp dirs and temp git repos only.

Run: cd system/scripts && python3 -m unittest test_py_floor_check
"""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import py_floor_check as pfc  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
FLOOR = pfc.floor_python()
# A nested same-quote f-string and a backslash inside an f-string expression: both parse on 3.12+ only.
NESTED_QUOTE = "rows = [{'a': 1}]\nprint(f\"{'' if not rows else f' (max {max(r['a'] for r in rows)})'}\")\n"
BACKSLASH = "import re\npts = 'x'\nprint(f\"{re.sub(r',?\\s*y$', '', pts)}\")\n"


def floor_is_old() -> bool:
    if not FLOOR:
        return False
    return subprocess.run([FLOOR, "-c", "import sys; sys.exit(sys.version_info < (3, 12))"]).returncode == 1


def run_main(*argv: str) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = pfc.main(list(argv))
    return rc, buf.getvalue()


@unittest.skipUnless(FLOOR, "no floor interpreter on this machine")
class RepoScan(unittest.TestCase):
    def test_every_code_file_compiles_on_the_floor(self):
        fails = pfc.compile_on_floor(FLOOR, REPO, pfc.tracked_code(REPO))
        self.assertEqual(fails, [], pfc.describe(fails, pfc.floor_version(FLOOR)))

    def test_core_scripts_are_in_the_scan(self):
        files = pfc.tracked_code(REPO)
        for rel in ("system/scripts/dispatch.py", "system/scripts/owner_tabs.py"):
            self.assertIn(rel, files)


@unittest.skipUnless(floor_is_old(), "floor interpreter is 3.12+, so these forms compile there")
class CatchesTheBrokenForms(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def _files(self, src: str) -> tuple[int, str]:
        (self.tmp / "bad.py").write_text(src)
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            return run_main("files", "bad.py")
        finally:
            os.chdir(cwd)

    def test_nested_same_quote_subscript_fails(self):
        rc, out = self._files(NESTED_QUOTE)
        self.assertEqual(rc, 4)
        self.assertIn("bad.py:2", out)

    def test_backslash_in_expression_fails(self):
        rc, out = self._files(BACKSLASH)
        self.assertEqual(rc, 4)

    def test_compile_time_error_that_parse_accepts_fails(self):
        rc, out = self._files("x = 1\nreturn x\n")
        self.assertEqual(rc, 4, out)
        self.assertIn("outside function", out)

    def test_hoisted_form_passes(self):
        rc, out = self._files("rows = [{'a': 1}]\nm = f\" (max {max(r['a'] for r in rows)})\" if rows else ''\n"
                              "print(f\"{m}\")\n")
        self.assertEqual(rc, 0, out)


@unittest.skipUnless(floor_is_old(), "floor interpreter is 3.12+")
class ChangedFilesOnly(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        g = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True)  # noqa: E731
        self.g = g
        g("init", "-q", "-b", "main")
        g("config", "user.email", "t@example.invalid")
        g("config", "user.name", "t")
        (self.repo / "system").mkdir()
        (self.repo / "outputs").mkdir()
        (self.repo / "system/old.py").write_text("x = 1\n")
        g("add", "system/old.py")
        g("commit", "-q", "-m", "base")
        g("checkout", "-q", "-b", "task/rt-test")

    def test_uncommitted_and_untracked_code_changes_are_checked(self):
        (self.repo / "system/old.py").write_text(NESTED_QUOTE)
        (self.repo / "system/new.py").write_text(BACKSLASH)
        rc, out = run_main("check", "--worktree", str(self.repo))
        self.assertEqual(rc, 4)
        self.assertIn("system/old.py", out)
        self.assertIn("system/new.py", out)

    def test_task_id_finds_the_worktree(self):
        (self.repo / "system/old.py").write_text(NESTED_QUOTE)
        rc, out = run_main("check", "--task-id", "rt-test", "--repo", str(self.repo))
        self.assertEqual(rc, 4, out)

    def test_non_code_roots_and_retired_are_ignored(self):
        (self.repo / "outputs/build.py").write_text(NESTED_QUOTE)
        (self.repo / "system/_retired").mkdir()
        (self.repo / "system/_retired/x.py").write_text(NESTED_QUOTE)
        rc, out = run_main("check", "--worktree", str(self.repo))
        self.assertEqual(rc, 0, out)

    def test_deleted_file_is_not_an_error(self):
        (self.repo / "system/old.py").unlink()
        rc, out = run_main("check", "--worktree", str(self.repo))
        self.assertEqual(rc, 0, out)

    def test_unknown_task_skips(self):
        rc, out = run_main("check", "--task-id", "rt-none", "--repo", str(self.repo))
        self.assertEqual(rc, 0)
        self.assertIn("skipped", out)


class NoFloor(unittest.TestCase):
    def test_missing_floor_on_an_old_python_skips_with_exit_0(self):
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PY_FLOOR_PYTHON": "/nonexistent/python3"}), \
                mock.patch.object(pfc, "DEFAULT_FLOOR", "/nonexistent/python3"), \
                mock.patch.object(pfc, "token_check_available", return_value=False):
            rc, out = run_main("scan", "--repo", str(REPO))
        self.assertEqual(rc, 0)
        self.assertIn("skipped", out)


# A same-quote string in a field, a triple-quoted outer string, and safe forms that older pythons accept.
SAME_QUOTE_FIELD = "d = {'a': 1}\nprint(f'{d['a']}')\n"
OLD_SAFE_FORMS = (
    "d = {'a': 1}\nrows = [d]\n"
    "print(f\"{d['a']}\")\n"
    "print(f'''{d['a']} {\"x\"}''')\n"
    "print(f\"a\\tb {d['a']:>4}\\n\")\n"
    "m = f\" (max {max(r['a'] for r in rows)})\" if rows else ''\nprint(f\"{m}\")\n"
)


@unittest.skipUnless(pfc.token_check_available(), "the token check needs Python 3.12+")
class TokenCheckWithoutAFloor(unittest.TestCase):
    """One python on the machine (3.12+), as on a fresh Windows install: the check still finds the 3.12-only forms.

    Wrong impls: skip whenever no older interpreter exists (the gate never fires on such a machine); flag a quote of
    the other kind, a triple-quoted outer string or a backslash outside the braces (false refusals)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.dict(os.environ, {"SWITCHBOARD_PY_FLOOR_PYTHON": "/nonexistent/python3"}),
                        mock.patch.object(pfc, "DEFAULT_FLOOR", "/nonexistent/python3")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def _files(self, src: str) -> tuple[int, str]:
        (self.tmp / "bad.py").write_text(src, encoding="utf-8")
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            return run_main("files", "bad.py")
        finally:
            os.chdir(cwd)

    def test_nested_same_quote_fails(self):
        rc, out = self._files(NESTED_QUOTE)
        self.assertEqual(rc, 4, out)
        self.assertIn("bad.py:2", out)

    def test_same_quote_string_in_a_field_fails(self):
        rc, out = self._files(SAME_QUOTE_FIELD)
        self.assertEqual(rc, 4, out)

    def test_backslash_in_expression_fails(self):
        rc, out = self._files(BACKSLASH)
        self.assertEqual(rc, 4, out)
        self.assertIn("backslash", out)

    def test_old_safe_forms_pass(self):
        rc, out = self._files(OLD_SAFE_FORMS)
        self.assertEqual(rc, 0, out)
        self.assertIn("token check", out)

    def test_the_repo_scan_runs_without_a_floor(self):
        rc, out = run_main("scan", "--repo", str(REPO))
        self.assertEqual(rc, 0, out)
        self.assertIn("token check", out)

    def test_a_task_branch_is_checked_without_a_floor(self):
        repo = Path(tempfile.mkdtemp())
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)  # noqa: E731
        g("init", "-q", "-b", "main")
        g("config", "user.email", "t@example.invalid")
        g("config", "user.name", "t")
        (repo / "system").mkdir()
        (repo / "system/old.py").write_text("x = 1\n")
        g("add", "system/old.py")
        g("commit", "-q", "-m", "base")
        g("checkout", "-q", "-b", "task/rt-test")
        (repo / "system/old.py").write_text(NESTED_QUOTE)
        rc, out = run_main("check", "--task-id", "rt-test", "--repo", str(repo))
        self.assertEqual(rc, 4, out)
        self.assertIn("system/old.py", out)


@unittest.skipUnless(pfc.token_check_available() or FLOOR, "needs a floor interpreter or Python 3.12+")
class ReportGate(unittest.TestCase):
    """report-to-cos.sh refuses a done report whose branch adds 3.12-only Python, before anything is written.

    Wrong impls: land the broken file (the gate skipped); write the done row before refusing; refuse a report
    whose branch is clean."""

    def setUp(self):
        from test_report_delivery import Harness  # noqa: PLC0415  (the report harness: stub cmux, temp ledger)

        class _H(Harness):
            def runTest(self):  # noqa: N802
                pass

        self.h = _H()
        self.h.setUp()
        self.addCleanup(self.h.tearDown)
        self.repo = Path(tempfile.mkdtemp())
        g = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True)  # noqa: E731
        g("init", "-q", "-b", "main")
        g("config", "user.email", "t@example.invalid")
        g("config", "user.name", "t")
        (self.repo / "system").mkdir()
        (self.repo / "system/old.py").write_text("x = 1\n")
        g("add", "system/old.py")
        g("commit", "-q", "-m", "base")
        g("checkout", "-q", "-b", "task/rt-floor0000001")
        env = self.h.env
        env.update({"REPORT_TO_COS_NO_HOOKS": "0", "REPORT_TO_COS_FLOOR_REPO": str(self.repo)})
        if not FLOOR:
            env["SWITCHBOARD_PY_FLOOR_PYTHON"] = "/nonexistent/python3"
        env.pop("SWITCHBOARD_PY_FLOOR_CHECK_DISABLED", None)
        self.h.seed("rt-floor0000001")

    def report(self):
        return subprocess.run(["bash", str(REPO / "system/scripts/report-to-cos.sh"), "--task-id", "rt-floor0000001",
                               "--origin", "cos", "--status", "done", "--delivery", "direct", "finished: floor test"],
                              env=self.h.env, capture_output=True, text=True, timeout=300)

    def test_a_broken_branch_is_refused_and_nothing_is_written(self):
        (self.repo / "system/old.py").write_text(NESTED_QUOTE)
        out = self.report()
        self.assertEqual(out.returncode, 3, out.stderr + out.stdout)
        self.assertIn('"reason": "python_floor_check"', out.stdout)
        self.assertIn("system/old.py", out.stderr)
        self.assertNotEqual(self.h.row("rt-floor0000001")["status"], "done")
        self.assertEqual(self.h.sent(), [])

    def test_the_kill_switch_lets_it_through(self):
        (self.repo / "system/old.py").write_text(NESTED_QUOTE)
        self.h.env.update({"SWITCHBOARD_PY_FLOOR_CHECK_DISABLED": "1", "REPORT_TO_COS_NO_HOOKS": "1"})
        out = self.report()
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)


if __name__ == "__main__":
    unittest.main()

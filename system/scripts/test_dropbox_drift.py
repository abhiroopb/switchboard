#!/usr/bin/env python3
"""Tests for dropbox_drift.py (rt-a6f76764c45b: a Dropbox reinstall that rewrote the checkout)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["SWITCHBOARD_TEST_SANDBOX"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dropbox_drift as dd  # noqa: E402

COPY = " (Laptop's conflicted copy 2026-12-06)"


class DriftTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        for rel in dd.CORE_FILES:
            self.write(rel, "core\n")
        for n in range(20):
            self.write(f"system/scripts/s{n}.py", f"x = {n}\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "seed")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def write(self, rel: str, text: str) -> Path:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_clean_checkout_is_ok(self) -> None:
        report = dd.check(self.repo)
        self.assertEqual(report["status"], "ok", report["reasons"])

    def test_conflicted_copy_is_found_case_insensitively(self) -> None:
        self.write(f"system/scripts/dispatch{COPY}.py", "old\n")
        self.write("local/agents-local (Laptop's Conflicted Copy 2026-12-06).md", "x\n")
        report = dd.check(self.repo)
        self.assertEqual(report["status"], "drift")
        self.assertEqual(len(report["conflicts"]), 2)
        self.assertIn("2 Dropbox conflicted copies", report["reasons"])

    def test_conflicted_folder_counts_once(self) -> None:
        self.write(f"workstreams/x{COPY}/a.md", "a\n")
        self.write(f"workstreams/x{COPY}/b.md", "b\n")
        self.assertEqual(dd.check(self.repo)["conflicts"], [f"workstreams/x{COPY}/"])

    def test_scratch_and_git_are_not_walked(self) -> None:
        self.write(f".amp/in/rt-1/f{COPY}.md", "x\n")
        self.write(f"tools/node_modules/p{COPY}.js", "x\n")
        (self.repo / ".git" / f"index{COPY}").write_text("x", encoding="utf-8")
        self.assertEqual(dd.check(self.repo)["status"], "ok")

    def test_mass_delete_outside_git_is_drift(self) -> None:
        for n in range(dd.DELETED_LIMIT):
            (self.repo / f"system/scripts/s{n}.py").unlink()
        report = dd.check(self.repo)
        self.assertEqual(report["status"], "drift")
        self.assertEqual(len(report["deleted"]), dd.DELETED_LIMIT)

    def test_a_few_hand_edits_on_main_are_ok(self) -> None:
        self.write("system/scripts/s2.py", "x = 'hand edit'\n")
        (self.repo / "system/scripts/s1.py").unlink()
        self.assertEqual(dd.check(self.repo)["status"], "ok")

    def test_router_yaml_off_head_is_drift_on_its_own(self) -> None:
        # rt-5173ebc3e043: a hand-edited TEMP hold in router.yaml kept every worker from
        # starting overnight; the check used to call one changed file fine.
        self.write("system/config/router.yaml", "max_workers_windows: 1  # TEMP hold\n")
        report = dd.check(self.repo)
        self.assertEqual(report["status"], "drift")
        self.assertEqual(report["kinds"], ["config"])
        self.assertEqual(report["config"], ["system/config/router.yaml"])
        self.assertIn("system/config/router.yaml differs from git HEAD", report["reasons"])
        text = dd.alert_text(report)
        self.assertIn("dispatch.py hold", text)
        self.assertIn("Options: (a)", text)
        self.assertIn("Lean: a because", text)
        self.assertNotIn("Dropbox has rewritten", text)

    def test_staged_router_yaml_is_still_off_head(self) -> None:
        self.write("system/config/router.yaml", "max_workers: 0\n")
        self.git("add", "system/config/router.yaml")
        self.assertEqual(dd.check(self.repo)["config"], ["system/config/router.yaml"])
        self.git("commit", "-q", "-m", "chosen")
        self.assertEqual(dd.check(self.repo)["status"], "ok")

    def test_router_yaml_alert_goes_once_and_clears_after_restore(self) -> None:
        sent: list[str] = []
        send = lambda repo, text: sent.append(text) or True  # noqa: E731
        t0 = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
        self.write("system/config/router.yaml", "commit_hold_pct: 1  # TEMP\n")
        # First sighting waits one tick: a landing can show router.yaml off HEAD for a moment.
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0))
        self.assertTrue(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(minutes=30)))
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(minutes=60)))
        self.git("checkout", "--", "system/config/router.yaml")
        for minutes in (90, 120):
            self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(minutes=minutes)))
        self.write("system/config/router.yaml", "commit_hold_pct: 1  # TEMP again\n")
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(minutes=150)))
        self.assertTrue(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(minutes=180)))
        self.assertEqual(len(sent), 2)

    def test_a_one_tick_router_yaml_blip_never_alerts(self) -> None:
        sent: list[str] = []
        send = lambda repo, text: sent.append(text) or True  # noqa: E731
        t0 = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
        self.write("system/config/router.yaml", "mid-landing\n")
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0))
        self.git("checkout", "--", "system/config/router.yaml")
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(minutes=30)))
        self.write("system/config/router.yaml", "mid-landing again\n")
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(minutes=60)))
        self.assertEqual(sent, [])

    def test_router_yaml_with_other_signs_keeps_the_dropbox_line(self) -> None:
        self.write("system/config/router.yaml", "x: 1\n")
        self.write(f"AGENTS{COPY}.md", "x\n")
        report = dd.check(self.repo)
        self.assertEqual(sorted(report["kinds"]), ["config", "conflicts"])
        self.assertIn("Dropbox has rewritten", dd.alert_text(report))

    def test_many_changed_tracked_files_is_drift(self) -> None:
        for n in range(dd.MODIFIED_LIMIT):
            self.write(f"system/scripts/s{n}.py", "older\n")
        report = dd.check(self.repo)
        self.assertEqual(report["status"], "drift")
        self.assertIn(f"{dd.MODIFIED_LIMIT} tracked files changed outside git", report["reasons"])

    def test_missing_core_file_is_drift_on_its_own(self) -> None:
        (self.repo / "system/background-tasks.yaml").unlink()
        report = dd.check(self.repo)
        self.assertEqual(report["missing"], ["system/background-tasks.yaml"])
        self.assertEqual(report["status"], "drift")

    def test_alert_once_then_quiet_then_cleared(self) -> None:
        sent: list[str] = []
        send = lambda repo, text: sent.append(text) or True  # noqa: E731
        self.write(f"AGENTS{COPY}.md", "x\n")
        t0 = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
        self.assertTrue(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0))
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(hours=1)))
        self.assertEqual(len(sent), 1)
        self.assertIn("Options: (a)", sent[0])
        self.assertIn("Lean: a because", sent[0])
        # more copies of the same kind are the same finding
        self.write(f"CLAUDE{COPY}.md", "x\n")
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(hours=2)))
        # a new kind of finding goes out at once
        (self.repo / "AGENTS.md").unlink()
        self.assertTrue(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(hours=3)))
        # repeats after the window
        self.assertTrue(dd.alert_if_needed(self.repo, dd.check(self.repo), send,
                                           t0 + timedelta(hours=3 + dd.ALERT_REPEAT_HOURS)))
        # clean clears, so the next drift alerts at once
        (self.repo / f"AGENTS{COPY}.md").unlink()
        (self.repo / f"CLAUDE{COPY}.md").unlink()
        self.git("checkout", "--", "AGENTS.md")
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(hours=10)))
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(hours=10, minutes=10)))
        state = json.loads((self.repo / dd.STATE_FILE).read_text(encoding="utf-8"))
        self.assertNotIn("alert_sent_at", state)
        self.write(f"AGENTS{COPY}.md", "x\n")
        self.assertTrue(dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(hours=10, minutes=30)))
        self.assertEqual(len(sent), 4)

    def test_failed_send_is_retried_next_tick(self) -> None:
        self.write(f"AGENTS{COPY}.md", "x\n")
        t0 = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
        self.assertFalse(dd.alert_if_needed(self.repo, dd.check(self.repo), lambda r, t: False, t0))
        calls: list[str] = []
        self.assertTrue(dd.alert_if_needed(self.repo, dd.check(self.repo), lambda r, t: calls.append(t) or True,
                                           t0 + timedelta(minutes=30)))
        self.assertEqual(len(calls), 1)

    def test_one_clean_check_does_not_clear(self) -> None:
        """A count hovering at a limit alerts once, not on every crossing."""
        sent: list[str] = []
        send = lambda repo, text: sent.append(text) or True  # noqa: E731
        t0 = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
        for n in range(dd.DELETED_LIMIT):
            (self.repo / f"system/scripts/s{n}.py").unlink()
        dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0)
        self.git("checkout", "--", "system/scripts/s0.py")
        dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(minutes=30))
        (self.repo / "system/scripts/s0.py").unlink()
        dd.alert_if_needed(self.repo, dd.check(self.repo), send, t0 + timedelta(minutes=60))
        self.assertEqual(len(sent), 1)

    def test_locked_state_file_still_sends(self) -> None:
        self.write(f"AGENTS{COPY}.md", "x\n")
        sent: list[str] = []
        original = dd._write_state
        def locked(repo, state):
            raise PermissionError(5, "Access is denied")
        dd._write_state = locked
        try:
            self.assertTrue(dd.alert_if_needed(self.repo, dd.check(self.repo),
                                               lambda r, t: sent.append(t) or True))
        finally:
            dd._write_state = original
        self.assertEqual(len(sent), 1)

    def test_worktree_rename_and_staged_rm_are_not_deletions(self) -> None:
        self.git("mv", "system/scripts/s1.py", "system/scripts/s1b.py")
        self.git("rm", "-q", "system/scripts/s2.py", "system/scripts/s3.py", "system/scripts/s4.py")
        report = dd.check(self.repo)
        self.assertEqual(report["deleted"], [])
        self.assertEqual(report["status"], "ok")

    def test_git_status_takes_no_index_lock(self) -> None:
        self.write("system/scripts/s1.py", "changed\n")
        os.utime(self.repo / "system/scripts/s2.py")  # stat-dirty: plain git status would rewrite the index
        before = (self.repo / ".git" / "index").stat().st_mtime_ns
        dd.tracked_drift(self.repo)
        self.assertEqual((self.repo / ".git" / "index").stat().st_mtime_ns, before)

    def test_alert_never_names_private_paths(self) -> None:
        self.write("system/config/private-workstreams.txt", "private-topic\n")
        self.write(f"workstreams/private-topic/balances{COPY}.md", "x\n")
        self.write(f"people/jane-doe{COPY}.md", "x\n")
        self.write(f"local/agents-local{COPY}.md", "x\n")
        self.write(f"docs/install{COPY}.md", "x\n")
        text = dd.alert_text(dd.check(self.repo), dd.private_prefixes(self.repo))
        self.assertIn("4 Dropbox conflicted copies", text)
        self.assertIn("docs/install", text)
        for word in ("private-topic", "jane-doe", "agents-local"):
            self.assertNotIn(word, text)

    def test_sandbox_never_sends(self) -> None:
        self.assertFalse(dd.send_cos_alert(self.repo, "x"))

    def test_runs_from_git_head_on_stdin_when_the_file_is_gone(self) -> None:
        """The runner's fallback: `git show HEAD:...dropbox_drift.py | python3 - --repo R check`."""
        source = Path(dd.__file__).read_text(encoding="utf-8")
        (self.repo / "system/background-tasks.yaml").unlink()
        done = subprocess.run([sys.executable, "-", "--repo", str(self.repo), "check", "--alert"], input=source,
                              capture_output=True, text=True, cwd=self.repo, env={**os.environ})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("core file missing", done.stdout)
        state = json.loads((self.repo / dd.STATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(state["last_status"], "drift")

    def test_cli_exit_codes(self) -> None:
        self.assertEqual(dd.main(["--repo", str(self.repo), "check"]), 0)
        self.write(f"AGENTS{COPY}.md", "x\n")
        self.assertEqual(dd.main(["--repo", str(self.repo), "check"]), 1)
        self.assertEqual(dd.main(["--repo", str(self.repo), "check", "--alert"]), 0)


if __name__ == "__main__":
    unittest.main()

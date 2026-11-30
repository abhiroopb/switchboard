#!/usr/bin/env python3
"""Fewer program starts per command-center tick and per agent wait.

Every program start on Windows is expensive (some graphics drivers leak kernel objects on each one), so the cuts are:
- repo_paths.main_checkout asks git once per path per process (owner_action_capture.py asked 28 times a tick);
- main_rewrites asks once whether a commit exists (the sweep asked per record per task branch);
- the Bash guardrail adds a note, never a block, to a shell wait loop that sleeps under a minute.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import main_rewrites  # noqa: E402
import repo_paths  # noqa: E402

ROOT = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True, cwd=SCRIPTS).strip())
HOOK = ROOT / ".claude" / "hooks" / "switchboard-guardrails.py"


def load_hook():
    spec = importlib.util.spec_from_file_location("switchboard_guardrails_hook", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MainCheckoutCache(unittest.TestCase):
    def setUp(self):
        repo_paths.clear_main_cache()
        self.addCleanup(repo_paths.clear_main_cache)

    def test_one_git_start_per_path(self):
        real = subprocess.run
        calls = []

        def counting(cmd, *a, **kw):
            calls.append(cmd)
            return real(cmd, *a, **kw)

        with mock.patch.object(repo_paths.subprocess, "run", side_effect=counting):
            first = repo_paths.main_checkout(SCRIPTS)
            for _ in range(27):
                self.assertEqual(repo_paths.main_checkout(SCRIPTS), first)
        self.assertEqual(len(calls), 1)
        self.assertTrue((first / ".git").exists())

    def test_a_failed_probe_is_asked_again(self):
        failed = subprocess.CompletedProcess(["git"], 128, "", "not a repo")
        with mock.patch.object(repo_paths.subprocess, "run", return_value=failed) as run:
            here = Path("C:/invented/not-a-repo")
            self.assertEqual(repo_paths.main_checkout(here), here)
            self.assertEqual(repo_paths.main_checkout(here), here)
        self.assertEqual(run.call_count, 2)


class CommitExistsCache(unittest.TestCase):
    def test_an_existing_commit_is_asked_once_per_repo(self):
        calls = []

        def git(*args):
            calls.append(args)
            if args[0] == "cat-file":
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        records = [{"old_tip": "a" * 40, "map": {}}]
        for branch in ("task/one", "task/two", "task/three"):
            main_rewrites.fork_point(git, branch, records)
        self.assertEqual([c for c in calls if c[0] == "cat-file"], [("cat-file", "-e", "a" * 40 + "^{commit}")])

        def other_repo(*args):
            calls.append(("other",) + args)
            return subprocess.CompletedProcess(args, 1 if args[0] == "cat-file" else 0, "", "")

        self.assertIsNone(main_rewrites.fork_point(other_repo, "task/one", records))
        self.assertIn(("other", "cat-file", "-e", "a" * 40 + "^{commit}"), calls, "another git never shares the answer")

    def test_a_missing_commit_is_asked_again(self):
        asked = []

        def git(*args):
            asked.append(args)
            return subprocess.CompletedProcess(args, 1, "", "")

        records = [{"old_tip": "b" * 40, "map": {}}]
        main_rewrites.fork_point(git, "task/one", records)
        main_rewrites.fork_point(git, "task/two", records)
        self.assertEqual(len([a for a in asked if a[0] == "cat-file"]), 2)


class PollLoopNote(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hook = load_hook()

    def note(self, command, windows=True):
        return self.hook.poll_loop_note(command, windows=windows)

    def test_short_sleep_wait_loops_get_the_note(self):
        for command in ("until grep -q done log.txt; do sleep 5; done",
                        "while ! test -f out.json; do sleep 2; done; cat out.json",
                        "for i in $(seq 1 60); do curl -s localhost:5173 && break; sleep 1; done",
                        "L=x.log; until grep -q -E 'ok|Error' \"$L\" 2>/dev/null; do sleep 0.5; done",
                        "while true; do date; sleep 30s; done"):
            self.assertIn("Monitor tool", self.note(command) or "", command)

    def test_long_sleeps_plain_sleeps_and_other_machines_get_nothing(self):
        for command in ("sleep 5", "git status && sleep 2 && git status",
                        "while read -r line; do echo \"$line\"; done < file",
                        "until grep -q done log; do sleep 120; done",
                        "for f in *.md; do wc -l \"$f\"; done",
                        "while true; do date; sleep 2m; done"):
            self.assertIsNone(self.note(command), command)
        self.assertIsNone(self.note("until grep -q x f; do sleep 5; done", windows=False))

    def test_the_hook_adds_context_and_never_blocks(self):
        payload = {"tool_name": "Bash", "cwd": str(ROOT),
                   "tool_input": {"command": "until grep -q done log.txt; do sleep 5; done"}}
        done = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True,
                              check=True)
        if os.name == "nt":
            out = json.loads(done.stdout)["hookSpecificOutput"]
            self.assertNotIn("permissionDecision", out)
            self.assertIn("Monitor tool", out["additionalContext"])
        else:
            self.assertEqual(done.stdout.strip(), "")

    def test_a_block_still_wins_over_the_note(self):
        payload = {"tool_name": "Bash", "cwd": str(ROOT),
                   "tool_input": {"command": "git add -A; until grep -q x f; do sleep 5; done"}}
        done = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True,
                              check=True)
        self.assertEqual(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()

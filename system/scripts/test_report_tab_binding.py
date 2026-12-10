#!/usr/bin/env python3
"""report-to-cos.sh borrows the caller's tab only for the caller's own task.

Incident (rt-14078b3b29aa): two newly started tasks both showed workspace:636, the tab of
a worker that had just finished. Its report started a release that inherited the worker's CMUX_WORKSPACE_ID. The
release bound each new tab correctly, then dispatch.notify("started") called this script with
no --workspace-ref, and the script resolved the finishing worker's tab from the environment
and wrote it over the new row's ref. Reap then refused to close workspace:636 ("held by live
row") and steers for the two tasks went to the wrong tab.

Each test names the wrong implementation it catches.

Run: python3 system/scripts/test_report_tab_binding.py
"""
from __future__ import annotations

import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_report_delivery import REPORT, STUB_CMUX, Harness  # noqa: E402

# The stub also answers `cmux workspace list --json`, the call the script resolves a tab with.
TAB_LIST = '{"workspaces":[{"id":"ws-finishing","ref":"workspace:636"},{"id":"ws-new","ref":"workspace:639"}]}'
STUB_WITH_LIST = STUB_CMUX.replace(
    'case "$1" in\n',
    'case "$1" in\n  workspace) [[ "$2" == list ]] && printf \'%s\\n\' \'' + TAB_LIST + '\' ;;\n', 1)

NEW = "rt-tabbind00new1"
FINISHING = "rt-tabbind00fin1"


class CallerTabBinding(Harness):
    def setUp(self) -> None:
        super().setUp()
        self.cmux.write_text(STUB_WITH_LIST, newline="\n")
        self.cmux.chmod(self.cmux.stat().st_mode | stat.S_IEXEC)
        self.seed(NEW)
        self.ledger_cmd("update", "--task-id", NEW, "--status", "routing", "--summary", "launching", "--workspace-ref", "workspace:639")

    def started(self, **env: str) -> None:
        out = subprocess.run(["bash", str(REPORT), "--task-id", NEW, "--origin", "cos", "--workstream", "switchboard-maintenance",
                              "--status", "active", "started"], env={**self.env, **env}, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)

    def test_a_report_on_another_task_keeps_that_tasks_own_tab(self) -> None:
        # Wrong impl: resolve CMUX_WORKSPACE_ID for any task, so workspace:636 lands on the new row.
        self.started(CMUX_WORKSPACE_ID="ws-finishing", SWITCHBOARD_WORKER_TASK_ID=FINISHING)
        self.assertEqual(self.row(NEW)["workspace_ref"], "workspace:639")

    def test_a_worker_reporting_on_its_own_task_still_resolves_its_tab(self) -> None:
        # Wrong impl: stop resolving from the env at all, so a worker's tab UUID escapes reap again.
        self.started(CMUX_WORKSPACE_ID="ws-finishing", SWITCHBOARD_WORKER_TASK_ID=NEW)
        self.assertEqual(self.row(NEW)["workspace_ref"], "workspace:636")

    def test_an_explicit_ref_always_wins(self) -> None:
        out = subprocess.run(["bash", str(REPORT), "--task-id", NEW, "--origin", "cos", "--workstream", "switchboard-maintenance",
                              "--status", "active", "--workspace-ref", "workspace:639", "started"],
                             env={**self.env, "CMUX_WORKSPACE_ID": "ws-finishing", "SWITCHBOARD_WORKER_TASK_ID": NEW},
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertEqual(self.row(NEW)["workspace_ref"], "workspace:639")


class DispatchChildrenAreTabNeutral(unittest.TestCase):
    """dispatch.py's background children never carry the calling tab. Wrong impls: strip only
    SWITCHBOARD_WORKER* (the incident), or let notify() leave --workspace-ref to the env."""

    @classmethod
    def setUpClass(cls) -> None:
        import test_dispatch  # noqa: F401  (loads dispatch.py in its hermetic env)
        cls.td = test_dispatch
        cls.dispatch = test_dispatch.dispatch

    def setUp(self) -> None:
        self.td.setUpModule()
        self.addCleanup(self.td.tearDownModule)

    def test_tab_neutral_env_drops_the_tab_and_worker_ids(self) -> None:
        tab = {"CMUX_WORKSPACE_ID": "ws-finishing", "CMUX_SURFACE_ID": "s", "WMUX_SURFACE_ID": "s", "WMUX_WORKSPACE_ID": "w",
               "SWITCHBOARD_WORKER_TASK_ID": FINISHING, "WMUX_PIPE": "keep-me"}
        with patch.dict("os.environ", tab):
            env = self.dispatch.tab_neutral_env()
        for key in ("CMUX_WORKSPACE_ID", "CMUX_SURFACE_ID", "WMUX_SURFACE_ID", "WMUX_WORKSPACE_ID", "SWITCHBOARD_WORKER_TASK_ID"):
            self.assertNotIn(key, env)
        self.assertEqual(env["WMUX_PIPE"], "keep-me", "transport settings stay: the child still has to reach wmux")

    def test_notify_names_the_rows_own_tab_and_runs_tab_neutral(self) -> None:
        self.td.write_ledger({"id": NEW, "status": "routing", "origin": "cos", "workstream": "switchboard-maintenance",
                              "attempt_id": f"{NEW}.a1.aaa", "workspace_ref": "workspace:639"})
        calls: list[tuple[list[str], dict]] = []

        def fake_run(cmd, env=None, timeout=None):
            calls.append((cmd, env or {}))
            return subprocess.CompletedProcess(cmd, 0, '{"delivered": true}\n', "")

        with patch.dict("os.environ", {"CMUX_WORKSPACE_ID": "ws-finishing", "WMUX_SURFACE_ID": "s"}), \
                patch.object(self.dispatch, "run", fake_run):
            self.dispatch.notify(NEW, "started")
        cmd, env = calls[0]
        self.assertEqual(cmd[cmd.index("--workspace-ref") + 1], "workspace:639")
        self.assertLess(cmd.index("--workspace-ref"), len(cmd) - 1, "flags come before the message")
        self.assertNotIn("CMUX_WORKSPACE_ID", env)
        self.assertNotIn("WMUX_SURFACE_ID", env)

    def test_notify_for_a_row_with_no_tab_yet_passes_no_ref(self) -> None:
        self.td.write_ledger({"id": NEW, "status": "queued", "origin": "cos", "workstream": "switchboard-maintenance"})
        calls: list[list[str]] = []
        with patch.object(self.dispatch, "run",
                          lambda cmd, env=None, timeout=None: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "{}", "")):
            self.dispatch.notify(NEW, "queued")
        self.assertNotIn("--workspace-ref", calls[0])


if __name__ == "__main__":
    unittest.main()

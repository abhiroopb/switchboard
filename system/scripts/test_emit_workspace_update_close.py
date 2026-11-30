#!/usr/bin/env python3
"""emit-workspace-update.py --close-workspace when the tab is already gone.

The example-alpha close-out raised "Failed to close
the workspace" after a done update whose tab no longer existed. A tab that is
absent from a readable cmux listing now counts as closed; an unreadable listing
or a tab that is still listed stays a failure. Hermetic: subprocess.run is
replaced, so no cmux or wmux call runs.
"""

from __future__ import annotations

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent / "emit-workspace-update.py"
SPEC = importlib.util.spec_from_file_location("emit_workspace_update", SCRIPT)
emit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(emit)

LISTING_WITH_TAB = "  workspace:7  📁 Example Alpha\n* workspace:9  🧭 CoS [selected]\n"
LISTING_WITHOUT_TAB = "* workspace:9  🧭 CoS [selected]\n"


def fake_run(*, listing: str | None, close_rc: int = 0, find_ref: str = ""):
    """A subprocess.run stand-in keyed on the bash snippet each call sends."""
    calls: list[str] = []

    def run(cmd, *args, **kwargs):
        snippet = cmd[2] if len(cmd) > 2 else ""
        calls.append(snippet)
        if "find_workspace_ref_for_source_key_in_listing" in snippet:   # one-listing lookup
            if listing is None:
                return subprocess.CompletedProcess(cmd, 3, stdout="", stderr="")
            if find_ref:
                return subprocess.CompletedProcess(cmd, 0, stdout=find_ref + "\n", stderr="")
            return subprocess.CompletedProcess(cmd, 4, stdout=listing, stderr="")
        if "find_workspace_ref_for_source_key" in snippet:
            return subprocess.CompletedProcess(cmd, 0 if find_ref else 1, stdout=find_ref + "\n" if find_ref else "", stderr="")
        if "close_workspace_ref_verified" in snippet:
            return subprocess.CompletedProcess(cmd, close_rc, stdout="", stderr="" if close_rc == 0 else "no such workspace")
        if "list-workspaces" in snippet:
            if listing is None:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="cmux not running")
            return subprocess.CompletedProcess(cmd, 0, stdout=listing, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return run, calls


class CloseMissingTabTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "system" / "state").mkdir(parents=True)
        self.events: list[dict] = []
        patcher = mock.patch.object(emit, "append_event_line", side_effect=lambda _dir, event: self.events.append(event))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def close(self, run, workspace_ref: str = "", explicit: bool = True) -> bool:
        with mock.patch.object(emit.subprocess, "run", side_effect=run),                 mock.patch.object(emit, "should_keep_workstream_open", return_value=False):
            return emit.maybe_close_waiting_workspace(
                self.repo, "workstream:example-alpha", "done", close_workspace=explicit, workspace_ref=workspace_ref,
            )

    def test_no_tab_in_readable_listing_counts_as_closed(self) -> None:
        run, calls = fake_run(listing=LISTING_WITHOUT_TAB)
        self.assertTrue(self.close(run))
        self.assertFalse(any("close_workspace_ref_verified" in c for c in calls))
        self.assertEqual(self.events[-1]["type"], "workspace_already_closed")

    def test_lookup_miss_with_renamed_tab_still_listed_stays_a_failure(self) -> None:
        # The title match missed (renamed tab, new prefix), but a line still names it.
        run, _ = fake_run(listing="  workspace:7  🔥 P0 · Example Alpha (old)\n" + LISTING_WITHOUT_TAB)
        self.assertFalse(self.close(run))
        run, _ = fake_run(listing="  workspace:7  example-alpha scratch\n")
        self.assertFalse(self.close(run))

    def test_implicit_close_with_no_tab_stays_quiet(self) -> None:
        run, calls = fake_run(listing=LISTING_WITHOUT_TAB)
        self.assertFalse(self.close(run, explicit=False))
        self.assertFalse(any("_in_listing" in c for c in calls), "no extra cmux call for an implicit close")
        self.assertEqual(self.events, [])

    def test_unreadable_listing_stays_a_failure(self) -> None:
        run, _ = fake_run(listing=None)
        self.assertFalse(self.close(run))

    def test_tab_gone_between_lookup_and_close_counts_as_closed(self) -> None:
        run, _ = fake_run(listing=LISTING_WITHOUT_TAB, close_rc=1)
        self.assertTrue(self.close(run, workspace_ref="workspace:7"))
        self.assertEqual(self.events[-1]["type"], "workspace_already_closed")
        self.assertEqual(self.events[-1]["workspace_ref"], "workspace:7")

    def test_close_failure_with_tab_still_listed_stays_a_failure(self) -> None:
        run, _ = fake_run(listing=LISTING_WITH_TAB, close_rc=1)
        self.assertFalse(self.close(run, workspace_ref="workspace:7"))
        self.assertEqual(self.events[-1]["type"], "workspace_close_failed")

    def test_close_failure_with_unreadable_listing_stays_a_failure(self) -> None:
        run, _ = fake_run(listing=None, close_rc=1)
        self.assertFalse(self.close(run, workspace_ref="workspace:7"))

    def test_normal_close_still_reports_autoclosed(self) -> None:
        run, _ = fake_run(listing=LISTING_WITHOUT_TAB, find_ref="workspace:7")
        self.assertTrue(self.close(run))
        self.assertEqual(self.events[-1]["type"], "workspace_autoclosed")

    def test_ref_match_is_exact(self) -> None:
        self.assertTrue(emit.ref_in_listing(LISTING_WITH_TAB, "workspace:7"))
        self.assertFalse(emit.ref_in_listing("  workspace:70  Other\n", "workspace:7"))
        self.assertTrue(emit.ref_in_listing("* workspace:9  🧭 CoS [selected]\n", "workspace:9"))


class OneListingSnippetTest(unittest.TestCase):
    """The bash snippet itself, against a stand-in cmux-helpers.sh."""

    HELPERS = r'''
cmux_cmd() { [ -n "$FAKE_FAIL" ] && return 1; printf '%s\n' "$FAKE_LISTING"; }
find_workspace_ref_for_source_key_in_listing() {
    printf '%s\n' "$1" | awk -v name="$3" 'index($0, name) { print $1; found=1; exit } END { exit(found ? 0 : 1) }'
}
'''

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        (self.repo / "system").mkdir()
        (self.repo / "system" / "cmux-helpers.sh").write_bytes(self.HELPERS.encode())

    def gone(self, listing: str, fail: bool = False) -> bool:
        env = {"FAKE_LISTING": listing, **({"FAKE_FAIL": "1"} if fail else {})}
        with mock.patch.dict(emit.os.environ, env):
            return emit.workstream_tab_gone(self.repo, "example-alpha")

    def test_snippet(self) -> None:
        self.assertTrue(self.gone("* workspace:9  CoS"))
        self.assertFalse(self.gone("  workspace:7  example-alpha\n* workspace:9  CoS"))
        self.assertFalse(self.gone("  workspace:7  Example Alpha renamed"))
        self.assertFalse(self.gone("", fail=True))


if __name__ == "__main__":
    unittest.main()

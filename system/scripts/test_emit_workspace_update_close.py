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
import sys
import tempfile
import time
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


class OwnerCloseStaysFastTest(unittest.TestCase):
    """A large workstream's done close ran past CoS's 300 s timeout. The sidebar
    publish took over a minute before the close, and the archive step ran on with no bound; the
    timeout killed emit but left archive-workstream.sh's python child scanning on main."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "system" / "scripts").mkdir(parents=True)

    def args(self, **kw):
        import argparse
        base = dict(source="workstream:example-topic", status="done", close_workspace=True, clear_manual_open=True,
                    no_archive=False)
        return argparse.Namespace(**{**base, **kw})

    def test_archive_timeout_stops_the_whole_tree(self) -> None:
        beat = self.root / "beat.txt"
        child = self.root / "child.py"
        child.write_text(
            "import sys, time\n"
            "for i in range(600):\n"
            "    open(sys.argv[1], 'w').write(str(i))\n"
            "    time.sleep(0.1)\n", encoding="utf-8")
        script = self.root / "system" / "scripts" / "archive-workstream.sh"
        # A child that outlives bash, like workstream_archive.py did.
        script.write_bytes(f'"{Path(sys.executable).as_posix()}" "{child.as_posix()}" "{beat.as_posix()}"\n'.encode())
        started = time.monotonic()
        with mock.patch.dict(emit.os.environ, {"SWITCHBOARD_ARCHIVE_TIMEOUT": "3"}):
            out = emit.archive_on_done(self.args(), root=self.root)
        self.assertLess(time.monotonic() - started, 20)
        self.assertIn("timed out", out["refused"])
        self.assertTrue(beat.exists(), "the child ran")
        first = beat.read_text()
        time.sleep(1.0)
        self.assertEqual(beat.read_text(), first, "the grandchild was stopped too")

    def test_archive_success_and_refusal_still_reported(self) -> None:
        script = self.root / "system" / "scripts" / "archive-workstream.sh"
        script.write_bytes(b'echo "Archived $1"\n')
        self.assertEqual(emit.archive_on_done(self.args(), root=self.root)["archived"], True)
        script.write_bytes(b'echo "name clash" >&2; exit 1\n')
        self.assertEqual(emit.archive_on_done(self.args(), root=self.root)["refused"], "name clash")

    def test_background_publish_does_not_wait(self) -> None:
        with mock.patch.object(emit.subprocess, "Popen") as popen, mock.patch.object(emit.subprocess, "run") as run:
            emit.publish_sidebar(self.root, background=True)
        popen.assert_called_once()
        run.assert_not_called()
        self.assertTrue(popen.call_args.args[0][1].endswith("publish-switchboard-status.sh"))
        with mock.patch.object(emit.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            emit.publish_sidebar(self.root, background=False)
        run.assert_called_once()

    def run_main(self, argv: list[str], close_ok: bool = True, archive_effect=None) -> list[str]:
        order: list[str] = []
        rebuild = subprocess.CompletedProcess([], 0)
        patches = [
            mock.patch.object(emit.sys, "argv", ["emit-workspace-update.py", *argv]),
            mock.patch.object(emit, "append_event_line"),
            mock.patch.object(emit, "write_json_file"),
            mock.patch.object(emit, "resolve_workspace_ref", return_value=""),
            mock.patch.object(emit, "apply_todo_updates"),
            mock.patch.object(emit, "clear_manual_open_workstream"),
            mock.patch.object(emit, "mark_scheduled_jobs_for_workstream"),
            mock.patch.object(emit, "current_turn_is_startup_hydration", return_value=False),
            mock.patch.object(emit.subprocess, "run", side_effect=lambda *a, **k: order.append("rebuild") or rebuild),
            mock.patch.object(emit, "maybe_close_waiting_workspace",
                              side_effect=lambda *a, **k: order.append("close") or close_ok),
            mock.patch.object(emit, "archive_on_done",
                              side_effect=archive_effect or (lambda *a, **k: order.append("archive"))),
            mock.patch.object(emit, "publish_sidebar",
                              side_effect=lambda root, background: order.append(f"publish:{'bg' if background else 'fg'}")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        try:
            emit.main()
        except (RuntimeError, OSError):
            order.append("raised")
        return order

    def test_owner_close_publishes_in_background_after_close_and_archive(self) -> None:
        order = self.run_main(["--source", "workstream:example-topic", "--status", "done", "--summary", "done",
                               "--close-workspace", "--clear-manual-open"])
        self.assertEqual(order, ["rebuild", "close", "archive", "publish:bg"])

    def test_failed_close_still_publishes_in_background(self) -> None:
        order = self.run_main(["--source", "workstream:example-topic", "--status", "done", "--summary", "done",
                               "--close-workspace"], close_ok=False)
        self.assertEqual(order, ["rebuild", "close", "publish:bg", "raised"])

    def test_archive_crash_still_publishes_in_background(self) -> None:
        def crash(*a, **k):
            raise FileNotFoundError("bash")
        order = self.run_main(["--source", "workstream:example-topic", "--status", "done", "--summary", "done",
                               "--close-workspace", "--clear-manual-open"], archive_effect=crash)
        self.assertEqual(order, ["rebuild", "close", "publish:bg", "raised"])

    def test_plain_update_keeps_the_synchronous_publish(self) -> None:
        order = self.run_main(["--source", "workstream:example-topic", "--status", "waiting", "--summary", "x",
                               "--skip-auto-close"])
        self.assertEqual(order, ["rebuild", "publish:fg", "archive"])


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests for dispatch_hold.py, the one switchboard launch hold (rt-5173ebc3e043).

A hold once written as TEMP lines in router.yaml was reverted by CoS and re-applied
by a worker, and no worker started for hours. The hold is now
state with who, when and why; dispatch.py's use of it is tested in test_dispatch.py
(SwitchboardHoldTests)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

os.environ["SWITCHBOARD_TEST_SANDBOX"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_hold as dh  # noqa: E402

T0 = datetime(2026, 12, 7, 17, 10, tzinfo=timezone.utc)   # Mon Dec 7 9:10 AM PT


class HoldStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_no_file_is_no_hold(self) -> None:
        self.assertIsNone(dh.current(self.state))
        self.assertEqual(dh.signature(self.state), "")
        self.assertEqual(dh.digest_line(self.state), "")

    def test_on_says_who_when_and_why(self) -> None:
        hold, created = dh.turn_on("{{OWNER_FIRST}}", "repo restore", self.state, T0)
        self.assertTrue(created)
        self.assertEqual(dh.current(self.state)["by"], "{{OWNER_FIRST}}")
        self.assertEqual(dh.describe(hold), "held by {{OWNER_FIRST}} since Mon Dec 7 9:10 AM PT: repo restore")
        self.assertIn("held by {{OWNER_FIRST}} since Mon Dec 7 9:10 AM PT: repo restore", dh.digest_line(self.state))
        self.assertTrue(dh.short(hold).startswith("Workers held by {{OWNER_FIRST}} since Mon Dec 7 9:10 AM PT: "))

    def test_on_needs_by_and_reason(self) -> None:
        for by, reason in (("", "why"), ("{{OWNER_FIRST}}", "  "), ("", "")):
            with self.assertRaises(ValueError):
                dh.turn_on(by, reason, self.state, T0)
        self.assertIsNone(dh.current(self.state))

    def test_second_on_keeps_since_and_told_and_updates_reason(self) -> None:
        dh.turn_on("{{OWNER_FIRST}}", "first", self.state, T0)
        dh.record_told(["rt-aaaaaaaaaaaa"], self.state, T0)
        later = T0.replace(hour=18)
        hold, created = dh.turn_on("CoS", "second", self.state, later)
        self.assertFalse(created)
        self.assertEqual((hold["since"], hold["by"], hold["reason"]), ("2026-12-07T17:10:00Z", "CoS", "second"))
        self.assertEqual([t["task_id"] for t in hold["told"]], ["rt-aaaaaaaaaaaa"])

    def test_off_returns_the_lifted_hold_and_keeps_a_record(self) -> None:
        dh.turn_on("{{OWNER_FIRST}}", "repo restore", self.state, T0)
        dh.record_told(["rt-aaaaaaaaaaaa", "rt-aaaaaaaaaaaa", "rt-bbbbbbbbbbbb"], self.state, T0)
        lifted = dh.turn_off("{{OWNER_FIRST}}", self.state, T0.replace(hour=19))
        self.assertEqual(lifted["lifted_by"], "{{OWNER_FIRST}}")
        self.assertEqual([t["task_id"] for t in lifted["told"]], ["rt-aaaaaaaaaaaa", "rt-bbbbbbbbbbbb"])
        self.assertIsNone(dh.current(self.state))
        data = json.loads(dh.hold_path(self.state).read_text(encoding="utf-8"))
        self.assertEqual(data["last_lifted"]["reason"], "repo restore")
        events = [json.loads(line)["event"] for line in (self.state / dh.LOG_NAME).read_text().splitlines()]
        self.assertEqual(events, ["on", "off"])
        self.assertIsNone(dh.turn_off("{{OWNER_FIRST}}", self.state, T0))   # nothing on: nothing lifted

    def test_tell_without_a_hold_records_nothing(self) -> None:
        self.assertEqual(dh.record_told(["rt-aaaaaaaaaaaa"], self.state, T0), [])
        self.assertFalse(dh.hold_path(self.state).exists())

    def test_a_broken_file_holds_until_off_rewrites_it(self) -> None:
        dh.hold_path(self.state).write_text("{not json", encoding="utf-8")
        hold = dh.current(self.state)
        self.assertIsNotNone(hold)
        self.assertTrue(hold["unreadable"])
        self.assertIn("hold off", hold["reason"])
        self.assertIsNotNone(dh.turn_off("CoS", self.state, T0))
        self.assertIsNone(dh.current(self.state))

    def test_signature_changes_with_reason_so_the_sidebar_republishes(self) -> None:
        dh.turn_on("{{OWNER_FIRST}}", "one", self.state, T0)
        first = dh.signature(self.state)
        dh.turn_on("{{OWNER_FIRST}}", "two", self.state, T0)
        self.assertNotEqual(first, dh.signature(self.state))

    def test_short_clips_a_long_reason(self) -> None:
        hold, _ = dh.turn_on("{{OWNER_FIRST}}", "x" * 200, self.state, T0)
        self.assertLess(len(dh.short(hold)), 140)
        self.assertTrue(dh.short(hold).endswith("…"))

    def test_status_cli_reads_the_state_dir_from_the_environment(self) -> None:
        saved = os.environ.get("SWITCHBOARD_STATE_DIR")
        os.environ["SWITCHBOARD_STATE_DIR"] = str(self.state)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                dh.main(["status", "--short"])
            self.assertEqual(out.getvalue(), "")
            dh.turn_on("{{OWNER_FIRST}}", "repo restore", self.state, T0)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                dh.main(["status", "--json"])
            payload = json.loads(out.getvalue())
            self.assertTrue(payload["held"])
            self.assertIn("held by {{OWNER_FIRST}}", payload["text"])
        finally:
            if saved is None:
                os.environ.pop("SWITCHBOARD_STATE_DIR", None)
            else:
                os.environ["SWITCHBOARD_STATE_DIR"] = saved


if __name__ == "__main__":
    unittest.main()

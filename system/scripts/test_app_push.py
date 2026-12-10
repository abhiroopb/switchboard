#!/usr/bin/env python3
"""Tests for app_push.py, the Inbox app's push events (rt-8b37fec7be6f).

Wrong impls these catch: a push that names a task id or a private workstream; ids that go backwards so the phone
misses an event; an unbounded file; the kill switch that does not stop asks; cos_phone_push not writing an event
when it pushes."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import app_push  # noqa: E402


class AppPush(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.env = mock.patch.dict(os.environ, {"SWITCHBOARD_APP_PUSH_ROOT": str(self.tmp), "SWITCHBOARD_APP_PUSH": "on"})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_add_and_after(self) -> None:
        a = app_push.add("question", 0, self.tmp, "Trip Planning", "Pick a hotel")["id"]
        b = app_push.add("done", 2, self.tmp, "Laptop Power", "")["id"]
        self.assertGreater(b, a)
        got = app_push.after(0, self.tmp)
        self.assertEqual([e["kind"] for e in got], ["question", "done"])
        self.assertEqual(got[0]["title"], "CoS needs you")
        self.assertEqual(got[0]["priority"], "high")
        self.assertIn("Trip Planning · question\nPick a hotel", got[0]["body"])
        self.assertIn("(plus 2 more)", got[1]["body"])
        self.assertEqual(app_push.after(b, self.tmp), [])
        self.assertEqual(app_push.latest_id(self.tmp), b)

    def test_ids_never_go_backwards(self) -> None:
        with mock.patch.object(app_push.time, "time", return_value=1000.0):
            ids = [app_push.add("done", 0, self.tmp)["id"] for _ in range(3)]
        self.assertEqual(ids, sorted(set(ids)))

    def test_file_is_capped(self) -> None:
        for _ in range(app_push.KEEP * 2 + 5):
            app_push.add("done", 0, self.tmp)
        lines = app_push.events_path(self.tmp).read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), app_push.KEEP * 2)
        self.assertGreaterEqual(len(lines), app_push.KEEP)
        ids = [json.loads(x)["id"] for x in lines]
        self.assertEqual(ids, sorted(ids))

    def test_add_works_while_a_reader_holds_the_file(self) -> None:
        # review, rt-8b37fec7be6f: Windows refuses os.replace while the server has the file open
        app_push.add("done", 0, self.tmp)
        with app_push.events_path(self.tmp).open(encoding="utf-8"):
            self.assertEqual(app_push.add("question", 0, self.tmp)["result"], "added")
        self.assertEqual(len(app_push.after(0, self.tmp)), 2)

    def test_writers_in_separate_processes_lose_nothing(self) -> None:
        # review, rt-8b37fec7be6f: an in-process lock let two writers in separate processes overwrite each other
        import subprocess
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import app_push; from pathlib import Path\n"
                "for _ in range(15): assert app_push.add('done', 0, Path(sys.argv[2]))['result'] == 'added'")
        procs = [subprocess.Popen([sys.executable, "-c", code, str(SCRIPTS), str(self.tmp)]) for _ in range(4)]
        self.assertEqual([p.wait(timeout=120) for p in procs], [0, 0, 0, 0])
        ids = [e["id"] for e in app_push.after(0, self.tmp, limit=1000)]
        self.assertEqual(len(ids), 60)
        self.assertEqual(len(set(ids)), 60)

    def test_unreadable_is_not_empty(self) -> None:
        app_push.add("done", 0, self.tmp)
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("locked")):
            with self.assertRaises(app_push.Unreadable):
                app_push.after(0, self.tmp)
            self.assertEqual(app_push.status(self.tmp)["events"], 0)   # status and writers carry on

    def test_kill_switch(self) -> None:
        with mock.patch.dict(os.environ, {"SWITCHBOARD_APP_PUSH": "off"}):
            self.assertEqual(app_push.add("question", 0, self.tmp)["result"], "off")
            self.assertEqual(app_push.add("cos-stuck", 0, self.tmp)["result"], "off")

    def test_private_workstream_and_ids_scrubbed(self) -> None:
        import cos_phone_push
        import private_workstreams
        with mock.patch.object(cos_phone_push, "ledger_row", return_value={"workstream": "example-private"}), \
             mock.patch.object(private_workstreams, "is_private_slug", return_value=True) as p:
            label, summary = app_push.detail(self.tmp, "rt-aaaaaaaaaaa1", "Money", "balance is 4,000", "question")
        self.assertEqual((label, summary), ("Private workstream", ""))
        p.assert_called_once()
        msg = app_push.message_for("question", 0, label, summary)
        self.assertNotIn("rt-", json.dumps(msg))

    def test_a_label_drops_people_digits_and_the_summary(self) -> None:
        import cos_phone_push
        import private_workstreams
        (self.tmp / "people").mkdir()
        (self.tmp / "people" / "jane-example.md").write_text("x", encoding="utf-8")
        with mock.patch.object(cos_phone_push, "ledger_row", return_value={"workstream": "example-topic"}), \
             mock.patch.object(private_workstreams, "is_private_slug", return_value=False):
            label, summary = app_push.detail(self.tmp, "rt-aaaaaaaaaaa1", "Jane Example Review 2026",
                                             "Send 4,000 to rt-aaaaaaaaaaa2?", "question")
        self.assertEqual((label, summary), ("someone Review", ""))

    def test_cos_phone_push_writes_an_event(self) -> None:
        import cos_phone_push
        lead = {"kind": "question", "task": "rt-aaaaaaaaaaa1", "name": "Trip Planning", "text": "Pick a hotel?"}
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_NO_TIMER": "", "SWITCHBOARD_TEST_SANDBOX": ""}), \
             mock.patch.object(app_push, "detail", return_value=("Trip Planning", "Pick a hotel?")):
            self.assertEqual(cos_phone_push.app_leg(self.tmp, "question", 0, lead), "added")
        self.assertEqual([e["kind"] for e in app_push.after(0, self.tmp)], ["question"])
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_NO_TIMER": "1"}):
            self.assertEqual(cos_phone_push.app_leg(self.tmp, "question", 0, lead), "skipped")


if __name__ == "__main__":
    unittest.main(verbosity=1)

#!/usr/bin/env python3
"""cos_stuck_watch.py and the permission relay's undelivered path (rt-7ba64c748b09).

The CoS tab once sat overnight on one dialog. Every callback waited, the relay
skipped the prompt (CoS is an operator tab), quiet hours dropped every phone push, and nothing counted how long CoS
had been stuck. Hermetic: a temp state dir, fake senders and screens, a fake ledger. Nothing reaches a live tab.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

TMP = tempfile.TemporaryDirectory()
os.environ["SWITCHBOARD_STATE_DIR"] = str(Path(TMP.name) / "state")
os.environ["PERMISSION_RELAY_OWNER_DELAY"] = "0"
os.environ["SWITCHBOARD_TEST_SANDBOX"] = "1"
os.environ["PERMISSION_RELAY_AUTO_LOG"] = str(Path(TMP.name) / "auto-approved-prompts.md")
os.environ["SWITCHBOARD_PLUGIN_CONFIG"] = str(Path(TMP.name) / "plugin-config.json")
os.environ["SWITCHBOARD_COS_STUCK_STATE"] = str(Path(TMP.name) / "cos-stuck-watch.json")
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import permission_relay as relay  # noqa: E402
import cos_stuck_watch as watch  # noqa: E402

spec = importlib.util.spec_from_file_location("inbox_mod", SCRIPTS / "inbox.py")
inbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inbox)

PROMPT_SCREEN = """\
 Bash command
   rm -f out/shot-1.png
 Do you want to proceed?
 ❯ 1. Yes
   2. No, and tell Claude what to do differently (esc)
"""
TAB = {"ref": "workspace:7", "id": "WS-7", "title": "🔧 Switchboard Maintenance 2"}
ROW = {"id": "rt-0123456789ab", "status": "active", "workstream": "switchboard-maintenance", "workspace_ref": "workspace:7",
       "session_id": "sess-1", "attempt_id": "rt-0123456789ab.a1"}
DAY = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)      # 10 AM PT, outside quiet hours
NIGHT = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)     # midnight PT, inside quiet hours


class FakeLedger:
    def __init__(self) -> None:
        self.payload = {"tasks": [json.loads(json.dumps(ROW))]}

    def find_task(self, payload, task_id):
        return next((t for t in payload["tasks"] if t.get("id") == task_id), None)

    def locked_mutation(self, fn):
        return fn(self.payload)

    def load_payload(self):
        return self.payload


class Sender:
    def __init__(self, result: str = "sent") -> None:
        self.calls = []
        self.result = result

    def __call__(self, kind, root, held=0, workstream=""):
        self.calls.append((kind, held, workstream))
        return {"result": self.result}


def reset_state() -> None:
    for path in (relay._state_path(), Path(os.environ["SWITCHBOARD_COS_STUCK_STATE"])):
        if path.exists():
            path.unlink()


class CosStuckTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_state()
        self.root = Path(TMP.name)
        patcher = mock.patch.object(relay, "undelivered", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tick(self, moment, state="blocked", sender=None):
        return watch.check(self.root, moment=moment, cos={"ref": "workspace:715", "state": state},
                           sender=sender or Sender())

    def test_one_alert_after_ten_minutes_and_none_before(self) -> None:
        sender = Sender()
        self.assertNotIn("alert", self.tick(DAY, sender=sender)["cos"])
        self.assertNotIn("alert", self.tick(DAY + timedelta(minutes=9), sender=sender)["cos"])
        self.assertEqual(self.tick(DAY + timedelta(minutes=10), sender=sender)["cos"]["alert"], "sent")
        self.tick(DAY + timedelta(minutes=30), sender=sender)
        self.assertEqual([c[0] for c in sender.calls], ["cos-stuck"])

    def test_the_cos_alert_goes_out_at_night_by_default(self) -> None:
        # The stuck-CoS alert ignores quiet hours unless SWITCHBOARD_COS_STUCK_QUIET=on.
        sender = Sender()
        self.tick(NIGHT, sender=sender)
        self.assertEqual(self.tick(NIGHT + timedelta(minutes=10), sender=sender)["cos"]["alert"], "sent")

    def test_quiet_on_holds_the_alert_until_quiet_hours_end(self) -> None:
        patcher = mock.patch.dict(os.environ, {"SWITCHBOARD_COS_STUCK_QUIET": "on"})
        patcher.start()
        self.addCleanup(patcher.stop)
        sender = Sender()
        self.tick(NIGHT, sender=sender)
        self.assertEqual(self.tick(NIGHT + timedelta(minutes=20), sender=sender)["cos"]["held"], "quiet hours")
        self.assertEqual(sender.calls, [])
        morning = NIGHT + timedelta(hours=7, minutes=10)   # 7:10 AM PT
        self.assertEqual(self.tick(morning, sender=sender)["cos"]["alert"], "sent")

    def test_a_new_spell_alerts_again_and_a_failed_send_retries(self) -> None:
        sender = Sender("app-failed")
        self.tick(DAY, sender=sender)
        self.tick(DAY + timedelta(minutes=10), sender=sender)
        self.tick(DAY + timedelta(minutes=20), sender=sender)
        self.assertEqual(len(sender.calls), 2, "a send that failed tries again next tick")
        ok = Sender()
        self.assertEqual(self.tick(DAY + timedelta(minutes=30), state="idle", sender=ok)["cos"]["status"], "clear")
        self.tick(DAY + timedelta(minutes=40), sender=ok)
        self.tick(DAY + timedelta(minutes=50), sender=ok)
        self.assertEqual([c[0] for c in ok.calls], ["cos-stuck"])

    def test_kill_switch(self) -> None:
        with mock.patch.dict(os.environ, {"SWITCHBOARD_COS_STUCK_WATCH": "off"}):
            self.assertEqual(self.tick(DAY), {"status": "off"})


class UndeliveredPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_state()
        # These cover the inbox path; test_permission_relay.AllowAllTests covers allow-all.
        patcher = mock.patch.dict(os.environ, {"PERMISSION_RELAY_ALLOW_ALL": "off"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ledger = FakeLedger()
        for name, value in (("find_tab", TAB), ("is_operator_tab", False), ("live_row", ROW),
                            ("read_screen", PROMPT_SCREEN), ("transcript_tool_call", {})):
            patcher = mock.patch.object(relay, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (("_ledger", self.ledger), ("owner_name", "Switchboard Maintenance")):
            patcher = mock.patch.object(relay.owner_tabs, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(relay, "recorded_ask", return_value={"tool": "Bash", "command": "rm -f out/shot-1.png"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def questions(self):
        return self.ledger.payload["tasks"][0].get("worker_questions") or []

    def test_own_task_files_are_pressed_by_the_relay_without_cos(self) -> None:
        own = {"case": relay.permission_case.OWN, "targets": ["out/shot-1.png"], "reason": ""}
        with mock.patch.object(relay, "prompt_case", return_value=own), \
             mock.patch.object(relay, "answer", return_value={"status": "answered", "report_line": "Allowed rm"}) as pressed, \
             mock.patch.object(relay, "deliver", return_value={"sent": False, "reason": "busy"}) as told:
            result = relay.send({"workspace_id": "WS-7", "session_id": "sess-1"})
        self.assertTrue(result["auto_answered"])
        pressed.assert_called_once_with("allow", ref="workspace:7", task_id=ROW["id"], auto=True)
        self.assertEqual(told.call_count, 1, "CoS hears about it once, as a note, and nothing waits on it")
        self.assertEqual(self.questions(), [])

    def test_an_auto_answer_the_check_refuses_goes_to_cos_as_before(self) -> None:
        own = {"case": relay.permission_case.OWN, "targets": [], "reason": ""}
        with mock.patch.object(relay, "prompt_case", return_value=own), \
             mock.patch.object(relay, "answer", return_value={"status": "rejected", "reason": "not own"}), \
             mock.patch.object(relay, "deliver", return_value={"sent": True, "cos_ref": "workspace:715"}) as told:
            result = relay.send({"workspace_id": "WS-7", "session_id": "sess-1"})
        self.assertTrue(result["sent"])
        self.assertIn("auto-allow", told.call_args[0][0])

    def test_a_prompt_cos_refuses_becomes_an_inbox_ask_once(self) -> None:
        ask = {"case": relay.permission_case.ASK, "targets": [], "reason": "not own"}
        refused = {"sent": False, "reason": "the recipient's composer holds a draft; not typing over it"}
        with mock.patch.object(relay, "prompt_case", return_value=ask), \
             mock.patch.object(relay, "deliver", return_value=refused):
            relay.send({"workspace_id": "WS-7", "session_id": "sess-1"})
            relay.send({"workspace_id": "WS-7", "session_id": "sess-1"})
        qs = self.questions()
        self.assertEqual(len(qs), 1)
        self.assertTrue(qs[0]["permission_prompt"])
        self.assertIn("rm -f out/shot-1.png", qs[0]["question"])
        self.assertEqual(len(relay.undelivered()), 1)
        item = inbox.question_item(self.ledger.payload["tasks"][0], qs[0], 0)
        self.assertEqual([o["reply"] for o in item["options"]], ["allow", "deny"])

    def test_the_watcher_alerts_after_ten_minutes_and_closes_a_prompt_that_left(self) -> None:
        ask = {"case": relay.permission_case.ASK, "targets": [], "reason": "not own"}
        with mock.patch.object(relay, "prompt_case", return_value=ask), \
             mock.patch.object(relay, "deliver", return_value={"sent": False, "reason": "no CoS tab open"}):
            relay.send({"workspace_id": "WS-7", "session_id": "sess-1"})
        key, entry = next(iter(relay.undelivered().items()))
        at = datetime.fromisoformat(entry["at"].replace("Z", "+00:00"))
        if relay.permission_case and watch.quiet(Path(TMP.name), at + timedelta(minutes=11)):
            self.skipTest("the recorded time falls in quiet hours")
        sender = Sender()
        out = watch.check_prompts(Path(TMP.name), at + timedelta(minutes=11), sender, False, visible=lambda ref: True)
        self.assertEqual(out[0]["alert"], "sent")
        self.assertEqual(sender.calls, [("waiting", 0, "Switchboard Maintenance")])
        watch.check_prompts(Path(TMP.name), at + timedelta(minutes=21), sender, False, visible=lambda ref: True)
        self.assertEqual(len(sender.calls), 1)
        out = watch.check_prompts(Path(TMP.name), at + timedelta(minutes=31), sender, False, visible=lambda ref: False)
        self.assertEqual(out[0]["status"], "closed")
        self.assertEqual(relay.undelivered(), {})
        self.assertTrue(self.questions()[0]["answered"])

    def test_answering_the_prompt_closes_its_inbox_ask(self) -> None:
        ask = {"case": relay.permission_case.ASK, "targets": [], "reason": "not own"}
        with mock.patch.object(relay, "prompt_case", return_value=ask), \
             mock.patch.object(relay, "deliver", return_value={"sent": False, "reason": "no CoS tab open"}):
            relay.send({"workspace_id": "WS-7", "session_id": "sess-1"})
        relay.close_undelivered_for("workspace:7", "allow")
        self.assertEqual(relay.undelivered(), {})
        self.assertEqual(self.questions()[0]["answer"], "allow")

    def record(self, command: str) -> None:
        ask = {"case": relay.permission_case.ASK, "targets": [], "reason": "not own"}
        with mock.patch.object(relay, "prompt_case", return_value=ask), \
             mock.patch.object(relay, "recorded_ask", return_value={"tool": "Bash", "command": command}), \
             mock.patch.object(relay, "deliver", return_value={"sent": False, "reason": "no CoS tab open"}):
            relay.send({"workspace_id": "WS-7", "session_id": "sess-1"})

    def test_a_late_phone_allow_never_presses_a_different_command(self) -> None:
        # Review: the phone showed `cd w && git status`; the tab now asks `cd w && rm -rf ~/Documents`.
        self.record("cd C:/w/rt-1 && git status")
        later = PROMPT_SCREEN.replace("rm -f out/shot-1.png", "cd C:/w/rt-1 && rm -rf ~/Documents")
        with mock.patch.object(relay, "read_screen", return_value=later), \
             mock.patch.object(relay, "send_key", return_value=True) as pressed:
            result = relay.answer("allow", ref="workspace:7", settle=0)
        self.assertEqual(result["status"], "failed")
        self.assertIn("exact command the phone showed", result["reason"])
        pressed.assert_not_called()

    def test_a_long_or_multi_line_command_is_deny_only_on_the_phone(self) -> None:
        self.record("echo updating notes\nrm -rf out/x\nrm -rf out/y\nrm -rf ~/Documents")
        q = self.questions()[0]
        self.assertIn("rm -rf ~/Documents", q["question"])
        self.assertEqual(len(q["options"]), 1)
        item = inbox.question_item(self.ledger.payload["tasks"][0], q, 0)
        self.assertEqual([o["reply"] for o in item["options"]], ["deny"])

    def test_an_unreadable_screen_keeps_the_ask(self) -> None:
        self.record("rm -f out/shot-1.png")
        key, entry = next(iter(relay.undelivered().items()))
        at = datetime.fromisoformat(entry["at"].replace("Z", "+00:00"))
        out = watch.check_prompts(Path(TMP.name), at + timedelta(minutes=5), Sender(), False, visible=lambda ref: None)
        self.assertEqual(out[0]["status"], "unknown")
        self.assertIn(key, relay.undelivered())
        self.assertFalse(self.questions()[0]["answered"])

    def test_the_hook_and_the_sweep_press_an_own_files_prompt_once(self) -> None:
        own = {"case": relay.permission_case.OWN, "targets": ["out/shot-1.png"], "reason": ""}
        with mock.patch.object(relay, "prompt_case", return_value=own), \
             mock.patch.object(relay, "answer", return_value={"status": "unclear"}) as pressed, \
             mock.patch.object(relay, "deliver", return_value={"sent": False, "reason": "busy"}):
            relay.send({"workspace_id": "WS-7", "session_id": "sess-1"})
            second = relay.send({"workspace_id": "WS-7", "session_id": "sess-1"})
        self.assertEqual(pressed.call_count, 1)
        self.assertIn("another relay run", second["reason"])

    def test_an_unreadable_cos_state_keeps_the_stuck_clock(self) -> None:
        reset_state()
        sender = Sender()
        root = Path(TMP.name)
        with mock.patch.object(relay, "undelivered", return_value={}):
            watch.check(root, moment=DAY, cos={"state": "blocked"}, sender=sender)
            watch.check(root, moment=DAY + timedelta(minutes=6), cos={"state": ""}, sender=sender)
            out = watch.check(root, moment=DAY + timedelta(minutes=10), cos={"state": "blocked"}, sender=sender)
        self.assertEqual(out["cos"]["alert"], "sent")

    def test_a_steer_reply_of_allow_is_a_permission_answer_not_an_allow_question(self) -> None:
        import dispatch
        self.assertEqual(dispatch.permission_steer("allow"), "allow")
        row = dict(ROW, worker_questions=[{"id": "q1", "permission_prompt": True, "answered": False,
                                           "options": list(relay.PROMPT_OPTIONS), "asked_at": "2026-12-09T08:00:00Z"}])
        self.assertFalse(dispatch.allow_answer_steer(row, "allow"))


if __name__ == "__main__":
    unittest.main()

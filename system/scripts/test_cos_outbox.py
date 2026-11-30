#!/usr/bin/env python3
"""Undeliverable CoS callbacks: the labelled composer rule parses, a refused
worker question is parked, the CoS hook text carries it once and marks it delivered."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("RUNNING_TASKS_FILE", str(Path(_TMP.name) / "running-tasks.json"))
os.environ.setdefault("OWNER_TABS_ROOT", _TMP.name)
import ask_cos  # noqa: E402
import cos_outbox  # noqa: E402

_spec = importlib.util.spec_from_file_location("shim", Path(__file__).with_name("mux") / "cmux-shim.py")
SHIM = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SHIM)
RULE = "─" * 60
LIVE_COS = "\n".join(["✻ Baked for 14s · done 4:36 PM", RULE + " ◉ xhigh · /effort ─", "> ", RULE,
                      "  ⏵⏵ bypass permissions on (shift+tab to cycle)"])


class RuleTests(unittest.TestCase):
    def test_effort_label_in_the_rule_still_reads_as_a_composer(self) -> None:
        self.assertEqual(SHIM.Shim.composer(LIVE_COS), ("claude-empty", ""))
        self.assertEqual(SHIM.Shim.composer(LIVE_COS.replace("> ", "> my draft"))[0], "claude-text")

    def test_two_labels_or_no_closing_rule_are_not_a_rule(self) -> None:
        self.assertIsNone(SHIM.Shim.COMPOSER_RULE.match(RULE + " a ─ b ─"))
        self.assertIsNone(SHIM.Shim.COMPOSER_RULE.match(RULE + " label"))


class OutboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        ledger = Path(self.dir.name) / "running-tasks.json"
        ledger.write_text(json.dumps({"version": 2, "tasks": [
            {"id": "rt-q1", "status": "active", "workstream": "switchboard-maintenance"},
            {"id": "rt-000000000205", "status": "done", "workstream": "switchboard-maintenance", "report_delivered": False,
             "finished_at": "2026-11-28T23:00:00Z"}]}), encoding="utf-8")
        self.push_state = Path(self.dir.name) / "phone-push"
        p = patch.dict(os.environ, {"RUNNING_TASKS_FILE": str(ledger), "SWITCHBOARD_COS_OUTBOX_DIR": str(Path(self.dir.name) / "box"),
                                    "OWNER_ACTION_CAPTURE_DISABLED": "1", "SWITCHBOARD_TEST_SANDBOX": "1",
                                    "SWITCHBOARD_PHONE_PUSH": "on", "SWITCHBOARD_PHONE_PUSH_STATE_DIR": str(self.push_state),
                                    "SWITCHBOARD_PHONE_PUSH_NOW": "2026-11-16T22:00:00Z", "SWITCHBOARD_PHONE_PUSH_NO_TIMER": "1",
                                    "SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS": "900",
                                    "CLAUDE_CODE_DISABLE_NOTIFICATION_PRESENCE_CHECK": "1"})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("ASK_COS_DRY_RUN", None)
        self.ledger = ledger

    def q(self) -> dict:
        return json.loads(self.ledger.read_text(encoding="utf-8"))["tasks"][0]["worker_questions"][0]

    def test_refused_ask_is_parked_shown_once_and_marked_delivered(self) -> None:
        with patch.object(ask_cos, "send_once", lambda line: {"ok": False, "reason": "no Claude composer on screen"}), \
                patch.object(ask_cos, "spawn_retry", lambda *a: None), patch("sys.stdout"):
            ask_cos.main(["ask", "--task-id", "rt-q1", "--option", "A", "--option", "B", "--default", "a", "Pick?"])
        self.assertEqual(len(cos_outbox.entries()), 1)
        self.assertFalse(self.q()["delivered"])
        text = cos_outbox.context_text()
        self.assertIn("[WORKER QUESTION]", text)
        self.assertIn("no Claude composer on screen", text)
        self.assertEqual(cos_outbox.context_text(), "")
        self.assertTrue(self.q()["delivered"])
        self.assertEqual(self.q()["delivered_via"], "cos-context")

    def test_retry_stops_when_the_hook_took_the_line(self) -> None:
        with patch.object(ask_cos, "send_once", lambda line: {"ok": False, "reason": "busy"}), \
                patch.object(ask_cos, "spawn_retry", lambda *a: None), patch("sys.stdout"):
            ask_cos.main(["ask", "--task-id", "rt-q1", "Pick?"])
        cos_outbox.context_text()
        calls: list[str] = []
        with patch.object(ask_cos, "send_once", lambda line: calls.append(line) or {"ok": True}), \
                patch.object(ask_cos.time, "sleep", lambda s: None), patch("sys.stdout"):
            ask_cos.main(["retry", "--task-id", "rt-q1", "--qid", "q1"])
        self.assertEqual(calls, [])

    # --- rt-000000000209: reports, phone push, flush, park-on-fail -----------------------

    REPORT = "[📊 Switchboard Maintenance · rt-000000000205] done: outbox wired into the tick."

    def row(self, task_id: str = "rt-000000000205") -> dict:
        return next(t for t in json.loads(self.ledger.read_text(encoding="utf-8"))["tasks"] if t["id"] == task_id)

    def park_report(self, line: str | None = None) -> int:
        with patch("sys.stdin", io.StringIO(line or self.REPORT)), patch("sys.stdout", io.StringIO()):
            return cos_outbox.main(["park", "--key", "report-rt-000000000205", "--kind", "report",
                                    "--task-id", "rt-000000000205", "--reason", "no Claude composer on screen"])

    def push_held(self) -> list:
        path = self.push_state / "state.json"
        return json.loads(path.read_text(encoding="utf-8")).get("held", []) if path.exists() else []

    def test_parked_report_shown_by_the_hook_counts_as_delivered_for_reap(self) -> None:
        self.assertEqual(self.park_report(), 0)
        self.assertIsNot(self.row().get("report_delivered"), True)
        with patch("sys.stdout", io.StringIO()) as printed:
            text = cos_outbox.context_text()
        self.assertEqual(printed.getvalue(), "")   # the hook's stdout is its JSON reply
        self.assertIn("outbox wired into the tick", text)
        self.assertTrue(self.row()["report_delivered"])
        self.assertIn("outbox", self.row()["note"])
        self.assertEqual(cos_outbox.entries(), [])

    def test_a_delivered_report_is_never_parked_again(self) -> None:
        cos_outbox.settle_report("rt-000000000205", "cos-context")
        self.park_report()
        self.assertEqual(cos_outbox.entries(), [])

    def test_parked_ask_is_held_for_the_phone_and_its_typed_arrival_pushes_once(self) -> None:
        import cos_phone_push
        line = "[WORKER QUESTION] Example Device worker (rt-000000000205, q2) asks: Which snapshot? Default (a)."
        cos_outbox.park("question-rt-000000000205-q2", line, sender="x", kind="worker-question", reason="busy")
        held = self.push_held()
        self.assertEqual([(h["kind"], h.get("parked")) for h in held], [("question", True)])
        # Parking again (a retry refusal) holds nothing new.
        cos_outbox.park("question-rt-000000000205-q2", line, sender="x", kind="worker-question", reason="busy")
        self.assertEqual(len(self.push_held()), 1)
        # The line reaches CoS typed later: the hook's decision cues the held ask, not a "repeat".
        root = Path(os.environ["OWNER_TABS_ROOT"])
        decision = cos_phone_push.decide(line, "cos-1", root)
        self.assertEqual(decision["decision"], "cued")
        self.assertEqual(decision["lead"], "question")
        self.assertEqual(self.push_held(), [])
        self.assertEqual(cos_phone_push.decide(line, "cos-1", root)["decision"], "repeat")

    def test_parked_ask_overnight_is_logged_missed_not_held(self) -> None:
        line = "[WORKER QUESTION] Example Device worker (rt-000000000205, q3) asks: Keep it? Default (a)."
        with patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_NOW": "2026-11-17T08:00:00Z"}):   # midnight PT
            got = cos_outbox.park("question-rt-000000000205-q3", line, sender="x", kind="worker-question", reason="r")
        self.assertEqual(got["phone_push"], "quiet")
        self.assertEqual(self.push_held(), [])
        self.assertTrue((self.push_state / "missed.jsonl").exists())

    def test_flush_settles_a_report_only_when_proven(self) -> None:
        import owner_tabs
        self.park_report()
        with patch.object(owner_tabs, "cos_tab", lambda *a: {"ref": "workspace:1"}), \
                patch.object(owner_tabs, "cmux_workspaces", lambda: []), \
                patch.object(owner_tabs, "agents_by_workspace", lambda: {}), \
                patch.object(owner_tabs, "agent_message", lambda *a: {"ok": True, "verified": False}):
            self.assertEqual(cos_outbox.flush()["sent"], 1)
        self.assertIsNot(self.row().get("report_delivered"), True)   # the waiter's seen check settles it
        self.assertEqual(cos_outbox.entries(), [])
        self.park_report()
        with patch.object(owner_tabs, "cos_tab", lambda *a: {"ref": "workspace:1"}), \
                patch.object(owner_tabs, "cmux_workspaces", lambda: []), \
                patch.object(owner_tabs, "agents_by_workspace", lambda: {}), \
                patch.object(owner_tabs, "agent_message", lambda *a: {"ok": True, "verified": True}):
            cos_outbox.flush()
        self.assertTrue(self.row()["report_delivered"])

    def test_flush_keeps_the_line_when_cos_refuses(self) -> None:
        import owner_tabs
        self.park_report()
        with patch.object(owner_tabs, "cos_tab", lambda *a: {"ref": "workspace:1"}), \
                patch.object(owner_tabs, "cmux_workspaces", lambda: []), \
                patch.object(owner_tabs, "agents_by_workspace", lambda: {}), \
                patch.object(owner_tabs, "agent_message", lambda *a: {"ok": False, "reason": "draft in the box"}):
            self.assertEqual(cos_outbox.flush()["status"], "refused")
        self.assertEqual(len(cos_outbox.entries()), 1)

    def test_long_line_goes_to_a_file_the_context_names(self) -> None:
        long = self.REPORT + " " + ("word " * 600)
        self.park_report(long)
        text = cos_outbox.context_text()
        self.assertIn("[full message,", text)
        path = Path(text.split("characters: ", 1)[1].split(": read that file", 1)[0])
        self.assertEqual(path.read_text(encoding="utf-8").strip(), long.strip())

    def test_claim_cli_exit_codes(self) -> None:
        with patch("sys.stdout", io.StringIO()):
            self.assertEqual(cos_outbox.main(["claim", "--key", "report-rt-000000000205"]), 1)
            self.park_report()
            self.assertEqual(cos_outbox.main(["claim", "--key", "report-rt-000000000205"]), 0)
            self.assertEqual(cos_outbox.main(["claim", "--key", "report-rt-000000000205"]), 2)
            cos_outbox.main(["release", "--key", "report-rt-000000000205", "--reason", "x"])
        self.assertEqual(len(cos_outbox.entries()), 1)

    def test_park_on_fail_parks_only_lines_for_the_cos_tab(self) -> None:
        import owner_tabs
        with patch.object(owner_tabs, "cos_tab", lambda *a: {"ref": "workspace:440"}), \
                patch.object(owner_tabs, "cmux_workspaces", lambda: []), \
                patch.object(owner_tabs, "agents_by_workspace", lambda: {}):
            self.assertFalse(owner_tabs.park_refused("workspace:12", "hello", "switchboard", "busy")["parked"])
            got = owner_tabs.park_refused("workspace:440", "hello", "switchboard", "busy")
        self.assertTrue(got["parked"])
        self.assertEqual([e["kind"] for e in cos_outbox.entries()], ["message"])

    def test_park_on_fail_cli_exits_4_when_parked(self) -> None:
        import owner_tabs
        with patch.object(owner_tabs, "agent_message", lambda *a, **k: {"ok": False, "reason": "busy"}), \
                patch.object(owner_tabs, "park_refused", lambda *a: {"parked": True, "key": "k"}), \
                patch("sys.argv", ["owner_tabs.py", "message", "--ref", "workspace:440", "--text", "hi",
                                   "--park-on-fail"]), patch("sys.stdout", io.StringIO()):
            self.assertEqual(owner_tabs.main(), 4)
        with patch.object(owner_tabs, "agent_message", lambda *a, **k: {"ok": False, "reason": "busy"}), \
                patch("sys.argv", ["owner_tabs.py", "message", "--ref", "workspace:440", "--text", "hi"]), \
                patch("sys.stdout", io.StringIO()):
            self.assertEqual(owner_tabs.main(), 1)


class TickTests(unittest.TestCase):
    """The command-center tick flushes the outbox, and costs no Python when it is empty."""

    def run_loop(self, box: Path, root: Path) -> str:
        bash = shutil.which("bash") or "bash"
        env = {**os.environ, "REPO_ROOT": root.as_posix(), "STATE_DIR": (root / "state").as_posix(),
               "SWITCHBOARD_COS_OUTBOX_DIR": box.as_posix()}
        out = subprocess.run([bash, str(Path(__file__).with_name("command-center-loop.sh")), "--flush-outbox-only"],
                             capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def test_tick_flushes_parked_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, box = Path(tmp) / "repo", Path(tmp) / "box"
            (root / "system" / "scripts").mkdir(parents=True)
            stub = root / "system" / "scripts" / "cos_outbox.py"
            stub.write_text("import json\nprint(json.dumps({'status': 'sent', 'sent': 1}))\n", encoding="utf-8")
            self.assertEqual(self.run_loop(box, root), "")          # nothing parked: no run, no line
            box.mkdir()
            (box / "report-rt-1.json").write_text("{}", encoding="utf-8")
            self.assertIn('cos outbox flush: {"status": "sent", "sent": 1}', self.run_loop(box, root))


if __name__ == "__main__":
    unittest.main()

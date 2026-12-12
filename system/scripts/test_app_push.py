#!/usr/bin/env python3
"""Tests for app_push.py, the Inbox app's push events.

Wrong impls these catch: a push that names a task id or a private workstream; ids that go backwards so the phone
misses an event; an unbounded file; the kill switch that does not stop asks; a kill switch that silences the
remote access check; cos_phone_push not writing an event when it pushes."""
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
        a = app_push.add("question", 0, self.tmp, "🧳 Trip Planning", "Pick a hotel")["id"]
        b = app_push.add("done", 2, self.tmp, "🔌 Laptop Power", "")["id"]
        self.assertGreater(b, a)
        got = app_push.after(0, self.tmp)
        self.assertEqual([e["kind"] for e in got], ["question", "done"])
        self.assertEqual(got[0]["title"], "🧳 Trip Planning · question")
        self.assertEqual(got[0]["priority"], "high")
        self.assertEqual(got[0]["body"], "Pick a hotel")
        self.assertEqual(got[1]["title"], "✅ Laptop Power")
        self.assertIn("Plus 2 more.", got[1]["body"])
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
        # review, Windows refuses os.replace while the server has the file open
        app_push.add("done", 0, self.tmp)
        with app_push.events_path(self.tmp).open(encoding="utf-8"):
            self.assertEqual(app_push.add("question", 0, self.tmp)["result"], "added")
        self.assertEqual(len(app_push.after(0, self.tmp)), 2)

    def test_writers_in_separate_processes_lose_nothing(self) -> None:
        # review, an in-process lock let cos_phone_push and the drift check overwrite each other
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
            self.assertEqual(app_push.add("remote-check", 0, self.tmp)["result"], "added")

    def _task(self, slug: str, name: str, emoji: str, private: bool = False) -> str:
        ws = self.tmp / "workstreams" / slug
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "config.yaml").write_text(f"name: {name}\nemoji: {emoji}\nstatus: active\n", encoding="utf-8")
        cfg = self.tmp / "system" / "config"
        cfg.mkdir(parents=True, exist_ok=True)
        if private:
            (cfg / "private-workstreams.txt").write_text(slug + "\n", encoding="utf-8")
        elif not (cfg / "private-workstreams.txt").exists():
            (cfg / "private-workstreams.txt").write_text("", encoding="utf-8")
        state = self.tmp / "system" / "state"
        state.mkdir(parents=True, exist_ok=True)
        task = "rt-" + (slug.replace("-", "") + "000000000000")[:12]
        path = state / "running-tasks.json"
        rows = json.loads(path.read_text(encoding="utf-8"))["tasks"] if path.exists() else []
        rows.append({"id": task, "workstream": slug})
        path.write_text(json.dumps({"tasks": rows}), encoding="utf-8")
        return task

    def describe(self, task: str, name: str, text: str, kind: str = "question"):
        with mock.patch.object(app_push, "_lean", return_value=("", "")):
            return app_push.describe(self.tmp, task, name, text, kind)

    def test_descriptive_ask(self) -> None:
        """Notifications are descriptive, never a bare "something needs you"."""
        task = self._task("nightly-backup", "Nightly Backup", "📇")
        label, body, generic = self.describe(task, "Nightly Backup", "Keep the laptop plugged in overnight for the catch-up?")
        self.assertEqual((label, generic), ("📇 Nightly Backup", False))
        self.assertIn("plugged in overnight", body)
        msg = app_push.message_for("question", 0, label, body, generic)
        self.assertEqual(msg["title"], "📇 Nightly Backup · question")
        self.assertNotIn("rt-", json.dumps(msg, ensure_ascii=False))
        with mock.patch.object(app_push, "_lean", return_value=("a", "Keep it plugged in")):
            self.assertIn("Lean: a · Keep it plugged in", app_push.describe(self.tmp, task, "Nightly Backup", "Plug it in?", "question")[1])

    def test_finished_task(self) -> None:
        task = self._task("nightly-backup", "Nightly Backup", "📇")
        label, body, generic = self.describe(task, "Nightly Backup", "Backup caught up overnight.\nMore detail here.", "done")
        msg = app_push.message_for("done", 0, label, body, generic)
        self.assertEqual(msg["title"], "✅ Nightly Backup")
        self.assertIn("caught up overnight", msg["body"])
        self.assertNotIn("More detail", msg["body"])

    def test_private_and_sensitive_stay_generic(self) -> None:
        priv = self._task("money-plan", "Money Plan", "💰", private=True)
        label, body, generic = self.describe(priv, "Money Plan", "Move the old 401 rollover now?")
        self.assertTrue(generic)
        self.assertEqual(body, "")
        self.assertEqual(app_push.message_for("question", 0, label, body, generic)["title"], "💰 Money Plan needs you")
        pub = self._task("home-network", "Home Network", "📶")
        for text in ("Pay the invoice for $40?", "Rotate the router password?", "Which bank account gets it?",
                     "Is the API key still valid?"):
            label, body, generic = self.describe(pub, "Home Network", text)
            self.assertTrue(generic, text)
            self.assertEqual(body, "", text)
            msg = app_push.message_for("question", 0, label, body, generic)
            self.assertEqual((msg["title"], msg["body"]), ("📶 Home Network needs you", ""))
        self.assertTrue(self.describe("rt-unknown00000", "Mystery", "Pick one?")[2])   # unknown task: generic

    def test_cos_phone_push_writes_an_event(self) -> None:
        import cos_phone_push
        lead = {"kind": "question", "task": "rt-aaaaaaaaaaa1", "name": "Trip Planning", "text": "Pick a hotel?"}
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_NO_TIMER": "", "SWITCHBOARD_TEST_SANDBOX": ""}), \
             mock.patch.object(app_push, "describe", return_value=("🧳 Trip Planning", "Pick a hotel?", False)):
            self.assertEqual(cos_phone_push.app_leg(self.tmp, "question", 0, lead), "added")
        self.assertEqual([e["kind"] for e in app_push.after(0, self.tmp)], ["question"])
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_NO_TIMER": "1"}):
            self.assertEqual(cos_phone_push.app_leg(self.tmp, "question", 0, lead), "skipped")

    def test_remote_check_goes_to_the_app(self) -> None:
        try:
            import ntfy_push
            import remote_access_check
        except ImportError:
            self.skipTest("the optional remote access check is not installed")
        with mock.patch.object(ntfy_push, "send", return_value={"result": "off"}):
            out = remote_access_check.send_both("remote-check", 0, self.tmp)
        self.assertEqual(out["result"], "sent")
        self.assertEqual(app_push.after(0, self.tmp)[0]["title"], "Remote access check failed")


if __name__ == "__main__":
    unittest.main(verbosity=1)

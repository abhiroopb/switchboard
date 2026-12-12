#!/usr/bin/env python3
"""The Switchboard Inbox To-do section.

The Inbox is split three ways: what needs the owner, what has been done, and a to-do list of things to do in the
physical world (for example, booking a bus).

Wrong impls these catch: a to-do switchboard does itself (requires_user false from a worker) showing; a done, duplicate or
snoozed to-do showing; P0 and overdue not first; a due label in UTC instead of the owner's day; a sensitive-tagged
to-do shown as "A private to-do" instead of its real title (the Dec 11 ruling, "Don't have anything private"); an
identifier value in a title reaching the phone; a to-do due after this week, undated or parked in the main view instead
of the one summary card (Dec 11: "To-do 38 ... But there's a lot more"); the summary card counted as a to-do; Done on a to-do
not closing it, closing a stale version, or running twice for one client id; Add taking a grant line, an empty line,
or a control character; apps up to 1.5.5 not getting the to-dos in their Later row. Invented data only.

Run: python3 system/scripts/test_inbox_todo.py
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
os.environ.setdefault("SWITCHBOARD_TEST_SANDBOX", "1")

import test_phone_console as tpc  # noqa: E402

NOW = "2026-12-11T18:00:00Z"   # Fri Dec 11, 10 AM PT


def todo(tid: str, title: str, **extra) -> dict:
    base = {"id": tid, "title": title, "status": "open", "priority": "P2", "source": "worker-report",
            "requires_user": True, "due": None, "workstream": None, "tags": [], "context": ""}
    base.update(extra)
    return base


ITEMS = [
    todo("t-later", "Check in for the Jan 6 flight", due="2027-01-05", priority="P1"),
    todo("t-today", "Book the bus from Lisbon to Porto", due="2026-12-11", priority="P1",
         context="Dec 19 out, Dec 22 back."),
    todo("t-p0", "Restart the backup and pick Continue", due="2026-12-14", priority="P0", source="manual",
         requires_user=False),
    todo("t-over", "Tap Enable notifications", due="2026-12-09", priority="P2"),
    todo("t-week", "Submit the arrival card", due="2026-12-17", priority="P1"),
    todo("t-none", "Photograph the house for insurance", priority="P3", source="manual", requires_user=False),
    todo("t-switchboard", "Run the one-week crash check", source="worker", requires_user=False),     # switchboard does it
    todo("t-done", "Already done", status="done"),
    todo("t-dup", "A duplicate", is_duplicate=True),
    todo("t-snooze", "Snoozed", snooze_until="2026-12-20"),
    todo("t-private", "Move money between the two accounts", tags=["sensitive"], context="the balance is 1234",
         due="2026-12-15"),
    todo("t-wait", "Hear back from the landlord", status="waiting", due="2026-12-12"),
    todo("t-ident", f"Call the bank about {tpc.ACCOUNT}"),
]


class Base(tpc.Routes):
    def setUp(self) -> None:
        super().setUp()
        self.todo_file = Path(self.tmp) / "todo.json"
        self.todo_file.write_text(json.dumps({"items": ITEMS}), encoding="utf-8")
        os.environ["SWITCHBOARD_OWNER_REMINDERS_TODO"] = str(self.todo_file)
        os.environ["INBOX_NOW"] = NOW
        os.environ["SWITCHBOARD_TZ"] = "America/Los_Angeles"
        import inbox_todo
        self.todo = inbox_todo
        inbox_todo._cache.clear()
        with self.srv._lock:            # answer jobs live in memory across tests
            self.srv._jobs.clear()
        # The test list is safe to write: close and add for real against it, not as a dry run.
        self.dry = os.environ.pop("INBOX_DRY_RUN", None)

    def tearDown(self) -> None:
        for name in ("SWITCHBOARD_OWNER_REMINDERS_TODO", "INBOX_NOW", "SWITCHBOARD_TZ"):
            os.environ.pop(name, None)
        if self.dry is not None:
            os.environ["INBOX_DRY_RUN"] = self.dry
        super().tearDown()

    def inbox_json(self) -> dict:
        return json.loads(self.req("GET", "/api/inbox", cookie=self.cookie).body)

    def wait_job(self, job_id: str) -> dict:
        for _ in range(100):
            rows = [a for a in self.inbox_json()["answers"] if a["id"] == job_id]
            if rows and rows[0]["state"] != "sending":
                return rows[0]
            time.sleep(0.05)
        self.fail("the job never finished")


class Listing(Base):
    def main_ids(self) -> list[str]:
        return [i["todo_id"] for i in self.todo.todos() if i["key"] != self.todo.MORE_KEY]

    def more(self) -> dict:
        return next(i for i in self.todo.todos() if i["key"] == self.todo.MORE_KEY)

    def test_only_the_owners_open_todos(self) -> None:
        ids = self.main_ids()
        body = self.more()["body"]
        for gone, title in (("t-switchboard", "crash check"), ("t-done", "Already done"), ("t-dup", "A duplicate"),
                            ("t-snooze", "Snoozed")):
            self.assertNotIn(gone, ids)
            self.assertNotIn(title, body)
        for shown in ("t-p0", "t-today", "t-over"):   # manual ones show even without requires_user
            self.assertIn(shown, ids)
        self.assertIn("Photograph the house for insurance", body)

    def test_p0_and_overdue_first_then_by_day(self) -> None:
        ids = [i for i in self.main_ids() if i not in ("t-private", "t-ident")]
        self.assertEqual(ids, ["t-over", "t-p0", "t-today", "t-week"])
        groups = {i["todo_id"]: i["group"] for i in self.todo.todos()}
        self.assertEqual((groups["t-over"], groups["t-p0"], groups["t-today"], groups["t-week"]),
                         ("now", "now", "today", "week"))
        self.assertEqual(self.todo.todos()[-1]["key"], self.todo.MORE_KEY)

    def test_later_undated_and_waiting_fold_into_one_card(self) -> None:
        more = self.more()
        self.assertNotIn("t-later", self.main_ids())
        self.assertNotIn("t-wait", self.main_ids())     # waiting, even though it is due tomorrow
        self.assertEqual(more["more_count"], 4)          # later, none, ident (no date), wait
        self.assertEqual(more["actions"], [])
        self.assertEqual(more["swipe"], {"dismiss": False, "later": False})
        self.assertIn("Due after Fri Dec 18", more["body"])
        self.assertIn("No due date yet", more["body"])
        self.assertIn("Waiting on someone", more["body"])
        self.assertIn("Hear back from the landlord", more["body"])
        self.assertEqual(self.todo.count(self.todo.todos()), len(self.main_ids()))
        self.assertFalse(self.todo.complete(more, "test")["ok"])

    def test_due_labels_in_the_owners_day(self) -> None:
        # 6 PM UTC Dec 11 is still Dec 11 in PT; at 3 AM UTC Dec 12 it is Dec 11 evening in PT, so "today" holds.
        os.environ["INBOX_NOW"] = "2026-12-12T03:00:00Z"
        self.todo._cache.clear()
        by = {i["todo_id"]: i for i in self.todo.todos()}
        self.assertEqual(by["t-today"]["age"], "P1 · Due today")
        self.assertEqual(by["t-over"]["age"], "P2 · Overdue · Wed Dec 9")
        self.assertIn("Check in for the Jan 6 flight (Due Tue Jan 5, 2027)", self.more()["body"])
        self.assertIn("Photograph the house for insurance (No date)", self.more()["body"])
        self.assertTrue(by["t-over"]["overdue"])

    def test_private_shows_its_real_title_and_identifiers_stay_masked(self) -> None:
        by = {i["todo_id"]: i for i in self.todo.todos()}
        private = by["t-private"]
        self.assertEqual(private["title"], "Move money between the two accounts")
        self.assertIn("the balance is 1234", private["body"])
        self.assertFalse(private["sensitive"])
        self.assertNotIn("private to-do", json.dumps(private).lower())
        self.assertNotIn(tpc.ACCOUNT, json.dumps(self.todo.todos()))

    def test_a_withheld_title_gets_its_real_wording_back(self) -> None:
        from unittest import mock
        import owner_action_capture as oac
        item = todo("t-held", "Book a private item from the Alpha report", due="2026-12-14",
                    source_ref="switchboard://owner-action/rt-0123456789ab/question/q1")
        row = {"workstream": "alpha", "worker_questions": [{"id": "q1", "question": "Which hotel in Porto?"}]}
        with mock.patch.object(oac, "row_for", return_value=row), mock.patch.object(oac, "worker_name",
                                                                                     return_value="Alpha"):
            self.assertEqual(self.todo.real_title(item), "Answer the Alpha worker: Which hotel in Porto?")
            card = self.todo.card(item, datetime(2026, 12, 11).date(), timezone.utc)
        self.assertEqual(card["title"], "Answer the Alpha worker: Which hotel in Porto?")
        # Code review: a title capture withheld for a secret in it stays withheld; only privacy comes back.
        row["worker_questions"][0]["question"] = "Is the router password still Tr0ub4dor 1234567890?"
        with mock.patch.object(oac, "row_for", return_value=row), mock.patch.object(oac, "worker_name",
                                                                                     return_value="Alpha"):
            self.assertEqual(self.todo.real_title(item), "")

    def test_card_shape_the_app_draws(self) -> None:
        item = next(i for i in self.todo.todos() if i["todo_id"] == "t-today")
        self.assertEqual(item["key"], "t:t-today")
        self.assertEqual([a["id"] for a in item["actions"]], ["done"])
        self.assertEqual(item["options"], [])
        self.assertFalse(item["composer"]["enabled"])
        self.assertEqual(item["swipe"], {"dismiss": False, "later": False})
        self.assertIn("Dec 19 out", item["body"])
        self.assertEqual(item["situation"], "Book the bus from Lisbon to Porto")


class Cli(Base):
    def test_add_flags_are_ones_the_installed_cli_takes(self) -> None:
        # Code review: the installed todo_cli.py predated --verified-needed, so every add failed with exit 2.
        flags = [a for a in self.todo.add_args("Buy a SIM", "phone-inbox") if a.startswith("--")]
        self.assertEqual(sorted(set(flags)), sorted(self.todo.ADD_FLAGS))
        import subprocess
        # The copies owner_action_capture.cli_path() would run (it returns None under the test sandbox). Only --help
        # runs, so no list is read or written.
        clis = [c for c in (Path.home() / ".agents" / "skills" / "todo" / "scripts" / "todo_cli.py",
                            SCRIPTS.parent / "skill-overrides" / "todo" / "scripts" / "todo_cli.py") if c.exists()]
        if not clis:
            self.skipTest("no to-do CLI on this machine")
        for cli in clis:
            out = subprocess.run([sys.executable, str(cli), "add", "--help"], capture_output=True, text=True,
                                 timeout=60, encoding="utf-8", errors="replace").stdout
            for flag in self.todo.ADD_FLAGS:
                self.assertIn(flag, out, f"{cli} lacks {flag}")

    def test_a_failed_build_is_not_an_empty_list(self) -> None:
        self.todo_file.write_text("{not json", encoding="utf-8")
        from unittest import mock
        with mock.patch.object(self.todo, "card", side_effect=RuntimeError("x")):
            self.todo._cache.clear()
            self.todo_file.write_text(json.dumps({"items": ITEMS}), encoding="utf-8")
            self.assertEqual(self.todo.todos(), [])
            self.assertTrue(self.todo.last_error())
            self.assertTrue(self.inbox_json()["todos_error"])
        self.todo._cache.clear()
        self.assertTrue(self.todo.todos())
        self.assertFalse(self.todo.last_error())


class Routes(Base):
    def test_inbox_carries_todos_and_the_old_app_row(self) -> None:
        data = self.inbox_json()
        self.assertGreaterEqual(data["protocol"], 10)   # To-do arrived in 10; later protocols keep it
        real = [t for t in data["todos"] if t["key"] != "t:more"]
        self.assertEqual(data["counts"]["todo"], len(real))      # the summary card is not a to-do
        self.assertEqual(data["counts"]["todo_more"], data["todos"][-1]["more_count"])
        self.assertEqual([t["key"] for t in data["later"]], [t["key"] for t in real])
        self.assertIn("Due today", next(t for t in data["later"] if t["key"] == "t:t-today")["situation"])
        self.assertTrue(data["later_line"].startswith(f"{len(real)} to-dos on your list"))

    def test_done_on_the_summary_card_is_refused(self) -> None:
        more = next(t for t in self.inbox_json()["todos"] if t["key"] == "t:more")
        out = self.post("/api/inbox/act", {"key": "t:more", "version": more["version"], "action": "done",
                                           "client_id": "clientMORE1111"})
        self.assertEqual(out.status, 400, out.body)
        self.assertEqual([a for a in self.inbox_json()["answers"] if a["client_id"] == "clientMORE1111"], [])

    def test_done_closes_it_once(self) -> None:
        item = next(t for t in self.inbox_json()["todos"] if t["key"] == "t:t-today")
        self.assertEqual(self.post("/api/inbox/act", {"key": item["key"], "version": "stale", "action": "done"}).status, 409)
        self.assertEqual(self.post("/api/inbox/act", {"key": item["key"], "version": item["version"],
                                                      "action": "do_it"}).status, 400)
        self.assertEqual(self.post("/api/inbox/act", {"key": item["key"], "version": item["version"], "action": "done"},
                                   app=False).status, 403)
        body = {"key": item["key"], "version": item["version"], "action": "done", "client_id": "clientAAAA1111"}
        first = self.post("/api/inbox/act", body)
        self.assertEqual(first.status, 202, first.body)
        job = json.loads(first.body)["id"]
        again = json.loads(self.post("/api/inbox/act", body).body)
        self.assertEqual((again["id"], again.get("again")), (job, True))
        row = self.wait_job(job)
        self.assertEqual(row["state"], "sent")
        saved = json.loads(self.todo_file.read_text(encoding="utf-8"))["items"]
        self.assertEqual(next(i for i in saved if i["id"] == "t-today")["status"], "done")
        self.todo._cache.clear()
        self.assertNotIn("t:t-today", [t["key"] for t in self.inbox_json()["todos"]])

    def test_add(self) -> None:
        for bad in ("", "   ", "Browser: signed-in bank", "x" * 700):
            self.assertEqual(self.post("/api/inbox/todo", {"text": bad}).status, 400, bad[:20])
        self.assertEqual(self.post("/api/inbox/todo", {"text": "Buy a SIM"}, app=False).status, 403)
        ok = self.post("/api/inbox/todo", {"text": "Buy a SIM\x07 at the airport\n", "client_id": "clientBBBB2222"})
        self.assertEqual(ok.status, 202, ok.body)
        row = self.wait_job(json.loads(ok.body)["id"])
        self.assertEqual(row["state"], "sent")
        saved = json.loads(self.todo_file.read_text(encoding="utf-8"))["items"]
        added = next(i for i in saved if i["title"] == "Buy a SIM at the airport")
        self.assertEqual((added["source"], added["requires_user"]), ("switchboard", True))
        self.todo._cache.clear()
        self.assertIn("Buy a SIM at the airport", [t["title"] for t in self.inbox_json()["todos"]])


def load_tests(loader: unittest.TestLoader, tests, pattern) -> unittest.TestSuite:   # noqa: ARG001
    """Only this file's tests: the base class's own route tests run in test_phone_console.py."""
    suite = unittest.TestSuite()
    for cls in (Listing, Cli, Routes):
        for name in loader.getTestCaseNames(cls):
            if name.startswith("test_") and name in cls.__dict__:
                suite.addTest(cls(name))
    return suite


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Pins Switchboard's Needs you to the CoS list, one test per source.

Older items already dealt with must leave "needs you", and worker tasks never mix with CoS tasks. Needs you holds
only live asks waiting on the owner: the newest open question on a running or blocked task, CoS rulings and go asks still
open, and reminders that went out. Worker progress and callbacks go to Done for you; anything answered in CoS chat,
by a steer, or settled by a later task drops out.

Wrong impls these catch: a follow-up step, a question that went with its default, a merely due to-do or a CoS chat
ask counted in Needs you; the phone's Needs you differing from the CoS list; a ruling still shown after a steer, a
continuation or a later finished task; a follow-up still open after its to-do was ticked off; a Later push for a
card that settled while it was put off. Invented data only.

Run: python3 system/scripts/test_inbox_needs_you.py
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
os.environ.setdefault("SWITCHBOARD_TEST_SANDBOX", "1")

from test_inbox import Env  # noqa: E402


def report(task_id: str, at: str) -> dict:
    return {"id": f"task:{task_id}", "kind": "report", "task_id": task_id, "status": "done", "updated_at": at,
            "title": "Finished", "summary": "The work is done."}


class Base(Env):
    def setUp(self) -> None:
        super().setUp()
        feed = Path(self.tmp) / "feed.json"
        data = json.loads(feed.read_text(encoding="utf-8"))
        data["for_review"] = [report("rt-aaaaaaaaaaa5", "2026-12-09T01:00:00Z")]
        feed.write_text(json.dumps(data), encoding="utf-8")
        self.todo_file = Path(self.tmp) / "todo.json"
        self.write_todos([])
        os.environ["SWITCHBOARD_OWNER_REMINDERS_TODO"] = str(self.todo_file)

    def write_todos(self, items: list[dict]) -> None:
        self.todo_file.write_text(json.dumps({"items": items}), encoding="utf-8")

    def keys(self) -> list[str]:
        return [i["key"] for i in self.inbox.needs_you(self.inbox.collect())]

    def kinds(self) -> list[tuple[str, str]]:
        return [(i["kind"], str(i.get("task_id"))) for i in self.inbox.needs_you(self.inbox.collect())]


class Sources(Base):
    def test_questions_rulings_and_failures_only(self) -> None:
        kinds = self.kinds()
        self.assertIn(("question", "rt-aaaaaaaaaaa1"), kinds)     # running task
        self.assertIn(("question", "rt-aaaaaaaaaaa2"), kinds)     # blocked task
        self.assertIn(("ruling", "rt-aaaaaaaaaaa3"), kinds)
        self.assertIn(("failed", "rt-aaaaaaaaaaa4"), kinds)
        self.assertNotIn("followup", [k for k, _ in kinds])      # the owner's step is a worker callback

    def test_same_as_the_cos_list(self) -> None:
        data = self.inbox.collect()
        self.assertEqual([i["key"] for i in self.inbox.needs_you(data)],
                         [i["key"] for i in self.inbox.listed(data, with_steps=False)])

    def test_followup_task_reports_in_done_for_you(self) -> None:
        done = [d["task_id"] for d in self.inbox.collect()["done"]]
        self.assertIn("rt-aaaaaaaaaaa5", done)

    def test_followup_closes_when_its_todos_are_done(self) -> None:
        ref = "switchboard://owner-action/rt-aaaaaaaaaaa5/followup/abc123"
        self.write_todos([{"id": "t1", "status": "open", "source_ref": ref, "title": "Try the recipe"}])
        self.assertIn("rt-aaaaaaaaaaa5", [str(i.get("task_id")) for i in self.inbox.collect()["items"]])
        self.write_todos([{"id": "t1", "status": "done", "source_ref": ref, "title": "Try the recipe"},
                          {"id": "t2", "status": "open", "source_ref": "switchboard://owner-action/rt-aaaaaaaaaaa5/question/q1"}])
        data = self.inbox.collect()
        self.assertNotIn("rt-aaaaaaaaaaa5", [str(i.get("task_id")) for i in data["items"]])
        self.assertEqual(data["folded"]["closed"], 1)
        swept = self.inbox.sweep(apply=False)
        self.assertEqual([f["reason"] for f in swept["followups"]], ["its to-do is done"])

    def test_followup_open_while_one_todo_is_open(self) -> None:
        refs = ["switchboard://owner-action/rt-aaaaaaaaaaa5/followup/a", "switchboard://owner-action/rt-aaaaaaaaaaa5/followup/b"]
        self.write_todos([{"id": "t1", "status": "done", "source_ref": refs[0]},
                          {"id": "t2", "status": "open", "source_ref": refs[1]}])
        self.assertIn("rt-aaaaaaaaaaa5", [str(i.get("task_id")) for i in self.inbox.collect()["items"]])


class Rulings(Base):
    def ruling_open(self) -> bool:
        return ("ruling", "rt-aaaaaaaaaaa3") in self.kinds()

    def test_open_until_settled(self) -> None:
        self.assertTrue(self.ruling_open())

    def test_closed_by_a_steer_from_cos(self) -> None:
        self.set_ledger(lambda d: [r.update(pending_steers=[{"queued_at": "2026-12-09T02:10:00Z", "text": "Go with (a)"}])
                                   for r in d["tasks"] if r["id"] == "rt-aaaaaaaaaaa3"])
        self.assertFalse(self.ruling_open())

    def test_steer_before_the_ruling_answers_nothing(self) -> None:
        self.set_ledger(lambda d: [r.update(pending_steers=[{"queued_at": "2026-12-09T02:00:00Z", "text": "earlier"}])
                                   for r in d["tasks"] if r["id"] == "rt-aaaaaaaaaaa3"])
        self.assertTrue(self.ruling_open())

    def test_closed_by_a_ruling_cos_recorded(self) -> None:
        self.set_ledger(lambda d: [r.update(decisions=[{"by": "cos", "at": "2026-12-09T02:12:00Z", "text": "(b)"}])
                                   for r in d["tasks"] if r["id"] == "rt-aaaaaaaaaaa3"])
        self.assertFalse(self.ruling_open())

    def test_closed_by_a_continuation(self) -> None:
        self.set_ledger(lambda d: d["tasks"].append({"id": "rt-aaaaaaaaaab1", "status": "active", "workstream": "phone-alerts",
                                                     "continuation_of": "rt-aaaaaaaaaaa3",
                                                     "created_at": "2026-12-09T02:15:00Z"}))
        self.assertFalse(self.ruling_open())

    def test_closed_by_a_later_finished_task(self) -> None:
        # only when the later report says this task's step was done.
        self.set_ledger(lambda d: d["tasks"].append({"id": "rt-aaaaaaaaaab2", "status": "done", "workstream": "phone-alerts",
                                                     "created_at": "2026-12-09T02:20:00Z",
                                                     "updated_at": "2026-12-09T02:40:00Z",
                                                     "summary": "Other phone alert work is finished."}))
        self.assertIn(("ruling", "rt-aaaaaaaaaaa3"), self.kinds())
        self.set_ledger(lambda d: [r.update(summary="The rt-aaaaaaaaaaa3 change is applied.") for r in d["tasks"]
                                   if r["id"] == "rt-aaaaaaaaaab2"])
        data = self.inbox.collect()
        self.assertNotIn(("ruling", "rt-aaaaaaaaaaa3"), [(i["kind"], i["task_id"]) for i in self.inbox.needs_you(data)])
        # Folded only: the later task may be about something else, so the sweep never closes it in CoS Review.
        swept = self.inbox.sweep(apply=False)
        self.assertNotIn("task:rt-aaaaaaaaaaa3", [f["item_id"] for f in swept["followups"]])

    def test_blocked_task_keeps_its_ruling_when_another_task_finishes(self) -> None:
        """Code review: an unrelated later task on the workstream never closes a still-blocked task's ruling."""
        self.set_ledger(lambda d: ([r.update(status="blocked") for r in d["tasks"] if r["id"] == "rt-aaaaaaaaaaa3"],
                                   d["tasks"].append({"id": "rt-aaaaaaaaaab2", "status": "done", "workstream": "phone-alerts",
                                                      "created_at": "2026-12-09T02:20:00Z"})))
        self.assertTrue(self.ruling_open())

    def test_sweep_writes_back_a_steered_ruling(self) -> None:
        self.set_ledger(lambda d: [r.update(pending_steers=[{"queued_at": "2026-12-09T02:10:00Z", "text": "Go with (a)"}])
                                   for r in d["tasks"] if r["id"] == "rt-aaaaaaaaaaa3"])
        swept = self.inbox.sweep(apply=False)
        self.assertIn("task:rt-aaaaaaaaaaa3", [f["item_id"] for f in swept["followups"]])

    def test_failed_report_closed_by_a_later_finished_task(self) -> None:
        self.set_ledger(lambda d: d["tasks"].append({"id": "rt-aaaaaaaaaab3", "status": "done", "workstream": "photo-backup",
                                                     "created_at": "2026-12-09T02:30:00Z"}))
        self.assertIn(("failed", "rt-aaaaaaaaaaa4"), self.kinds())   # finishing later is no answer
        self.set_ledger(lambda d: [r.update(summary="Retried rt-aaaaaaaaaaa4 and it is done now.") for r in d["tasks"]
                                   if r["id"] == "rt-aaaaaaaaaab3"])
        self.assertNotIn(("failed", "rt-aaaaaaaaaaa4"), self.kinds())


class PhoneOnly(Base):
    """Sources the phone used to add to Needs you."""

    def extra(self) -> dict:
        cos = {"key": "c:1", "kind": "cos_ask", "group": "cos", "task_id": None, "workstream": "", "options": [],
               "at": "2026-12-09T02:40:00Z", "version": "c1", "summary": "CoS asks: Which?", "workstream_name": "CoS"}
        due = {"key": "r:t9:due", "kind": "reminder", "group": "todo", "task_id": None, "todo_id": "t9", "workstream": "",
               "options": [], "at": "2026-12-09T08:00:00Z", "version": "r1", "summary": "To-do: Water the plants",
               "workstream_name": "To-do"}
        went = {"key": "g:rt-aaaaaaaaaaa1:q0", "kind": "question", "group": "defaulted", "task_id": "rt-aaaaaaaaaaa1",
                "workstream": "trip-planning", "options": [], "at": "2026-12-09T02:20:00Z", "version": "g1",
                "summary": "Trip Planning asks: Which train?", "workstream_name": "Trip Planning"}
        return {"cos": cos, "due": due, "went": went}

    def patched(self):
        import inbox_more
        x = self.extra()
        return (mock.patch.object(inbox_more, "cos_asks", lambda *a, **k: [x["cos"]]),
                mock.patch.object(inbox_more, "due_todos", lambda *a, **k: ([x["due"]], 0)),
                mock.patch.object(inbox_more, "defaulted", lambda *a, **k: [x["went"]]))

    def test_cos_chat_asks_due_todos_and_defaults_stay_out(self) -> None:
        a, b, c = self.patched()
        with a, b, c:
            keys = self.keys()
        for key in ("c:1", "r:t9:due", "g:rt-aaaaaaaaaaa1:q0"):
            self.assertNotIn(key, keys)

    def test_reminder_that_went_out_is_in(self) -> None:
        card = {"key": "r:t1:abc", "kind": "reminder", "task_id": None, "todo_id": "t1", "workstream": "",
                "workstream_name": "Reminder", "summary": "Reminder: Call the vet", "context": "Due 3 PM",
                "at": "2026-12-09T02:30:00Z", "age": "", "state": "to-do open", "tab": "", "continues": False,
                "version": "v1", "note": "", "options": [{"letter": "a", "label": "Done", "sentence": "Marks it done.",
                                                          "reply": "done", "record_only": False, "default": False,
                                                          "lean": False}]}
        with mock.patch.object(self.inbox, "reminder_cards", lambda at: [dict(card, options=[dict(card["options"][0])])]):
            self.assertEqual(self.keys()[0], "r:t1:abc")

    def test_phone_view(self) -> None:
        import inbox_server
        a, b, c = self.patched()
        with a, b, c, mock.patch.object(inbox_server.phone_console, "names_private", lambda text, base=None: False), \
                mock.patch.object(inbox_server.phone_console, "redact", lambda text, base=None: text):
            inbox_server._collect_cache.clear()
            data = self.inbox.collect()
            view = inbox_server.inbox_view()
        self.assertEqual([i["key"] for i in view["asks"]], [i["key"] for i in self.inbox.needs_you(data)])
        self.assertEqual(view["steps"], [])
        self.assertEqual(view["later"], [])
        self.assertEqual(view["counts"]["needs_you"], len(view["asks"]))
        done = [d["key"] for d in view["done"]]
        self.assertIn("g:rt-aaaaaaaaaaa1:q0", done)             # worker progress: done for you, still changeable
        self.assertIn("d:task:rt-aaaaaaaaaaa5", done)           # the follow-up task's report
        self.assertEqual(view["counts"]["done_for_you"], len(done))
        # No "Not in this list" line on the phone (the key stays, empty,
        # because every app prints it when it is not blank). The counts still exist for the CLI.
        self.assertEqual(view["folded"], "")
        folded = inbox_server.phone_folded(data, data["items"])
        for words in ("1 follow-up step on your to-do list", "1 to-do due today or yesterday", "1 CoS chat ask"):
            self.assertIn(words, folded)
        with mock.patch.object(inbox_server, "inbox_view", lambda: view), \
                mock.patch.object(inbox_server, "_generic", lambda item: False):
            self.assertEqual(inbox_server.waiting_summary()["count"], len(view["asks"]))


class LaterPush(Base):
    def test_no_push_for_a_card_that_settled(self) -> None:
        import owner_reminders
        pushed, marked = [], []
        due = [("c:gone", {"label": "CoS", "line": "Which?", "until": "2026-12-09T02:00:00Z"}),
               ("q:rt-aaaaaaaaaaa1:q1", {"label": "Trip Planning", "line": "Which?", "until": "2026-12-09T02:00:00Z"}),
               ("d:task:rt-aaaaaaaaaaa5", {"label": "Recipe App", "line": "", "until": "2026-12-09T02:00:00Z"}),
               ("r:t1:abc", {"label": "Reminder", "line": "", "until": "2026-12-09T02:00:00Z"})]
        fake_push = mock.MagicMock()
        fake_push.add_reminder = lambda title, text: pushed.append(title) or {"result": "added"}
        with mock.patch.object(self.inbox, "later_due", lambda at=None: due), \
                mock.patch.object(self.inbox, "mark_later_pushed", lambda key, until: marked.append(key)), \
                mock.patch.object(owner_reminders, "in_quiet", lambda now, current: False), \
                mock.patch.dict(sys.modules, {"app_push": fake_push}):
            sent = owner_reminders.inbox_laters(self.inbox.now(), None)
        self.assertEqual(sent, 2)                                   # the question and the Done for you report
        self.assertEqual(pushed, ["Trip Planning: Which?", "Recipe App needs you"])
        # The settled CoS ask is dropped; the reminder is kept for the next tick, since no reminder cards built.
        self.assertEqual(sorted(marked), ["c:gone", "d:task:rt-aaaaaaaaaaa5", "q:rt-aaaaaaaaaaa1:q1"])


if __name__ == "__main__":
    unittest.main()

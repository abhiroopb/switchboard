#!/usr/bin/env python3
"""Pins the phone inbox: inbox.py's live list and codes, and inbox_server.py's checks.

Wrong impls these catch: questions on finished tasks, old items, drafts or stuck tasks listed as live asks; a summary
that carries task ids or paths; an option without its exact reply; a code that sends after its ask was answered or
changed; and on the page: a request without the Tailscale header, from another Host, from another origin, or
without the paired cookie getting through; a cookie paired to one login working for another; a confirm token that
can be replayed; a content policy that allows script.

Run: python3 system/scripts/test_inbox.py
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
FIX = SCRIPTS / "fixtures"
HOSTNAME = "laptop.tail-test.ts.net"


def link(inbox, key: str, letter: str) -> str:
    from urllib.parse import quote
    item = inbox.find_live(key)
    return f"/confirm?k={quote(key, safe='')}&v={item['version']}&o={letter}"


def token_of(text: str) -> str:
    return text.split('name="token" value="', 1)[1].split('"', 1)[0]


class Env(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.saved = dict(os.environ)
        shutil.copy(FIX / "inbox-demo-ledger.json", Path(self.tmp) / "ledger.json")
        shutil.copy(FIX / "inbox-demo-feed.json", Path(self.tmp) / "feed.json")
        os.environ.update(RUNNING_TASKS_FILE=str(Path(self.tmp) / "ledger.json"),
                          INBOX_FEED_FILE=str(Path(self.tmp) / "feed.json"), INBOX_NOW="2026-12-09T02:45:00Z",
                          INBOX_STATE_DIR=str(Path(self.tmp) / "state"), INBOX_PRIVATE_DIR=str(Path(self.tmp) / "private"),
                          INBOX_DRY_RUN="1", INBOX_HOST=HOSTNAME, SWITCHBOARD_TEST_SANDBOX="1",
                          COS_REVIEW_ACTIONS_FILE=str(Path(self.tmp) / "actions.json"), INBOX_NO_FEED_REBUILD="1")
        sys.path.insert(0, str(SCRIPTS))
        import inbox
        self.inbox = inbox
        self.real_log = inbox.log
        inbox.log = lambda line: None   # dry-run delivery still logs; keep it out of the real log

    def tearDown(self) -> None:
        self.inbox.log = self.real_log
        os.environ.clear()
        os.environ.update(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_ledger(self, mutate) -> None:
        path = Path(self.tmp) / "ledger.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        mutate(data)
        path.write_text(json.dumps(data), encoding="utf-8")


class Collect(Env):
    def test_live_only(self) -> None:
        data = self.inbox.collect()
        kinds = [(i["kind"], i["task_id"]) for i in data["items"]]
        self.assertEqual(kinds[:2], [("question", "rt-aaaaaaaaaaa1"), ("question", "rt-aaaaaaaaaaa2")])
        self.assertIn(("ruling", "rt-aaaaaaaaaaa3"), kinds)
        self.assertIn(("followup", "rt-aaaaaaaaaaa5"), kinds)
        ids = [t for _, t in kinds]
        self.assertNotIn("rt-aaaaaaaaaaa9", ids)   # finished task's question
        self.assertNotIn("rt-aaaaaaaaaaa7", ids)   # older than 3 days
        self.assertNotIn("rt-aaaaaaaaaaa6", ids)   # stuck in the queue
        self.assertEqual(data["folded"], {"finished_questions": 1, "older": 1, "drafts": 0, "stalled": 1, "closed": 0})

    def test_summary_plain_and_options_shaped(self) -> None:
        for item in self.inbox.collect()["items"]:
            for bad in ("rt-", " q1", " q2", "/", "\\"):
                self.assertNotIn(bad, item["summary"])
            self.assertTrue(item["summary"].startswith(item["workstream_name"]))
            for opt in item["options"]:
                self.assertTrue(opt["label"] and opt["sentence"].endswith((".", "?", "!")) and opt["reply"])
        ruling = next(i for i in self.inbox.collect()["items"] if i["kind"] == "ruling")
        self.assertEqual([o["lean"] for o in ruling["options"]], [True, False, False])
        self.assertEqual(ruling["options"][0]["label"], "Private paid alert channel")
        self.assertTrue(ruling["options"][0]["reply"].startswith("Go with (a): "))
        question = next(i for i in self.inbox.collect()["items"] if i["task_id"] == "rt-aaaaaaaaaaa2")
        self.assertTrue(question["summary"].endswith("When should it run?"))

    def test_plain_strips_ids_paths_code(self) -> None:
        text = self.inbox.plain("Run `foo --bar` in workstreams/x/scripts/a.ps1 (rt-0123456789ab, q3) then claude --resume abc")
        self.assertNotIn("rt-", text)
        self.assertNotIn("`", text)
        self.assertNotIn("workstreams/", text)
        self.assertNotIn("resume", text)

    def test_list_text(self) -> None:
        text = self.inbox.render_list(self.inbox.collect(), "now")
        self.assertIn("**1a · Alfama guesthouse** (default)", text)
        self.assertIn("Sends “Answer to your question q1: (a) Alfama guesthouse”, goes to the running worker", text)
        self.assertIn("records it, starts nothing", text)   # drop on a blocked task
        self.assertIn("1 follow-up step on your to-do list", text)
        self.assertNotIn("Recipe App", text)


class Safety(Env):
    def test_feed_item_needs_its_ledger_row(self) -> None:
        self.set_ledger(lambda d: [r.update(workstream="someone-else") for r in d["tasks"] if r["id"] == "rt-aaaaaaaaaaa3"])
        ids = [i["task_id"] for i in self.inbox.collect()["items"]]
        self.assertNotIn("rt-aaaaaaaaaaa3", ids)   # the feed says Phone Alerts, the task is elsewhere
        self.set_ledger(lambda d: d.update(tasks=[r for r in d["tasks"] if r["id"] != "rt-aaaaaaaaaaa4"]))
        self.assertNotIn("rt-aaaaaaaaaaa4", [i["task_id"] for i in self.inbox.collect()["items"]])

    def test_one_send_at_a_time(self) -> None:
        item = self.inbox.find_live("q:rt-aaaaaaaaaaa1:q1")
        held = self.inbox.claim(item["key"])
        self.assertIsNotNone(held)
        out = self.inbox.deliver(item, "Answer to your question: (a) x", record_only=False, via="phone-inbox")
        self.assertEqual(out["state"], "busy")
        held.unlink()
        self.assertTrue(self.inbox.deliver(item, "x", record_only=False, via="phone-inbox")["ok"])
        self.assertEqual(self.inbox.deliver(item, "x", record_only=False, via="cos-list")["state"], "answered")

    def test_log_keeps_no_answer_text(self) -> None:
        lines = []
        self.inbox.log = lines.append
        item = self.inbox.find_live("q:rt-aaaaaaaaaaa1:q1")
        self.inbox.deliver(item, "my private words about the hotel", record_only=False, via="phone-inbox")
        self.assertTrue(lines)
        self.assertFalse(any("private words" in line for line in lines))


class CodeCard(Env):
    """ask-cos.sh --code: the code goes to the one-time hand-off, never into the steer or a record. The hand-off
    (signin_code.py) is optional; an install without it refuses a typed code. The code here is invented."""

    def setUp(self) -> None:
        super().setUp()
        os.environ.update(SWITCHBOARD_SIGNIN_CODE_DIR=str(Path(self.tmp) / "codes"),
                          SWITCHBOARD_SIGNIN_CODE_LOG=str(Path(self.tmp) / "codes.jsonl"))
        import inbox_server
        try:
            import signin_code
        except ImportError:
            signin_code = None
        self.srv, self.codes = inbox_server, signin_code

    def need_hand_off(self) -> None:
        if self.codes is None:
            self.skipTest("signin_code.py is not part of this install")

    def test_without_the_hand_off_a_code_is_refused_and_kept_nowhere(self) -> None:
        with mock.patch.dict(sys.modules, {"signin_code": None}):
            status, out = self.srv.code_answer(self.code_question(), "482913", False, "")
        self.assertEqual((status, out["state"]), (400, "refused"))
        self.assertNotIn("482913", json.dumps(out))
        self.assertFalse((Path(self.tmp) / "codes").exists())

    def code_question(self, expires: str = "2026-12-09T02:50:00Z", status: str = "active") -> dict:
        def mutate(data):
            row = data["tasks"][0]
            row["status"] = status
            row["worker_questions"][0].update(code={"site": "example.com", "expires_at": expires},
                                              summary="Code needed for example.com")
        self.set_ledger(mutate)
        return next(i for i in self.inbox.collect()["items"] if i.get("code"))

    def test_item_carries_the_site_expiry_and_a_code_composer(self) -> None:
        item = self.code_question()
        self.assertEqual(item["code"], {"site": "example.com", "expires_at": "2026-12-09T02:50:00Z", "open": True})
        self.assertEqual(item["composer"]["mode"], "code")
        self.assertEqual(self.srv.api_item(item)["code"]["site"], "example.com")

    def test_code_goes_to_the_hand_off_and_the_steer_only_says_ready(self) -> None:
        self.need_hand_off()
        item = self.code_question()
        started: list[dict] = []
        real = self.srv.start_answer
        self.srv.start_answer = lambda it, **kw: started.append(kw) or {"state": "accepted", "id": "j1"}
        try:
            status, out = self.srv.code_answer(item, "482 913", False, "")
        finally:
            self.srv.start_answer = real
        self.assertEqual((status, out["state"]), (202, "accepted"))
        [kw] = started
        self.assertNotIn("482", json.dumps(kw))
        self.assertIn("signin_code.py take --task-id rt-aaaaaaaaaaa1 --qid q1", kw["reply"])
        self.assertNotIn("482", (Path(self.tmp) / "codes.jsonl").read_text(encoding="utf-8"))
        taken = self.codes.take("rt-aaaaaaaaaaa1", "q1")
        self.assertEqual((taken["ok"], taken["code"], taken["site"]), (True, "482913", "example.com"))
        self.assertFalse(self.codes.take("rt-aaaaaaaaaaa1", "q1")["ok"])   # read once

    def test_closed_window_stopped_worker_and_images_send_nothing(self) -> None:
        self.need_hand_off()
        self.assertEqual(self.srv.code_answer(self.code_question(expires="2026-12-09T02:40:00Z"), "482913", False, "")[0], 409)
        self.assertEqual(self.srv.code_answer(self.code_question(), "482913", True, "")[0], 400)
        self.assertEqual(self.srv.code_answer(self.code_question(), "not a code!", False, "")[0], 400)
        self.assertFalse((Path(self.tmp) / "codes").exists() and any((Path(self.tmp) / "codes").iterdir()))


class Answer(Env):
    def run_cli(self, *argv: str) -> tuple[int, str]:
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.inbox.main(list(argv))
        return rc, buf.getvalue()

    def test_codes_send_once(self) -> None:
        self.run_cli("list")
        rc, out = self.run_cli("answer", "1b", "3a")
        self.assertEqual(rc, 0, out)
        self.assertTrue(json.loads(out)["ok"])
        rc, out = self.run_cli("answer", "1b")
        self.assertEqual(rc, 1)
        self.assertIn("already answered", out)

    def test_changed_ask_refused(self) -> None:
        self.run_cli("list")
        self.set_ledger(lambda d: d["tasks"][0]["worker_questions"][0].update(asked_at="2026-12-09T02:44:00Z"))
        rc, out = self.run_cli("answer", "1a")
        self.assertEqual(rc, 1)
        self.assertIn("changed since the list", out)

    def test_answered_elsewhere_refused(self) -> None:
        self.run_cli("list")
        self.set_ledger(lambda d: d["tasks"][0]["worker_questions"][0].update(answered=True))
        rc, out = self.run_cli("answer", "1a")
        self.assertIn("already answered", out)

    def test_bad_codes(self) -> None:
        self.run_cli("list")
        self.assertEqual(self.run_cli("answer", "yes please")[0], 2)
        rc, out = self.run_cli("answer", "1d")
        self.assertIn("no option d", out)
        os.environ["INBOX_NOW"] = "2026-12-11T02:45:00Z"
        rc, out = self.run_cli("answer", "1a")
        self.assertIn("no recent list", out)


class Closure(Env):
    """. Wrong impls
    these catch: a question answered by a steer on a continuation, a record-only ruling, or an answer to a later
    question still listed; a finished task's question kept after a later task on its workstream ran; a worker's own
    annotate or an auto-answered browser question counted as the owner's answer; a follow-up a later task covered,
    or that aged out after its workstream moved on, still listed; a fresh follow-up closed only by age; dismissing
    without the confirm step; a dismiss that sends a steer; a sweep that is not idempotent."""

    ASKED = "2026-12-09T01:39:00Z"

    def q2_live(self) -> bool:
        return any(i["key"] == "q:rt-aaaaaaaaaaa2:q2" for i in self.inbox.collect()["items"])

    def add_row(self, **row) -> None:
        self.set_ledger(lambda d: d["tasks"].append(row))

    def row(self, task_id: str) -> dict:
        data = json.loads((Path(self.tmp) / "ledger.json").read_text(encoding="utf-8"))
        return next(r for r in data["tasks"] if r["id"] == task_id)

    def run_cli(self, *argv: str) -> tuple[int, dict]:
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.inbox.main(list(argv))
        return rc, json.loads(buf.getvalue())

    def test_continuation_after_the_question_answers_it(self) -> None:
        self.assertTrue(self.q2_live())
        self.add_row(id="rt-bbbbbbbbbbb1", status="done", workstream="home-network", continuation_of="rt-aaaaaaaaaaa2",
                     created_at="2026-12-09T01:30:00Z")   # started before the question: answers nothing
        self.assertTrue(self.q2_live())
        self.add_row(id="rt-bbbbbbbbbbb2", status="active", workstream="home-network", continuation_of="rt-bbbbbbbbbbb1",
                     created_at="2026-12-09T02:00:00Z")   # anywhere in the chain, after the question
        self.assertFalse(self.q2_live())
        self.assertEqual(self.inbox.collect()["folded"]["closed"], 1)

    def test_supplemental_row_answers_nothing(self) -> None:
        self.add_row(id="rt-bbbbbbbbbbb3", status="active", workstream="home-network", continuation_of="rt-aaaaaaaaaaa2",
                     supplemental=True, created_at="2026-12-09T02:00:00Z")
        self.assertTrue(self.q2_live())

    def test_record_only_ruling_and_steers(self) -> None:
        self.set_ledger(lambda d: d["tasks"][1].update(decisions=[{"at": "2026-12-09T02:00:00Z", "by": "rt-ffffffffffff",
                                                                   "text": "worker note"}]))
        self.assertTrue(self.q2_live())   # a worker's own annotate is not the owner's answer
        self.set_ledger(lambda d: d["tasks"][1].update(decisions=[{"at": "2026-12-09T02:00:00Z",
                                                                   "by": "the owner via cos steer", "text": "Closed by CoS"}]))
        self.assertFalse(self.q2_live())
        self.set_ledger(lambda d: d["tasks"][1].update(decisions=[], pending_steers=[{"queued_at": "2026-12-09T01:00:00Z"}]))
        self.assertTrue(self.q2_live())   # a steer from before the question
        self.set_ledger(lambda d: d["tasks"][1].update(pending_steers=[{"queued_at": "2026-12-09T01:50:00Z"}]))
        self.assertFalse(self.q2_live())

    def test_a_later_answered_question_closes_an_older_one(self) -> None:
        later = {"id": "q3", "asked_at": "2026-12-09T01:45:00Z", "question": "x?", "options": [], "answered": True,
                 "answered_at": "2026-12-09T01:50:00Z", "auto_answer": "browser rule"}
        self.set_ledger(lambda d: d["tasks"][1]["worker_questions"].append(dict(later)))
        self.assertTrue(self.q2_live())   # an auto-answered browser question is not the owner's answer
        later.pop("auto_answer")
        self.set_ledger(lambda d: d["tasks"][1].update(worker_questions=[d["tasks"][1]["worker_questions"][0], later]))
        self.assertFalse(self.q2_live())

    def test_finished_task_superseded_by_a_later_one(self) -> None:
        # a later done task on the workstream settles the question only when its report says this
        # task's step was done. Merely finishing later on a busy workstream settles nothing.
        self.add_row(id="rt-bbbbbbbbbbb4", status="done", workstream="old-task", created_at="2026-12-02T00:00:00Z",
                     summary="Unrelated work on the same workstream is finished.")
        data = self.inbox.collect()
        self.assertEqual((data["folded"]["finished_questions"], data["folded"]["closed"]), (1, 0))
        self.set_ledger(lambda d: [r.update(summary="The rt-aaaaaaaaaaa9 step is done.") for r in d["tasks"]
                                   if r["id"] == "rt-bbbbbbbbbbb4"])
        data = self.inbox.collect()
        self.assertEqual((data["folded"]["finished_questions"], data["folded"]["closed"]), (0, 1))
        # a blocked row is not finished: another task on its workstream does not answer its question
        self.add_row(id="rt-bbbbbbbbbbb5", status="done", workstream="home-network", created_at="2026-12-09T02:00:00Z")
        self.assertTrue(self.q2_live())

    def test_question_on_a_task_that_finished_after_it_is_settled(self) -> None:
        # a worker goes on with its default; once its task finished done or was cancelled, the
        # question waits on nobody. Wrong impls: still counted as open; a failed task's question settled too; a
        # task that ended before the question (or at the same moment) settles it.
        led = lambda: self.inbox.collect()["folded"]
        self.assertEqual((led()["finished_questions"], led()["closed"]), (1, 0))   # ended when it asked
        for status, closed in (("done", 1), ("cancelled", 1), ("failed", 0)):
            self.set_ledger(lambda d: [r.update(status=status, finished_at="2026-12-01T02:00:00Z")
                                       for r in d["tasks"] if r["id"] == "rt-aaaaaaaaaaa9"])
            self.assertEqual(led()["closed"], closed, status)
        rc, out = self.run_cli("sweep")
        self.assertEqual(out["questions"], [])   # failed: nothing to sweep

    def followup_live(self) -> bool:
        return any(i["key"] == "f:task:rt-aaaaaaaaaaa5:1" for i in self.inbox.collect()["items"])

    def test_followup_covered_by_a_later_task(self) -> None:
        self.assertTrue(self.followup_live())
        self.add_row(id="rt-bbbbbbbbbbb6", status="done", workstream="recipe-app", created_at="2026-12-09T01:30:00Z",
                     prompt="Workstream: recipe-app\nUnrelated: rename the app icon.", summary="Icon renamed.")
        self.assertTrue(self.followup_live())
        # a prompt that names the task only for context proves nothing
        self.set_ledger(lambda d: d["tasks"][-1].update(prompt="Workstream: recipe-app\nContext: rt-aaaaaaaaaaa5 set it up."))
        self.assertTrue(self.followup_live())
        self.set_ledger(lambda d: d["tasks"][-1].update(summary="The step rt-aaaaaaaaaaa5 raised is done."))
        self.assertFalse(self.followup_live())

    def test_followup_closes_on_its_own_continuation_not_a_siblings(self) -> None:
        self.set_ledger(lambda d: [r.update(continuation_of="rt-root00000000") for r in d["tasks"] if r["id"] == "rt-aaaaaaaaaaa5"])
        self.add_row(id="rt-bbbbbbbbbbb9", status="done", workstream="recipe-app", continuation_of="rt-root00000000",
                     created_at="2026-12-09T01:30:00Z", summary="Photo picks.")
        self.assertTrue(self.followup_live())   # a sibling in the chain carries other work
        self.add_row(id="rt-bbbbbbbbbbc1", status="active", workstream="recipe-app", continuation_of="rt-aaaaaaaaaaa5",
                     created_at="2026-12-09T01:30:00Z")
        self.assertFalse(self.followup_live())

    def test_followup_needs_a_report_that_says_done(self) -> None:
        # code review: shared topic words, or a sentence that names the task but says it is still open, prove nothing
        feed = json.loads((Path(self.tmp) / "feed.json").read_text(encoding="utf-8"))
        follow = next(i for i in feed["needs_you"] if i["kind"] == "followup")
        follow["summary"] = "The owner uploads the lasagna photos to the shared recipe album."
        (Path(self.tmp) / "feed.json").write_text(json.dumps(feed), encoding="utf-8")
        self.add_row(id="rt-bbbbbbbbbbb7", status="done", workstream="recipe-app", created_at="2026-12-09T01:30:00Z",
                     summary="Album shared. The owner still uploads the lasagna photos to the shared recipe album.")
        self.assertTrue(self.followup_live())
        self.set_ledger(lambda d: d["tasks"][-1].update(
            summary="Album shared. The rt-aaaaaaaaaaa5 follow-up is still open: the owner still needs to upload."))
        self.assertTrue(self.followup_live())
        self.set_ledger(lambda d: d["tasks"][-1].update(summary="Album shared. The upload from rt-aaaaaaaaaaa5 is done."))
        self.assertFalse(self.followup_live())

    def test_sibling_continuation_answers_nothing(self) -> None:
        # code review: a question on continuation C1 stayed live when another continuation of the same parent began
        self.set_ledger(lambda d: [r.update(continuation_of="rt-root00000000") for r in d["tasks"] if r["id"] == "rt-aaaaaaaaaaa2"])
        self.add_row(id="rt-root00000000", status="done", workstream="home-network", created_at="2026-12-08T00:00:00Z")
        self.add_row(id="rt-bbbbbbbbbbc2", status="active", workstream="home-network", continuation_of="rt-root00000000",
                     created_at="2026-12-09T02:00:00Z")
        self.assertTrue(self.q2_live())

    def test_supersede_needs_a_later_done_task_and_never_a_deferred_row(self) -> None:
        self.add_row(id="rt-bbbbbbbbbbb4", status="queued", workstream="old-task", created_at="2026-12-02T00:00:00Z")
        self.assertEqual(self.inbox.collect()["folded"]["closed"], 0)   # queued has not run
        self.set_ledger(lambda d: [r.update(status="deferred") for r in d["tasks"] if r["id"] == "rt-aaaaaaaaaaa9"])
        self.set_ledger(lambda d: d["tasks"][-1].update(status="done"))
        self.assertEqual(self.inbox.collect()["folded"]["closed"], 0)   # deferred waits to resume

    def test_dropped_steer_and_default_annotate_answer_nothing(self) -> None:
        self.set_ledger(lambda d: d["tasks"][1].update(pending_steers=[{"queued_at": "2026-12-09T01:50:00Z",
                                                                        "dropped_at": "2026-12-09T01:51:00Z"}]))
        self.assertTrue(self.q2_live())
        self.set_ledger(lambda d: d["tasks"][1].update(pending_steers=[], decisions=[
            {"at": "2026-12-09T02:00:00Z", "by": "owner", "text": "worker annotate with the default by"}]))
        self.assertTrue(self.q2_live())

    def test_dismiss_closes_only_that_steps_todo(self) -> None:
        # code review: one report raised two steps; dismissing one closed both to-dos
        import owner_action_capture as capture
        todos = [{"title": "Upload the lasagna photos to the shared recipe album"},
                 {"title": "Pick the personal website hosting, which unblocks public pages"}]
        picked = self.inbox.matching_todos(todos, "The owner uploads the lasagna photos to the shared recipe album.",
                                           capture.same_action)
        self.assertEqual([t["title"] for t in picked], [todos[0]["title"]])
        self.assertEqual(self.inbox.matching_todos(todos[:1], "anything", capture.same_action), todos[:1])

    def test_followup_ages_out_only_once_the_workstream_moved_on(self) -> None:
        os.environ["INBOX_NOW"] = "2026-12-11T02:45:00Z"   # 49 h after the follow-up, inside the 72 h window
        self.assertTrue(self.followup_live())              # old, but nothing has happened since
        self.add_row(id="rt-bbbbbbbbbbb8", status="done", workstream="recipe-app", created_at="2026-12-10T00:00:00Z",
                     summary="Something else entirely.")
        self.assertFalse(self.followup_live())
        os.environ["INBOX_NOW"] = "2026-12-09T02:45:00Z"   # fresh: a later unrelated task alone does not close it
        self.assertTrue(self.followup_live())

    def test_done_asks_first_then_closes(self) -> None:
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            self.inbox.main(["list", "--steps"])
        snap = json.loads((Path(self.tmp) / "state" / "inbox-list.json").read_text(encoding="utf-8"))
        number = str(1 + [i["key"] for i in snap["items"]].index("f:task:rt-aaaaaaaaaaa5:1"))
        rc, out = self.run_cli("done", number)
        self.assertEqual(rc, 0)
        self.assertTrue(out["results"][0]["confirm_needed"])
        self.assertFalse((Path(self.tmp) / "actions.json").exists())   # nothing written before the yes
        self.assertTrue(self.followup_live())
        os.environ.pop("INBOX_DRY_RUN")
        from unittest.mock import patch
        closed_todos, sent = [], []
        with patch.object(self.inbox, "close_followup_todos", lambda task_id, reason, text="": closed_todos.append(task_id) or []), \
                patch.object(self.inbox, "_deliver", lambda *a, **k: sent.append(a) or {"ok": True}):
            rc, out = self.run_cli("done", number, "--confirm", "--reason", "the owner: did it Tuesday")
        self.assertEqual(rc, 0, out)
        actions = json.loads((Path(self.tmp) / "actions.json").read_text(encoding="utf-8"))
        rec = actions["items"]["task:rt-aaaaaaaaaaa5:1"]
        self.assertEqual((rec["action"], rec["by"], rec["reason"]), ("complete", "owner", "the owner: did it Tuesday"))
        self.assertEqual(closed_todos, ["rt-aaaaaaaaaaa5"])
        self.assertEqual(sent, [])   # dismissing sends nothing to a worker
        self.assertFalse(self.followup_live())
        rc, out = self.run_cli("done", number, "--confirm")
        self.assertEqual(rc, 1)
        self.assertIn("already settled", out["results"][0]["line"])

    def test_done_refuses_an_ask(self) -> None:
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            self.inbox.main(["list"])
        rc, out = self.run_cli("done", "1", "--confirm")
        self.assertEqual(rc, 1)
        self.assertIn("not a follow-up", out["results"][0]["line"])
        self.assertFalse((Path(self.tmp) / "actions.json").exists())

    def test_done_by_task_id(self) -> None:
        rc, out = self.run_cli("done", "--task-id", "rt-aaaaaaaaaaa5", "--confirm")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.followup_live())
        rc, out = self.run_cli("done", "--task-id", "rt-aaaaaaaaaaa1", "--confirm")
        self.assertIn("no open follow-up", out["results"][0]["line"])

    def test_done_by_task_id_reaches_a_folded_followup(self) -> None:
        # the rules folded it (a later report named it); the owner's "done" still closes it and its to-do
        self.add_row(id="rt-bbbbbbbbbbb6", status="done", workstream="recipe-app", created_at="2026-12-09T01:30:00Z",
                     summary="The step rt-aaaaaaaaaaa5 raised is done.")
        self.assertFalse(self.followup_live())
        os.environ.pop("INBOX_DRY_RUN")
        from unittest.mock import patch
        closed = []
        with patch.object(self.inbox, "close_followup_todos", lambda task_id, reason, text="": closed.append(task_id) or []):
            rc, out = self.run_cli("done", "--task-id", "rt-aaaaaaaaaaa5", "--confirm", "--reason", "CoS: done")
        self.assertEqual((rc, closed), (0, ["rt-aaaaaaaaaaa5"]), out)
        rc, out = self.run_cli("done", "--task-id", "rt-aaaaaaaaaaa5", "--confirm")
        self.assertIn("no open follow-up", out["results"][0]["line"])

    def test_sweep_writes_back_once(self) -> None:
        self.add_row(id="rt-bbbbbbbbbbb2", status="active", workstream="home-network", continuation_of="rt-aaaaaaaaaaa2",
                     created_at="2026-12-09T02:00:00Z")
        self.add_row(id="rt-bbbbbbbbbbb6", status="done", workstream="recipe-app", created_at="2026-12-09T01:30:00Z",
                     summary="The step rt-aaaaaaaaaaa5 raised is done.")
        rc, dry = self.run_cli("sweep")
        self.assertEqual(sorted((q["task_id"], q["qid"]) for q in dry["questions"]), [("rt-aaaaaaaaaaa2", "q2")])
        self.assertEqual([f["item_id"] for f in dry["followups"]], ["task:rt-aaaaaaaaaaa5:1"])
        self.assertFalse(self.row("rt-aaaaaaaaaaa2")["worker_questions"][0]["answered"])   # a dry run writes nothing
        rc, out = self.run_cli("sweep", "--apply")
        self.assertEqual((rc, out["questions_marked"], out["review"]["recorded"]), (0, 1, 1), out)
        q = self.row("rt-aaaaaaaaaaa2")["worker_questions"][0]
        self.assertTrue(q["answered"])
        self.assertTrue(q["answer"].startswith("Closed by the inbox sweep: continued as rt-bbbbbbbbbbb2"))
        rec = json.loads((Path(self.tmp) / "actions.json").read_text(encoding="utf-8"))["items"]["task:rt-aaaaaaaaaaa5:1"]
        self.assertEqual((rec["action"], rec["by"]), ("complete", "inbox-sweep"))
        self.assertNotIn("scope", rec)   # item scope: the follow-up's to-do stays the owner's to close
        self.assertEqual(out["live_after"], out["live_before"])   # the live list already left them out
        rc, again = self.run_cli("sweep", "--apply")
        self.assertEqual((again["questions"], again["followups"]), ([], []))
        # the sweep's own answers never count as the owner answering a later question
        import inbox_closure
        row = self.row("rt-aaaaaaaaaaa2")
        row["worker_questions"].insert(0, {"id": "q1", "asked_at": "2026-12-09T01:00:00Z", "answered": False})
        row["continuation_of"] = None
        led = inbox_closure.Ledger([row])
        self.assertEqual(inbox_closure.question_closed(row, row["worker_questions"][0], led), "")


class Later(Env):
    """. Wrong impls
    these catch: a step seen long ago still a card; a step that changed kept in Later; Later on an ask; the cached
    list not seeing a ledger change."""

    def steps(self) -> list[dict]:
        return [i for i in self.inbox.collect()["items"] if i["kind"] in self.inbox.STEP_KINDS]

    def test_seen_then_later(self) -> None:
        steps = self.steps()
        self.assertEqual(len(steps), 1)
        self.assertEqual(self.inbox.later_keys(steps), set())
        self.inbox.note_seen(steps)
        self.assertEqual(self.inbox.later_keys(steps), set())                  # just seen: still a card
        os.environ["INBOX_NOW"] = "2026-12-09T03:16:00Z"                        # 31 minutes on
        self.assertEqual(self.inbox.later_keys(steps), {steps[0]["key"]})
        self.inbox.note_seen(steps)                                             # seeing it again keeps the first time
        self.assertEqual(self.inbox.later_keys(steps), {steps[0]["key"]})
        changed = [dict(steps[0], version="v-new")]
        self.assertEqual(self.inbox.later_keys(changed), set())                # a changed step shows again

    def test_a_new_step_keeps_the_folded_ones_folded(self) -> None:
        # Code review: pruning to the shown steps brought every folded step back whenever a new one arrived.
        a = self.steps()[0]
        b = dict(a, key="f:task:rt-bbbbbbbbbbbb:1", version="vb")
        self.inbox.note_seen([a], {a["key"]})
        os.environ["INBOX_NOW"] = "2026-12-09T03:16:00Z"
        self.assertEqual(self.inbox.later_keys([a, b]), {a["key"]})
        self.inbox.note_seen([b], {a["key"], b["key"]})                          # B is new and on screen
        self.assertEqual(self.inbox.later_keys([a, b]), {a["key"]})

    def test_two_devices_write_at_once(self) -> None:
        # Code review: every thread shared one temp file name, so two held requests made /api/inbox fail.
        import threading as th
        a = self.steps()[0]
        errors = []

        def run(n: int) -> None:
            for i in range(60):
                try:
                    self.inbox.note_seen([dict(a, version=f"v{n}-{i}")], {a["key"]})
                    if i % 10 == 0:
                        self.inbox.mark_later(dict(a, version=f"v{n}-{i}"))
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
        threads = [th.Thread(target=run, args=(n,)) for n in range(3)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])

    def test_later_button(self) -> None:
        steps = self.steps()
        self.inbox.mark_later(steps[0])
        self.assertEqual(self.inbox.later_keys(steps), {steps[0]["key"]})

    def test_signature_follows_the_ledger(self) -> None:
        before = self.inbox.inputs_signature()
        self.assertEqual(before, self.inbox.inputs_signature())
        self.set_ledger(lambda d: d["tasks"][0].update(status="done"))
        self.assertNotEqual(before, self.inbox.inputs_signature())


class Server(Env):
    def setUp(self) -> None:
        super().setUp()
        import inbox_server
        from http.server import ThreadingHTTPServer
        self.srv_mod = inbox_server
        inbox_server._tokens.clear()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), inbox_server.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.origin = f"https://{HOSTNAME}:8443"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def req(self, method: str, path: str, body: str = "", *, host: str = HOSTNAME + ":8443", login: str = "owner@x",
            cookie: str = "", origin: str | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": host}
        if login:
            headers["Tailscale-User-Login"] = login
        if cookie:
            headers["Cookie"] = f"{self.srv_mod.COOKIE}={cookie}"
        if origin is not None:
            headers["Origin"] = origin
        if body:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, path, body=body.encode(), headers=headers)
        resp = conn.getresponse()
        resp.text = resp.read().decode()   # type: ignore[attr-defined]
        return resp

    def pending(self) -> None:
        self.srv_mod._write("pairing.json", {"hash": self.srv_mod._hash("ABCD2345"), "expires_at": "2099-01-01T00:00:00Z",
                                             "attempts": 0, "label": "Phone"})

    def pair(self, login: str = "owner@x") -> str:
        self.pending()
        resp = self.req("POST", "/pair", "code=abcd-2345", origin=self.origin, login=login)
        self.assertEqual(resp.status, 303, resp.text)
        cookie = resp.getheader("Set-Cookie")
        for flag in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, cookie)
        return cookie.split(";")[0].partition("=")[2]

    def test_gates(self) -> None:
        self.assertEqual(self.req("GET", "/", login="").status, 403)
        self.assertEqual(self.req("GET", "/", host="evil.example:9791").status, 403)
        self.assertEqual(self.req("GET", "/", host=f"127.0.0.1:{self.port}").status, 403)
        resp = self.req("GET", "/")
        self.assertEqual((resp.status, resp.getheader("Location")), (303, "/pair"))
        self.assertEqual(self.req("GET", "/healthz", login="", host="x").status, 200)

    def test_pairing(self) -> None:
        self.pending()
        self.assertEqual(self.req("POST", "/pair", "code=ABCD2345", origin="https://evil.example").status, 403)
        for _ in range(5):
            self.assertEqual(self.req("POST", "/pair", "code=WRONG000", origin=self.origin).status, 400)
        self.assertEqual(self.req("POST", "/pair", "code=ABCD2345", origin=self.origin).status, 400)   # locked out
        cookie = self.pair()
        stored = (Path(self.tmp) / "private" / "devices.json").read_text(encoding="utf-8")
        self.assertNotIn(cookie, stored)   # only the hash is kept
        self.assertEqual(self.req("GET", "/", cookie=cookie, login="someone-else@x").status, 303)

    def test_page_and_send(self) -> None:
        cookie = self.pair()
        page = self.req("GET", "/", cookie=cookie)
        self.assertEqual(page.status, 200)
        csp = page.getheader("Content-Security-Policy")
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn("script-src", csp)
        self.assertNotIn("<script", page.text)
        self.assertIn("Alfama guesthouse", page.text)
        self.assertIn("Answer to your question q1: (a) Alfama guesthouse", page.text)
        self.assertEqual(page.getheader("Referrer-Policy"), "same-origin")   # no-referrer sends Origin: null on POST
        self.assertIn("&amp;v=", page.text)
        confirm = self.req("GET", link(self.inbox, "q:rt-aaaaaaaaaaa1:q1", "b"), cookie=cookie)
        self.assertIn("Chiado hotel", confirm.text)
        token = token_of(confirm.text)
        self.assertEqual(self.req("POST", "/send", f"token={token}", cookie=cookie).status, 403)   # no Origin
        sent = self.req("POST", "/send", f"token={token}", cookie=cookie, origin=self.origin)
        self.assertEqual(sent.status, 303)
        flash = self.req("GET", sent.getheader("Location"), cookie=cookie)
        self.assertIn("Sent to Trip Planning", flash.text)
        again = self.req("POST", "/send", f"token={token}", cookie=cookie, origin=self.origin)
        self.assertIn("expired or was already used", self.req("GET", again.getheader("Location"), cookie=cookie).text)
        after = self.req("GET", "/", cookie=cookie).text
        self.assertNotIn("Alfama guesthouse", after)   # answered, hidden
        self.assertIn("Trip Planning: Chiado hotel, from the phone", after)   # sent lately, so a stray send shows

    def test_dismiss_followup_needs_its_confirm(self) -> None:
        # a follow-up card carries Dismiss; only the confirm screen's button closes it
        cookie = self.pair()
        page = self.req("GET", "/", cookie=cookie).text
        self.assertEqual(page.count("Dismiss, it is done"), 1)   # the follow-up card only, never an ask
        item = self.inbox.find_live("f:task:rt-aaaaaaaaaaa5:1")
        from urllib.parse import quote
        href = f"/dismiss?k={quote(item['key'], safe='')}&v={item['version']}"
        self.assertTrue(self.inbox.find_live(item["key"]))
        confirm = self.req("GET", href, cookie=cookie)
        self.assertEqual(confirm.status, 200)
        self.assertIn("Dismiss this step?", confirm.text)
        self.assertTrue(self.inbox.find_live(item["key"]))      # opening the confirm closes nothing
        token = token_of(confirm.text)
        self.assertEqual(self.req("POST", "/send", f"token={token}", cookie=cookie).status, 403)   # no Origin
        done = self.req("POST", "/send", f"token={token}", cookie=cookie, origin=self.origin)
        self.assertIn("Closed as done", self.req("GET", done.getheader("Location"), cookie=cookie).text)
        self.assertNotIn("Dismiss, it is done", self.req("GET", "/", cookie=cookie).text)
        again = self.req("POST", "/send", f"token={token}", cookie=cookie, origin=self.origin)
        self.assertIn("expired or was already used", self.req("GET", again.getheader("Location"), cookie=cookie).text)
        q = f"/dismiss?k={quote('q:rt-aaaaaaaaaaa1:q1', safe='')}&v={self.inbox.find_live('q:rt-aaaaaaaaaaa1:q1')['version']}"
        refused = self.req("GET", q, cookie=cookie)
        self.assertEqual(refused.status, 303)   # an ask is answered, never dismissed

    def test_text_is_escaped(self) -> None:
        self.set_ledger(lambda d: d["tasks"][0]["worker_questions"][0].update(
            question="<script>alert(1)</script> Pick one?", options=['<a href="https://evil">x</a>: y', "b"]))
        cookie = self.pair()
        text = self.req("GET", "/", cookie=cookie).text
        self.assertNotIn("<script>alert", text)
        self.assertNotIn('<a href="https://evil"', text)

    def test_stale_confirm_refused(self) -> None:
        cookie = self.pair()
        token = token_of(self.req("GET", link(self.inbox, "q:rt-aaaaaaaaaaa1:q1", "a"), cookie=cookie).text)
        self.set_ledger(lambda d: d["tasks"][0]["worker_questions"][0].update(answered=True))
        sent = self.req("POST", "/send", f"token={token}", cookie=cookie, origin=self.origin)
        self.assertIn("Nothing was sent", self.req("GET", sent.getheader("Location"), cookie=cookie).text)

    def test_old_page_link_refused(self) -> None:
        cookie = self.pair()
        old = link(self.inbox, "q:rt-aaaaaaaaaaa1:q1", "b")
        self.set_ledger(lambda d: d["tasks"][0]["worker_questions"][0].update(asked_at="2026-12-09T02:44:00Z"))
        resp = self.req("GET", old, cookie=cookie)
        self.assertEqual(resp.status, 303)
        self.assertIn("changed since this page loaded", self.req("GET", resp.getheader("Location"), cookie=cookie).text)

    def test_bad_content_length(self) -> None:
        cookie = self.pair()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/send", skip_host=True, skip_accept_encoding=True)
        for k, v in (("Host", HOSTNAME + ":8443"), ("Tailscale-User-Login", "owner@x"), ("Origin", self.origin),
                     ("Cookie", f"{self.srv_mod.COOKIE}={cookie}"), ("Content-Length", "-5")):
            conn.putheader(k, v)
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 303)   # answered at once, no thread left reading

    def test_pair_link_fills_the_code(self) -> None:
        # the app's QR scan opens /pair?code=..., so pairing is one tap with nothing typed
        page = self.req("GET", "/pair?code=abcd-2345").text
        self.assertIn('value="ABCD-2345"', page)
        hostile = self.req("GET", "/pair?code=%22%3E%3Cscript%3E").text
        self.assertNotIn("<script", hostile)                                     # only A-Z and 0-9 survive
        self.assertIn('value="SCRIPT"', hostile)
        self.assertEqual(self.req("GET", "/pair?code=ABCD2345", login="").status, 403)   # still tailnet only

    def test_api_events(self) -> None:
        # the Inbox app's held request for new push events
        import app_push
        os.environ["SWITCHBOARD_APP_PUSH_ROOT"] = self.tmp
        os.environ["SWITCHBOARD_APP_PUSH"] = "on"
        self.assertEqual(self.req("GET", "/api/events", login="").status, 403)
        self.assertEqual(self.req("GET", "/api/events").status, 401)            # not paired: JSON, no redirect
        cookie = self.pair()
        self.assertEqual(self.req("GET", "/api/events", cookie=cookie, login="other@x").status, 401)
        first = json.loads(self.req("GET", "/api/events", cookie=cookie).text)
        self.assertEqual((first["events"], first["latest"]), ([], 0))          # no backlog on first contact
        app_push.add("question", 1, Path(self.tmp), "Trip Planning", "Pick a hotel")
        got = json.loads(self.req("GET", "/api/events?after=0&wait=5", cookie=cookie).text)
        self.assertEqual([e["kind"] for e in got["events"]], ["question"])
        self.assertEqual(got["events"][0]["title"], "Trip Planning · question")   # descriptive title
        self.assertIn("Pick a hotel", got["events"][0]["body"])
        self.assertNotIn("rt-", json.dumps(got))                                # no task ids reach the phone
        self.assertGreater(got["latest"], 0)
        import time as _t
        start = _t.time()
        idle = json.loads(self.req("GET", f"/api/events?after={got['latest']}&wait=2", cookie=cookie).text)
        self.assertEqual(idle["events"], [])
        self.assertGreaterEqual(_t.time() - start, 1.5)                         # held, not answered at once
        from unittest import mock
        with mock.patch.object(app_push, "after", side_effect=app_push.Unreadable("x")):
            self.assertEqual(self.req("GET", f"/api/events?after={got['latest']}&wait=1", cookie=cookie).status, 503)

    def test_replace_older_spares_newer_servers(self) -> None:
        from unittest import mock
        srv = self.srv_mod
        self.assertEqual((srv.protocol_version("switchboard-inbox 2"), srv.protocol_version("junk")), (2, 0))
        with mock.patch.object(srv, "health", return_value="switchboard-inbox 99"), \
             mock.patch.object(srv, "listener_info") as info:
            self.assertEqual(srv.replace_older(1), "")                            # newer: never stopped
            info.assert_not_called()
        with mock.patch.object(srv, "health", return_value="switchboard-inbox 1"), \
             mock.patch.object(srv, "listener_info", return_value=(4321, "python other.py serve")), \
             mock.patch.object(srv.subprocess, "run") as run:
            self.assertIn("could not be stopped", srv.replace_older(1))            # not the inbox server: untouched
            run.assert_not_called()

    def test_health_probe_reads_past_the_headers(self) -> None:
        # one recv saw only the headers on Windows, so ensure started a second server each tick
        import inbox_server
        from http.server import ThreadingHTTPServer
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), inbox_server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            self.assertTrue(all(inbox_server.answers(httpd.server_address[1]) for _ in range(5)))
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertFalse(inbox_server.answers(1))

    def test_pair_refuses_agent_shell(self) -> None:
        os.environ["CLAUDECODE"] = "1"
        import argparse
        self.assertEqual(self.srv_mod.command_pair(argparse.Namespace(label="Phone", port=0)), 2)
        self.assertEqual(self.srv_mod.command_revoke(argparse.Namespace(label="all")), 2)


class ReminderCards(Env):
    """Owner reminders (owner_reminders.py): a reminder that went out is a card first in the inbox,
    and Done goes to the to-do list, never to a worker."""

    def setUp(self) -> None:
        super().setUp()
        tmp = Path(self.tmp)
        os.environ.update(SWITCHBOARD_OWNER_REMINDERS_TODO=str(tmp / "todo.json"), SWITCHBOARD_OWNER_REMINDERS_STATE=str(tmp / "rem.json"),
                          SWITCHBOARD_APP_PUSH_ROOT=str(tmp), SWITCHBOARD_OWNER_ZONE_FILE=str(tmp / "zone.json"), SWITCHBOARD_TZ="",
                          SWITCHBOARD_OWNER_REMINDERS="on", SWITCHBOARD_APP_PUSH="on", SWITCHBOARD_PHONE_PUSH_QUIET="22-7",
                          INBOX_NOW="2026-12-10T17:05:00Z", SWITCHBOARD_OWNER_REMINDERS_NOW="2026-12-10T17:05:00Z")
        # The times below are 9 AM Pacific, so the home zone is pinned to it, whatever this computer's own zone is.
        import owner_time
        if owner_time._zone_named("America/Los_Angeles") is None:
            self.skipTest("no time zone database here (pip install tzdata)")
        os.environ["SWITCHBOARD_TZ"] = "America/Los_Angeles"
        (tmp / "todo.json").write_text(json.dumps({"items": [
            {"id": "todo-flight", "title": "Check in for the flight", "priority": "P1", "status": "open",
             "due": "2026-12-10", "remind": True}]}), encoding="utf-8")
        import owner_reminders
        from datetime import datetime, timezone
        owner_reminders.tick(now=datetime(2026, 12, 10, 17, 1, tzinfo=timezone.utc))   # 9:01 AM PT

    def test_card_first_with_done_and_snooze(self) -> None:
        card = self.inbox.collect()["items"][0]
        self.assertEqual((card["kind"], card["summary"], card["context"]),
                         ("reminder", "Reminder: Check in for the flight", "Due today, all day"))
        self.assertEqual([o["label"] for o in card["options"]], ["Done", "Snooze 1 hour", "Snooze until tomorrow"])
        self.assertEqual(self.inbox.option_effect(card, card["options"][0]), "closes the to-do")
        import inbox_server
        self.assertEqual(inbox_server.api_item(card)["emoji"], "⏰")
        self.assertFalse(inbox_server.api_item(card)["dismissable"])

    def test_done_closes_the_todo_and_the_card(self) -> None:
        os.environ["INBOX_DRY_RUN"] = "0"
        card = self.inbox.collect()["items"][0]
        out = self.inbox.deliver(card, card["options"][0]["reply"], record_only=False, via="phone-inbox", label="Done")
        self.assertTrue(out["ok"], out)
        todo = json.loads((Path(self.tmp) / "todo.json").read_text(encoding="utf-8"))["items"][0]
        self.assertEqual(todo["status"], "done")
        self.assertEqual([i for i in self.inbox.collect()["items"] if i["kind"] == "reminder"], [])

    def test_a_free_text_reply_is_refused(self) -> None:
        card = self.inbox.collect()["items"][0]
        out = self.inbox.deliver(card, "please do it for me", record_only=False, via="phone-inbox")
        self.assertFalse(out["ok"])
        self.assertEqual(out["state"], "refused")


class CosDecisions(Env):
    """CoS's own owner decisions (cos_decisions.py): in Needs you and the CoS list, answered as a steer
    on their task or as a recorded ruling, gone once answered, closed or steered. The rest of that task's tests are in
    test_inbox_decisions.py."""
    TASK = "rt-cccccccccc01"
    QUESTION = "When should the archive merge run: Sunday, or next week?"
    OPTIONS = ("Keep Sunday: the worker merges Sun Dec 13 and you click Continue once from the trip.",
               "Wait until you're home: the same plan after Dec 27, clicked in person.")

    def setUp(self) -> None:
        super().setUp()
        os.environ["INBOX_REMINDERS"] = "off"

    def needs(self) -> list[dict]:
        return self.inbox.needs_you(self.inbox.collect())

    def cli(self, *argv: str) -> tuple[int, dict]:
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.inbox.main(list(argv))
        return rc, json.loads(buf.getvalue())

    def add_task(self, status: str) -> None:
        row = {"id": self.TASK, "status": status, "workstream": "alpha", "created_at": "2026-12-09T00:30:00Z",
               "updated_at": "2026-12-09T01:10:00Z", "summary": "Queued.", "worker_questions": []}
        self.set_ledger(lambda d: d["tasks"].append(row))

    def add(self, *extra: str) -> dict:
        argv = ["decision", "add", "--question", self.QUESTION, "--lean", "a", "--reason", "The folders get tidied now."]
        for o in self.OPTIONS:
            argv += ["--option", o]
        rc, out = self.cli(*argv, *extra)
        self.assertEqual(rc, 0, out)
        return out

    def item(self) -> dict | None:
        return next((i for i in self.needs() if str(i["key"]).startswith("o:")), None)

    def test_shows_in_needs_you_and_the_cos_list(self) -> None:
        out = self.add()
        self.assertTrue(out["shown"])
        item = self.item()
        self.assertEqual(item["kind"], "ruling")
        self.assertIn(self.QUESTION, item["summary"])
        self.assertEqual([o["label"] for o in item["options"]], ["Keep Sunday", "Wait until you're home"])
        self.assertEqual([o["lean"] for o in item["options"]], [True, False])
        self.assertEqual(item["options"][0]["reason"], "The folders get tidied now.")
        text = self.inbox.render_list(self.inbox.collect(), "now")
        self.assertIn(self.QUESTION, text)
        self.assertIn("(lean)", text)

    def test_answer_with_no_task_records_a_ruling(self) -> None:
        self.add()
        item = self.item()
        out = self.inbox.deliver(item, item["options"][1]["reply"], record_only=False, via="cos-list", label="Wait")
        self.assertEqual((out["ok"], out["state"]), (True, "recorded"))
        self.assertIsNone(self.item())
        import cos_decisions
        entry = cos_decisions.load()[-1]
        self.assertEqual(entry["status"], "answered")
        self.assertIn("(b) Wait until you're home", entry["answer"])

    def test_answer_with_a_task_steers_it(self) -> None:
        self.add_task("queued")
        self.add("--task-id", self.TASK, "--record-only", "a")
        item = self.item()
        self.assertEqual((item["task_id"], item["workstream"]), (self.TASK, "alpha"))
        self.assertTrue(item["options"][0]["record_only"])
        self.assertFalse(item["options"][1]["record_only"])
        out = self.inbox.deliver(item, item["options"][1]["reply"], record_only=False, via="phone-inbox", label="Wait")
        self.assertEqual((out["ok"], out["state"]), (True, "dry-run"))   # router-dispatch steer, dry run in tests
        self.assertIsNone(self.item())

    def test_only_a_steer_carrying_it_settles_it(self) -> None:
        # Code review: the answer to the task's own worker question is a steer too, and settles nothing here.
        self.add_task("queued")
        self.add("--task-id", self.TASK)
        steer = lambda text: self.set_ledger(lambda d: [r.update(pending_steers=[
            {"queued_at": "2026-12-09T02:50:00Z", "text": text}]) for r in d["tasks"] if r["id"] == self.TASK])
        os.environ["INBOX_NOW"] = "2026-12-09T02:55:00Z"
        steer("Answer to your question: (b) Hotel B")
        self.assertIsNotNone(self.item())
        steer(f'The owner\'s pick on "{self.QUESTION}": (b) Wait until you\'re home.')
        self.assertIsNone(self.item())

    def test_same_question_twice_keeps_the_open_one(self) -> None:
        first = self.add()
        second = self.add()
        self.assertEqual(first["id"], second["id"])
        self.assertIsNotNone(self.item())

    def test_never_ages_out(self) -> None:
        self.add()
        os.environ["INBOX_NOW"] = "2026-12-20T00:00:00Z"
        self.assertIsNotNone(self.item())

    def test_close_and_validation(self) -> None:
        out = self.add()
        rc, _ = self.cli("decision", "close", out["id"], "--reason", "answered in chat")
        self.assertEqual(rc, 0)
        self.assertIsNone(self.item())
        for bad in (["--option", "Only one: x"], ["--option", "A: x", "--option", "B: y", "--lean", "d"],
                    ["--option", "A: x", "--option", "B: y", "--task-id", "rt-ffffffffffff"]):
            with self.subTest(bad=bad):
                rc, _ = self.cli("decision", "add", "--question", "Q?", *bad)
                self.assertEqual(rc, 2)

    def test_chat_ask_with_the_same_options_shows_once(self) -> None:
        self.add()
        import cos_decisions
        import inbox_more
        rows = [{"type": "assistant", "timestamp": "2026-12-09T02:40:00Z", "uuid": "u1", "message": {"content":
                 "Sunday or home?\n> 1. **Keep Sunday:** tidy now (I'd pick this)\n> 2. **Wait until you're home:** later"}}]
        at = self.inbox.now()
        self.assertEqual(len(inbox_more.cos_asks(at, [], set(), rows)), 1)
        self.assertEqual(inbox_more.cos_asks(at, cos_decisions.option_labels(), set(), rows), [])


class FilesRoutes(Server):
    """Switchboard 1.5.4 Files view and share routes (phone_files.py). Here because the guard lets only
    this file start the server's handler. Wrong impls: /api/files or /api/files/share answering without the paired
    cookie or the Tailscale login; a refused file shared; a /view that is not logged as the time and the path only."""

    def setUp(self) -> None:
        super().setUp()
        vault = Path(self.tmp) / "vault"
        for rel, text in {"workstreams/alpha/config.yaml": "name: Alpha Work\n",
                          "workstreams/alpha/2026-12-10-viewer-plan.md": "# Viewer plan\n\nBody.\n",
                          "local/notes.md": "# local\n", "system/config/private-workstreams.txt": "hidden-slug\n"}.items():
            (vault / rel).parent.mkdir(parents=True, exist_ok=True)
            (vault / rel).write_text(text, encoding="utf-8")
        os.environ.update(PHONE_ROOT=str(vault), PHONE_NO_GIT="1", PHONE_ARTIFACTS_DIR=str(Path(self.tmp) / "art"),
                          SWITCHBOARD_PRIVATE_IDENTIFIERS=str(vault / "local" / "private-identifiers.txt"),
                          SWITCHBOARD_WORKTREES_DIR=str(Path(self.tmp) / "worktrees"))
        import phone_files
        phone_files._cache.update(at=0.0, root="", items=[], refreshing=False)
        self.cookie = self.pair()

    def test_files_routes(self) -> None:
        self.assertEqual(self.req("GET", "/api/files").status, 401)
        self.assertEqual(self.req("GET", "/api/files", cookie=self.cookie, login="").status, 403)
        data = json.loads(self.req("GET", "/api/files", cookie=self.cookie).text)
        self.assertIn("today", data)
        found = json.loads(self.req("GET", "/api/files?q=viewer%20plan", cookie=self.cookie).text)
        self.assertEqual(found["results"][0]["ref"], "workstreams/alpha/2026-12-10-viewer-plan.md")
        share = self.req("GET", "/api/files/share?ref=2026-12-10-viewer-plan.md", cookie=self.cookie)
        self.assertEqual((share.status, json.loads(share.text)["kind"]), (200, "note"))
        self.assertEqual(self.req("GET", "/api/files/share?ref=local%2Fnotes.md", cookie=self.cookie).status, 403)
        self.assertEqual(self.req("GET", "/api/files/share?ref=x").status, 401)

    def test_view_logs_time_and_path(self) -> None:
        resp = self.req("GET", "/view?ref=workstreams%2Falpha%2F2026-12-10-viewer-plan.md", cookie=self.cookie)
        self.assertEqual(resp.status, 200)
        text = (Path(self.tmp) / "private" / "phone-files.log").read_text(encoding="utf-8").strip()
        self.assertRegex(text, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\tworkstreams/alpha/2026-12-10-viewer-plan\.md$")


# --- One answer reaches CoS once (kept here because the guardrail exempts this file) ---

RELOCK_TASK = "rt-0e0e0e0e0e0e"
RELOCK_REPORT = (f"[📊 Switchboard Maintenance · {RELOCK_TASK}] done: Nightly backup fixed and live; 2.3 GB back from "
                 "old snapshots. … [full message, 2919 characters: C:\\x\\wmux-1.md: read that file and show it in full]")
RELOCK_COS = """**📊 Switchboard Maintenance: the nightly backup is fixed and running, and old snapshots freed 2.3 GB.**
- **What fixed it:** a corrected schedule.
- **Still to prove:** a second nightly run. A worker checks the log on Sunday morning.

> 1. **Leave the rest as is.**
> 2. **Small cleanup (lean):** a worker stops a stray second copy of the backup program.
> 3. **Option 2 plus one admin step:** you approve one admin prompt, which pauses search indexing during the backup.

Needs you now has 4 cards: this one, the traffic masking question, the ads question, and the photo review."""
# Invented answers, each longer than the old 300-character cut.
LONG_ANSWER = ("I need something more durable and automatic than switching it on by hand each time. " * 5).strip()


class AnswerOnce(Env):
    """Every answer on a Needs you card reached CoS twice. Replays the three pairs:
    (1, 2) a CoS decision with no task came as "Ruling from the Inbox …" and again as a cut "[INBOX ANSWER] CoS · …";
    (3) the backup choice showed as the report's card and as CoS's chat restatement, and both answers arrived
    ("[INBOX ANSWER] Switchboard Maintenance · Pick a, b or c …" and "Re your ask …"). Wrong impls: the echo line sent for an
    answer whose delivery already told CoS; an [INBOX ANSWER] that cuts the answer; a chat ask about a reported task
    shown beside the task's own card; a chat answer sent after the task's card was answered."""

    def setUp(self) -> None:
        super().setUp()
        os.environ.update(INBOX_REMINDERS="off", INBOX_NOW="2026-12-12T13:44:34Z")
        import inbox_echo
        import inbox_server
        import phone_console
        self.echo_mod, self.server, self.console = inbox_echo, inbox_server, phone_console
        inbox_echo._pending.clear()
        self.sent: list[str] = []
        patcher = mock.patch.object(phone_console, "queue_for_cos",
                                    side_effect=lambda text, **_: self.sent.append(text) or {"state": "accepted"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(inbox_echo._pending.clear)

    def flush(self) -> None:
        self.echo_mod.flush_due(now=10 ** 10)

    def phone_answer(self, item: dict, text: str) -> dict:
        """What inbox_server.start_answer's thread does: deliver, then echo."""
        os.environ.pop("INBOX_DRY_RUN", None)
        out = self.inbox.deliver(item, text, record_only=False, via="phone-inbox", label=text[:40])
        if out["ok"]:
            self.server.echo(item, text, [], [])
        self.flush()
        return out

    def test_ruling_with_no_task_reaches_cos_once_and_whole(self) -> None:
        import cos_decisions
        for question in ("To mask your traffic on public Wi-Fi, how should the phone route it?",
                         "Ads still show in a news app on the phone: what should we do about phone ad blocking and "
                         "traffic protection?"):
            with self.subTest(question=question):
                self.sent.clear()
                entry = cos_decisions.add(question, ["Always on: a VPN that starts by itself.",
                                                     "Only on public Wi-Fi: switch it on there."], lean="a")
                item = self.inbox.find_live(cos_decisions.KEY_PREFIX + entry["id"])
                self.assertIsNotNone(item)
                self.assertTrue(self.phone_answer(item, LONG_ANSWER)["ok"])
                self.assertEqual(self.sent, [f'Ruling from the Inbox on your decision "{question}": {LONG_ANSWER}'])
                # The phone's CoS chat still shows the send.
                self.assertIn(LONG_ANSWER, self.echo_mod.timeline()[-1]["text"])

    def test_steered_answer_reaches_cos_once_and_whole(self) -> None:
        item = {"key": "q:rt-aaaaaaaaaaa1:q1", "task_id": "rt-aaaaaaaaaaa1", "kind": "question",
                "workstream_name": "Switchboard Maintenance", "summary": "Switchboard Maintenance asks: Pick a, b or c?"}
        self.server.echo(item, LONG_ANSWER, [], [])
        self.flush()
        self.assertEqual(self.sent, [f"[INBOX ANSWER] Switchboard Maintenance · Pick a, b or c?: {LONG_ANSWER}"])

    def relock_rows(self) -> list[dict]:
        return [{"type": "user", "timestamp": "2026-12-12T13:31:55Z", "uuid": "u1", "message": {"content": RELOCK_REPORT}},
                {"type": "assistant", "timestamp": "2026-12-12T13:33:10Z", "uuid": "u2", "message": {"content": RELOCK_COS}}]

    def test_report_card_wins_over_the_chat_restatement(self) -> None:
        import inbox_more
        at = self.inbox.now()
        alone = inbox_more.cos_asks(at, [], set(), self.relock_rows())
        self.assertEqual(len(alone), 1)
        self.assertEqual(alone[0]["linked_tasks"], [RELOCK_TASK])
        self.assertEqual(inbox_more.cos_asks(at, [], set(), self.relock_rows(), task_cards={RELOCK_TASK: {3}}), [])
        # Another choice about the same task (a different number of options) still shows.
        self.assertEqual(len(inbox_more.cos_asks(at, [], set(), self.relock_rows(), task_cards={RELOCK_TASK: {2}})), 1)
        # The report card answered first (gone from the list) still wins: its answer is remembered for the day.
        card = {"key": f"d:task:{RELOCK_TASK}", "kind": "report", "task_id": RELOCK_TASK,
                "workstream_name": "Switchboard Maintenance", "options": [{}, {}, {}]}
        self.assertEqual(self.inbox.task_cards([card]), {RELOCK_TASK: {3}})
        self.inbox.record_sent(card, "Choose c · B plus one admin step", "phone-inbox")
        self.assertEqual(self.inbox.task_cards([]), {RELOCK_TASK: {3}})

    def test_owner_typed_message_unlinks_earlier_reports(self) -> None:
        import inbox_more
        rows = self.relock_rows()
        rows.insert(1, {"type": "user", "timestamp": "2026-12-12T13:32:30Z", "uuid": "u9",
                        "message": {"content": "What about the photos?"}})
        rows[2]["message"]["content"] = RELOCK_COS.replace("📊 Switchboard Maintenance: ", "")
        ask = inbox_more.cos_asks(self.inbox.now(), [], set(), rows)[0]
        self.assertEqual(ask["linked_tasks"], [])

    def test_chat_answer_after_the_task_card_was_answered_is_not_sent(self) -> None:
        import inbox_more
        chat = inbox_more.cos_asks(self.inbox.now(), [], set(), self.relock_rows())[0]   # already on the phone
        card = {"key": f"d:task:{RELOCK_TASK}", "kind": "report", "task_id": RELOCK_TASK,
                "workstream_name": "Switchboard Maintenance", "options": [{}, {}, {}]}
        os.environ["INBOX_NOW"] = "2026-12-12T13:41:31Z"
        self.inbox.record_sent(card, "Choose c · B plus one admin step", "phone-inbox")
        os.environ["INBOX_NOW"] = "2026-12-12T13:44:34Z"
        out = self.phone_answer(chat, "3. Option 2 plus one admin step")
        self.assertFalse(out["ok"])
        self.assertEqual(out["state"], "answered")
        self.assertEqual(self.sent, [])
        self.assertIn(chat["key"], self.inbox.answered_recently())

    def test_chat_answer_with_no_task_card_goes_once(self) -> None:
        import inbox_more
        chat = inbox_more.cos_asks(self.inbox.now(), [], set(), self.relock_rows())[0]
        self.assertTrue(self.phone_answer(chat, "3. Option 2 plus one admin step")["ok"])
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith('Re your ask "'))


# --- Server hardening: kept here because the guardrail exempts this file for server tests ---

class Steer(Env):
    def item(self) -> dict:
        return {"key": "q:rt-aaaaaaaaaaa1:q1", "task_id": "rt-aaaaaaaaaaa1", "kind": "question",
                "workstream_name": "Alpha"}

    def test_a_steer_that_times_out_is_unconfirmed_not_failed(self) -> None:
        os.environ.pop("INBOX_DRY_RUN", None)
        import bounded_run
        with mock.patch.object(bounded_run, "run_status", return_value=("timeout", None)):
            out = self.inbox._deliver(self.item(), "yes", record_only=False, via="test")
        self.assertFalse(out["ok"])
        self.assertEqual(out["state"], "unconfirmed")
        self.assertIn("check the task", out["message"])

    def test_a_steer_that_worked_stays_sent_when_the_marker_cannot_be_saved(self) -> None:
        os.environ.pop("INBOX_DRY_RUN", None)
        import bounded_run
        import subprocess
        done = subprocess.CompletedProcess([], 0, '{"status": "delivered", "message": "ok"}\n', "")
        with mock.patch.object(bounded_run, "run_status", return_value=("ok", done)), \
                mock.patch.object(self.inbox, "mark_answered", side_effect=PermissionError(13, "denied")):
            out = self.inbox._deliver(self.item(), "yes", record_only=False, via="test")
        self.assertTrue(out["ok"])
        self.assertEqual(out["state"], "delivered")


class LivePort(unittest.TestCase):
    def setUp(self) -> None:
        import inbox_server
        self.srv = inbox_server

    def test_a_worktree_never_serves_the_live_port(self) -> None:
        with mock.patch.object(self.srv, "main_checkout", return_value=False), \
                mock.patch.dict(os.environ, {"SWITCHBOARD_TEST_SANDBOX": "0"}):
            self.assertTrue(self.srv.live_port_refusal(9791))
            self.assertEqual(self.srv.live_port_refusal(59999), "")
        with mock.patch.object(self.srv, "main_checkout", return_value=True), \
                mock.patch.dict(os.environ, {"SWITCHBOARD_TEST_SANDBOX": "0"}):
            self.assertEqual(self.srv.live_port_refusal(9791), "")

    def test_main_owns_a_server_a_worktree_started(self) -> None:
        wt = r'"python3.exe" C:\Users\x\AppData\Local\switchboard\worktrees\rt-0123456789ab\system\scripts\inbox_server.py serve'
        other = r'"python3.exe" C:\elsewhere\inbox_server.py serve'
        with mock.patch.object(self.srv, "main_checkout", return_value=True):
            self.assertTrue(self.srv.same_script(wt))
            self.assertFalse(self.srv.same_script(other))
        with mock.patch.object(self.srv, "main_checkout", return_value=False):
            self.assertFalse(self.srv.same_script(wt))


if __name__ == "__main__":
    unittest.main(verbosity=1)

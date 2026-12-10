#!/usr/bin/env python3
"""Pins the phone inbox (rt-9ec7257b48de): inbox.py's live list and codes, and inbox_server.py's checks.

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
        self.assertIn("Sends “Answer to your question: (a) Alfama guesthouse”, goes to the running worker", text)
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
    """rt-0e76a278cda6. Wrong impls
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
        self.add_row(id="rt-bbbbbbbbbbb1", status="done", workstream="home-server", continuation_of="rt-aaaaaaaaaaa2",
                     created_at="2026-12-09T01:30:00Z")   # started before the question: answers nothing
        self.assertTrue(self.q2_live())
        self.add_row(id="rt-bbbbbbbbbbb2", status="active", workstream="home-server", continuation_of="rt-bbbbbbbbbbb1",
                     created_at="2026-12-09T02:00:00Z")   # anywhere in the chain, after the question
        self.assertFalse(self.q2_live())
        self.assertEqual(self.inbox.collect()["folded"]["closed"], 1)

    def test_supplemental_row_answers_nothing(self) -> None:
        self.add_row(id="rt-bbbbbbbbbbb3", status="active", workstream="home-server", continuation_of="rt-aaaaaaaaaaa2",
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
        self.add_row(id="rt-bbbbbbbbbbb4", status="done", workstream="old-task", created_at="2026-12-02T00:00:00Z")
        data = self.inbox.collect()
        self.assertEqual((data["folded"]["finished_questions"], data["folded"]["closed"]), (0, 1))
        # a blocked row is not finished: another task on its workstream does not answer its question
        self.add_row(id="rt-bbbbbbbbbbb5", status="done", workstream="home-server", created_at="2026-12-09T02:00:00Z")
        self.assertTrue(self.q2_live())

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
        self.add_row(id="rt-root00000000", status="done", workstream="home-server", created_at="2026-12-08T00:00:00Z")
        self.add_row(id="rt-bbbbbbbbbbc2", status="active", workstream="home-server", continuation_of="rt-root00000000",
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
                 {"title": "Pick the recipe app icon, which unblocks the store listing"}]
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
        self.add_row(id="rt-bbbbbbbbbbb2", status="active", workstream="home-server", continuation_of="rt-aaaaaaaaaaa2",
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
        self.assertIn("Answer to your question: (a) Alfama guesthouse", page.text)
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
        # rt-0e76a278cda6: a follow-up card carries Dismiss; only the confirm screen's button closes it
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
        # rt-8b37fec7be6f: the app's QR scan opens /pair?code=..., so pairing is one tap with nothing typed
        page = self.req("GET", "/pair?code=abcd-2345").text
        self.assertIn('value="ABCD-2345"', page)
        hostile = self.req("GET", "/pair?code=%22%3E%3Cscript%3E").text
        self.assertNotIn("<script", hostile)                                     # only A-Z and 0-9 survive
        self.assertIn('value="SCRIPT"', hostile)
        self.assertEqual(self.req("GET", "/pair?code=ABCD2345", login="").status, 403)   # still tailnet only

    def test_api_events(self) -> None:
        # rt-8b37fec7be6f: the Inbox app's held request for new push events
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
        self.assertIn("Trip Planning", got["events"][0]["body"])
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
        with mock.patch.object(srv, "health", return_value="switchboard-inbox 9"), \
             mock.patch.object(srv, "listener_info") as info:
            self.assertEqual(srv.replace_older(1), "")                            # newer: never stopped
            info.assert_not_called()
        with mock.patch.object(srv, "health", return_value="switchboard-inbox 1"), \
             mock.patch.object(srv, "listener_info", return_value=(4321, "python other.py serve")), \
             mock.patch.object(srv.subprocess, "run") as run:
            self.assertIn("could not be stopped", srv.replace_older(1))            # not the inbox server: untouched
            run.assert_not_called()

    def test_health_probe_reads_past_the_headers(self) -> None:
        # rt-8b37fec7be6f: one recv() saw only the headers on Windows, so ensure started a second server each tick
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


if __name__ == "__main__":
    unittest.main(verbosity=1)

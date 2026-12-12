#!/usr/bin/env python3
"""Pins every open owner decision in Needs you.

Several decisions once showed as one in the Inbox. Four were open: two worker questions whose tasks finished on their defaults while their reports said the owner still picks (the
sweep had closed both), a question on a just-finished task, and a choice CoS raised in chat with no worker question.
One that did show had a sentence from the report as its title.

Wrong impls these catch: a question settled because its task finished on the default while the report still asks
the owner (Follow-up naming "(q1)", the owner picks, or an Options and Lean block); such a question folded as "on a
finished task" instead of shown; a question or ruling settled because some later task on the workstream finished;
a steer after the question not settling it; a ruling titled with a report sentence instead of the question; the
sweep reopening on its own, or `reopen` undoing an owner's answer; a CoS decision missing from Needs you, its answer
not steering its task or not recording a ruling, or staying open after it was answered, closed or steered.
Invented data only.

Run: python3 system/scripts/test_inbox_decisions.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
os.environ.setdefault("SWITCHBOARD_TEST_SANDBOX", "1")

from test_inbox import Env  # noqa: E402

TASK = "rt-cccccccccc01"
ASKED = "2026-12-09T01:00:00Z"


def question(**extra) -> dict:
    q = {"id": "q1", "asked_at": ASKED, "answered": False, "summary": "Which Lyon hotel to book for Feb 6 to 9",
         "question": "Lyon Feb 6 to 9: which hotel should be booked? Nothing is booked yet.",
         "options": ["Hotel A: central, 5-star", "Hotel B: old town, pool", "Hotel C: quay, cheapest"],
         "default": "(a) Hotel A: central, 5-star"}
    q.update(extra)
    return q


class Base(Env):
    def setUp(self) -> None:
        super().setUp()
        os.environ["INBOX_REMINDERS"] = "off"

    def add_task(self, summary: str, status: str = "done", **extra) -> None:
        row = {"id": TASK, "status": status, "workstream": "alpha", "created_at": "2026-12-09T00:30:00Z",
               "updated_at": "2026-12-09T01:10:00Z", "finished_at": "2026-12-09T01:10:00Z", "summary": summary,
               "worker_questions": [question()]}
        row.update(extra)
        self.set_ledger(lambda d: d["tasks"].append(row))

    def needs(self) -> list[dict]:
        return self.inbox.needs_you(self.inbox.collect())

    def keys(self) -> list[str]:
        return [i["key"] for i in self.needs()]

    def cli(self, *argv: str) -> tuple[int, dict]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.inbox.main(list(argv))
        return rc, json.loads(buf.getvalue())


class FinishedOnDefault(Base):
    def test_report_naming_the_question_keeps_it_open(self) -> None:
        self.add_task("Shortlist done. Nothing booked. Follow-up: the owner picks the Lyon hotel (q1). "
                      "claude --resume x")
        items = [i for i in self.needs() if i["key"] == f"q:{TASK}:q1"]
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["continues"])          # an answer continues the finished task
        self.assertIn("Which Lyon hotel to book", items[0]["summary"])
        self.assertEqual(self.inbox.sweep(apply=False)["questions"], [])

    def test_owner_picks_or_options_block_keeps_it_open(self) -> None:
        for summary in ("Follow-up: the owner decides which hotel and who books it.",
                        "Shortlist done. Options: (a) Hotel A; (b) Hotel B. Lean: a because it is central."):
            with self.subTest(summary=summary):
                self.set_ledger(lambda d: d.update(tasks=[t for t in d["tasks"] if t["id"] != TASK]))
                self.add_task(summary)
                self.assertIn(f"q:{TASK}:q1", self.keys())

    def test_report_that_asks_nothing_settles_it(self) -> None:
        for summary in ("Booked Hotel A on its default. Follow-up: a worker checks the confirmation email.",
                        "Done. Follow-up: the owner signs in once on the phone. Worked around: the owner decides later "
                        "which tab to keep."):   # the owner's step, and a pick only in the next sentence
            with self.subTest(summary=summary):
                self.set_ledger(lambda d: d.update(tasks=[t for t in d["tasks"] if t["id"] != TASK]))
                self.add_task(summary)
                self.assertNotIn(f"q:{TASK}:q1", self.keys())
                self.assertEqual([q["task_id"] for q in self.inbox.sweep(apply=False)["questions"]], [TASK])

    def test_follow_up_sentence_reading(self) -> None:
        # Code review: "p.m." is no sentence end, and a step with "rules" or "ok" in it is no pick.
        import inbox_closure
        asks = lambda text: inbox_closure.report_still_asks({"summary": text}, {"id": "q2"})
        self.assertTrue(asks("Follow-up: the owner reruns it after 4 p.m. and picks a or b."))
        self.assertTrue(asks("Follow-up: the U.S. card waits on the owner's choice (q2)."))
        self.assertFalse(asks("Follow-up: {{OWNER_FIRST}} loads the extension once; guardrail rule 18 covers the rest."))
        self.assertFalse(asks("Follow-up: you check the page looks ok."))

    def test_steer_after_the_question_settles_it(self) -> None:
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1).",
                      pending_steers=[{"queued_at": "2026-12-09T02:00:00Z", "text": "Go with (b)"}])
        self.assertNotIn(f"q:{TASK}:q1", self.keys())

    def test_later_task_on_the_workstream_is_no_answer(self) -> None:
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1).")
        self.set_ledger(lambda d: d["tasks"].append({"id": "rt-cccccccccc02", "status": "done", "workstream": "alpha",
                                                     "created_at": "2026-12-09T02:00:00Z",
                                                     "summary": "Istanbul layover hotel desk checked."}))
        self.assertIn(f"q:{TASK}:q1", self.keys())

    def test_old_question_on_a_finished_task_folds(self) -> None:
        # A step that names its question folds with age; a pick never does.
        before = self.inbox.collect()["folded"]["finished_questions"]   # the fixture's own old one
        self.add_task("Follow-up: the owner books the Lyon hotel on the site (q1).",
                      worker_questions=[question(asked_at="2026-12-05T00:00:00Z")])
        data = self.inbox.collect()
        self.assertNotIn(f"q:{TASK}:q1", [i["key"] for i in data["items"]])
        self.assertEqual(data["folded"]["finished_questions"], before + 1)

    def test_old_pick_on_a_finished_task_stays(self) -> None:
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1).",
                      worker_questions=[question(asked_at="2026-12-05T00:00:00Z")])
        self.assertIn(f"q:{TASK}:q1", self.keys())


class Reopen(Base):
    def sweep_closed(self, **extra) -> None:
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1).", worker_questions=[question(
            answered=True, answered_at="2026-12-09T02:00:00Z", closed_by="inbox-sweep",
            answer="Closed by the inbox sweep: the task finished (done) after the question, on its default", **extra)])

    def test_sweep_lists_candidates_and_never_reopens_itself(self) -> None:
        self.sweep_closed()
        out = self.inbox.sweep(apply=True)
        self.assertEqual([(c["task_id"], c["qid"]) for c in out["reopen_candidates"]], [(TASK, "q1")])
        self.assertNotIn(f"q:{TASK}:q1", self.keys())

    def test_reopen_brings_it_back(self) -> None:
        self.sweep_closed()
        rc, out = self.cli("reopen", f"{TASK}:q1")
        self.assertEqual((rc, out["results"]), (0, {f"{TASK}:q1": "reopened"}))
        self.assertIn(f"q:{TASK}:q1", self.keys())
        row = next(r for r in json.loads((Path(self.tmp) / "ledger.json").read_text(encoding="utf-8"))["tasks"]
                   if r["id"] == TASK)
        self.assertEqual(row["worker_questions"][0]["reopened_from"]["closed_by"], "inbox-sweep")
        self.assertEqual(self.inbox.sweep(apply=False)["questions"], [])   # the next tick leaves it open

    def test_reopen_never_undoes_an_owner_answer(self) -> None:
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1).", worker_questions=[question(
            answered=True, answered_at="2026-12-09T02:00:00Z", answer="Answer to your question: (b) Hotel B")])
        rc, out = self.cli("reopen", f"{TASK}:q1")
        self.assertEqual(rc, 1)
        self.assertNotIn(f"q:{TASK}:q1", self.keys())


class CosClose(Base):
    """`inbox.py close`: the tablet Wireless debugging card stayed in Needs
    you after the Tab pass resolved it, and nothing but a steer, which continues the task, could close it."""

    def ledger_q(self, qid: str = "q1") -> dict:
        row = next(r for r in json.loads((Path(self.tmp) / "ledger.json").read_text(encoding="utf-8"))["tasks"]
                   if r["id"] == TASK)
        return next(q for q in row["worker_questions"] if q["id"] == qid)

    def test_closes_a_finished_tasks_question_with_no_worker(self) -> None:
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1).")
        self.assertIn(f"q:{TASK}:q1", self.keys())
        rc, out = self.cli("close", f"{TASK}:q1", "--reason", "the Tab pass resolved it")
        self.assertEqual((rc, out["results"]), (0, {f"{TASK}:q1": "closed"}))
        self.assertNotIn(f"q:{TASK}:q1", self.keys())
        q = self.ledger_q()
        self.assertEqual(q["closed_by"], "cos-close")
        self.assertEqual(q["answer"], "Closed by CoS: the Tab pass resolved it")
        self.assertEqual(self.inbox.sweep(apply=False)["questions"], [])
        # No steer, no continuation: the row is untouched but for the question.
        row = next(r for r in json.loads((Path(self.tmp) / "ledger.json").read_text(encoding="utf-8"))["tasks"]
                   if r["id"] == TASK)
        self.assertEqual((row["status"], row.get("pending_steers")), ("done", None))

    def test_refuses_a_running_task(self) -> None:
        self.add_task("Working.", status="active")
        rc, out = self.cli("close", f"{TASK}:q1", "--reason", "stale")
        self.assertEqual(rc, 1)
        self.assertIn("still waits", out["results"][f"{TASK}:q1"])
        self.assertFalse(self.ledger_q().get("answered"))

    def test_is_no_answer_for_the_other_questions_or_the_todo(self) -> None:
        import owner_action_capture
        later = question(id="q2", asked_at="2026-12-09T00:50:00Z", summary="Which Lyon restaurant to book")
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1) and the restaurant (q2).",
                      worker_questions=[later, question()])
        rc, _ = self.cli("close", f"{TASK}:q1", "--reason", "booked by hand")
        self.assertEqual(rc, 0)
        import inbox_closure
        row = next(r for r in self.inbox.ledger_rows() if r["id"] == TASK)
        self.assertEqual([q["id"] for q in inbox_closure.open_questions(row, inbox_closure.Ledger([row]))], ["q2"])
        self.assertFalse(owner_action_capture.owner_answered(self.ledger_q()))

    def test_reopen_brings_a_cos_close_back(self) -> None:
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1).")
        self.cli("close", f"{TASK}:q1", "--reason", "stale")
        rc, out = self.cli("reopen", f"{TASK}:q1")
        self.assertEqual((rc, out["results"]), (0, {f"{TASK}:q1": "reopened"}))
        self.assertIn(f"q:{TASK}:q1", self.keys())

    def test_no_went_with_default_card_after_a_cos_close(self) -> None:
        """Code review: a CoS close re-carded as "The worker went on with its default: change?", whose options would
        start work on a question that is already settled."""
        import inbox_more
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1).")
        self.cli("close", f"{TASK}:q1", "--reason", "booked by hand")
        self.assertFalse(inbox_more.went_default(self.ledger_q()))
        self.assertEqual([k for k in self.keys() if TASK in k], [])

    def test_reopen_leaves_a_cos_close_settled_since(self) -> None:
        """Code review: reopen must never bring back a question something later settled (here a steer)."""
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1).")
        self.cli("close", f"{TASK}:q1", "--reason", "stale")
        path = Path(self.tmp) / "ledger.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for row in data["tasks"]:
            if row["id"] == TASK:
                row["pending_steers"] = [{"queued_at": "2026-12-09T03:00:00Z", "text": "Go with (b)"}]
        path.write_text(json.dumps(data), encoding="utf-8")
        rc, _ = self.cli("reopen", f"{TASK}:q1")
        self.assertEqual(rc, 1)
        self.assertTrue(self.ledger_q().get("answered"))

    def test_unknown_and_already_closed(self) -> None:
        self.add_task("Follow-up: the owner picks the Lyon hotel (q1).")
        rc, out = self.cli("close", "rt-dddddddddd01:q1", "--reason", "x")
        self.assertEqual((rc, out["results"]["rt-dddddddddd01:q1"]), (1, "no such question"))
        self.cli("close", f"{TASK}:q1", "--reason", "x")
        rc, out = self.cli("close", f"{TASK}:q1", "--reason", "x")
        self.assertEqual(rc, 1)
        self.assertIn("already", out["results"][f"{TASK}:q1"])


class Titles(Base):
    def ruling(self, report: str) -> dict:
        return {"id": f"task:{TASK}", "kind": "ruling", "task_id": TASK, "workstream": "alpha",
                "updated_at": "2026-12-09T01:10:00Z", "report_markdown": report,
                "options": [{"label": "(a) Script export: you run one line", "reply": f"{TASK}: (a)"},
                            {"label": "(b) By hand: you add each item", "reply": f"{TASK}: (b)"},
                            {"label": "(c) Hold: share only two", "reply": f"{TASK}: (c)"}]}

    def test_title_is_the_question_never_a_report_sentence(self) -> None:
        tail = " Hold the weekly backup seal while the import file exists. Options: (a) Script export; (b) By hand; " \
               "(c) Hold. Lean: a because no agent sees a value."
        row = {"id": TASK, "workstream": "alpha", "worker_questions": [question(summary="How to move switchboard keys into the password manager")]}
        cases = (
            ("Plan written." + tail + " Follow-up: the owner picks how the keys move into the password manager (q1).", row,
             "How to move switchboard keys into the password manager"),
            ("Plan written." + tail + " Follow-up: the owner picks how the keys move into the password manager.",
             {"id": TASK, "workstream": "alpha"}, "Pick how the keys move into the password manager"),
            ("Which store should hold the keys? Options: (a) Script export; (b) By hand; (c) Hold. Lean: a.",
             {"id": TASK, "workstream": "alpha"}, "Which store should hold the keys?"),
            ("Plan written." + tail, {"id": TASK, "workstream": "alpha"}, "Script export, By hand or Hold?"),
        )
        # An answered question from earlier in the task never titles a later ruling (code review).
        old = {"id": TASK, "workstream": "alpha", "worker_questions": [question(answered=True)]}
        cases += (("Which store should hold the keys? Options: (a) Script export; (b) By hand. Lean: a.", old,
                   "Which store should hold the keys?"),)
        for report, task_row, want in cases:
            with self.subTest(want=want):
                self.assertEqual(self.inbox.decision_title(self.ruling(report), task_row), want)
                self.assertNotIn("backup seal", self.inbox.decision_title(self.ruling(report), task_row))


# CoS decisions (cos_decisions.py) are pinned in test_inbox.py, class CosDecisions, beside the other answer tests.


def transcript(path: Path, rows: list[tuple[str, str, str]]) -> None:
    lines = [json.dumps({"type": "summary"})]
    for n, (kind, at, text) in enumerate(rows):
        lines.append(json.dumps({"type": kind, "timestamp": at, "uuid": f"u{n}",
                                 "message": {"role": kind, "content": [{"type": "text", "text": text}]}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class AnsweredDecisionHidesChatAsk(Base):
    """The CV ask CoS wrote in chat came back beside the CV decision the owner had already answered on the
    phone, because only open decisions' labels hid it. Kept here: this file may mark a decision answered (rule 15)."""

    def test_answered_cos_decision_hides_its_chat_ask(self) -> None:
        import cos_decisions
        path = Path(self.tmp) / "cos.jsonl"
        os.environ["PHONE_COS_TRANSCRIPT"] = str(path)
        transcript(path, [("assistant", "2026-12-09T02:00:00Z",
                           "**CV comparison**\n> 1. **As built (lean):** keep.\n> 2. **Full wording:** halve gaps.\n"
                           "> 3. **Full wording, cut one bullet instead:** cut.")])
        self.assertEqual(len([i for i in self.inbox.needs_you(self.inbox.collect()) if i["kind"] == "cos_ask"]), 1)
        entry = cos_decisions.add("CV: which version?", ["As built: keep", "Full wording: halve gaps",
                                                         "Full wording, one bullet cut: cut"], lean="a")
        cos_decisions.mark_answered(entry["id"], "a", "phone-inbox")
        self.assertEqual([i for i in self.inbox.needs_you(self.inbox.collect()) if i["kind"] == "cos_ask"], [])


if __name__ == "__main__":
    unittest.main(verbosity=1)

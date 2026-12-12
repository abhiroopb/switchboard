#!/usr/bin/env python3
"""Pins the Inbox's one-section rule (inbox_cards.py).

A worker's question once vanished: not in Needs you, not in Done for you, and the owner could not redirect it. Cause: an unrelated CoS heads-up steer to the same task settled the question as "went
with default" (it left Needs you for a collapsed Done group), and the owner's later tap on (a) was delivered and then dropped
the card from every list.: "make sure bugs like the one I described don't happen".

Wrong impls these catch:
  * a question the worker continues on by default leaving Needs you while its task is live, or losing its options;
  * an answered question (from the phone, or typed in CoS) in no section, or without what was chosen and by whom;
  * a redirect on the answered card refused as "already answered", or the old card version still accepted;
  * a late or replayed answer (an older version, or the q: key after the card became a:) applied instead of refused
    and logged; an answer whose key names one task attaching to another task's card;
  * the task ending and the card vanishing instead of landing in Done for you;
  * a card that leaves every section with no answer, dismiss or task end not kept and not logged as an alert;
  * a card in two sections, or counts that disagree with the lists;
  * the exact Dec 11 sequence: question, unrelated steer, then the owner's (a): one card, in Done for you, chosen (a);
  * (code review) a change of q1's answer settling the task's newer q2; "Going with" aging out of Needs you while its
    task is live; an answered card that cannot be dismissed; an older open question under a newer one raising an
    ALERT; a refusal that carries card text to the phone.
Invented data only. Run: python3 system/scripts/test_inbox_cards.py
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
os.environ.setdefault("SWITCHBOARD_TEST_SANDBOX", "1")

from test_inbox_decisions import Base, TASK, question  # noqa: E402

HEADS_UP = "Heads-up from CoS: the owner wants nudges in the app later this week"
LISTS = {"needs_you": "asks", "done_for_you": "done", "dismissed": "dismissed", "todo": "todos"}


class Cards(Base):
    def setUp(self) -> None:
        super().setUp()
        import inbox_cards
        import inbox_server
        self.cards, self.srv = inbox_cards, inbox_server
        inbox_cards._last.update(generated_at="", pushed_at=0.0, saved_at=0.0)   # tests move the clock
        inbox_server._collect_cache.clear()
        with inbox_server._lock:
            inbox_server._jobs.clear()
        self.logs: list[str] = []
        self.inbox.log = self.logs.append

    def view(self) -> dict:
        return self.srv.inbox_view()

    def where(self, view: dict, qid: str = "q1") -> list[tuple[str, dict]]:
        cid = f"c:{TASK}:{qid}"
        out = []
        for section, name in LISTS.items():
            for item in view[name]:
                key = item["key"]
                if self.cards.card_id(key) == cid or key == f"k:{TASK}:{qid}":
                    out.append((section, item))
        return out

    def live(self, **q) -> None:
        self.add_task("Working on it.", status="active", finished_at=None, worker_questions=[question(**q)])

    def phone_answer(self, key: str, letter: str, label: str) -> None:
        item = self.srv.card_pool()[key]
        option = next(o for o in item["options"] if o["letter"] == letter)
        out = self.inbox.deliver(item, option["reply"], record_only=False, via="phone-inbox", label=f"{letter} · {label}")
        self.assertTrue(out["ok"], out)

    def assert_rule(self, view: dict) -> None:
        self.assertEqual(self.cards.check(view), [])
        for section, name in LISTS.items():
            self.assertEqual(view["counts"][section], len(view[name]), section)


class DefaultContinue(Cards):
    def test_going_with_default_stays_in_needs_you_with_its_options(self) -> None:
        self.live(answered=True, answered_at="2026-12-09T01:30:00Z", answer=HEADS_UP)
        view = self.view()
        [(section, card)] = self.where(view)
        self.assertEqual(section, "needs_you")
        self.assertEqual(card["group"], "defaulted")
        self.assertTrue(card["note"].startswith("Going with (a)"), card["note"])
        self.assertIn("change it", card["note"])
        self.assertEqual([o["letter"] for o in card["options"]], ["a", "b", "c"])
        self.assert_rule(view)

    def test_task_ending_moves_it_to_done_for_you(self) -> None:
        self.add_task("Booked Hotel A on its default.", status="done",
                      worker_questions=[question(answered=True, answered_at="2026-12-09T01:30:00Z", answer=HEADS_UP)])
        view = self.view()
        [(section, card)] = self.where(view)
        self.assertEqual(section, "done_for_you")
        self.assert_rule(view)

    def test_task_ending_while_open_never_loses_the_card(self) -> None:
        self.live()
        self.assertEqual(self.where(self.view())[0][0], "needs_you")
        # The task ends and its report asks nothing: the question settles and leaves Needs you.
        self.set_ledger(lambda d: [t.update(status="done", finished_at="2026-12-09T02:40:00Z",
                                            summary="Booked Hotel A on its default.")
                                   for t in d["tasks"] if t["id"] == TASK])
        view = self.view()
        [(section, card)] = self.where(view)
        self.assertEqual(section, "done_for_you")
        self.assertIn("ended before you answered", card["note"])
        self.assertFalse(any("ALERT" in line for line in self.logs))   # a task end is a reason, not an alert
        self.assert_rule(view)


class Answers(Cards):
    def test_phone_answer_lands_in_done_with_who_and_what(self) -> None:
        self.live()
        self.phone_answer(f"q:{TASK}:q1", "b", "Hotel B")
        view = self.view()
        [(section, card)] = self.where(view)
        self.assertEqual(section, "done_for_you")
        self.assertEqual((card["chosen"], card["answered_by"]), ("b", "owner"))
        self.assertIn("You chose (b) Hotel B, from the phone", card["note"])
        chosen = [o for o in card["options"] if o["chosen"]]
        self.assertEqual([o["letter"] for o in chosen], ["b"])
        self.assertTrue(chosen[0]["record_only"])            # tapping your own choice again starts nothing
        self.assert_rule(view)

    def test_redirect_on_the_answered_card(self) -> None:
        self.live()
        self.phone_answer(f"q:{TASK}:q1", "b", "Hotel B")
        first = self.where(self.view())[0][1]
        self.assertIs(self.srv.settled_or_live(first["key"], first["version"])["key"], first["key"])
        self.phone_answer(first["key"], "c", "Hotel C")
        view = self.view()
        [(section, card)] = self.where(view)
        self.assertEqual((section, card["chosen"]), ("done_for_you", "c"))
        self.assertNotEqual(card["version"], first["version"])
        # The old version is a replay now: refused and logged.
        self.assertIsNone(self.srv.settled_or_live(first["key"], first["version"]))
        self.assertTrue(any(f"answer refused for c:{TASK}:q1" in line for line in self.logs))

    def test_late_echo_of_the_open_card_is_refused_and_logged(self) -> None:
        self.live()
        open_card = self.srv.card_pool()[f"q:{TASK}:q1"]
        self.phone_answer(open_card["key"], "b", "Hotel B")
        self.srv._collect_cache.clear()
        self.assertIsNone(self.srv.settled_or_live(open_card["key"], open_card["version"]))
        self.assertTrue(any(f"answer refused for c:{TASK}:q1" in line for line in self.logs))
        self.assertIn("You already answered this", self.srv.refusal_text(open_card["key"]))

    def test_answer_typed_in_cos(self) -> None:
        steer = "Answer to your question: (c) Hotel C: quay, cheapest"
        self.live(answered=True, answered_at="2026-12-09T02:00:00Z", answer=steer)
        self.set_ledger(lambda d: [t.update(delivered_steers=[{"origin": "cos", "text": steer,
                                                                "delivered_at": "2026-12-09T02:00:00Z"}])
                                   for t in d["tasks"] if t["id"] == TASK])
        view = self.view()
        [(section, card)] = self.where(view)
        self.assertEqual((section, card["chosen"], card["answered_by"]), ("done_for_you", "c", "owner"))
        self.assertIn("in CoS", card["note"])
        self.assert_rule(view)

    def test_the_dec_11_sequence(self) -> None:
        # q1 asked; an unrelated steer settles it as "went with default"; the owner then answers (a).
        self.live(answered=True, answered_at="2026-12-09T01:30:00Z", answer=HEADS_UP)
        self.set_ledger(lambda d: [t.update(delivered_steers=[
            {"origin": "cos", "text": HEADS_UP, "delivered_at": "2026-12-09T01:30:00Z"}]) for t in d["tasks"] if t["id"] == TASK])
        self.assertEqual(self.where(self.view())[0][0], "needs_you")
        self.phone_answer(f"g:{TASK}:q1", "a", "Hotel A")
        view = self.view()
        [(section, card)] = self.where(view)
        self.assertEqual((section, card["chosen"]), ("done_for_you", "a"))
        self.assertTrue(card["options"])                      # still redirectable while the task is live
        self.assertFalse(any("ALERT" in line for line in self.logs))
        self.assert_rule(view)

    def test_key_naming_another_task_is_refused(self) -> None:
        self.assertTrue(self.cards.refusal("q:rt-cccccccccc01:q1", "v", {"task_id": "rt-dddddddddd01", "qid": "q1"}))
        self.assertEqual(self.cards.refusal("q:rt-cccccccccc01:q1", "v", {"task_id": TASK, "qid": "q1"}), "")


class Rule(Cards):
    def test_vanished_card_is_kept_and_alerted(self) -> None:
        self.live()
        self.assertEqual(self.where(self.view())[0][0], "needs_you")
        # The question disappears from the ledger with no answer, dismiss or task end: the Dec 11 shape of bug.
        self.set_ledger(lambda d: [t.update(worker_questions=[]) for t in d["tasks"] if t["id"] == TASK])
        view = self.view()
        [(section, card)] = self.where(view)
        self.assertEqual((section, card["group"]), ("done_for_you", "kept"))
        self.assertTrue(any("card ALERT" in line and f"c:{TASK}:q1" in line for line in self.logs))
        self.assertTrue(any(f"card c:{TASK}:q1" in line and "REPAIRED" in line for line in self.logs))
        self.assert_rule(view)

    def test_a_repair_pushes_once_with_fixed_text(self) -> None:
        import json as _json
        from unittest import mock
        push_root = Path(self.tmp) / "push"
        self.cards._last["pushed_at"] = 0.0
        with mock.patch.dict(os.environ, {"SWITCHBOARD_APP_PUSH_ROOT": str(push_root), "SWITCHBOARD_APP_PUSH": "on"}):
            self.live(summary="Switchboard test: private words that must not reach the phone")
            self.view()
            self.set_ledger(lambda d: [t.update(worker_questions=[]) for t in d["tasks"] if t["id"] == TASK])
            for _ in range(3):
                self.view()
            self.srv._collect_cache.clear()
            self.set_ledger(lambda d: [t["worker_questions"].append(question(id="q2", summary="Second"))
                                       for t in d["tasks"] if t["id"] == TASK])
            self.view()
            self.set_ledger(lambda d: [t.update(worker_questions=[]) for t in d["tasks"] if t["id"] == TASK])
            self.view()
        rows = [_json.loads(x) for x in (push_root / ".state" / "phone-push" / "app-events.jsonl").read_text(
            encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual(len(rows), 1, rows)            # one push per card, then at most one per 30 minutes
        self.assertEqual((rows[0]["kind"], rows[0]["title"]), ("inbox-repair", self.cards.REPAIR_PUSH["title"]))
        self.assertNotIn("private words", _json.dumps(rows))
        self.assertTrue(any("push held" in line for line in self.logs), self.logs)

    def test_dismiss_is_a_reason(self) -> None:
        self.live()
        self.view()
        self.inbox.swipe(f"q:{TASK}:q1", "dismiss")
        view = self.view()
        self.assertEqual([s for s, _ in self.where(view)], ["dismissed"])
        self.assertFalse(any("ALERT" in line for line in self.logs))

    def test_a_card_in_two_sections_is_kept_once(self) -> None:
        card = {"key": f"q:{TASK}:q1", "version": "v1"}
        view = {"asks": [card], "done": [dict(card, key=f"a:{TASK}:q1")], "dismissed": [], "todos": []}
        problems = self.cards.reconcile(view, {"at": self.inbox.now()})
        self.assertEqual(len(problems), 1)
        self.assertEqual((len(view["asks"]), len(view["done"])), (1, 0))
        self.assertEqual(self.cards.check(view), [])

    def test_every_card_moves_are_logged(self) -> None:
        self.live()
        self.view()
        self.assertTrue(any(f"card c:{TASK}:q1 new -> needs_you" in line for line in self.logs))
        self.phone_answer(f"q:{TASK}:q1", "b", "Hotel B")
        self.view()
        self.assertTrue(any(f"card c:{TASK}:q1 needs_you -> done_for_you: answered" in line for line in self.logs))

    def test_the_demo_inbox_obeys_the_rule(self) -> None:
        self.assert_rule(self.view())


class Review(Cards):
    def test_a_change_of_q1_never_answers_q2(self) -> None:
        import dispatch
        steer = "Answer to your question q1: (b) Hotel B"
        self.assertTrue(dispatch.re.match(r"^\s*Answer to your question (q\d+):", steer))
        self.live(answered=True, answered_at="2026-12-09T01:30:00Z", answer=HEADS_UP)
        self.set_ledger(lambda d: [t["worker_questions"].append(question(id="q2", summary="Which train to take"))
                                   for t in d["tasks"] if t["id"] == TASK])
        card = self.srv.card_pool()[f"g:{TASK}:q1"]
        reply = next(o for o in card["options"] if o["letter"] == "b")["reply"]
        self.assertTrue(reply.startswith("Answer to your question q1: (b)"), reply)
        calls = []
        orig = dispatch.ledger.locked_mutation
        payload = {"tasks": [{"id": TASK, "worker_questions": [question(id="q2")]}]}
        dispatch.ledger.locked_mutation = lambda fn: calls.append(fn(payload))
        try:
            dispatch.mark_worker_question_answered(TASK, reply)
        finally:
            dispatch.ledger.locked_mutation = orig
        self.assertFalse(payload["tasks"][0]["worker_questions"][0].get("answered"))   # q2 stays open
        self.assertEqual(calls, [None])

    def test_going_with_default_never_ages_out_while_live(self) -> None:
        self.live(answered=True, answered_at="2026-12-07T01:30:00Z", answer=HEADS_UP)   # two days ago
        view = self.view()
        [(section, card)] = self.where(view)
        self.assertEqual((section, card["group"]), ("needs_you", "defaulted"))
        self.assertTrue(card["options"])
        self.assertFalse(any("ALERT" in line for line in self.logs))

    def test_a_stopped_tasks_default_leaves_needs_you_and_ages_out(self) -> None:
        # Inbox cards over 20 days old once showed. A blocked
        # task's question that went with its default counted the task as live, so its "Going with" card never aged
        # out of Needs you. Live shape: asked Dec 5, settled Dec 9, task blocked since; now Dec 11.
        os.environ["INBOX_NOW"] = "2026-12-11T21:30:00Z"
        self.add_task("Blocked: needs the owner's signed-in Brave.", status="blocked", finished_at=None,
                      updated_at="2026-12-09T20:30:00Z",
                      worker_questions=[question(asked_at="2026-12-05T23:24:00Z", answered=True,
                                                 answered_at="2026-12-09T17:11:00Z", answer=HEADS_UP)])
        view = self.view()
        self.assertEqual(self.where(view), [])                         # not in Needs you, not kept in Done
        self.assertFalse(any("ALERT" in line for line in self.logs), self.logs)
        self.assert_rule(view)

    def test_a_stopped_tasks_fresh_default_moves_to_done(self) -> None:
        os.environ["INBOX_NOW"] = "2026-12-09T02:45:00Z"
        self.add_task("Blocked: waits on {{OWNER_FIRST}}.", status="blocked", finished_at=None,
                      worker_questions=[question(answered=True, answered_at="2026-12-09T01:30:00Z", answer=HEADS_UP)])
        view = self.view()
        [(section, card)] = self.where(view)
        self.assertEqual((section, card["group"]), ("done_for_you", "defaulted"))   # the worker is not carrying on
        self.assert_rule(view)

    def test_going_with_default_folds_after_a_week_even_while_live(self) -> None:
        os.environ["INBOX_NOW"] = "2026-12-20T02:45:00Z"
        self.live(answered=True, answered_at="2026-12-09T01:30:00Z", answer=HEADS_UP)
        view = self.view()
        self.assertEqual(self.where(view), [])
        self.assertFalse(any("ALERT" in line for line in self.logs), self.logs)

    def test_a_card_that_ages_out_after_showing_is_logged_not_kept(self) -> None:
        self.add_task("Blocked: waits on {{OWNER_FIRST}}.", status="blocked", finished_at=None,
                      worker_questions=[question(answered=True, answered_at="2026-12-09T01:30:00Z", answer=HEADS_UP)])
        self.assertEqual(self.where(self.view())[0][0], "done_for_you")
        os.environ["INBOX_NOW"] = "2026-12-10T03:00:00Z"                # past the 24 h window for a stopped task
        self.srv._collect_cache.clear()
        view = self.view()
        self.assertEqual(self.where(view), [])
        self.assertFalse(any("ALERT" in line for line in self.logs), self.logs)
        self.assertTrue(any(f"card c:{TASK}:q1" in line and "aged out" in line for line in self.logs), self.logs)

    def test_a_card_past_the_cap_is_logged_not_kept(self) -> None:
        # Code review: blocked tasks' cards now share the DEFAULTED_MAX cap; one cut by it is not a lost card.
        import inbox_more
        self.add_task("Blocked: waits on {{OWNER_FIRST}}.", status="blocked", finished_at=None,
                      worker_questions=[question(answered=True, answered_at="2026-12-09T01:30:00Z", answer=HEADS_UP)])
        self.assertEqual(self.where(self.view())[0][0], "done_for_you")
        old = inbox_more.DEFAULTED_MAX
        inbox_more.DEFAULTED_MAX = 0
        try:
            self.srv._collect_cache.clear()
            view = self.view()
        finally:
            inbox_more.DEFAULTED_MAX = old
        self.assertEqual(self.where(view), [])
        self.assertFalse(any("ALERT" in line for line in self.logs), self.logs)

    def test_an_answered_card_can_be_dismissed(self) -> None:
        self.live()
        self.phone_answer(f"q:{TASK}:q1", "b", "Hotel B")
        self.view()
        data = self.srv.collect_cached(wait=True)
        self.assertIn(f"a:{TASK}:q1", [i["key"] for i in data["items"] + data["done"] + data["answered"]])
        self.inbox.swipe(f"a:{TASK}:q1", "dismiss")
        view = self.view()
        self.assertEqual([s for s, _ in self.where(view)], ["dismissed"])
        self.assertFalse(any("ALERT" in line for line in self.logs))

    def test_an_older_open_question_folds_without_an_alert(self) -> None:
        self.live()
        self.view()
        self.set_ledger(lambda d: [t["worker_questions"].append(question(id="q2", summary="Which train to take",
                                                                          asked_at="2026-12-09T02:35:00Z"))
                                   for t in d["tasks"] if t["id"] == TASK])
        self.view()
        self.assertFalse(any("ALERT" in line for line in self.logs), self.logs)
        self.assertTrue(any(f"card c:{TASK}:q1" in line and "folded under a newer question" in line for line in self.logs))

    def test_a_snooze_is_logged_once(self) -> None:
        self.live()
        self.view()
        self.inbox.swipe(f"q:{TASK}:q1", "later")
        for _ in range(3):
            self.view()
        moves = [line for line in self.logs if f"card c:{TASK}:q1" in line and "-> later" in line]
        self.assertEqual(len(moves), 1, self.logs)
        self.assertIn("needs_you -> later", moves[0])

    def test_refusal_text_carries_no_card_text(self) -> None:
        self.live()
        self.phone_answer(f"q:{TASK}:q1", "b", "Hotel B")
        self.srv._collect_cache.clear()
        text = self.srv.refusal_text(f"q:{TASK}:q1")
        self.assertIn("You already answered this", text)
        self.assertNotIn("Hotel", text)


class Text(unittest.TestCase):
    def test_a_markdown_link_keeps_its_words(self) -> None:
        import inbox
        self.assertEqual(inbox.plain("Step two passed - [The note](https://example.com/n) more"),
                         "Step two passed - The note more")


class Sandbox(unittest.TestCase):
    def test_the_harness_bypass_needs_every_switch(self) -> None:
        import inbox_server as srv
        keys = ("SWITCHBOARD_TEST_SANDBOX", "INBOX_HOST", "INBOX_TEST_HTTP")
        saved = {k: os.environ.get(k) for k in keys}
        try:
            os.environ.update(SWITCHBOARD_TEST_SANDBOX="1", INBOX_HOST="127.0.0.1", INBOX_TEST_HTTP="1")
            self.assertEqual(srv.sandbox_http(), srv.TS_PORT != 8443)
            for k in keys:
                os.environ[k] = "0"
                self.assertFalse(srv.sandbox_http(), k)
                os.environ.update(SWITCHBOARD_TEST_SANDBOX="1", INBOX_HOST="127.0.0.1", INBOX_TEST_HTTP="1")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()

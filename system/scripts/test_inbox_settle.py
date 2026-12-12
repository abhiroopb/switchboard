#!/usr/bin/env python3
"""Answers given in the CoS chat close their Needs you cards.

Answers the owner gave in the CoS chat did not close the matching Needs you cards, so answered asks lingered (a trim
ruling answered "Make all the changes...", a VPN ask answered "Yes to the VPN. Let's do monthly"). A CoS message with
no options or question is not raised as a card (a "started Garden Plan" line became the title of the VPN ask under
it).

Wrong impls these catch: a steer that leaves the task's ruling or its linked chat ask open; a steer that closes the
owner's own follow-up step or another task's card; a chat
reply naming one option leaving the ask open, or a question naming both closing it; a multi-topic CoS reply titling
its ask with an earlier topic or linking it to that topic's task; an option-less message raised as a card.
Invented data only.

Run: python3 system/scripts/test_inbox_settle.py
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
os.environ.setdefault("SWITCHBOARD_TEST_SANDBOX", "1")

from test_inbox import Env  # noqa: E402

import inbox_more  # noqa: E402

TASK = "rt-aaaaaaaaaaa3"


def chat_ask(key: str, task: str) -> dict:
    return {"key": key, "kind": "cos_ask", "task_id": None, "linked_tasks": [task], "summary": "CoS asks: x"}


class Settle(Env):
    def items(self) -> list[dict]:
        return self.inbox.collect()["items"] + [chat_ask("c:00000000000000a1", TASK),
                                                 chat_ask("c:00000000000000a2", "rt-bbbbbbbbbbb1")]

    def test_steer_closes_the_tasks_ruling_and_linked_ask_only(self) -> None:
        items = self.items()
        ruling = next(i for i in items if i.get("kind") == "ruling" and i.get("task_id") == TASK)
        followup = next(i for i in items if i.get("kind") == "followup")
        closed = self.inbox.settle(task_id=TASK, items=items)
        self.assertCountEqual(closed, [ruling["key"], "c:00000000000000a1"])
        answered = self.inbox.answered_recently()
        self.assertIn(ruling["key"], answered)
        self.assertNotIn(followup["key"], answered)        # the owner's own step: a steer does not do it for them
        self.assertNotIn("c:00000000000000a2", answered)   # another task's ask
        self.assertEqual(self.inbox.settle(task_id=TASK, items=items), [])   # once only

    def test_closed_cards_leave_needs_you(self) -> None:
        ruling = next(i for i in self.inbox.collect()["items"] if i.get("kind") == "ruling")
        self.inbox.settle(task_id=ruling["task_id"])
        self.assertNotIn(ruling["key"], [i["key"] for i in self.inbox.collect()["items"]])

    def test_named_keys_close_any_kind(self) -> None:
        items = self.items()
        followup = next(i for i in items if i.get("kind") == "followup")
        closed = self.inbox.settle(keys=[followup["key"], "c:00000000000000a2", "c:ffffffffffffffff"], items=items)
        self.assertCountEqual(closed, [followup["key"], "c:00000000000000a2"])

    def test_steer_leaves_drafts_and_notices(self) -> None:
        items = [{"key": "f:task:" + TASK + ":d", "kind": "draft", "task_id": TASK},
                 {"key": "f:task:" + TASK + ":x", "kind": "failed", "task_id": TASK},
                 {"key": "f:task:" + TASK + ":g", "kind": "go", "task_id": TASK}]
        self.assertEqual(self.inbox.settle(task_id=TASK, items=items), ["f:task:" + TASK + ":g"])

    def test_nothing_named_closes_nothing(self) -> None:
        self.assertEqual(self.inbox.settle(items=self.items()), [])


TWO_TOPICS = """I've started 📁 Garden Plan (rt-cccccccccccc) as a new workstream. It tracks the beds.
- **The beds:** planted.

**⚙️ Remote Access: the best option is the add-on.** Nothing has been changed or bought.
- **Why:** it is cheap.

> 1. **Add-on first (lean):** you buy it, a worker sets it up.
> 2. **DNS only, now:** no purchase.
> 3. **Wait until later:** free but slow.
"""


class ChatAsks(unittest.TestCase):
    def test_ask_takes_its_own_topic(self) -> None:
        (ask,) = inbox_more.parse_asks(TWO_TOPICS)
        self.assertEqual(ask["headline"], "⚙️ Remote Access: the best option is the add-on.")
        self.assertNotIn("Garden Plan", ask["lead_md"] + ask["lead"])
        self.assertEqual(inbox_more.linked_tasks(ask["section"], [("⚙️ Remote Access", "rt-dddddddddddd")]),
                         ["rt-dddddddddddd"])

    def test_cut_ask_never_takes_the_lone_report(self) -> None:
        text = TWO_TOPICS.replace("⚙️ Remote Access", "⚙️ Some Other Name")
        (ask,) = inbox_more.parse_asks(text)
        self.assertTrue(ask["cut"])
        self.assertEqual(inbox_more.linked_tasks(ask["section"], [("📁 Garden Plan", "rt-cccccccccccd")],
                                                 lone_report=not ask["cut"]), [])

    def test_bold_link_or_code_is_no_topic(self) -> None:
        text = ("**⚙️ Remote Access: pick a plan.** Two ways.\n\n**[Pricing](https://example.com/p)** lists both.\n\n"
                "**`plan.json`** holds it.\n\n> 1. **Monthly:** a.\n> 2. **Annual:** b.\n")
        (ask,) = inbox_more.parse_asks(text)
        self.assertEqual(ask["headline"], "⚙️ Remote Access: pick a plan.")
        self.assertFalse(ask["cut"])

    def test_single_topic_keeps_its_headline(self) -> None:
        text = "**Pick a plan.** Two ways.\n\n**Note:** both are fine.\n\n> 1. **Monthly:** a.\n> 2. **Annual:** b.\n"
        (ask,) = inbox_more.parse_asks(text)
        self.assertEqual(ask["headline"], "Pick a plan.")

    def test_message_with_no_options_is_no_card(self) -> None:
        self.assertEqual(inbox_more.parse_asks("I've started 📁 Garden Plan as a new workstream.\n- **Door:** on."), [])
        self.assertEqual(inbox_more.parse_asks("Started it.\n\n> 1. **Only one:** nothing to pick."), [])

    def test_chat_reply_naming_one_option_closes_the_ask(self) -> None:
        ask = {"options": [{"label": "Monthly"}, {"label": "Annual"}]}
        self.assertTrue(inbox_more.named_one("Yes to the VPN. Let's do monthly", ask))
        self.assertFalse(inbox_more.named_one("monthly or annual?", ask))
        self.assertFalse(inbox_more.named_one("Let's think about monthly vs annual", ask))
        self.assertFalse(inbox_more.named_one("bi-monthly reports are fine", ask))
        # Code review: negations and passing mentions are not picks.
        self.assertFalse(inbox_more.named_one("Not monthly, too pricey", ask))
        self.assertFalse(inbox_more.named_one("don't do annual", ask))
        self.assertFalse(inbox_more.named_one("Remind me about the annual review later", ask))
        self.assertTrue(inbox_more.named_one("Go with annual please", ask))
        pause = {"options": [{"label": "Pause"}, {"label": "Keep going"}]}
        self.assertFalse(inbox_more.named_one("pause the nest cameras worker for now", pause))
        self.assertTrue(inbox_more.named_one("Keep going.", pause))

    def test_cos_asks_closes_on_a_named_reply(self) -> None:
        def row(kind: str, text: str, at: str, uuid: str) -> dict:
            content = [{"type": "text", "text": text}] if kind == "assistant" else text
            return {"type": kind, "timestamp": at, "uuid": uuid, "message": {"role": kind, "content": content}}
        ask = "**Plan?**\n\n> 1. **Monthly (lean):** a.\n> 2. **Annual:** b.\n"
        at = inbox_more.inbox.parse_time("2026-12-12T15:00:00Z")
        rows = [row("assistant", ask, "2026-12-12T14:00:00Z", "u1")]
        self.assertEqual(len(inbox_more.cos_asks(at, [], set(), rows=rows)), 1)
        rows.append(row("user", "Yes to the VPN. Let's do monthly", "2026-12-12T14:05:00Z", "u2"))
        self.assertEqual(inbox_more.cos_asks(at, [], set(), rows=rows), [])


if __name__ == "__main__":
    unittest.main()

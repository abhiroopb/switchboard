#!/usr/bin/env python3
"""Truthful delivery and time order for phone messages to CoS (Switchboard Remote 1.5.3).

Two messages CoS answered were marked "CoS did not confirm this one", one marked Delivered never reached CoS, and the three sat pinned under
every CoS reply that came after them. These tests cover the server side:

- A message is "delivered" only once its text is in the CoS transcript: a user turn, or Claude Code's queue entry
  for a message typed while CoS is mid-turn (the common case), spilled long messages included.
- A message missing after typing is retried once, only while CoS is idle and only if no copy landed, so nothing is
  ever sent twice; otherwise it says "not in CoS".
- A send that fails mid-way never stays "sending" (that row read Delivered for 20 minutes while later ones passed it).
- A resend makes the missed copy history, not a warning.
- The chat is sorted by time: a phone message sits at the time it was sent, both for 1.5.3 (with its state) and for
  older apps (missing ones only, the note in the text).

Run: python3 system/scripts/test_cos_delivery.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import test_phone_console as tpc  # noqa: E402


_n = iter(range(10**6))


def iso(seconds_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Delivery(tpc.Base):
    def setUp(self) -> None:
        super().setUp()
        self.rows: list[dict] = []
        self.write_transcript(tpc.COS_SESSION, [])

    # --- helpers -------------------------------------------------------------------------------------------------

    def sends(self) -> list[str]:
        path = self.pc.root() / "phone-sends.jsonl"
        return [json.loads(x)["text"] for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def cos(self, *rows: dict) -> None:
        """Append transcript lines to the CoS session."""
        self.rows.extend(rows)
        self.write_transcript(tpc.COS_SESSION, self.rows)
        self.pc._tail_cache.clear()
        self.pc._turns_cache.clear()
        self.pc._path_turns.clear()

    def user(self, text: str, ago: float) -> dict:
        return tpc.line("user", text, uuid=f"u-{next(_n)}", timestamp=iso(ago))

    def reply(self, text: str, ago: float) -> dict:
        return tpc.line("assistant", [{"type": "text", "text": text}], mid=f"m-{next(_n)}",
                        uuid=f"a-{next(_n)}", timestamp=iso(ago))

    def tool(self, ago: float) -> dict:
        """A tool call and its result inside a running turn: what separates CoS's replies in a long turn."""
        return tpc.line("user", [{"type": "tool_result", "content": "ok"}], uuid=f"t-{next(_n)}",
                        timestamp=iso(ago))

    def enqueue(self, text: str, ago: float) -> dict:
        """What Claude Code writes when a message is submitted while a turn runs."""
        return {"type": "queue-operation", "operation": "enqueue", "timestamp": iso(ago), "content": text}

    def queued_command(self, text: str, ago: float) -> dict:
        return {"type": "attachment", "uuid": f"q-{next(_n)}", "timestamp": iso(ago),
                "attachment": {"type": "queued_command", "prompt": text}}

    def outbox(self, *rows: dict) -> None:
        self.pc._save_outbox([{"tries": 1, **r} for r in rows])

    def states(self) -> dict[str, str]:
        return {r["id"]: r["state"] for r in self.pc._outbox()}

    def backdate(self, row_id: str, seconds: float) -> None:
        rows = self.pc._outbox()
        for r in rows:
            if r["id"] == row_id:
                r["at"] = iso(seconds)
                if r.get("typed_at"):
                    r["typed_at"] = iso(seconds - 1)
        self.pc._save_outbox(rows)

    def only_row(self) -> dict:
        rows = self.pc._outbox()
        self.assertEqual(len(rows), 1)
        return rows[0]

    # --- proof -----------------------------------------------------------------------------------------------------

    def test_typed_is_not_delivered_until_the_transcript_has_it(self) -> None:
        self.assertEqual(self.pc.send_to_cos("ship the fix")["state"], "typed")
        self.assertEqual(self.pc.prove_outbox(cos_idle=True)["delivered"], 0)
        self.assertEqual(self.only_row()["state"], "typed")
        self.cos(self.user("ship the fix", 0))
        self.assertEqual(self.pc.prove_outbox(cos_idle=True)["delivered"], 1)
        row = self.only_row()
        self.assertEqual(row["state"], "delivered")
        self.assertTrue(row["proven_at"])

    def test_message_sent_while_cos_is_mid_turn_is_proven_by_the_queue_entry(self) -> None:
        """The common case: CoS was in long turns. Claude Code records a message typed during a turn as a
        queue entry at once; the user turn only comes when the turn ends."""
        self.cos(self.user("Can you fix the cos tab?", 30), self.reply("Looking.", 20))
        self.assertEqual(self.pc.send_to_cos("Let's go through each decision 1 by 1")["state"], "typed")
        self.cos(self.enqueue("Let's go through each decision 1 by 1", 0))
        self.pc.prove_outbox(cos_idle=False)
        self.assertEqual(self.only_row()["state"], "delivered")

    def test_queued_command_attachment_and_spilled_long_message_count(self) -> None:
        long = "Plan for tomorrow: " + "pack the bags and check the train times. " * 40
        self.pc.send_to_cos(long)
        spilled = long[:200] + " … [full message, 1700 characters: C:\\Users\\x\\.switchboard\\messages\\wmux-1.md: read]"
        self.cos(self.queued_command(spilled, 0))
        self.pc.prove_outbox(cos_idle=False)
        self.assertEqual(self.only_row()["state"], "delivered")

    def test_a_long_paste_wrapped_in_pasted_content_tags_counts_and_is_never_retyped(self) -> None:
        """Claude Code wraps a long paste as <pasted_content id="…">…</pasted_content id="…">. A 951-character
        message landed, read as missing, and was typed again two minutes later."""
        long = "Unlock once now do this for me. \u23ce Remove the pricing rule. " + "Keep it as is. " * 60
        self.pc.send_to_cos(long)
        row_id = self.only_row()["id"]
        self.cos(self.user(f'\n\n<pasted_content id="46c5">\n{long}\n</pasted_content id="46c5">\n', 0))
        self.backdate(row_id, self.pc.PROOF_WAIT_S + 5)
        self.cos()
        self.assertEqual(self.pc.prove_outbox(cos_idle=True)["retry"], 0)
        self.assertEqual(self.only_row()["state"], "delivered")
        self.assertEqual(self.pc.flush_outbox(), 0)
        self.assertEqual(len(self.sends()), 1)

    def test_a_short_message_needs_the_exact_text(self) -> None:
        self.pc.send_to_cos("ok")
        self.cos(self.user("ok, and also the other thing", 0))
        self.pc.prove_outbox(cos_idle=False)
        self.assertEqual(self.only_row()["state"], "typed")

    def test_a_line_from_before_the_message_proves_nothing(self) -> None:
        self.cos(self.user("status?", 600))
        self.pc.send_to_cos("status?")
        self.pc.prove_outbox(cos_idle=False)
        self.assertEqual(self.only_row()["state"], "typed")

    def test_the_guards_unsure_answer_is_settled_by_the_transcript(self) -> None:
        """8:05 and 8:14 PM: the guard timed out and the app said "CoS did not confirm", though CoS answered."""
        os.environ["PHONE_SEND_UNSURE"] = "1"
        try:
            self.assertEqual(self.pc.send_to_cos("How do I open the file?")["state"], "checking")
        finally:
            os.environ.pop("PHONE_SEND_UNSURE")
        self.cos(self.user("How do I open the file?", 0))
        self.pc.prove_outbox(cos_idle=True)
        self.assertEqual(self.only_row()["state"], "delivered")
        self.assertEqual(self.sends(), [])

    # --- retry, never twice ---------------------------------------------------------------------------------------

    def test_missing_message_is_retried_once_only_when_cos_is_idle(self) -> None:
        self.pc.send_to_cos("one by one please")
        row_id = self.only_row()["id"]
        self.backdate(row_id, self.pc.PROOF_WAIT_S + 5)
        # CoS busy: never retyped (the guard would hold it anyway, and a queued copy may still show).
        self.assertEqual(self.pc.prove_outbox(cos_idle=False)["retry"], 0)
        self.assertEqual(self.only_row()["state"], "typed")
        # CoS state unknown: wait.
        self.assertEqual(self.pc.prove_outbox(cos_idle=None)["retry"], 0)
        # Idle, and not in the transcript: queued once more, then typed again.
        self.assertEqual(self.pc.prove_outbox(cos_idle=True)["retry"], 1)
        self.assertEqual(self.only_row()["state"], "queued")
        self.assertEqual(self.pc.flush_outbox(), 1)
        self.assertEqual(self.sends(), ["one by one please", "one by one please"])
        # Still missing after the second try: the app says so; no third send.
        self.backdate(row_id, self.pc.PROOF_WAIT_S + 5)
        self.assertEqual(self.pc.prove_outbox(cos_idle=True)["missing"], 1)
        self.assertEqual(self.only_row()["state"], "unconfirmed")
        self.assertEqual(self.pc.flush_outbox(), 0)
        self.assertEqual(len(self.sends()), 2)

    def test_landed_message_is_never_retried(self) -> None:
        self.pc.send_to_cos("land once")
        self.backdate(self.only_row()["id"], self.pc.PROOF_WAIT_S + 5)
        self.cos(self.enqueue("land once", 0))
        self.assertEqual(self.pc.prove_outbox(cos_idle=True), {"delivered": 1, "retry": 0, "missing": 0,
                                                                "superseded": 0})
        self.assertEqual(self.pc.flush_outbox(), 0)
        self.assertEqual(self.sends(), ["land once"])

    def test_old_missing_message_is_not_retried_on_its_own(self) -> None:
        self.pc.send_to_cos("from an hour ago")
        self.backdate(self.only_row()["id"], self.pc.RETRY_FRESH_S + 60)
        self.assertEqual(self.pc.prove_outbox(cos_idle=True)["missing"], 1)
        self.assertEqual(self.only_row()["state"], "unconfirmed")

    def test_unconfirmed_row_that_later_shows_turns_delivered(self) -> None:
        self.outbox({"id": "late", "text": "late but there", "state": "unconfirmed", "at": iso(300)})
        self.cos(self.user("late but there", 200))
        self.pc.prove_outbox(cos_idle=True)
        self.assertEqual(self.states(), {"late": "delivered"})

    def test_a_repeated_short_message_is_not_proven_by_the_earlier_copy(self) -> None:
        """Code review: "yes" lands, then "yes" again 60 s later does not. The second must not borrow the first line."""
        self.outbox({"id": "a", "text": "yes", "state": "typed", "at": iso(62), "typed_at": iso(61)},
                    {"id": "b", "text": "yes", "state": "typed", "at": iso(2), "typed_at": iso(1)})
        self.cos(self.user("yes", 58))
        self.pc.prove_outbox(cos_idle=True)
        self.assertEqual(self.states(), {"a": "delivered", "b": "typed"})
        self.pc.prove_outbox(cos_idle=True)   # the proven row keeps its own line on every pass
        self.assertEqual(self.states(), {"a": "delivered", "b": "typed"})

    def test_one_queued_message_writes_two_lines_but_proves_one_row(self) -> None:
        """Code review: a message typed mid-turn writes an enqueue and a queued_command with the same text."""
        self.outbox({"id": "a", "text": "go ahead", "state": "typed", "at": iso(30), "typed_at": iso(29)},
                    {"id": "b", "text": "go ahead", "state": "typed", "at": iso(20), "typed_at": iso(19)})
        self.cos(self.enqueue("go ahead", 25), self.queued_command("go ahead", 23))
        self.pc.prove_outbox(cos_idle=False)
        self.assertEqual(sorted(self.states().values()), ["delivered", "typed"])

    def test_a_retry_whose_first_copy_lands_before_it_is_typed_is_not_sent(self) -> None:
        """Code review: the text sat in the box, the row was queued for a retry, the owner pressed Enter by hand."""
        self.pc.send_to_cos("one by one please")
        row_id = self.only_row()["id"]
        self.backdate(row_id, self.pc.PROOF_WAIT_S + 5)
        self.assertEqual(self.pc.prove_outbox(cos_idle=True)["retry"], 1)
        self.cos(self.user("one by one please", 0))
        self.assertEqual(self.pc.flush_outbox(), 0)
        self.assertEqual(self.sends(), ["one by one please"])
        self.assertEqual(self.only_row()["state"], "delivered")

    def test_a_restart_during_a_retry_waits_afresh(self) -> None:
        """Code review: a row retyped after a restart kept the first attempt's time and went missing at once."""
        self.outbox({"id": "r", "text": "retry me", "state": "sending", "at": iso(200), "typed_at": iso(190),
                     "sending_at": iso(1), "retries": 1})
        self.assertEqual(self.pc.settle_sending(), 1)
        self.assertEqual(self.pc.prove_outbox(cos_idle=True)["missing"], 0)
        self.assertEqual(self.states(), {"r": "checking"})

    # --- a send that dies --------------------------------------------------------------------------------------------

    def test_an_error_while_typing_never_leaves_the_row_sending(self) -> None:
        """9:09 PM: the row stayed "sending" for 20 minutes (read as Delivered) and later messages went ahead."""
        with mock.patch.object(self.pc, "_type_into_cos", side_effect=OSError("pipe")):
            self.assertEqual(self.pc.send_to_cos("Let's go through each decision 1 by 1")["state"], "checking")
        self.assertEqual(self.pc.send_to_cos("next one")["state"], "typed")
        self.assertEqual(self.sends(), ["next one"])

    def test_finding_the_cos_tab_failing_holds_the_message(self) -> None:
        os.environ.pop("PHONE_SEND_DRY", None)
        os.environ.pop("SWITCHBOARD_TEST_SANDBOX", None)
        try:
            with mock.patch.object(self.pc, "cos_target", side_effect=TimeoutError("wmux")):
                self.assertEqual(self.pc._type_into_cos("x"), "held")
            import bounded_run
            with mock.patch.object(self.pc, "cos_target", return_value={"ref": "workspace:1"}), \
                    mock.patch.object(bounded_run, "run_status", side_effect=OSError("spawn")):
                self.assertEqual(self.pc._type_into_cos("x"), "unconfirmed")
        finally:
            os.environ["PHONE_SEND_DRY"] = "1"
            os.environ["SWITCHBOARD_TEST_SANDBOX"] = "1"

    def test_stale_sending_row_is_checked_and_does_not_block(self) -> None:
        self.outbox({"id": "stuck", "text": "stuck one", "state": "sending", "at": iso(400), "sending_at": iso(399)},
                    {"id": "later", "text": "later one", "state": "queued", "at": iso(10)})
        self.pc.prove_outbox(cos_idle=False)
        self.assertEqual(self.states()["stuck"], "checking")
        # A row being typed right now is left alone.
        self.outbox({"id": "live", "text": "typing now", "state": "sending", "at": iso(400), "sending_at": iso(399)})
        self.pc._typing_lock.acquire()
        try:
            self.pc.prove_outbox(cos_idle=False)
        finally:
            self.pc._typing_lock.release()
        self.assertEqual(self.states()["live"], "sending")

    # --- resends ------------------------------------------------------------------------------------------------------

    def test_a_resend_proves_itself_not_the_copy_it_replaced(self) -> None:
        """8:05 PM missed, 8:16 PM resent and answered: one transcript line proves only the resend, and the missed
        copy is history (no warning, no retry)."""
        self.outbox({"id": "first", "text": "I want the 20% check in syncback", "state": "unconfirmed", "at": iso(900)},
                    {"id": "again", "text": "I want the 20% check in syncback", "state": "typed", "at": iso(240),
                     "typed_at": iso(230)})
        self.cos(self.user("I want the 20% check in syncback", 232))
        counts = self.pc.prove_outbox(cos_idle=True)
        self.assertEqual(self.states(), {"first": "superseded", "again": "delivered"})
        self.assertEqual(counts["retry"], 0)
        self.assertEqual([r["id"] for r in self.pc.outbox_view(timeline=True)], ["again"])
        self.assertFalse([t for t in self.pc.cos_view(activity=True, timeline=True)["turns"]
                          if t["id"].startswith("ob-")])

    # --- time order ---------------------------------------------------------------------------------------------------

    def tonight(self) -> None:
        """Tonight's shape: a missed 8:05-style message, then CoS replies that came after it."""
        self.outbox({"id": "missed", "text": "Let's go through each decision 1 by 1", "state": "unconfirmed",
                     "at": iso(1100)},
                    {"id": "waiting", "text": "and the inbox too", "state": "queued", "at": iso(5)})
        self.cos(self.user("Looks like there are a lot of decisions", 1200),
                 self.reply("Checking the inbox.", 1150), self.tool(1149),
                 self.reply("Two more decisions came in.", 600), self.tool(599),
                 self.reply("The CoS tab fix is now running.", 60))

    def test_timeline_places_phone_messages_at_their_own_time(self) -> None:
        self.tonight()
        view = self.pc.cos_view(activity=True, timeline=True)
        texts = [(t["role"], t["text"], t.get("pending", "")) for t in view["turns"]]
        self.assertEqual(texts, [
            ("user", "Looks like there are a lot of decisions", ""),
            ("assistant", "Checking the inbox.", ""),
            ("user", "Let's go through each decision 1 by 1", "unconfirmed"),
            ("assistant", "Two more decisions came in.", ""),
            ("assistant", "The CoS tab fix is now running.", ""),
            ("user", "and the inbox too", "queued"),
        ])
        missed = next(t for t in view["turns"] if t.get("pending") == "unconfirmed")
        self.assertEqual((missed["id"], missed["outbox_id"]), ("ob-missed", "missed"))
        self.assertEqual(sorted(r["state"] for r in view["outbox"]), ["queued", "unconfirmed"])

    def test_older_apps_get_missing_messages_in_place_with_the_note_in_the_text(self) -> None:
        self.tonight()
        view = self.pc.cos_view(activity=True)
        roles = [(t["role"], t["text"].split("\n")[0]) for t in view["turns"]]
        self.assertEqual(roles[2], ("user", "Let's go through each decision 1 by 1"))
        self.assertIn("Not in CoS", view["turns"][2]["text"])
        self.assertEqual(roles[-1], ("assistant", "The CoS tab fix is now running."))
        # The 1.5.2 app draws outbox rows under every turn: a missing one is no longer among them.
        self.assertEqual([r["state"] for r in view["outbox"]], ["queued"])

    def test_delivered_message_shows_once(self) -> None:
        self.pc.send_to_cos("show me once")
        self.cos(self.user("show me once", 0))
        turns = self.pc.cos_view(activity=True, timeline=True)["turns"]
        self.assertEqual([t["text"] for t in turns].count("show me once"), 1)
        self.assertFalse([t for t in turns if t.get("pending")])

    def test_older_page_keeps_phone_messages_in_place(self) -> None:
        self.tonight()
        first = self.pc.cos_view(activity=True, timeline=True)["turns"]
        before = first[3]["id"]
        older = self.pc.cos_older(before, timeline=True)["turns"]
        self.assertEqual([t.get("pending", "") for t in older], ["", "", "unconfirmed"])

    # --- the flusher loop ---------------------------------------------------------------------------------------------

    def test_sends_during_a_running_turn_keep_their_order(self) -> None:
        """CoS mid-turn: the guard holds everything; when the turn ends the messages go in, in order."""
        os.environ["PHONE_SEND_BUSY"] = "1"
        try:
            for text in ("first", "second", "third"):
                self.assertEqual(self.pc.send_to_cos(text)["state"], "queued")
        finally:
            os.environ.pop("PHONE_SEND_BUSY")
        self.assertEqual(self.pc.flush_outbox(), 3)
        self.assertEqual(self.sends(), ["first", "second", "third"])
        self.cos(*(self.user(t, 0) for t in ("first", "second", "third")))
        self.pc.prove_outbox(cos_idle=True)
        self.assertEqual(sorted(self.states().values()), ["delivered"] * 3)

    def test_concurrent_send_while_typing_is_never_lost(self) -> None:
        gate = threading.Event()
        real = self.pc._type_into_cos

        def slow(text: str) -> str:
            gate.wait(5)
            return real(text)
        with mock.patch.object(self.pc, "_type_into_cos", side_effect=slow):
            first = threading.Thread(target=self.pc.send_to_cos, args=("while busy 1",))
            first.start()
            time.sleep(0.2)
            self.assertEqual(self.pc.send_to_cos("while busy 2")["state"], "queued")
            gate.set()
            first.join(5)
        self.pc.flush_outbox()
        self.assertEqual(self.sends(), ["while busy 1", "while busy 2"])


if __name__ == "__main__":
    unittest.main()

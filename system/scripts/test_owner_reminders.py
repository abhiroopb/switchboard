#!/usr/bin/env python3
"""Tests for owner_reminders.py: the owner's dated to-dos as Switchboard pushes, in the owner's current zone, never twice.

Reminders go on the day, a few hours before (or, for an all-day item, the day before), in the zone the owner is in.
Everything runs in a temp folder: its own to-do list, ledger, push events and zone report.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import owner_reminders as rem  # noqa: E402
import owner_time  # noqa: E402

UTC = timezone.utc


def pt(day: int, hour: int, minute: int = 0, month: int = 12) -> datetime:
    """A Pacific wall time in Dec 2026 (PST, UTC-8) as UTC."""
    return datetime(2026, month, day, hour, minute, tzinfo=UTC) + timedelta(hours=8)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="owner-reminders-"))
        self.saved = dict(os.environ)
        os.environ.update(
            SWITCHBOARD_TEST_SANDBOX="1", SWITCHBOARD_HOME_TZ="America/Los_Angeles",   # these cases are written for a Pacific home
            SWITCHBOARD_OWNER_REMINDERS_TODO=str(self.tmp / "todo.json"),
            SWITCHBOARD_OWNER_REMINDERS_STATE=str(self.tmp / "reminders.json"), SWITCHBOARD_APP_PUSH_ROOT=str(self.tmp),
            SWITCHBOARD_OWNER_ZONE_FILE=str(self.tmp / "zone.json"), SWITCHBOARD_PHONE_PUSH_QUIET="22-7", SWITCHBOARD_APP_PUSH="on",
            SWITCHBOARD_OWNER_REMINDERS="on", SWITCHBOARD_TZ="", INBOX_DRY_RUN="0")
        self.items: list[dict] = []

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def todo(self, title: str, due: str, *, priority: str = "P1", due_time: str | None = None,
             due_tz: str | None = None, remind: bool = True, **extra) -> dict:
        item = {"id": f"id-{len(self.items):04d}-{title[:6].replace(' ', '-')}", "title": title, "priority": priority,
                "status": "open", "due": due, "remind": remind, **extra}
        if due_time:
            item["due_time"] = due_time
            item["due_tz"] = due_tz or "America/Los_Angeles"
        self.items.append(item)
        (self.tmp / "todo.json").write_text(json.dumps({"items": self.items}), encoding="utf-8")
        return item

    def events(self) -> list[dict]:
        path = self.tmp / ".state" / "phone-push" / "app-events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def tick(self, moment: datetime) -> dict:
        return rem.tick(now=moment)


class AllDay(Base):
    def test_evening_before_then_morning_of_in_pt_never_twice(self) -> None:
        self.todo("Submit the arrival card", "2026-12-17")
        self.assertEqual(self.tick(pt(16, 17, 55))["sent"], [])
        out = self.tick(pt(16, 18, 5))
        self.assertEqual([s["kind"] for s in out["sent"]], ["evening"])
        self.assertEqual(self.tick(pt(16, 18, 15))["sent"], [], "the same reminder never goes twice")
        out = self.tick(pt(17, 9, 2))
        self.assertEqual([s["kind"] for s in out["sent"]], ["morning"])
        ev = self.events()
        self.assertEqual([e["kind"] for e in ev], ["reminder", "reminder"])
        self.assertEqual(ev[0]["title"], "⏰ Submit the arrival card")
        self.assertEqual(ev[0]["body"], "Due tomorrow, all day")
        self.assertEqual(ev[1]["body"], "Due today, all day")
        self.assertEqual(ev[0]["priority"], "high", "a tap opens the Inbox tab behind the lock")

    def test_not_marked_remind_or_done_never_fires(self) -> None:
        self.todo("Plain to-do", "2026-12-17", remind=False)
        done = self.todo("Done already", "2026-12-17")
        done["status"] = "done"
        (self.tmp / "todo.json").write_text(json.dumps({"items": self.items}), encoding="utf-8")
        self.assertEqual(self.tick(pt(17, 9, 5))["sent"], [])

    def test_laptop_asleep_through_a_reminder_skips_it(self) -> None:
        self.todo("Book the hotel", "2026-12-31")
        out = self.tick(pt(30, 23, 59) + timedelta(hours=1))   # 1 AM Dec 31: the evening one is 7 hours late
        self.assertEqual(out["sent"], [])
        self.assertEqual(self.events(), [])
        self.assertEqual([s["kind"] for s in self.tick(pt(31, 9, 0))["sent"]], ["morning"])

    def test_late_morning_supersedes_the_evening(self) -> None:
        self.todo("Prep for the call", "2026-12-28")
        out = self.tick(pt(28, 9, 1))   # first tick after both: only the newest goes
        self.assertEqual([s["kind"] for s in out["sent"]], ["morning"])
        state = json.loads((self.tmp / "reminders.json").read_text(encoding="utf-8"))
        self.assertIn("superseded", [r["status"] for r in state["sent"].values()])


class Timed(Base):
    def test_three_hours_before_then_at_the_time(self) -> None:
        self.todo("Plug in the drive", "2026-12-10", due_time="16:30")
        self.assertEqual(self.tick(pt(10, 13, 20))["sent"], [])
        self.assertEqual([s["kind"] for s in self.tick(pt(10, 13, 31))["sent"]], ["before"])
        self.assertEqual([s["kind"] for s in self.tick(pt(10, 16, 31))["sent"]], ["at"])
        bodies = [e["body"] for e in self.events()]
        self.assertEqual(bodies, ["In about 3 hours, at 4:30 PM PT", "Due now: 4:30 PM PT"])

    def test_quiet_hours_hold_a_p2_but_not_an_at_time_p1(self) -> None:
        self.todo("Late P1", "2026-12-10", due_time="23:30", priority="P1")
        self.todo("Late P2", "2026-12-10", due_time="23:30", priority="P2")
        out = self.tick(pt(10, 23, 31))
        self.assertEqual(len(out["sent"]), 1, "only the P1 at-time reminder sounds in quiet hours")
        self.assertEqual(self.events()[-1]["title"], "⏰ Late P1")
        # The P2's at-time reminder waits for 7 AM, which is after its card window: it is missed, never sent late.
        self.assertEqual(self.tick(pt(11, 7, 1))["sent"], [])

    def test_before_reminder_in_quiet_hours_waits_for_morning(self) -> None:
        self.todo("Early flight check", "2026-12-11", due_time="08:00", priority="P2")
        self.assertEqual(self.tick(pt(11, 5, 1))["sent"], [], "5 AM is quiet")
        self.assertEqual([s["kind"] for s in self.tick(pt(11, 7, 1))["sent"]], ["before"])
        self.assertEqual(self.events()[-1]["body"], "In about 1 hour, at 8:00 AM PT")


class Zone(Base):
    def report(self, zone: str, at: datetime) -> None:
        self.assertIn(owner_time.record_report(zone, "Phone", now=at)["result"], ("changed", "recorded"))

    def test_hong_kong_evening_and_morning(self) -> None:
        # 6 PM Dec 22 in Hong Kong is 2 AM Dec 22 PT: in PT nothing would be due yet.
        self.todo("Send the quarterly report", "2026-12-23")
        self.report("Asia/Hong_Kong", pt(21, 20))
        hk_evening = datetime(2026, 12, 22, 10, 5, tzinfo=UTC)   # 6:05 PM Dec 22 in Hong Kong
        self.report("Asia/Hong_Kong", hk_evening - timedelta(minutes=30))
        self.assertEqual([s["kind"] for s in self.tick(hk_evening)["sent"]], ["evening"])
        self.assertEqual(self.events()[-1]["body"], "Due tomorrow, all day (HKT)")
        hk_morning = datetime(2026, 12, 23, 1, 2, tzinfo=UTC)   # 9:02 AM Dec 23 in Hong Kong
        self.report("Asia/Hong_Kong", hk_morning - timedelta(minutes=30))
        self.assertEqual([s["kind"] for s in self.tick(hk_morning)["sent"]], ["morning"])

    def test_a_timed_item_keeps_its_real_instant_and_shows_both_zones(self) -> None:
        self.todo("Call at home time", "2026-12-21", due_time="09:00", due_tz="America/Los_Angeles")
        moment = pt(21, 9, 1)
        self.report("Asia/Hong_Kong", moment - timedelta(hours=1))
        out = self.tick(moment)
        self.assertEqual([s["kind"] for s in out["sent"]], ["at"])
        self.assertEqual(self.events()[-1]["body"], "Due now: 1:00 AM HKT (9:00 AM PT Mon)")

    def test_reminder_from_perth(self) -> None:
        # A Pacific-time item (Wed Dec 23, 8:00 AM PT) while the owner is in Perth. The
        # 3-hours-before reminder goes at 9 PM Perth (5 AM PT); the at-time one at 12 AM Perth, which is in
        # the owner's quiet hours, and still sounds because it is an at-time P1. Both show both zones; the title stays generic.
        self.todo("Send the quarterly report", "2026-12-23", due_time="08:00", due_tz="America/Los_Angeles")
        self.report("Australia/Perth", pt(22, 20))
        before = pt(23, 5, 1)
        self.assertEqual([s["kind"] for s in self.tick(before)["sent"]], ["before"])
        self.assertEqual(self.events()[-1]["body"], "Due tomorrow, at 12:00 AM AWST (8:00 AM PT Wed)")
        self.assertEqual(self.events()[-1]["title"], "⏰ Send the quarterly report")
        self.assertEqual(self.tick(pt(23, 7, 55))["sent"], [])
        self.assertEqual([s["kind"] for s in self.tick(pt(23, 8, 1))["sent"]], ["at"])
        self.assertEqual(self.events()[-1]["body"], "Due now: 12:00 AM AWST (8:00 AM PT Wed)")

    def test_a_stale_report_falls_back_to_pt(self) -> None:
        self.todo("Back home", "2026-12-29")
        self.report("Asia/Hong_Kong", pt(26, 12))
        # Two days later the report is stale: 9 AM PT, not 9 AM Hong Kong.
        self.assertEqual([s["kind"] for s in self.tick(pt(29, 9, 3))["sent"]], ["morning"])
        self.assertEqual(self.events()[-1]["body"], "Due today, all day")


class Privacy(Base):
    def test_real_titles_with_values_masked(self) -> None:
        # Nothing is hidden from the owner's own phone: topic
        # words and sensitive tags push their real title; only values (amounts, emails, long numbers) are masked.
        self.todo("Pay the mortgage balance of $2,400", "2026-12-17")
        self.todo("Something", "2026-12-17", tags=["sensitive"])
        self.todo("Email bob@example.com the 1234567890 doc", "2026-12-17")
        self.tick(pt(17, 9, 1))
        titles = sorted(e["title"] for e in self.events())
        self.assertEqual(titles, ["⏰ Email … the … doc", "⏰ Pay the mortgage balance of …", "⏰ Something"])

    def test_kill_switch_and_sandbox(self) -> None:
        self.todo("Any", "2026-12-17")
        os.environ["SWITCHBOARD_OWNER_REMINDERS"] = "off"
        self.assertEqual(self.tick(pt(17, 9, 1)), {"status": "off"})
        os.environ["SWITCHBOARD_OWNER_REMINDERS"] = "on"
        del os.environ["SWITCHBOARD_OWNER_REMINDERS_STATE"]
        self.assertEqual(self.tick(pt(17, 9, 1)), {"status": "off"}, "a sandboxed run with no ledger of its own is off")
        self.assertEqual(self.events(), [])

    def test_app_push_off_keeps_it_unsent_for_the_next_tick(self) -> None:
        self.todo("Any", "2026-12-17")
        os.environ["SWITCHBOARD_APP_PUSH"] = "off"
        self.assertEqual(self.tick(pt(17, 9, 1))["sent"], [])
        os.environ["SWITCHBOARD_APP_PUSH"] = "on"
        self.assertEqual([s["kind"] for s in self.tick(pt(17, 9, 11))["sent"]], ["morning"])


class Cards(Base):
    def test_card_then_done_closes_the_todo(self) -> None:
        item = self.todo("Check in for the flight", "2026-12-10")
        self.assertEqual(rem.inbox_items(pt(10, 9, 5)), [], "no card before a reminder went out")
        self.tick(pt(10, 9, 1))
        cards = rem.inbox_items(pt(10, 9, 5))
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual((card["kind"], card["summary"]), ("reminder", "Reminder: Check in for the flight"))
        self.assertEqual([o["label"] for o in card["options"]], ["Done", "Snooze 1 hour", "Snooze until tomorrow"])
        os.environ["SWITCHBOARD_OWNER_REMINDERS_NOW"] = rem.iso(pt(10, 9, 6))
        out = rem.act(card, "done")
        self.assertTrue(out["ok"], out)
        data = json.loads((self.tmp / "todo.json").read_text(encoding="utf-8"))
        self.assertEqual(data["items"][0]["status"], "done")
        self.assertEqual(item["id"], data["items"][0]["id"])
        self.assertEqual(rem.inbox_items(pt(10, 9, 7)), [])

    def test_snooze_hides_the_card_and_fires_again_in_an_hour(self) -> None:
        self.todo("Check in for the flight", "2026-12-10")
        self.tick(pt(10, 9, 1))
        card = rem.inbox_items(pt(10, 9, 5))[0]
        os.environ["SWITCHBOARD_OWNER_REMINDERS_NOW"] = rem.iso(pt(10, 9, 5))
        out = rem.act(card, "snooze 1 hour")
        self.assertEqual(out["message"], "Snoozed until 10:05 AM PT.")
        self.assertEqual(rem.inbox_items(pt(10, 9, 30)), [])
        self.assertEqual(self.tick(pt(10, 9, 55))["sent"], [])
        self.assertEqual([s["kind"] for s in self.tick(pt(10, 10, 6))["sent"]], ["snooze"])
        self.assertEqual(self.events()[-1]["body"], "Snoozed. Due today, all day")
        self.assertEqual(len(rem.inbox_items(pt(10, 10, 7))), 1)

    def test_snooze_until_tomorrow_is_9_am_local(self) -> None:
        self.todo("Book the stay", "2026-12-31")
        self.tick(pt(31, 9, 1))
        card = rem.inbox_items(pt(31, 9, 5))[0]
        os.environ["SWITCHBOARD_OWNER_REMINDERS_NOW"] = rem.iso(pt(31, 9, 5))
        self.assertEqual(rem.act(card, "snooze until tomorrow")["message"], "Snoozed until 9:00 AM PT.")
        self.assertEqual(self.tick(pt(31, 23, 0))["sent"], [])
        self.assertEqual([s["kind"] for s in self.tick(datetime(2027, 1, 1, 17, 1, tzinfo=UTC))["sent"]], ["snooze"])

    def test_unknown_reply_is_refused(self) -> None:
        self.todo("X", "2026-12-10")
        self.tick(pt(10, 9, 1))
        card = rem.inbox_items(pt(10, 9, 5))[0]
        self.assertFalse(rem.act(card, "delete everything")["ok"])


# The inbox side (a card first in the list, Done through the inbox answer path) is in test_inbox.py, ReminderCards:
# the guardrail lets only the inbox's own tests drive that path.



class ReviewFixes(Base):
    """The code review's findings, Dec 10 2026."""

    def test_a_late_reminder_waits_out_quiet_hours(self) -> None:
        # The laptop slept through 6 PM; it wakes at 11:40 PM. A P2 evening reminder waits out quiet hours. By 7 AM
        # it is the due day, so the 9 AM one covers it. A 6 AM before-reminder waits until 7 AM and then goes.
        self.todo("Water the plants", "2026-12-23", priority="P2")
        self.assertEqual(self.tick(pt(22, 23, 40))["sent"], [])
        self.assertEqual(self.events(), [])
        self.assertEqual(self.tick(pt(23, 7, 2))["sent"], [])
        self.assertEqual([s["kind"] for s in self.tick(pt(23, 9, 1))["sent"]], ["morning"])
        self.todo("Call the vet", "2026-12-24", priority="P2", due_time="09:00")
        self.assertEqual(self.tick(pt(24, 6, 5))["sent"], [])
        out = self.tick(pt(24, 7, 1))
        self.assertEqual([s["kind"] for s in out["sent"] if s["todo"].startswith("id-0001")], ["before"])
        self.assertEqual(self.events()[-1]["body"], "In about 2 hours, at 9:00 AM PT")

    def test_no_ledger_no_push(self) -> None:
        # The ledger row is written before the push: when it cannot be written, nothing is pushed, so a failed save
        # never turns into a push every 10 minutes.
        self.todo("Submit the arrival card", "2026-12-17")
        (self.tmp / "reminders.json").mkdir()   # the state path cannot be written as a file
        for minute in (5, 15):
            with self.assertRaises(OSError):
                self.tick(pt(16, 18, minute))
        self.assertEqual(self.events(), [])

    def test_a_failed_push_is_retried_but_a_sent_one_never(self) -> None:
        self.todo("Submit the arrival card", "2026-12-17")
        os.environ["SWITCHBOARD_APP_PUSH"] = "off"
        self.assertEqual(self.tick(pt(16, 18, 5))["sent"], [])
        state = json.loads((self.tmp / "reminders.json").read_text(encoding="utf-8")) if (self.tmp / "reminders.json").exists() else {"sent": {}}
        self.assertNotIn("pending", [r.get("status") for r in state["sent"].values()])
        os.environ["SWITCHBOARD_APP_PUSH"] = "on"
        self.assertEqual([s["kind"] for s in self.tick(pt(16, 18, 15))["sent"]], ["evening"])
        self.assertEqual(self.tick(pt(16, 18, 25))["sent"], [])
        self.assertEqual(len(self.events()), 1)

    def test_bank_and_card_names_show_since_the_dec_11_ruling(self) -> None:
        self.todo("Check the Amex, Capital One, and Citi offers in their own accounts", "2026-12-17")
        self.tick(pt(16, 18, 5))
        self.assertEqual(self.events()[-1]["title"], "⏰ Check the Amex, Capital One, and Citi offers in their own accounts")

    def test_half_an_hour_reads_as_minutes(self) -> None:
        self.todo("Plug in the drive", "2026-12-10", due_time="16:30", priority="P2")
        item = self.items[-1]
        slot = rem.Slot(key="k", kind="before", fire_at=pt(10, 13, 30), exempt=False)
        line = rem.when_line(item, slot, pt(10, 16, 0), owner_time.home_zone())
        self.assertEqual(line, "In about 30 minutes, at 4:30 PM PT")

    def test_a_phone_cannot_name_a_device_file(self) -> None:
        for name in ("NUL", "CON", "AUX", "COM1", "../etc/passwd", "Asia/../../x"):
            self.assertEqual(owner_time.valid_zone(name), "", name)
        self.assertEqual(owner_time.valid_zone("Asia/Hong_Kong"), "Asia/Hong_Kong")


if __name__ == "__main__":
    unittest.main()

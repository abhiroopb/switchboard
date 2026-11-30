#!/usr/bin/env python3
"""The stale next-up alarm names a closed CoS as the cause and carries the Options shape.

When CoS is closed, the next-up digest defers "no-target". The alarm must not read like a
delivery fault ("check the waiter log"), and it carries its own Options line.

Run: python3 system/scripts/test_digest_stale_alarm.py
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
_spec = importlib.util.spec_from_file_location("check_digest_staleness", HERE / "check-digest-staleness.py")
stale = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stale)  # type: ignore[union-attr]

ZONE = ZoneInfo("America/Los_Angeles")
POSTED = datetime(2026, 11, 10, 22, 0, tzinfo=timezone.utc)


class AlarmLine(unittest.TestCase):
    def line(self, reason: str) -> str:
        state = {"last_status": "deferred", "deferred_reason": reason, "deferred_streak": 19}
        return stale.alarm_line(state, ["rt-000000000045"], POSTED, 2.4, ZONE)

    def test_no_target_names_the_closed_cos(self) -> None:
        text = self.line("no-target")
        self.assertIn("no CoS tab was open", text)
        self.assertIn("open CoS", text)
        self.assertNotIn("next-up-waiter.log", text)

    def test_other_reasons_keep_the_waiter_advice(self) -> None:
        text = self.line("busy")
        self.assertIn("next-up-waiter.log", text)
        self.assertNotIn("no CoS tab was open", text)

    def test_every_alarm_carries_options_and_lean(self) -> None:
        for reason in ("no-target", "busy", "draft", "unreadable"):
            with self.subTest(reason=reason):
                text = self.line(reason)
                self.assertRegex(text, r"Options: \(a\) .+; \(b\) .+ Lean: [ab] because ")


class AwakeWorkingTime(unittest.TestCase):
    """Only loop time counts (the laptop slept four
    working days and the alarm called the digest 5.0 working days stale)."""

    HOURS = {"zone": ZONE, "start": 8 * 60, "end": 18 * 60}
    GAP = stale.timedelta(minutes=45)

    def at(self, text: str) -> datetime:
        return datetime.fromisoformat(text).astimezone(timezone.utc)

    def run_ticks(self, anchor: str, since: datetime, stamps: list[str], alarm: dict | None = None) -> dict:
        alarm = dict(alarm or {})
        for text in stamps:
            current = self.at(text)
            awake, skipped = stale.awake_working_seconds(alarm, anchor, since, current, self.HOURS, self.GAP)
            alarm = {"checked_at": stale.iso(current), "awake_anchor": anchor,
                     "awake_seconds": awake, "skipped_seconds": skipped}
        return alarm

    def test_a_gap_longer_than_the_limit_is_skipped(self) -> None:
        posted = self.at("2026-11-13T17:30:00-08:00")
        out = self.run_ticks("p1", posted, ["2026-11-13T17:40:00-08:00", "2026-11-20T11:30:00-08:00",
                                            "2026-11-20T11:40:00-08:00"])
        self.assertEqual(out["awake_seconds"], 10 * 60)      # 11:30-11:40 next Fri; the first check has no earlier tick
        self.assertGreater(out["skipped_seconds"], 4 * 10 * 3600)

    def test_no_earlier_check_counts_nothing_and_a_new_anchor_restarts(self) -> None:
        posted = self.at("2026-11-16T09:00:00-08:00")
        out = self.run_ticks("p1", posted, ["2026-11-16T12:00:00-08:00"])
        self.assertEqual(out["awake_seconds"], 0)
        out = self.run_ticks("p2", posted, ["2026-11-16T12:10:00-08:00"], alarm={**out, "awake_seconds": 999})
        self.assertEqual(out["awake_seconds"], 10 * 60)      # p2 is a new post: the old total is dropped

    def test_never_posted_keeps_counting(self) -> None:
        floor = datetime.min.replace(tzinfo=timezone.utc)
        stamps = [f"2026-11-16T{h:02d}:{m:02d}:00-08:00" for h in range(8, 19) for m in (0, 30)]
        out = self.run_ticks("never-posted", floor, stamps)
        self.assertEqual(out["awake_seconds"], 10 * 3600)    # 08:00 to 18:00, half-hour ticks


if __name__ == "__main__":
    unittest.main()

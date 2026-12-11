#!/usr/bin/env python3
"""Tests for owner_time.py: every time a worker sees names its zone, with UTC beside it.

`TZ=America/Los_Angeles date` in Git Bash on Windows, which has no zone database, prints
17:56 UTC with no label; read as Pacific that is 5:56 PM PT, but it is 9:56 AM PT.
"""
from __future__ import annotations

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import owner_time  # noqa: E402

LAUNCH = datetime(2026, 11, 30, 17, 56, 20, tzinfo=timezone.utc)


class Label(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {"SWITCHBOARD_TZ": ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_incident_time_reads_as_morning_pt_with_utc_beside_it(self) -> None:
        self.assertEqual(owner_time.label(LAUNCH), "Mon 2026-11-30 9:56 AM PT (17:56 UTC)")

    def test_summer_time_is_still_pt(self) -> None:
        self.assertEqual(owner_time.label(datetime(2026, 7, 4, 17, 56, tzinfo=timezone.utc)),
                         "Sat 2026-07-04 10:56 AM PT (17:56 UTC)")

    def test_late_utc_is_the_previous_day_in_pt(self) -> None:
        self.assertEqual(owner_time.label_iso("2026-12-01T02:30:00Z"), "Mon 2026-11-30 6:30 PM PT (02:30 UTC)")

    def test_ledger_shapes_parse_and_a_bare_time_is_utc(self) -> None:
        for raw in ("2026-11-30T17:56:20Z", "2026-11-30T17:56:20+00:00", "2026-11-30T09:56:20-08:00",
                    "2026-11-30T17:56:20"):
            self.assertEqual(owner_time.label_iso(raw), "Mon 2026-11-30 9:56 AM PT (17:56 UTC)", raw)
        self.assertIsNone(owner_time.label_iso("yesterday"))
        self.assertIsNone(owner_time.label_iso(""))

    def test_another_owner_zone_shows_its_own_name(self) -> None:
        with mock.patch.dict(os.environ, {"SWITCHBOARD_TZ": "America/New_York"}):
            self.assertEqual(owner_time.label(LAUNCH), "Mon 2026-11-30 12:56 PM EST (17:56 UTC)")
        with mock.patch.dict(os.environ, {"SWITCHBOARD_TZ": "UTC"}):
            self.assertEqual(owner_time.label(LAUNCH), "Mon 2026-11-30 17:56 UTC")
        with mock.patch.dict(os.environ, {"SWITCHBOARD_TZ": "Not/AZone"}):
            self.assertIn("PT (17:56 UTC)", owner_time.label(LAUNCH))


class NoZoneDatabase(unittest.TestCase):
    """Windows Python has no zone database without the tzdata package (`python3 -s` drops it).
    The owner's time must still be Pacific there, never a silent UTC."""

    def test_the_fallback_matches_the_zone_database_hour_by_hour(self) -> None:
        if owner_time.ZoneInfo is None:
            self.skipTest("no zoneinfo module")
        try:
            real = owner_time.ZoneInfo("America/Los_Angeles")
        except Exception:
            self.skipTest("no zone database here to compare against")
        fallback = owner_time.PacificFallback()
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for hour in range(0, 2 * 366 * 24, 1):
            moment = start + timedelta(hours=hour)
            want, got = moment.astimezone(real), moment.astimezone(fallback)
            self.assertEqual((got.replace(tzinfo=None), got.utcoffset()), (want.replace(tzinfo=None), want.utcoffset()),
                             moment.isoformat())

    def test_with_no_zone_database_the_incident_time_is_still_pt(self) -> None:
        with mock.patch.object(owner_time, "ZoneInfo", side_effect=KeyError("no zone data")),                 mock.patch.dict(os.environ, {"SWITCHBOARD_TZ": ""}):
            self.assertEqual(owner_time.label(LAUNCH), "Mon 2026-11-30 9:56 AM PT (17:56 UTC)")
            self.assertEqual(owner_time.label(datetime(2026, 7, 4, 17, 56, tzinfo=timezone.utc)),
                             "Sat 2026-07-04 10:56 AM PT (17:56 UTC)")
        with mock.patch.object(owner_time, "ZoneInfo", side_effect=KeyError("no zone data")),                 mock.patch.dict(os.environ, {"SWITCHBOARD_TZ": "UTC"}):
            self.assertEqual(owner_time.label(LAUNCH), "Mon 2026-11-30 17:56 UTC")


class Cli(unittest.TestCase):
    def run_cli(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SWITCHBOARD_TZ": ""}), redirect_stdout(out), \
                mock.patch("sys.stderr", io.StringIO()):
            code = owner_time.main(list(argv))
        return code, out.getvalue().strip()

    def test_now_always_names_pt_and_utc(self) -> None:
        code, text = self.run_cli("now")
        self.assertEqual(code, 0)
        self.assertRegex(text, r"^\w{3} \d{4}-\d{2}-\d{2} \d{1,2}:\d{2} [AP]M PT \(\d{2}:\d{2} UTC\)$")

    def test_convert(self) -> None:
        self.assertEqual(self.run_cli("convert", "2026-11-30T17:56:20Z"), (0, "Mon 2026-11-30 9:56 AM PT (17:56 UTC)"))
        self.assertEqual(self.run_cli("convert", "soon")[0], 2)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests for owner_time.py: the home zone, the phone's reported zone, and the labels. Invented data only."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import owner_time  # noqa: E402

UTC = timezone.utc


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "owner-zone.json"
        patcher = mock.patch.dict(os.environ, {"SWITCHBOARD_OWNER_ZONE_FILE": str(self.file)}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("SWITCHBOARD_TZ", "SWITCHBOARD_HOME_TZ", "SWITCHBOARD_OWNER_ZONE_PRIMARY"):
            os.environ.pop(name, None)
        self.addCleanup(self.tmp.cleanup)


class HomeZone(Base):
    def test_explicit_zone_wins(self) -> None:
        os.environ["SWITCHBOARD_TZ"] = "Europe/Berlin"
        self.assertEqual(getattr(owner_time.home_zone(), "key", ""), "Europe/Berlin")

    def test_default_is_this_computers_zone_never_a_fixed_city(self) -> None:
        moment = datetime(2026, 7, 1, 12, tzinfo=UTC)
        want = moment.astimezone().utcoffset()
        self.assertEqual(moment.astimezone(owner_time.home_zone()).utcoffset(), want)

    def test_home_zone_setting_never_hides_the_phone_report(self) -> None:
        os.environ["SWITCHBOARD_HOME_TZ"] = "America/New_York"
        self.assertEqual(getattr(owner_time.home_zone(), "key", ""), "America/New_York")
        now = datetime(2026, 12, 1, 8, tzinfo=UTC)
        owner_time.record_report("Asia/Tokyo", "Phone", now=now)
        self.assertEqual(getattr(owner_time.owner_zone(now), "key", ""), "Asia/Tokyo")
        os.environ["SWITCHBOARD_TZ"] = "Europe/Berlin"   # the fixed setting pins what is shown
        self.assertEqual(getattr(owner_time.owner_zone(now), "key", ""), "Europe/Berlin")

    def test_this_computers_us_zone_reads_like_the_named_one(self) -> None:
        winter = datetime(2026, 1, 15, 20, tzinfo=UTC)
        for name, hours, want in (("Pacific Standard Time", -8, "PT"), ("PDT", -7, "PT"), ("EST", -5, "ET"),
                                  ("China Standard Time", 8, "CST"), ("CET", 1, "CET")):
            zone = timezone(timedelta(hours=hours), name)
            self.assertEqual(owner_time.zone_label(winter.astimezone(zone)), want, name)

    def test_unknown_explicit_zone_falls_back(self) -> None:
        os.environ["SWITCHBOARD_TZ"] = "Nowhere/Invented"
        self.assertIsNotNone(owner_time.home_zone())


class Reports(Base):
    def test_record_and_read(self) -> None:
        now = datetime(2026, 12, 1, 8, tzinfo=UTC)
        self.assertEqual(owner_time.record_report("Asia/Tokyo", "Phone", now=now)["result"], "changed")
        self.assertEqual(owner_time.reported_zone(now)["zone"], "Asia/Tokyo")
        self.assertEqual(owner_time.record_report("Asia/Tokyo", "Phone", now=now)["result"], "unchanged")

    def test_invalid_zone_is_refused(self) -> None:
        for bad in ("", "CON", "../x", "Not/AZone", None):
            self.assertEqual(owner_time.record_report(bad, "Phone")["result"], "invalid")
        self.assertFalse(self.file.exists())

    def test_stale_report_is_ignored(self) -> None:
        now = datetime(2026, 12, 1, 8, tzinfo=UTC)
        owner_time.record_report("Asia/Tokyo", "Phone", now=now - timedelta(hours=30))
        self.assertIsNone(owner_time.reported_zone(now))

    def test_primary_device_wins(self) -> None:
        now = datetime(2026, 12, 1, 8, tzinfo=UTC)
        os.environ["SWITCHBOARD_OWNER_ZONE_PRIMARY"] = "phone"
        owner_time.record_report("Asia/Tokyo", "My phone", now=now - timedelta(hours=2))
        owner_time.record_report("Europe/Paris", "Tablet", now=now)
        self.assertEqual(owner_time.reported_zone(now)["zone"], "Asia/Tokyo")

    def test_only_name_and_time_are_written(self) -> None:
        owner_time.record_report("Asia/Tokyo", "Phone <b>")
        data = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(set(data["devices"]["Phone b"]), {"zone", "at"})

    def test_no_file_in_a_test_run_without_override(self) -> None:
        os.environ.pop("SWITCHBOARD_OWNER_ZONE_FILE")
        self.assertIsNone(owner_time.zone_file())


class Labels(Base):
    def test_label_names_zone_and_utc(self) -> None:
        os.environ["SWITCHBOARD_TZ"] = "America/New_York"
        text = owner_time.label(datetime(2026, 11, 30, 17, 56, tzinfo=UTC))
        self.assertEqual(text, "Mon 2026-11-30 12:56 PM ET (17:56 UTC)")

    def test_away_label_carries_home_clock(self) -> None:
        os.environ["SWITCHBOARD_TZ"] = "America/New_York"
        zone = owner_time._zone_named("Asia/Hong_Kong")
        text = owner_time.short(datetime(2026, 12, 10, 8, 41, tzinfo=UTC), zone)
        self.assertEqual(text, "4:41 PM HKT (3:41 AM ET)")

    def test_reported_zone_drives_label_when_no_explicit_zone(self) -> None:
        now = datetime(2026, 12, 1, 8, tzinfo=UTC)
        owner_time.record_report("Asia/Tokyo", "Phone", now=now)
        self.assertIn("JST", owner_time.label(now, now=now))

    def test_utc(self) -> None:
        os.environ["SWITCHBOARD_TZ"] = "UTC"
        self.assertEqual(owner_time.label(datetime(2026, 1, 2, 3, 4, tzinfo=UTC)), "Fri 2026-01-02 03:04 UTC")

    def test_naive_parse_is_utc(self) -> None:
        self.assertEqual(owner_time.parse("2026-01-02T03:04:05").tzinfo, UTC)
        self.assertIsNone(owner_time.parse("nope"))

    def test_cli(self) -> None:
        os.environ["SWITCHBOARD_TZ"] = "UTC"
        self.assertEqual(owner_time.main(["convert", "2026-01-02T03:04:05Z"]), 0)
        self.assertEqual(owner_time.main(["convert", "bad"]), 2)


if __name__ == "__main__":
    unittest.main()

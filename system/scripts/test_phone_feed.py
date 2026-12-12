#!/usr/bin/env python3
"""The phone feed's laptop side (Switchboard 1.7, phone_feed.py). Every app name, title and text here is invented.

The rules these tests hold:

- Only the allowed apps are stored (Google Home and Nest by default, or SWITCHBOARD_PHONE_FEED_APPS). Any other app
  is refused.
- Caps on the body, items per batch, field lengths and the rate. Malformed input is a 400. SWITCHBOARD_PHONE_FEED=off is a
  403 for every post.
- Items live 14 days in the private folder. Daily counts per app and channel outlive them. Health rows stop at 2000.
- An opened or swiped removal counts against its app and channel.
- No title or text ever reaches inbox.log.
- POST /api/feed carries the same gates as every other app write.

Run: python3 system/scripts/test_phone_feed.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import phone_feed  # noqa: E402
import test_phone_console as tpc  # noqa: E402

HOME = "com.google.android.apps.chromecast.app"
NEST = "com.nest.android"
NOW = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc)
SECRET_TITLE = "Invented front door title"
SECRET_TEXT = "Invented person seen near the invented gate"


def ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def posted(key: str = "0000000000000001", pkg: str = HOME, **kw) -> dict:
    return {"kind": "posted", "key": key, "pkg": pkg, "channel": kw.pop("channel", "camera_person"),
            "at": kw.pop("at", ms(NOW - timedelta(minutes=5))), "title": kw.pop("title", SECRET_TITLE),
            "text": kw.pop("text", SECRET_TEXT), **kw}


def removed(key: str = "0000000000000001", reason: str = "opened", pkg: str = HOME, **kw) -> dict:
    return {"kind": "removed", "key": key, "pkg": pkg, "channel": kw.pop("channel", "camera_person"),
            "at": kw.pop("at", ms(NOW - timedelta(minutes=1))), "reason": reason, **kw}


class Store(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = dict(os.environ)
        os.environ["INBOX_PRIVATE_DIR"] = str(Path(self.tmp.name) / "private")
        os.environ["INBOX_STATE_DIR"] = str(Path(self.tmp.name) / "state")
        os.environ.pop("SWITCHBOARD_PHONE_FEED", None)
        phone_feed._rate.clear()
        phone_feed._recent.clear()
        import inbox
        self.inbox = inbox
        self.real_log = inbox.log
        self.lines: list[str] = []
        inbox.log = self.lines.append

    def tearDown(self) -> None:
        self.inbox.log = self.real_log
        os.environ.clear()
        os.environ.update(self.saved)
        phone_feed._rate.clear()
        phone_feed._recent.clear()
        self.tmp.cleanup()

    def rows(self, day: date = NOW.date()) -> list[dict]:
        path = phone_feed.folder() / f"{day.isoformat()}.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_stores_google_home_and_nest(self) -> None:
        code, out = phone_feed.receive({"items": [posted(), posted("0000000000000001", NEST)]}, "Phone", NOW)
        self.assertEqual((code, out), (200, {"ok": True, "stored": 2, "refused": 0}))
        rows = self.rows()
        self.assertEqual([r["pkg"] for r in rows], [HOME, NEST])
        self.assertEqual((rows[0]["title"], rows[0]["text"], rows[0]["device"]), (SECRET_TITLE, SECRET_TEXT, "Phone"))
        self.assertTrue(str(phone_feed.folder()).startswith(os.environ["INBOX_PRIVATE_DIR"]))

    def test_allow_list_refuses_other_apps(self) -> None:
        items = [posted("0000000000000001", "com.example.bank"), posted("0000000000000002", "com.whatsapp"),
                 posted("0000000000000003", "com.google.android.apps.messaging"),
                 posted("0000000000000004", "com.android.shell")]
        os.environ["SWITCHBOARD_TEST_SANDBOX"] = "0"   # the live server: the shell is refused too
        code, out = phone_feed.receive({"items": items}, "Phone", NOW)
        self.assertEqual((code, out["stored"], out["refused"]), (200, 0, 4))
        self.assertEqual(self.rows(), [])
        # No app opens by date unless LATER names it; SWITCHBOARD_PHONE_FEED_APPS replaces the default list.
        self.assertFalse(phone_feed.allowed("com.whatsapp", date(2027, 6, 1)))
        self.assertFalse(phone_feed.allowed("com.example.bank", date(2027, 6, 1)))
        os.environ["SWITCHBOARD_PHONE_FEED_APPS"] = "com.whatsapp, not a package"
        try:
            self.assertTrue(phone_feed.allowed("com.whatsapp"))
            self.assertFalse(phone_feed.allowed(HOME))
            self.assertEqual(phone_feed.allowed_apps(), frozenset({"com.whatsapp"}))
        finally:
            del os.environ["SWITCHBOARD_PHONE_FEED_APPS"]
        self.assertTrue(phone_feed.allowed(NEST))
        # The shell's test posts only reach a sandboxed test server.
        os.environ["SWITCHBOARD_TEST_SANDBOX"] = "1"
        self.assertTrue(phone_feed.allowed("com.android.shell"))

    def test_off_switch_refuses_everything(self) -> None:
        os.environ["SWITCHBOARD_PHONE_FEED"] = "off"
        code, out = phone_feed.receive({"items": [posted()], "health": {"pss_kb": 1}}, "Phone", NOW)
        self.assertEqual((code, out["error"]), (403, "phone feed off"))
        self.assertFalse(phone_feed.folder().exists())

    def test_caps_and_malformed_input(self) -> None:
        too_many = {"items": [posted(f"{i:016x}") for i in range(phone_feed.MAX_ITEMS + 1)]}
        self.assertEqual(phone_feed.receive(too_many, "Phone", NOW)[0], 400)
        bad = [
            {"items": "nope"},
            {"items": [posted(title="x" * (phone_feed.MAX_TITLE + 1))]},
            {"items": [posted(text="x" * (phone_feed.MAX_TEXT + 1))]},
            {"items": [posted(channel="c" * (phone_feed.MAX_CHANNEL + 1))]},
            {"items": [posted(key="../etc")]},
            {"items": [posted(pkg="not a package")]},
            {"items": [posted(at="yesterday")]},
            {"items": [posted(at=ms(NOW + timedelta(days=3)))]},
            {"items": [posted(at=ms(NOW - timedelta(days=40)))]},
            {"items": [posted(text=["<b>x</b>"])]},
            {"items": [removed(reason="replied")]},
            {"items": [{"kind": "reply", "key": "0000000000000001", "pkg": HOME, "at": ms(NOW)}]},
            {"items": [42]},
            {"items": []},
            {},
        ]
        for body in bad:
            self.assertEqual(phone_feed.receive(body, "Phone", NOW)[0], 400, body)
        self.assertEqual(self.rows(), [])
        huge = {"items": [posted()], "pad": "x" * (phone_feed.MAX_BODY + 1)}
        self.assertEqual(phone_feed.receive(huge, "Phone", NOW)[0], 413)

    def test_rate_limit_per_device(self) -> None:
        for _ in range(phone_feed.RATE_N):
            self.assertEqual(phone_feed.receive({"health": {"pss_kb": 1}}, "Phone", NOW)[0], 200)
        self.assertEqual(phone_feed.receive({"health": {"pss_kb": 1}}, "Phone", NOW)[0], 429)
        self.assertEqual(phone_feed.receive({"health": {"pss_kb": 1}}, "Tablet", NOW)[0], 200)

    def test_text_is_stored_as_plain_data(self) -> None:
        markup = "<script>alert(1)</script> **bold** [link](https://example.invalid) \x07"
        phone_feed.receive({"items": [posted(text=markup)]}, "Phone", NOW)
        stored = self.rows()[0]["text"]
        self.assertTrue(stored.startswith("<script>alert(1)</script> **bold**"))   # kept as typed, never rendered
        self.assertNotIn("\x07", stored)

    def test_removal_reason_counts(self) -> None:
        phone_feed.receive({"items": [posted("000000000000000a"), posted("000000000000000b"),
                                      posted("000000000000000c"), posted("000000000000000d")]}, "Phone", NOW)
        phone_feed.receive({"items": [removed("000000000000000a", "opened"), removed("000000000000000b", "swiped"),
                                      removed("000000000000000c", "other"), removed("000000000000000d", "cleared")]},
                           "Phone", NOW)
        # An update to a posted notification is stored but is not a new alert.
        phone_feed.receive({"items": [posted("000000000000000a", update=True)]}, "Phone", NOW)
        rows = phone_feed.summary(today=NOW.date())
        self.assertEqual(rows, [{"day": "2026-12-12", "pkg": HOME, "channel": "camera_person",
                                 "posted": 4, "opened": 1, "swiped": 1, "cleared": 1, "other": 1}])
        self.assertEqual([r["kind"] for r in self.rows()], ["posted"] * 4 + ["removed"] * 4 + ["posted"])

    def test_retention_keeps_counts(self) -> None:
        old_now = NOW - timedelta(days=20)
        phone_feed.receive({"items": [posted(at=ms(old_now - timedelta(minutes=1)))]}, "Phone", old_now)
        self.assertEqual(len(self.rows(old_now.date())), 1)
        phone_feed.receive({"items": [posted("0000000000000009")]}, "Phone", NOW)   # a write purges
        self.assertEqual(self.rows(old_now.date()), [])
        self.assertEqual(len(self.rows()), 1)
        days = {r["day"] for r in phone_feed.summary(days=30, today=NOW.date())}
        self.assertEqual(days, {"2026-12-12", old_now.date().isoformat()})
        # And the CLI verb.
        stale = phone_feed.folder() / "2026-11-01.jsonl"
        stale.write_text("{}\n", encoding="utf-8")
        self.assertEqual(phone_feed.purge(NOW.date()), 1)
        self.assertFalse(stale.exists())

    def test_channel_numbers_do_not_outlive_items(self) -> None:
        phone_feed.receive({"items": [posted(channel="chat_15550001234")]}, "Phone", NOW)
        self.assertEqual(phone_feed.summary(today=NOW.date())[0]["channel"], "chat")
        self.assertNotIn("15550001234", (phone_feed.folder() / "counts.json").read_text(encoding="utf-8"))
        # A formatted number keeps no digits either (security review).
        phone_feed.receive({"items": [posted("00000000000000f1", channel="+1 555-010-0199")]}, "Phone", NOW)
        self.assertNotRegex((phone_feed.folder() / "counts.json").read_text(encoding="utf-8"), r"555|0199")

    def test_retention_holds_with_the_feed_off_and_for_old_items(self) -> None:
        # Security and code review: the off switch also stopped the purge, and an old item filed under today stayed
        # up to 44 days.
        phone_feed.receive({"items": [posted()]}, "Phone", NOW)
        stale = phone_feed.folder() / f"{(NOW - timedelta(days=phone_feed.KEEP_DAYS)).date().isoformat()}.jsonl"
        stale.write_text("{}\n", encoding="utf-8")
        os.environ["SWITCHBOARD_PHONE_FEED"] = "off"
        try:
            self.assertEqual(phone_feed.receive({"items": [posted("00000000000000f2")]}, "Phone", NOW)[0], 403)
        finally:
            os.environ.pop("SWITCHBOARD_PHONE_FEED", None)
        self.assertFalse(stale.exists())
        old = posted("00000000000000f3", at=ms(NOW - timedelta(days=phone_feed.KEEP_DAYS + 2)))
        code, out = phone_feed.receive({"items": [old, posted("00000000000000f4")]}, "Phone", NOW)
        self.assertEqual((code, out["stored"], out["refused"]), (200, 1, 1))
        # Each item is filed under its own day.
        yesterday = posted("00000000000000f5", at=ms(NOW - timedelta(days=1)))
        phone_feed.receive({"items": [yesterday]}, "Phone", NOW)
        self.assertEqual(len(self.rows((NOW - timedelta(days=1)).date())), 1)

    def test_one_bad_item_never_drops_the_good_ones(self) -> None:
        good = [posted(f"{i:016x}") for i in range(3)]
        code, out = phone_feed.receive({"items": [*good, posted(key="../etc")]}, "Phone", NOW)
        self.assertEqual((code, out["stored"], out["refused"]), (200, 3, 1))

    def test_a_batch_sent_again_is_stored_once(self) -> None:
        batch = {"items": [posted("00000000000000a1"), removed("00000000000000a1")]}
        self.assertEqual(phone_feed.receive(batch, "Phone", NOW)[1]["stored"], 2)
        again = phone_feed.receive(batch, "Phone", NOW)
        self.assertEqual((again[0], again[1]["stored"], again[1].get("duplicate")), (200, 0, True))
        self.assertEqual(len(self.rows()), 2)

    def test_a_held_counts_file_on_windows_is_retried_not_doubled(self) -> None:
        import inbox  # noqa: PLC0415
        real = os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] == 1:
                raise PermissionError(13, "sharing violation")
            return real(src, dst)

        with mock.patch.object(inbox.os, "replace", flaky), mock.patch.object(inbox, "_sharing_error", lambda e: True):
            code, _ = phone_feed.receive({"items": [posted("00000000000000b1")]}, "Phone", NOW)
        self.assertEqual(code, 200)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(phone_feed.summary(today=NOW.date())[0]["posted"], 1)

    def test_health_rows_are_kept_and_capped(self) -> None:
        health = {"pss_kb": 41000, "cpu_ms": 1200, "uptime_ms": 600000, "posted": 30, "kept": 28, "batches": 2,
                  "tx_bytes": 9000, "rx_bytes": 4000, "paused": False, "version": "1.7.0", "extra": "dropped",
                  "queue": -4}
        self.assertEqual(phone_feed.receive({"health": health}, "Phone", NOW)[0], 200)
        row = phone_feed.health(1)[0]
        self.assertEqual((row["pss_kb"], row["paused"], row["version"], row["device"]), (41000, False, "1.7.0", "Phone"))
        self.assertNotIn("extra", row)
        self.assertNotIn("queue", row)   # a negative number is dropped
        path = phone_feed.folder() / "health.jsonl"
        path.write_text("".join(json.dumps({"n": i}) + "\n" for i in range(phone_feed.HEALTH_ROWS + 50)), encoding="utf-8")
        phone_feed._rate.clear()
        phone_feed._recent.clear()
        phone_feed.receive({"health": {"pss_kb": 2}}, "Phone", NOW)
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), phone_feed.HEALTH_ROWS)
        self.assertEqual(json.loads(lines[-1])["pss_kb"], 2)

    def test_no_text_reaches_the_log(self) -> None:
        phone_feed.receive({"items": [posted(), removed()], "health": {"pss_kb": 1}}, "Phone", NOW)
        phone_feed.receive({"items": [posted(title="x" * 999)]}, "Phone", NOW)
        phone_feed.receive({"items": [posted("0000000000000002", "com.whatsapp")]}, "Phone", NOW)
        joined = "\n".join(self.lines)
        self.assertTrue(self.lines)
        for secret in (SECRET_TITLE, SECRET_TEXT, "camera_person", "0000000000000001", "x" * 20):
            self.assertNotIn(secret, joined)
        self.assertIn("stored 1 posted, 1 removed, refused 0, health", joined)

    def test_log_only_no_cards_pushes_or_cos(self) -> None:
        """Log only: the module imports nothing that makes a card, a push or a CoS message."""
        source = (SCRIPTS / "phone_feed.py").read_text(encoding="utf-8")
        for name in ("app_push", "inbox_cards", "cos_phone_push", "inbox_echo", "invalidate_view", "steer",
                     "urllib.request", "http.client", "subprocess"):
            self.assertNotIn(name, source, name)

    def test_cli_verbs(self) -> None:
        phone_feed.receive({"items": [posted()], "health": {"pss_kb": 5}}, "Phone", NOW)
        import contextlib
        import io
        for argv in (["summary", "--days", "3650"], ["health"], ["purge"], ["summary", "--json"]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(phone_feed.main(argv), 0)
            self.assertNotIn(SECRET_TEXT, buf.getvalue())


class FeedRoute(tpc.Routes):
    """POST /api/feed behind the app gates."""

    def test_feed_route(self) -> None:
        phone_feed._rate.clear()
        phone_feed._recent.clear()
        body = {"items": [posted(at=ms(datetime.now(timezone.utc) - timedelta(minutes=1)))], "health": {"pss_kb": 9}}
        self.assertEqual(self.post("/api/feed", body, app=False).status, 403)
        self.assertEqual(self.post("/api/feed", body, origin="https://evil.example").status, 403)
        self.assertEqual(self.post("/api/feed", body, cookie=None).status, 401)
        self.assertEqual(self.post("/api/feed", {"items": "x"}).status, 400)
        ok = self.post("/api/feed", body)
        self.assertEqual(ok.status, 200, ok.body)
        self.assertEqual(json.loads(ok.body), {"ok": True, "stored": 1, "refused": 0})
        self.assertEqual(phone_feed.health(1)[0]["device"], "Phone")
        os.environ["SWITCHBOARD_PHONE_FEED"] = "off"
        try:
            self.assertEqual(self.post("/api/feed", body).status, 403)
        finally:
            os.environ.pop("SWITCHBOARD_PHONE_FEED", None)
        # A background feed post is not the owner on the phone (code review: CoS pushes all went to the phone).
        import inbox_server  # noqa: PLC0415
        self.assertIn("/api/feed", inbox_server.ACTIVE_SKIP)


def load_tests(loader: unittest.TestLoader, tests, pattern):  # noqa: ARG001  only this file's classes
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromTestCase(Store))
    suite.addTest(FeedRoute("test_feed_route"))
    return suite


if __name__ == "__main__":
    unittest.main()

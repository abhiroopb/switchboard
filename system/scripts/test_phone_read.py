#!/usr/bin/env python3
"""Shared read points for the phone chats (Switchboard Remote 1.6.0).

A reopened chat starts at the last message the owner sent or read. The rules these tests hold:

- A read point only moves forward in time, so a device that was away cannot pull it back.
- Only a chat name ("cos" or "w:<ref>"), a turn id and a time are stored: no text, nothing else from the body.
- GET and POST /api/read carry the same gates as every other app call (paired cookie; app header and Origin on POST).

Run: python3 system/scripts/test_phone_read.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import phone_read  # noqa: E402
import test_phone_console as tpc  # noqa: E402


class Store(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("INBOX_PRIVATE_DIR")
        os.environ["INBOX_PRIVATE_DIR"] = self.tmp.name

    def tearDown(self) -> None:
        if self.old is None:
            os.environ.pop("INBOX_PRIVATE_DIR", None)
        else:
            os.environ["INBOX_PRIVATE_DIR"] = self.old
        self.tmp.cleanup()

    def test_empty_then_moves_forward_only(self) -> None:
        self.assertEqual(phone_read.get("cos"), {})
        out = phone_read.put("cos", "u-2", "2026-12-12T12:00:00Z", "Phone")
        self.assertEqual((out["ok"], out["state"], out["id"], out["device"]), (True, "moved", "u-2", "Phone"))
        older = phone_read.put("cos", "u-1", "2026-12-12T11:59:00Z", "Tablet")
        self.assertEqual((older["state"], older["id"]), ("kept", "u-2"))
        newer = phone_read.put("cos", "u-3", "2026-12-12T12:01:00+00:00", "Tablet")
        self.assertEqual((newer["state"], newer["id"], newer["device"]), ("moved", "u-3", "Tablet"))
        self.assertEqual(phone_read.get("cos")["id"], "u-3")
        # The same turn again changes nothing.
        self.assertEqual(phone_read.put("cos", "u-3", "2026-12-12T12:01:00Z")["state"], "kept")

    def test_same_time_keeps_the_stored_point(self) -> None:
        """A reply and its activity line share one time: the other device's copy never moves the point back."""
        phone_read.put("cos", "uuid1", "2026-12-12T12:00:00Z")
        self.assertEqual(phone_read.put("cos", "uuid1-act", "2026-12-12T12:00:00Z")["state"], "kept")
        self.assertEqual(phone_read.get("cos")["id"], "uuid1")

    def test_time_goes_back_as_sent(self) -> None:
        phone_read.put("cos", "a", "2026-12-12T12:00:00.123Z")
        self.assertEqual(phone_read.get("cos")["at"], "2026-12-12T12:00:00.123Z")

    def test_future_time_is_refused(self) -> None:
        self.assertEqual(phone_read.put("cos", "a", "2099-01-01T00:00:00Z")["state"], "refused")
        self.assertEqual(phone_read.put("cos", "b", "2026-12-12T12:00:00Z")["state"], "moved")

    def test_chats_are_separate(self) -> None:
        phone_read.put("cos", "c1", "2026-12-12T12:00:00Z")
        phone_read.put("w:workspace:12", "w1", "2026-12-12T10:00:00Z")
        self.assertEqual(phone_read.get("cos")["id"], "c1")
        self.assertEqual(phone_read.get("w:workspace:12")["id"], "w1")

    def test_refuses_bad_input(self) -> None:
        self.assertIsNone(phone_read.get("../etc"))
        for chat, tid, at in (("nope", "a", "2026-12-12T12:00:00Z"), ("cos", "../x", "2026-12-12T12:00:00Z"),
                              ("cos", "a", "yesterday"), ("cos", "", "2026-12-12T12:00:00Z"),
                              ("w:" + "x" * 90, "a", "2026-12-12T12:00:00Z")):
            self.assertEqual(phone_read.put(chat, tid, at)["state"], "refused", (chat, tid, at))
        self.assertFalse(phone_read.path().exists())
        # A strange device label is dropped, never stored.
        self.assertEqual(phone_read.put("cos", "a", "2026-12-12T12:00:00Z", "<b>x</b>")["device"], "")

    def test_file_holds_ids_and_times_only(self) -> None:
        phone_read.put("cos", "u-9", "2026-12-12T12:00:00Z", "Phone")
        data = json.loads(phone_read.path().read_text(encoding="utf-8"))
        self.assertEqual(set(data["cos"]), {"id", "at", "device", "updated"})

    def test_keeps_at_most_keep_chats(self) -> None:
        for i in range(phone_read.KEEP + 5):
            phone_read.put(f"w:ref{i}", "t", "2026-12-12T12:00:00Z")
        data = json.loads(phone_read.path().read_text(encoding="utf-8"))
        self.assertEqual(len(data), phone_read.KEEP)

    def test_unreadable_file_starts_over(self) -> None:
        phone_read.path().parent.mkdir(parents=True, exist_ok=True)
        phone_read.path().write_text("not json", encoding="utf-8")
        self.assertEqual(phone_read.get("cos"), {})
        self.assertEqual(phone_read.put("cos", "a", "2026-12-12T12:00:00Z")["state"], "moved")


class ReadRoute(tpc.Routes):
    """GET and POST /api/read behind the app gates."""

    def test_read_route(self) -> None:
        self.assertEqual(self.req("GET", "/api/read?chat=cos").status, 401)
        got = self.req("GET", "/api/read?chat=cos", cookie=self.cookie)
        self.assertEqual((got.status, json.loads(got.body)), (200, {}))
        self.assertEqual(self.req("GET", "/api/read?chat=../x", cookie=self.cookie).status, 400)
        body = {"chat": "cos", "id": "uuid-1", "at": "2026-12-12T12:00:00Z"}
        self.assertEqual(self.post("/api/read", body, app=False).status, 403)
        self.assertEqual(self.post("/api/read", body, origin="https://evil.example").status, 403)
        self.assertEqual(self.post("/api/read", body, cookie=None).status, 401)
        self.assertEqual(self.post("/api/read", {**body, "id": "../x"}).status, 400)
        ok = self.post("/api/read", body)
        self.assertEqual(ok.status, 200, ok.body)
        self.assertEqual(json.loads(ok.body)["device"], "Phone")
        back = self.post("/api/read", {**body, "id": "uuid-0", "at": "2026-12-12T11:00:00Z"})
        self.assertEqual(json.loads(back.body)["state"], "kept")
        got = json.loads(self.req("GET", "/api/read?chat=cos", cookie=self.cookie).body)
        self.assertEqual((got["id"], got["device"]), ("uuid-1", "Phone"))


def load_tests(loader: unittest.TestLoader, tests, pattern):  # noqa: ARG001  only this file's classes
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromTestCase(Store))
    suite.addTest(ReadRoute("test_read_route"))
    return suite


if __name__ == "__main__":
    unittest.main()

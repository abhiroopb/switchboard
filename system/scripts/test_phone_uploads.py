#!/usr/bin/env python3
"""Pins Switchboard image attachments and the 403 fix (phone_uploads.py and inbox_server.py).

Wrong impls these catch: a stored image that keeps EXIF, GPS location, XMP or a comment, or keeps its sideways
orientation once the tag is gone; a GIF, a non-image, an empty body, an oversized body or a decompression bomb kept; an
upload without the paired cookie, the app header, an image type or this page's exact Origin; a send naming an image
id the server never issued (or a path the app made up), or more than four; the message to CoS, a worker or a new
worker missing the path line, or carrying a backslash the cmux shim would type as a key; a grant line slipping through
because an image came with it; the app shown the path lines instead of thumbnails; retention that keeps images past
30 days or past the count cap; and a failed `tailscale status` turning every app request into a 403.

Run: python3 system/scripts/test_phone_uploads.py
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import test_inbox as ti  # noqa: E402
import test_phone_console as tpc  # noqa: E402

try:
    from PIL import Image  # noqa: E402  Pillow is optional: without it the laptop refuses uploads
except ImportError:
    Image = None
NO_PILLOW = "Pillow is not installed, so image uploads are refused on this laptop"

GPS_TAG = 0x8825
ORIENTATION = 0x0112


def photo(fmt: str = "JPEG", size=(400, 200), gps: bool = True, rotate: bool = True, comment: bool = True) -> bytes:
    img = Image.new("RGB", size, (200, 40, 40))
    for x in range(size[0] // 2):   # a left half that is a different colour, to check the turn
        for y in range(size[1]):
            img.putpixel((x, y), (20, 40, 200))
    out = io.BytesIO()
    kw = {}
    if fmt == "JPEG":
        exif = Image.Exif()
        if gps:
            exif[GPS_TAG] = {1: "N", 2: (37.0, 46.0, 30.0), 3: "W", 4: (122.0, 25.0, 10.0)}
        if rotate:
            exif[ORIENTATION] = 6   # the camera held sideways: show it turned 90 degrees clockwise
        exif[0x010F] = "PhoneMaker"
        kw["exif"] = exif.tobytes()
        if comment:
            kw["comment"] = b"taken at home"
    img.save(out, fmt, **kw)
    return out.getvalue()


@unittest.skipIf(Image is None, NO_PILLOW)
class Store(ti.Env):
    def setUp(self) -> None:
        super().setUp()
        os.environ["PHONE_UPLOAD_DIR"] = str(Path(self.tmp) / "uploads")
        import phone_uploads
        self.pu = phone_uploads
        phone_uploads._recent.clear()

    def test_strips_metadata_and_turns_upright(self) -> None:
        raw = photo()
        self.assertIn(b"PhoneMaker", raw)
        out = self.pu.store(raw)
        stored = Path(self.pu.folder()) / f"{out['id']}.jpg"
        data = stored.read_bytes()
        for leak in (b"Exif", b"PhoneMaker", b"taken at home", b"http://ns.adobe.com/xap"):
            self.assertNotIn(leak, data)
        with Image.open(stored) as img:
            self.assertEqual(len(img.getexif()), 0)
            self.assertNotIn("exif", img.info)
            self.assertNotIn("comment", img.info)
            self.assertNotIn("icc_profile", img.info)
            self.assertEqual(img.size, (200, 400))   # orientation 6 applied before the tag was dropped
            self.assertGreater(img.getpixel((100, 5))[2], 150)   # the blue half is now on top
        self.assertTrue((Path(self.pu.folder()) / f"{out['id']}-thumb.jpg").is_file())
        self.assertEqual(out["path"], self.pu.shown_path(out["id"]))
        self.assertNotIn("\\", out["path"])
        self.assertTrue(self.pu.ID.match(out["id"]))

    def test_png_with_alpha_and_webp(self) -> None:
        img = Image.new("RGBA", (50, 50), (0, 0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, "PNG")
        self.assertTrue(self.pu.store(buf.getvalue())["id"])
        buf = io.BytesIO()
        Image.new("RGB", (30, 30)).save(buf, "WEBP")
        self.assertTrue(self.pu.store(buf.getvalue())["id"])

    def test_downscaled(self) -> None:
        out = self.pu.store(photo(size=(4000, 1000), gps=False, rotate=False))
        self.assertEqual((out["width"], out["height"]), (2560, 640))

    def test_refusals(self) -> None:
        gif = io.BytesIO()
        Image.new("RGB", (10, 10)).save(gif, "GIF")
        for raw in (b"", b"not an image at all", gif.getvalue(), photo()[:200]):
            with self.assertRaises(self.pu.Refused):
                self.pu.store(raw)
        with mock.patch.object(self.pu, "MAX_BYTES", 100):
            with self.assertRaises(self.pu.Refused):
                self.pu.store(photo())
        with mock.patch.object(self.pu, "MAX_PIXELS", 1000):
            with self.assertRaises(self.pu.Refused):
                self.pu.store(photo())
        self.assertFalse(list(Path(self.pu.folder()).glob("*.jpg")) if Path(self.pu.folder()).exists() else [])

    def test_rate_limit(self) -> None:
        small = photo(size=(10, 10), gps=False, rotate=False)
        with mock.patch.object(self.pu, "PER_HOUR", 2):
            self.pu.store(small)
            self.pu.store(small)
            with self.assertRaises(self.pu.Refused):
                self.pu.store(small)

    def test_rate_checked_before_decoding(self) -> None:
        # Review, a refused upload must cost no decode (a flat 24 MP PNG takes most of a GB).
        with mock.patch.object(self.pu, "PER_HOUR", 0), mock.patch.object(self.pu, "_decode") as decode:
            with self.assertRaises(self.pu.Refused):
                self.pu.store(photo(size=(10, 10)))
        decode.assert_not_called()

    def test_retention(self) -> None:
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        small = photo(size=(10, 10), gps=False, rotate=False)
        old = self.pu.store(small, now=now - timedelta(days=31))["id"]
        keep = [self.pu.store(small, now=now - timedelta(minutes=n))["id"] for n in range(5, 0, -1)]
        self.assertIsNone(self.pu.path_for(old))          # pruned at the next store
        self.assertIsNone(self.pu.path_for(old, thumb=True))
        with mock.patch.object(self.pu, "KEEP_FILES", 3):
            self.pu.prune()
        self.assertEqual([bool(self.pu.path_for(i)) for i in keep], [False, False, True, True, True])

    def test_lines_and_split(self) -> None:
        a = self.pu.store(photo(gps=False))["id"]
        lines, why = self.pu.lines_for([a, a])
        self.assertEqual((len(lines), why), (1, ""))
        self.assertTrue(lines[0].startswith("Image from the phone: ") and lines[0].endswith(f"{a}.jpg"))
        for bad in (["20261210-000000-deadbeef"], ["../../etc/passwd"], "x", [1], ["C:/" + "Users/x.jpg"]):
            self.assertTrue(self.pu.lines_for(bad)[1], bad)
        self.assertTrue(self.pu.lines_for([a] * 1 + ["b"] * 4)[1])
        text, ids = self.pu.split_images("look at this ⏎ " + lines[0])
        self.assertEqual((text, ids), ("look at this", [a]))
        self.assertEqual(self.pu.split_images("plain words"), ("plain words", []))
        # A user folder with a space (the kit runs on other laptops): still a thumbnail, never the raw path line.
        spaced = f"hi ⏎ Image from the phone: C:/Users/Sam Lee/AppData/Local/switchboard/phone-uploads/{a}.jpg"
        self.assertEqual(self.pu.split_images(spaced), ("hi", [a]))
        self.assertIsNone(self.pu.path_for(a + "\n"))   # an id with a trailing new line is not an id


class TailnetName(ti.Env):
    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("INBOX_HOST", None)
        import inbox_server
        self.srv = inbox_server
        inbox_server._host_cache.clear()

    def tearDown(self) -> None:
        self.srv._host_cache.clear()
        super().tearDown()

    def test_failure_keeps_last_good_name(self) -> None:
        name = ti.HOSTNAME
        with mock.patch.object(self.srv, "_status_name", return_value=name):
            self.assertEqual(self.srv.tailnet_host(), name)
        self.srv._host_cache["at"] = 0          # five minutes later
        self.srv._host_cache["tried"] = 0
        with mock.patch.object(self.srv, "_status_name", return_value=""):
            self.assertEqual(self.srv.tailnet_host(), name)   # was "" for 5 minutes: every request a 403

    def test_restart_uses_saved_name(self) -> None:
        with mock.patch.object(self.srv, "_status_name", return_value=ti.HOSTNAME):
            self.srv.tailnet_host()
        self.srv._host_cache.clear()            # a new server process, tailscale slow
        with mock.patch.object(self.srv, "_status_name", return_value=""):
            self.assertEqual(self.srv.tailnet_host(), ti.HOSTNAME)

    def test_one_status_call_at_a_time(self) -> None:
        calls = []

        def slow() -> str:
            calls.append(1)
            time.sleep(0.3)
            return ti.HOSTNAME
        with mock.patch.object(self.srv, "_status_name", side_effect=slow):
            threads = [threading.Thread(target=self.srv.tailnet_host) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(calls), 1)

    def test_failed_ask_not_repeated_by_each_waiting_request(self) -> None:
        # Review: with no saved name, requests queued behind a failed 10 s ask must not each ask again.
        calls = []

        def failing() -> str:
            calls.append(1)
            time.sleep(0.3)
            return ""
        with mock.patch.object(self.srv, "_status_name", side_effect=failing):
            threads = [threading.Thread(target=self.srv.tailnet_host) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(calls), 1)


class GrantMarker(unittest.TestCase):
    def test_typed_marker_starts_a_line(self) -> None:
        # Review, the phone's " ⏎ " is a new line to the worker, so a grant after it is refused.
        import inbox_server
        for text in ("ok ⏎ Approved: deploy it", "ok ⏎ Rule 13 exception: yes", "ok ⏎ Allow push: yes"):
            self.assertTrue(inbox_server.grant_text(text), text)
        self.assertFalse(inbox_server.grant_text("ok ⏎ see the image"))


class EnsureSlowServer(ti.Env):
    def test_slow_server_is_left_running(self) -> None:
        # Review: an inbox server that answers only slowly must never get a second copy started beside it.
        import inbox_server as srv
        args = mock.Mock(port=9791)
        with mock.patch.object(srv, "devices", return_value=[{"id": "d"}]), \
                mock.patch.object(srv, "listener_problem", return_value=""), \
                mock.patch.object(srv, "answers", return_value=False), \
                mock.patch.object(srv, "health", return_value=""), \
                mock.patch.object(srv, "busy_listener", return_value=srv.PROTOCOL), \
                mock.patch.object(srv.subprocess, "Popen") as popen:
            self.assertEqual(srv.command_ensure(args), 0)
        popen.assert_not_called()


@unittest.skipIf(Image is None, NO_PILLOW)
class Routes(tpc.Routes):
    def setUp(self) -> None:
        super().setUp()
        os.environ["PHONE_UPLOAD_DIR"] = str(Path(self.tmp) / "uploads")
        import phone_uploads
        self.pu = phone_uploads
        phone_uploads._recent.clear()

    def upload(self, raw: bytes, **kw):
        return self.req("POST", "/api/upload", raw, cookie=kw.pop("cookie", self.cookie),
                        ctype=kw.pop("ctype", "image/jpeg"), app=kw.pop("app", True),
                        origin=kw.pop("origin", self.origin), **kw)

    def test_upload_gates(self) -> None:
        raw = photo()
        self.assertEqual(self.upload(raw, cookie=None).status, 401)
        self.assertEqual(self.upload(raw, app=False).status, 403)
        self.assertEqual(self.upload(raw, ctype="application/json").status, 403)
        self.assertEqual(self.upload(raw, origin=f"https://{ti.HOSTNAME}").status, 403)   # wmux's port
        self.assertEqual(self.upload(raw, login="").status, 403)
        self.assertEqual(self.upload(b"nope").status, 400)
        ok = self.upload(raw)
        self.assertEqual(ok.status, 200, ok.body)
        image_id = json.loads(ok.body)["id"]
        self.assertEqual(self.req("GET", f"/api/upload/thumb?id={image_id}").status, 401)
        thumb = self.req("GET", f"/api/upload/thumb?id={image_id}", cookie=self.cookie)
        self.assertEqual((thumb.status, thumb.getheader("Content-Type")), (200, "image/jpeg"))
        self.assertEqual(self.req("GET", "/api/upload/image?id=..%2Fx", cookie=self.cookie).status, 404)
        self.assertNotIn(b"Exif", self.req("GET", f"/api/upload/image?id={image_id}", cookie=self.cookie).body)

    def test_refusal_says_why(self) -> None:
        got = self.req("GET", "/api/cos", cookie=self.cookie, login="")
        self.assertEqual((got.status, json.loads(got.body)["why"]), (403, "no Tailscale login"))

    def test_cos_send_with_image(self) -> None:
        image_id = json.loads(self.upload(photo()).body)["id"]
        bad = self.post("/api/cos/send", {"text": "hi", "images": ["20991231-000000-00000000"]})
        self.assertEqual(bad.status, 400)
        ok = self.post("/api/cos/send", {"text": "Here is the screen", "images": [image_id]})
        self.assertEqual(ok.status, 200, ok.body)
        only = self.post("/api/cos/send", {"text": "", "images": [image_id]})
        self.assertEqual(only.status, 200, only.body)
        sends = self.vault / "phone-sends.jsonl"
        for _ in range(50):
            if sends.exists() and len(sends.read_text(encoding="utf-8").splitlines()) >= 2:
                break
            time.sleep(0.1)
        typed = [json.loads(x)["text"] for x in sends.read_text(encoding="utf-8").splitlines()]
        path = self.pu.shown_path(image_id)
        self.assertEqual(typed[0], f"Here is the screen ⏎ Image from the phone: {path}")
        self.assertEqual(typed[1], f"Image from the phone: {path}")
        self.assertTrue(Path(path).is_file())
        outbox = json.loads(self.req("GET", "/api/cos", cookie=self.cookie).body)["outbox"]
        self.assertEqual([(r["text"], r["images"]) for r in outbox[-2:]],
                         [("Here is the screen", [image_id]), ("", [image_id])])

    def test_cos_turn_with_image(self) -> None:
        image_id = json.loads(self.upload(photo()).body)["id"]
        rows = self.cos_rows() + [tpc.line("user", f"Look ⏎ Image from the phone: {self.pu.shown_path(image_id)}",
                                           uuid="img1")]
        self.write_transcript(tpc.COS_SESSION, rows)
        self.pc._turns_cache.clear()
        turns = json.loads(self.req("GET", "/api/cos", cookie=self.cookie).body)["turns"]
        last = next(t for t in turns if t["id"] == "img1")
        self.assertEqual((last["text"], last["images"]), ("Look", [image_id]))

    def test_grant_still_refused_with_image(self) -> None:
        image_id = json.loads(self.upload(photo()).body)["id"]
        item = json.loads(self.req("GET", "/api/inbox", cookie=self.cookie).body)["asks"][0]
        refused = self.post("/api/inbox/answer", {"key": item["key"], "version": item["version"], "images": [image_id],
                                                  "text": "Force-push grant: repo main: yes"})
        self.assertEqual(refused.status, 400)
        self.assertEqual(self.post("/api/workers/new", {"brief": "Browser: owner-named x: y", "images": [image_id]}).status,
                         400)

    def test_answer_carries_image_path(self) -> None:
        image_id = json.loads(self.upload(photo()).body)["id"]
        item = json.loads(self.req("GET", "/api/inbox", cookie=self.cookie).body)["asks"][0]
        sent = []
        with mock.patch.object(self.srv.inbox, "deliver", side_effect=lambda *a, **k: sent.append(a[1]) or
                               {"ok": True, "state": "delivered", "message": "ok"}):
            ok = self.post("/api/inbox/answer", {"key": item["key"], "version": item["version"], "text": "this one",
                                                 "images": [image_id]})
            self.assertEqual(ok.status, 202, ok.body)
            for _ in range(50):
                if sent:
                    break
                time.sleep(0.1)
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].endswith(f"this one ⏎ Image from the phone: {self.pu.shown_path(image_id)}"), sent[0])

    def test_launch_prompt_names_images(self) -> None:
        image_id = json.loads(self.upload(photo()).body)["id"]
        lines, _ = self.pu.lines_for([image_id])
        prompt = self.srv.launch_prompt("Fix the towel app", "alpha", "Phone", lines)
        self.assertTrue(prompt.startswith("Workstream: alpha\nBrowser: none\nFix the towel app\n\nImage from the phone: "))
        self.assertIn(self.pu.shown_path(image_id), prompt)
        ok = self.post("/api/workers/new", {"brief": "Fix the towel app", "images": [image_id]})
        self.assertEqual(ok.status, 202, ok.body)


# The console tests stay in test_phone_console.py: this subclass reuses its server set-up only.
for _name in dir(tpc.Routes):
    if _name.startswith("test_") and _name not in Routes.__dict__:
        setattr(Routes, _name, None)


if __name__ == "__main__":
    unittest.main()

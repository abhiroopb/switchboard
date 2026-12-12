#!/usr/bin/env python3
"""The Inbox's time budget: a slow build never leaves the app on "Loading…".

A kept view answers at once while its inputs are unchanged; a build over the budget gives the last good Inbox marked
stale; with no Inbox built yet the request gets InboxBusy (a 503 the app shows as "busy" and retries); one build runs
at a time; an owner action makes the next request build fresh."""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("SWITCHBOARD_TEST_SANDBOX", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import inbox  # noqa: E402
import inbox_server  # noqa: E402
import phone_console  # noqa: E402
import phone_workers  # noqa: E402


class BudgetTest(unittest.TestCase):
    def setUp(self) -> None:
        left = inbox_server._view_state.get("thread")
        if left is not None and left.is_alive():   # a build from the last test must not land in this one
            left.join(5)
        inbox_server._view_cache.clear()
        inbox_server._view_state.update(thread=None, event=None, gen=0, error="")
        self.key = ["k1"]
        self.builds = 0
        self.delay = 0.0
        self.release = threading.Event()
        self.release.set()

        def build() -> dict:
            self.builds += 1
            n = self.builds
            self.release.wait(5)
            time.sleep(self.delay)
            return {"asks": [], "version": f"v{n}"}

        self.addCleanup(mock.patch.stopall)
        mock.patch.object(inbox_server, "inbox_view", side_effect=lambda **_: build()).start()
        # The key also carries the owner-action generation, as the real one does.
        mock.patch.object(inbox_server, "_view_key",
                          side_effect=lambda: (self.key[0], inbox_server._view_state["gen"])).start()

    def wait_build(self) -> None:
        event = inbox_server._view_state["event"]
        if event is not None:
            event.wait(5)

    def test_kept_view_answers_without_a_build(self) -> None:
        first = inbox_server.inbox_view_fast(budget=2)
        self.assertEqual(first["version"], "v1")
        for _ in range(20):
            self.assertEqual(inbox_server.inbox_view_fast(budget=2)["version"], "v1")
        self.assertEqual(self.builds, 1)

    def test_changed_input_answers_kept_then_builds_again(self) -> None:
        # A moved input never makes the phone wait; the next request gets the new build.
        inbox_server.inbox_view_fast(budget=2)
        self.key[0] = "k2"
        self.assertEqual(inbox_server.inbox_view_fast(budget=2)["version"], "v1")
        self.wait_build()
        self.assertEqual(inbox_server.inbox_view_fast(budget=2)["version"], "v2")

    def test_first_build_over_budget_is_busy_not_a_hang(self) -> None:
        self.release.clear()
        started = time.time()
        with self.assertRaises(inbox_server.InboxBusy):
            inbox_server.inbox_view_fast(budget=0.2)
        self.assertLess(time.time() - started, 2)
        self.release.set()
        self.wait_build()
        self.assertEqual(inbox_server.inbox_view_fast(budget=2)["version"], "v1")

    def test_slow_rebuild_answers_last_good_at_once(self) -> None:
        inbox_server.inbox_view_fast(budget=2)
        self.key[0] = "k2"
        self.release.clear()
        started = time.time()
        view = inbox_server.inbox_view_fast(budget=5)
        self.assertLess(time.time() - started, 0.5)      # never the budget's wait: a slow link showed "Loading…"
        self.assertEqual(view["version"], "v1")
        self.assertNotIn("stale", view)                  # young: shown as it is
        self.release.set()
        self.wait_build()
        fresh = inbox_server.inbox_view_fast(budget=2)
        self.assertEqual(fresh["version"], "v2")
        self.assertNotIn("stale", fresh)

    def test_old_kept_view_is_marked_stale(self) -> None:
        inbox_server.inbox_view_fast(budget=2)
        inbox_server._view_cache["at"] -= inbox_server.VIEW_STALE_S + 1
        self.key[0] = "k2"
        self.release.clear()
        view = inbox_server.inbox_view_fast(budget=5)
        self.assertEqual(view["version"], "v1")
        self.assertTrue(view["stale"])
        self.assertTrue(view["stale_at"])
        self.assertNotIn("stale", inbox_server._view_cache["view"])   # the kept view is never marked
        self.release.set()
        self.wait_build()

    def test_one_build_at_a_time(self) -> None:
        self.release.clear()
        threads = [threading.Thread(target=lambda: self._try(0.1)) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.release.set()
        self.wait_build()
        self.assertEqual(self.builds, 1)

    def _try(self, budget: float) -> None:
        try:
            inbox_server.inbox_view_fast(budget=budget)
        except inbox_server.InboxBusy:
            pass

    def test_owner_action_invalidates(self) -> None:
        inbox_server.inbox_view_fast(budget=2)
        inbox_server.invalidate_view()
        self.assertEqual(inbox_server.inbox_view_fast(budget=2)["version"], "v2")

    def test_failed_build_keeps_last_good(self) -> None:
        inbox_server.inbox_view_fast(budget=2)
        self.key[0] = "k2"
        inbox_server._view_cache["at"] -= inbox_server.VIEW_STALE_S + 1
        with mock.patch.object(inbox_server, "inbox_view", side_effect=RuntimeError("boom")):
            view = inbox_server.inbox_view_fast(budget=2)
            self.wait_build()
        self.assertEqual(view["version"], "v1")
        self.assertTrue(view["stale"])

    def test_build_running_at_an_owner_action_is_not_fresh(self) -> None:
        inbox_server.inbox_view_fast(budget=2)          # v1 kept
        self.key[0] = "k2"
        self.release.clear()
        inbox_server._kick_view_build()                 # a build starts with key k2 (the sweep, say)
        time.sleep(0.05)
        inbox_server.invalidate_view()                  # the owner swipes while it runs
        self.release.set()
        view = inbox_server.inbox_view_fast(budget=3)
        self.assertEqual(view["version"], "v3")         # built after the swipe, never the k2 build passed off as fresh
        self.assertNotIn("stale", view)

    def test_every_build_failing_is_an_error_not_busy(self) -> None:
        with mock.patch.object(inbox_server, "inbox_view", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError) as caught:
                inbox_server.inbox_view_fast(budget=1)
        self.assertNotIsInstance(caught.exception, inbox_server.InboxBusy)

    def test_waiting_summary_never_waits_past_its_budget(self) -> None:
        self.release.clear()
        started = time.time()
        self.assertEqual(inbox_server.waiting_summary(), {})
        self.assertLess(time.time() - started, 4.5)
        self.release.set()
        self.wait_build()


class SavedViewTest(unittest.TestCase):
    """The last good Inbox survives a restart, so the first request after one never waits on the
    12 to 14 s cold build."""

    def setUp(self) -> None:
        import tempfile
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patcher = mock.patch.dict(os.environ, {"INBOX_STATE_DIR": self.dir.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        inbox_server._view_cache.clear()
        inbox_server._view_state.update(thread=None, event=None, gen=0, error="")
        self.view = {"protocol": inbox_server.protocol_version(inbox_server.PROTOCOL), "asks": [], "version": "vs"}

    def test_saved_view_answers_after_a_restart(self) -> None:
        inbox_server._save_view(self.view, phone_workers._stamp_text(phone_console.root()))
        self.assertTrue(inbox_server.load_saved_view())
        release = threading.Event()
        with mock.patch.object(inbox_server, "inbox_view", side_effect=lambda **_: release.wait(5) and
                               {"asks": [], "version": "vnew"}):
            started = time.time()
            self.assertEqual(inbox_server.inbox_view_fast(budget=5)["version"], "vs")
            self.assertLess(time.time() - started, 0.5)
            release.set()
            inbox_server._view_state["event"].wait(5)
        self.assertEqual(inbox_server.inbox_view_fast(budget=5)["version"], "vnew")

    def test_owner_action_after_a_restart_waits_for_a_fresh_build(self) -> None:
        # Code review: the saved view still holds the card the owner just answered on the phone.
        inbox_server._save_view(self.view, phone_workers._stamp_text(phone_console.root()))
        self.assertTrue(inbox_server.load_saved_view())
        inbox_server.invalidate_view()
        with mock.patch.object(inbox_server, "inbox_view", side_effect=lambda **_: {"asks": [], "version": "fresh"}):
            self.assertEqual(inbox_server.inbox_view_fast(budget=5)["version"], "fresh")

    def test_saved_at_most_every_few_minutes(self) -> None:
        inbox_server._view_saved["at"] = 0.0
        versions = iter(["a", "b", "c"])
        with mock.patch.object(inbox_server, "inbox_view", side_effect=lambda **_: {"version": next(versions)}), \
                mock.patch.object(inbox_server, "_save_view", wraps=inbox_server._save_view) as saved:
            for _ in range(3):
                inbox_server.invalidate_view()
                inbox_server._kick_view_build().wait(5)
        self.assertEqual(saved.call_count, 1)

    def test_other_protocol_or_old_view_is_not_loaded(self) -> None:
        inbox_server._save_view({**self.view, "protocol": 1})
        self.assertFalse(inbox_server.load_saved_view())
        inbox.write_json(Path(self.dir.name) / inbox_server.VIEW_DISK_FILE, {"at": time.time() - 90000, "view": self.view})
        self.assertFalse(inbox_server.load_saved_view())

    def test_saved_view_needs_the_privacy_lists_it_was_masked_under(self) -> None:
        """Security review: an identifier or private workstream added after a save must reach the
        Inbox shown after a restart. Wrong impls: no stamp; a stamp read after the build; a stampless copy accepted
        on file times."""
        vault = Path(self.dir.name) / "vault"
        lists = vault / "system" / "config" / "private-workstreams.txt"
        lists.parent.mkdir(parents=True)
        lists.write_text("one\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PHONE_ROOT": str(vault),
                                          "SWITCHBOARD_PRIVATE_IDENTIFIERS": str(vault / "local" / "ids.txt")}):
            stamp = phone_workers._stamp_text(vault)
            inbox_server._save_view(self.view, stamp)
            self.assertTrue(inbox_server.load_saved_view())
            inbox_server._view_cache.clear()
            lists.write_text("one\ntwo\n", encoding="utf-8")
            self.assertFalse(inbox_server.load_saved_view())          # the lists moved since the save
            inbox_server._save_view(self.view)                         # a copy from before stamps existed
            self.assertFalse(inbox_server.load_saved_view())          # file times cannot vouch for it (Dropbox)
            # A list changed during the build: that build is never saved.
            inbox_server._view_saved["at"] = 0.0
            inbox_server._view_cache.clear()
            (Path(self.dir.name) / inbox_server.VIEW_DISK_FILE).unlink()

            def changes(**_):
                lists.write_text("four\n", encoding="utf-8")
                return {"protocol": self.view["protocol"], "asks": [], "version": "mid"}
            with mock.patch.object(inbox_server, "inbox_view", side_effect=changes):
                inbox_server._kick_view_build().wait(5)
            self.assertFalse((Path(self.dir.name) / inbox_server.VIEW_DISK_FILE).exists())

    def test_a_test_never_writes_live_state(self) -> None:
        with mock.patch.dict(os.environ, {"SWITCHBOARD_TEST_SANDBOX": "1"}):
            os.environ.pop("INBOX_STATE_DIR")
            with mock.patch.object(inbox, "write_json") as wrote:
                inbox_server._save_view(self.view, phone_workers._stamp_text(phone_console.root()))
            wrote.assert_not_called()


class LeanReplyTest(unittest.TestCase):
    def test_twin_fields_dropped_only_when_the_twin_is_set(self) -> None:
        view = {"asks": [{"key": "a", "body": "full", "context": "full", "situation": "s", "summary": "sum"}],
                "done": [{"key": "b", "body": "", "context": "only this", "situation": "", "summary": "only that"}],
                "counts": {"needs_you": 1}}
        lean = inbox_server.lean_view(view)
        self.assertEqual(lean["asks"][0], {"key": "a", "body": "full", "situation": "s"})
        self.assertEqual(lean["done"][0]["context"], "only this")
        self.assertEqual(lean["done"][0]["summary"], "only that")
        self.assertIn("context", view["asks"][0])        # the kept view is untouched
        self.assertEqual(lean["counts"], view["counts"])


class JsonGzipTest(unittest.TestCase):
    def reply(self, body: bytes, accept: str) -> tuple[dict, bytes]:
        import io
        handler = inbox_server.Handler.__new__(inbox_server.Handler)
        handler.headers = {"Accept-Encoding": accept}
        handler.command = "GET"
        handler.wfile = io.BytesIO()
        sent: dict[str, str] = {}
        handler.send_response = lambda code: None
        handler.send_header = lambda k, v: sent.__setitem__(k, v)
        handler.end_headers = lambda: None
        handler.send_bytes(200, body, "application/json; charset=utf-8")
        return sent, handler.wfile.getvalue()

    def test_json_over_1_kb_is_gzipped_when_asked(self) -> None:
        import gzip, json
        body = json.dumps({"done": [{"body": "word " * 40} for _ in range(40)]}).encode()
        sent, out = self.reply(body, "gzip")
        self.assertEqual(sent.get("Content-Encoding"), "gzip")
        self.assertEqual(gzip.decompress(out), body)
        self.assertLess(len(out), len(body) // 4)
        sent, out = self.reply(body, "")
        self.assertNotIn("Content-Encoding", sent)
        self.assertEqual(out, body)
        sent, out = self.reply(b'{"ok": true}', "gzip")
        self.assertNotIn("Content-Encoding", sent)       # small replies go as they are


if __name__ == "__main__":
    unittest.main()

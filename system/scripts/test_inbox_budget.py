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

import inbox_server  # noqa: E402


class BudgetTest(unittest.TestCase):
    def setUp(self) -> None:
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

    def test_changed_input_builds_again(self) -> None:
        inbox_server.inbox_view_fast(budget=2)
        self.key[0] = "k2"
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

    def test_slow_rebuild_gives_last_good_marked_stale(self) -> None:
        inbox_server.inbox_view_fast(budget=2)
        self.key[0] = "k2"
        self.release.clear()
        started = time.time()
        view = inbox_server.inbox_view_fast(budget=0.2)
        self.assertLess(time.time() - started, 2)
        self.assertEqual(view["version"], "v1")
        self.assertTrue(view["stale"])
        self.assertTrue(view["stale_at"])
        self.assertNotIn("stale", inbox_server._view_cache["view"])   # the kept view is never marked
        self.release.set()
        self.wait_build()
        fresh = inbox_server.inbox_view_fast(budget=2)
        self.assertEqual(fresh["version"], "v2")
        self.assertNotIn("stale", fresh)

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
        with mock.patch.object(inbox_server, "inbox_view", side_effect=RuntimeError("boom")):
            view = inbox_server.inbox_view_fast(budget=2)
        self.assertEqual(view["version"], "v1")
        self.assertTrue(view["stale"])

    def test_build_running_at_an_owner_action_is_not_fresh(self) -> None:
        inbox_server.inbox_view_fast(budget=2)          # v1 kept
        self.key[0] = "k2"
        self.release.clear()
        inbox_server._kick_view_build()                 # a build starts with key k2 (the sweep, say)
        time.sleep(0.05)
        self.key[0] = "k3"                              # the owner swipes while it runs
        self.release.set()
        view = inbox_server.inbox_view_fast(budget=3)
        self.assertEqual(view["version"], "v3")         # built from k3, never the k2 build passed off as fresh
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


if __name__ == "__main__":
    unittest.main()

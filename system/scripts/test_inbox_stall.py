#!/usr/bin/env python3
"""Pins the Switchboard server stall fixes (Dec 10 2026, "Looks like switchboard still can't reach").

Wrong impls these catch: a timed-out helper whose grandchild keeps the caller waiting past its bound (the wmux tab list
runs python then node); a CoS watch that starts wmux with no device looking; a stall guard that restarts on one miss,
counts a laptop sleep as a miss, or ignores requests that never end; `ensure` that leaves a server holding the port
but answering nothing, stops a program that is not the inbox server, or alerts when the restart worked.

Run: python3 system/scripts/test_inbox_stall.py
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
os.environ.setdefault("SWITCHBOARD_TEST_SANDBOX", "1")

import bounded_run  # noqa: E402


class BoundedRun(unittest.TestCase):
    def test_timeout_ends_the_whole_tree_within_bound(self) -> None:
        # The child starts a grandchild that sleeps 60 s holding the same stdout pipe, then the child sleeps too.
        grandchild = "import time; time.sleep(60)"
        child = ("import subprocess, sys, time; "
                 f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]); time.sleep(60)")
        start = time.time()
        how, out = bounded_run.run_status([sys.executable, "-c", child], 1.5)
        took = time.time() - start
        self.assertEqual((how, out), ("timeout", None))
        self.assertLess(took, 15, f"took {took:.1f} s")   # subprocess.run waited the grandchild's full 60 s

    def test_finished_child_with_a_lingering_grandchild_is_ok(self) -> None:
        # Code review: the child printed its answer and exited 0, but a grandchild kept the pipe open; that came back
        # as "timeout" and the grandchild lived on. Now it is "ok" with the output, and the grandchild is stopped.
        grandchild = "import os, time; open(os.environ['GC_PID'], 'w').write(str(os.getpid())); time.sleep(25)"
        child = ("import subprocess, sys, time; "
                 f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]); time.sleep(0.8); print('done')")
        pid_file = Path(tempfile.mkdtemp()) / "gc.pid"
        how, out = bounded_run.run_status([sys.executable, "-c", child], 4, env={**os.environ, "GC_PID": str(pid_file)})
        self.assertEqual(how, "ok")
        self.assertEqual((out.returncode, out.stdout.strip()), (0, "done"))
        if os.name == "nt":
            pid = int(pid_file.read_text())
            time.sleep(0.5)
            alive = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
            self.assertNotIn(str(pid), alive)

    def test_ok_and_nostart(self) -> None:
        how, out = bounded_run.run_status([sys.executable, "-c", "print('hi')"], 20)
        self.assertEqual(how, "ok")
        self.assertEqual((out.returncode, out.stdout.strip()), (0, "hi"))
        self.assertEqual(bounded_run.run_status([str(SCRIPTS / "no-such-program.exe")], 5), ("nostart", None))
        self.assertIsNone(bounded_run.run([str(SCRIPTS / "no-such-program.exe")], 5))


class Demand(unittest.TestCase):
    def setUp(self) -> None:
        import phone_console
        self.pc = phone_console
        self.saved = dict(phone_console._demand)

    def tearDown(self) -> None:
        self.pc._demand.clear()
        self.pc._demand.update(self.saved)

    def stop_watch(self, watch: dict) -> None:
        # Code review: the test's watch thread kept running into later tests. End it before anything else runs.
        self.pc._watch_stop.set()
        self.pc._watch_wake.set()
        thread = watch.get("thread")
        if thread:
            thread.join(10)
        self.pc._watch_stop.clear()
        self.pc._watch_wake.clear()

    def test_demand_window(self) -> None:
        self.pc._demand["at"] = 0.0
        self.assertFalse(self.pc.in_demand())
        self.pc._watch_wake.clear()
        self.pc.note_demand()
        self.assertTrue(self.pc.in_demand())
        self.assertTrue(self.pc._watch_wake.is_set())        # a resting watch wakes at once
        self.pc._demand["at"] = time.time() - self.pc.DEMAND_S - 1
        self.assertFalse(self.pc.in_demand())

    def test_resting_watch_starts_no_programs(self) -> None:
        # With no device on CoS, the watch loop must not read wmux (each read starts node) or the transcript.
        self.pc._demand["at"] = 0.0
        calls: list[str] = []
        watch: dict = {}
        with mock.patch.object(self.pc, "cos_transcript", side_effect=lambda: calls.append("t")), \
             mock.patch.object(self.pc, "cos_status", side_effect=lambda: calls.append("s") or {}), \
             mock.patch.object(self.pc, "_watch", watch):
            self.addCleanup(self.stop_watch, watch)
            self.pc.start_cos_watch()
            time.sleep(1.3)
            self.assertEqual(calls, [])
            self.pc.note_demand()
            deadline = time.time() + 5
            while not calls and time.time() < deadline:
                time.sleep(0.05)
            self.assertIn("t", calls)                           # demand wakes it
            self.pc._demand["at"] = 0.0                         # rest again so the thread stops reading
            time.sleep(0.6)

    def test_idle_cos_target_is_cached_longer(self) -> None:
        self.assertGreater(self.pc.COS_IDLE_S, 20)


class Guard(unittest.TestCase):
    def setUp(self) -> None:
        import inbox_server
        self.srv = inbox_server
        self.srv.INFLIGHT.clear()

    def tearDown(self) -> None:
        self.srv.INFLIGHT.clear()

    def test_two_misses_in_a_row_restart(self) -> None:
        answers = iter([False, True, False, False])
        g = self.srv.StallGuard(lambda: next(answers), every=20)
        t = g.last
        self.assertEqual(g.step(t + 20), "miss")
        self.assertEqual(g.step(t + 40), "ok")                  # an answer starts the count over
        self.assertEqual(g.step(t + 60), "miss")
        self.assertEqual(g.step(t + 80), "restart")

    def test_a_sleep_gap_starts_the_count_over(self) -> None:
        g = self.srv.StallGuard(lambda: False, every=20)
        t = g.last
        self.assertEqual(g.step(t + 20), "miss")
        self.assertEqual(g.step(t + 20 + 4 * 3600), "ok")      # the laptop slept 4 h: this check judges nothing
        self.assertEqual(g.step(t + 20 + 4 * 3600 + 20), "miss")   # the count starts over
        self.assertEqual(g.step(t + 20 + 4 * 3600 + 40), "restart")

    def test_stuck_requests(self) -> None:
        now = time.monotonic()
        old = now - self.srv.STUCK_S - 5
        self.srv.INFLIGHT.update({1: [old, "/api/events"], 2: [now - 3, "/api/cos"], 3: [old, "/file"]})
        self.assertEqual([r for _, _, r in self.srv.stuck_requests(now)], ["/api/events"])   # a long file send is fine
        g = self.srv.StallGuard(lambda: True, every=20)
        t = g.last
        self.assertEqual(g.step(t + 20, now), "stuck")          # evidence once
        self.assertEqual(g.step(t + 40, now), "ok")
        self.srv.INFLIGHT.update({4: [old, "/api/inbox"], 5: [old, "/api/workers"]})
        self.assertEqual(g.step(t + 60, now), "ok")             # three stuck, but two only just now
        self.assertEqual(g.step(t + 80, now), "restart")        # the same three on the next check: restart

    def test_requests_across_a_standby_never_restart(self) -> None:
        # Code review: requests in flight when the laptop slept look old on resume. The first check after a gap judges
        # nothing, and the resumed requests finish before the next one.
        now = time.monotonic()
        old = now - self.srv.STUCK_S - 5
        self.srv.INFLIGHT.update({1: [old, "/api/events"], 2: [old, "/api/cos"], 3: [old, "/api/inbox"]})
        g = self.srv.StallGuard(lambda: True, every=20)
        g.stuck_before = {1, 2, 3}
        t = g.last
        self.assertEqual(g.step(t + 4 * 3600, now), "ok")
        self.srv.INFLIGHT.clear()
        self.assertEqual(g.step(t + 4 * 3600 + 20, now), "ok")

    def test_a_second_stall_soon_after_a_restart_does_not_restart(self) -> None:
        tmp = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, {"INBOX_PRIVATE_DIR": tmp}):
            self.assertFalse(self.srv.guard_restarted_recently())
            self.srv.note_guard_restart()
            self.assertTrue(self.srv.guard_restarted_recently())
            self.assertFalse(self.srv.guard_restarted_recently(time.time() + self.srv.GUARD_GAP_S + 1))

    def test_draining_server_fails_its_health_check(self) -> None:
        from http.server import ThreadingHTTPServer
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.srv.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        port = httpd.server_address[1]
        try:
            self.assertEqual(self.srv.health(port, 5.0), self.srv.PROTOCOL)
            self.srv.DRAINING.set()
            self.assertEqual(self.srv.health(port, 5.0), "")     # `ensure` will not keep it as healthy
        finally:
            self.srv.DRAINING.clear()
            httpd.shutdown()
            httpd.server_close()

    def test_stack_dump_names_threads_not_data(self) -> None:
        text = self.srv.stack_dump()
        self.assertIn("--- thread MainThread", text)
        self.assertIn("test_inbox_stall.py", text)

    def test_handler_tracks_requests_in_flight(self) -> None:
        from http.server import ThreadingHTTPServer
        import http.client
        seen: list[dict] = []
        real = self.srv.Handler.do_GET

        def spy(handler) -> None:
            seen.append({k: v[1] for k, v in self.srv.INFLIGHT.items()})
            real(handler)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.srv.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(self.srv.Handler, "do_GET", spy):
                conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
                conn.request("GET", "/healthz?x=secret")
                self.assertEqual(conn.getresponse().status, 200)
                conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertEqual(list(seen[0].values()), ["/healthz"])  # the route only, never the query
        time.sleep(0.1)
        self.assertEqual(self.srv.INFLIGHT, {})


class EnsureHung(unittest.TestCase):
    def setUp(self) -> None:
        import inbox_server
        self.srv = inbox_server
        self.tmp = tempfile.mkdtemp()
        self.saved = dict(os.environ)
        os.environ["INBOX_PRIVATE_DIR"] = self.tmp
        self.ours = f'python "{Path(inbox_server.__file__).resolve()}" serve --port 9791'

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self.saved)

    def run_ensure(self, *, listener: tuple[int, str], after_start: bool, freed: bool = True):
        srv = self.srv
        started: list[list[str]] = []
        killed: list[list[str]] = []
        alerts: list[str] = []
        state = {"up": False}

        def fake_run(cmd, *a, **k):
            if cmd[0] == "taskkill":
                killed.append(cmd)
            class R:
                returncode = 0
                stdout = ""
            return R()

        def fake_popen(cmd, **k):
            started.append(cmd)
            state["up"] = after_start
            return mock.Mock()
        with mock.patch.object(srv, "devices", return_value=[{"label": "Phone"}]), \
             mock.patch.object(srv, "listener_problem", return_value=""), \
             mock.patch.object(srv.phone_uploads, "prune"), \
             mock.patch.object(srv, "health", side_effect=lambda *a, **k: srv.PROTOCOL if state["up"] else ""), \
             mock.patch.object(srv, "listener_info", return_value=listener), \
             mock.patch.object(srv, "port_free", return_value=freed), \
             mock.patch.object(srv, "alert_down", side_effect=alerts.append), \
             mock.patch.object(srv.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(srv.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(srv, "PROBE_GAP_S", 0), \
             mock.patch.object(srv.time, "sleep"), \
             mock.patch.object(srv.inbox, "log"):
            rc = srv.command_ensure(argparse.Namespace(port=59999))
        return rc, started, killed, alerts

    def test_hung_server_is_stopped_and_replaced(self) -> None:
        rc, started, killed, alerts = self.run_ensure(listener=(4321, self.ours),
                                                       after_start=True)
        self.assertEqual(rc, 0)
        self.assertEqual(killed, [["taskkill", "/T", "/F", "/PID", "4321"]])
        self.assertEqual(len(started), 1)
        self.assertEqual(alerts, [])                              # the restart worked: no alert

    def test_another_checkouts_server_is_never_stopped(self) -> None:
        # Code review: a worktree's ensure must never stop main's server (or a stale one replace a newer one).
        other = 'python "C:/elsewhere/switchboard/system/scripts/inbox_server.py" serve --port 9791'
        rc, started, killed, alerts = self.run_ensure(listener=(4321, other), after_start=False)
        self.assertEqual(killed, [])

    def test_other_program_on_the_port_is_never_stopped(self) -> None:
        rc, started, killed, alerts = self.run_ensure(listener=(4321, "python something_else.py"), after_start=False)
        self.assertEqual(killed, [])

    def test_failed_restart_alerts_once(self) -> None:
        rc, started, killed, alerts = self.run_ensure(listener=(4321, self.ours),
                                                       after_start=False)
        self.assertEqual(rc, 1)
        self.assertEqual(len(alerts), 1)

    def test_server_that_will_not_leave_the_port_alerts(self) -> None:
        rc, started, killed, alerts = self.run_ensure(listener=(4321, self.ours),
                                                       after_start=False, freed=False)
        self.assertEqual((rc, started), (1, []))
        self.assertEqual(len(alerts), 1)

    def test_port_free(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        try:
            self.assertFalse(self.srv.port_free(sock.getsockname()[1]))
        finally:
            sock.close()


import test_phone_console as tpc  # noqa: E402


class StreamAcrossRestart(tpc.Routes):
    """Dec 10 2026, 7:56 PM PT (the owner, on 5G): the CoS chat stopped at about 7:25 PM while CoS kept writing, around a
    server restart (7:19) and a CoS auto-compaction (7:33). A phone holding the old version must get every later turn
    from a restarted server, past a compaction boundary, at once."""

    def append(self, rows: list[dict]) -> None:
        import json as _json
        path = Path(os.environ["PHONE_COS_TRANSCRIPT"])
        with path.open("a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(_json.dumps(row) + "\n")

    def restart_server(self) -> None:
        from http.server import ThreadingHTTPServer
        self.httpd.shutdown()
        self.httpd.server_close()
        for cache in (self.pc._tail_cache, self.pc._turns_cache, self.pc._path_turns, self.pc._cache, self.pc._watch):
            cache.clear()      # a fresh process starts with nothing in memory
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), self.srv.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def test_restart_mid_stream_then_compaction(self) -> None:
        import json as _json
        first = _json.loads(self.req("GET", "/api/cos", cookie=self.cookie).body)
        held: dict = {}

        def hold() -> None:
            try:
                held["resp"] = self.req("GET", f"/api/cos?v={first['version']}&wait=20", cookie=self.cookie)
            except Exception as error:  # noqa: BLE001  the restart cuts it: the phone's poller retries
                held["error"] = type(error).__name__
        t = threading.Thread(target=hold)
        t.start()
        time.sleep(1.0)
        self.restart_server()                                   # mid-stream: the held request is cut or ends
        self.append([
            {"type": "system", "subtype": "compact_boundary", "uuid": "cb1", "timestamp": "2026-12-11T03:33:00Z",
             "content": "Conversation compacted"},
            tpc.line("user", "This session is being continued from a previous conversation. Summary: secret paths",
                     uuid="sum1", isCompactSummary=True, isVisibleInTranscriptOnly=True),
            tpc.line("assistant", [{"type": "text", "text": "Reply written after the compaction."}], mid="after1",
                     uuid="after1", timestamp="2026-12-11T03:40:00Z"),
        ])
        t.join(25)
        start = time.time()
        again = self.req("GET", f"/api/cos?v={first['version']}&wait=20", cookie=self.cookie)
        self.assertLess(time.time() - start, 5)                 # a changed feed answers at once, never held
        data = _json.loads(again.body)
        texts = [x["text"] for x in data["turns"]]
        self.assertEqual(texts[-1], "Reply written after the compaction.")
        self.assertFalse(any("secret paths" in x for x in texts))   # the summary itself never shows
        self.assertNotEqual(data["version"], first["version"])

    def test_same_server_follows_a_compaction_while_holding(self) -> None:
        import json as _json
        first = _json.loads(self.req("GET", "/api/cos", cookie=self.cookie).body)
        out: dict = {}
        t = threading.Thread(target=lambda: out.update(
            resp=self.req("GET", f"/api/cos?v={first['version']}&wait=20", cookie=self.cookie)))
        start = time.time()
        t.start()
        time.sleep(1.0)
        self.append([
            {"type": "system", "subtype": "compact_boundary", "uuid": "cb2", "timestamp": "2026-12-11T03:33:00Z"},
            tpc.line("assistant", [{"type": "text", "text": "Still streaming after compaction."}], mid="after2",
                     uuid="after2", timestamp="2026-12-11T03:41:00Z"),
        ])
        t.join(25)
        self.assertLess(time.time() - start, 10)                # the held request woke on the change
        data = _json.loads(out["resp"].body)
        deadline = time.time() + 10
        while data["turns"][-1]["text"] != "Still streaming after compaction." and time.time() < deadline:
            # An early answer (the watch's first build) is fine: the phone asks again with the new version at once.
            data = _json.loads(self.req("GET", f"/api/cos?v={data['version']}&wait=5", cookie=self.cookie).body)
        self.assertEqual(data["turns"][-1]["text"], "Still streaming after compaction.")
        self.assertLess(time.time() - start, 15)



class OutboxAcrossRestart(tpc.Base):
    """Code review: a restart (the stall guard's included) while a message was being typed into CoS left it "queued",
    so the next server typed it again. It is "sending" while typed and "unconfirmed" after a restart."""

    def sends(self) -> list[str]:
        import json as _json
        path = self.pc.root() / "phone-sends.jsonl"
        return [_json.loads(x)["text"] for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_message_typed_when_the_server_stopped_is_never_retyped(self) -> None:
        seen: list[str] = []

        def dies_mid_send(text: str) -> str:
            seen.append(next(r["state"] for r in self.pc._outbox() if r["text"] == text))
            raise SystemExit("server stopped while typing")
        with mock.patch.object(self.pc, "_type_into_cos", side_effect=dies_mid_send):
            with self.assertRaises(SystemExit):
                self.pc.send_to_cos("half sent")
        self.assertEqual(seen, ["sending"])
        self.assertEqual([r["state"] for r in self.pc.outbox_view()], ["queued"])   # the app still reads "queued"
        self.assertEqual(self.pc.settle_sending(), 1)                               # the next server starts
        self.assertEqual(self.pc.flush_outbox(), 0)
        self.assertEqual(self.sends(), [])
        # Not retyped blind: "checking" until the CoS transcript says whether it landed.
        self.assertEqual([r["state"] for r in self.pc.outbox_view(timeline=True)], ["checking"])

    def test_held_message_goes_back_to_queued(self) -> None:
        os.environ["PHONE_SEND_BUSY"] = "1"
        try:
            self.assertEqual(self.pc.send_to_cos("later")["state"], "queued")
        finally:
            os.environ.pop("PHONE_SEND_BUSY")
        self.assertEqual(self.pc.flush_outbox(), 1)
        self.assertEqual(self.sends(), ["later"])


if __name__ == "__main__":
    unittest.main()

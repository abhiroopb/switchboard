#!/usr/bin/env python3
"""Tests for lazy_mcp.py: browser tool servers start on the first call, not with the session."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lazy_mcp  # noqa: E402

STUB = r'''
import json, os, sys, time
log = os.environ["STUB_LOG"]
def note(text):
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(text + "\n")
note("start")
for raw in sys.stdin.buffer:
    msg = json.loads(raw)
    method, mid = msg.get("method"), msg.get("id")
    note(f"{method}:{mid}")
    if method == "initialize":
        time.sleep(float(os.environ.get("STUB_INIT_DELAY", "0")))
        out = {"protocolVersion": msg["params"].get("protocolVersion"), "capabilities": {"tools": {}},
               "serverInfo": {"name": "stub", "version": os.environ.get("STUB_VERSION", "1")}}
    elif method == "tools/list":
        out = {"tools": [{"name": os.environ.get("STUB_TOOL", "t1"), "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        name = msg["params"]["name"]
        if name == "die":
            sys.exit(3)
        if name == "slow":
            time.sleep(float(msg["params"].get("arguments", {}).get("seconds", 1)))
        out = {"content": [{"type": "text", "text": "ok:" + name}]}
    elif mid is None:
        continue
    else:
        out = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": out}) + "\n")
    sys.stdout.flush()
note("exit")
time.sleep(float(os.environ.get("STUB_EXIT_DELAY", "0")))
'''


class Lines:
    """A stdin the test feeds one line at a time; None ends it."""

    def __init__(self):
        self.q: queue.Queue = queue.Queue()

    def put(self, message: dict) -> None:
        self.q.put((json.dumps(message) + "\n").encode("utf-8"))

    def close(self) -> None:
        self.q.put(None)

    def __iter__(self):
        while True:
            item = self.q.get()
            if item is None:
                return
            yield item


class Out:
    def __init__(self):
        self.messages: queue.Queue = queue.Queue()

    def write(self, data: bytes) -> None:
        for line in data.splitlines():
            if line.strip():
                self.messages.put(json.loads(line))

    def flush(self) -> None:
        pass

    def get(self, timeout: float = 20) -> dict:
        return self.messages.get(timeout=timeout)


class LazyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.script = root / "stub_server.py"
        self.script.write_text(STUB, encoding="utf-8")
        self.log = root / "stub.log"
        self.env = {**os.environ, "STUB_LOG": str(self.log), "SWITCHBOARD_LAZY_MCP_CACHE": str(root / "cache")}
        self.command = [sys.executable, str(self.script)]
        self.cache = lazy_mcp.cache_path(self.command, "stub", self.env)
        self.servers: list = []

    def tearDown(self):
        for server, stdin, thread in self.servers:
            stdin.close()
            thread.join(20)
        self.tmp.cleanup()

    def launch(self, **kw):
        stdin, out = Lines(), Out()
        server = lazy_mcp.LazyServer(self.command, stdin, out, self.env, self.cache, **kw)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.servers.append((server, stdin, thread))
        return server, stdin, out

    def events(self) -> list[str]:
        try:
            return self.log.read_text(encoding="utf-8").split()
        except OSError:
            return []

    def handshake(self, stdin, out, version="2025-06-18"):
        stdin.put({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "t"}}})
        init = out.get()
        stdin.put({"jsonrpc": "2.0", "method": "notifications/initialized"})
        stdin.put({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        return init, out.get()

    def seed(self):
        server, stdin, out = self.launch()
        self.handshake(stdin, out)
        stdin.close()
        self.servers[-1][2].join(20)
        self.servers.pop()
        self.assertTrue(self.cache.exists(), "the eager run writes the cache")
        self.log.unlink()

    def test_no_cache_runs_the_server_at_once_and_writes_the_cache(self):
        server, stdin, out = self.launch()
        init, listing = self.handshake(stdin, out)
        self.assertEqual(init["id"], 1)
        self.assertEqual(listing["result"]["tools"][0]["name"], "t1")
        self.assertEqual(self.events()[:2], ["start", "initialize:1"])
        cached = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(cached["initialize"]["protocolVersion"], "2025-06-18")
        self.assertEqual(cached["lists"]["tools/list"]["tools"][0]["name"], "t1")

    def test_cached_session_starts_no_server_until_a_call(self):
        self.seed()
        server, stdin, out = self.launch()
        init, listing = self.handshake(stdin, out)
        stdin.put({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        self.assertEqual(out.get()["result"], {})
        self.assertEqual(init["result"]["serverInfo"]["name"], "stub")
        self.assertEqual(listing["result"]["tools"][0]["name"], "t1")
        time.sleep(0.3)
        self.assertEqual(self.events(), [], "nothing started for initialize, tools/list or ping")
        self.assertEqual(server.starts, 0)
        stdin.put({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "t1", "arguments": {}}})
        reply = out.get()
        self.assertEqual(reply["id"], 4)
        self.assertEqual(reply["result"]["content"][0]["text"], "ok:t1")
        events = self.events()
        self.assertEqual(events[0], "start")
        self.assertEqual(events[1], f"initialize:{lazy_mcp.INIT_ID}", "the session's initialize is replayed")
        self.assertIn("notifications/initialized:None", events)
        self.assertEqual(events[-1], "tools/call:4")
        self.assertEqual(server.starts, 1)

    def test_replayed_initialize_answer_never_reaches_the_client(self):
        self.seed()
        server, stdin, out = self.launch()
        self.handshake(stdin, out)
        stdin.put({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "t1"}})
        self.assertEqual(out.get()["id"], 9)
        time.sleep(0.2)
        self.assertTrue(out.messages.empty())

    def test_other_protocol_version_runs_the_real_server(self):
        self.seed()
        server, stdin, out = self.launch()
        init, _ = self.handshake(stdin, out, version="2099-01-01")
        self.assertEqual(init["result"]["protocolVersion"], "2099-01-01")
        self.assertEqual(self.events()[:2], ["start", "initialize:1"])

    def test_idle_server_stops_and_the_next_call_starts_it_again(self):
        self.seed()
        server, stdin, out = self.launch(idle=0.3, check_every=0.1)
        self.handshake(stdin, out)
        stdin.put({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "t1"}})
        out.get()
        deadline = time.monotonic() + 10
        while "exit" not in self.events() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn("exit", self.events(), "the idle server got end of input")
        self.assertIsNone(server.proc)
        stdin.put({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "t1"}})
        self.assertEqual(out.get()["id"], 6)
        self.assertEqual(server.starts, 2)

    def test_a_call_in_flight_is_never_stopped_for_idle(self):
        self.seed()
        server, stdin, out = self.launch(idle=0.2, check_every=0.05)
        self.handshake(stdin, out)
        stdin.put({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                   "params": {"name": "slow", "arguments": {"seconds": 1.0}}})
        reply = out.get()
        self.assertEqual(reply["result"]["content"][0]["text"], "ok:slow")

    def test_server_that_exits_answers_the_call_and_restarts_on_the_next(self):
        self.seed()
        server, stdin, out = self.launch()
        self.handshake(stdin, out)
        stdin.put({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "die"}})
        reply = out.get()
        self.assertEqual(reply["id"], 8)
        self.assertIn("error", reply)
        stdin.put({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "t1"}})
        self.assertEqual(out.get()["result"]["content"][0]["text"], "ok:t1")
        self.assertEqual(server.starts, 2)

    def test_kill_switch_starts_the_server_at_once(self):
        self.seed()
        server, stdin, out = self.launch(lazy=False)
        self.handshake(stdin, out)
        self.assertEqual(self.events()[:2], ["start", "initialize:1"])

    def test_log_level_is_answered_here_and_replayed_on_start(self):
        self.seed()
        server, stdin, out = self.launch()
        self.handshake(stdin, out)
        stdin.put({"jsonrpc": "2.0", "id": 11, "method": "logging/setLevel", "params": {"level": "info"}})
        self.assertEqual(out.get(), {"jsonrpc": "2.0", "id": 11, "result": {}})
        time.sleep(0.2)
        self.assertEqual(self.events(), [])
        stdin.put({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "t1"}})
        self.assertEqual(out.get()["id"], 12)
        self.assertIn(f"logging/setLevel:{lazy_mcp.INIT_ID}-replay-0", self.events())
        time.sleep(0.2)
        self.assertTrue(out.messages.empty(), "the replayed answer stays here")

    def test_discover_probe_before_initialize_starts_no_server(self):
        # Claude Code 2.1.332 sends server/discover before initialize.
        self.seed()
        server, stdin, out = self.launch()
        stdin.put({"jsonrpc": "2.0", "id": "server-discover-x-1", "method": "server/discover",
                   "params": {"_meta": {}}})
        probe = out.get()
        self.assertEqual(probe["id"], "server-discover-x-1")
        self.assertEqual(probe["error"]["code"], -32601)
        init, listing = self.handshake(stdin, out)
        self.assertEqual(init["result"]["serverInfo"]["name"], "stub")
        self.assertEqual(listing["result"]["tools"][0]["name"], "t1")
        time.sleep(0.3)
        self.assertEqual(self.events(), [], "a probe before initialize must not start the real server")
        self.assertEqual(server.starts, 0)

    def test_discover_probe_without_cache_reaches_the_real_server(self):
        server, stdin, out = self.launch()
        stdin.put({"jsonrpc": "2.0", "id": "d1", "method": "server/discover", "params": {}})
        self.assertEqual(out.get()["id"], "d1")
        self.assertEqual(self.events()[:2], ["start", "server/discover:d1"])

    def test_notification_before_any_call_is_dropped_not_started(self):
        self.seed()
        server, stdin, out = self.launch()
        self.handshake(stdin, out)
        stdin.put({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}})
        time.sleep(0.3)
        self.assertEqual(self.events(), [])

    def test_cache_key_follows_the_script_content(self):
        before = lazy_mcp.cache_key(self.command)
        self.script.write_text(STUB + "\n# edited\n", encoding="utf-8")
        self.assertNotEqual(before, lazy_mcp.cache_key(self.command))
        self.assertNotEqual(lazy_mcp.cache_key(["npx", "chrome-devtools-mcp@1.9.0"]),
                            lazy_mcp.cache_key(["npx", "chrome-devtools-mcp@1.10.0"]))

    def test_broken_cache_is_ignored(self):
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text("{not json", encoding="utf-8")
        self.assertIsNone(lazy_mcp.load_cache(self.cache))
        self.cache.write_text(json.dumps({"initialize": {}, "lists": {}}), encoding="utf-8")
        self.assertIsNone(lazy_mcp.load_cache(self.cache), "a cache without tools/list is not used")

    def test_seed_writes_a_usable_cache(self):
        self.assertTrue(lazy_mcp.seed(self.command, self.cache, self.env, timeout=20))
        data = lazy_mcp.load_cache(self.cache)
        self.assertEqual(data["lists"]["tools/list"]["tools"][0]["name"], "t1")
        self.assertIn("exit", self.events(), "seed leaves nothing running")

    def test_a_call_during_a_slow_idle_stop_gets_a_fresh_server(self):
        self.seed()
        self.env.update(STUB_EXIT_DELAY="0.5", STUB_INIT_DELAY="1.5")
        server, stdin, out = self.launch(idle=0.3, check_every=0.05)
        self.handshake(stdin, out)
        stdin.put({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "t1"}})
        out.get()
        deadline = time.monotonic() + 10
        while "exit" not in self.events() and time.monotonic() < deadline:
            time.sleep(0.02)
        stdin.put({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "t1"}})
        reply = out.get()
        self.assertEqual(reply["id"], 6)
        self.assertIn("result", reply, reply)

    def test_kill_switch_never_stops_for_idle(self):
        self.seed()
        server, stdin, out = self.launch(lazy=False, idle=0.2, check_every=0.05)
        self.handshake(stdin, out)
        time.sleep(0.6)
        self.assertNotIn("exit", self.events())
        self.assertIsNotNone(server.proc)

    def test_a_write_to_a_stopping_server_starts_a_new_one(self):
        self.seed()
        server, stdin, out = self.launch()
        self.handshake(stdin, out)
        stdin.put({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "t1"}})
        out.get()
        real = server._to_server
        state = {"first": True}

        def racing(payload):
            if state["first"]:
                state["first"] = False
                server._stop()
                return False
            return real(payload)

        server._to_server = racing
        stdin.put({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "t1"}})
        reply = out.get()
        self.assertEqual(reply["id"], 11)
        self.assertIn("result", reply)
        self.assertEqual(server.starts, 2)

    def test_a_changed_tool_list_rewrites_the_cache_and_tells_the_session(self):
        self.seed()
        self.env["STUB_TOOL"] = "t2"
        server, stdin, out = self.launch()
        _, listing = self.handshake(stdin, out)
        self.assertEqual(listing["result"]["tools"][0]["name"], "t1", "the cache answers first")
        stdin.put({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "t1"}})
        seen = [out.get(), out.get()]
        self.assertIn({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}, seen)
        cached = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(cached["lists"]["tools/list"]["tools"][0]["name"], "t2")
        stdin.put({"jsonrpc": "2.0", "id": 8, "method": "tools/list"})
        self.assertEqual(out.get()["result"]["tools"][0]["name"], "t2")

    def test_an_unchanged_tool_list_sends_nothing_extra(self):
        self.seed()
        server, stdin, out = self.launch()
        self.handshake(stdin, out)
        stdin.put({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "t1"}})
        self.assertEqual(out.get()["id"], 7)
        time.sleep(0.3)
        self.assertTrue(out.messages.empty())

    def test_idle_minutes_default_and_override(self):
        self.assertEqual(lazy_mcp.idle_seconds(None, {}), 0, "off unless asked for")
        self.assertEqual(lazy_mcp.idle_seconds(None, {"SWITCHBOARD_LAZY_MCP_IDLE_MINUTES": "0"}), 0)
        self.assertEqual(lazy_mcp.idle_seconds(5, {}), 300)
        self.assertEqual(lazy_mcp.idle_seconds(None, {"SWITCHBOARD_LAZY_MCP_IDLE_MINUTES": "x"}),
                         lazy_mcp.DEFAULT_IDLE_MINUTES * 60)


class EndToEndTests(unittest.TestCase):
    """The real script over real pipes, as Claude Code runs it."""

    def test_stdio_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "stub_server.py"
            script.write_text(STUB, encoding="utf-8")
            env = {**os.environ, "STUB_LOG": str(Path(tmp) / "log"), "SWITCHBOARD_LAZY_MCP_CACHE": str(Path(tmp) / "c")}
            lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
                     {"jsonrpc": "2.0", "method": "notifications/initialized"},
                     {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                     {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "t1"}}]
            data = "".join(json.dumps(m) + "\n" for m in lines).encode()
            cmd = [sys.executable, str(Path(lazy_mcp.__file__)), "--name", "e2e", "--", sys.executable, str(script)]
            for _ in range(2):  # the first run is eager and writes the cache, the second is lazy
                done = subprocess.run(cmd, input=data, capture_output=True, env=env, timeout=60)
                replies = [json.loads(x) for x in done.stdout.splitlines() if x.strip()]
                self.assertEqual([r["id"] for r in replies], [1, 2, 3], done.stderr)
                self.assertEqual(replies[2]["result"]["content"][0]["text"], "ok:t1")


if __name__ == "__main__":
    unittest.main()

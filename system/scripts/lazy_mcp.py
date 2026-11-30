#!/usr/bin/env python3
"""Start a stdio MCP server only when a session first calls one of its tools.

    python3 system/scripts/lazy_mcp.py [--name NAME] [--idle-minutes N] -- <server command...>
    python3 system/scripts/lazy_mcp.py seed [--name NAME] -- <server command...>

Why: every Claude session on the 16 GB Windows laptop started three browser tool
servers (chrome-devtools, chrome-devtools-owner, chrome-devtools-headless), about 200 MB each for the two that run
chrome-devtools-mcp, though most sessions (CoS, most workers) never open a browser. This stub stands in for the
server. It answers `initialize` and the tool listing from a cache written the last time the real server ran, so the
session sees every tool from the start. The first tool call starts the real server, replays the session's
`initialize`, and from then on every line passes straight through. A session that never browses costs one small
Python process per entry instead of a Node server.

- Cache: one JSON file per server command under %LOCALAPPDATA%\\switchboard\\lazy-mcp (Windows) or ~/.cache/switchboard/lazy-mcp,
  keyed by the command line and the content of any script file it names, so a new server version or an edited
  owner_browser.py gets a fresh cache. With no cache the stub starts the server at once (the old behavior) and
  writes the cache from that run. `seed` fills the cache without a session.
- Idle stop: off by default. With --idle-minutes N (or SWITCHBOARD_LAZY_MCP_IDLE_MINUTES), a started server with no call
  in flight for N minutes is stopped and starts again on the next call. A stop closes the tabs that session opened
  (owner_browser.py's proxy) or its headless Chrome, so it suits sessions that browse once and then run for hours.
- Fresh list: after a start the stub asks the real server for its tool list once more. A list that changed rewrites
  the cache and tells the session (notifications/tools/list_changed), so a change the cache key missed lasts one call.
- Requests before initialize: a cached stub answers them "Method not found", as chrome-devtools-mcp does. Claude
  Code 2.1.332 opens with server/discover, and starting the server for it undid the whole point of this stub.
- A server that exits on its own is answered for: calls in flight get an error, and the next call starts it again.
- Kill switch: SWITCHBOARD_LAZY_MCP=off starts the server at once and only passes lines through.

Never writes anything but JSON-RPC to stdout.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Mapping

LIST_METHODS = ("tools/list", "prompts/list", "resources/list", "resources/templates/list")
INIT_ID = "switchboard-lazy-init"
METHOD_NOT_FOUND = -32601
START_SECONDS = 120
STOP_SECONDS = 15
IDLE_CHECK_SECONDS = 30
DEFAULT_IDLE_MINUTES = 0.0  # off: an idle stop closes the session's tabs and costs a restart
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
STOPPED = ("The browser tools stopped while this call ran, so its outcome is unknown. Check the page state before "
           "repeating anything; the next call starts the tools again.")
NO_START = "The browser tools did not start, so nothing ran. Retry once; otherwise use the API path or report it."


def cache_dir(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    if env.get("SWITCHBOARD_LAZY_MCP_CACHE"):
        return Path(env["SWITCHBOARD_LAZY_MCP_CACHE"])
    if os.name == "nt":
        base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "switchboard" / "lazy-mcp"
    return Path(env.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "switchboard" / "lazy-mcp"


def cache_key(command: list[str]) -> str:
    """The command line plus the bytes of every script it names: an edit to the server code invalidates the cache."""
    digest = hashlib.sha256(json.dumps(command).encode("utf-8"))
    for part in command:
        try:
            path = Path(part)
            if path.suffix.lower() in (".py", ".js", ".mjs", ".ts", ".sh") and path.is_file():
                digest.update(path.read_bytes())
        except (OSError, ValueError):
            continue
    return digest.hexdigest()[:24]


def cache_path(command: list[str], name: str | None = None, env: Mapping[str, str] | None = None) -> Path:
    label = "".join(c if c.isalnum() or c in "-_" else "_" for c in (name or "server"))[:40]
    return cache_dir(env) / f"{label}-{cache_key(command)}.json"


def load_cache(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("initialize"), dict):
        return None
    if not isinstance(data.get("lists"), dict) or "tools/list" not in data["lists"]:
        return None
    return data


def save_cache(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def resolve(command: list[str]) -> list[str]:
    """npx is npx.cmd on Windows, which CreateProcess finds only by its full name."""
    found = shutil.which(command[0]) if command else None
    return [found or command[0], *command[1:]]


def spawn(command: list[str], env: Mapping[str, str]) -> subprocess.Popen:
    flags = NO_WINDOW if os.name == "nt" else 0
    return subprocess.Popen(resolve(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
                            env=dict(env), creationflags=flags)


def end_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15,
                           creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass


def idle_seconds(value: float | None, env: Mapping[str, str]) -> float:
    if value is None:
        try:
            value = float(env.get("SWITCHBOARD_LAZY_MCP_IDLE_MINUTES") or DEFAULT_IDLE_MINUTES)
        except ValueError:
            value = DEFAULT_IDLE_MINUTES
    return max(0.0, value) * 60


def replay_initialize(message: dict | None) -> dict:
    """The session's initialize under this stub's id, with the fields the MCP schema requires filled in."""
    message = dict(message or {"jsonrpc": "2.0", "method": "initialize"})
    params = dict(message.get("params") if isinstance(message.get("params"), dict) else {})
    params.setdefault("protocolVersion", "2025-06-18")
    params.setdefault("capabilities", {})
    info = dict(params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {})
    info.setdefault("name", "lazy_mcp")
    info.setdefault("version", "0")
    return {**message, "jsonrpc": "2.0", "id": INIT_ID, "params": {**params, "clientInfo": info}}


class LazyServer:
    """One session's stand-in for a stdio MCP server. Lines are newline-delimited JSON-RPC, as MCP stdio is."""

    def __init__(self, command: list[str], stdin, stdout, env: Mapping[str, str], cache_file: Path,
                 idle: float = 0.0, spawner: Callable[[list[str], Mapping[str, str]], subprocess.Popen] = spawn,
                 lazy: bool = True, start_wait: float = START_SECONDS, stop_wait: float = STOP_SECONDS,
                 check_every: float = IDLE_CHECK_SECONDS):
        self.command, self.stdin, self.stdout, self.env = command, stdin, stdout, env
        self.cache_file, self.idle, self.spawner = cache_file, idle, spawner
        self.start_wait, self.stop_wait, self.check_every = start_wait, stop_wait, check_every
        self.lazy = lazy
        self.cache = load_cache(cache_file) if lazy else None
        self.write_lock = threading.Lock()
        self.lock = threading.RLock()
        self.proc: subprocess.Popen | None = None
        self.init_message: dict | None = None
        self.init_done = threading.Event()
        self.init_ok = False
        self.ready = False  # the real server runs and has its initialize
        self.replay: list[dict] = []  # requests answered here that the server hears when it starts
        self.pending: dict = {}  # client request id -> method, while the server holds it
        self.capture: dict = {}  # client request id -> method whose answer goes into the cache
        self.learned: dict = {"initialize": None, "lists": {}}
        self.last_activity = time.monotonic()
        self.done = threading.Event()
        self.starts = 0

    # -- output ---------------------------------------------------------------------------------------------------
    def _send(self, message: dict | bytes) -> None:
        data = message if isinstance(message, bytes) else (json.dumps(message) + "\n").encode("utf-8")
        with self.write_lock:
            try:
                self.stdout.write(data)
                self.stdout.flush()
            except (OSError, ValueError):
                self.done.set()

    def _to_server(self, payload: dict | bytes) -> bool:
        data = payload if isinstance(payload, bytes) else (json.dumps(payload) + "\n").encode("utf-8")
        proc = self.proc
        if proc is None or proc.stdin is None:
            return False
        try:
            proc.stdin.write(data)
            proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def _error(self, request_id, text: str) -> None:
        self._send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": text}})

    # -- server lifecycle -----------------------------------------------------------------------------------------
    def _start(self, replay_init: bool) -> bool:
        """Start the real server. With replay_init, send it this session's initialize and wait for the answer."""
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return True
            self.init_done.clear()
            self.init_ok = False
            try:
                proc = self.spawner(self.command, self.env)
            except OSError:
                return False
            self.proc = proc
            self.starts += 1
            threading.Thread(target=self._read_server, args=(proc,), daemon=True).start()
            if not replay_init:
                self.ready = True  # the session's own initialize goes to it next
                return True
            message = replay_initialize(self.init_message)
            if not self._to_server(message):
                return False
        if not self.init_done.wait(self.start_wait) or not self.init_ok:
            with self.lock:
                if self.proc is proc:
                    end_tree(proc)
                    self.proc = None
            return False
        self._to_server({"jsonrpc": "2.0", "method": "notifications/initialized"})
        for number, message in enumerate(self.replay):
            self._to_server({**message, "id": f"{INIT_ID}-replay-{number}"})
        self._to_server({"jsonrpc": "2.0", "id": INIT_ID + "-tools", "method": "tools/list", "params": {}})
        with self.lock:
            self.ready = self.proc is proc
        return self.ready

    def _stop(self, idle_for: float | None = None) -> None:
        """Close the server's input so it ends on its own (the owner_browser proxy closes its tabs), then end it.

        With idle_for, stop only while nothing is in flight and nothing came in for that long, checked under the
        same lock a new call takes, so a call that arrives meanwhile keeps the server."""
        with self.lock:
            if idle_for is not None and (self.pending or not self.ready
                                         or time.monotonic() - self.last_activity < idle_for):
                return  # busy, still starting, or used meanwhile
            proc, self.proc = self.proc, None
            self.ready = False
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(self.stop_wait)
        except subprocess.TimeoutExpired:
            end_tree(proc)

    def _read_server(self, proc: subprocess.Popen) -> None:
        try:
            for line in proc.stdout:
                self._handle_server_line(line)
        except (OSError, ValueError):
            pass
        try:
            proc.stdout.close()
            proc.wait(STOP_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            pass
        with self.lock:
            current = self.proc is proc
            if current:
                self.proc = None
                self.ready = False
            pending, self.pending = (dict(self.pending), {}) if current else ({}, self.pending)
        if current:  # an old server ending after a stop must never cut short the next start's wait
            self.init_done.set()
        for request_id in pending:
            self._error(request_id, STOPPED)

    def _handle_server_line(self, line: bytes) -> None:
        self.last_activity = time.monotonic()
        try:
            message = json.loads(line)
        except ValueError:
            return None  # raw text never reaches the client
        if not isinstance(message, dict):
            return None
        request_id = message.get("id")
        hashable = not isinstance(request_id, (list, dict))
        if "method" not in message and isinstance(request_id, str) and request_id.startswith(INIT_ID + "-replay-"):
            return None
        if "method" not in message and request_id == INIT_ID + "-tools":
            result = message.get("result")
            if isinstance(result, dict) and self.cache and result != self.cache["lists"].get("tools/list"):
                self.learned = {"initialize": self.cache["initialize"], "lists": {**self.cache["lists"]}}
                self._learn("tools/list", result)
                self._send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            return None
        if "method" not in message and hashable and request_id == INIT_ID:
            self.init_ok = isinstance(message.get("result"), dict)
            if self.init_ok and self.learned["initialize"] is None and self.init_message:
                self._learn("initialize", message["result"])
            self.init_done.set()
            return None
        if "method" not in message and hashable:
            with self.lock:
                self.pending.pop(request_id, None)
                method = self.capture.pop(request_id, None)
            if method and isinstance(message.get("result"), dict):
                self._learn(method, message["result"])
        self._send(line if line.endswith(b"\n") else line + b"\n")

    def _learn(self, method: str, result: dict) -> None:
        """Record what the real server answered, and save the cache once it holds initialize and the tool list."""
        if method == "initialize":
            requested = ((self.init_message or {}).get("params") or {}).get("protocolVersion")
            self.learned["initialize"] = {"protocolVersion": requested, "result": result}
        else:
            self.learned["lists"][method] = result
        if self.learned["initialize"] and "tools/list" in self.learned["lists"]:
            data = {"initialize": self.learned["initialize"], "lists": dict(self.learned["lists"]),
                    "command": self.command}
            if not self.cache or any(self.cache.get(k) != v for k, v in data.items()):
                save_cache(self.cache_file, {**data, "written": time.time()})
                if self.lazy:  # with the kill switch on, this session keeps passing every line through
                    self.cache = data

    # -- client lines ---------------------------------------------------------------------------------------------
    def _cached_list(self, method: str, params) -> dict | None:
        if not self.cache or (isinstance(params, dict) and params.get("cursor")):
            return None
        return self.cache["lists"].get(method)

    def _live(self) -> bool:
        proc = self.proc
        return self.ready and proc is not None and proc.poll() is None

    def handle_client_line(self, line: bytes) -> None:
        self.last_activity = time.monotonic()
        try:
            message = json.loads(line)
        except ValueError:
            message = None
        if not isinstance(message, dict):
            if self._live():
                self._to_server(line)
            return None
        method, request_id = message.get("method"), message.get("id")
        hashable = not isinstance(request_id, (list, dict))
        if method == "initialize":
            self.init_message = message
            cached = (self.cache or {}).get("initialize")
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            if cached and cached.get("protocolVersion") == params.get("protocolVersion"):
                return self._send({"jsonrpc": "2.0", "id": request_id, "result": cached["result"]})
            self.cache = None  # another protocol version: this session runs the real server from the start
            if not self._start(replay_init=False):
                return self._error(request_id, NO_START)
            with self.lock:
                self.pending[request_id] = method
                self.capture[request_id] = method
            self.learned["initialize"] = None
            return None if self._to_server(line) else self._error(request_id, NO_START)
        if self._live():
            if method in LIST_METHODS and hashable and request_id is not None:
                with self.lock:
                    self.capture[request_id] = method
            if method and request_id is not None and hashable:
                with self.lock:
                    self.pending[request_id] = method
            if self._to_server(line):
                return None
            with self.lock:  # the server stopped between the check and the write: start it again below
                if hashable:
                    self.pending.pop(request_id, None)
                    self.capture.pop(request_id, None)
            if method is None or request_id is None:
                return None
        # The real server is not running: answer what the cache can, start it for anything else.
        if method is None:
            return None  # a reply to a server request that no longer exists
        if request_id is None:
            return None  # initialized, cancelled, roots changed: the server hears initialize again when it starts
        if method == "ping":
            return self._send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        if self.init_message is None and self.cache:
            # A probe before initialize, such as the server/discover that Claude Code 2.1.332 sends first, gets the
            # answer chrome-devtools-mcp 1.9.0 gives, and the client falls back to initialize. Starting the server
            # for it ran every browser server in every session.
            return self._send({"jsonrpc": "2.0", "id": request_id,
                               "error": {"code": METHOD_NOT_FOUND, "message": "Method not found"}})
        if method == "logging/setLevel":  # remembered and sent when the server starts
            self.replay = [m for m in self.replay if m.get("method") != method] + [message]
            return self._send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        cached = self._cached_list(method, message.get("params"))
        if cached is not None:
            return self._send({"jsonrpc": "2.0", "id": request_id, "result": cached})
        if not self._start(replay_init=True):
            return self._error(request_id, NO_START)
        with self.lock:
            if hashable:
                self.pending[request_id] = method
                if method in LIST_METHODS:
                    self.capture[request_id] = method
        if not self._to_server(line):
            with self.lock:
                self.pending.pop(request_id, None)
            self._error(request_id, NO_START)
        return None

    # -- loops ----------------------------------------------------------------------------------------------------
    def _watch_idle(self) -> None:
        while not self.done.wait(self.check_every):
            if not self.idle or not self.cache or not self.lazy:
                continue
            with self.lock:
                busy = bool(self.pending) or self.proc is None or not self.ready
            if not busy and time.monotonic() - self.last_activity >= self.idle:
                self._stop(idle_for=self.idle)

    def run(self) -> int:
        if not self.cache:  # nothing to answer from: behave as the server itself, and learn the cache
            if not self._start(replay_init=False):
                return 1
        threading.Thread(target=self._watch_idle, daemon=True).start()
        try:
            for line in self.stdin:
                self.handle_client_line(line)
        finally:
            self.done.set()
            self._stop()
        return 0


def seed(command: list[str], cache_file: Path, env: Mapping[str, str], timeout: float = START_SECONDS) -> bool:
    """Run the server once, ask initialize and tools/list, and write the cache. Starts nothing that stays."""
    proc = spawn(command, env)
    learned: dict = {}
    done = threading.Event()
    version = "2025-06-18"

    def read() -> None:
        for line in proc.stdout:  # noqa: SIM113
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") in ("seed-init", "seed-list"):
                learned[message["id"]] = message.get("result")
                if len(learned) == 2:
                    done.set()
        done.set()

    threading.Thread(target=read, daemon=True).start()
    try:
        lines = [{"jsonrpc": "2.0", "id": "seed-init", "method": "initialize",
                  "params": {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "lazy_mcp seed",
                                                                                            "version": "1"}}},
                 {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {"jsonrpc": "2.0", "id": "seed-list", "method": "tools/list", "params": {}}]
        for message in lines:
            proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            proc.stdin.flush()
        done.wait(timeout)
    finally:
        try:
            proc.stdin.close()
            proc.wait(STOP_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            end_tree(proc)
        try:
            proc.stdout.close()
        except OSError:
            pass
    if not isinstance(learned.get("seed-init"), dict) or not isinstance(learned.get("seed-list"), dict):
        return False
    save_cache(cache_file, {"initialize": {"protocolVersion": version, "result": learned["seed-init"]},
                            "lists": {"tools/list": learned["seed-list"]}, "command": command, "written": time.time()})
    return True


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in argv:
        print("usage: lazy_mcp.py [seed] [--name NAME] [--idle-minutes N] -- <server command...>", file=sys.stderr)
        return 2
    split = argv.index("--")
    head, command = argv[:split], argv[split + 1:]
    parser = argparse.ArgumentParser(prog="lazy_mcp.py")
    parser.add_argument("action", nargs="?", choices=["run", "seed"], default="run")
    parser.add_argument("--name")
    parser.add_argument("--idle-minutes", type=float)
    args = parser.parse_args(head)
    if not command:
        print("lazy_mcp.py: no server command after --", file=sys.stderr)
        return 2
    path = cache_path(command, args.name)
    if args.action == "seed":
        ok = seed(command, path, os.environ)
        print(path if ok else "lazy_mcp.py: the server did not answer initialize and tools/list", file=sys.stderr)
        return 0 if ok else 1
    lazy = os.environ.get("SWITCHBOARD_LAZY_MCP", "").lower() not in ("off", "0", "false")
    server = LazyServer(command, sys.stdin.buffer, sys.stdout.buffer, os.environ, path,
                        idle=idle_seconds(args.idle_minutes, os.environ), lazy=lazy)
    return server.run()


if __name__ == "__main__":
    try:  # a console-less start must not open a window per child process (no_window.py)
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import no_window
        no_window.install()
    except ImportError:
        pass
    sys.exit(main())

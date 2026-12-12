#!/usr/bin/env python3
"""signin_host.py: the native messaging host between browser_signin.py and the switchboard sign-in extension.

The browser (Chrome, Brave or Edge) starts this program when the extension calls connectNative(<host name>);
`browser_signin.py install` copies it into a per-user folder and registers it with the extension's exact origin in
allowed_origins, so no other extension can start it. It then:

  * serves one local channel that only your user can open:
      Windows: a named pipe with a random name (kept in install.json in your own app-data folder), an explicit
      owner-only DACL (your account and SYSTEM, nobody else), remote clients rejected, and created as the first
      instance, so it fails rather than join a pipe somebody else made. The client opens it at identification level
      only and checks that the process serving the pipe runs as the same user before it sends anything.
      macOS and Linux: a unix socket, 0600, in a 0700 folder you own; the client checks the folder's owner and mode.
    On every connection both ends prove a key (pipe.key next to this file, which install writes) with HMAC-SHA256.
    Any program running as you can read that key, so this keeps out other accounts and the network, not code
    running as you.
  * speaks length-prefixed JSON on that channel (no pickle) and relays one request at a time to the extension:
    ping, open, where, scan, fill, submit, close, reload, nothing else. A fill carries one value through, once;
    this program never logs or keeps it.
  * refuses to take over a channel a live host already serves (a second browser with the same extension): it
    waits a few seconds for an exiting host to let go, then writes host-status.json and exits.
  * exits when the browser closes the connection.

Native messaging framing: a 4-byte little-endian length, then UTF-8 JSON, on stdin and stdout
(https://developer.chrome.com/docs/extensions/develop/concepts/native-messaging).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import struct
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OPS = {"ping", "open", "where", "scan", "fill", "submit", "close", "reload"}
KEYS = {"op", "url", "hosts", "tab", "field", "value", "after"}
MAX_WAIT = 180.0
BUSY_WAIT = 240.0
TAKEOVER_WAIT = 6.0  # how long a new host waits for an exiting one to free the channel
MAX_FRAME = 1 << 20
DEFAULT_NAME = "com.switchboard.signin"
NAME_RE = re.compile(r"^com\.switchboard\.signin(?:_[a-z0-9]+)?$")
CHANNEL_RE = re.compile(r"^[0-9a-f]{32}$")


class ChannelError(Exception):
    """The channel could not be opened or used (a message safe to print)."""


class ChannelBusy(ChannelError):
    """A live host already serves this channel."""


class NotServing(ChannelError):
    """No host serves the channel (the browser is closed, or the extension is not loaded)."""


def here() -> Path:
    return Path(__file__).resolve().parent


def install_info(folder: Path | None = None) -> dict[str, Any]:
    try:
        data = json.loads(((folder or here()) / "install.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def host_name(folder: Path | None = None) -> str:
    """The registered host name, from install.json next to this file (a test install uses its own name)."""
    name = str(install_info(folder).get("host_name") or "")
    return name if NAME_RE.match(name) else DEFAULT_NAME


def channel_address(folder: Path) -> str:
    """The channel for the install in `folder`: a pipe with the install's random name on Windows, a socket in a
    0700 folder elsewhere. Raises ChannelError when the install has no channel name."""
    info = install_info(folder)
    token = str(info.get("channel") or "")
    if not CHANNEL_RE.match(token):
        raise ChannelError("the sign-in host has no channel name: run `browser_signin.py install`")
    if os.name == "nt":
        return rf"\\.\pipe\{host_name(folder)}-{token}"
    return str(folder / "run" / "signin.sock")


def clean(request: Any) -> dict[str, Any]:
    """Only the fields the extension knows, with simple types; anything else is refused."""
    if not isinstance(request, dict) or request.get("op") not in OPS:
        raise ValueError("unknown request")
    out = {k: v for k, v in request.items() if k in KEYS}
    for name in ("url", "field", "value", "after", "op"):
        if name in out and not isinstance(out[name], str):
            raise ValueError(f"{name} must be text")
    if "hosts" in out and not (isinstance(out["hosts"], list) and all(isinstance(h, str) for h in out["hosts"])):
        raise ValueError("hosts must be a list of host names")
    if "tab" in out and (not isinstance(out["tab"], int) or isinstance(out["tab"], bool)):
        raise ValueError("tab must be a number")
    return out


# ── the channel: framed JSON over a pipe or socket ──────────────────────

class Conn:
    """One end of the channel. send() and recv() carry one JSON object each: a 4-byte length, then UTF-8 JSON."""

    def _write(self, data: bytes) -> None:
        raise NotImplementedError

    def _read(self, size: int) -> bytes:
        raise NotImplementedError

    def poll(self, timeout: float) -> bool:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def send(self, obj: Any) -> None:
        data = json.dumps(obj).encode("utf-8")
        if len(data) > MAX_FRAME:
            raise ChannelError("message too large")
        self._write(struct.pack("<I", len(data)) + data)

    def recv(self) -> Any:
        size = struct.unpack("<I", self._read(4))[0]
        if size > MAX_FRAME:
            raise ChannelError("message too large")
        try:
            return json.loads(self._read(size).decode("utf-8"))
        except ValueError as exc:
            raise ChannelError("the channel sent something that is not JSON") from exc


def _mac(key: bytes, role: bytes, nonce: bytes) -> str:
    return hmac.new(key, role + b":" + nonce, hashlib.sha256).hexdigest()


def server_handshake(conn: Conn, key: bytes) -> bool:
    """Both ends prove the key: the client first, then the server."""
    try:
        mine = secrets.token_bytes(32)
        conn.send({"challenge": mine.hex()})
        if not conn.poll(10):
            return False
        answer = conn.recv()
        if not isinstance(answer, dict) or not hmac.compare_digest(str(answer.get("answer") or ""),
                                                                   _mac(key, b"client", mine)):
            return False
        theirs = bytes.fromhex(str(answer.get("challenge") or ""))
        if len(theirs) != 32:
            return False
        conn.send({"answer": _mac(key, b"server", theirs)})
        return True
    except (ChannelError, OSError, EOFError, ValueError):
        return False


def client_handshake(conn: Conn, key: bytes) -> None:
    if not conn.poll(10):
        raise ChannelError("the sign-in host did not answer")
    first = conn.recv()
    challenge = bytes.fromhex(str((first or {}).get("challenge") or "")) if isinstance(first, dict) else b""
    if len(challenge) != 32:
        raise ChannelError("the sign-in host sent a bad challenge")
    mine = secrets.token_bytes(32)
    conn.send({"answer": _mac(key, b"client", challenge), "challenge": mine.hex()})
    if not conn.poll(10):
        raise ChannelError("the sign-in host refused the key: run `browser_signin.py install`")
    reply = conn.recv()
    if not isinstance(reply, dict) or not hmac.compare_digest(str(reply.get("answer") or ""), _mac(key, b"server", mine)):
        raise ChannelError("the sign-in host could not prove the key")


# ── POSIX: a unix socket in a 0700 folder ───────────────────────────────

class SocketConn(Conn):
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock

    def _write(self, data: bytes) -> None:
        self.sock.sendall(data)

    def _read(self, size: int) -> bytes:
        out = b""
        while len(out) < size:
            chunk = self.sock.recv(size - len(out))
            if not chunk:
                raise EOFError("closed")
            out += chunk
        return out

    def poll(self, timeout: float) -> bool:
        import select
        return bool(select.select([self.sock], [], [], timeout)[0])

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _check_folder(folder: Path) -> None:
    st = folder.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ChannelError(f"{folder} is not a 0700 folder owned by you, so the channel is not used")


class SocketListener:
    def __init__(self, address: str) -> None:
        path = Path(address)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        _check_folder(path.parent)
        if path.exists() or path.is_symlink():
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(address)
                raise ChannelBusy("another sign-in host is serving this channel")
            except (ConnectionRefusedError, FileNotFoundError):
                path.unlink(missing_ok=True)  # a stale socket from a host that died
            finally:
                probe.close()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            self.sock.bind(address)
        except OSError as exc:
            raise ChannelBusy("another sign-in host took the channel") from exc
        finally:
            os.umask(old)
        os.chmod(address, 0o600)
        self.sock.listen(4)

    def accept(self) -> Conn:
        sock, _ = self.sock.accept()
        return SocketConn(sock)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _socket_connect(address: str) -> Conn:
    path = Path(address)
    if not path.exists():
        raise NotServing("no sign-in host is serving")
    _check_folder(path.parent)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(address)
    except (ConnectionRefusedError, FileNotFoundError) as exc:
        sock.close()
        raise NotServing("no sign-in host is serving") from exc
    return SocketConn(sock)


# ── Windows: a named pipe with an owner-only DACL ───────────────────────

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _INVALID = ctypes.c_void_p(-1).value
    PIPE_ACCESS_DUPLEX = 0x3
    FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
    PIPE_REJECT_REMOTE_CLIENTS = 0x8
    GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
    OPEN_EXISTING = 3
    SECURITY_SQOS_PRESENT, SECURITY_IDENTIFICATION = 0x00100000, 0x00010000
    ERROR_FILE_NOT_FOUND, ERROR_ACCESS_DENIED, ERROR_PIPE_BUSY, ERROR_PIPE_CONNECTED = 2, 5, 231, 535
    TOKEN_QUERY, TOKEN_USER_CLASS, PROCESS_QUERY_LIMITED_INFORMATION = 0x8, 1, 0x1000

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                    ("bInheritHandle", wintypes.BOOL)]

    _k32.CreateNamedPipeW.restype = wintypes.HANDLE
    _k32.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                      wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                      ctypes.POINTER(SECURITY_ATTRIBUTES)]
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                 wintypes.DWORD, wintypes.HANDLE]
    _k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _k32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                              ctypes.c_void_p]
    _k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                               ctypes.c_void_p]
    _k32.PeekNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                   ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    _k32.GetNamedPipeServerProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
    _k32.GetNamedPipeClientProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.LocalFree.argtypes = [ctypes.c_void_p]
    _adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.DWORD)]
    _adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]

    def _err(what: str) -> ChannelError:
        return ChannelError(f"{what} failed (Windows error {ctypes.get_last_error()})")

    def _token_sid(process: int) -> str:
        token = wintypes.HANDLE()
        if not _adv.OpenProcessToken(process, TOKEN_QUERY, ctypes.byref(token)):
            raise _err("OpenProcessToken")
        try:
            need = wintypes.DWORD()
            _adv.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(need))
            buf = ctypes.create_string_buffer(need.value)
            if not _adv.GetTokenInformation(token, TOKEN_USER_CLASS, buf, need, ctypes.byref(need)):
                raise _err("GetTokenInformation")
            psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]  # TOKEN_USER.User.Sid
            text = ctypes.c_void_p()
            if not _adv.ConvertSidToStringSidW(psid, ctypes.byref(text)):
                raise _err("ConvertSidToStringSid")
            try:
                return ctypes.wstring_at(text.value)
            finally:
                _k32.LocalFree(text)
        finally:
            _k32.CloseHandle(token)

    def current_sid() -> str:
        return _token_sid(_k32.GetCurrentProcess())

    def process_sid(pid: int) -> str:
        handle = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            raise _err("OpenProcess")
        try:
            return _token_sid(handle)
        finally:
            _k32.CloseHandle(handle)

    def owner_only_sddl(sid: str) -> str:
        """Protected DACL: full access for this user and SYSTEM, nothing for anyone else (no Everyone, no
        Anonymous, no Administrators)."""
        return f"D:P(A;;GA;;;{sid})(A;;GA;;;SY)"

    class PipeConn(Conn):
        def __init__(self, handle: int, server: bool) -> None:
            self.handle, self.server = handle, server

        def _write(self, data: bytes) -> None:
            done = wintypes.DWORD()
            view = memoryview(data)
            while len(view):
                chunk = bytes(view[:65536])
                if not _k32.WriteFile(self.handle, chunk, len(chunk), ctypes.byref(done), None):
                    raise EOFError("pipe closed")
                view = view[done.value:]

        def _read(self, size: int) -> bytes:
            out = bytearray()
            done = wintypes.DWORD()
            while len(out) < size:
                buf = ctypes.create_string_buffer(size - len(out))
                if not _k32.ReadFile(self.handle, buf, size - len(out), ctypes.byref(done), None) or not done.value:
                    raise EOFError("pipe closed")
                out += buf.raw[:done.value]
            return bytes(out)

        def poll(self, timeout: float) -> bool:
            deadline = time.monotonic() + timeout
            avail = wintypes.DWORD()
            while True:
                if not _k32.PeekNamedPipe(self.handle, None, 0, None, ctypes.byref(avail), None):
                    return True  # broken: the next read raises EOFError
                if avail.value:
                    return True
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)

        def close(self) -> None:
            if self.handle:
                if self.server:
                    _k32.DisconnectNamedPipe(self.handle)
                _k32.CloseHandle(self.handle)
                self.handle = 0

    class PipeListener:
        """Creates every pipe instance itself, with the owner-only DACL. The first instance is created with
        FILE_FLAG_FIRST_PIPE_INSTANCE, so a pipe of that name that already exists (a live host, or a squatter) is
        refused rather than joined."""

        def __init__(self, address: str) -> None:
            self.address = address
            self.sid = current_sid()
            sd = ctypes.c_void_p()
            if not _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(owner_only_sddl(self.sid), 1,
                                                                             ctypes.byref(sd), None):
                raise _err("building the pipe's security descriptor")
            self._sd = sd  # kept for the life of the listener; every instance uses it
            self.attrs = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)
            self.lock = threading.Lock()
            self.closed = False
            self.accepting = False
            self.pending = self._instance(first=True)

        def _instance(self, first: bool) -> int:
            mode = PIPE_ACCESS_DUPLEX | (FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0)
            handle = _k32.CreateNamedPipeW(self.address, mode, PIPE_REJECT_REMOTE_CLIENTS, 255, 65536, 65536, 0,
                                           ctypes.byref(self.attrs))
            if handle in (None, 0, _INVALID):
                code = ctypes.get_last_error()
                if first and code in (ERROR_ACCESS_DENIED, ERROR_PIPE_BUSY):
                    raise ChannelBusy("another sign-in host is serving this channel")
                raise ChannelError(f"CreateNamedPipe failed (Windows error {code})")
            return handle

        def accept(self) -> Conn:
            with self.lock:
                if self.closed:
                    raise ChannelError("listener closed")
                self.accepting = True
                handle = self.pending
            connected = _k32.ConnectNamedPipe(handle, None) or ctypes.get_last_error() == ERROR_PIPE_CONNECTED
            with self.lock:
                self.accepting = False
                if self.closed:  # close() woke this accept with a dummy client
                    _k32.DisconnectNamedPipe(handle)
                    _k32.CloseHandle(handle)
                    self.pending = 0
                    raise ChannelError("listener closed")
                if not connected:
                    _k32.CloseHandle(handle)
                    self.pending = self._instance(first=False)
                    raise OSError("ConnectNamedPipe failed")
                self.pending = self._instance(first=False)
            conn = PipeConn(handle, server=True)
            pid = wintypes.ULONG()
            try:  # the DACL already admits only this user; the client's own process is checked too
                ok = _k32.GetNamedPipeClientProcessId(handle, ctypes.byref(pid)) and process_sid(pid.value) == self.sid
            except ChannelError:
                ok = False
            if not ok:
                conn.close()
                raise OSError("a client that is not this user was turned away")
            return conn

        def close(self) -> None:
            """Stop listening. A thread blocked in accept() is woken by one dummy connection first, because closing
            a handle with a synchronous ConnectNamedPipe pending on it can block."""
            with self.lock:
                if self.closed:
                    return
                self.closed = True
                if not self.accepting:
                    if self.pending:
                        _k32.CloseHandle(self.pending)
                        self.pending = 0
                    return
            wake = _k32.CreateFileW(self.address, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING,
                                    SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, None)
            if wake not in (None, 0, _INVALID):
                _k32.CloseHandle(wake)

    def _pipe_connect(address: str, wait: float) -> Conn:
        deadline = time.monotonic() + wait
        while True:
            handle = _k32.CreateFileW(address, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING,
                                      SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, None)
            if handle not in (None, 0, _INVALID):
                break
            code = ctypes.get_last_error()
            if code == ERROR_PIPE_BUSY and time.monotonic() < deadline:
                _k32.WaitNamedPipeW(address, 1000)
                continue
            if code == ERROR_ACCESS_DENIED:
                raise ChannelError("the sign-in channel exists but is not open to you, so it is not used")
            raise NotServing("no sign-in host is serving")
        conn = PipeConn(handle, server=False)
        pid = wintypes.ULONG()
        try:
            same = _k32.GetNamedPipeServerProcessId(handle, ctypes.byref(pid)) and process_sid(pid.value) == current_sid()
        except ChannelError:
            same = False
        if not same:
            conn.close()
            raise ChannelError("the process serving the sign-in channel is not running as you, so nothing was sent")
        return conn


def make_listener(address: str):
    return PipeListener(address) if os.name == "nt" else SocketListener(address)


def connect(address: str, key: bytes, wait: float = 3.0) -> Conn:
    """Open the channel and prove the key both ways. Raises NotServing when nobody serves it."""
    conn = _pipe_connect(address, wait) if os.name == "nt" else _socket_connect(address)
    try:
        client_handshake(conn, key)
    except (ChannelError, OSError, EOFError, ValueError) as exc:
        conn.close()
        raise ChannelError(str(exc) if isinstance(exc, ChannelError) else "the sign-in host closed the channel") \
            from exc
    return conn


# ── the host ────────────────────────────────────────────────────────────

class Browser:
    """The extension's side: framed JSON on stdin and stdout, answers matched by id."""

    def __init__(self, stdin, stdout) -> None:
        self.stdin, self.stdout = stdin, stdout
        self.lock = threading.Lock()
        self.waiting: dict[int, tuple[threading.Event, list]] = {}
        self.next_id = 0
        self.gone = threading.Event()

    def send(self, message: dict[str, Any]) -> None:
        data = json.dumps(message).encode("utf-8")
        with self.lock:
            self.stdout.write(struct.pack("<I", len(data)) + data)
            self.stdout.flush()

    def ask(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        with self.lock:
            self.next_id += 1
            mid = self.next_id
            done = threading.Event()
            box: list = []
            self.waiting[mid] = (done, box)
        try:
            self.send({**request, "id": mid})
            if not done.wait(timeout) and not box:
                return {"ok": False, "error": "the extension did not answer in time"}
            return box[0] if box else {"ok": False, "error": "the extension closed the connection"}
        finally:
            with self.lock:
                self.waiting.pop(mid, None)

    def read_forever(self) -> None:
        while True:
            head = self.stdin.read(4)
            if len(head) < 4:
                break
            size = struct.unpack("<I", head)[0]
            body = self.stdin.read(size)
            if len(body) < size:
                break
            try:
                message = json.loads(body.decode("utf-8"))
            except ValueError:
                continue
            mid = message.get("id") if isinstance(message, dict) else None
            with self.lock:
                slot = self.waiting.get(mid)
            if slot:
                slot[1].append(message)
                slot[0].set()
        self.gone.set()
        with self.lock:
            for done, _box in self.waiting.values():
                done.set()


def serve_client(conn: Conn, browser: Browser, busy: threading.Lock, key: bytes) -> None:
    if not server_handshake(conn, key):
        conn.close()
        return
    if not busy.acquire(timeout=BUSY_WAIT):
        try:
            conn.send({"ok": False, "error": "another sign-in is running; try again in a few minutes"})
        finally:
            conn.close()
        return
    try:
        while not browser.gone.is_set():
            try:
                raw = conn.recv()
            except (EOFError, OSError, ChannelError):
                break
            try:
                request = clean(raw)
            except ValueError as exc:
                conn.send({"ok": False, "error": str(exc)})
                continue
            wait = MAX_WAIT
            if isinstance(raw, dict) and isinstance(raw.get("timeout"), (int, float)):
                wait = max(1.0, min(MAX_WAIT, float(raw["timeout"])))
            conn.send(browser.ask(request, wait))
        if browser.gone.is_set():
            try:
                conn.send({"ok": False, "error": "the browser closed the connection"})
            except (OSError, EOFError, ChannelError):
                pass
    except (OSError, EOFError, ChannelError):
        pass
    finally:
        busy.release()
        conn.close()


def open_listener(address: str, gone: threading.Event | None = None, wait: float = TAKEOVER_WAIT):
    """The listener, once the channel is free. A host that is exiting (an extension reload) lets go within a few
    seconds; a channel still served after `wait` belongs to a live host, so this raises ChannelBusy."""
    deadline = time.monotonic() + wait
    while True:
        try:
            return make_listener(address)
        except ChannelBusy:
            if time.monotonic() >= deadline or (gone is not None and gone.is_set()):
                raise
            time.sleep(0.5)


def serve(browser: Browser, key: bytes, listener) -> None:
    busy = threading.Lock()
    while not browser.gone.is_set():
        try:
            conn = listener.accept()
        except ChannelError:
            return  # closed
        except OSError:
            continue
        threading.Thread(target=serve_client, args=(conn, browser, busy, key), daemon=True).start()


def write_status(status: str) -> None:
    try:
        (here() / "host-status.json").write_text(json.dumps({
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "status": status}) + "\n",
            encoding="utf-8")
    except OSError:
        pass


def main() -> int:
    try:
        key = (here() / "pipe.key").read_bytes().strip()
        address = channel_address(here())
    except (OSError, ChannelError):
        return 1
    if len(key) < 32:
        return 1
    try:
        listener = open_listener(address)
    except ChannelBusy:
        # A second browser with the extension loaded: the first one keeps the channel; this host steps aside.
        write_status("another browser's sign-in host already serves the channel; this one exited")
        return 3
    except ChannelError:
        write_status("the sign-in channel could not be opened")
        return 1
    write_status("serving")
    browser = Browser(sys.stdin.buffer, sys.stdout.buffer)
    threading.Thread(target=serve, args=(browser, key, listener), daemon=True).start()
    browser.read_forever()  # returns when the browser closes the connection
    os._exit(0)  # the listener thread may sit in accept(); nothing to flush


if __name__ == "__main__":
    sys.exit(main())

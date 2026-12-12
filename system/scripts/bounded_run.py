#!/usr/bin/env python3
"""Run a short helper program with a timeout that really ends it, process tree and all.

Why (Dec 10 2026, "Looks like switchboard still can't reach"): subprocess.run(timeout=...) on
Windows kills only the program it started. The wmux tab list runs `python cmux-shim.py`, which starts node; on a
timeout Python killed the shim, then waited with no limit for node to let go of the output pipe. The Switchboard
server's threads sat in that wait while the phone gave up, which left CLOSE_WAIT sockets and a server that did not
answer. Here a timeout stops the whole tree and the final read is bounded too, so the caller always gets control
back within about `timeout` + 12 seconds.
"""
from __future__ import annotations

import os
import subprocess
import threading
from typing import Any

CREATE_NO_WINDOW = 0x08000000


def _has_console() -> bool:
    try:
        import no_window  # noqa: PLC0415
        return no_window.has_console()
    except Exception:  # noqa: BLE001  unknown: ask for a hidden one, as before
        return False


class _Job:
    """A Windows job object holding the child and everything it starts, so a timeout can end them all, even a
    grandchild whose parent already exited (taskkill /T cannot find those: code review). Without the kill-on-close
    limit, so a program a call starts on purpose to keep running is left alone unless the call times out."""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.handle = None
        if os.name != "nt":
            return
        try:
            import ctypes  # noqa: PLC0415
            from ctypes import wintypes  # noqa: PLC0415
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            self.k32 = k32
            job = k32.CreateJobObjectW(None, None)
            if job and k32.AssignProcessToJobObject(job, int(proc._handle)):  # noqa: SLF001
                self.handle = job
            elif job:
                k32.CloseHandle(job)
        except Exception:  # noqa: BLE001  taskkill /T still runs on a timeout
            self.handle = None

    def terminate(self) -> None:
        if self.handle:
            try:
                self.k32.TerminateJobObject(self.handle, 1)
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        if self.handle:
            try:
                self.k32.CloseHandle(self.handle)
            except Exception:  # noqa: BLE001
                pass
            self.handle = None


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop `proc` and every process it started (taskkill /T on Windows, the process group elsewhere)."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False,
                           timeout=10, stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        import signal  # noqa: PLC0415
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def run_status(argv: list[str], timeout: float, env: dict[str, str] | None = None,
               cwd: str | None = None) -> tuple[str, subprocess.CompletedProcess | None]:
    """("ok", the finished program), ("timeout", None) when it outlived `timeout` and its tree was stopped, or
    ("nostart", None) when it could not start. Never raises for a slow or missing program."""
    kwargs: dict[str, Any] = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "stdin": subprocess.DEVNULL,
                              "text": True, "encoding": "utf-8", "errors": "replace", "env": env, "cwd": cwd}
    if os.name == "nt":
        if not _has_console():   # with a console (hidden or not) the child shares it: no extra conhost per call
            kwargs["creationflags"] = CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(argv, **kwargs)
    except (OSError, ValueError):
        return "nostart", None
    job = _Job(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
        return "ok", subprocess.CompletedProcess(argv, proc.returncode, out or "", err or "")
    except subprocess.TimeoutExpired:
        finished = proc.poll()   # the program itself ended; something it started still holds the output pipe
        job.terminate()
        # Windows: the job object above already ended what the program started. Elsewhere the program's process
        # group is stopped, so a finished program's leftover child lets go of the pipe and its output comes back.
        if finished is None or os.name != "nt":
            kill_tree(proc)
        out = err = ""
        try:
            out, err = proc.communicate(timeout=2)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            # Something outside the tree still holds the pipe. Close our ends on a daemon thread: a close waits for
            # the reader still blocked on that pipe, and the caller must get "timeout" back now
            # (second review: closing inline waited as long as the holder lived).
            def _close(pipes=(proc.stdout, proc.stderr)) -> None:
                for pipe in pipes:
                    try:
                        if pipe:
                            pipe.close()
                    except (OSError, ValueError):
                        pass
            threading.Thread(target=_close, name="bounded-run-close", daemon=True).start()
        if finished is not None:
            return "ok", subprocess.CompletedProcess(argv, finished, out or "", err or "")
        return "timeout", None
    finally:
        job.close()


def run(argv: list[str], timeout: float, env: dict[str, str] | None = None,
        cwd: str | None = None) -> subprocess.CompletedProcess | None:
    """The finished program (text stdout and stderr), or None when it could not start or outlived `timeout`.
    Callers that used subprocess.run(..., capture_output=True, text=True) read .returncode and .stdout the same way."""
    return run_status(argv, timeout, env, cwd)[1]

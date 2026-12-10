#!/usr/bin/env python3
"""command-center-loop.sh --once runs under a watchdog (rt-14078b3b29aa).

Two evening ticks once ran for hours: slow tab lists, a release timeout and hung CoS
chrome calls, with nothing to stop them. For two hours no sweep finished, so no queued task started and no finished tab was reaped. A tick past
CC_TICK_MAX_SECONDS is now stopped with every process it started, including the native
Python grandchildren a plain kill leaves running on Windows.

Hermetic: a temp STATE_DIR (the loop treats it as a fixture) and a DIGEST_SCRIPT stand-in
that starts a child and hangs. Wrong impls: no watchdog (the tick runs for the full sleep),
or a kill that stops the tick but leaves its grandchild running.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
LOOP = REPO_ROOT / "system" / "scripts" / "command-center-loop.sh"

HANG = """import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
open(sys.argv[1], "w").write(str(child.pid))
time.sleep(120)
"""


def alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out.split()
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class TickWatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        (self.tmp / "state").mkdir()
        self.digest = self.tmp / "hang_digest.py"
        self.digest.write_text(HANG.replace("sys.argv[1]", repr(str(self.tmp / "child.pid"))), encoding="utf-8", newline="\n")

    def tearDown(self) -> None:
        pid_file = self.tmp / "child.pid"
        if pid_file.exists():
            pid = int(pid_file.read_text() or 0)
            if pid and alive(pid):   # never leave a sleeper behind when the test fails
                subprocess.run(["taskkill", "/F", "/PID", str(pid)] if os.name == "nt" else ["kill", "-9", str(pid)],
                               capture_output=True)
        self._tmp.cleanup()

    def tick(self, max_seconds: str) -> tuple[subprocess.CompletedProcess, float]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CC_", "WMUX", "CMUX_WORKSPACE"))}
        env.update({"SWITCHBOARD_TEST_SANDBOX": "1", "STATE_DIR": str(self.tmp / "state"), "DIGEST_SCRIPT": str(self.digest),
                    "CMUX": str(self.tmp / "no-cmux"), "CC_TICK_MAX_SECONDS": max_seconds})
        started = time.monotonic()
        out = subprocess.run(["bash", str(LOOP), "--once"], env=env, capture_output=True, text=True, timeout=110)
        return out, time.monotonic() - started

    def test_a_hung_tick_is_stopped_with_everything_it_started(self) -> None:
        out, took = self.tick("4")
        self.assertLess(took, 60, out.stdout + out.stderr)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("ran past 4s", out.stdout + out.stderr)
        pid = int((self.tmp / "child.pid").read_text())
        deadline = time.monotonic() + 10
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.5)
        self.assertFalse(alive(pid), "the hung step's own child process survived the watchdog")
        # The killed tick left its lock behind; the next tick takes it over because its holder is gone.
        self.assertTrue((self.tmp / "state" / "command-center-tick.lock").exists())

    def test_a_tick_that_ends_in_time_keeps_its_exit_code_and_leaves_nothing(self) -> None:
        # Wrong impls: the watchdog's sleeper outlives the tick, or a normal tick reads as stopped.
        self.digest.write_text("import sys; sys.exit(3)\n", encoding="utf-8", newline="\n")
        out, took = self.tick("60")
        self.assertLess(took, 55, "the wrapper waited out the watchdog instead of ending with the tick")
        self.assertNotIn("ran past", out.stdout + out.stderr)
        self.assertNotEqual(out.returncode, 124)

    def test_the_watchdog_can_be_turned_off(self) -> None:
        # CC_TICK_MAX_SECONDS=0 runs the tick inline: with a digest that fails at once the tick
        # exits on its own, and no watchdog line is written.
        self.digest.write_text("import sys; sys.exit(3)\n", encoding="utf-8", newline="\n")
        out, _took = self.tick("0")
        self.assertNotIn("ran past", out.stdout + out.stderr)
        self.assertIn("digest script failed", out.stdout + out.stderr)


if __name__ == "__main__":
    unittest.main()

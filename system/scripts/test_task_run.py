#!/usr/bin/env python3
"""Tests for system/windows/task-run.sh, the run step of every \\switchboard\\ scheduled task.

rt-44759ffdf476: runs that Task Scheduler started in a
momentary Modern Standby wake died at the real wake with "[switchboard task] exit 127" and no error
text. Git Bash reports a Windows crash status such as 0xC0000142 as a silent 127, so the helper
retries 127. These tests run the helper under bash with fake commands (no scheduled task, no
live tab) and pin the task actions in the registration script.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "system" / "windows" / "task-run.sh"
REGISTER = ROOT / "system" / "windows" / "register-scheduled-tasks.ps1"
WINDOWS = os.name == "nt"


def find_bash() -> str | None:
    if WINDOWS:
        for candidate in (r"C:\Program Files\Git\usr\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe"):
            if Path(candidate).is_file():
                return candidate
        return None
    return shutil.which("bash")


def posix(path: Path | str) -> str:
    text = str(path).replace("\\", "/")
    match = re.match(r"^([A-Za-z]):/(.*)$", text)
    return f"/{match.group(1).lower()}/{match.group(2)}" if match else text


BASH = find_bash()


@unittest.skipUnless(BASH, "bash not found")
class TaskRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="task-run-"))
        self.log = self.tmp / "task.log"
        self.count = self.tmp / "count"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def flaky(self, failures: int, fail_cmd: str, ok_cmd: str = "echo ran ok") -> Path:
        """A command that runs fail_cmd on its first `failures` calls, then ok_cmd."""
        script = self.tmp / "flaky.sh"
        script.write_text(
            f'n=0; [ -f "{posix(self.count)}" ] && read -r n < "{posix(self.count)}"\n'
            f'n=$((n + 1)); echo "$n" > "{posix(self.count)}"\n'
            f'if [ "$n" -le {failures} ]; then {fail_cmd}; else {ok_cmd}; fi\n',
            encoding="utf-8", newline="\n")
        return script

    def run_helper(self, *command: str, attempts: int = 3) -> int:
        env = dict(os.environ, SWITCHBOARD_TASK_RETRY_WAIT="0", SWITCHBOARD_TASK_ATTEMPTS=str(attempts))
        line = f'source "{posix(HELPER)}"; switchboard_task_run "{posix(self.log)}" ' + " ".join(command)
        return subprocess.run([BASH, "-c", line], env=env, timeout=60).returncode

    def calls(self) -> int:
        return int(self.count.read_text().strip()) if self.count.exists() else 0

    def text(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace") if self.log.exists() else ""

    def test_success_writes_only_the_command_output(self) -> None:
        self.assertEqual(self.run_helper("echo", "hello"), 0)
        self.assertEqual(self.text(), "hello\n")

    def test_exit_127_is_retried_and_the_recovery_is_logged(self) -> None:
        script = self.flaky(1, "exit 127")
        self.assertEqual(self.run_helper("bash", f'"{posix(script)}"'), 0)
        self.assertEqual(self.calls(), 2)
        text = self.text()
        self.assertRegex(text, r"\[switchboard task\] exit 127 at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4} "
                               r"\(attempt 1 of 3, retrying in 0s\)")
        self.assertIn("ran ok", text)
        self.assertRegex(text, r"\[switchboard task\] ok at .* on attempt 2 of 3")

    def test_a_persistent_127_gives_up_after_three_attempts(self) -> None:
        script = self.flaky(99, "exit 127")
        self.assertEqual(self.run_helper("bash", f'"{posix(script)}"'), 127)
        self.assertEqual(self.calls(), 3)
        self.assertRegex(self.text(), r"exit 127 at .* \(attempt 3 of 3\)\n$")

    def test_other_failures_are_not_retried(self) -> None:
        script = self.flaky(99, "echo boom >&2; exit 1")
        self.assertEqual(self.run_helper("bash", f'"{posix(script)}"'), 1)
        self.assertEqual(self.calls(), 1)
        self.assertIn("boom", self.text())
        self.assertRegex(self.text(), r"\[switchboard task\] exit 1 at .* \(attempt 1 of 3\)")

    def test_a_missing_command_says_so_and_is_not_retried(self) -> None:
        self.assertEqual(self.run_helper("no-such-command-switchboard"), 127)
        self.assertIn("command not found", self.text())
        self.assertRegex(self.text(), r"\[switchboard task\] exit 127 at .* \(attempt 1 of 3\)\n$")
        self.assertEqual(self.text().count("[switchboard task] exit 127"), 1)

    def test_a_127_after_partial_work_is_not_retried(self) -> None:
        # A set -e script whose tool is missing halfway would redo its first half.
        script = self.flaky(99, "echo did half the work; exit 127")
        self.assertEqual(self.run_helper("bash", f'"{posix(script)}"'), 127)
        self.assertEqual(self.calls(), 1)

    def test_an_older_log_line_does_not_block_the_retry(self) -> None:
        self.log.write_text("yesterday's run\n", encoding="utf-8")
        script = self.flaky(1, "exit 127")
        self.assertEqual(self.run_helper("bash", f'"{posix(script)}"'), 0)
        self.assertEqual(self.calls(), 2)
        self.assertTrue(self.text().startswith("yesterday's run\n"))

    def test_the_command_reads_dev_null(self) -> None:
        self.assertEqual(self.run_helper("bash", "-c", "'read -r x || echo eof'"), 0)
        self.assertEqual(self.text(), "eof\n")

    @unittest.skipUnless(WINDOWS, "Windows crash statuses only")
    def test_a_windows_start_failure_reads_as_a_silent_127_and_is_retried(self) -> None:
        # 0xC0000142 (STATUS_DLL_INIT_FAILED): a process that could not finish starting. Git Bash
        # turns it into 127 and prints nothing, which is what the incident logs showed.
        python = posix(sys.executable)
        crash = f"\"{python}\" -c 'import ctypes; ctypes.windll.kernel32.ExitProcess(0xC0000142)'"
        script = self.flaky(1, crash)
        self.assertEqual(self.run_helper("bash", f'"{posix(script)}"'), 0)
        self.assertEqual(self.calls(), 2)
        before_ok = self.text().split("ran ok")[0]
        self.assertEqual(re.sub(r"\[switchboard task\] exit 127 at [^\n]*\n", "", before_ok), "",
                         "the crash left error text; the incident logs had none")


class TaskActionTests(unittest.TestCase):
    def test_every_native_task_runs_through_task_run(self) -> None:
        text = REGISTER.read_text(encoding="utf-8")
        native = text[text.index("function Native-Action"):text.index("function Wsl-Action")]
        self.assertIn("source system/windows/task-run.sh 2>/dev/null || $TaskRunFallback", native)
        self.assertIn("switchboard_task_run '$logPosix' $cmd", native)
        self.assertIn("$TaskRunFallback = 'switchboard_task_run() {", text)
        self.assertIn('< /dev/null >> "$log" 2>&1', text)

    def test_no_task_wakes_the_laptop(self) -> None:
        for path in [REGISTER]:
            with self.subTest(path.name):
                self.assertNotIn("-WakeToRun", path.read_text(encoding="utf-8"))

    @unittest.skipUnless(BASH, "bash not found")
    def test_the_fallback_runs_once_and_logs_like_the_old_action(self) -> None:
        # The live tasks use it until task-run.sh is in the checkout they run from.
        texts = [REGISTER.read_text(encoding="utf-8")]
        fallbacks = {re.search(r"\$(?:TaskRunFallback|fallback) = '([^']+)'", t).group(1) for t in texts}
        self.assertEqual(len(fallbacks), 1, "the script carries different fallbacks")
        fallback = fallbacks.pop()
        with tempfile.TemporaryDirectory() as tmp:
            log = posix(Path(tmp) / "task.log")
            for command, rc, expected in (("echo fine", 0, "fine\n"),
                                          ("bash -c 'echo out; exit 3'", 3, "out\n[switchboard task] exit 3\n"),
                                          ("bash -c 'read -r x || echo eof'", 0, "eof\n")):
                with self.subTest(command):
                    Path(tmp, "task.log").unlink(missing_ok=True)
                    line = f"source /nonexistent-switchboard 2>/dev/null || {fallback}; switchboard_task_run '{log}' {command}"
                    self.assertEqual(subprocess.run([BASH, "-c", line], timeout=60).returncode, rc)
                    self.assertEqual(Path(tmp, "task.log").read_text(encoding="utf-8"), expected)

    def test_helper_starts_no_process_on_the_success_path(self) -> None:
        body = HELPER.read_text(encoding="utf-8")
        # _switchboard_task_wrote_since runs stat, but only after a failed attempt.
        func = body.split("switchboard_task_run() {", 1)[1]
        self.assertNotRegex(func, r"\$\((?!\()", "command substitution starts a process")
        self.assertNotIn("`", func)
        self.assertNotRegex(func, r"\bdate\b")


if __name__ == "__main__":
    unittest.main()

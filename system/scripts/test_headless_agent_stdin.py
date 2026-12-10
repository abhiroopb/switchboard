#!/usr/bin/env python3
"""switchboard-headless-agent.sh --stdin hands the prompt to the agent CLI on stdin.

Why: a prompt passed as one argument hits the OS command-line cap: 32,767 characters on Windows (CreateProcess), about
1 MB on macOS. A job that pastes a whole document into the prompt failed with "Argument list too long" on macOS and
fails at a far smaller size on Windows.

Wrong impls these tests catch: --stdin passed through as the prompt text; the agent resolver reading (and eating) the
piped prompt; the plain argument form changed; no usage error with no arguments.

Run: python3 -m unittest -v test_headless_agent_stdin   (from system/scripts)
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

os.environ["SWITCHBOARD_TEST_SANDBOX"] = "1"

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "switchboard-headless-agent.sh"
BASH = shutil.which("bash")

# Prints the arguments it got after the fixed flags, then how many bytes came on stdin.
FAKE_AGENT = """#!/usr/bin/env bash
last=""
for a in "$@"; do last="$a"; done
echo "argc=$#"
echo "last=${last:0:40}"
echo "stdin_bytes=$(wc -c | tr -d ' ')"
"""


@unittest.skipUnless(BASH, "bash is required")
class HeadlessAgentStdin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        fake = self.tmp / "fake-agent"
        fake.write_text(FAKE_AGENT, newline="\n")
        fake.chmod(0o755)
        self.env = {**os.environ, "SWITCHBOARD_AGENT": "claude", "SWITCHBOARD_CLAUDE_BIN": str(fake),
                    "SWITCHBOARD_AMP_BIN": str(fake)}

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_agent(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
        return subprocess.run([BASH, str(SCRIPT), *args], input=stdin, capture_output=True, text=True,
                              env=self.env, timeout=60)

    def fields(self, out: str) -> dict[str, str]:
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    def test_plain_form_passes_the_prompt_as_the_last_argument(self) -> None:
        out = self.run_agent("Reply with ok.", stdin="")
        self.assertEqual(out.returncode, 0, out.stderr)
        f = self.fields(out.stdout)
        self.assertEqual(f["last"], "Reply with ok.")
        self.assertEqual(f["stdin_bytes"], "0")

    def test_stdin_form_passes_no_prompt_argument_and_keeps_stdin(self) -> None:
        prompt = "x" * 100_000   # past the Windows command-line cap
        out = self.run_agent("--stdin", stdin=prompt)
        self.assertEqual(out.returncode, 0, out.stderr)
        f = self.fields(out.stdout)
        self.assertEqual(f["stdin_bytes"], str(len(prompt)))
        self.assertNotEqual(f["last"], "--stdin")
        self.assertNotIn("x" * 40, f["last"])

    def test_stdin_form_on_amp_passes_no_prompt_argument(self) -> None:
        self.env["SWITCHBOARD_AGENT"] = "amp"
        out = self.run_agent("--stdin", stdin="hello")
        self.assertEqual(out.returncode, 0, out.stderr)
        f = self.fields(out.stdout)
        self.assertEqual(f["last"], "-x")
        self.assertEqual(f["stdin_bytes"], "5")

    def test_no_arguments_prints_usage(self) -> None:
        out = self.run_agent()
        self.assertEqual(out.returncode, 2)
        self.assertIn("--stdin", out.stderr)


if __name__ == "__main__":
    unittest.main()

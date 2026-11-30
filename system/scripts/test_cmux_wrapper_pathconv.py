#!/usr/bin/env python3
"""The cmux wrapper types "/exit" as "/exit".

Git Bash rewrites a leading-slash argument into a Windows path when it starts a native
program, so `cmux send --workspace W "/exit"` reached CoS as "C:/Program Files/Git/exit"
and CoS did not exit. The wrapper (system/scripts/mux/cmux) now turns that conversion off
for `send` and `message`, whose text is never a path, and keeps it for every other command,
whose callers pass /c/... file paths. The test copies the wrapper beside a stand-in shim
that prints the arguments it received. On macOS and Linux there is no conversion, so both
cases pass trivially.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
WRAPPER = HERE / "mux" / "cmux"
BASH = shutil.which("bash") or "bash"
STUB = "import json, sys\nprint(json.dumps(sys.argv[1:]))\n"


class WrapperPathConversion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cmux-wrapper-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        shutil.copy(WRAPPER, self.tmp / "cmux")
        (self.tmp / "cmux-shim.py").write_text(STUB, encoding="utf-8")

    def wrapper_path(self, msys: bool = False) -> str:
        path = (self.tmp / "cmux").as_posix()
        if msys and len(path) > 2 and path[1] == ":":
            path = f"/{path[0].lower()}{path[2:]}"   # the /c/... form lib/mux.sh hands out
        return path

    def argv(self, *args: str, msys: bool = False) -> list[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MSYS", "CMUX"))}
        env["SWITCHBOARD_PYTHON"] = sys.executable.replace("\\", "/")
        out = subprocess.run([BASH, self.wrapper_path(msys), *args], capture_output=True, text=True,
                             encoding="utf-8", env=env, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_send_and_message_text_stays_as_typed(self) -> None:
        self.assertEqual(self.argv("send", "--workspace", "workspace:1", "/exit"),
                         ["send", "--workspace", "workspace:1", "/exit"])
        self.assertEqual(self.argv("message", "--ref", "workspace:1", "/rc"), ["message", "--ref", "workspace:1", "/rc"])

    def test_send_works_when_the_wrapper_is_named_by_its_msys_path(self) -> None:
        """Code review: with conversion off, a /c/... shim path never reached Python as a file."""
        self.assertEqual(self.argv("send", "/exit", msys=True), ["send", "/exit"])
        self.assertEqual(self.argv("read-screen", msys=True), ["read-screen"])

    def test_other_commands_keep_the_conversion(self) -> None:
        got = self.argv("read-screen", "/c/Users")[1]
        if os.name == "nt":
            self.assertNotEqual(got, "/c/Users", "file paths still convert for a native Python")
        else:
            self.assertEqual(got, "/c/Users")


if __name__ == "__main__":
    unittest.main()

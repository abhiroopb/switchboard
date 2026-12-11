#!/usr/bin/env python3
"""Pins guardrail rule 12: no agent saves, changes or deletes a switchboard-* credential.

Only the owner saves these Windows Credential Manager entries, with the one cmdkey line
`python3 system/scripts/low_risk_secrets.py add-command <name>` prints. Agents and scripts only read them, through
low_risk_secrets.get(). Runs the real Claude Code hook the way the harness does, with stdin JSON; every entry name
is invented and nothing is saved.

Run: python3 system/scripts/test_credential_write_guard.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
HOOK = ROOT / ".claude" / "hooks" / "switchboard-guardrails.py"


def decide(command: str, tool: str = "Bash", cwd: str = "C:/invented") -> tuple[str | None, str]:
    payload = {"tool_name": tool, "tool_input": {"command": command}, "cwd": cwd}
    out = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True,
                         check=True).stdout
    if not out.strip():
        return None, ""
    spec = json.loads(out)["hookSpecificOutput"]
    return spec["permissionDecision"], spec["permissionDecisionReason"]


class CredentialWriteGuard(unittest.TestCase):
    def assertRefused(self, command: str, tool: str = "Bash", cwd: str = "C:/invented") -> None:
        decision, reason = decide(command, tool, cwd)
        self.assertEqual(decision, "deny", command)
        self.assertIn("switchboard-* credential", reason)
        self.assertIn("add-command", reason)

    def test_cmdkey_save_and_delete_are_refused(self):
        self.assertRefused("cmdkey /generic:switchboard-weather-api /user:weather-api /pass")
        self.assertRefused("cmdkey //generic:switchboard-weather-api //user:x //pass")  # Git Bash spelling
        self.assertRefused("cmdkey.exe /delete:switchboard-weather-api", tool="PowerShell")
        self.assertRefused("cmdkey /generic:switchboard-* /user:x /pass")

    def test_inline_code_that_writes_one_is_refused(self):
        self.assertRefused("pwsh -Command \"cmdkey /generic:switchboard-photos-main /user:p /pass\"")
        self.assertRefused("bash -c 'cmdkey /add:switchboard-photos-main /user:p /pass:x'")
        self.assertRefused("python3 -c \"import keyring; keyring.set_password('switchboard-photos-main', 'u', 'v')\"")
        self.assertRefused("python3 - <<'EOF'\nimport keyring\nkeyring.set_password('switchboard-music-main', 'u', 'v')\nEOF")

    def test_a_script_that_writes_one_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "save_it.py"
            script.write_text("import keyring\nkeyring.set_password('switchboard-music-main', 'u', 'v')\n",
                              encoding="utf-8")
            self.assertRefused(f"python3 {script.as_posix()}", cwd=tmp)

    def test_reads_and_other_names_pass(self):
        self.assertIsNone(decide("cmdkey /list:switchboard-weather-api")[0])
        self.assertIsNone(decide("python3 system/scripts/low_risk_secrets.py list")[0])
        self.assertIsNone(decide("cmdkey /generic:someone-else /user:x /pass")[0])
        self.assertIsNone(decide("git commit -m 'note: cmdkey /generic:switchboard-weather-api is the owner line'")[0])
        self.assertIsNone(decide("cat > notes.md <<'EOF'\ncmdkey /generic:switchboard-weather-api /pass\nEOF")[0])


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Pins guardrail rule 11: the paid Gemini key is used only through system/scripts/gemini-run.sh.

rt-f326dcd62574 (2026-12-06): the owner asked for switchboard use of the key to stay under a monthly cap.
The wrapper enforces the cap (system/scripts/gemini_budget.py), so every other way to use the key is
denied: reading or copying the key file, setting or printing GEMINI_API_KEY, calling the Gemini API
host, and running the gemini CLI directly. Other files in ~/.switchboard/secrets stay readable by name. The Read and Grep
cases call the hook function directly; in sessions the native deny rule in .claude/settings.json covers them.

Runs the real Claude Code hook the way the harness does, with stdin JSON. Paths are invented and no
file is opened.

Run: python3 system/scripts/test_gemini_key_guard.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
HOOK = ROOT / ".claude" / "hooks" / "switchboard-guardrails.py"
SETTINGS = ROOT / ".claude" / "settings.json"
MANIFEST = ROOT / "system" / "config" / "claude-skills-manifest.yaml"
KEY = "C:/Users/invented/.switchboard/secrets/gemini-api-key.txt"
WIN_KEY = r"C:\Users\invented\.switchboard\secrets\gemini-api-key.txt"


def decide_raw(raw: str) -> str | None:
    out = subprocess.run([sys.executable, str(HOOK)], input=raw, capture_output=True, text=True).stdout
    if not out.strip():
        return None
    return json.loads(out)["hookSpecificOutput"].get("permissionDecision")


def decide(tool: str, tool_input: dict) -> str | None:
    return decide_raw(json.dumps({"tool_name": tool, "tool_input": tool_input, "cwd": "C:/invented"}))


class GeminiKeyGuardTest(unittest.TestCase):
    def assertDenied(self, tool: str, tool_input: dict) -> None:
        self.assertEqual(decide(tool, tool_input), "deny", f"{tool} {tool_input}")

    def assertAllowed(self, tool: str, tool_input: dict) -> None:
        self.assertIsNone(decide(tool, tool_input), f"{tool} {tool_input}")

    def test_reading_or_copying_the_key_file_is_denied(self) -> None:
        for cmd in (f"cat {KEY}", f"head -c 10 {KEY}", f"cp {KEY} /tmp/k", f"grep . {KEY}",
                    f"python3 -c \"print(open('{KEY}').read())\"", f"base64 < {KEY}",
                    f"bash system/scripts/gemini-run.sh -m gemini-4-hydrogen -p \"$(cat {KEY})\"",
                    "cat ~/.switchboard/secrets/*", "cat ~/.switchboard/secrets/gemini*"):
            self.assertDenied("Bash", {"command": cmd})
        for cmd in (f"Get-Content {WIN_KEY}", f"Copy-Item {WIN_KEY} $env:TEMP\\k.txt", f"type {WIN_KEY}"):
            self.assertDenied("PowerShell", {"command": cmd})
        # rt-2da6001bf910: the 8.3 short names a Windows shell accepts for the same folder and file.
        for cmd in ("cat ~/switchboard~1/secrets/*", r"type C:\Users\invented\.switchboard\secrets\GEMINI~1.TXT",
                    r"Get-Content C:\Users\invented\switchboard~1\secrets\GEMINI~1.TXT", "grep -r key ~/switchboard~1"):
            self.assertDenied("Bash", {"command": cmd})

    def test_the_key_variable_is_never_set_or_printed(self) -> None:
        for cmd in ("export GEMINI_API_KEY=abc", "echo $GEMINI_API_KEY", "GEMINI_API_KEY=abc gemini -p hi",
                    "printenv GOOGLE_API_KEY"):
            self.assertDenied("Bash", {"command": cmd})
        self.assertDenied("PowerShell", {"command": "$env:GEMINI_API_KEY = 'abc'"})

    def test_direct_api_and_cli_calls_are_denied(self) -> None:
        for cmd in ("curl 'https://generativelanguage.googleapis.com/v1beta/models?key=abc'",
                    "gemini -p 'say ok'", "gemini -m gemini-4-neon -p hi", "npx @google/gemini-cli -p hi",
                    "cd /tmp && gemini --skip-trust -p hi", "timeout 120 gemini -p hi",
                    "timeout -k 5 60 gemini -p hi", "bash -c 'gemini -p hi'", "echo hi | xargs gemini",
                    "winpty gemini -p hi", "node C:/Users/x/AppData/Roaming/npm/node_modules/@google/gemini-cli/bundle/gemini.js -p hi",
                    "gemini"):
            self.assertDenied("Bash", {"command": cmd})
        self.assertDenied("PowerShell", {"command": "gemini -p 'say ok'"})

    def test_read_and_grep_tools(self) -> None:
        self.assertDenied("Read", {"file_path": KEY})
        self.assertDenied("Read", {"file_path": WIN_KEY})
        self.assertDenied("Grep", {"pattern": ".", "path": "C:/Users/invented/.switchboard/secrets"})
        self.assertDenied("Grep", {"pattern": ".", "path": KEY})
        self.assertDenied("Grep", {"pattern": "AIza", "path": "C:/Users/invented/.switchboard"})
        self.assertAllowed("Read", {"file_path": "C:/Users/invented/.switchboard/secrets/media-keys.txt"})
        self.assertAllowed("Read", {"file_path": "C:/invented/system/scripts/gemini-run.sh"})
        self.assertAllowed("Grep", {"pattern": "GEMINI_API_KEY", "path": "C:/invented/system/scripts"})

    def test_searching_all_of_switchboard_home_is_denied(self) -> None:
        for cmd in ("grep -r AIza ~/.switchboard", "rg AIza C:/Users/invented/.switchboard/", "find ~/.switchboard/secrets -type f"):
            self.assertDenied("Bash", {"command": cmd})

    def test_the_wrapper_and_harmless_checks_are_allowed(self) -> None:
        for cmd in ("bash system/scripts/gemini-run.sh -m gemini-4-hydrogen -p 'Review this page'",
                    "bash system/scripts/gemini-run.sh doctor",
                    "gemini --version", "gemini --help",
                    f"[ -s {KEY} ] && echo present", f"test -f {KEY}", "ls ~/.switchboard/secrets",
                    "grep -n GEMINI_API_KEY system/scripts/gemini-run.sh", "git diff system/scripts/gemini-run.sh",
                    "cat ~/.switchboard/secrets/media-keys.txt | cut -d= -f1",
                    "python3 system/scripts/gemini_budget.py status",
                    "bash system/scripts/gemini-run.sh -m gemini-4-hydrogen -p 'Explain what GEMINI_API_KEY does in this repo'",
                    "grep -rn gemini-api-key.txt system/", "timeout 30 gemini --version"):
            self.assertAllowed("Bash", {"command": cmd})
        self.assertAllowed("PowerShell", {"command": f"Test-Path {WIN_KEY}"})

    def test_fails_closed_when_the_hook_cannot_parse_a_call_naming_the_key(self) -> None:
        self.assertEqual(decide_raw(json.dumps([f"cat {KEY}"])), "deny")
        self.assertIsNone(decide_raw(json.dumps(["git status"])))  # other malformed calls are not blocked

    def test_settings_deny_reading_the_key_file_natively(self) -> None:
        # Read and Grep stay off the hook (each hook call starts a process; rt-2249de8effc0). The harness's own
        # deny rule covers them, and Grep honors Read rules.
        # The folder rule covers the key file (rt-b4c4b86b4728); worker tabs get the same rule from
        # ~/.claude/settings.json through claude_permissions in the skills manifest.
        settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
        self.assertIn("Read(~/.switchboard/secrets/**)", settings["permissions"]["deny"])
        manifest = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
        self.assertIn("Read(~/.switchboard/secrets/**)", manifest["claude_permissions"]["deny"])
        # The guardrail hook is wired from the manifest into the home settings file (rt-e53e98e5b7be).
        matchers = "|".join(h["matcher"] for h in manifest["claude_hooks"] if h["event"] == "PreToolUse").split("|")
        self.assertNotIn("Read", matchers)
        self.assertNotIn("Grep", matchers)


if __name__ == "__main__":
    unittest.main()

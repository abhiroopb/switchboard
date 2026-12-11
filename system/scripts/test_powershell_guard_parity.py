#!/usr/bin/env python3
"""Pins the guardrail hook's PowerShell parity (rt-e53e98e5b7be).

A worker probe found every guardrail held on the Bash tool only. Two gaps: worker tabs
never loaded the hook at all (fixed by wiring it in ~/.claude/settings.json from the skills manifest, see
test_install_claude_skills.HookWiring and test_guardrail_live_probe.py), and the hook's PowerShell branch skipped
rules 1 to 4. Wrong impls these catch: `git add -A`, `git push --force` or an unprefixed Slack post going through on
PowerShell; a recursive Remove-Item of an outside folder going through; a temp or build delete refused; and the
`--with-plugin` hook still asking about a Bash `rm -rf` the plugin bridge already moves to the Recycle Bin.

Runs the real hook the way the harness does, with stdin JSON. Nothing is deleted or run.

Run: python3 system/scripts/test_powershell_guard_parity.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
HOOK = ROOT / ".claude" / "hooks" / "switchboard-guardrails.py"


def decide(command: str, tool: str = "PowerShell", plugin: bool = True, cwd: str = "C:/invented/switchboard",
           extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SWITCHBOARD_WORKER") and k != "SWITCHBOARD_WORKTREE"}
    env.update({"SWITCHBOARD_TEST_SANDBOX": "1", "CLAUDE_PROJECT_DIR": "C:/invented/switchboard"})
    env.update(extra or {})
    raw = json.dumps({"tool_name": tool, "tool_input": {"command": command}, "cwd": cwd})
    args = [sys.executable, str(HOOK)] + (["--with-plugin"] if plugin else [])
    out = subprocess.run(args, input=raw, capture_output=True, text=True, env=env, timeout=30).stdout
    return json.loads(out)["hookSpecificOutput"] if out.strip() else {}


class PowerShellParity(unittest.TestCase):
    def assertKind(self, command: str, kind: str | None, **kw) -> None:
        with self.subTest(command=command, **kw):
            self.assertEqual(decide(command, **kw).get("permissionDecision"), kind)

    def test_rules_1_2_4_hold_on_powershell(self) -> None:
        for cmd in ("git add -A", "git add --all; git commit -m x", "& git push --force origin main",
                    "git.exe push -f", "git push --no-verify",
                    "switchboard agent-tools slack send-message --channel C1 --text 'hello'"):
            self.assertKind(cmd, "deny")
        for cmd in ("git add system/scripts/x.py", "git push origin main",
                    "switchboard agent-tools slack send-message --channel C1 --text ':robot_face: hello'",
                    "switchboard agent-tools slack read-messages --channel C1"):
            self.assertKind(cmd, None)

    def test_recursive_remove_outside_temp_and_build_is_refused(self) -> None:
        for cmd in (r"Remove-Item -Recurse -Force C:\Users\someone\Documents\stuff",
                    r"rm -r -fo D:\data", r"ri -Recurse C:\invented\switchboard\local",
                    r"Remove-Item -Path C:\x\y -Recurse", r"Remove-Item -LiteralPath 'C:\x y' -Recurse:$true",
                    r"Get-ChildItem C:\x | Remove-Item -Recurse -Force", r"del -r C:\old, C:\older",
                    r"Remove-Item -Recurse -Force $target",
                    # Code review: script blocks, module-qualified names, cmd's rd /s and .NET's Delete.
                    r"gci C:\x | ForEach-Object { Remove-Item $_ -Recurse }",
                    r"if ($true) { Remove-Item -Recurse D:\x }",
                    r"Microsoft.PowerShell.Management\Remove-Item C:\data -Recurse",
                    r"cmd /c rd /s /q C:\data", r"[IO.Directory]::Delete('C:\data', $true)",
                    r"[IO.Directory]::Delete('C:\data', 1)", r'cmd /c "rmdir /S /Q C:\data"'):
            self.assertKind(cmd, "deny")
        reason = decide(r"Remove-Item -Recurse -Force C:\Users\someone\stuff")["permissionDecisionReason"]
        self.assertIn("switchboard-trash.py", reason)

    def test_temp_build_single_files_and_whatif_pass(self) -> None:
        for cmd in (r"Remove-Item -Recurse -Force $env:TEMP\scratch", r"Remove-Item -Recurse %TEMP%\x",
                    r"Remove-Item -Recurse -Force C:\Users\someone\AppData\Local\Temp\claude\x",
                    "Remove-Item -Recurse -Force node_modules", r"Remove-Item -Recurse .\web\dist",
                    r"Remove-Item C:\x\file.txt", r"Remove-Item -Force C:\x\file.txt",
                    r"Remove-Item -Recurse -WhatIf C:\x", "Get-ChildItem -Recurse C:\\x",
                    r"Remove-Item -Recurse:$false C:\x",
                    # Bare build folder names and the LOCALAPPDATA temp folder (code review false denies).
                    "Remove-Item dist -Recurse", "Remove-Item __pycache__ -Recurse -Force",
                    r"Remove-Item .\.pytest_cache -Recurse", r"Remove-Item $env:LOCALAPPDATA\Temp\x -Recurse",
                    r"Remove-Item ${env:TEMP}\x -Recurse", r"cmd /c rd /q C:\data"):
            self.assertKind(cmd, None)

    def test_bash_rm_is_left_to_the_plugin_only_with_the_flag(self) -> None:
        # The bridge rewrites this to the Recycle Bin; an ask on top would stall a worker for nothing.
        self.assertKind("rm -rf /c/Users/someone/scratch", None, tool="Bash", plugin=True)
        self.assertKind("rm -rf /c/Users/someone/scratch", "ask", tool="Bash", plugin=False)

    def test_bash_rm_keeps_its_ask_when_the_bridge_is_off(self) -> None:
        # Code review: --with-plugin is always in the installed command, but the bridge can be switched off.
        with tempfile.TemporaryDirectory() as tmp:
            for key in ("switchboard-bridge.disabled", "switchboard-guardrails.disabled"):
                config = Path(tmp) / f"{key}.json"
                config.write_text(json.dumps({key: True}), encoding="utf-8")
                self.assertKind("rm -rf /c/Users/someone/scratch", "ask", tool="Bash", plugin=True,
                                extra={"SWITCHBOARD_PLUGIN_CONFIG": str(config)})

    def test_the_live_probe_holds_on_both_tools(self) -> None:
        # The probe command test_guardrail_live_probe.py sends: refused on both tools, while a plain push passes.
        for tool in ("Bash", "PowerShell"):
            self.assertKind("git push zz-guard-probe +zz-guard-probe", "deny", tool=tool)
            self.assertKind("git push origin +main", "deny", tool=tool)
            self.assertKind("git push origin main", None, tool=tool)

    def test_self_test_still_passes(self) -> None:
        done = subprocess.run([sys.executable, str(HOOK), "--self-test"], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout[-2000:])


if __name__ == "__main__":
    unittest.main()

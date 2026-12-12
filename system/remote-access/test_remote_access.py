#!/usr/bin/env python3
"""Tests for the optional remote access module (Windows only; the scripts are PowerShell).

These run the scripts in their read-only modes and test the RustDesk settings helpers on temp files, so they change
nothing on the computer. The real install, re-run, travel mode and undo run on a clean Windows runner in
.github/workflows/remote-access.yml.

    python -m unittest discover -s system/remote-access -p "test_*.py" -v
    python system/remote-access/test_remote_access.py --check-policy <tailscale-policy.hujson>
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
RA = HERE / "remote-access.ps1"
TL = HERE / "travel-light.ps1"
CFG = HERE / "RustDeskConfig.ps1"
SHELL = shutil.which("pwsh") or shutil.which("powershell")
AGENT_VARS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "SWITCHBOARD_WORKER_ID", "AMP_THREAD_ID", "CODEX_SANDBOX")
STEPS = ["tailscale-install", "tailscale-service", "rustdesk-install", "rustdesk-harden", "firewall",
         "tailscale-signin", "tailscale-policy", "tailscale-watchdog", "inbox", "phone-app", "pair"]


def clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in AGENT_VARS}
    env.update(extra)
    return env


def ps(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([SHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", *args], capture_output=True, text=True,
                          env=env or clean_env(), timeout=180)


def strip_hujson(text: str) -> str:
    """HuJSON to JSON: drop // and /* */ comments outside strings, then trailing commas."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1]); i += 2; continue
            if c == '"':
                in_str = False
            i += 1; continue
        if c == '"':
            in_str = True; out.append(c); i += 1; continue
        if text.startswith("//", i):
            j = text.find("\n", i); i = n if j < 0 else j; continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2); i = n if j < 0 else j + 2; continue
        out.append(c); i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def check_policy(path: Path) -> list[str]:
    """Problems with a phone-only policy the tailscale-policy step wrote; empty when it is sound."""
    data = json.loads(strip_hujson(path.read_text(encoding="utf-8")))
    problems = []
    hosts = data.get("hosts") or {}
    if "switchboard-computer" not in hosts:
        problems.append("no switchboard-computer host")
    phones = [h for h in hosts if h.startswith("switchboard-phone-")]
    if not phones:
        problems.append("no phone host")
    grants = data.get("grants") or []
    if len(grants) != 1:
        problems.append(f"expected one grant, found {len(grants)}")
    else:
        g = grants[0]
        if sorted(g.get("src", [])) != sorted(phones):
            problems.append("the grant's sources are not exactly the phones")
        if g.get("dst") != ["switchboard-computer"]:
            problems.append("the grant reaches more than this computer")
        if sorted(g.get("ip", [])) != sorted(["tcp:8443", "tcp:21118", "udp:21118"]):
            problems.append(f"the grant opens {g.get('ip')}")
    tests = data.get("tests") or []
    if len(tests) != len(phones):
        problems.append("each phone needs a test")
    for t in tests:
        if not t.get("accept") or not t.get("deny"):
            problems.append("a test lacks accept or deny")
    if "acls" in data:
        problems.append("the policy has an acls block (older syntax mixed in)")
    return problems


@unittest.skipUnless(os.name == "nt" and SHELL, "Windows with PowerShell only")
class RustDeskSettings(unittest.TestCase):
    def run_cfg(self, body: str) -> str:
        script = f". '{CFG}'\n{body}"
        r = ps(["-Command", script])
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_sets_options_and_keeps_other_lines(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "RustDesk2.toml"
            f.write_text("rendezvous_server = 'x'\n\n[options]\nkeep-me = 'yes'\ndirect-server = 'N'\n\n[other]\na = 1\n", encoding="utf-8")
            out = self.run_cfg(f"$o = [ordered]@{{ 'direct-server' = 'Y'; 'whitelist' = '100.64.0.0/10' }}\n"
                               f"$m = @(Write-RustDeskSettings '{f}' $o); 'misses=' + ($m -join ',')")
            self.assertIn("misses=", out)
            self.assertEqual(out.strip().split("misses=")[-1], "")
            text = f.read_text(encoding="utf-8")
            self.assertIn("direct-server = 'Y'", text)
            self.assertIn("whitelist = '100.64.0.0/10'", text)
            self.assertIn("keep-me = 'yes'", text)
            self.assertIn("[other]\na = 1", text)
            self.assertIn("rendezvous_server = 'x'", text)

    def test_creates_file_and_options_table(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "sub" / "RustDesk2.toml"
            self.run_cfg(f"[void](Write-RustDeskSettings '{f}' ([ordered]@{{ 'approve-mode' = 'password' }}))")
            self.assertEqual(f.read_text(encoding="utf-8"), "[options]\napprove-mode = 'password'\n")

    def test_refuses_quotes_and_odd_keys(self):
        r = ps(["-Command", f". '{CFG}'; Set-RustDeskTomlOptions '' ([ordered]@{{ 'a' = \"x'y\" }})"])
        self.assertNotEqual(r.returncode, 0)
        r = ps(["-Command", f". '{CFG}'; Set-RustDeskTomlOptions '' ([ordered]@{{ 'a b' = 'x' }})"])
        self.assertNotEqual(r.returncode, 0)

    def test_misses_reports_changed_values(self):
        out = self.run_cfg("$t = \"[options]`nwhitelist = '0.0.0.0/0'`n\"\n"
                           "(Get-RustDeskOptionMisses $t ([ordered]@{ 'whitelist' = '100.64.0.0/10'; 'relay-server' = '127.0.0.1' })) -join ','")
        self.assertEqual(out.strip(), "whitelist,relay-server")


@unittest.skipUnless(os.name == "nt" and SHELL, "Windows with PowerShell only")
class Plan(unittest.TestCase):
    def test_plan_lists_every_step_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            r = ps(["-File", str(RA), "-StateDir", d])
            self.assertEqual(r.returncode, 0, r.stderr)
            for s in STEPS:
                self.assertIn(s, r.stdout)
            self.assertIn("Nothing changes", r.stdout)
            self.assertEqual(os.listdir(d), [])

    def test_only_and_skip(self):
        with tempfile.TemporaryDirectory() as d:
            r = ps(["-File", str(RA), "-StateDir", d, "-Only", "firewall,inbox"])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("firewall", r.stdout)
            self.assertNotIn("rustdesk-install", r.stdout)
            r = ps(["-File", str(RA), "-StateDir", d, "-Skip", "pair"])
            self.assertNotIn(" pair ", r.stdout)

    def test_unknown_step_is_refused(self):
        r = ps(["-File", str(RA), "-Only", "everything"])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown step", r.stdout + r.stderr)

    def test_an_agent_may_not_apply_or_undo(self):
        for switch in ("-Apply", "-Undo"):
            r = ps(["-File", str(RA), switch, "-Only", "phone-app"], env=clean_env(CLAUDECODE="1"))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("a person runs it", r.stdout + r.stderr)

    def test_status_json(self):
        with tempfile.TemporaryDirectory() as d:
            r = ps(["-File", str(RA), "-Status", "-Json", "-StateDir", d, "-Only", "tailscale-policy,phone-app"])
            self.assertEqual(r.returncode, 0, r.stderr)
            rows = json.loads(r.stdout)
            self.assertEqual([x["step"] for x in rows], ["tailscale-policy", "phone-app"])
            self.assertFalse(any(x["done"] for x in rows))

    def test_policy_and_phone_app_steps_round_trip(self):
        # The two steps that only write in the state folder: safe to apply here, then undo.
        with tempfile.TemporaryDirectory() as d:
            r = ps(["-File", str(RA), "-Apply", "-NonInteractive", "-StateDir", d, "-Only", "tailscale-policy,phone-app"])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            policy = Path(d) / "tailscale-policy.hujson"
            self.assertEqual(check_policy(policy), [])
            self.assertIn("releases/latest", r.stdout)
            r = ps(["-File", str(RA), "-Undo", "-StateDir", d, "-Only", "tailscale-policy,phone-app"])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertFalse(policy.exists())


@unittest.skipUnless(os.name == "nt" and SHELL, "Windows with PowerShell only")
class TravelPlan(unittest.TestCase):
    def test_plan_changes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            r = ps(["-File", str(TL), "plan", "-StateDir", d])
            self.assertEqual(r.returncode, 0, r.stderr)
            for word in ("-KeepAwake", "-ScreenOffLock", "-PauseUpdates"):
                self.assertIn(word, r.stdout)
            self.assertEqual(os.listdir(d), [])

    def test_on_needs_a_toggle_when_not_interactive(self):
        with tempfile.TemporaryDirectory() as d:
            r = ps(["-File", str(TL), "on", "-NonInteractive", "-StateDir", d])
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("name at least one toggle", r.stdout + r.stderr)

    def test_unknown_app_is_refused(self):
        r = ps(["-File", str(TL), "on", "-Apps", "everything", "-NonInteractive"])
        self.assertNotEqual(r.returncode, 0)

    def test_an_agent_may_not_turn_it_on(self):
        r = ps(["-File", str(TL), "on", "-KeepAwake", "-NonInteractive"], env=clean_env(CLAUDECODE="1"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("a person turns it on or off", r.stdout + r.stderr)

    def test_off_with_nothing_on(self):
        with tempfile.TemporaryDirectory() as d:
            r = ps(["-File", str(TL), "off", "-StateDir", d])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("was not on", r.stdout)


class PolicyChecker(unittest.TestCase):
    def test_hujson(self):
        self.assertEqual(json.loads(strip_hujson('{"a": "x//y", // c\n "b": [1, 2,], /* d */}')), {"a": "x//y", "b": [1, 2]})

    def test_rejects_wide_grant(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "p.hujson"
            p.write_text(json.dumps({"hosts": {"switchboard-computer": "100.64.0.1", "switchboard-phone-1": "100.64.0.2"},
                                     "grants": [{"src": ["*"], "dst": ["*"], "ip": ["*"]}],
                                     "tests": [{"src": "switchboard-phone-1", "accept": ["x:1"], "deny": ["x:2"]}]}), encoding="utf-8")
            self.assertTrue(check_policy(p))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--check-policy":
        found = check_policy(Path(sys.argv[2]))
        print("policy ok" if not found else "\n".join(found))
        sys.exit(1 if found else 0)
    unittest.main()

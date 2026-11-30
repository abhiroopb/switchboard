#!/usr/bin/env python3
"""restart-cos.sh and the CoS restart line.

Pushes stopped arriving. After a sign-in, wmux restored CoS with
a bare `claude --resume <id>`, which keeps Remote Control but drops
CLAUDE_CODE_DISABLE_NOTIFICATION_PRESENCE_CHECK=1, and the sign-in task kept that CoS. Every
push since came back "this terminal is active".

Covers cmux-helpers.sh cos_restart_command (PowerShell and POSIX forms), restart-cos.sh against
a stub multiplexer that plays a Claude composer and a shell prompt, and launch-cos.sh
--at-logon handing a kept, bare CoS to restart-cos.sh. Wrong impls this catches: a restart
line without the override or without --remote-control; a `cd` or `exec` that moves or closes
the pane; a restart while CoS is busy or holds a draft; a restart of a CoS that already runs
a switchboard launch line; a run that claims success with no new Remote Control record.
SWITCHBOARD_TEST_SANDBOX=1 and a stub CMUX_BIN: no live tab is ever reached.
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
ROOT = HERE.parents[1]
HELPERS = ROOT / "system" / "cmux-helpers.sh"
RESTART = ROOT / "system" / "scripts" / "restart-cos.sh"
LAUNCH = ROOT / "system" / "scripts" / "launch-cos.sh"
BASH = shutil.which("bash") or "bash"
SESSION = "12345678-aaaa-4bbb-8ccc-1234567890ab"  # invented
OVERRIDE = "CLAUDE_CODE_DISABLE_NOTIFICATION_PRESENCE_CHECK"

# A multiplexer stand-in with one CoS pane. In "claude" mode it draws a Claude composer: `send`
# types into the draft, a lone \r submits it, and a submitted /exit drops to the shell. In
# "shell" mode `send` types at the prompt and `send-key enter` runs it; a `claude --resume`
# line brings Claude back and appends a Remote Control record to the transcript.
STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
path = os.environ["STUB_STATE"]
state = json.load(open(path, encoding="utf-8"))
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
def flag(name):
    return args[args.index(name) + 1] if name in args else None
def save():
    json.dump(state, open(path, "w", encoding="utf-8"))
RULE = "─" * 40
def screen():
    if state["mode"] == "claude":
        busy = ["✻ Working… (esc to interrupt)"] if state.get("busy") else []
        return "\n".join(["Ready."] + busy + [RULE, "❯ " + state.get("draft", ""), RULE,
                                              "  ⏵⏵ bypass permissions on (shift+tab to cycle)"])
    if state.get("blank_shell"):
        return ""   # wmux after Claude quits: the bare PowerShell prompt reads as no text
    prompt = "PS C:\\Users\\owner\\Dev> " if state.get("shell") == "pwsh" else "owner@laptop MINGW64 ~/Dev\n$ "
    return "Resume this session with:\nclaude --resume x\n" + prompt + state.get("typed", "")
cmd = args[0] if args else ""
if cmd == "ping":
    print("pong")
elif cmd == "rpc":
    print(json.dumps({"workspaces": state["tabs"]}))
elif cmd == "list-workspaces":
    print("\n".join(t["ref"] + " " + t["title"] for t in state["tabs"]))
elif cmd == "tree":
    print("surface:1")
elif cmd == "read-screen":
    print(screen())
elif cmd == "send":
    text = args[-1]
    if state["mode"] == "claude":
        if text in ("\\r", "\r"):
            if state.get("cr_lost"):
                pass   # the Enter never landed: the draft stays
            else:
                if state.get("draft") == "/exit" and state.get("exits", True):
                    state["mode"] = "shell"
                state["draft"] = ""
        else:
            state["draft"] = state.get("draft", "") + text
    else:
        state["typed"] = state.get("typed", "") + text
    save()
elif cmd == "send-key":
    if state["mode"] == "claude" and "backspace" in args:
        state["draft"] = state.get("draft", "")[:-1]
    elif state["mode"] == "shell" and "--resume" in state.get("typed", ""):
        typed = state["typed"]
        state.setdefault("runs", []).append(typed)
        if state.get("line_fails") and "--remote-control" in typed:
            state["typed"] = ""
            save()
            sys.exit(0)
        state["launched"] = typed
        state["typed"] = ""
        state["mode"] = "claude"
        if state.get("remote_control", True):
            with open(os.environ["STUB_TRANSCRIPT"], "a", encoding="utf-8") as t:
                t.write(json.dumps({"type": "bridge-session", "sessionId": "x"}) + "\n")
    save()
else:
    sys.exit(2)
'''


def helper(expr: str, **env: str) -> str:
    base = {k: v for k, v in os.environ.items() if not k.startswith(("SWITCHBOARD_COS", "SWITCHBOARD_PHONE", "CMUX", "WMUX"))}
    base.update({"COS_REMOTE_CONTROL_DEFAULT": "on", "COS_PHONE_PUSH_DEFAULT": "on"})   # a shared copy ships them off
    base.update({"SWITCHBOARD_TEST_SANDBOX": "1", "SWITCHBOARD_AGENT": "claude", "REPO_ROOT": str(ROOT).replace("\\", "/"),
                 "SWITCHBOARD_LOCAL_DIR": str(ROOT / "no-such-local"), "SWITCHBOARD_MACHINE": "TESTBOX"})
    base.update(env)
    proc = subprocess.run([BASH, "-c", f'source "{HELPERS.as_posix()}" >/dev/null 2>&1; {expr}'],
                          capture_output=True, text=True, encoding="utf-8", env=base, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


class RestartLine(unittest.TestCase):
    def test_posix_line_resumes_with_the_override_and_remote_control(self) -> None:
        line = helper(f"cos_restart_command posix {SESSION} ultra")
        self.assertTrue(line.startswith(f"SWITCHBOARD_COS_REMOTE_CONTROL_LAUNCH=1 {OVERRIDE}=1 claude --resume {SESSION} "), line)
        self.assertTrue(line.endswith("--remote-control CoS"), line)
        self.assertIn("--dangerously-skip-permissions --model opus --effort high --settings ", line)
        self.assertNotIn("cd ", line)     # the pane's shell already sits in the session's directory
        self.assertNotIn("exec ", line)   # the pane keeps its shell

    def test_pwsh_line_sets_env_the_powershell_way(self) -> None:
        line = helper(f"cos_restart_command pwsh {SESSION} ultra")
        self.assertTrue(line.startswith(f"$env:SWITCHBOARD_COS_REMOTE_CONTROL_LAUNCH='1'; $env:{OVERRIDE}='1'; claude --resume '{SESSION}' "), line)
        self.assertIn("--settings '", line)
        self.assertNotIn("--settings '/", line)   # a Windows path, never Git Bash's /c/...
        self.assertTrue(line.endswith("--remote-control 'CoS'"), line)

    def test_switches_drop_what_they_own(self) -> None:
        no_push = helper(f"cos_restart_command posix {SESSION} ultra", SWITCHBOARD_PHONE_PUSH="off")
        self.assertNotIn(OVERRIDE, no_push)
        self.assertIn("--remote-control CoS", no_push)
        no_rc = helper(f"cos_restart_command posix {SESSION} ultra", SWITCHBOARD_COS_REMOTE_CONTROL="off")
        self.assertNotIn(OVERRIDE, no_rc)
        self.assertNotIn("--remote-control", no_rc)
        self.assertIn(f"claude --resume {SESSION}", no_rc)

    def test_pwsh_quotes_a_name_with_spaces_and_quotes(self) -> None:
        line = helper(f"cos_restart_command pwsh {SESSION} ultra", COS_REMOTE_CONTROL_NAME="{{OWNER_FIRST}}'s CoS")
        self.assertTrue(line.endswith("--remote-control '{{OWNER_FIRST}}''s CoS'"), line)

    def test_no_session_no_line(self) -> None:
        self.assertEqual(helper("cos_restart_command posix '' ultra || echo none").strip(), "none")


class Restart(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="restart-cos-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stub = self.tmp / "cmux"
        self.stub.write_text(STUB, encoding="utf-8", newline="\n")
        self.stub.chmod(0o755)
        self.state = self.tmp / "state.json"
        self.log = self.tmp / "calls.log"
        self.transcript = self.tmp / f"{SESSION}.jsonl"
        self.transcript.write_text(json.dumps({"type": "bridge-session", "sessionId": "old"}) + "\n", encoding="utf-8")
        self.registration = self.tmp / "cos-surface.json"
        self.registration.write_text(json.dumps({"workspace_id": "ws-cos", "ref": "workspace:358",
                                                 "session_id": SESSION}), encoding="utf-8")
        self.local = self.tmp / "local"
        (self.local / "machines").mkdir(parents=True)
        self.pane()

    def pane(self, **extra) -> None:
        state = {"tabs": [{"ref": "workspace:358", "id": "ws-cos", "title": "\U0001f9ed CoS", "description": ""}],
                 "mode": "claude", "draft": "", "shell": "pwsh"}
        state.update(extra)
        self.state.write_text(json.dumps(state), encoding="utf-8")

    def final(self) -> dict:
        return json.loads(self.state.read_text(encoding="utf-8"))

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x.strip()]

    def records(self) -> list[dict]:
        path = self.tmp / "pp" / "restart-cos.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def env(self, **extra: str) -> dict:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("SWITCHBOARD_COS", "SWITCHBOARD_PHONE", "CMUX", "WMUX", "CLAUDE_", "RESTART_COS"))}
        env.update({"COS_REMOTE_CONTROL_DEFAULT": "on", "COS_PHONE_PUSH_DEFAULT": "on"})   # a shared copy ships them off
        env.update({"SWITCHBOARD_TEST_SANDBOX": "1", "SWITCHBOARD_AGENT": "claude", "CMUX_BIN": str(self.stub).replace("\\", "/"),
                    "STUB_STATE": str(self.state), "STUB_LOG": str(self.log), "STUB_TRANSCRIPT": str(self.transcript),
                    "COS_SURFACE_FILE": str(self.registration), "CC_CMUX_SESSION_JSON": str(self.tmp / "no-store.json"),
                    "SWITCHBOARD_PYTHON": sys.executable.replace("\\", "/"), "SWITCHBOARD_STATE_DIR": str(self.tmp / "st"),
                    "PYTHONIOENCODING": "utf-8", "SWITCHBOARD_LOCAL_DIR": str(self.local), "SWITCHBOARD_MACHINE": "TESTBOX",
                    "SWITCHBOARD_PHONE_PUSH_STATE_DIR": str(self.tmp / "pp"), "RESTART_COS_LOCK_DIR": str(self.tmp / "lock"),
                    "RESTART_COS_TRANSCRIPT": str(self.transcript), "RESTART_COS_SETTLE_SECONDS": "0",
                    "RESTART_COS_POLL_SECONDS": "0", "RESTART_COS_STEP_SECONDS": "0",
                    "RESTART_COS_EXIT_WAIT_SECONDS": "6", "RESTART_COS_BOOT_WAIT_SECONDS": "6",
                    "RESTART_COS_RC_WAIT_SECONDS": "6", "CIG_SEND_LOG": str(self.tmp / "sends.log"),
                    "CIG_CLAUDE_SETTLE": "0", "RESTART_COS_PARENT_SHELL": ""})
        env.update(extra)
        return env

    def run_restart(self, *args: str, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([BASH, RESTART.as_posix(), *args], capture_output=True, text=True, encoding="utf-8",
                              env=self.env(**extra), cwd=str(ROOT), timeout=180)

    def test_idle_cos_restarts_onto_the_same_session_in_powershell(self) -> None:
        proc = self.run_restart()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        launched = self.final()["launched"]
        self.assertTrue(launched.startswith(f"$env:SWITCHBOARD_COS_REMOTE_CONTROL_LAUNCH='1'; $env:{OVERRIDE}='1'; "), launched)
        self.assertIn(f"--resume '{SESSION}'", launched)
        self.assertTrue(launched.endswith("--remote-control 'CoS'"), launched)
        self.assertEqual(self.final()["mode"], "claude")
        self.assertEqual(self.records()[-1]["outcome"], "restarted")
        self.assertEqual(self.records()[-1]["session"], SESSION)

    def test_a_bash_pane_gets_the_posix_line(self) -> None:
        self.pane(shell="posix")
        proc = self.run_restart()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(self.final()["launched"].startswith(f"SWITCHBOARD_COS_REMOTE_CONTROL_LAUNCH=1 {OVERRIDE}=1 claude --resume {SESSION}"))

    def test_a_blank_prompt_after_exit_uses_the_parent_shell(self) -> None:
        """Live: wmux read no text at the bare prompt, and the run stopped there."""
        self.pane(blank_shell=True)
        proc = self.run_restart(RESTART_COS_PARENT_SHELL="pwsh.exe", RESTART_COS_PROCESS_LINES="")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"$env:{OVERRIDE}='1'", self.final()["launched"])

    def test_a_blank_screen_with_claude_still_running_waits(self) -> None:
        self.pane(blank_shell=True)
        proc = self.run_restart(RESTART_COS_PARENT_SHELL="pwsh.exe",
                                RESTART_COS_PROCESS_LINES=f"claude.exe --resume {SESSION}")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("no_exit", proc.stdout)
        self.assertNotIn("launched", self.final())

    def test_a_cmd_pane_is_never_exited(self) -> None:
        proc = self.run_restart(RESTART_COS_PARENT_SHELL="cmd.exe")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("unsupported_shell", proc.stdout)
        self.assertEqual(self.final()["mode"], "claude")   # /exit never sent
        self.assertFalse([c for c in self.calls() if c and c[0] in ("send", "send-key")])

    def test_a_launch_line_that_never_boots_falls_back_to_a_bare_resume(self) -> None:
        self.pane(line_fails=True)
        proc = self.run_restart()
        self.assertEqual(proc.returncode, 8, proc.stdout)
        self.assertIn("recovered_bare", proc.stdout)
        self.assertEqual(self.final()["launched"], f"claude --resume {SESSION}")
        self.assertEqual(self.final()["mode"], "claude")   # CoS is never left down

    def test_an_exit_left_in_the_composer_is_taken_back(self) -> None:
        self.pane(cr_lost=True)
        proc = self.run_restart(RESTART_COS_PROCESS_LINES=f"claude.exe --resume {SESSION} --remote-control CoS")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("no_exit", proc.stdout)
        keys = [c for c in self.calls() if c and c[0] == "send-key"]
        self.assertEqual(len([c for c in keys if "backspace" in c]), 5, keys)
        self.assertEqual(self.final()["draft"], "")   # the composer is clear again

    def test_a_live_holder_keeps_its_lock_and_a_dead_one_loses_it(self) -> None:
        lock = self.tmp / "lock"
        lock.mkdir()
        holder = subprocess.Popen([BASH, "-c", "echo $$; exec sleep 60"], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.kill)
        pid = holder.stdout.readline().strip()   # the holder's pid as bash's kill -0 sees it
        (lock / "owner").write_text(f"{pid} 99999999999\n", encoding="utf-8")
        held = self.run_restart("--when-idle", "600")
        self.assertEqual(held.returncode, 6, held.stdout)   # a shorter run never steals a live holder's lock
        self.assertTrue((lock / "owner").exists())
        self.assertNotIn("launched", self.final())
        (lock / "owner").write_text("999999 99999999999\n", encoding="utf-8")   # a holder that is gone
        taken = self.run_restart()
        self.assertEqual(taken.returncode, 0, taken.stdout + taken.stderr)
        self.assertFalse(lock.exists())   # released by the run that held it

    def test_busy_cos_is_never_touched(self) -> None:
        self.pane(busy=True)
        proc = self.run_restart()
        self.assertEqual(proc.returncode, 3, proc.stdout)
        self.assertFalse([c for c in self.calls() if c and c[0] in ("send", "send-key")], self.calls())
        self.assertEqual(self.records()[-1]["outcome"], "never_idle")

    def test_a_draft_is_never_touched(self) -> None:
        self.pane(draft="half a thought")
        self.assertEqual(self.run_restart().returncode, 3)
        self.assertEqual(self.final()["draft"], "half a thought")
        self.assertNotIn("launched", self.final())

    def test_a_changed_session_is_left_alone(self) -> None:
        proc = self.run_restart("--expect-session", "99999999-aaaa-4bbb-8ccc-1234567890ab")
        self.assertEqual(proc.returncode, 5, proc.stdout)
        self.assertFalse([c for c in self.calls() if c and c[0] in ("send", "send-key")], self.calls())

    def test_if_bare_leaves_a_switchboard_launch_alone(self) -> None:
        proc = self.run_restart("--if-bare", RESTART_COS_PROCESS_LINES=f"claude.exe --resume {SESSION} --remote-control CoS")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("already_launched", proc.stdout)
        self.assertNotIn("launched", self.final())

    def test_if_bare_restarts_a_wmux_restore(self) -> None:
        proc = self.run_restart("--if-bare", RESTART_COS_PROCESS_LINES=f'"C:\\claude.exe" --resume {SESSION}\nclaude.exe --chrome-native-host')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("runs a bare command line", proc.stdout)
        self.assertIn("launched", self.final())

    def test_if_bare_with_remote_control_off_changes_nothing(self) -> None:
        proc = self.run_restart("--if-bare", SWITCHBOARD_COS_REMOTE_CONTROL="off",
                                RESTART_COS_PROCESS_LINES=f'"C:\\claude.exe" --resume {SESSION}')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("remote_control_off", proc.stdout)
        self.assertNotIn("launched", self.final())

    def test_if_bare_with_no_process_changes_nothing(self) -> None:
        proc = self.run_restart("--if-bare", RESTART_COS_PROCESS_LINES="claude.exe --chrome-native-host")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("unknown", proc.stdout)
        self.assertNotIn("launched", self.final())

    def test_no_remote_control_record_is_not_success(self) -> None:
        self.pane(remote_control=False)
        proc = self.run_restart()
        self.assertEqual(proc.returncode, 7, proc.stdout)
        self.assertIn("type /rc", proc.stdout)

    def test_an_exit_that_never_lands_says_so(self) -> None:
        self.pane(exits=False)
        proc = self.run_restart()
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("no_exit", proc.stdout)   # Claude still shows its footer: never a second CoS
        self.assertNotIn("launched", self.final())

    def test_kill_switch_and_lock(self) -> None:
        (self.local / "machines" / "TESTBOX.env").write_text("SWITCHBOARD_COS_RESTART=off\n", encoding="utf-8")
        proc = self.run_restart()
        self.assertIn("skipped: SWITCHBOARD_COS_RESTART=off", proc.stdout)
        self.assertEqual(self.calls(), [])
        (self.local / "machines" / "TESTBOX.env").write_text("", encoding="utf-8")
        (self.tmp / "lock").mkdir()
        locked = self.run_restart()
        self.assertEqual(locked.returncode, 6, locked.stdout)
        self.assertNotIn("launched", self.final())

    def test_dry_run_touches_nothing(self) -> None:
        proc = self.run_restart("--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"pwsh:  $env:SWITCHBOARD_COS_REMOTE_CONTROL_LAUNCH='1'; $env:{OVERRIDE}='1'; claude --resume '{SESSION}'", proc.stdout)
        self.assertFalse([c for c in self.calls() if c and c[0] in ("send", "send-key")])
        self.assertEqual(self.records(), [])

    def test_sign_in_task_hands_a_kept_bare_cos_to_the_restart(self) -> None:
        env = self.env(COS_RESTORE_WAIT_SECONDS="0", COS_MUX_WAIT_SECONDS="0", COS_HEAL_WAIT_SECONDS="0",
                       LAUNCH_COS_LOCK_DIR=str(self.tmp / "launch-lock"),
                       RESTART_COS_PROCESS_LINES=f"claude.exe --resume {SESSION}")
        proc = subprocess.run([BASH, LAUNCH.as_posix(), "--at-logon"], capture_output=True, text=True,
                              encoding="utf-8", env=env, cwd=str(ROOT), timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("kept: CoS is already live in workspace:358", proc.stdout)
        self.assertIn("restarted", proc.stdout)
        self.assertIn(OVERRIDE, self.final()["launched"])
        self.assertFalse([c for c in self.calls() if c and c[0] == "new-workspace"])   # never a second CoS

    def test_sign_in_task_keeps_a_switchboard_launch_untouched(self) -> None:
        env = self.env(COS_RESTORE_WAIT_SECONDS="0", COS_MUX_WAIT_SECONDS="0", COS_HEAL_WAIT_SECONDS="0",
                       LAUNCH_COS_LOCK_DIR=str(self.tmp / "launch-lock"),
                       RESTART_COS_PROCESS_LINES=f"claude.exe --resume {SESSION} --remote-control CoS")
        proc = subprocess.run([BASH, LAUNCH.as_posix(), "--at-logon"], capture_output=True, text=True,
                              encoding="utf-8", env=env, cwd=str(ROOT), timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("already_launched", proc.stdout)
        self.assertNotIn("launched", self.final())


if __name__ == "__main__":
    unittest.main()

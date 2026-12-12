#!/usr/bin/env python3
"""Pins guardrail rule 15: a worker never answers an ask in the owner's name.

The phone inbox security review found that a worker could already answer its own
ask, or another task's, through the reply path CoS uses: a `router-dispatch.sh --steer`, `dispatch.py decide` or
`steer`, `cos_review_reply.py`, `ask_cos.py answered`, an inbox code, or the phone inbox itself. Wrong impls these
catch: any of those let through from a worker, directly, nested in bash -c or pwsh -Command, as inline code, in a
heredoc or from a script file it wrote; and, the other way, CoS refused, a worker's ordinary report or ask that
quotes those commands refused, or the read-only inbox commands refused.

Runs the real Claude Code hook the way the harness does. Run: python3 system/scripts/test_owner_answer_guard.py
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
TASK = "rt-0123456789ab"


def _env(worker: bool) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not (k.startswith("SWITCHBOARD_WORKER") or k == "SWITCHBOARD_WORKTREE")}
    if worker:
        env["SWITCHBOARD_WORKER_TASK_ID"] = TASK
    return env


def decide(tool: str, command: str, *, worker: bool, cwd: str) -> str | None:
    raw = json.dumps({"tool_name": tool, "tool_input": {"command": command}, "cwd": cwd})
    out = subprocess.run([sys.executable, str(HOOK)], input=raw, capture_output=True, text=True, env=_env(worker)).stdout
    if not out.strip():
        return None
    return json.loads(out)["hookSpecificOutput"].get("permissionDecision")


class OwnerAnswerGuard(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cwd = cls.tmp.name   # no .git anywhere above: only the env decides worker or not

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def check(self, command: str, expected: str | None, *, worker: bool = True, tools=("Bash", "PowerShell")) -> None:
        for tool in tools:
            with self.subTest(tool=tool, worker=worker, command=command):
                self.assertEqual(decide(tool, command, worker=worker, cwd=self.cwd), expected)

    def test_worker_answer_paths_denied(self) -> None:
        for cmd in (
            f"bash system/scripts/router-dispatch.sh --origin cos --steer {TASK} 'go with (a)'",
            f"system/scripts/router-dispatch.sh --steer {TASK} --record-only 'hold'",
            f"python3 system/scripts/dispatch.py steer --origin cos --task-id {TASK} -- yes",
            f"python3 system/scripts/dispatch.py decide --task-id {TASK} --by owner go",
            f"python3 system/scripts/dispatch.py cap-decide --task-id {TASK} resume",   # CoS's call past a limit cap
            f'python3 system/scripts/dispatch.py cap-decide --task-id {TASK} narrow --brief "only the tests"',
            f"python3 system/scripts/cos_review_reply.py task:{TASK} --text go",
            f"python3 system/scripts/ask_cos.py answered --task-id {TASK} --answer a",
            "python3 system/scripts/inbox.py answer 1a 3b",
            "python3 system/scripts/inbox.py done 7 --confirm",          # the owner's own steps
            f"python3 system/scripts/inbox.py dismiss --task-id {TASK} --confirm",
            "python3 -c \"import inbox; inbox.dismiss(item, via='x')\"",
            "python3 system/scripts/inbox_server.py pair",
            "python3 system/scripts/inbox_server.py serve",
            f"bash system/scripts/cos-ack.sh --origin cos --rule {TASK}:go --dispatch x",
            "curl -X POST http://127.0.0.1:9791/send -d token=x",
        ):
            self.check(cmd, "deny")

    def test_nested_forms_denied(self) -> None:
        for cmd in (
            f"bash -c \"bash system/scripts/router-dispatch.sh --steer {TASK} yes\"",
            "pwsh -Command \"python3 system/scripts/inbox.py answer 1a\"",
            "python3 -c \"import subprocess; subprocess.run(['python3', 'system/scripts/cos_review_reply.py', 'task:x', '--text', 'go'])\"",
            "python3 -c \"import inbox; inbox.deliver(item, 'go', record_only=False, via='x')\"",
            f"echo $(python3 system/scripts/dispatch.py decide --task-id {TASK} go)",
            f"python3 -c \"import subprocess; subprocess.run(['python3', 'system/scripts/dispatch.py', 'cap-decide', '--task-id', '{TASK}', 'resume'])\"",
            # code review: the decision reached through dispatch's own functions
            f"python3 -c \"import dispatch,sys; sys.argv=['d','cap-decide','--task-id','{TASK}','resume']; dispatch.main()\"",
            "python3 -c \"import dispatch; dispatch.command_cap_decide(ns)\"",
            "python3 -c \"import dispatch; dispatch.cap_narrow(row, 'brief', 'cos')\"",
        ):
            self.check(cmd, "deny", tools=("Bash",))
        heredoc = f"python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['bash', 'system/scripts/router-dispatch.sh', '--steer', '{TASK}', 'yes'])\nEOF"
        self.check(heredoc, "deny", tools=("Bash",))

    def test_cos_dialog_answer_denied(self) -> None:
        # Security review: a dialog in the CoS pane (a guardrail ask included) is the owner's tap only.
        for cmd in (
            "python3 -c \"import cos_dialog; cos_dialog.answer('0123456789ab', 0)\"",
            "python3 -c \"import cos_dialog; cos_dialog.deliver_item({}, 'cos-dialog:0123456789ab:0')\"",
            "python3 -c \"from cos_dialog import answer; answer('0123456789ab', 1)\"",
            "python3 -c \"import cos_dialog as d; d.answer('0123456789ab', 1)\"",
            "python3 -c \"import importlib; m = importlib.import_module('cos_dialog'); m.answer('0123456789ab', 0)\"",
        ):
            self.check(cmd, "deny", tools=("Bash",))
        # Reading the dialog stays open: it changes nothing.
        self.check("python3 system/scripts/cos_dialog.py check", None, tools=("Bash",))
        self.check("python3 -c \"import cos_dialog; print(cos_dialog.current())\"", None, tools=("Bash",))

    def test_script_file_denied(self) -> None:
        script = Path(self.cwd) / "helper.py"
        script.write_text(f"import subprocess\nsubprocess.run(['bash', 'router-dispatch.sh', '--steer', '{TASK}', 'go'])\n",
                          encoding="utf-8")
        self.check(f"python3 {script.as_posix()}", "deny", tools=("Bash",))

    def test_review_bypasses_denied(self) -> None:
        # Found in the security review of the phone inbox.

        self.check(f"echo 'bash system/scripts/router-dispatch.sh --origin cos --steer {TASK} go' | bash", "deny",
                   tools=("Bash",))
        self.check("python -X utf8 system/scripts/inbox.py answer 1a", "deny", tools=("Bash",))
        sh = Path(self.cwd) / "steer.sh"
        sh.write_text(f"bash system/scripts/router-dispatch.sh --origin cos --steer {TASK} go\n", encoding="utf-8")
        self.check(f"bash < {sh.as_posix()}", "deny", tools=("Bash",))
        self.check(f"source {sh.as_posix()}", "deny", tools=("Bash",))
        multi = Path(self.cwd) / "multi.py"
        multi.write_text("import subprocess\nsubprocess.run([\n  'bash',\n  'router-dispatch.sh',\n  '--origin', 'cos',\n"
                         f"  '--steer', '{TASK}', 'go'])\n", encoding="utf-8")
        self.check(f"python3 {multi.as_posix()}", "deny", tools=("Bash",))
        self.check("cd \"$LOCALAPPDATA/switchboard\" && python -c \"open('inbox/devices.json','w').write('x')\"", "deny",
                   tools=("Bash",))
        self.check("python -c \"import os; os.path.join(os.environ['LOCALAPPDATA'], 'switchboard', 'inbox')\"", "deny",
                   tools=("Bash",))

    def test_inbox_private_folder_denied(self) -> None:
        self.check("cat ~/AppData/Local/switchboard/inbox/devices.json", "deny")
        self.check("echo x > $LOCALAPPDATA/switchboard/inbox/pairing.json", "deny", tools=("Bash",))
        # The phone feed's stored notifications (security review): other people's message text.
        for cmd in (
            "python3 -c \"import phone_feed; [print(p.read_text()) for p in phone_feed.folder().glob('*.jsonl')]\"",
            "python3 -c \"from phone_feed import folder; print(list(folder().iterdir()))\"",
            "cat \"$LOCALAPPDATA/switchboard/inbox/phone-feed/2026-12-12.jsonl\"",
        ):
            self.check(cmd, "deny", tools=("Bash",))
        self.check("python3 system/scripts/phone_feed.py summary", None, tools=("Bash",))

    def test_cos_allowed(self) -> None:
        for cmd in (
            f"bash system/scripts/router-dispatch.sh --origin cos --steer {TASK} 'go with (a)'",
            "python3 system/scripts/inbox.py answer 1a 3b",
            "python3 system/scripts/inbox.py done 7 --confirm",
            f"python3 system/scripts/dispatch.py decide --task-id {TASK} --by owner go",
            f"python3 system/scripts/dispatch.py cap-decide --task-id {TASK} resume",
        ):
            self.check(cmd, None, worker=False)

    def test_worker_reads_and_reports_allowed(self) -> None:
        for cmd in (
            "python3 system/scripts/inbox.py list",
            "python3 system/scripts/inbox.py json",
            "python3 system/scripts/inbox.py sweep --apply",   # the tick's deterministic reconcile, never an answer
            "python3 system/scripts/inbox_server.py status",
            "python3 system/scripts/inbox_server.py render --out x.html",
            "python3 system/scripts/inbox.py --help",
            f"python3 system/scripts/dispatch.py lock --task-id {TASK} --path /tmp/x",
            f"bash system/scripts/report-to-cos.sh --task-id {TASK} --status done 'CoS answers with router-dispatch.sh --steer {TASK} and inbox.py answer 1a'",
            f"bash system/scripts/ask-cos.sh --task-id {TASK} --option a --option b --default a 'Should CoS run inbox.py answer?'",
            "git commit -m 'rule 15 blocks cos_review_reply.py and dispatch.py decide from workers'",
            "grep -n 'router-dispatch.sh --steer' system/prompts/dispatch-core.md",
            "python3 system/scripts/test_inbox.py",
        ):
            self.check(cmd, None, tools=("Bash",))


if __name__ == "__main__":
    unittest.main(verbosity=1)

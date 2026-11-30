#!/usr/bin/env python3
"""cos-ack.sh: trailing text after bookkeeping flags, and the drop ruling on a queued row.

`cos-ack.sh --origin cos --close <id> --reason "..." "Obsidian test passed"` sent the
trailing text to router-dispatch.sh as a new prompt and queued two junk tasks. With bookkeeping
flags, trailing text now dispatches only behind --dispatch, a router flag, or a "Workstream:"
line, and anything else is refused before a step runs. The same day `--rule <rt-id>:drop` left a
queued row queued; drop now cancels a queued row that never started (running-task-state.py
drop-queued) and leaves every other row alone.

The script runs against a temp REPO_ROOT whose system/scripts holds stubs that record their
arguments, plus a wrapper that runs the real running-task-state.py on a temp ledger, so no test
touches the real ledger, to-do list, or CoS Review feed.

Run: python3 -m pytest system/scripts/test_cos_ack.py -q
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
COS_ACK = SCRIPTS / "cos-ack.sh"
LEDGER_SCRIPT = SCRIPTS / "running-task-state.py"

RECORDER = textwrap.dedent("""\
    import json, os, sys
    with open(os.environ["COS_ACK_CALLS"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"script": %r, "args": sys.argv[1:]}) + "\\n")
    print(%r)
    """)


def queued_row(task_id: str, **extra) -> dict:
    return {"id": task_id, "status": "queued", "prompt": "Workstream: photos-backup fix it", "origin": "cos",
            "workstream": "photos-backup", "created_at": "2026-11-27T20:00:00Z", "attempt": 1,
            "attempt_id": f"{task_id}.a1.000000", **extra}


@unittest.skipUnless(shutil.which("bash"), "bash not on PATH")
class CosAckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        scripts = root / "system" / "scripts"
        scripts.mkdir(parents=True)
        self.calls = root / "calls.jsonl"
        self.calls.write_text("", encoding="utf-8")
        self.ledger = root / "running-tasks.json"
        self.ledger.write_text(json.dumps({"tasks": []}), encoding="utf-8")
        (scripts / "todo_cli.py").write_text(RECORDER % ("todo_cli", "closed"), encoding="utf-8")
        (scripts / "cos_review_actions.py").write_text(RECORDER % ("cos_review_actions", '{"ok": true}'),
                                                        encoding="utf-8")
        (scripts / "triage_ledger.py").write_text(RECORDER % ("triage_ledger", "ok"), encoding="utf-8")
        (scripts / "running-task-state.py").write_text(textwrap.dedent(f"""\
            import os, subprocess, sys
            env = {{**os.environ, "RUNNING_TASKS_FILE": {str(self.ledger)!r}}}
            env.pop("REPO_ROOT", None)
            sys.exit(subprocess.run([sys.executable, {str(LEDGER_SCRIPT)!r}, *sys.argv[1:]], env=env).returncode)
            """), encoding="utf-8")
        (scripts / "router-dispatch.sh").write_text(textwrap.dedent("""\
            #!/usr/bin/env bash
            "$PYTHON" - "$@" <<'PYEOF'
            import json, os, sys
            with open(os.environ["COS_ACK_CALLS"], "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"script": "router-dispatch", "args": sys.argv[1:]}) + "\\n")
            print(json.dumps({"status": "accepted", "message": "[rt-000000000001 photos-backup] accepted; worker starting"}))
            PYEOF
            """), encoding="utf-8", newline="\n")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_ack(self, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "SWITCHBOARD_TEST_SANDBOX": "1", "REPO_ROOT": str(self.root), "PYTHON": sys.executable,
               "TODO_CLI": str(self.root / "system" / "scripts" / "todo_cli.py"), "COS_ACK_CALLS": str(self.calls)}
        return subprocess.run(["bash", str(COS_ACK), *args], text=True, capture_output=True, env=env,
                              encoding="utf-8", timeout=60)

    def recorded(self) -> list[dict]:
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines() if line.strip()]

    def scripts_called(self) -> list[str]:
        return [c["script"] for c in self.recorded()]

    def rows(self) -> dict[str, dict]:
        return {t["id"]: t for t in json.loads(self.ledger.read_text(encoding="utf-8"))["tasks"]}

    # --- trailing text after bookkeeping ------------------------------------------------

    def test_incident_call_is_refused_and_runs_nothing(self) -> None:
        # Wrong impl (Before this change): the close ran, then "Obsidian test passed" was dispatched.
        result = self.run_ack("--origin", "cos", "--close", "94a7599a", "--reason", "verified", "Obsidian test passed")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.scripts_called(), [], "nothing may run when the call is refused")
        self.assertIn("--dispatch", result.stderr)
        self.assertIn("Obsidian test passed", result.stderr)
        self.assertTrue(result.stdout.strip().splitlines()[-1].startswith("ack: refused"), result.stdout)

    def test_rule_with_bare_text_is_refused(self) -> None:
        result = self.run_ack("--rule", "rt-000000000222:go", "ignore boots")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.scripts_called(), [])

    def test_dispatch_flag_dispatches_after_bookkeeping(self) -> None:
        result = self.run_ack("--origin", "cos", "--close", "94a7599a", "--dispatch", "Fix the photo backup")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.scripts_called(), ["todo_cli", "router-dispatch"])
        dispatch = self.recorded()[-1]["args"]
        self.assertEqual(dispatch, ["--origin", "cos", "Fix the photo backup"], "--dispatch is never forwarded")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "[rt-000000000001 photos-backup] accepted; worker starting")

    def test_workstream_line_or_router_flag_counts_as_explicit(self) -> None:
        result = self.run_ack("--close", "94a7599a", "Workstream: photos-backup\nFix the photo backup")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.scripts_called(), ["todo_cli", "router-dispatch"])
        self.calls.write_text("", encoding="utf-8")
        result = self.run_ack("--close", "94a7599a", "--steer", "rt-000000000223", "use option b")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.scripts_called(), ["todo_cli", "router-dispatch"])
        self.assertEqual(self.recorded()[-1]["args"][-3:], ["--steer", "rt-000000000223", "use option b"])

    def test_prompt_alone_still_dispatches(self) -> None:
        result = self.run_ack("--origin", "cos", "Fix the photo backup")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.scripts_called(), ["router-dispatch"])

    def test_bookkeeping_only_still_works(self) -> None:
        result = self.run_ack("--close", "94a7599a", "--reason", "done")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.scripts_called(), ["todo_cli"])
        self.assertEqual(result.stdout.strip().splitlines()[-1], "ack: bookkeeping done")

    # --- drop on a queued row -------------------------------------------------------------

    def test_drop_cancels_a_queued_row_that_never_started(self) -> None:
        # Wrong impl (Before this change): only the CoS Review ask was skipped; the row stayed queued.
        self.ledger.write_text(json.dumps({"tasks": [queued_row("rt-000000000224")]}), encoding="utf-8")
        result = self.run_ack("--rule", "rt-000000000224:drop:junk dispatch")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        row = self.rows()["rt-000000000224"]
        self.assertEqual(row["status"], "cancelled")
        self.assertTrue(row["report_delivered"], "the origin dropped it, so no report is owed")
        self.assertIn("junk dispatch", row["summary"])
        payload = json.loads(result.stdout[: result.stdout.rindex("}") + 1])
        kinds = [(r["kind"], r["ok"]) for r in payload["bookkeeping"]]
        self.assertEqual(kinds, [("rule", True), ("drop-queued", True)])

    def test_drop_leaves_started_and_active_rows_alone(self) -> None:
        rows = [queued_row("rt-aaaaaaaaaaaa", thread_id="T-1", started_at="2026-11-27T20:01:00Z"),
                {**queued_row("rt-bbbbbbbbbbbb"), "status": "active", "thread_id": "T-2"},
                {**queued_row("rt-000000000225"), "status": "routing", "launching_at": "2026-11-27T20:01:00Z"}]
        self.ledger.write_text(json.dumps({"tasks": rows}), encoding="utf-8")
        for task_id, status in (("rt-aaaaaaaaaaaa", "queued"), ("rt-bbbbbbbbbbbb", "active"),
                                ("rt-000000000225", "routing")):
            result = self.run_ack("--rule", f"{task_id}:drop")
            # The drop stopped nothing, so the ack says so instead of "bookkeeping done".
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertEqual(self.rows()[task_id]["status"], status, task_id)
            last = result.stdout.strip().splitlines()[-1]
            self.assertTrue(last.startswith("ack: FAILED 1 bookkeeping step(s): drop-queued " + task_id), last)
            self.assertIn("left unchanged", last)

    def test_drop_leaves_a_row_queued_to_resume_alone(self) -> None:
        # Code review: a usage-limit requeue clears the launch fields through
        # begin_attempt but keeps resume_*; cancelling it would orphan the old checkout and branch.
        row = queued_row("rt-000000000226", attempt=2, attempt_id="rt-000000000226.a2.111111",
                         resume_worktree="C:/wt/rt-000000000226", resume_branch="task/rt-000000000226",
                         resume_from_attempt="rt-000000000226.a1.000000")
        self.ledger.write_text(json.dumps({"tasks": [row]}), encoding="utf-8")
        result = self.run_ack("--rule", "rt-000000000226:drop")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.rows()["rt-000000000226"]["status"], "queued")
        self.assertIn("run before", result.stdout)

    def test_drop_on_a_pruned_row_is_not_a_failure(self) -> None:
        result = self.run_ack("--rule", "rt-000000000227:drop")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "ack: bookkeeping done")

    def test_flag_without_a_value_is_refused_not_a_hang(self) -> None:
        result = self.run_ack("--close")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.scripts_called(), [])

    def test_reason_alone_counts_as_bookkeeping(self) -> None:
        result = self.run_ack("--reason", "verified", "Obsidian test passed")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.scripts_called(), [])

    def test_other_verdicts_never_cancel(self) -> None:
        self.ledger.write_text(json.dumps({"tasks": [queued_row("rt-000000000228")]}), encoding="utf-8")
        for verdict in ("hold", "veto", "go"):
            result = self.run_ack("--rule", f"rt-000000000228:{verdict}")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.rows()["rt-000000000228"]["status"], "queued", verdict)
        self.assertNotIn("drop-queued", self.calls.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

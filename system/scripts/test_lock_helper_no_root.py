#!/usr/bin/env python3
"""Lock blocks find flock_compat with no switchboard root set.

On Windows each of these scripts runs a Python heredoc that imports flock_compat
(flock() over msvcrt) when fcntl is missing. The import looked only in
$SWITCHBOARD_SCRIPTS_DIR, $SWITCHBOARD_ROOT or ~/Development/switchboard, plus the current folder.
A fresh kit install elsewhere, with no root in its environment and run from
another folder, failed the import: the Amp gate never started Amp, archive left
stale sidebar state, the relauncher fell back to a bare shell, Router self-close
recorded no skip, the EOD launcher started no teardown, and the focus check
crashed in cleanup. report-to-cos.sh had the same bug in its report log
(test_report_delivery.ReportLogWithoutARoot).

Each test runs the real script from a temp folder with SWITCHBOARD_ROOT and
SWITCHBOARD_SCRIPTS_DIR unset and a temp home, and checks the lock block's effect.
Wrong impl: rely on the caller's environment, home folder or cwd to find the helper.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "system" / "scripts"
UUID = "0f0e0d0c-0b0a-4090-8070-605040302010"


def posix(path: Path) -> str:
    return str(path).replace("\\", "/")


class NoRootHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lock-no-root-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.cwd = self.tmp / "elsewhere"
        self.cwd.mkdir()
        env = {k: v for k, v in os.environ.items()
               if k not in ("SWITCHBOARD_ROOT", "SWITCHBOARD_SCRIPTS_DIR", "SWITCHBOARD_DIR", "REPO_ROOT", "CMUX_WORKSPACE_ID",
                            "CMUX_BIN", "CMUX", "TODO_FILE", "PYTHONPATH")}
        env.update({"HOME": str(self.home), "USERPROFILE": str(self.home), "SWITCHBOARD_TEST_SANDBOX": "1"})
        self.env = env

    def stub(self, name: str, body: str) -> Path:
        path = self.tmp / "bin" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(("#!/usr/bin/env bash\n" + textwrap.dedent(body)).encode("utf-8"))
        path.chmod(0o755)
        return path

    def fake_cmux(self) -> Path:
        return self.stub("cmux", f"""\
            case "$*" in
              *"--id-format both"*) echo "  workspace:7 {UUID}" ;;
              list-workspaces*) echo "* workspace:1 Probe home [selected]" ;;
              new-workspace*) echo "OK workspace:7" ;;
              *) exit 0 ;;
            esac
            """)

    def run_bash(self, script: Path, *args: str, env: dict | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", posix(script), *args], env=env or self.env, cwd=str(self.cwd),
                              capture_output=True, text=True, timeout=timeout)


class AmpWrapperGate(NoRootHarness):
    def test_the_start_gate_runs_and_starts_amp_with_no_root(self) -> None:
        amp = self.home / ".amp" / "bin" / "amp"
        amp.parent.mkdir(parents=True)
        amp.write_bytes(b'#!/usr/bin/env bash\necho "amp-started $*"\n')
        amp.chmod(0o755)
        env = dict(self.env, CMUX_WORKSPACE_ID="ws-test", SWITCHBOARD_AMP_START_INTERVAL_SECONDS="0.01")
        out = self.run_bash(ROOT / "system" / "amp-wrapper.sh", "threads", "new", env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("amp-started threads new", out.stdout)
        self.assertTrue((self.home / ".cache" / "switchboard" / "amp-start-gate").is_file())


class ArchiveWorkstreamStatePrune(NoRootHarness):
    def test_sidebar_state_is_pruned_with_no_root(self) -> None:
        data = self.tmp / "data"
        (data / "workstreams" / "old-thing").mkdir(parents=True)
        sources = data / "system" / "state" / "sources"
        sources.mkdir(parents=True)
        updates = sources / "workspace-updates.json"
        updates.write_text(json.dumps({"updates": {"workstream:old-thing": {"s": 1}, "workstream:keep": {"s": 2}}}),
                           encoding="utf-8")
        env = dict(self.env, SWITCHBOARD_DIR=str(data))
        out = self.run_bash(SCRIPTS / "archive-workstream.sh", "old-thing", env=env)
        log = (data / ".state" / "archive-workstream.log").read_text(encoding="utf-8")
        self.assertEqual(out.returncode, 0, out.stderr + log)
        self.assertTrue((data / "workstreams" / "_archive" / "old-thing").is_dir())
        self.assertEqual(json.loads(updates.read_text(encoding="utf-8"))["updates"], {"workstream:keep": {"s": 2}}, log)


class RelaunchWorkspaceResolve(NoRootHarness):
    def test_the_fixture_mode_resolves_a_thread_with_no_root(self) -> None:
        fixture = self.tmp / "surfaces.json"
        thread = "T-0123abcd-4567-89ef-0123-456789abcdef"
        fixture.write_text(json.dumps({"surfaces": [{"type": "terminal", "focused": True,
                                                     "resume_binding": {"kind": "amp", "checkpoint_id": thread}}]}),
                           encoding="utf-8")
        env = dict(self.env, CMUX_BIN=posix(self.fake_cmux()), SHELL=posix(self.stub("shell", 'echo "fell back to a shell"\n')))
        out = self.run_bash(SCRIPTS / "cmux-relaunch-workspace.sh", "--resolve-thread-id", posix(fixture), env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), thread, out.stderr)


class RouterSelfCloseSkipRecord(NoRootHarness):
    def test_the_skip_record_is_written_with_no_root(self) -> None:
        skip = self.tmp / "state" / "cmux-skip-record"
        env = dict(self.env, CMUX_BIN=posix(self.fake_cmux()), CMUX_RELAUNCH_SKIP_FILE=str(skip))
        out = self.run_bash(SCRIPTS / "router-self-close.sh", "--workspace", "workspace:7", env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(skip.is_file(), out.stderr)
        self.assertEqual(skip.read_text(encoding="utf-8").split(), [UUID])


class EndOfDayTeardownLaunch(NoRootHarness):
    def test_the_teardown_starts_with_no_root(self) -> None:
        marker = self.tmp / "teardown-ran"
        teardown = self.stub("teardown.sh", f'echo ran > "{posix(marker)}"\n')
        report = self.stub("report.sh", 'echo \'{"delivered": true}\'\n')
        state = self.tmp / "state"
        env = dict(self.env, CMUX_BIN=posix(self.fake_cmux()), EOD_TEARDOWN_SCRIPT=posix(teardown),
                   EOD_REPORT_SCRIPT=posix(report), EOD_LOG_DIR=str(state / "logs"),
                   EOD_LOCK_FILE=str(state / "eod-teardown.lock.json"))
        out = self.run_bash(SCRIPTS / "start-end-of-day-teardown.sh", "--invoking-workspace", "workspace:7",
                            "--task-id", "rt-000000000777", env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        last = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(last["status"], "teardown-started")
        self.assertEqual(json.loads((state / "eod-teardown.lock.json").read_text(encoding="utf-8"))["status"],
                         "teardown-started")


class FocusContractProbeClose(NoRootHarness):
    """The focus check writes to its own repo's .state, so it runs from a copy in a temp tree
    with a minimal cmux-helpers.sh and a stub Comms opener."""

    def test_the_probe_close_is_recorded_with_no_root(self) -> None:
        repo = self.tmp / "repo"
        scripts = repo / "system" / "scripts"
        scripts.mkdir(parents=True)
        for name in ("verify-cmux-focus-contract.sh", "flock_compat.py"):
            shutil.copy2(SCRIPTS / name, scripts / name)
        (scripts / "open-comms-triage.sh").write_bytes(b"#!/usr/bin/env bash\nexit 0\n")
        (repo / "system" / "cmux-helpers.sh").write_bytes(textwrap.dedent("""\
            cmux_cmd() { "$CMUX_BIN" "$@"; }
            workspace_uuid_for_ref() {
                cmux_cmd list-workspaces --id-format both | awk -v ref="$1" '$1 == ref { print $2; exit }'
            }
            """).encode("utf-8"))
        env = dict(self.env, CMUX_BIN=posix(self.fake_cmux()), CMUX_LOCK_DIR=str(self.tmp / "lock"), TMPDIR=posix(self.tmp))
        out = self.run_bash(scripts / "verify-cmux-focus-contract.sh", env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("ok - selected workspace stayed workspace:1", out.stdout)
        self.assertEqual((repo / ".state" / "cmux-skip-record").read_text(encoding="utf-8").split(), [UUID])


if __name__ == "__main__":
    unittest.main()

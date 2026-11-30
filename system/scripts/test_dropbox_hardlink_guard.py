#!/usr/bin/env python3
"""Pins rule 10 of the Claude guardrail hook and the repair tool dropbox_hardlinks.py.

Incident: worker install tests ran `git clone "$SRC_CLONE" "$S/src"` with
SRC_CLONE pointing at a repo inside Dropbox (Development/switchboard). A local clone hard-links every
loose object, so all 1,868 objects in the synced repo shared inodes with scratch clones. Dropbox cannot
sync a hard-linked file: each showed in Sync issues as "give Dropbox permission to access it", and the
"Open permissions" button froze the window.

Wrong impls this catches: checking only the typed command and not the script it runs; treating an
unresolved variable source as safe; blocking remote URLs or --no-hardlinks clones; a repair that
deletes, changes bytes, drops the read-only flag, or touches switchboard's own shared-state links.

Runs the real hook with stdin JSON, the way the harness does. Every path is a temp folder.
Run: python3 system/scripts/test_dropbox_hardlink_guard.py
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
HOOK = ROOT / ".claude" / "hooks" / "switchboard-guardrails.py"
sys.path.insert(0, str(ROOT / "system" / "scripts"))
import dropbox_hardlinks  # noqa: E402


class CloneGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.dropbox = self.base / "Dropbox"
        self.repo = self.dropbox / "Development" / "kitrepo"
        self.repo.mkdir(parents=True)
        self.outside = self.base / "Local" / "scratch"
        self.outside.mkdir(parents=True)
        self.env = dict(os.environ, SWITCHBOARD_DROPBOX_ROOTS=str(self.dropbox))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def decide(self, command: str, tool: str = "Bash", cwd: Path | None = None) -> str | None:
        payload = {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(cwd or self.outside)}
        out = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True,
                             text=True, check=True, env=self.env).stdout
        return json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out.strip() else None

    def test_local_clone_from_dropbox_is_denied(self) -> None:
        self.assertEqual(self.decide(f'git clone -q "{self.repo}" "{self.outside}/src"'), "deny")
        self.assertEqual(self.decide(f'git clone "{self.repo}" "{self.outside}/src"', tool="PowerShell"), "deny")

    def test_clone_into_dropbox_is_denied(self) -> None:
        self.assertEqual(self.decide(f'git clone "{self.outside}" "{self.dropbox}/copy"'), "deny")
        self.assertEqual(self.decide("git clone ../other copy", cwd=self.repo), "deny")

    def test_safe_forms_are_allowed(self) -> None:
        self.assertIsNone(self.decide(f'git clone --no-hardlinks -q "{self.repo}" "{self.outside}/src"'))
        self.assertIsNone(self.decide(f'git clone --no-local "{self.repo}" x'))
        self.assertIsNone(self.decide(f'git clone "file:///{self.repo.as_posix()}" "{self.outside}/src"'))
        self.assertIsNone(self.decide(f'git clone https://github.com/example/repo.git "{self.dropbox}/r"'))
        self.assertIsNone(self.decide(f'git clone git@github.com:example/repo.git "{self.outside}/r"'))
        self.assertIsNone(self.decide(f'git clone "{self.outside}" "{self.base}/elsewhere"'))
        self.assertIsNone(self.decide('git commit -m "never git clone the kit repo"'))
        self.assertIsNone(self.decide("git status"))

    def test_review_found_misses_are_denied(self) -> None:
        rel_up = os.path.relpath(self.repo, self.outside).replace("\\", "/")
        self.assertEqual(self.decide(f"git clone {rel_up} y"), "deny")                       # .. climbs into Dropbox
        self.assertEqual(self.decide(f'git -C "{self.dropbox}" clone "{self.outside}" copy'), "deny")
        self.assertEqual(self.decide(f'env X=1 git clone "{self.repo}" y'), "deny")
        self.assertEqual(self.decide(f'timeout 60 git clone "{self.repo}" y'), "deny")
        self.assertEqual(self.decide(f'pushd "{self.dropbox}" && git clone "{self.outside}" copy'), "deny")

    def test_review_found_false_blocks_are_allowed(self) -> None:
        self.assertIsNone(self.decide(f'git clone -qs "{self.repo}" "{self.outside}/src"'))
        self.assertIsNone(self.decide('git clone "%USERPROFILE%/scratch/a" "%USERPROFILE%/scratch/b"',
                                      tool="PowerShell") if "USERPROFILE" in os.environ else None)
        self.assertIsNone(self.decide("cat > notes.sh <<'EOF'\ngit clone \"$SRC\" x\nEOF"))
        self.assertIsNone(self.decide(f'git clone "{self.outside}/../there" "{self.base}/elsewhere"'))

    def test_unresolved_variable_source_is_denied(self) -> None:
        # The incident script: the source came from the environment, unknown to the hook.
        self.assertEqual(self.decide('git clone -q "${SRC_CLONE:?}" "$S/src"'), "deny")

    def test_clone_inside_a_script_is_denied(self) -> None:
        script = self.outside / "install-test.sh"
        script.write_text('set -u\nS="/x/itest"\n# git clone "$SRC" is the old way\n'
                          'git clone -q "${SRC_CLONE:?}" "$S/src"\n', encoding="utf-8")
        self.assertEqual(self.decide(f'SRC_CLONE="{self.repo}" bash "{script}"'), "deny")
        script.write_text('git clone --no-hardlinks -q "${SRC_CLONE:?}" "$S/src"\n', encoding="utf-8")
        self.assertIsNone(self.decide(f'bash "{script}"'))


class RepairToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.synced = self.base / "synced" / ".git" / "objects" / "01"
        self.synced.mkdir(parents=True)
        self.scratch = self.base / "scratch"
        self.scratch.mkdir()
        self.obj = self.synced / "2fa5e4824bdbaf5196192b2e6a49eee596e094"
        self.obj.write_bytes(b"invented object bytes\x00\x01")
        os.utime(self.obj, (1_700_000_000, 1_700_000_000))
        os.chmod(self.obj, stat.S_IREAD)  # git writes loose objects read-only
        os.link(self.obj, self.scratch / "linked")
        self.plain = self.synced / "plain"
        self.plain.write_text("not linked", encoding="utf-8")

    def tearDown(self) -> None:
        for p in self.base.rglob("*"):
            if p.is_file():
                os.chmod(p, stat.S_IREAD | stat.S_IWRITE)
        self._tmp.cleanup()

    def test_scan_counts_only_linked_files(self) -> None:
        result = dropbox_hardlinks.scan([self.base / "synced"], list_paths=True)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["roots"][str(self.base / "synced")]["paths"], [str(self.obj)])

    def test_fix_splits_link_keeping_bytes_mtime_and_read_only(self) -> None:
        digest = hashlib.sha256(self.obj.read_bytes()).hexdigest()
        result = dropbox_hardlinks.fix([self.base / "synced"])
        self.assertEqual((result["split"], result["failed"], result["remaining"]), (1, [], 0))
        st = os.stat(self.obj)
        self.assertEqual(st.st_nlink, 1)
        self.assertEqual(int(st.st_mtime), 1_700_000_000)
        self.assertFalse(st.st_mode & stat.S_IWRITE)
        self.assertEqual(hashlib.sha256(self.obj.read_bytes()).hexdigest(), digest)
        # The other link keeps its bytes and is now on its own.
        self.assertEqual(hashlib.sha256((self.scratch / "linked").read_bytes()).hexdigest(), digest)
        self.assertEqual(os.stat(self.scratch / "linked").st_nlink, 1)
        self.assertTrue(self.plain.exists())
        self.assertEqual(sorted(p.name for p in self.synced.iterdir()), sorted([self.obj.name, "plain"]))

    def test_both_links_under_the_root_are_split_once(self) -> None:
        os.link(self.obj, self.synced / "second")
        result = dropbox_hardlinks.fix([self.base])
        self.assertEqual((result["failed"], result["remaining"]), ([], 0))
        self.assertEqual(result["split"], 2)   # three links need two splits, never three
        self.assertEqual(len(list(self.base.rglob("*" + dropbox_hardlinks.TMP_SUFFIX))), 0)

    @unittest.skipUnless(os.name == "nt", "Windows refuses to replace an open file")
    def test_file_in_use_keeps_its_read_only_flag_and_no_temp_file(self) -> None:
        with open(self.obj, "rb"):
            result = dropbox_hardlinks.fix([self.base / "synced"])
        self.assertEqual(len(result["failed"]), 1)
        st = os.stat(self.obj)
        self.assertFalse(st.st_mode & stat.S_IWRITE)
        self.assertEqual(st.st_nlink, 2)
        self.assertEqual(len(list(self.base.rglob("*" + dropbox_hardlinks.TMP_SUFFIX))), 0)

    def test_dry_run_changes_nothing(self) -> None:
        result = dropbox_hardlinks.fix([self.base / "synced"], dry_run=True)
        self.assertEqual(result["split"], 1)
        self.assertEqual(os.stat(self.obj).st_nlink, 2)

    def test_switchboard_shared_state_links_are_never_split(self) -> None:
        checkout = self.base / "switchboard"
        (checkout / "system" / "scripts").mkdir(parents=True)
        (checkout / "AGENTS.md").write_text("x", encoding="utf-8")
        (checkout / "system" / "scripts" / "dispatch.py").write_text("x", encoding="utf-8")
        state = checkout / "system" / "job-state.json"
        state.write_text("{}", encoding="utf-8")
        os.link(state, self.scratch / "job-state.json")
        result = dropbox_hardlinks.fix([checkout])
        self.assertEqual((result["split"], result["skipped_protected"]), (0, 1))
        self.assertEqual(os.stat(state).st_nlink, 2)


if __name__ == "__main__":
    unittest.main()

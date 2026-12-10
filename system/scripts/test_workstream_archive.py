#!/usr/bin/env python3
"""Archive and restore as one committed action, and the router reusing an archived owner.

Incidents:
  * `command-center-action.sh archive example-list` moved the folder but left the move
    uncommitted on main with config.yaml at status: active (example-delta the same,
    2026-11-15, for eight days).
  * A dispatch with "Workstream: example-list" scaffolded a duplicate workstreams/example-list
    beside workstreams/_archive/example-list, and a steer on an archived row became
    the new workstream "steer-example-list".

Hermetic: a temp git repo with its own copies of the scripts the archive runs; no cmux.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import workstream_archive as wa  # noqa: E402

# What the archive runs inside the temp repo (render-workstreams-readme.py and its imports).
COPIED = ["render-workstreams-readme.py", "workstream_metadata.py", "repo_paths.py", "owner_tabs.py",
          "private_identifiers.py", "private_workstreams.py", "workstream_archive.py", "archive-workstream.sh",
          "flock_compat.py"]


def git(root: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True,
                         encoding="utf-8", errors="replace")
    return out.stdout


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


class Repo(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "switchboard"
        scripts = self.root / "system" / "scripts"
        scripts.mkdir(parents=True)
        for name in COPIED:
            if (SCRIPTS / name).exists():
                shutil.copy2(SCRIPTS / name, scripts / name)
        if (SCRIPTS / "lib").is_dir():
            shutil.copytree(SCRIPTS / "lib", scripts / "lib")
        write(self.root / ".gitignore", "workstreams/**/private/\n.state/\n.amp/\n"
                                        "workstreams/secret-ws/*\n!workstreams/secret-ws/CONTEXT.md\n"
                                        "!workstreams/secret-ws/config.yaml\n"
                                        "workstreams/_archive/secret-ws/*\n!workstreams/_archive/secret-ws/CONTEXT.md\n"
                                        "!workstreams/_archive/secret-ws/config.yaml\n")
        write(self.root / "system" / "config" / "private-workstreams.txt", "secret-ws\n")
        self.make_ws("example-list", "## Status: Active, private (v1.6 works)")
        self.make_ws("secret-ws", "Status: Active")
        write(self.root / "workstreams" / "secret-ws" / "statement.md", "private data\n")
        write(self.root / "workstreams" / "example-list" / "private" / "asks.md", "ignored\n")
        subprocess.run([sys.executable, str(scripts / "render-workstreams-readme.py"), "--root", str(self.root), "--write"],
                       check=True, capture_output=True, cwd=str(self.root))
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.name", "t")
        git(self.root, "config", "user.email", "t@example.invalid")
        git(self.root, "config", "core.autocrlf", "false")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "seed")
        self.env = patch.dict(os.environ, {"SWITCHBOARD_LOCKS_DIR": str(self.root / ".amp" / "locks"),
                                           "SWITCHBOARD_STATE_DIR": str(self.root / "system" / "state")})
        self.env.start()
        self.addCleanup(self.env.stop)

    def make_ws(self, slug: str, status_line: str, base: str = "workstreams") -> None:
        folder = self.root / base / slug
        write(folder / "CONTEXT.md", f"# {slug.title()}\n\n{status_line}\n\nBody.\n")
        write(folder / "config.yaml", f"name: {slug.replace('-', ' ').title()}\nemoji: x\nstatus: active\n")
        write(folder / "notes.md", "note\n") if not slug.startswith("secret") else None

    def head_files(self) -> set[str]:
        return set(git(self.root, "ls-tree", "-r", "--name-only", "HEAD").split())

    def dirty(self) -> str:
        return git(self.root, "status", "--porcelain", "--", "workstreams")


class ArchiveTests(Repo):
    def test_archive_sets_status_done_moves_and_commits_exact_paths(self) -> None:
        write(self.root / "unrelated.txt", "staged by a human\n")
        git(self.root, "add", "unrelated.txt")
        out = wa.archive(self.root, "example-list")
        self.assertTrue(out["moved"], out)
        self.assertTrue(out["commit"]["committed"], out)
        arch = self.root / "workstreams" / "_archive" / "example-list"
        self.assertIn("status: done", (arch / "config.yaml").read_text(encoding="utf-8"))
        self.assertIn("## Status: Done, private (v1.6 works)", (arch / "CONTEXT.md").read_text(encoding="utf-8"))
        self.assertFalse((self.root / "workstreams" / "example-list").exists())
        self.assertTrue((arch / "private" / "asks.md").is_file(), "ignored files move with the folder")
        files = self.head_files()
        self.assertIn("workstreams/_archive/example-list/CONTEXT.md", files)
        self.assertNotIn("workstreams/example-list/CONTEXT.md", files)
        self.assertNotIn("workstreams/_archive/example-list/private/asks.md", files)
        self.assertEqual(self.dirty(), "", "the move and README are committed, nothing left on main")
        self.assertIn("workstreams/README.md", git(self.root, "show", "--name-only", "--format=", "HEAD"))
        self.assertIn("A  unrelated.txt", git(self.root, "status", "--porcelain"), "a human's staged file is left staged")
        self.assertNotIn("unrelated.txt", git(self.root, "show", "--name-only", "--format=", "HEAD"))

    def test_rerun_repairs_an_uncommitted_bare_move(self) -> None:
        # What command-center-action.sh used to do: mv and nothing else.
        os.makedirs(self.root / "workstreams" / "_archive", exist_ok=True)
        os.rename(self.root / "workstreams" / "example-list", self.root / "workstreams" / "_archive" / "example-list")
        self.assertNotEqual(self.dirty(), "")
        out = wa.archive(self.root, "example-list")
        self.assertFalse(out["moved"])
        self.assertTrue(out["commit"]["committed"], out)
        self.assertEqual(self.dirty(), "")
        self.assertIn("status: done", git(self.root, "show", "HEAD:workstreams/_archive/example-list/config.yaml"))
        self.assertEqual(wa.archive(self.root, "example-list")["commit"]["committed"], False, "idempotent")

    def test_private_workstream_stages_only_its_status_files(self) -> None:
        out = wa.archive(self.root, "secret-ws")
        self.assertTrue(out["commit"]["committed"], out)
        files = self.head_files()
        self.assertIn("workstreams/_archive/secret-ws/config.yaml", files)
        self.assertNotIn("workstreams/_archive/secret-ws/statement.md", files)
        self.assertTrue((self.root / "workstreams" / "_archive" / "secret-ws" / "statement.md").is_file())

    def test_crlf_context_gets_its_status_line_edited_not_a_second_one(self) -> None:
        ctx = self.root / "workstreams" / "example-list" / "CONTEXT.md"
        ctx.write_bytes(b"# Towel\r\n\r\n## Status: Active\r\n\r\nBody.\r\n")
        wa.archive(self.root, "example-list", commit=False)
        text = (self.root / "workstreams" / "_archive" / "example-list" / "CONTEXT.md").read_bytes()
        self.assertEqual(text, b"# Towel\r\n\r\n## Status: Done\r\n\r\nBody.\r\n")

    def test_a_folder_too_big_for_one_command_line_still_commits(self) -> None:
        # A real archive of 158 files overran Windows' 32K argument limit after the move.
        folder = self.root / "workstreams" / "example-list" / "sources"
        for i in range(400):
            write(folder / f"a-rather-long-source-file-name-for-the-limit-{i:04d}.md", f"{i}\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "many files")
        out = wa.archive(self.root, "example-list")
        self.assertTrue(out["commit"]["committed"], out)
        self.assertEqual(self.dirty(), "")

    def test_leftover_only_live_folder_merges_and_the_archive_gets_status_done(self) -> None:
        wa.archive(self.root, "example-list")
        write(self.root / "workstreams" / "example-list" / "private" / "late.md", "left behind\n")
        out = wa.archive(self.root, "example-list")
        self.assertTrue(out["moved"], out)
        self.assertFalse((self.root / "workstreams" / "example-list").exists())
        self.assertIn("status: done", git(self.root, "show", "HEAD:workstreams/_archive/example-list/config.yaml"))

    def test_conflicting_archive_refuses_and_moves_nothing(self) -> None:
        self.make_ws("example-list", "Status: Done", base="workstreams/_archive")
        with self.assertRaises(wa.Refused):
            wa.archive(self.root, "example-list")
        self.assertIn("status: active", (self.root / "workstreams" / "example-list" / "config.yaml").read_text())

    def test_worktree_checkout_never_commits(self) -> None:
        wt = Path(self.tmp.name) / "wt"
        git(self.root, "worktree", "add", "-q", "-b", "task/x", str(wt), "main")
        out = wa.archive(wt.resolve(), "example-list")
        self.assertEqual(out["commit"]["committed"], False)
        self.assertIn("worktree", out["commit"]["reason"])
        self.assertTrue((wt / "workstreams" / "_archive" / "example-list" / "CONTEXT.md").is_file())

    def test_archive_workstream_sh_commits_and_cleans_todos(self) -> None:
        todo = self.root / "system" / "state" / "todo.json"
        write(todo, json.dumps({"items": [{"id": "a", "status": "open", "workstream": "example-list"}]}))
        out = subprocess.run(["bash", str(self.root / "system" / "scripts" / "archive-workstream.sh"), "example-list"],
                             capture_output=True, text=True, cwd=str(self.root),
                             env={**os.environ, "SWITCHBOARD_DIR": self.root.as_posix()})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.dirty(), "")
        self.assertEqual(json.loads(todo.read_text())["items"][0]["workstream"], "")


class RestoreTests(Repo):
    def test_restore_brings_it_back_active_and_committed(self) -> None:
        wa.archive(self.root, "example-list")
        out = wa.restore(self.root, "example-list")
        self.assertTrue(out["restored"], out)
        live = self.root / "workstreams" / "example-list"
        self.assertIn("status: active", (live / "config.yaml").read_text(encoding="utf-8"))
        self.assertIn("## Status: Active, private", (live / "CONTEXT.md").read_text(encoding="utf-8"))
        self.assertFalse((self.root / "workstreams" / "_archive" / "example-list").exists())
        self.assertEqual(self.dirty(), "")
        self.assertIn("workstreams/example-list/CONTEXT.md", self.head_files())

    def test_restore_merges_into_ignored_leftovers(self) -> None:
        wa.archive(self.root, "example-list")
        write(self.root / "workstreams" / "example-list" / "private" / "late.md", "left behind\n")
        out = wa.restore(self.root, "example-list")
        self.assertTrue(out["restored"], out)
        self.assertTrue((self.root / "workstreams" / "example-list" / "private" / "late.md").is_file())
        self.assertTrue((self.root / "workstreams" / "example-list" / "private" / "asks.md").is_file())


class StatusLineTests(unittest.TestCase):
    def check(self, before: str, after: str, status: str = "done") -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            write(folder / "CONTEXT.md", before)
            wa.set_context_status(folder, status)
            self.assertEqual((folder / "CONTEXT.md").read_text(encoding="utf-8"), after)

    def test_status_line_shapes(self) -> None:
        self.check("# T\n\n## Status: Active, private (x)\n", "# T\n\n## Status: Done, private (x)\n")
        self.check("# T\n\nStatus: In progress\n", "# T\n\nStatus: Done\n")
        self.check("# T\n\n**Status:** Paused - waiting\n", "# T\n\n**Status:** Done - waiting\n")
        self.check("# T\n\nBody.\n", "# T\n\nStatus: Done\n\nBody.\n")
        self.check("# T\n\nStatus: Done\n", "# T\n\nStatus: Active\n", status="active")


def load_dispatch():
    spec = importlib.util.spec_from_file_location("dispatch_for_archive_tests", SCRIPTS / "dispatch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


class RouterReusesArchivedOwnerTests(Repo):
    """choose_workstream: an archived slug is restored and reused, never scaffolded again."""

    def setUp(self) -> None:
        super().setUp()
        with patch.dict(os.environ, {"SWITCHBOARD_TEST_SANDBOX": "1", "RUNNING_TASKS_FILE": str(self.root / "rt.json")}):
            self.dispatch = load_dispatch()
        wa.archive(self.root, "example-list")
        d = self.dispatch
        self.cfg = {**d.DEFAULTS, "default_workstream": "switchboard-maintenance"}
        for p in [patch.object(d, "REPO_ROOT", self.root),
                  patch.object(d, "create_workstream", side_effect=AssertionError("no scaffold for an archived owner")),
                  patch.object(d, "plan_workstream", side_effect=AssertionError("no plan for an archived owner")),
                  patch.object(d, "owner_from_links", return_value=None),
                  patch.object(d, "run", return_value=subprocess.CompletedProcess([], 0, "{}", ""))]:
            p.start()
            self.addCleanup(p.stop)

    def test_directive_restores_the_archived_workstream(self) -> None:
        choice = self.dispatch.choose_workstream("Workstream: example-list\nReopen for one fix.", self.cfg)
        self.assertEqual((choice["slug"], choice["reason"], choice.get("restored")), ("example-list", "directive", True))
        self.assertTrue((self.root / "workstreams" / "example-list" / "CONTEXT.md").is_file())
        self.assertFalse((self.root / "workstreams" / "_archive" / "example-list").exists(), "no duplicate")
        self.assertEqual(self.dirty(), "", "the restore is committed on main before a worktree is cut")
        self.assertIn("restored example-list", self.dispatch.owner_note(choice))

    def test_steer_continuation_inherits_and_restores_its_parent_owner(self) -> None:
        parent = {"id": "rt-000000000233", "workstream": "example-list", "status": "done"}
        prompt = "Steer on rt-000000000233 (example-list), continued because that row is done and its tab is reaped:\n\nfix it"
        with patch.object(self.dispatch.ledger, "find_task", return_value=parent):
            choice = self.dispatch.choose_workstream(prompt, self.cfg, continuation_of="rt-000000000233")
        self.assertEqual((choice["slug"], choice["reason"]), ("example-list", "continuation"))

    def test_steer_text_never_names_a_workstream(self) -> None:
        parent = {"id": "rt-000000000233", "workstream": "gone-entirely", "status": "done"}
        prompt = "Steer on rt-000000000233 (gone-entirely), continued because that row is done:\n\nfix it"
        with patch.object(self.dispatch.ledger, "find_task", return_value=parent):
            choice = self.dispatch.choose_workstream(prompt, self.cfg, continuation_of="rt-000000000233")
        self.assertEqual((choice["slug"], choice["created"]), ("switchboard-maintenance", False))

    def test_a_quoted_directive_neither_restores_nor_scaffolds(self) -> None:
        prompt = "Fix the router.\n\nHandoff, quoted:\n> Workstream: example-list\n> reopen it"
        with patch.object(self.dispatch, "create_workstream", return_value="") as create:
            choice = self.dispatch.choose_workstream(prompt, self.cfg)
        self.assertNotEqual(choice["slug"], "example-list")
        self.assertNotIn("example-list", [c.args[1] if len(c.args) > 1 else "" for c in create.call_args_list])
        self.assertTrue((self.root / "workstreams" / "_archive" / "example-list" / "CONTEXT.md").is_file())

    def test_pinned_workstream_flag_restores_too(self) -> None:
        self.assertTrue(self.dispatch.restore_archived("example-list", "--workstream names it"))
        self.assertTrue(self.dispatch.workstream_exists("example-list"))


class NewWorkstreamRefusesArchivedTests(unittest.TestCase):
    def test_archived_slug_is_reported_not_scaffolded(self) -> None:
        repo = SCRIPTS.parents[1]
        archive = repo / "workstreams" / "_archive"
        slug = next((d.name for d in sorted(archive.iterdir()) if d.is_dir() and (d / "CONTEXT.md").is_file()
                     and not any(c.isdigit() for c in d.name) and len(d.name.split("-")) <= 3
                     and not (repo / "workstreams" / d.name).exists()), None) if archive.is_dir() else None
        if slug is None:
            self.skipTest("no archived workstream in this checkout")
        out = subprocess.run([sys.executable, str(SCRIPTS / "new-workstream.py"), "--json", "--dry-run", "--no-fetch",
                              "--name", slug, "--", "anything"], capture_output=True, text=True, cwd=str(repo))
        payload = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertTrue(payload.get("archived"), payload)
        self.assertFalse((repo / "workstreams" / slug).exists())


class ArchiveSkipsUnchangedFilesTests(Repo):
    """A large workstream's done close hung for many minutes after the move,
    because the commit step ran every moved line (280,000 message ids) through the
    private-identifier matcher. A file HEAD already holds byte for byte adds nothing to
    history, so only new or edited files are scanned. Invented values only."""

    FAKE_ACCOUNT = "4417-2291-0083"
    FAKE_MIXED = "zq81xw27vk55rt09"      # same shape as a 16-character hex message id

    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SWITCHBOARD_PRIVATE_IDENTIFIERS", None)
        import private_identifiers as pi
        self.pi = pi
        with (self.root / ".gitignore").open("a", encoding="utf-8") as handle:
            handle.write("local/\n")
        pi.add_values(self.root, "account", [self.FAKE_ACCOUNT, self.FAKE_MIXED])
        ids = "".join(f"{(i * 2654435761) % 16**16:016x}\n" for i in range(1, 20001))
        write(self.root / "workstreams" / "shopping-list" / "restore" / "ids.txt", ids)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "ids")

    def scanned(self) -> tuple[dict, list[str]]:
        seen: list[str] = []
        real = self.pi.redact_files

        def spy(root, rels, known=None):
            rels = list(rels)
            seen.extend(rels)
            return real(root, rels, known)

        with patch.object(self.pi, "redact_files", side_effect=spy):
            return wa.archive(self.root, "shopping-list"), seen

    def test_moved_files_skip_the_scan_and_edited_ones_do_not(self) -> None:
        started = time.monotonic()
        out, seen = self.scanned()
        elapsed = time.monotonic() - started
        self.assertTrue(out["commit"]["committed"], out)
        arch = "workstreams/_archive/shopping-list"
        self.assertNotIn(f"{arch}/restore/ids.txt", seen, "a moved, unchanged file is not rescanned")
        self.assertNotIn(f"{arch}/notes.md", seen)
        self.assertIn(f"{arch}/CONTEXT.md", seen, "the status edit is new text and is scanned")
        self.assertIn(f"{arch}/config.yaml", seen)
        self.assertIn(f"{arch}/restore/ids.txt", self.head_files())
        self.assertEqual(self.dirty(), "")
        # 20,000 id lines took about 80 s through the matcher before; the skip makes it seconds.
        self.assertLess(elapsed, 30, f"archive took {elapsed:.0f}s")

    def test_a_new_file_with_a_listed_value_is_still_withheld(self) -> None:
        write(self.root / "workstreams" / "shopping-list" / "late.md", f"acct {self.FAKE_ACCOUNT}\nfine line\n")
        out, seen = self.scanned()
        self.assertTrue(out["commit"]["committed"], out)
        self.assertIn("workstreams/_archive/shopping-list/late.md", seen)
        committed = git(self.root, "show", "HEAD:workstreams/_archive/shopping-list/late.md")
        self.assertNotIn(self.FAKE_ACCOUNT, committed)
        self.assertIn("fine line", committed)

    def test_an_edited_tracked_file_is_scanned(self) -> None:
        path = self.root / "workstreams" / "shopping-list" / "notes.md"
        write(path, f"note\n{self.FAKE_MIXED}\n")
        out, seen = self.scanned()
        self.assertTrue(out["commit"]["committed"], out)
        self.assertIn("workstreams/_archive/shopping-list/notes.md", seen)
        self.assertNotIn(self.FAKE_MIXED, git(self.root, "show", "HEAD:workstreams/_archive/shopping-list/notes.md"))

    def test_an_edited_file_checks_only_its_new_lines(self) -> None:
        context = self.root / "workstreams" / "shopping-list" / "CONTEXT.md"
        long_line = "Long history line " * 40 + "\n"
        write(context, context.read_text(encoding="utf-8") + long_line * 50)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "history")
        write(context, context.read_text(encoding="utf-8") + f"new line {self.FAKE_ACCOUNT}\n")
        calls: list[str] = []
        real = self.pi.IdentifierList.kinds_in

        def counting(listed, text):
            calls.append(text)
            return real(listed, text)

        with patch.object(self.pi.IdentifierList, "kinds_in", counting):
            out = wa.archive(self.root, "shopping-list")
        self.assertTrue(out["commit"]["committed"], out)
        self.assertFalse(any(text.startswith("Long history line") for text in calls), "committed lines are not rechecked")
        self.assertTrue(any("Status: Done" in text for text in calls), "the edited status line is checked")
        committed = git(self.root, "show", "HEAD:workstreams/_archive/shopping-list/CONTEXT.md")
        self.assertNotIn(self.FAKE_ACCOUNT, committed, "a new line with a listed value is withheld")
        self.assertEqual(committed.count("Long history line ") , 40 * 50)

    def test_no_scope_or_no_head_match_scans_everything(self) -> None:
        self.assertEqual(wa._already_in_head(self.root, ["workstreams/shopping-list/notes.md"], None), set())
        self.assertEqual(wa._already_in_head(self.root, ["workstreams/shopping-list/notes.md"], ["no/such/dir"]), set())

    def test_unchanged_file_matches_head(self) -> None:
        self.assertEqual(wa._already_in_head(self.root, ["workstreams/shopping-list/notes.md"], ["workstreams/shopping-list"]),
                         {"workstreams/shopping-list/notes.md"})

    def test_crlf_copy_of_committed_lines_is_known(self) -> None:
        listed = self.pi.load_list(self.root)
        known = {b"old line", b"old 4417-2291-0083"}
        new, kinds = self.pi.redact_bytes(b"old line\r\nold 4417-2291-0083\r\nnew 4417-2291-0083\r\n", listed, known)
        self.assertIn(b"old line\r\nold 4417-2291-0083\r\n", new, "known lines kept, CRLF or not")
        self.assertNotIn(b"new 4417-2291-0083", new, "a new line with a listed value is withheld")
        self.assertEqual(kinds, ["account"])

    def test_value_listed_after_commit_moves_unchanged_by_design(self) -> None:
        # The trade-off in _already_in_head: it is in history already, and auto-push's
        # guard (which reads a move as added lines) still refuses it.
        notes = self.root / "workstreams" / "shopping-list" / "notes.md"
        write(notes, "note\nacct 8812-0047-3391\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "before listing")
        self.pi.add_values(self.root, "account", ["8812-0047-3391"])
        out, seen = self.scanned()
        self.assertTrue(out["commit"]["committed"], out)
        self.assertNotIn("workstreams/_archive/shopping-list/notes.md", seen)
        self.assertIn("8812-0047-3391", git(self.root, "show", "HEAD:workstreams/_archive/shopping-list/notes.md"))


class EmitArchivesOnOwnerDoneTests(Repo):
    def emit(self):
        spec = importlib.util.spec_from_file_location("emit_for_archive_tests", SCRIPTS / "emit-workspace-update.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # type: ignore[union-attr]
        return module

    def args(self, **kw) -> argparse.Namespace:
        base = dict(source="workstream:example-list", status="done", close_workspace=True, clear_manual_open=True,
                    no_archive=False)
        return argparse.Namespace(**{**base, **kw})

    def test_only_the_owner_done_command_archives(self) -> None:
        emit = self.emit()
        self.assertTrue(emit.archive_wanted(self.args()))
        self.assertFalse(emit.archive_wanted(self.args(clear_manual_open=False)), "a worker's done never archives")
        self.assertFalse(emit.archive_wanted(self.args(status="waiting")))
        self.assertFalse(emit.archive_wanted(self.args(no_archive=True)))
        self.assertFalse(emit.archive_wanted(self.args(source="router:x")))

    def test_done_close_archives_and_commits(self) -> None:
        out = self.emit().archive_on_done(self.args(), root=self.root)
        self.assertTrue(out and out.get("archived"), out)
        self.assertIn("status: done", (self.root / "workstreams" / "_archive" / "example-list" / "config.yaml").read_text())
        self.assertEqual(self.dirty(), "")


if __name__ == "__main__":
    unittest.main()

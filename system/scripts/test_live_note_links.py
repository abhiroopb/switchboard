#!/usr/bin/env python3
"""Review links in mid-task reports open the note.

A worker question or a waiting-on-the-owner report links a review note that is only
in the worker's worktree, outside the vault. Without live notes the bridge finds
nothing and ``review_surface.py link`` from main says "not a vault note".

Wrong impls these catch: a link whose id changes before and after the task lands;
a bridge that 404s a note still in a live worktree; a bridge that opens the
worktree file itself (Obsidian cannot) instead of a copy inside the vault; a
registry or scan that points the bridge at a file outside a linked worktree of
main; a copy that loses the frontmatter, breaks a relative link to a note on main,
or drops a worktree-only image; a copy kept after its note landed; a prune that
deletes a note the owner saved there by hand; ``link`` from main refusing a live
note, or minting a link silently for a note that is not on main.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import review_surface as rs  # noqa: E402

spec = importlib.util.spec_from_file_location("note_links_live", HERE / "mux" / "note-links.py")
nl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nl)
REAL_LIVE_WORKTREES = rs.live_worktrees

REL = "workstreams/example-inbox/2026-12-01-example-review.md"
NOTE = """---
status: draft
---
# Promotional mail review

See [the context](CONTEXT.md), [the plan](../other/plan.md#steps), the
![chart](assets/chart.png), and [the web](https://example.com/x).
"""


def _rmtree(path: Path) -> None:
    """Remove a temp tree, read-only git objects included (Windows)."""
    import stat

    def unlock(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=unlock)
    else:  # pragma: no cover
        shutil.rmtree(path, onerror=unlock)


class _Vault(unittest.TestCase):
    """Main checkout at tmp/vault and, like Windows, a task worktree outside it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="livenotes-")).resolve()
        self.main = self.tmp / "vault"
        self.wt = self.tmp / "worktrees" / "rt-abc"
        (self.main / "workstreams" / "example-inbox").mkdir(parents=True)
        (self.main / "workstreams" / "example-inbox" / "CONTEXT.md").write_text("# ctx\n", encoding="utf-8")
        (self.main / "workstreams" / "other").mkdir(parents=True)
        (self.main / "workstreams" / "other" / "plan.md").write_text("# plan\n", encoding="utf-8")
        (self.wt / "workstreams" / "example-inbox" / "assets").mkdir(parents=True)
        self.live = self.wt / REL
        self.live.write_text(NOTE, encoding="utf-8")
        (self.wt / "workstreams" / "example-inbox" / "assets" / "chart.png").write_bytes(b"\x89PNG fake")
        (self.main / ".git" / "worktrees" / "rt-abc").mkdir(parents=True)
        (self.wt / ".git").write_text(f"gitdir: {(self.main / '.git' / 'worktrees' / 'rt-abc').as_posix()}\n")
        env = {"SWITCHBOARD_VAULT_ROOT": str(self.main), "SWITCHBOARD_WORKTREES_DIR": str(self.tmp / "worktrees"),
               "SWITCHBOARD_NOTE_LINK": "http", "SWITCHBOARD_TEST_SANDBOX": "1"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("SWITCHBOARD_WORKER_TASK_ID", "SWITCHBOARD_WORKTREE", "SWITCHBOARD_NOTE_LINK_PORT"):
            os.environ.pop(name, None)
        for name, value in (("_NOTE_LINK_PROTOCOL", None), ("_NOTE_LINK_UP", None)):
            p = mock.patch.object(rs, name, value)
            p.start()
            self.addCleanup(p.stop)
        trees = mock.patch.object(rs, "live_worktrees", return_value=[self.wt])
        trees.start()
        self.addCleanup(trees.stop)
        rs._LIVE_IDS.clear()
        rs._LIVE_COPIES.clear()
        rs._NOTE_IDS.clear()
        self.addCleanup(_rmtree, self.tmp)

    @property
    def link_id(self) -> str:
        return rs.note_link_id(REL)


class MintSide(_Vault):
    def test_case_id_matches_the_example_review_link(self):
        self.assertEqual(rs.note_link_id(REL), "dd0cddc308")

    def test_http_link_keeps_the_note_id_and_registers_the_live_copy(self):
        url = rs.note_click_url(REL, "rt-abc")
        self.assertEqual(url, f"http://obsidian.localhost:7472/n/{self.link_id}")
        found = rs.live_note_for_link_id(self.link_id, self.main)
        self.assertEqual(found, (REL, self.live, self.wt))
        self.assertTrue((self.main / ".state" / "note-links" / f"{self.link_id}.json").is_file())

    def test_a_note_on_main_registers_nothing(self):
        (self.main / REL).write_text("# landed\n", encoding="utf-8")
        rs.note_click_url(REL, "rt-abc")
        self.assertFalse((self.main / ".state" / "note-links").exists())
        self.assertIsNone(rs.live_note_for_link_id(self.link_id, self.main))

    def test_file_mode_links_a_copy_inside_the_vault(self):
        with mock.patch.dict(os.environ, {"SWITCHBOARD_NOTE_LINK": "file"}):
            url = rs.note_click_url(REL, "rt-abc")
        self.assertIn("/local/live-notes/workstreams/example-inbox/", url)
        self.assertTrue((self.main / rs.live_mirror_rel(REL)).is_file())
        self.assertIn("when its link was written", (self.main / rs.live_mirror_rel(REL)).read_text(encoding="utf-8"))

    def test_report_suffix_registers_the_worker_note(self):
        text = rs.report_text(f"Please review {rs.obsidian_uri(REL)} before I delete.", task_id="rt-abc")
        self.assertIn(f"/n/{self.link_id}", text)
        self.assertIsNotNone(rs.live_note_for_link_id(self.link_id, self.main))


class Resolve(_Vault):
    def test_scan_finds_a_hand_copied_link_with_no_registry(self):
        self.assertEqual(rs.live_note_for_link_id(self.link_id, self.main), (REL, self.live, self.wt))

    def test_unknown_or_malformed_id_is_none(self):
        self.assertIsNone(rs.live_note_for_link_id("0123456789", self.main))
        self.assertIsNone(rs.live_note_for_link_id("../../etc", self.main))

    def test_registry_cannot_point_outside_a_linked_worktree(self):
        stray = self.tmp / "elsewhere" / REL
        stray.parent.mkdir(parents=True)
        stray.write_text("# not a worktree\n", encoding="utf-8")
        rs.register_live_note(REL, stray, self.main)
        with mock.patch.object(rs, "live_worktrees", return_value=[]):
            self.assertIsNone(rs.live_note_for_link_id(self.link_id, self.main))

    def test_planted_git_file_is_not_a_worktree(self):
        # A folder that only claims a gitdir under main is not one git worktree list names.
        fake = self.tmp / "home"
        (fake / "workstreams" / "example-inbox").mkdir(parents=True)
        (fake / REL).write_text("![p](../../Documents/tax.pdf)\n", encoding="utf-8")
        (fake / ".git").write_text(f"gitdir: {(self.main / '.git' / 'worktrees' / 'nope').as_posix()}\n")
        self.assertTrue(rs.is_worktree_of(fake, self.main))
        self.live.unlink()
        rs.register_live_note(REL, fake / REL, self.main)
        self.assertIsNone(rs.live_note_for_link_id(self.link_id, self.main))

    def test_stale_scan_hit_is_rescanned(self):
        self.assertIsNotNone(rs.live_note_for_link_id(self.link_id, self.main))
        moved = self.tmp / "worktrees" / "rt-next"
        shutil.copytree(self.wt, moved)
        (self.main / ".git" / "worktrees" / "rt-next").mkdir()
        (moved / ".git").write_text(f"gitdir: {(self.main / '.git' / 'worktrees' / 'rt-next').as_posix()}\n")
        _rmtree(self.wt)
        key = str(self.main.resolve())
        stamp, ids = rs._LIVE_IDS[key]
        rs._LIVE_IDS[key] = (stamp - rs.NOTE_RESCAN_SECONDS - 1, ids)
        with mock.patch.object(rs, "live_worktrees", return_value=[moved]):
            found = rs.live_note_for_link_id(self.link_id, self.main)
        self.assertEqual(found[2], moved)

    def test_registry_with_a_mismatched_id_is_ignored(self):
        reg = self.main / ".state" / "note-links"
        reg.mkdir(parents=True)
        (reg / f"{self.link_id}.json").write_text(
            '{"rel": "workstreams/x/other.md", "path": "%s"}' % self.live.as_posix(), encoding="utf-8")
        with mock.patch.object(rs, "live_worktrees", return_value=[]):
            self.assertIsNone(rs.live_note_for_link_id(self.link_id, self.main))

    def test_sensitive_and_hidden_notes_are_never_live(self):
        for bad in ("notes/sensitive/x.md", ".amp/in/x.md", "local/live-notes/a.md", "a/../b.md"):
            self.assertFalse(rs.note_rel_ok(bad), bad)
        self.assertTrue(rs.note_rel_ok(REL))

    def test_git_worktree_list_names_real_worktrees(self):
        if not shutil.which("git"):
            self.skipTest("git missing")
        repo = self.tmp / "repo"
        repo.mkdir()
        run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)  # noqa: E731
        run("init", "-q", "-b", "main")
        (repo / "a.md").write_text("a\n", encoding="utf-8")
        run("add", "a.md")
        run("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
        run("worktree", "add", "-q", str(self.tmp / "wts" / "rt-zzz"), "-b", "task/rt-zzz")
        rs._LIVE_TREES.clear()
        self.assertEqual([t.name for t in REAL_LIVE_WORKTREES(repo)], ["rt-zzz"])


class Mirror(_Vault):
    def mirror(self):
        return rs.mirror_live_note(REL, self.live, self.wt, self.main)

    def test_copy_sits_in_the_vault_with_banner_after_frontmatter(self):
        mrel, created = self.mirror()
        self.assertEqual(mrel, "local/live-notes/" + REL)
        self.assertTrue(created)
        text = (self.main / mrel).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\nstatus: draft\n---\n> [!warning] Live copy\n"), text[:120])
        self.assertIn("(rt-abc)", text)
        self.assertIn(rs.LIVE_NOTE_MARK, text)
        self.assertFalse(self.mirror()[1], "a second click updates the same copy")

    def test_relative_links_still_reach_their_targets(self):
        mrel, _ = self.mirror()
        text = (self.main / mrel).read_text(encoding="utf-8")
        copy_dir = (self.main / mrel).parent
        up = "../../../../"  # local/live-notes/workstreams/example-inbox back to the vault root
        self.assertIn(f"[the context]({up}workstreams/example-inbox/CONTEXT.md)", text)
        self.assertEqual((copy_dir / up / "workstreams/example-inbox/CONTEXT.md").resolve(),
                         (self.main / "workstreams/example-inbox/CONTEXT.md").resolve())
        self.assertIn(f"({up}workstreams/other/plan.md#steps)", text)
        # A worktree-only image is copied beside the copy, so the link is unchanged.
        self.assertIn("![chart](assets/chart.png)", text)
        self.assertTrue((copy_dir / "assets" / "chart.png").is_file())
        self.assertIn("(https://example.com/x)", text)

    def test_link_forms_titles_angles_refs_and_fences(self):
        self.live.write_text(
            '[t](CONTEXT.md "the title") [a](<CONTEXT.md>)\n\n[ref]: CONTEXT.md\n\n'
            '```\n[code](CONTEXT.md)\n```\n', encoding="utf-8")
        text = (self.main / self.mirror()[0]).read_text(encoding="utf-8")
        up = "../../../../workstreams/example-inbox/CONTEXT.md"
        self.assertIn(f'[t]({up} "the title")', text)
        self.assertIn(f"[a](<{up}>)", text)
        self.assertIn(f"[ref]: {up}", text)
        self.assertIn("```\n[code](CONTEXT.md)\n```", text)

    def test_worktree_asset_wins_over_main_and_notes_are_not_copied(self):
        (self.main / "workstreams" / "example-inbox" / "assets").mkdir(parents=True)
        (self.main / "workstreams" / "example-inbox" / "assets" / "chart.png").write_bytes(b"old")
        (self.wt / "workstreams" / "example-inbox" / "new.md").write_text("# new\n", encoding="utf-8")
        self.live.write_text("![c](assets/chart.png) [n](new.md)\n", encoding="utf-8")
        mrel, _ = self.mirror()
        text = (self.main / mrel).read_text(encoding="utf-8")
        self.assertIn("![c](assets/chart.png)", text)
        copy_dir = (self.main / mrel).parent
        self.assertEqual((copy_dir / "assets" / "chart.png").read_bytes(),
                         (self.wt / "workstreams" / "example-inbox" / "assets" / "chart.png").read_bytes())
        self.assertFalse((copy_dir / "new.md").exists(), "an unmarked note would never be pruned")

    def test_byte_order_mark_stays_first(self):
        self.live.write_text("\ufeff---\na: 1\n---\n# x\n", encoding="utf-8")
        text = (self.main / self.mirror()[0]).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("\ufeff---\na: 1\n---\n> [!warning] Live copy"), text[:60])

    def test_copy_shows_what_the_worker_wrote_by_the_click(self):
        self.mirror()
        self.live.write_text("# second draft\n", encoding="utf-8")
        mrel, _ = self.mirror()
        self.assertIn("# second draft", (self.main / mrel).read_text(encoding="utf-8"))

    def test_assets_outside_the_checkout_or_hidden_are_not_copied(self):
        self.live.write_text("![a](../../../../outside.png) ![b](.secret/x.png)\n", encoding="utf-8")
        (self.tmp / "outside.png").write_bytes(b"x")
        (self.wt / "workstreams" / "example-inbox" / ".secret").mkdir()
        (self.wt / "workstreams" / "example-inbox" / ".secret" / "x.png").write_bytes(b"x")
        self.mirror()
        mirror_root = self.main / "local" / "live-notes"
        self.assertEqual(sorted(p.name for p in mirror_root.rglob("*") if p.is_file()),
                         ["2026-12-01-example-review.md"])

    def test_prune_removes_landed_and_old_copies_only(self):
        mrel, _ = self.mirror()
        mine = self.main / "local" / "live-notes" / "workstreams" / "mine.md"
        mine.write_text("# saved by hand\n", encoding="utf-8")
        self.assertEqual(rs.prune_live_mirrors(self.main), [])
        (self.main / REL).write_text("# landed\n", encoding="utf-8")
        removed = rs.prune_live_mirrors(self.main)
        self.assertIn(mrel, removed)
        self.assertFalse((self.main / mrel).exists())
        old = time.time() - 30 * 86400
        os.utime(mine, (old, old))
        rs.prune_live_mirrors(self.main)
        self.assertTrue(mine.is_file(), "an unmarked note is never pruned")
        chart = self.main / "local" / "live-notes" / "workstreams" / "example-inbox" / "assets" / "chart.png"
        os.utime(chart, (old, old))
        rs.prune_live_mirrors(self.main)
        self.assertFalse(chart.exists())


class LinkCommand(_Vault):
    def run_link(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rs.main(["link", *args])
        return code, out.getvalue(), err.getvalue()

    def test_link_from_main_finds_the_worker_note_and_warns(self):
        code, out, err = self.run_link(str(self.live))
        self.assertEqual(code, 0, err)
        self.assertIn(f"/n/{self.link_id}", out)
        self.assertIn("not on main yet", err)
        self.assertIn("rt-abc", err)

    def test_link_by_vault_path_infers_the_one_live_task(self):
        code, out, err = self.run_link(REL)
        self.assertEqual(code, 0, err)
        self.assertIn(REL, out)

    def test_link_to_a_landed_note_does_not_warn(self):
        (self.main / REL).write_text("# landed\n", encoding="utf-8")
        code, out, err = self.run_link(REL)
        self.assertEqual((code, err), (0, ""))

    def test_link_to_nothing_is_refused_with_the_reason(self):
        code, out, err = self.run_link("workstreams/example-inbox/nope.md")
        self.assertEqual(code, 2)
        self.assertIn("not a vault note", err)
        self.assertIn("no live task worktree", err)
        self.assertEqual(out, "")

    def test_old_bridge_gets_a_warning(self):
        with mock.patch.object(rs, "_NOTE_LINK_PROTOCOL", "8"):
            code, _, err = self.run_link(str(self.live))
        self.assertEqual(code, 0)
        self.assertIn("protocol 8", err)


class Bridge(_Vault):
    def setUp(self):
        super().setUp()
        nl._VAULT_ROOT = self.main
        self.addCleanup(setattr, nl, "_VAULT_ROOT", None)
        for name, value in (("open_in_obsidian", True), ("after_open", "opened"), ("key_watch", None),
                            ("dismiss_in_background", None)):
            guard = mock.patch.object(nl, name, return_value=value)
            started = guard.start()
            if name == "open_in_obsidian":
                self.opened = started
            self.addCleanup(guard.stop)
        settle = mock.patch.object(nl, "LIVE_SETTLE_SECONDS", 0)
        settle.start()
        self.addCleanup(settle.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), nl.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, ""

    def test_protocol_is_new_enough(self):
        self.assertGreaterEqual(int(nl.PROTOCOL), rs.LIVE_NOTE_MIN_PROTOCOL)

    def test_live_link_opens_the_copy_inside_the_vault(self):
        code, body = self.get(f"/n/{self.link_id}")
        self.assertEqual(code, 200)
        self.opened.assert_called_once_with("local/live-notes/" + REL)
        self.assertIn("Live copy", body)
        self.assertTrue((self.main / "local" / "live-notes" / REL).is_file())

    def test_long_form_open_also_finds_the_live_note(self):
        code, _ = self.get(f"/open?file={REL}")
        self.assertEqual(code, 200)
        self.opened.assert_called_once_with("local/live-notes/" + REL)

    def test_same_link_opens_main_once_landed(self):
        (self.main / REL).write_text("# landed\n", encoding="utf-8")
        rs._NOTE_IDS.clear()
        code, _ = self.get(f"/n/{self.link_id}")
        self.assertEqual(code, 200)
        self.opened.assert_called_once_with(REL)

    def test_note_in_no_live_task_is_still_404(self):
        self.live.unlink()
        code, _ = self.get(f"/n/{self.link_id}")
        self.assertEqual(code, 404)
        self.opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()

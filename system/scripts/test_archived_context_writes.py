#!/usr/bin/env python3
"""Close-out lines, result cards and owner decisions for a workstream archived before they run.

A worker that archives its own workstream lands first; the close-out line
(dispatch.record_closeout) and the result card (owner_tabs.write_latest_results)
are written on main afterwards. Gitignored leftovers kept the old folder alive,
so both made a stub CONTEXT.md at the old path (example-tv, example-wifi,
2026-11-22, rt-00000000021b). They now write into the archived CONTEXT.md.
The owner-decision recorder (dispatch.record_decision, used by `decide` and
record-only steers) made the same stub at example-tv (cad1669,
rt-00000000020e) and now takes the same path.
Hermetic: a temp folder, no git, no cmux.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import dispatch  # noqa: E402
import owner_tabs  # noqa: E402

TASK = {"id": "rt-000000000205", "workstream": "example-tv", "worker_id": "w", "worktree": "/x", "tab_title": "Worker 1"}


class ArchivedContextTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.ws = self.root / "workstreams"
        (self.ws / "example-tv" / "private").mkdir(parents=True)   # gitignored leftover
        (self.ws / "example-tv" / "private" / "asks.md").write_text("x\n")
        self.archived = self.ws / "_archive" / "example-tv"
        self.archived.mkdir(parents=True)
        (self.archived / "CONTEXT.md").write_text("# Example TV\n\nStatus: Done\n", encoding="utf-8")

    def test_closeout_goes_to_the_archived_context(self) -> None:
        out = dispatch.record_closeout(dict(TASK), "done", "archived it", "thread", self.root)
        self.assertTrue(out["recorded"], out)
        self.assertFalse((self.ws / "example-tv" / "CONTEXT.md").exists(), "no stub at the old path")
        self.assertIn("archived it", (self.archived / "CONTEXT.md").read_text(encoding="utf-8"))

    def test_result_card_goes_to_the_archived_context(self) -> None:
        out = owner_tabs.write_latest_results(self.root, "example-tv", TASK["id"], "card text")
        self.assertTrue(out["written"], out)
        self.assertFalse((self.ws / "example-tv" / "CONTEXT.md").exists())
        text = (self.archived / "CONTEXT.md").read_text(encoding="utf-8")
        self.assertIn("card text", text)
        self.assertIn("Status: Done", text)

    def test_live_context_still_wins(self) -> None:
        (self.ws / "example-tv" / "CONTEXT.md").write_text("# Example TV\n", encoding="utf-8")
        self.assertEqual(owner_tabs.workstream_context_rel(self.root, "example-tv"), "workstreams/example-tv/CONTEXT.md")

    def test_dated_archive_name_and_newest_wins(self) -> None:
        dated = self.ws / "_archive" / "example-tv-2026-11-21"
        dated.mkdir()
        (dated / "CONTEXT.md").write_text("# newer\n", encoding="utf-8")
        old = time.time() - 86400
        os.utime(self.archived / "CONTEXT.md", (old, old))
        self.assertEqual(owner_tabs.workstream_context_rel(self.root, "example-tv"),
                         "workstreams/_archive/example-tv-2026-11-21/CONTEXT.md")

    def test_unrelated_prefix_is_not_matched(self) -> None:
        (self.archived / "CONTEXT.md").unlink()
        other = self.ws / "_archive" / "example-tv-remote"
        other.mkdir()
        (other / "CONTEXT.md").write_text("# other\n", encoding="utf-8")
        self.assertEqual(owner_tabs.workstream_context_rel(self.root, "example-tv"), "workstreams/example-tv/CONTEXT.md")

    def test_decision_goes_to_the_archived_context(self) -> None:
        # cad1669: a record-only steer on a done example-tv row made a stub at the old path.
        out = dispatch.record_decision(dict(TASK), "nothing more needed", self.root, "the owner via cos steer")
        self.assertTrue(out["recorded"], out)
        self.assertEqual(out["rel"], "workstreams/_archive/example-tv/CONTEXT.md")
        self.assertFalse((self.ws / "example-tv" / "CONTEXT.md").exists(), "no stub at the old path")
        text = (self.archived / "CONTEXT.md").read_text(encoding="utf-8")
        self.assertIn(f"{dispatch.DECISION_HEADING}\n", text)
        self.assertIn("the owner via cos steer: nothing more needed", text)
        self.assertIn("Status: Done", text)
        again = dispatch.record_decision(dict(TASK), "nothing more needed", self.root, "the owner via cos steer")
        self.assertFalse(again["recorded"])
        self.assertEqual(again["reason"], "already recorded")

    def test_decision_never_creates_the_old_folder(self) -> None:
        for leftover in sorted((self.ws / "example-tv").rglob("*"), reverse=True):
            leftover.unlink() if leftover.is_file() else leftover.rmdir()
        (self.ws / "example-tv").rmdir()
        self.assertTrue(dispatch.record_decision(dict(TASK), "ack", self.root)["recorded"])
        self.assertFalse((self.ws / "example-tv").exists())
        out = dispatch.record_decision({**TASK, "workstream": "never-made"}, "ack", self.root)
        self.assertFalse(out["recorded"])
        self.assertFalse((self.ws / "never-made").exists())

    def test_ruling_checks_and_commits_the_archived_path(self) -> None:
        from unittest import mock
        seen: dict[str, object] = {}
        ok_proc = mock.Mock(returncode=0, stdout='{"id": "rt-000000000205", "status": "done"}\n', stderr="")
        with mock.patch.object(dispatch, "REPO_ROOT", self.root), \
                mock.patch.object(dispatch.subprocess, "run", return_value=ok_proc), \
                mock.patch.object(owner_tabs, "sandbox_reaching_main", return_value=False), \
                mock.patch.object(owner_tabs, "dirty_by_others", side_effect=lambda root, rel: seen.setdefault("dirty", rel) and False), \
                mock.patch.object(owner_tabs, "commit_written_paths",
                                  side_effect=lambda root, rels, msg: seen.update(commit=rels, msg=msg) or {"committed": True}):
            ok, _ledger, context = dispatch.record_ruling(dict(TASK), "hold it", "the owner via cos steer")
        self.assertTrue(ok)
        self.assertTrue(context["recorded"] and context["committed"], context)
        rel = "workstreams/_archive/example-tv/CONTEXT.md"
        self.assertEqual(seen["dirty"], rel)
        self.assertEqual(seen["commit"], [rel])
        self.assertIn(rel, str(seen["msg"]))
        self.assertFalse((self.ws / "example-tv" / "CONTEXT.md").exists())

    def test_no_archive_keeps_the_old_behavior(self) -> None:
        self.assertEqual(owner_tabs.workstream_context_rel(self.root, "fresh"), "workstreams/fresh/CONTEXT.md")
        (self.ws / "fresh").mkdir()
        out = dispatch.record_closeout({**TASK, "workstream": "fresh"}, "done", "new one", "thread", self.root)
        self.assertTrue(out["recorded"])
        self.assertTrue((self.ws / "fresh" / "CONTEXT.md").exists())


if __name__ == "__main__":
    unittest.main()

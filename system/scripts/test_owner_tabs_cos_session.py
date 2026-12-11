#!/usr/bin/env python3
"""owner_tabs.registered_cos_session (rt-7ba64c748b09).

The CoS Claude Code runs in a hand-started wmux pane, so the session store binds no session to
its tab and cos_tab returned thread_id "". The sweep never checked CoS for a usage limit: CoS once hit
one and nothing noticed. cos_tab now takes the registration's session id when
that session's transcript changed in the last 12 hours. Nothing reaches a live tab.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("owner_tabs", HERE / "owner_tabs.py")
owner_tabs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(owner_tabs)

SID = "12345678-90ab-4cde-8f01-23456789abcd"


class RegisteredCosSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cos-session-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        folder = self.tmp / "projects" / "C--Users-x-Development"
        folder.mkdir(parents=True)
        self.transcript = folder / f"{SID}.jsonl"
        self.transcript.write_text("{}\n", encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp), "OWNER_TABS_SKIP_SCREEN": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_fresh_registered_transcript_names_the_session(self) -> None:
        self.assertEqual(owner_tabs.registered_cos_session({"agent": "claude", "session_id": SID}), SID)

    def test_a_stale_transcript_an_amp_registration_or_a_bad_id_names_none(self) -> None:
        old = time.time() - 13 * 3600
        os.utime(self.transcript, (old, old))
        self.assertEqual(owner_tabs.registered_cos_session({"agent": "claude", "session_id": SID}), "")
        os.utime(self.transcript, None)
        self.assertEqual(owner_tabs.registered_cos_session({"agent": "amp", "session_id": SID}), "")
        self.assertEqual(owner_tabs.registered_cos_session({"agent": "claude", "session_id": "../x"}), "")
        self.assertEqual(owner_tabs.registered_cos_session({"agent": "claude",
                                                            "session_id": "00000000-0000-0000-0000-000000000000"}), "")

    def test_cos_tab_found_by_title_carries_the_registered_session(self) -> None:
        reg = {"workspace_id": "ws-gone", "agent": "claude", "session_id": SID}
        tabs = [{"id": "ws-new", "ref": "workspace:715", "title": "🧭 CoS"}]
        with mock.patch.object(owner_tabs, "read_registration", lambda: reg):
            found = owner_tabs.cos_tab(tabs, {})
        self.assertEqual((found["ref"], found["thread_id"], found.get("thread_source")),
                         ("workspace:715", SID, "registration"))

    def test_a_bound_session_wins_over_the_registration(self) -> None:
        reg = {"workspace_id": "ws-gone", "agent": "claude", "session_id": SID}
        tabs = [{"id": "ws-new", "ref": "workspace:715", "title": "🧭 CoS"}]
        other = "11111111-2222-3333-4444-555555555555"
        bound = {"WS-NEW": {"agent": "claude", "thread_id": other, "workspace_id": "ws-new"}}
        with mock.patch.object(owner_tabs, "read_registration", lambda: reg):
            found = owner_tabs.cos_tab(tabs, bound)
        self.assertEqual(found["thread_id"], other)
        self.assertNotIn("thread_source", found)



class OwnTabTargetTests(unittest.TestCase):
    """claim-cos from inside CoS after wmux gave its tab a new id ("no open tab")."""
    TABS = [{"ref": "workspace:715", "id": "ws-558e3352", "title": "🧭 CoS"},
            {"ref": "workspace:816", "id": "ws-aaaa", "title": "📊 Switchboard Maintenance"}]

    def test_a_live_id_is_kept(self) -> None:
        self.assertEqual(owner_tabs.own_tab_target(self.TABS, "ws-aaaa"), "ws-aaaa")

    def test_a_stale_id_falls_back_to_the_one_cos_titled_tab(self) -> None:
        self.assertEqual(owner_tabs.own_tab_target(self.TABS, "ws-9fe45428"), "workspace:715")

    def test_no_or_several_cos_tabs_keep_the_stale_id(self) -> None:
        two = self.TABS + [{"ref": "workspace:9", "id": "ws-b", "title": "🧭 CoS"}]
        self.assertEqual(owner_tabs.own_tab_target(two, "ws-9fe45428"), "ws-9fe45428")
        self.assertEqual(owner_tabs.own_tab_target(self.TABS[1:], "ws-9fe45428"), "ws-9fe45428")


if __name__ == "__main__":
    unittest.main()

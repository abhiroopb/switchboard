#!/usr/bin/env python3
"""No 127.0.0.1 bridge link reaches the owner, on any surface.

At 1:13 PM PT, after rt-000000000219 moved links to
obsidian.localhost, `python3 system/scripts/review_surface.py link
workstreams/switchboard-maintenance/2026-11-29-obsidian-compare-links.md` in the CoS
tab still printed `[Open in Obsidian](http://127.0.0.1:7472/n/c8667c53c2)`, and
that task's own done report carried 127.0.0.1 note lines. Cause: while the live
bridge still spoke protocol 6 (the scheduled task replaces it within 10 minutes),
note_link_public_host fell back to 127.0.0.1.

Pinned here:
1. Every bridge link names obsidian.localhost whatever protocol the probed bridge
   speaks (1, 6, 7, or unprobed): review_link, report_text, compare links, and
   the `review_surface.py link` command itself.
2. A probe that finds an older bridge starts main's note-links.py ensure once,
   never in a test sandbox or with SWITCHBOARD_NOTE_LINK_UPGRADE=off.
3. owner_safe_links rewrites a loopback bridge link (/n/, /c/, /open?) anywhere in
   a report, a draft block, a result card (owner_tabs.build_card) and a parked
   CoS outbox line (cos_outbox.spill), and leaves other local servers alone.

Each fails on the pre-fix code: (1) the protocol 6 render named 127.0.0.1; (2) no
upgrade ran; (3) a stored 127.0.0.1 link in prose or a card passed through.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cos_outbox  # noqa: E402
import owner_tabs  # noqa: E402
import review_surface as rs  # noqa: E402

NOTE = "workstreams/switchboard-maintenance/2026-11-29-obsidian-compare-links.md"
LOOPBACK = ("127.0.0.1", "localhost")


class _HttpMode(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"SWITCHBOARD_NOTE_LINK": "http", "SWITCHBOARD_TEST_SANDBOX": "1"})
        env.start()
        self.addCleanup(env.stop)
        for name, value in (("_NOTE_LINK_PROTOCOL", None), ("_NOTE_LINK_UP", None)):
            guard = mock.patch.object(rs, name, value)
            guard.start()
            self.addCleanup(guard.stop)

    def assertNoLoopback(self, text: str):
        for host in LOOPBACK:
            self.assertNotIn(f"http://{host}:", text)


class EveryProtocolRendersObsidianLocalhost(_HttpMode):
    def test_note_links_on_every_protocol(self):
        for protocol in (None, "1", "6", "7"):
            with self.subTest(protocol=protocol), mock.patch.object(rs, "_NOTE_LINK_PROTOCOL", protocol):
                url = rs.http_note_url(NOTE)
                self.assertTrue(url.startswith("http://obsidian.localhost:7472/"), url)
                rendered = rs.review_link(rs.obsidian_uri(NOTE))
                self.assertIn("[Open in Obsidian](http://obsidian.localhost:7472/", rendered)
                self.assertNoLoopback(rendered)
                self.assertNoLoopback(rs.report_text("Done.", review_url=rs.obsidian_uri(NOTE)))

    def test_compare_links_on_an_older_bridge(self):
        with mock.patch.object(rs, "_NOTE_LINK_PROTOCOL", "6"):
            url = rs.http_compare_url("workstreams/x/assets/compare/2026-11-29-x.html")
        self.assertRegex(url, r"^http://obsidian\.localhost:7472/c/[0-9a-f]{10}$")

    def test_the_link_command_prints_obsidian_localhost(self):
        # The exact command the owner ran from CoS, in http mode with no probe, on a vault of its own.
        vault = tempfile.TemporaryDirectory()
        self.addCleanup(vault.cleanup)
        note = Path(vault.name) / NOTE
        note.parent.mkdir(parents=True)
        note.write_text("# note", encoding="utf-8")
        env = {**os.environ, "SWITCHBOARD_NOTE_LINK": "http", "SWITCHBOARD_TEST_SANDBOX": "1",
               "SWITCHBOARD_VAULT_ROOT": str(Path(vault.name).resolve())}
        out = subprocess.run([sys.executable, str(HERE / "review_surface.py"), "link", NOTE],
                             capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(f"[Open in Obsidian](http://obsidian.localhost:7472/n/{rs.note_link_id(NOTE)})", out.stdout)
        self.assertNoLoopback(out.stdout)


class OlderBridgeIsUpgraded(_HttpMode):
    def _probe(self, protocol: str, env: dict[str, str]):
        resp = mock.Mock(status=200)
        resp.getheader.return_value = protocol
        conn = mock.Mock()
        conn.getresponse.return_value = resp
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(rs, "_BRIDGE_UPGRADE_STARTED", False), \
                mock.patch("http.client.HTTPConnection", return_value=conn), \
                mock.patch("subprocess.Popen") as popen:
            self.assertTrue(rs.note_link_server_up())
            rs._NOTE_LINK_UP = None  # a second probe in the same process
            rs.note_link_server_up()
        return popen

    def test_a_protocol_6_bridge_starts_ensure_once(self):
        popen = self._probe("6", {"SWITCHBOARD_TEST_SANDBOX": ""})
        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        self.assertTrue(cmd[1].replace("\\", "/").endswith("system/scripts/mux/note-links.py"), cmd)
        self.assertEqual(cmd[2:4], ["ensure", "--port"])
        self.assertTrue(str(rs.vault_root()) in cmd[1], "main's copy, never a worktree's")
        self.assertTrue(rs.http_note_url(NOTE).startswith("http://obsidian.localhost:"))

    def test_a_current_bridge_starts_nothing(self):
        self._probe("7", {"SWITCHBOARD_TEST_SANDBOX": ""}).assert_not_called()

    def test_sandbox_and_kill_switch_start_nothing(self):
        self._probe("6", {"SWITCHBOARD_TEST_SANDBOX": "1"}).assert_not_called()
        self._probe("6", {"SWITCHBOARD_TEST_SANDBOX": "", "SWITCHBOARD_NOTE_LINK_UPGRADE": "off"}).assert_not_called()


class FormattersScrubLoopbackLinks(_HttpMode):
    OLD = ("Done. Note: [Open in Obsidian](http://127.0.0.1:7472/n/c8667c53c2), page "
           "http://localhost:7472/c/0123456789 and http://127.0.0.1:7472/open?file=a.md.")

    def test_owner_safe_links(self):
        out = rs.owner_safe_links(self.OLD)
        self.assertNoLoopback(out)
        self.assertIn("http://obsidian.localhost:7472/n/c8667c53c2", out)
        self.assertIn("http://obsidian.localhost:7472/open?file=a.md", out)
        # Other local servers keep their host: the board and DevTools are not the bridge.
        for other in ("http://127.0.0.1:7471/", "http://127.0.0.1:9222/json/version"):
            self.assertEqual(rs.owner_safe_links(other), other)

    def test_report_text_prose_and_draft_block(self):
        text = self.OLD + "\n```\nSee http://127.0.0.1:7472/n/c8667c53c2\n```"
        out = rs.report_text(text)
        self.assertNoLoopback(out)
        self.assertEqual(rs.report_text(out), out)

    def test_result_card(self):
        card = owner_tabs.build_card({"id": "rt-x"}, "done", self.OLD)
        self.assertNoLoopback(card)

    def test_parked_outbox_line(self):
        self.assertNoLoopback(cos_outbox.spill({"key": "k", "line": self.OLD}))


if __name__ == "__main__":
    unittest.main()

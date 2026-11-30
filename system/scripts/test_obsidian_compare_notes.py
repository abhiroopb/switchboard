#!/usr/bin/env python3
"""Compare pages open in Obsidian, and no link names 127.0.0.1.

A compare page once opened in a narrow wmux browser split as unreadable
thumbnails, and links named 127.0.0.1 instead of opening Obsidian.

What changed and what these tests pin:

1. image_compare.py build writes an Obsidian compare note beside every page
   (same folder and name, .md): one heading per group, a table with one column
   per image, each image a vault-path wikilink embed Obsidian renders with no
   plugin. ``image_compare.py note`` writes one for a page built before.
2. A compare-page link (file:// or a bridge /c/ link, either host) becomes the
   note's obsidian:// pointer once Obsidian can open the note: on main, or in a
   report that lands its branch first. A page in .amp/in/artifacts (a folder
   Obsidian ignores) keeps its page link.
3. Rendered bridge links name obsidian.localhost, never 127.0.0.1, unless the
   probed bridge is too old to accept that Host. Old 127.0.0.1 links still parse
   and re-render stably.
4. The bridge accepts Host obsidian.localhost, and a /c/ link whose page has a
   note on main opens the note in Obsidian instead of serving the page.

Wrong impls these catch: a build with no note; an embed by absolute Windows
path or with a wikilink-breaking name; a link to a note Obsidian cannot open
(not landed, or in a hidden folder); a stale 127.0.0.1 host in a fresh render;
a render that is not stable over a stored 127.0.0.1 suffix; a bridge that
refuses obsidian.localhost or still serves the page when a note exists.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import image_compare  # noqa: E402
import review_surface as rs  # noqa: E402

spec = importlib.util.spec_from_file_location("note_links_obs", HERE / "mux" / "note-links.py")
nl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nl)

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


class _Vault(unittest.TestCase):
    """Main checkout at tmp/vault and a task worktree outside it, as on Windows."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="obscmp-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.main = self.tmp / "vault"
        self.wt = self.tmp / "worktrees" / "rt-abc"
        (self.main / ".git" / "worktrees" / "rt-abc").mkdir(parents=True)
        self.wt.mkdir(parents=True)
        (self.wt / ".git").write_text(f"gitdir: {(self.main / '.git' / 'worktrees' / 'rt-abc').as_posix()}\n")
        env = {"SWITCHBOARD_VAULT_ROOT": str(self.main), "SWITCHBOARD_COMPARE_ROOT": str(self.wt),
               "SWITCHBOARD_WORKTREES_DIR": str(self.tmp / "worktrees"), "SWITCHBOARD_NOTE_LINK": "http",
               "SWITCHBOARD_VAULT_NAME": "switchboard", "IMAGE_COMPARE_OPEN_DISABLED": "1"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        for cache in (rs._COMPARE_IDS, rs._COMPARE_IDS_SCANNED, rs._NOTE_IDS, rs._NOTE_IDS_SCANNED):
            cache.clear()
        proto = mock.patch.object(rs, "_NOTE_LINK_PROTOCOL", None)
        proto.start()
        self.addCleanup(proto.stop)

    def img(self, rel: str, root: Path | None = None) -> Path:
        path = (root or self.wt) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(PNG)
        return path

    def build(self, slug: str = "boots-compare", workstream: str = "boots") -> dict:
        a = self.img(f"workstreams/{workstream}/assets/shots/official-01.png")
        b = self.img(f"workstreams/{workstream}/assets/shots/after-01.png")
        c = self.img(f"workstreams/{workstream}/assets/shots/player.png")
        page = image_compare.page_from_spec({
            "title": "Design pass", "subtitle": "Before and after", "slug": slug, "workstream": workstream,
            "caveats": ["Compare layout, not content."],
            "groups": [{"name": "Home", "images": [{"path": str(a), "label": "Official"},
                                                  {"path": str(b), "label": "After", "caveat": "new nav"}]}],
            "images": [{"path": str(c), "label": "Player"}]})
        return image_compare.build(page)

    def land(self, res: dict) -> Path:
        """Copy the worktree's files to main, as dispatch.py finish does."""
        for src in self.wt.rglob("*"):
            if src.is_file() and ".git" not in src.parts:
                dst = self.main / src.relative_to(self.wt)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(src, dst)
        return Path(res["main_note"])


class BuildWritesTheNote(_Vault):
    def test_note_sits_beside_the_page_with_vault_path_embeds(self):
        res = self.build()
        note = Path(res["note"])
        self.assertEqual(note, Path(res["path"]).with_suffix(".md"))
        text = note.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\ntype: image-compare\n"))
        self.assertIn("# Design pass", text)
        self.assertIn("> [!note] Read first\n> - Compare layout, not content.", text)
        # One table row of embeds for the group, by vault-relative path.
        self.assertIn("| Official | After |", text)
        self.assertIn("| ![[workstreams/boots/assets/shots/official-01.png]] | "
                      "![[workstreams/boots/assets/shots/after-01.png]] |", text)
        self.assertIn("| new nav |", text)
        self.assertIn("![[workstreams/boots/assets/shots/player.png]]", text)
        self.assertNotIn(str(self.wt), text.split("## Each image")[0])
        self.assertNotIn("\\", text.split("## Each image")[0])

    def test_links_before_and_after_landing(self):
        res = self.build()
        uri = "obsidian://open?vault=switchboard&file=workstreams/boots/assets/compare/" + Path(res["path"]).stem
        self.assertEqual(res["obsidian_uri"], uri)
        # The note is where the page lands, so main_link names it now...
        self.assertEqual(res["main_link"], f"[Compare 3 images]({uri})")
        # ...but before landing Obsidian cannot open it: the link is the bridge page.
        self.assertRegex(res["url"], r"^http://obsidian\.localhost:7472/c/[0-9a-f]{10}$")
        self.land(res)
        again = self.build()
        # On main, link is the form this surface clicks (wmux: the bridge /n/ link); main_link stays obsidian://.
        self.assertRegex(again["url"], r"^http://obsidian\.localhost:7472/n/[0-9a-f]{10}$")
        self.assertEqual(rs.click_url_note(again["url"]), rs.obsidian_note_path(uri))
        self.assertEqual(again["main_link"], f"[Compare 3 images]({uri})")

    def test_dot_folder_images_embed_by_file_path(self):
        hidden = self.img(".amp/in/rt-abc/shot.png", self.main)
        res = image_compare.build(image_compare.page_from_spec(
            {"title": "Hidden", "workstream": "boots", "images": [{"path": str(hidden)}]}))
        text = Path(res["note"]).read_text(encoding="utf-8")
        self.assertNotIn("![[.amp", text)
        self.assertIn("](file:///", text)

    def test_a_name_a_wikilink_cannot_carry_gets_a_relative_embed(self):
        odd = self.img("workstreams/boots/assets/shots/take #1 [final].png")
        res = image_compare.build(image_compare.page_from_spec(
            {"title": "Odd", "workstream": "boots", "images": [{"path": str(odd)}]}))
        text = Path(res["note"]).read_text(encoding="utf-8")
        self.assertIn("![](../shots/take%20%231%20%5Bfinal%5D.png)", text)
        self.assertNotIn("![[", text)

    def test_hidden_folder_page_has_no_obsidian_link(self):
        res = image_compare.build(image_compare.page_from_spec(
            {"title": "Loose", "images": [{"path": str(self.img("x/a.png"))}]}))
        self.assertIn("/.amp/in/artifacts/compare/", Path(res["path"]).as_posix())
        self.assertEqual(res["obsidian_uri"], "")
        self.assertNotIn("obsidian://", res["main_link"])


class NoteFromExistingPage(_Vault):
    def test_note_command_rebuilds_the_same_note_from_the_html(self):
        res = self.build()
        note = Path(res["note"])
        first = note.read_text(encoding="utf-8")
        note.unlink()
        self.assertEqual(image_compare.main(["note", res["path"]]), 0)
        rebuilt = note.read_text(encoding="utf-8")
        body = lambda t: t.split("\n---\n", 1)[1]  # noqa: E731 - frontmatter dates may differ
        self.assertEqual(body(rebuilt), body(first))

    def test_note_command_keeps_an_existing_note_and_skips_other_html(self):
        res = self.build()
        note = Path(res["note"])
        note.write_text("hand edited", encoding="utf-8")
        out = image_compare.note_for_page(Path(res["path"]))
        self.assertFalse(out["written"])
        self.assertEqual(note.read_text(encoding="utf-8"), "hand edited")
        other = self.wt / "workstreams/boots/assets/compare/other.html"
        other.write_text("<html><body>not a compare page</body></html>", encoding="utf-8")
        self.assertEqual(image_compare.note_for_page(other)["reason"], "not an image_compare page")


class ReportLinksNameTheNote(_Vault):
    def test_landing_report_turns_an_old_bridge_link_into_the_note(self):
        res = self.build()
        link_id = res["url"].rsplit("/", 1)[-1]
        text = f"Design page: [Example App vs official](http://127.0.0.1:7472/c/{link_id})."
        out = rs.report_text(text, link_mode="landing", task_id="rt-abc")
        self.assertNotIn("127.0.0.1", out)
        self.assertIn("Design page: Example App vs official.", out)
        self.assertIn(f"[obsidian:// link]({res['obsidian_uri']})", out)
        self.assertIn("[Open in Obsidian](http://obsidian.localhost:7472/n/", out)
        self.assertEqual(rs.report_text(out, link_mode="landing", task_id="rt-abc"), out)
        self.assertTrue(rs.has_compare_link(out))

    def test_resolve_mode_keeps_the_page_link_until_the_note_lands(self):
        res = self.build()
        link_id = res["url"].rsplit("/", 1)[-1]
        out = rs.report_text(f"[Page](http://127.0.0.1:7472/c/{link_id})")
        self.assertIn(f"[Page](http://obsidian.localhost:7472/c/{link_id})", out)
        self.land(res)
        out = rs.report_text(f"[Page](http://127.0.0.1:7472/c/{link_id})")
        self.assertIn(f"[obsidian:// link]({res['obsidian_uri']})", out)

    def test_main_link_before_landing_falls_back_to_the_page(self):
        # A worker question or blocked report renders in resolve mode before the
        # branch lands: an obsidian:// note link there would open nothing.
        res = self.build()
        out = rs.report_text(f"Pick one: {res['main_link']}")
        self.assertNotIn("obsidian://", out)
        self.assertRegex(out, r"http://obsidian\.localhost:7472/c/[0-9a-f]{10}")
        landing = rs.report_text(f"Pick one: {res['main_link']}", link_mode="landing", task_id="rt-abc")
        self.assertIn(f"[obsidian:// link]({res['obsidian_uri']})", landing)
        self.land(res)
        self.assertIn(f"[obsidian:// link]({res['obsidian_uri']})", rs.report_text(f"Pick one: {res['main_link']}"))

    def test_open_report_pages_opens_the_page_beside_a_note_link(self):
        res = self.build()
        self.land(res)
        out = rs.report_text(f"See {res['main_link']}", link_mode="landing")
        with mock.patch.object(image_compare, "open_page", return_value={"opened": True}) as op:
            image_compare.open_report_pages(out)
        self.assertEqual([Path(c.args[0]) for c in op.call_args_list], [Path(res["main_path"])])

    def test_file_link_to_a_landed_page_becomes_the_note_in_every_mode(self):
        res = self.build()
        self.land(res)
        for mode in ("file", "http"):
            os.environ["SWITCHBOARD_NOTE_LINK"] = mode
            out = rs.report_text(f"See [it]({image_compare.file_url(Path(res['main_path']))})")
            self.assertIn(f"[obsidian:// link]({res['obsidian_uri']})", out, mode)


class RenderedHost(unittest.TestCase):
    NOTE = "workstreams/switchboard-maintenance/CONTEXT.md"

    def setUp(self):
        patch = mock.patch.dict(os.environ, {"SWITCHBOARD_NOTE_LINK": "http"})
        patch.start()
        self.addCleanup(patch.stop)

    def test_links_name_obsidian_localhost(self):
        with mock.patch.object(rs, "_NOTE_LINK_PROTOCOL", "7"):
            self.assertTrue(rs.http_note_url(self.NOTE).startswith("http://obsidian.localhost:7472/n/"))
            out = rs.report_text("Done", review_url=rs.obsidian_uri(self.NOTE))
            self.assertNotIn("127.0.0.1", out)

    def test_an_older_bridge_still_gets_the_obsidian_localhost_link(self):
        # rt-000000000220: the old 127.0.0.1 fallback reached the owner; an older
        # bridge is upgraded on the spot instead (test_no_loopback_links).
        with mock.patch.object(rs, "_NOTE_LINK_PROTOCOL", "6"):
            self.assertTrue(rs.http_note_url(self.NOTE).startswith("http://obsidian.localhost:7472/n/"))

    def test_a_stored_127_suffix_rerenders_to_the_new_host_stably(self):
        old = (f"Done\n{self.NOTE}\n[Open in Obsidian](http://127.0.0.1:7472/n/{rs.note_link_id(self.NOTE)}) · "
               f"[obsidian:// link]({rs.obsidian_uri(self.NOTE)})")
        with mock.patch.object(rs, "_NOTE_LINK_PROTOCOL", "7"):
            once = rs.report_text(old)
            self.assertNotIn("127.0.0.1", once)
            self.assertEqual(once.count("Open in Obsidian"), 1)
            self.assertEqual(rs.report_text(once), once)

    def test_every_host_parses_back_to_the_note(self):
        for host in ("obsidian.localhost", "127.0.0.1", "localhost"):
            url = f"http://{host}:7472/open?file={self.NOTE}"
            self.assertEqual(rs.http_url_note(url), self.NOTE, host)
        self.assertIsNone(rs.http_url_note(f"http://evil.example:7472/open?file={self.NOTE}"))


class BridgeOpensTheNote(_Vault):
    def setUp(self):
        super().setUp()
        nl._VAULT_ROOT = self.main
        self.addCleanup(setattr, nl, "_VAULT_ROOT", None)
        self.opened: list[str] = []
        guards = (mock.patch.object(nl, "open_in_obsidian", side_effect=lambda rel: self.opened.append(rel) or True),
                  mock.patch.object(nl, "after_open", return_value="opened"),
                  mock.patch.object(nl, "dismiss_in_background", return_value=None))
        for guard in guards:
            guard.start()
            self.addCleanup(guard.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), nl.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def get(self, path: str, host: str = "obsidian.localhost"):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None

        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers={"Host": f"{host}:{self.port}"})
        try:
            with urllib.request.build_opener(NoRedirect).open(req, timeout=10) as resp:
                return resp.status, resp.read().decode(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, "", dict(exc.headers)

    def test_accepts_obsidian_localhost_and_refuses_other_hosts(self):
        self.assertEqual(self.get("/health")[0], 200)
        self.assertGreaterEqual(int(self.get("/health")[2].get(nl.PROTOCOL_HEADER)), 7)
        self.assertEqual(self.get("/health", host="evil.example")[0], 403)

    def test_compare_link_with_a_landed_note_opens_obsidian(self):
        res = self.build()
        link_id = res["url"].rsplit("/", 1)[-1]
        # Not landed: the page is served as before.
        code, body, _ = self.get(f"/c/{link_id}")
        self.assertEqual(code, 200)
        self.assertIn("<article>", body)
        self.assertEqual(self.opened, [])
        self.land(res)
        code, _, headers = self.get(f"/c/{link_id}")
        self.assertEqual(code, 303)
        rel_note = "workstreams/boots/assets/compare/" + Path(res["note"]).name
        self.assertEqual(self.opened, [rel_note])
        self.assertTrue(headers["Location"].startswith("/view?file="))


if __name__ == "__main__":
    unittest.main()

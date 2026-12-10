"""mux/note-links.py serves only vault notes."""
import importlib.util
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("note_links", HERE / "mux" / "note-links.py")
nl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nl)


class NoteLinksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        (root / "workstreams" / "demo").mkdir(parents=True)
        (root / "workstreams" / "demo" / "note.md").write_text("# Hello <b>\n", encoding="utf-8")
        (root / ".git").mkdir()
        (root / ".git" / "config.md").write_text("secret", encoding="utf-8")
        (root / ".amp" / "worktrees" / "t").mkdir(parents=True)
        (root / ".amp" / "worktrees" / "t" / "x.md").write_text("wt", encoding="utf-8")
        (root / "data.json").write_text("{}", encoding="utf-8")
        nl._VAULT_ROOT = root
        nl._REFUSALS_LOGGED.clear()
        # No test reaches the real Obsidian: an unpatched open launched it and,
        # since rt-00000000022f, raised it over the owner's window. Tests that
        # check the call patch open_in_obsidian again on top of this.
        # dismiss_in_background is patched too: no test reaches the live wmux.
        for name, value in (("open_in_obsidian", True), ("after_open", "opened"), ("key_watch", None),
                            ("dismiss_in_background", None)):
            guard = mock.patch.object(nl, name, return_value=value)
            guard.start()
            self.addCleanup(guard.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), nl.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        nl._VAULT_ROOT = None
        self.tmp.cleanup()

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, ""

    def test_view_serves_escaped_note(self):
        code, body = self.get("/view?file=workstreams/demo/note.md")
        self.assertEqual(code, 200)
        self.assertIn("# Hello &lt;b&gt;", body)

    def test_open_launches_obsidian_uri(self):
        with mock.patch.object(nl, "open_in_obsidian", return_value=True) as opened:
            code, body = self.get("/open?file=workstreams/demo/note")
        self.assertEqual(code, 200)
        opened.assert_called_once_with("workstreams/demo/note.md")
        self.assertIn("Opened in Obsidian", body)

    def test_opened_page_is_small_and_failure_shows_the_note(self):
        import review_surface as rs

        with mock.patch.object(nl, "after_open", return_value="front") as after, mock.patch.object(nl, "log") as log:
            body = self.get("/open?file=workstreams/demo/note.md")[1]
        self.assertIn("<title>Opened in Obsidian: note</title>", body)
        self.assertIn("<h3>Opened in Obsidian</h3><p><b>note</b></p>", body)
        self.assertIn(f'<a href="/n/{rs.note_link_id("workstreams/demo/note.md")}">Open it in Obsidian again</a>', body)
        self.assertIn("<details><summary>Show the note here</summary><pre># Hello &lt;b&gt;", body)
        log.assert_called_once()
        self.assertRegex(log.call_args[0][0], r"^open workstreams/demo/note.md: front( after \d+ ms)?$")
        self.assertEqual(after.call_args[0][0], "workstreams/demo/note.md")
        with mock.patch.object(nl, "open_in_obsidian", return_value=False),                 mock.patch.object(nl, "after_open") as after, mock.patch.object(nl, "log") as log:
            body = self.get("/open?file=workstreams/demo/note.md")[1]
        self.assertIn("Obsidian did not open; the note is below.", body)
        self.assertNotIn("<details>", body)
        self.assertIn("# Hello &lt;b&gt;", body)
        log.assert_called_once_with("open workstreams/demo/note.md: failed")
        after.assert_not_called()

    def test_open_redirects_to_view_so_a_reload_never_reopens(self):
        req = urllib.request.Request(self.base + "/n/" + __import__("review_surface").note_link_id("workstreams/demo/note.md"))

        class NoFollow(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None

        with mock.patch.object(nl, "open_in_obsidian", return_value=True) as opened:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.build_opener(NoFollow).open(req, timeout=10)
            self.assertEqual(caught.exception.code, 303)
            location = caught.exception.headers["Location"]
            self.assertRegex(location, r"^/view\?file=workstreams/demo/note\.md&opened=1&k=[0-9a-f]{12}$")
            self.assertEqual(self.get(location)[0], 200)
            key = location.rsplit("k=", 1)[1]
            nl.dismiss_in_background.assert_called_once_with(key, "workstreams/demo/note.md")
        opened.assert_called_once()

    BRAVE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/150.0.0.0 Safari/537.36")
    WMUX_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "wmux/2.71.1 Chrome/150.0.7871.46 Electron/43.0.0 Safari/537.36")

    def no_follow(self, path, user_agent):
        req = urllib.request.Request(self.base + path, headers={"User-Agent": user_agent})

        class NoFollow(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None

        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.build_opener(NoFollow).open(req, timeout=10)
        self.assertEqual(caught.exception.code, 303)
        return caught.exception.headers["Location"]

    @staticmethod
    def wait_called(*mocks):
        """The handler calls after_open and log after it sends the redirect."""
        import time

        deadline = time.monotonic() + 5
        while not all(m.called for m in mocks) and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_from_system_browser(self):
        # rt-1a9b4d8ca260: wmux's "Open links in the system browser" sends a click to Brave.
        self.assertTrue(nl.from_system_browser(self.BRAVE_UA))
        self.assertFalse(nl.from_system_browser(self.WMUX_UA))
        self.assertFalse(nl.from_system_browser("Python-urllib/3.12"))
        self.assertFalse(nl.from_system_browser("curl/8.0"))
        self.assertFalse(nl.from_system_browser(""))

    def test_click_from_the_system_browser_raises_over_it_and_closes_its_tab(self):
        import review_surface as rs

        link = "/n/" + rs.note_link_id("workstreams/demo/note.md")
        with mock.patch.object(nl, "after_open", return_value="front") as after, mock.patch.object(nl, "log") as log:
            location = self.no_follow(link, self.BRAVE_UA)
            self.wait_called(after, log)
        self.assertRegex(location, r"^/view\?file=workstreams/demo/note\.md&opened=1&k=[0-9a-f]{12}&b=1$")
        nl.dismiss_in_background.assert_not_called()   # no wmux panel to close
        after.assert_called_once()
        self.assertEqual(after.call_args.kwargs, {"browser_ok": True})
        self.assertRegex(log.call_args[0][0], r"^open workstreams/demo/note.md: front from the system browser")
        body = self.get(location)[1]
        self.assertIn("This tab closes once Obsidian is in front.", body)
        self.assertIn("window.close()", body)
        self.assertIn(r"if(/Electron\/|wmux\//i.test(navigator.userAgent))return;", body)
        self.assertIn("addEventListener('blur',shut)", body)        # closes when Obsidian takes the front
        self.assertIn(f"setTimeout(shut,{nl.CLOSE_TAB_MS})", body)    # fallback after the raise's wait
        self.assertGreater(nl.CLOSE_TAB_MS / 1000, nl.RAISE_WAIT_SECONDS)
        self.assertIn("d.addEventListener('toggle',keep)", body)     # reading the note keeps the tab
        # b=1 without opened=1 adds nothing.
        self.assertNotIn("window.close", self.get(location.replace("opened=1&", ""))[1])

    def test_click_in_the_wmux_panel_keeps_the_panel_behaviour(self):
        import review_surface as rs

        link = "/n/" + rs.note_link_id("workstreams/demo/note.md")
        with mock.patch.object(nl, "after_open", return_value="front") as after, mock.patch.object(nl, "log") as log:
            location = self.no_follow(link, self.WMUX_UA)
            self.wait_called(after, log)
        self.assertNotIn("&b=1", location)
        nl.dismiss_in_background.assert_called_once()
        self.assertEqual(after.call_args.kwargs, {"browser_ok": False})
        self.assertNotIn("from the system browser", log.call_args[0][0])
        body = self.get(location)[1]
        self.assertIn("Opened in Obsidian", body)
        self.assertNotIn("window.close", body)

    def test_part_of_click(self):
        pids = {1: 100, 2: 200, 3: 300}
        exes = {1: "wmux.exe", 2: "brave.exe", 3: "notepad.exe"}
        part = lambda hwnd, ok: nl.part_of_click(hwnd, 100, pids.get, exes.get, ok)
        self.assertTrue(part(1, False))     # the window clicked in
        self.assertFalse(part(2, False))    # Brave, for a click in wmux's panel: a switch away
        self.assertTrue(part(2, True))      # Brave, for a click Brave itself received
        self.assertFalse(part(3, True))     # any other app still cancels the raise
        self.assertFalse(nl.part_of_click(2, 0, pids.get, lambda h: None, True))

    def test_view_never_opens_obsidian(self):
        with mock.patch.object(nl, "open_in_obsidian") as opened:
            code, body = self.get("/view?file=workstreams/demo/note.md")
        self.assertEqual(code, 200)
        opened.assert_not_called()
        self.assertNotIn("Opened in Obsidian", body)

    def test_short_link_opens_note(self):
        # The /n/<id> link review_surface renders on wmux.
        import review_surface as rs

        link_id = rs.note_link_id("workstreams/demo/note.md")
        with mock.patch.object(nl, "open_in_obsidian", return_value=True) as opened:
            code, body = self.get(f"/n/{link_id}")
        self.assertEqual(code, 200)
        opened.assert_called_once_with("workstreams/demo/note.md")
        self.assertIn("Opened in Obsidian", body)

    def test_short_link_finds_a_note_written_after_the_first_lookup(self):
        import review_surface as rs

        self.assertEqual(self.get(f"/n/{rs.note_link_id('workstreams/demo/note.md')}")[0], 200)
        (nl._VAULT_ROOT / "workstreams" / "demo" / "later.md").write_text("later", encoding="utf-8")
        with mock.patch.object(nl, "open_in_obsidian", return_value=True), mock.patch.object(rs, "NOTE_RESCAN_SECONDS", 0):
            self.assertEqual(self.get(f"/n/{rs.note_link_id('workstreams/demo/later.md')}")[0], 200)

    def test_short_link_for_a_deleted_note_is_404(self):
        import review_surface as rs

        gone = nl._VAULT_ROOT / "workstreams" / "demo" / "gone.md"
        gone.write_text("x", encoding="utf-8")
        with mock.patch.object(nl, "open_in_obsidian", return_value=True) as opened:
            self.assertEqual(self.get(f"/n/{rs.note_link_id('workstreams/demo/gone.md')}")[0], 200)
            gone.unlink()
            self.assertEqual(self.get(f"/n/{rs.note_link_id('workstreams/demo/gone.md')}")[0], 404)
        self.assertEqual(opened.call_count, 1)

    def test_short_link_refuses_unknown_hidden_and_sensitive(self):
        import review_surface as rs

        root = nl._VAULT_ROOT
        (root / "notes" / "sensitive").mkdir(parents=True)
        (root / "notes" / "sensitive" / "s.md").write_text("x", encoding="utf-8")
        with mock.patch.object(nl, "open_in_obsidian", return_value=True) as opened:
            for rel in ("notes/sensitive/s.md", ".amp/worktrees/t/x.md", ".git/config.md", "nope/missing.md"):
                self.assertEqual(self.get(f"/n/{rs.note_link_id(rel)}")[0], 404, rel)
            self.assertEqual(self.get("/n/../../etc")[0], 404)
            self.assertEqual(self.get("/n/")[0], 404)
        opened.assert_not_called()
        port = self.server.server_address[1]
        link = f"/n/{rs.note_link_id('workstreams/demo/note.md')}"
        self.assertEqual(self.get_with(link, {"Sec-Fetch-Site": "cross-site"}), 403)
        self.assertEqual(self.get_with(link, {"Host": f"attacker.example:{port}"}), 403)

    def test_health_reports_protocol(self):
        port = self.server.server_address[1]
        self.assertEqual(nl.protocol(port), nl.PROTOCOL)
        self.assertTrue(nl.answers(port))

    def get_with(self, path, headers):
        req = urllib.request.Request(self.base + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_refuses_rebinding_host_and_cross_site(self):
        port = self.server.server_address[1]
        self.assertEqual(self.get_with("/view?file=workstreams/demo/note.md", {"Host": f"attacker.example:{port}"}), 403)
        self.assertEqual(self.get_with("/open?file=workstreams/demo/note.md", {"Sec-Fetch-Site": "cross-site"}), 403)
        self.assertEqual(self.get_with("/view?file=workstreams/demo/note.md", {"Host": f"localhost:{port}", "Sec-Fetch-Site": "none"}), 200)
        nl.open_in_obsidian.assert_not_called()  # the gate runs before any open

    def test_refused_and_missing_links_are_logged(self):
        """rt-000000000230: a click that opened nothing left no trace in the log."""
        with mock.patch.object(nl, "log") as log:
            self.assertEqual(self.get_with("/n/a474a9b2b3", {"Sec-Fetch-Site": "cross-site"}), 403)
            self.assertEqual(self.get("/n/0000000000")[0], 404)
            self.assertEqual(self.get("/view?file=workstreams/demo/none.md")[0], 404)
        lines = [c.args[0] for c in log.call_args_list]
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"^refused /n/a474a9b2b3: Host '127\.0\.0\.1:\d+', Sec-Fetch-Site 'cross-site'$")
        self.assertEqual(lines[1], "not found /n/0000000000")

    def test_refusals_are_logged_once_a_minute_per_path(self):
        now = [100.0]
        clock = lambda: now[0]
        once = nl.log_refusal_once
        self.assertTrue(once("/open", clock=clock))
        self.assertFalse(once("/open", clock=clock))   # a page firing requests in a loop
        self.assertTrue(once("/view", clock=clock))    # another path still logs
        now[0] += 61
        self.assertTrue(once("/open", clock=clock))

    def test_log_counts_keys_ignored_in_the_first_second(self):
        watch = mock.Mock(ignored=2)
        with mock.patch.object(nl, "key_watch", return_value=watch), \
                mock.patch.object(nl, "after_open", return_value="front"), mock.patch.object(nl, "log") as log:
            self.get("/open?file=workstreams/demo/note.md")
        self.assertRegex(log.call_args[0][0],
                         r"^open workstreams/demo/note.md: front( after \d+ ms)? \(2 key presses in the first second ignored\)$")

    def test_handler_starts_the_key_watch_before_the_launch(self):
        order = []
        with mock.patch.object(nl, "key_watch", side_effect=lambda: order.append("watch") or "W"), \
                mock.patch.object(nl, "open_in_obsidian", side_effect=lambda rel: order.append("open") or True), \
                mock.patch.object(nl, "after_open", return_value="opened") as after:
            self.assertEqual(self.get("/open?file=workstreams/demo/note.md")[0], 200)
        self.assertEqual(order, ["watch", "open"])
        after.assert_called_once_with("workstreams/demo/note.md", "W", browser_ok=False)

    def test_refuses_sensitive_notes(self):
        root = nl._VAULT_ROOT
        (root / "notes" / "sensitive").mkdir(parents=True)
        (root / "notes" / "sensitive" / "s.md").write_text("x", encoding="utf-8")
        self.assertEqual(self.get("/view?file=notes/sensitive/s.md")[0], 404)

    def write_pages(self, mapping):
        import json

        root = nl._VAULT_ROOT
        (root / "local").mkdir(exist_ok=True)
        (root / "local" / "note-links-pages.json").write_text(json.dumps(mapping), encoding="utf-8")
        (root / "workstreams" / "demo" / "app").mkdir(exist_ok=True)
        (root / "workstreams" / "demo" / "app" / "Plan.html").write_text("<!doctype html><p>plan</p>", encoding="utf-8")

    def get_page(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, "", {}

    def test_page_serves_allowlisted_html_with_locked_down_headers(self):
        self.write_pages({"plan": "workstreams/demo/app/Plan.html"})
        code, body, headers = self.get_page("/page/plan")
        self.assertEqual(code, 200)
        self.assertIn("<p>plan</p>", body)
        self.assertIn("connect-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["Cross-Origin-Opener-Policy"], "same-origin")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_page_header_defaults(self):
        self.write_pages({"plan": "workstreams/demo/app/Plan.html"})
        # No Sec-Fetch headers: a local non-browser client, which can read the file anyway.
        self.assertEqual(self.get_page("/page/plan")[0], 200)
        self.assertEqual(self.get_page("/page/plan", {"Sec-Fetch-Site": "cross-site"})[0], 403)
        same_site = {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        self.assertEqual(self.get_page("/page/plan", same_site)[0], 200)

    def test_page_allows_cross_site_click_but_not_fetch_or_frame(self):
        self.write_pages({"plan": "workstreams/demo/app/Plan.html"})
        click = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        self.assertEqual(self.get_page("/page/plan", click)[0], 200)
        for dest, mode in (("iframe", "navigate"), ("empty", "cors"), ("image", "no-cors"), ("script", "no-cors")):
            hdrs = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": mode, "Sec-Fetch-Dest": dest}
            self.assertEqual(self.get_page("/page/plan", hdrs)[0], 403, dest)
        port = self.server.server_address[1]
        self.assertEqual(self.get_page("/page/plan", {**click, "Host": f"attacker.example:{port}"})[0], 403)
        # Notes keep the old rule: a cross-site click never opens or reads a note.
        self.assertEqual(self.get_with("/view?file=workstreams/demo/note.md", click), 403)

    def test_page_refuses_unlisted_and_unsafe_targets(self):
        self.assertEqual(self.get_page("/page/plan")[0], 404)  # no allowlist file
        root = nl._VAULT_ROOT
        self.write_pages({
            "plan": "workstreams/demo/app/Plan.html",
            "up": "../outside.html",
            "md": "workstreams/demo/note.md",
            "git": ".git/x.html",
            "wt": ".amp/worktrees/t/x.html",
            "gone": "workstreams/demo/app/missing.html",
        })
        (root / ".amp" / "worktrees" / "t" / "x.html").write_text("wt", encoding="utf-8")
        for name in ("up", "md", "git", "wt", "gone", "other", "..%2Fplan", ""):
            self.assertEqual(self.get_page(f"/page/{name}")[0], 404, name)
        self.assertEqual(self.get_page("/page/plan")[0], 200)
        # Traversal and blocked targets are refused by the path check, not only the name filter.
        outside = Path(tempfile.mkdtemp()) / "x.html"
        outside.write_text("out", encoding="utf-8")
        (root / "notes" / "sensitive").mkdir(parents=True)
        (root / "notes" / "sensitive" / "s.html").write_text("s", encoding="utf-8")
        self.write_pages({
            "abs": str(outside),
            "dots": "workstreams/demo/../../" + "x.html",
            "sens": "notes/sensitive/s.html",
            "plan": "workstreams/demo/app/Plan.html",
        })
        for name in ("abs", "dots", "sens"):
            self.assertEqual(self.get_page(f"/page/{name}")[0], 404, name)
        (root / "local" / "note-links-pages.json").write_text('["workstreams/demo/app/Plan.html"]', encoding="utf-8")
        self.assertEqual(self.get_page("/page/plan")[0], 404)

    def test_refuses_everything_else(self):
        for path in ("../../etc/passwd", ".git/config.md", ".amp/worktrees/t/x.md", "data.json", "", "missing.md"):
            self.assertEqual(self.get(f"/view?file={path}")[0], 404, path)
        self.assertEqual(self.get("/other")[0], 404)



class OneServerPerPortTests(unittest.TestCase):
    """Windows SO_REUSEADDR let every ensure whose probe missed a slow server bind
    another one on 7472: eight were listening at once, and a click
    could land on any of them. Wrong impl: the plain ThreadingHTTPServer bind."""

    def test_a_second_server_on_the_same_port_fails_to_bind(self):
        first = nl.NoteLinksServer(("127.0.0.1", 0), nl.Handler)
        self.addCleanup(first.server_close)
        with self.assertRaises(OSError):
            second = nl.NoteLinksServer(("127.0.0.1", first.server_address[1]), nl.Handler)
            second.server_close()

    def test_serve_uses_the_one_per_port_server(self):
        with mock.patch.object(nl, "vault_root"), mock.patch.object(nl, "NoteLinksServer") as server:
            server.return_value.serve_forever.side_effect = KeyboardInterrupt
            self.assertEqual(nl.serve(7472), 0)
        server.assert_called_once_with(("127.0.0.1", 7472), nl.Handler)

    def test_port_held_sees_a_listener_that_never_answers(self):
        import socket

        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        self.assertTrue(nl.port_held(listener.getsockname()[1]))

    def test_a_slow_server_holding_the_port_is_waited_for_not_doubled(self):
        answers = iter([None, nl.PROTOCOL])
        with mock.patch.object(nl, "protocol", side_effect=lambda *a, **k: next(answers)) as probe,                 mock.patch.object(nl, "port_held", return_value=True),                 mock.patch.object(nl, "stop_stale") as stop, mock.patch.object(nl.subprocess, "Popen") as popen:
            self.assertEqual(nl.ensure(7472), 0)
        self.assertEqual(probe.call_args_list[1].args, (7472, nl.SLOW_ANSWER_SECONDS))
        stop.assert_not_called()
        popen.assert_not_called()

    def test_a_server_that_holds_the_port_and_never_answers_is_replaced(self):
        answers = iter([None, None])
        with mock.patch.object(nl, "protocol", side_effect=lambda *a, **k: next(answers)),                 mock.patch.object(nl, "port_held", return_value=True),                 mock.patch.object(nl, "answers", return_value=True),                 mock.patch.object(nl, "stop_stale", return_value=["9: stopped"]) as stop,                 mock.patch.object(nl, "vault_root", return_value=Path(".")),                 mock.patch.object(nl, "server_log", return_value="LOG"),                 mock.patch.object(nl.subprocess, "Popen") as popen:
            self.assertEqual(nl.ensure(7472), 0)
        stop.assert_called_once_with(7472)
        popen.assert_called_once()

    def test_nothing_on_the_port_starts_a_server_without_waiting(self):
        with mock.patch.object(nl, "protocol", return_value=None) as probe,                 mock.patch.object(nl, "port_held", return_value=False),                 mock.patch.object(nl, "answers", return_value=True),                 mock.patch.object(nl, "stop_stale") as stop,                 mock.patch.object(nl, "vault_root", return_value=Path(".")),                 mock.patch.object(nl, "server_log", return_value="LOG"),                 mock.patch.object(nl.subprocess, "Popen") as popen:
            self.assertEqual(nl.ensure(7472), 0)
        probe.assert_called_once_with(7472)
        stop.assert_not_called()
        popen.assert_called_once()


class EnsureUpgradeTests(unittest.TestCase):
    """ensure replaces a server that predates /n/<id> links."""

    def test_serves_port_matches_only_note_links_serve(self):
        self.assertTrue(nl._serves_port(r"python3 C:\switchboard\system\scripts\mux\note-links.py serve --port 7472", 7472))
        self.assertTrue(nl._serves_port("python3 /x/mux/note-links.py serve", nl.DEFAULT_PORT))
        self.assertFalse(nl._serves_port("python3 /x/mux/note-links.py serve --port 7473", 7472))
        self.assertFalse(nl._serves_port("python3 /x/mux/note-links.py ensure", 7472))
        self.assertFalse(nl._serves_port("python3 -m http.server 7472", 7472))
        self.assertTrue(nl._serves_port(r'"C:\Program Files\Python312\python.exe" -I "C:\switchboard\mux\note-links.py" serve', 7472))
        self.assertTrue(nl._serves_port(r"C:\Python312\python3.exe C:\Users\x\switchboard\system\scripts\mux\note-links.py serve --port 7472", 7472))
        self.assertFalse(nl._serves_port("python3 -c \"import x; print('mux/note-links.py serve --port 7472')\"", 7472))
        self.assertFalse(nl._serves_port("bash -c 'python3 /x/mux/note-links.py serve --port 7472'", 7472))
        self.assertTrue(nl._serves_port("python3 -X utf8 /x/mux/note-links.py serve", 7472))
        self.assertTrue(nl._serves_port("python3 -W ignore -u /x/mux/note-links.py serve", 7472))
        self.assertTrue(nl._serves_port(r"py -3 C:\x\mux\note-links.py serve --port 7472", 7472))
        self.assertTrue(nl._serves_port(r'"C:\Windows\py.exe" -3.12 "C:\x\mux\note-links.py" serve', 7472))
        self.assertFalse(nl._serves_port("python3 -m note-links.py serve", 7472))
        self.assertFalse(nl._serves_port("happy /x/mux/note-links.py serve", 7472))

    def test_newer_server_is_left_alone(self):
        with mock.patch.object(nl, "protocol", return_value=str(int(nl.PROTOCOL) + 1)), \
                mock.patch.object(nl, "stop_stale") as stop, mock.patch.object(nl.subprocess, "Popen") as popen:
            self.assertEqual(nl.ensure(7472), 0)
        stop.assert_not_called()
        popen.assert_not_called()

    def test_stale_server_that_will_not_stop_fails(self):
        with mock.patch.object(nl, "protocol", return_value="1"), \
                mock.patch.object(nl, "stop_stale", return_value=["11: gone or access denied"]), \
                mock.patch("time.sleep"), mock.patch.object(nl.subprocess, "Popen") as popen:
            self.assertEqual(nl.ensure(7472), 1)
        popen.assert_not_called()

    def test_probe_survives_a_broken_response(self):
        import http.client

        with mock.patch.object(nl.urllib.request, "urlopen", side_effect=http.client.BadStatusLine("x")):
            self.assertIsNone(nl.protocol(7472))

    def test_current_server_is_left_alone(self):
        with mock.patch.object(nl, "protocol", return_value=nl.PROTOCOL), \
                mock.patch.object(nl, "stop_stale") as stop, mock.patch.object(nl.subprocess, "Popen") as popen:
            self.assertEqual(nl.ensure(7472), 0)
        stop.assert_not_called()
        popen.assert_not_called()

    def test_older_server_is_replaced(self):
        answers = iter(["1", None, nl.PROTOCOL])
        with mock.patch.object(nl, "protocol", side_effect=lambda *a, **k: next(answers)), \
                mock.patch.object(nl, "answers", return_value=True), \
                mock.patch.object(nl, "stop_stale", return_value=["123: stopped"]) as stop, \
                mock.patch.object(nl, "vault_root", return_value=Path(".")), \
                mock.patch.object(nl, "server_log", return_value="LOG") as server_log, \
                mock.patch.object(nl.subprocess, "Popen") as popen:
            self.assertEqual(nl.ensure(7472), 0)
        stop.assert_called_once_with(7472)
        popen.assert_called_once()
        server_log.assert_called_once()
        self.assertEqual(popen.call_args.kwargs["stderr"], "LOG")

    def test_server_log_is_the_logs_folder_file_or_nowhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(nl, "vault_root", return_value=root):
                self.assertIs(nl.server_log(), nl.subprocess.DEVNULL)
                (root / "system" / "state" / "logs").mkdir(parents=True)
                handle = nl.server_log()
                try:
                    self.assertEqual(Path(handle.name).name, "note-links.server.log")
                finally:
                    handle.close()


class ObsidianFrontTests(unittest.TestCase):
    """Windows: the hidden server raises Obsidian after the launch."""

    def test_title_match(self):
        m = nl.match_obsidian_title
        self.assertEqual(m("2026-11-12-example-issues - switchboard - Obsidian 1.15.1", "2026-11-12-example-issues", "switchboard"), "note")
        self.assertEqual(m("CONTEXT - switchboard - Obsidian 1.15.1", "2026-11-12-example-issues", "switchboard"), "vault")
        self.assertEqual(m("switchboard - Obsidian v1.4.16", "CONTEXT", "switchboard"), "vault")
        self.assertEqual(m("a - b - c - switchboard - Obsidian 1.15.1", "a - b - c", "switchboard"), "note")
        self.assertEqual(m("CONTEXT - other-vault - Obsidian 1.15.1", "CONTEXT", "switchboard"), "")
        self.assertEqual(m("CONTEXT - switchboard - Brave", "CONTEXT", "switchboard"), "")
        self.assertEqual(m("", "CONTEXT", "switchboard"), "")

    def test_windows_launch(self):
        startfile = mock.Mock()
        with mock.patch.object(nl, "IS_WINDOWS", True), mock.patch.object(nl.os, "startfile", startfile, create=True),                 mock.patch.object(nl, "vault_name", return_value="switchboard"):
            self.assertTrue(nl.open_in_obsidian("workstreams/demo/my note.md"))
            startfile.assert_called_once_with("obsidian://open?vault=switchboard&file=workstreams/demo/my%20note")
            startfile.side_effect = OSError("no handler")
            self.assertFalse(nl.open_in_obsidian("workstreams/demo/my note.md"))

    def test_after_open_raises_and_survives_any_error(self):
        watch = object()
        with mock.patch.object(nl, "IS_WINDOWS", True), mock.patch.object(nl, "vault_name", return_value="switchboard"),                 mock.patch.object(nl, "raise_obsidian", return_value="front") as raiser:
            self.assertEqual(nl.after_open("workstreams/demo/my note.md", watch), "front")
            self.assertEqual(raiser.call_args[0], ("my note", "switchboard", watch))
            raiser.side_effect = RuntimeError("ctypes ArgumentError and friends")
            self.assertEqual(nl.after_open("workstreams/demo/my note.md", watch), "opened")
            raiser.reset_mock()
            self.assertEqual(nl.after_open("workstreams/demo/my note.md", None), "opened")  # no watch, no raise
            raiser.assert_not_called()
        with mock.patch.object(nl, "IS_WINDOWS", False), mock.patch.object(nl, "raise_obsidian") as raiser:
            self.assertEqual(nl.after_open("workstreams/demo/n.md", watch), "opened")
            raiser.assert_not_called()

    def test_wait_for_window(self):
        now = [0.0]
        clock = lambda: now[0]
        def sleep(sec):
            now[0] += sec
        seen = iter([(None, None), (None, 5), (9, 5)])
        self.assertEqual(nl.wait_for_window(lambda: next(seen), 8, clock, sleep), 9)  # the note inside the settle time
        self.assertIsNone(nl.wait_for_window(lambda: (None, None), 1, clock, sleep))

    def test_wait_for_window_raises_a_running_obsidian_without_waiting_for_the_title(self):
        """rt-00000000022b: Obsidian was open on another note and took more than
        2.9 s to retitle, so the owner typed first and the raise was cancelled."""
        now = [0.0]
        clock = lambda: now[0]

        def sleep(sec):
            now[0] += sec
        self.assertEqual(nl.wait_for_window(lambda: (None, 5), 8, clock, sleep, settle=0.3), 5)
        self.assertLess(now[0], 0.4)
        now[0] = 0.0
        seen = iter([(None, None)] * 20 + [(None, 5)] * 100)  # a cold start: the window appears at 1 s
        self.assertEqual(nl.wait_for_window(lambda: next(seen), 8, clock, sleep, settle=0.3), 5)
        self.assertLess(now[0], 1.4)
        self.assertGreaterEqual(nl.RAISE_WAIT_SECONDS, 5)
        self.assertLessEqual(nl.NOTE_SETTLE_SECONDS, 0.5)

    def test_wait_for_window_stops_when_the_owner_presses_a_key(self):
        now = [0.0]
        clock = lambda: now[0]
        def sleep(sec):
            now[0] += sec
        presses = iter([False, False, True])
        find = mock.Mock(return_value=(None, 5))
        self.assertIsNone(nl.wait_for_window(find, 8, clock, sleep, cancelled=lambda: next(presses)))
        self.assertEqual(find.call_count, 2)  # never polled again after the press

    def watch(self, read, clock=None, grace_s=0.0, quiet_s=0.0, foreground=None):
        return nl.KeyWatch(read, grace_s=grace_s, quiet_s=quiet_s, clock=clock, foreground=foreground)

    def key_state(self, down=(), tapped=()):
        """A GetAsyncKeyState stand-in. ``down`` keys read 0x8000 (held now),
        ``tapped`` keys read 0x0001 once (pressed since the last call)."""
        state = {"down": set(down), "tapped": set(tapped)}

        def read(vk):
            bits = 0x8000 if vk in state["down"] else 0
            if vk in state["tapped"]:
                state["tapped"].discard(vk)
                bits |= 0x0001
            return bits
        return read, state

    def test_key_watch_sees_a_press_after_the_click(self):
        read, state = self.key_state()
        watch = self.watch(read)
        self.assertFalse(watch.poll())
        state["down"].add(0x4B)  # K (with or without Ctrl): Obsidian's Insert Markdown link
        self.assertTrue(watch.poll())
        self.assertEqual(watch.why, "owner typed: a typing key at 0 ms")
        state["down"].clear()
        self.assertTrue(watch.poll())  # stays cancelled

    def test_key_watch_sees_a_tap_between_polls(self):
        read, state = self.key_state()
        watch = self.watch(read)
        state["tapped"].add(0x20)  # space went down and up between two polls
        self.assertTrue(watch.poll())

    def test_key_watch_ignores_what_was_down_at_the_click(self):
        # A key down when the watch starts, and a tap from before the click, never count.
        read, state = self.key_state(down={0x4B}, tapped={0x41})
        watch = self.watch(read)
        self.assertFalse(watch.poll())
        state["tapped"].add(0x4B)  # auto-repeat while it stays held is not a new press
        self.assertFalse(watch.poll())
        state["down"].clear()  # released
        self.assertFalse(watch.poll())
        state["down"].add(0x4B)  # pressed again: now it counts
        self.assertTrue(watch.poll())

    def test_releasing_a_held_key_never_cancels(self):
        # Bit 0x0001 on the release poll is usually the last auto-repeat.
        now = [0.0]
        read, state = self.key_state(down={0x4B})
        watch = self.watch(read, clock=lambda: now[0], quiet_s=0.4)
        now[0] = 1.5
        state["down"].clear()
        state["tapped"].add(0x4B)
        self.assertFalse(watch.poll())
        self.assertFalse(watch.quiet())  # the quiet timer restarts at the release
        now[0] = 1.95
        self.assertTrue(watch.quiet())

    def test_a_typing_key_cancels_inside_the_grace_period(self):
        now = [0.0]
        read, state = self.key_state()
        watch = self.watch(read, clock=lambda: now[0], grace_s=1.0)
        now[0] = 0.3
        state["tapped"].add(0x41)
        self.assertTrue(watch.poll())
        self.assertEqual(watch.why, "owner typed: a typing key at 300 ms")

    def test_mouse_never_cancels(self):
        """rt-00000000022b: the owner's own click (button down and up, a second
        click, a click on the panel) cancelled every raise. Mouse buttons are not
        watched at any time; a click in another app is the foreground check."""
        now = [0.0]
        read, state = self.key_state(down={0x01})
        watch = self.watch(read, clock=lambda: now[0], grace_s=1.0)
        for t, buttons in ((0.05, set()), (0.3, {0x01}), (0.36, set()), (2.5, {0x01}),
                           (2.6, {0x02}), (7.0, {0x04, 0x05, 0x06})):
            now[0] = t
            state["down"] = set(buttons)
            state["tapped"] = set(buttons)
            self.assertFalse(watch.poll(), t)
        self.assertEqual(watch.ignored, 0)

    def test_the_click_and_the_first_second_never_cancel(self):
        now = [0.0]
        read, state = self.key_state()
        watch = self.watch(read, clock=lambda: now[0], grace_s=1.0, quiet_s=0.4)
        now[0] = 0.36  # the 360 ms cancel in the 2026-11-27 log
        state["tapped"].add(0x26)  # Up
        self.assertFalse(watch.poll())
        now[0] = 0.9
        state["tapped"].add(0x70)  # F1
        self.assertFalse(watch.poll())
        self.assertEqual(watch.ignored, 2)
        now[0] = 1.2
        state["tapped"].add(0x4B)  # after the grace period a keystroke cancels
        self.assertTrue(watch.poll())
        self.assertEqual(watch.why, "owner typed: a typing key at 1200 ms")

    def test_a_key_held_across_the_grace_period_counts_only_when_pressed_again(self):
        now = [0.0]
        read, state = self.key_state()
        watch = self.watch(read, clock=lambda: now[0], grace_s=1.0)
        now[0] = 0.5
        state["down"].add(0x26)
        self.assertFalse(watch.poll())
        now[0] = 1.5
        state["tapped"].add(0x26)  # auto-repeat, still held
        self.assertFalse(watch.poll())
        self.assertFalse(watch.quiet())  # but the raise waits while it is down
        state["down"].clear()
        now[0] = 1.6
        self.assertFalse(watch.poll())
        state["down"].add(0x26)
        now[0] = 1.7
        self.assertTrue(watch.poll())

    def test_modifiers_media_and_vendor_keys_never_cancel(self):
        read, state = self.key_state()
        watch = self.watch(read)
        for vk in (0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x14, 0x90, 0x91,
                   0xAD, 0xAE, 0xAF, 0xB3, 0xFF, 0xE8):
            state["tapped"].add(vk)
            state["down"] = {vk}
            self.assertFalse(watch.poll(), hex(vk))
        state["down"] = {0x11}
        state["tapped"].add(0x4B)  # Ctrl+K: the K counts
        self.assertTrue(watch.poll())
        for vk in (0x5B, 0x70, 0x2E, 0x26, 0xE5, 0xE7, 0xC1):  # Win, F1, Delete, Up, IME, VK_PACKET, ABNT
            self.assertIn(vk, nl.WATCHED_KEYS, hex(vk))
        for vk in (0x01, 0x02, 0x04, 0x05, 0x06):
            self.assertNotIn(vk, nl.WATCHED_KEYS, hex(vk))

    def test_quiet_waits_for_a_pause_in_typing(self):
        now = [0.0]
        read, state = self.key_state()
        watch = self.watch(read, clock=lambda: now[0], grace_s=1.0, quiet_s=0.4)
        self.assertTrue(watch.quiet())
        now[0] = 0.5
        state["tapped"].add(0x26)
        watch.poll()
        self.assertFalse(watch.quiet())
        now[0] = 0.85
        self.assertFalse(watch.quiet())
        now[0] = 0.9
        self.assertTrue(watch.quiet())

    def test_log_never_names_the_letter(self):
        for vk in (0x41, 0x4B, 0x5A, 0x30, 0x39, 0xBA, 0xDE, 0x20, 0x0D, 0x08, 0x60, 0xE7):
            self.assertEqual(nl.keystroke_label(vk), "a typing key", hex(vk))
        self.assertEqual(nl.keystroke_label(0x70), "key 0x70")

    def test_wait_for_quiet(self):
        now = [0.0]
        clock = lambda: now[0]

        def sleep(sec):
            now[0] += sec
        watch = mock.Mock()
        watch.quiet.side_effect = [False, False, True]
        self.assertTrue(nl.wait_for_quiet(watch, 2, clock, sleep, cancelled=lambda: False))
        watch.quiet.side_effect = None
        watch.quiet.return_value = False
        self.assertFalse(nl.wait_for_quiet(watch, 1, clock, sleep, cancelled=lambda: False))  # deadline
        stops = iter([False, True])
        self.assertFalse(nl.wait_for_quiet(watch, 5, clock, sleep, cancelled=lambda: next(stops)))

    def test_focus_moved(self):
        obsidian = {40}.__contains__
        wmux_popup = {11}.__contains__
        moved = nl.focus_moved
        self.assertFalse(moved(10, 10, 0, obsidian))                 # still wmux
        self.assertFalse(moved(10, 40, 0, obsidian))                 # Obsidian came up on its own
        self.assertFalse(moved(10, 7, 7, obsidian))                  # the window being raised
        self.assertFalse(moved(10, 11, 0, obsidian, wmux_popup))     # another wmux window
        self.assertFalse(moved(0, 99, 0, obsidian))                  # foreground unknown at the click
        self.assertFalse(moved(10, 0, 0, obsidian))                  # mid-switch, no foreground
        self.assertTrue(moved(10, 99, 0, obsidian, wmux_popup))      # the owner clicked into Brave

    def test_key_watch_reads_the_foreground_once(self):
        read, _ = self.key_state()
        fg = mock.Mock(return_value=1234)
        watch = self.watch(read, foreground=fg)
        watch.poll()
        watch.poll()
        self.assertEqual(watch.fg_at_click, 1234)
        fg.assert_called_once()
        self.assertEqual(self.watch(read, foreground=mock.Mock(side_effect=OSError)).fg_at_click, 0)
        self.assertEqual(self.watch(read, foreground=lambda: None).fg_at_click, 0)

    def test_a_key_stuck_since_the_click_never_blocks_quiet(self):
        read, state = self.key_state(down={0x26})
        watch = self.watch(read)
        watch.poll()
        self.assertTrue(watch.quiet())
        state["down"].add(0x41)  # but a key pressed after the click does
        watch.poll()
        self.assertFalse(watch.quiet())

    def flow(self, finds, foregrounds=None, keys=None, bring_ok=True, superseded=None, wait=8.0):
        """raise_when_ready with stand-ins: ``finds`` and ``foregrounds`` are
        consumed one per poll (the last value repeats); ``keys`` maps a poll
        time to the keys down then. Returns (outcome, brought, clock)."""
        now = [0.0]
        keys = dict(keys or {})
        read_state = {"down": set(), "armed": False}

        def read(vk):
            if not read_state["armed"]:
                return 0  # nothing is down at the click itself
            for t in sorted(keys):
                if now[0] >= t:
                    read_state["down"] = keys[t]
            return 0x8000 if vk in read_state["down"] else 0
        watch = nl.KeyWatch(read, grace_s=1.0, quiet_s=0.4, clock=lambda: now[0], foreground=lambda: 10)
        read_state["armed"] = True
        finds, fgs = list(finds), list(foregrounds or [10])

        def take(seq):
            return seq.pop(0) if len(seq) > 1 else seq[0]
        brought = []

        def bring(hwnd):
            brought.append(hwnd)
            return bring_ok

        def sleep(sec):
            now[0] += sec
        out = nl.raise_when_ready(lambda: take(finds), watch, lambda: take(fgs), {40}.__contains__,
                                  {11}.__contains__, lambda h: "brave.exe", bring, wait,
                                  clock=lambda: now[0], sleep=sleep, superseded=superseded)
        return out, brought, now[0]

    def test_flow_raises_a_running_obsidian_fast(self):
        out, brought, t = self.flow([(None, 40)])
        self.assertEqual((out, brought), ("front", [40]))
        self.assertLess(t, 0.5)

    def test_flow_owner_switches_away_before_the_window_shows(self):
        out, brought, _ = self.flow([(None, None)] * 5 + [(None, 40)], foregrounds=[10, 10, 99])
        self.assertEqual((out, brought), ("opened (owner switched to brave.exe)", []))

    def test_flow_owner_switches_away_while_waiting_for_quiet(self):
        out, brought, _ = self.flow([(40, 40)], foregrounds=[10, 10, 10, 99], keys={0.0: {0x26}})
        self.assertEqual((out, brought), ("opened (owner switched to brave.exe)", []))

    def test_flow_a_wmux_popup_or_obsidian_in_front_is_not_a_switch(self):
        self.assertEqual(self.flow([(None, None), (40, 40)], foregrounds=[11, 40])[0], "front")

    def test_flow_owner_types_after_the_window_shows(self):
        # Up is held from the first poll (inside the grace, so the raise waits), then A is typed.
        out, brought, _ = self.flow([(40, 40)], keys={0.0: {0x26}, 0.2: {0x26, 0x41}})
        self.assertRegex(out, r"^opened \(owner typed: a typing key at (200|250) ms\)$")
        self.assertEqual(brought, [])

    def test_flow_owner_still_typing_times_out(self):
        out, brought, _ = self.flow([(40, 40)], keys={0.0: {0x26}}, wait=0.5)
        self.assertEqual((out, brought), ("opened (owner still typing)", []))

    def test_flow_a_newer_click_takes_over(self):
        out, brought, _ = self.flow([(None, None)] * 3 + [(40, 40)], superseded=lambda: True)
        self.assertEqual((out, brought), ("opened (a newer click took over)", []))

    def test_flow_no_window_and_refused_raise(self):
        self.assertEqual(self.flow([(None, None)], wait=0.5)[0], "opened")
        self.assertEqual(self.flow([(40, 40)], bring_ok=False)[0:2], ("opened", [40]))

    def test_an_older_click_is_superseded(self):
        first = nl.next_click()
        self.assertEqual(nl.latest_click(), first)
        second = nl.next_click()
        self.assertNotEqual(nl.latest_click(), first)
        self.assertEqual(nl.latest_click(), second)

    def test_defaults(self):
        self.assertEqual(nl.GRACE_SECONDS, 1.0)
        self.assertLess(nl.QUIET_SECONDS, nl.GRACE_SECONDS)

    def test_no_synthetic_key_anywhere(self):
        """rt-000000000230: the raise never sends a key (it once pressed Alt)."""
        source = (HERE / "mux" / "note-links.py").read_text(encoding="utf-8")
        for call in ("keybd_event", "SendInput", "SendKeys", "PostMessage", "SendMessage"):
            self.assertNotIn(call, source)

    def fake_user32(self, plain_ok=False, attach_ok=False):
        """A user32 stand-in: the foreground moves to hwnd 7 only by the allowed route."""
        state = {"fg": 99, "attached": False}
        calls = []
        u = mock.Mock()
        u.IsIconic.return_value = False
        u.GetForegroundWindow.side_effect = lambda: state["fg"]
        u.GetWindowThreadProcessId.return_value = 5

        def set_fg(hwnd):
            calls.append(("set", state["attached"]))
            if plain_ok or (attach_ok and state["attached"]):
                state["fg"] = hwnd
                return True
            return False

        def attach(_me, _them, on):
            state["attached"] = on
            calls.append(("attach", on))
            return True

        u.SetForegroundWindow.side_effect = set_fg
        u.AttachThreadInput.side_effect = attach
        k = mock.Mock()
        k.GetCurrentThreadId.return_value = 1
        return u, k, calls

    def test_bring_to_front_plain(self):
        u, k, calls = self.fake_user32(plain_ok=True)
        self.assertTrue(nl.bring_to_front(u, k, 7))
        self.assertEqual(calls, [("set", False)])

    def test_bring_to_front_shared_input_then_detaches(self):
        u, k, calls = self.fake_user32(attach_ok=True)
        self.assertTrue(nl.bring_to_front(u, k, 7))
        self.assertEqual(calls[-1], ("attach", False))
        u.keybd_event.assert_not_called()

    def test_bring_to_front_reports_refusal_and_sends_no_key(self):
        u, k, calls = self.fake_user32()
        self.assertFalse(nl.bring_to_front(u, k, 7))
        self.assertEqual(calls, [("set", False), ("attach", True), ("set", True), ("attach", False)])
        u.keybd_event.assert_not_called()
        u.SendInput.assert_not_called()

    def test_restores_a_minimized_window(self):
        u, k, _ = self.fake_user32(plain_ok=True)
        u.IsIconic.return_value = True
        nl.bring_to_front(u, k, 7)
        u.ShowWindow.assert_called_once_with(7, 9)

    def test_stop_stale_stops_only_the_matching_process(self):
        import task_leftovers

        procs = [task_leftovers.Proc(pid=11, ppid=1, name="python3.exe", cmdline="python3 /x/mux/note-links.py serve --port 7472"),
                 task_leftovers.Proc(pid=12, ppid=1, name="python3.exe", cmdline="python3 /x/other.py serve --port 7472"),
                 task_leftovers.Proc(pid=13, ppid=1, name="bash", cmdline="bash -c 'python3 /x/mux/note-links.py serve --port 7472'")]
        with mock.patch.object(task_leftovers, "snapshot", return_value=procs), \
                mock.patch.object(task_leftovers, "kill", return_value="") as kill:
            self.assertEqual(nl.stop_stale(7472), ["11: stopped"])
        kill.assert_called_once()
        self.assertEqual(kill.call_args[0][0]["pid"], 11)

    def test_stop_stale_skips_itself_and_reports_a_failed_kill(self):
        import task_leftovers

        me = task_leftovers.Proc(pid=os.getpid(), ppid=1, name="python3.exe", cmdline="python3 /x/mux/note-links.py serve")
        other = task_leftovers.Proc(pid=11, ppid=1, name="python3.exe", cmdline="python3 /x/mux/note-links.py serve")
        with mock.patch.object(task_leftovers, "snapshot", return_value=[me, other]), \
                mock.patch.object(task_leftovers, "kill", return_value="pid reused") as kill:
            self.assertEqual(nl.stop_stale(7472), ["11: pid reused"])
        kill.assert_called_once()


class DismissClickPanelTests(unittest.TestCase):
    """rt-00000000021a: a click on an Open in Obsidian link opens Obsidian only.
    wmux opens the split before the request arrives, so the server closes the
    browser that shows this click's page, or steps it back. Invented ids only."""

    KEY = "aaaabbbbcccc"
    OPENED = f"http://obsidian.localhost:7472/view?file=workstreams/demo/note.md&opened=1&k={KEY}"

    def fake(self, pages, back_to=None, active_first=True):
        """A wmux CLI stand-in. pages maps surface id to (href, history.length)."""
        calls = []

        def call(args, **kw):
            calls.append(list(args))
            if args[0] == "list-workspaces":
                return {"workspaces": [{"id": "ws-other", "title": "Worker 1", "isActive": not active_first},
                                       {"id": "ws-cos", "title": "CoS", "isActive": active_first}]}
            if args[0] == "tree":
                if args[2] != "ws-cos":
                    return {"tree": {"type": "leaf", "surfaces": []}}
                # The terminal pane holds the hidden tabs behind it; each shown browser is its own split.
                hidden = [{"id": sid, "type": "browser"} for sid in pages if sid in self.hidden]
                splits = [{"type": "leaf", "activeSurfaceIndex": 0, "surfaces": [{"id": sid, "type": "browser"}]}
                          for sid in pages if sid not in self.hidden]
                return {"tree": {"type": "branch", "children": [
                    {"type": "leaf", "activeSurfaceIndex": 0,
                     "surfaces": [{"id": "surf-term", "type": "terminal"}, *hidden]}, *splits]}}
            if args[:2] == ["browser", "eval"]:
                href, length = pages[args[-1]]
                return {"result": __import__("json").dumps([href, length])}
            if args[:2] == ["browser", "back"]:
                trail = back_to if isinstance(back_to, list) else [back_to]
                if trail and trail[0] is not None:
                    pages[args[-1]] = (trail.pop(0) if isinstance(back_to, list) else trail[0], pages[args[-1]][1])
                return {"ok": True}
            if args[0] == "close-surface":
                pages.pop(args[1], None)
                return {"ok": True}
            return None

        return call, calls

    hidden: set = set()

    def run_dismiss(self, call, wait=1.0):
        ticks = iter(range(1000))
        return nl.dismiss_click_panel(self.KEY, wait=wait, call=call,
                                      clock=lambda: next(ticks) * 0.5, sleep=lambda s: None)

    def test_new_split_is_closed(self):
        call, calls = self.fake({"surf-new": (self.OPENED, 1)})
        self.assertEqual(self.run_dismiss(call), "closed")
        self.assertIn(["close-surface", "surf-new"], calls)
        self.assertFalse(any(c[:2] == ["browser", "back"] for c in calls))

    def test_active_workspace_is_scanned_first(self):
        call, calls = self.fake({"surf-new": (self.OPENED, 1)}, active_first=True)
        self.run_dismiss(call)
        trees = [c[2] for c in calls if c[0] == "tree"]
        self.assertEqual(trees[0], "ws-cos")

    def test_browser_that_held_a_page_steps_back_and_stays(self):
        call, calls = self.fake({"surf-panel": (self.OPENED, 3)}, back_to="https://example.com/docs")
        self.assertEqual(self.run_dismiss(call), "back")
        self.assertNotIn(["close-surface", "surf-panel"], calls)

    def test_back_to_blank_closes(self):
        call, calls = self.fake({"surf-new": (self.OPENED, 2)}, back_to="about:blank")
        self.assertEqual(self.run_dismiss(call), "closed")
        self.assertIn(["close-surface", "surf-new"], calls)

    def test_back_steps_past_an_older_opened_page_to_the_owners_page(self):
        # Review: history [docs, older click, this click] closed the pane and lost docs.
        older = "http://obsidian.localhost:7472/view?file=x.md&opened=1&k=000000000000"
        call, calls = self.fake({"surf-new": (self.OPENED, 3)}, back_to=[older, "https://example.com/docs"])
        self.assertEqual(self.run_dismiss(call), "back")
        self.assertEqual(sum(c[:2] == ["browser", "back"] for c in calls), 2)
        self.assertNotIn(["close-surface", "surf-new"], calls)

    def test_a_back_that_does_not_move_never_closes_the_pane(self):
        # Review: a slow site left the opened page showing, and the pane was closed.
        call, calls = self.fake({"surf-panel": (self.OPENED, 3)}, back_to=None)
        self.assertEqual(self.run_dismiss(call), "back pending")
        self.assertNotIn(["close-surface", "surf-panel"], calls)

    def test_a_back_onto_an_error_page_never_closes_the_pane(self):
        call, calls = self.fake({"surf-panel": (self.OPENED, 3)}, back_to="chrome-error://chromewebdata/")
        self.assertEqual(self.run_dismiss(call), "back")
        self.assertNotIn(["close-surface", "surf-panel"], calls)

    def test_an_odd_eval_reply_skips_only_that_surface(self):
        call, calls = self.fake({"surf-odd": ("x", 1), "surf-new": (self.OPENED, 1)})

        def odd(args):
            if args[:2] == ["browser", "eval"] and args[-1] == "surf-odd":
                return ["not", "a", "dict"]
            return call(args)

        self.assertEqual(self.run_dismiss(odd), "closed")
        self.assertIn(["close-surface", "surf-new"], calls)

    def test_one_hard_deadline_covers_every_call(self):
        # Review: each call had its own 8 s limit, so a stalled wmux kept the thread for minutes.
        now = [0.0]
        seen = []

        def slow(args):
            seen.append(args)
            now[0] += 5.0   # every call takes 5 s
            return {"workspaces": [{"id": "ws", "isActive": True}]} if args[0] == "list-workspaces" else None

        out = nl.dismiss_click_panel(self.KEY, wait=6.0, call=slow, clock=lambda: now[0], sleep=lambda s: None)
        self.assertEqual(out, "not found")
        self.assertLessEqual(now[0], 6.0 + nl.BACK_EXTRA_SECONDS + 5.0)

    def test_other_browsers_are_never_touched(self):
        other_click = self.OPENED.replace(self.KEY, "ffffffffffff")
        call, calls = self.fake({"surf-mine": ("https://example.com/", 4), "surf-old": (other_click, 1)})
        self.assertEqual(self.run_dismiss(call), "not found")
        self.assertFalse(any(c[0] == "close-surface" or c[:2] == ["browser", "back"] for c in calls))

    def test_view_page_without_opened_is_never_closed(self):
        plain = f"http://obsidian.localhost:7472/view?file=workstreams/demo/note.md&k={self.KEY}"
        call, calls = self.fake({"surf-view": (plain, 1)})
        self.assertEqual(self.run_dismiss(call), "not found")

    def test_other_hosts_are_never_closed(self):
        lookalike = self.OPENED.replace("obsidian.localhost", "example.com")
        call, calls = self.fake({"surf-x": (lookalike, 1)})
        self.assertEqual(self.run_dismiss(call), "not found")

    def test_wmux_absent_is_unavailable(self):
        self.assertEqual(self.run_dismiss(lambda args: None), "unavailable")

    def test_off_switch_keeps_the_split(self):
        call, calls = self.fake({"surf-new": (self.OPENED, 1)})
        with mock.patch.dict(os.environ, {nl.CLOSE_PANEL_ENV: "off"}):
            self.assertEqual(self.run_dismiss(call), "kept (off)")
        self.assertEqual(calls, [])

    def test_sandbox_never_reaches_wmux(self):
        with mock.patch.dict(os.environ, {"SWITCHBOARD_TEST_SANDBOX": "1"}), \
                mock.patch.object(nl.subprocess, "run") as run:
            self.assertIsNone(nl.wmux_json(["list-workspaces"]))
        run.assert_not_called()

    def test_page_found_on_a_later_poll(self):
        pages = {}
        call, calls = self.fake(pages)
        seen = {"n": 0}

        def later(args):
            if args[0] == "list-workspaces":
                seen["n"] += 1
                if seen["n"] == 3:
                    pages["surf-new"] = (self.OPENED, 1)
            return call(args)

        self.assertEqual(self.run_dismiss(later, wait=10.0), "closed")

    def test_dismiss_logs_its_outcome(self):
        with mock.patch.object(nl, "dismiss_click_panel", return_value="caught"), \
                mock.patch.object(nl, "log") as log:
            nl.dismiss_in_background(self.KEY, "workstreams/demo/note.md").join(5)
        log.assert_called_once_with("panel workstreams/demo/note.md: caught")

    def test_a_click_the_hidden_catcher_took_is_left_alone(self):
        # The fix itself: the click loaded in the tab behind the CoS terminal, so nothing showed.
        self.hidden = {"surf-catcher"}
        call, calls = self.fake({"surf-catcher": (self.OPENED, 4)})
        self.assertEqual(self.run_dismiss(call), "caught")
        self.assertFalse(any(c[0] == "close-surface" or c[:2] == ["browser", "back"] for c in calls))

    def catcher_fake(self, cos_tree, title="🧭 CoS"):
        calls = []

        def call(args, **kw):
            calls.append((list(args), kw))
            if args[0] == "list-workspaces":
                return {"workspaces": [{"id": "ws-1", "title": "Worker 1"}, {"id": "ws-cos", "title": title}]}
            if args[0] == "tree":
                return {"tree": cos_tree}
            if args[0] == "new-surface":
                return {"surfaceId": "surf-new", "paneId": "pane-1"}
            return {"ok": True}

        return call, calls

    def test_catcher_is_added_behind_the_cos_terminal(self):
        call, calls = self.catcher_fake({"type": "leaf", "activeSurfaceIndex": 0,
                                         "surfaces": [{"id": "surf-term", "type": "terminal"}]})
        self.assertEqual(nl.ensure_catcher(call, port_=7472), "added")
        made = [c for c in calls if c[0][0] == "new-surface"]
        self.assertEqual(made, [(["new-surface", "--type", "browser"], {"caller": "surf-term"})])
        self.assertIn((["focus-surface", "surf-term"], {}), calls)   # the terminal stays in front
        self.assertIn((["browser", "open", "http://obsidian.localhost:7472/catcher", "--surface", "surf-new"], {}),
                      calls)

    def test_catcher_already_there_adds_nothing(self):
        call, calls = self.catcher_fake({"type": "leaf", "activeSurfaceIndex": 0, "surfaces": [
            {"id": "surf-term", "type": "terminal"}, {"id": "surf-catcher", "type": "browser"}]})
        self.assertEqual(nl.ensure_catcher(call), "present")
        self.assertFalse(any(c[0][0] == "new-surface" for c in calls))

    def test_a_shown_browser_first_is_left_alone(self):
        call, calls = self.catcher_fake({"type": "branch", "children": [
            {"type": "leaf", "activeSurfaceIndex": 0, "surfaces": [{"id": "surf-web", "type": "browser"}]},
            {"type": "leaf", "activeSurfaceIndex": 0, "surfaces": [{"id": "surf-term", "type": "terminal"}]}]})
        self.assertEqual(nl.ensure_catcher(call), "shown browser first")
        self.assertFalse(any(c[0][0] == "new-surface" for c in calls))

    def test_no_cos_workspace_adds_nothing(self):
        call, calls = self.catcher_fake({"type": "leaf", "surfaces": []}, title="Worker 2")
        self.assertEqual(nl.ensure_catcher(call), "no CoS")
        self.assertEqual(nl.ensure_catcher(lambda args, **kw: None), "unavailable")

    def test_catcher_off_switch(self):
        with mock.patch.dict(os.environ, {nl.CATCHER_ENV: "off"}):
            self.assertEqual(nl.ensure_catcher(lambda args, **kw: self.fail("no wmux call when off")), "off")

    def test_a_split_that_had_to_close_restores_the_catcher(self):
        with mock.patch.object(nl, "dismiss_click_panel", return_value="closed"), \
                mock.patch.object(nl, "ensure_catcher", return_value="added") as catcher, \
                mock.patch.object(nl, "log") as log:
            nl.dismiss_in_background(self.KEY, "workstreams/demo/note.md").join(5)
        catcher.assert_called_once_with()
        log.assert_called_once_with("panel workstreams/demo/note.md: closed; catcher added")

    def test_the_catcher_page_is_served(self):
        self.assertIn(b"Link catcher", nl.catcher_page())


if __name__ == "__main__":
    unittest.main()

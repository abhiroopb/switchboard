#!/usr/bin/env python3
"""Clickable vault-note links for terminals that open only http(s) links (wmux).

wmux turns only http(s) URLs into clickable links and opens them in its
browser panel (Settings, Browser, Links), so the file:// and obsidian:// links
in CoS reports did nothing there. review_surface.note_link_mode() picks
``http`` on wmux and renders each note link as

    http://obsidian.localhost:7472/n/<id>

Browsers (wmux's own included) resolve every *.localhost name to this
machine, so the link reaches this server, which still binds 127.0.0.1; links
stopped naming 127.0.0.1, and old 127.0.0.1 links keep working.

a 10-character id of the vault-relative path (review_surface.note_link_id), short
enough that Claude Code never wraps it. The older long form
http://127.0.0.1:7472/open?file=<vault-relative path>.md still works.

This small server answers that link: it opens the note in the Obsidian app
(obsidian://open?vault=switchboard&file=...) and, on Windows, brings Obsidian's window
to the front, because a hidden server's launch otherwise leaves it behind wmux.
The click itself opens nothing in wmux: a hidden "link catcher" tab in the CoS
pane takes it (ensure_catcher). Only when that tab is missing does a split
appear, and it closes again once Obsidian has the note (dismiss_click_panel,
the fallback). When Obsidian did not open, the page shows the whole note.
/catcher is the catcher tab's own page.
/view?file= shows the note without opening Obsidian.

Live notes: a worker's mid-task ask links a review note that is
still only in its worktree, outside the vault, where Obsidian cannot open it. On a
/n/<id> miss the bridge finds the note in a live task worktree (main's
.state/note-links/<id>.json, else a scan of live worktrees' workstreams/ and
outputs/), copies its current text to local/live-notes/<vault path> with a "Live
copy" banner, and opens that copy. Once the task lands, the same link opens main's
note, and ensure removes copies whose note has landed.

Safety: binds 127.0.0.1 only, GET only, serves only .md files inside the vault
(no path traversal, no worktrees) and sends no CORS headers. Its one write is a
live note's copy under local/live-notes/ (below).

Compare pages: ``/c/<id>`` opens the page's Obsidian compare note (the .md
image_compare.py writes beside the page) in Obsidian, like a /n/ link, once
that note is on main. Until then it serves an image_compare.py compare page (an .html
in a ``compare`` folder, review_surface.compare_rel_ok) with its local images
inlined, because a wmux pane opens only http(s) links and the page's file://
link did nothing. The id is review_surface.compare_link_id of
the page's vault-relative path; review_surface.compare_for_link_id finds main's
copy, or the live worktree copy main's .state/compare-links.json names. Only
image files are inlined, the page gets the /page CSP (no fetches, no frames),
and like a note it answers only a direct visit, never a cross-site request.
The CSP adds ``sandbox allow-scripts``, so the page runs at an opaque origin and
its script cannot read other bridge pages (notes, /view). Only images inside
main or the page's own worktree, outside the sensitive folders, are inlined
(review_surface.compare_image_ok), up to COMPARE_MAX_BYTES per page.

Local pages: ``/page/<name>`` serves one self-contained HTML file named in the
gitignored allowlist ``local/note-links-pages.json`` ({"<name>": "<vault-relative
.html path>"}), so a link in a Google Sheet can open a private local app on this
machine without uploading it. Nothing outside that list is served as HTML. A page
may be opened by a top-level click from another site (Sec-Fetch-Mode navigate,
Dest document), never framed or fetched cross-site, and COOP cuts the opener.
Its CSP blocks fetches and every subresource (connect, img, font, script src are
'none' or data:) but not navigation, and 'unsafe-inline' runs any script that
gets into the page, so an allowlisted page must never write URL text (query,
hash, name) into markup. All pages share one origin and its localStorage; link
them as http://127.0.0.1:<port>/page/<name>, because localhost is another origin.

Usage:
    python3 system/scripts/mux/note-links.py serve  [--port P]   run in the foreground
    python3 system/scripts/mux/note-links.py ensure [--port P]   start detached unless the port answers
    python3 system/scripts/mux/note-links.py status [--port P]   exit 0 when the server answers

Environment: SWITCHBOARD_NOTE_LINK_PORT (default 7472), SWITCHBOARD_VAULT_ROOT, SWITCHBOARD_VAULT_NAME,
SWITCHBOARD_NOTE_LINK_CATCHER=off (no hidden catcher tab in CoS),
SWITCHBOARD_NOTE_LINK_CLOSE_PANEL=off (keep a split a click opened).
Windows starts it at sign-in as the \\switchboard\\com.switchboard.note-links scheduled task.
"""
from __future__ import annotations

import argparse
import html
import json
import secrets
import http.client
import os
import re
import socket
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

HOST = "127.0.0.1"
DEFAULT_PORT = 7472
# What /health reports in X-Note-Links-Protocol. 2 adds /n/<id>;
# 3 brings the Obsidian window to the front on Windows;
# 4 never sends a key and cancels the raise on any key press after the click
#; 5 serves /c/<id> compare pages;
# 6 ignores the mouse and Shift, Ctrl and Alt, cancels on a typed key, another
# key after the first second, or a switch to another app, raises a running
# Obsidian without waiting for its title, and shows an "Opened in Obsidian"
# page; 7 accepts the Host obsidian.localhost, the name links
# carry now, and opens a /c/<id> page's Obsidian compare note in Obsidian
# 8 keeps a hidden "link catcher" tab in the CoS pane so a
# click opens nothing in wmux, and closes a split a click opened when the catcher
# is missing (rt-0532e042ef81); 9 opens a /n/<id> note that is still only in a
# live task worktree, through a copy at local/live-notes/ (rt-e6fff393da69); 10
# serves a click that came from the system browser (wmux's "Open links in the
# system browser" on, or Ctrl+click): Obsidian is still raised over that browser
# and the browser tab closes itself (rt-1a9b4d8ca260); a
# server that sends no header is protocol 1. ensure replaces an older server,
# and review_surface renders the long /open?file= form while one still answers.
PROTOCOL = "10"
PROTOCOL_HEADER = "X-Note-Links-Protocol"


def port() -> int:
    try:
        return int(os.environ.get("SWITCHBOARD_NOTE_LINK_PORT") or DEFAULT_PORT)
    except ValueError:
        return DEFAULT_PORT


_VAULT_ROOT: Path | None = None


def vault_root() -> Path:
    """Resolved once per process: a detached server must not spawn git per request."""
    global _VAULT_ROOT
    if _VAULT_ROOT is None:
        import review_surface

        _VAULT_ROOT = review_surface.vault_root()
    return _VAULT_ROOT


def vault_name() -> str:
    import review_surface

    return review_surface.vault_name()


def resolve_note(rel: str) -> Path | None:
    """The vault note for a vault-relative path, or None when it is not one."""
    rel = (rel or "").replace("\\", "/").lstrip("/")
    if not rel or rel.startswith(".") or "/." in rel:
        return None
    if not rel.endswith((".md", ".markdown")):
        rel += ".md"
    root = vault_root()
    path = (root / rel).resolve()
    try:
        inside = path.relative_to(root)
    except ValueError:
        return None
    if inside.parts[:2] in _BLOCKED_PREFIXES or not path.is_file():
        return None
    return path


def note_for_id(link_id: str) -> str | None:
    """Vault-relative note path for a /n/<id> link (review_surface.note_for_link_id)."""
    import review_surface

    return review_surface.note_for_link_id(link_id, vault_root())


# Obsidian notices a new file within about a second; opening it sooner can find nothing.
LIVE_SETTLE_SECONDS = 1.0


def live_note_for_id(link_id: str) -> str | None:
    """For a /n/<id> link whose note is not on main but is in a live task worktree
    (a mid-task ask): copy the note's current text into the vault
    at local/live-notes/<vault path> and return that copy's vault path, so Obsidian
    can open it. None when no live task holds the note."""
    import time

    import review_surface

    found = review_surface.live_note_for_link_id(link_id, vault_root())
    if found is None:
        return None
    rel, live, checkout = found
    try:
        mirror, created = review_surface.mirror_live_note(rel, live, checkout, vault_root())
    except OSError as exc:
        log(f"live copy {rel}: failed ({exc.__class__.__name__})")
        return None
    log(f"live copy {rel}: from {checkout.name}")
    if created:
        time.sleep(LIVE_SETTLE_SECONDS)
    return mirror


PAGES_FILE = ("local", "note-links-pages.json")
_BLOCKED_PREFIXES = ((".amp", "worktrees"), ("notes", "sensitive"), ("notes", "chrome-tabs"))
PAGE_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "img-src data: blob:; font-src data:; connect-src 'none'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'")


def resolve_page(name: str) -> Path | None:
    """The allowlisted local HTML page for a /page/<name> link, or None.
    The list is read per request, so adding a page needs no restart."""
    import json

    name = (name or "").strip("/")
    if not name or not all(ch.isalnum() or ch in "-_" for ch in name):
        return None
    root = vault_root()
    try:
        pages = json.loads((root.joinpath(*PAGES_FILE)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rel = pages.get(name) if isinstance(pages, dict) else None
    if not isinstance(rel, str):
        return None
    rel = rel.replace("\\", "/").lstrip("/")
    if not rel.lower().endswith((".html", ".htm")) or rel.startswith(".") or "/." in rel:
        return None
    path = (root / rel).resolve()
    try:
        inside = path.relative_to(root)
    except ValueError:
        return None
    if inside.parts[:2] in _BLOCKED_PREFIXES or not path.is_file():
        return None
    return path


COMPARE_CSP = PAGE_CSP + "; sandbox allow-scripts"
# The name rendered links carry (review_surface.NOTE_LINK_PUBLIC_HOST): browsers
# resolve every *.localhost name to this machine, and the server still binds HOST.
PUBLIC_HOST = "obsidian.localhost"


def compare_note_for(page_path: Path) -> Path | None:
    """The Obsidian compare note beside a compare page (image_compare.note_path_for)
    when it is a vault note on main, so Obsidian can open it; else None."""
    try:
        rel = page_path.resolve().relative_to(vault_root()).as_posix()
    except (ValueError, OSError):
        return None
    return resolve_note(rel.rsplit(".", 1)[0] + ".md")
COMPARE_MAX_BYTES = 150 * 1024 * 1024


def compare_for_id(link_id: str) -> tuple[Path, Path] | None:
    """(page file, checkout holding it) for a /c/<id> link (review_surface.compare_page_for_link_id)."""
    import review_surface

    return review_surface.compare_page_for_link_id(link_id, vault_root())


def compare_body(path: Path, checkout: Path) -> bytes:
    """The compare page with its local images inlined (image_compare.inline_images),
    so the page shows them over http, where file:// and relative image paths do not load."""
    import image_compare
    import review_surface

    roots = list(dict.fromkeys([vault_root().resolve(), checkout.resolve()]))
    text = path.read_text(encoding="utf-8", errors="replace")
    return image_compare.inline_images(
        text, path.parent, only_images=True, max_total=COMPARE_MAX_BYTES,
        allow=lambda p: review_surface.compare_image_ok(p, roots)).encode("utf-8")


def obsidian_uri(rel: str) -> str:
    return (f"obsidian://open?vault={quote(vault_name(), safe='')}"
            f"&file={quote(rel[:-3] if rel.endswith('.md') else rel, safe='/')}")


def open_in_obsidian(rel: str) -> bool:
    """Ask the Obsidian app to open the note. True when the launch went out.
    On Windows the caller then runs after_open, which brings Obsidian forward."""
    uri = obsidian_uri(rel)
    try:
        if IS_WINDOWS:
            os.startfile(uri)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-g", uri])
        else:
            subprocess.Popen(["xdg-open", uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


RAISE_WAIT_SECONDS = 8.0
IS_WINDOWS = os.name == "nt"
# The raise guard. The owner's own click, and keys that arrive
# with it, never cancel the raise: keys in the first GRACE_SECONDS are ignored,
# and mouse movement and buttons are not watched at all. A keystroke after that
# cancels the raise, and so does the owner switching to another window (a click
# elsewhere shows up as that). The raise also waits until no key has been down
# for QUIET_SECONDS, so Obsidian never comes up in the middle of a burst of typing.
GRACE_SECONDS = 1.0
QUIET_SECONDS = 0.4
# Keys that never put text in a note or run a note command: Shift, Ctrl and Alt
# alone (the Ctrl of a Ctrl+click), the lock keys, browser, volume and media keys,
# and reserved, gamepad and vendor codes (laptop hotkey drivers send 0xFF).
NOT_KEYSTROKES = frozenset((
    0x10, 0x11, 0x12, *range(0xA0, 0xA6),
    0x14, 0x90, 0x91,
    *range(0xA6, 0xB8),
    0x0A, 0x0B, 0x0E, 0x0F, *range(0x3A, 0x41), 0x5E, *range(0x88, 0x90), *range(0x97, 0xA0),
    0xB8, 0xB9, *range(0xC3, 0xDB), 0xE0, 0xE8, 0xFF))
WATCHED_KEYS = tuple(vk for vk in range(8, 255) if vk not in NOT_KEYSTROKES)


def keystroke_label(vk: int) -> str:
    """How the log names a key: never which letter, digit or symbol was typed."""
    if (0x30 <= vk <= 0x5A or 0x60 <= vk <= 0x6F or 0xBA <= vk <= 0xE2
            or vk in (0x08, 0x09, 0x0D, 0x20, 0xE5, 0xE7)):
        return "a typing key"
    return f"key 0x{vk:02X}"


class KeyWatch:
    """Notices a keystroke after the click.

    A raised Obsidian takes every keystroke that follows. Once a stray
    "[]()" (Obsidian's Ctrl+K, Insert Markdown link) landed in the Windows issue
    log while Obsidian held focus. The first guard cancelled on any key or
    mouse-button press with no grace, and the owner's own clicks tripped it every
    time (note-links.server.log: "opened (owner moved
    on)" after 360 to 6985 ms). Now:

    - mouse movement and buttons are not watched (the foreground check in
      raise_obsidian covers a click in another window);
    - keys down at the click never cancel; each counts once released and
      pressed again;
    - a typing key (letters, digits, symbols, space, Enter, Tab, Backspace)
      cancels at any time; other keys (arrows, F-keys, Esc, Win) cancel only
      after the first ``grace_s`` seconds;
    - ``quiet()`` is false while a watched key is down or for ``quiet_s`` seconds
      after the last one, and the raise waits for it.

    ``state`` is GetAsyncKeyState: bit 0x8000 means down now, bit 0x0001 pressed
    since the last call. ``foreground`` returns the foreground window, read once
    at the click."""

    def __init__(self, state, grace_s: float = GRACE_SECONDS, quiet_s: float = QUIET_SECONDS,
                 clock=None, foreground=None) -> None:
        import time

        self.state = state
        self.clock = clock or time.monotonic
        self.started = self.clock()
        self.grace_until = self.started + grace_s
        self.quiet_s = quiet_s
        self.pressed = False
        self.why = ""
        self.ignored = 0
        self.last_key: float | None = None
        self.fg_at_click = 0
        if foreground is not None:
            try:
                self.fg_at_click = int(foreground() or 0)
            except Exception:
                self.fg_at_click = 0
        # Reading every key clears its "pressed since the last call" bit.
        self.held = {vk for vk in WATCHED_KEYS if self.state(vk) & 0x8000}
        # Keys down at the click and never released: a missed key-up (after a UAC
        # prompt or remote desktop) must not block every raise, so quiet() skips them.
        self.from_click = set(self.held)
        self.down = set(self.held)

    def poll(self) -> bool:
        """True once the owner has pressed a key after the grace period."""
        if self.pressed:
            return True
        now = self.clock()
        in_grace = now < self.grace_until
        down = set()
        for vk in WATCHED_KEYS:
            bits = self.state(vk) & 0xFFFF
            if bits & 0x8000:
                down.add(vk)
            if vk in self.held:
                if bits & 0x8000:
                    continue  # still held since the click or the grace period (auto-repeat sets 0x0001 too)
                # Released: its next press counts. Bit 0x0001 here is usually the last
                # auto-repeat, so it never cancels; the quiet timer restarts instead.
                self.held.discard(vk)
                self.from_click.discard(vk)
                self.last_key = now
                continue
            if not bits & 0x8001:
                continue
            # A typing key cancels at any time: only
            # other keys get the grace period.
            if in_grace and keystroke_label(vk) != "a typing key":
                self.ignored += 1
                self.last_key = now
                if bits & 0x8000:
                    self.held.add(vk)  # counts only once released and pressed again
                continue
            self.pressed = True
            self.why = f"owner typed: {keystroke_label(vk)} at {int((now - self.started) * 1000)} ms"
            break
        self.down = down
        return self.pressed

    def quiet(self) -> bool:
        """No watched key is down (keys down since the click aside), and none was
        pressed in the last ``quiet_s`` seconds. A small epsilon keeps float
        rounding from costing an extra poll.

        Bit 0x0001 of GetAsyncKeyState is shared by every program and Microsoft
        calls it unreliable; the 50 ms poll of the down bit (0x8000) is the guard
        this relies on, and 0x0001 only adds taps shorter than one poll."""
        if self.down - self.from_click:
            return False
        return self.last_key is None or self.clock() - self.last_key >= self.quiet_s - 1e-9


def key_watch() -> "KeyWatch | None":
    """A KeyWatch started now (Windows), else None. The handler starts it before
    the launch so a press while Obsidian starts is seen too."""
    if not IS_WINDOWS:
        return None
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32")
        user32.GetAsyncKeyState.argtypes, user32.GetAsyncKeyState.restype = (ctypes.c_int,), ctypes.c_short
        user32.GetForegroundWindow.argtypes, user32.GetForegroundWindow.restype = (), ctypes.c_void_p
        return KeyWatch(user32.GetAsyncKeyState, foreground=user32.GetForegroundWindow)
    except Exception:
        return None


def focus_moved(at_click: int, now: int, target: int, is_obsidian, same_app=None) -> bool:
    """True when the owner switched to another app after the click: the
    foreground is not the window they clicked in, another window of that app
    (``same_app``, a wmux popup), or Obsidian. An unknown window (0) on either
    side never counts."""
    if not at_click or not now or now in (at_click, target):
        return False
    return not is_obsidian(now) and not (same_app is not None and same_app(now))


def input_tick() -> int:
    """GetTickCount on Windows (milliseconds, wraps every 49 days), else 0."""
    if not IS_WINDOWS:
        return 0
    import ctypes

    return int(ctypes.WinDLL("kernel32").GetTickCount())


# Clicks from the system browser (rt-1a9b4d8ca260). wmux's one link setting,
# Settings > Browser > Links > "Open links in the system browser", sends every
# clicked http(s) link to the Windows default browser (Brave, for example), and Ctrl+click
# does the opposite of the setting. A note link then reaches this server from
# Brave, not from wmux's panel: Brave comes to the front first, which the raise
# would read as "owner switched to brave.exe" and leave Obsidian behind, and the
# "Opened in Obsidian" page would stay behind as a Brave tab. So a request whose
# User-Agent is a browser but not wmux's own (wmux's says "wmux/" and
# "Electron/") counts the system browser's window as part of the click, and its
# page closes its own tab (a tab the OS opened has one history entry, so
# window.close() is allowed) once Obsidian takes the front (the tab's blur), or
# after CLOSE_TAB_MS, longer than the raise's wait. A fixed short timer could
# close a one-tab Brave window before a cold Obsidian showed, and the window
# Windows brought up next read as a switch away (code review, rt-1a9b4d8ca260).
# A key, a click or "Show the note here" in the tab keeps it open.
SYSTEM_BROWSER_EXES = frozenset({"brave.exe", "chrome.exe", "msedge.exe", "firefox.exe",
                                 "vivaldi.exe", "opera.exe", "arc.exe"})
CLOSE_TAB_MS = 9000   # longer than RAISE_WAIT_SECONDS
# The tab's script: fixed text, no request data in it; never runs in wmux's panel.
CLOSE_TAB_SCRIPT = (
    r"<script>(function(){if(/Electron\/|wmux\//i.test(navigator.userAgent))return;"
    r"var stay=false,shut=function(){if(!stay)window.close();},keep=function(){stay=true;};"
    r"addEventListener('blur',shut);setTimeout(shut," + str(CLOSE_TAB_MS) + r");"
    r"addEventListener('keydown',keep);addEventListener('mousedown',keep);"
    r"var d=document.querySelector('details');if(d)d.addEventListener('toggle',keep);})();</script>")


def from_system_browser(user_agent: str) -> bool:
    """True for a click that reached this server from a browser other than the
    wmux panel: a browser User-Agent (Mozilla/...) without wmux's "wmux/" or
    "Electron/" tokens. An empty or tool User-Agent (curl, urllib) is not one."""
    ua = (user_agent or "").strip()
    if not ua.startswith("Mozilla/"):
        return False
    low = ua.lower()
    return "electron/" not in low and "wmux/" not in low


def part_of_click(hwnd, click_pid: int, pid_of, exe_name, browser_ok: bool) -> bool:
    """True when the foreground window ``hwnd`` belongs to the click: the app the
    owner clicked in (``click_pid``), or, for a click that came through the
    system browser (``browser_ok``), any window of a known browser."""
    if click_pid and pid_of(hwnd) == click_pid:
        return True
    return bool(browser_ok) and str(exe_name(hwnd) or "").lower() in SYSTEM_BROWSER_EXES


def after_open(rel: str, watch: "KeyWatch | None", browser_ok: bool = False) -> str:
    """What happened after a launch: "front" when Obsidian came to the front
    showing the note, "opened" when the front is unconfirmed, "opened (owner
    typed: ...)" or "opened (owner switched to ...)" when the owner moved on
    after the click (KeyWatch, focus_moved), so Obsidian was left where it was.

    Windows: the owner clicks the link in wmux, but this server
    runs hidden, so Windows let no window come forward and Obsidian switched to
    the note behind wmux. The server waits for Obsidian's window to show the note
    and raises it. This is the one focus change the owner asked for: a click on
    an Open in Obsidian link brings Obsidian up. It never sends a key
   ."""
    if not IS_WINDOWS or watch is None:
        return "opened"
    click = next_click()
    try:
        return raise_obsidian(Path(rel).stem, vault_name(), watch,
                              superseded=lambda: latest_click() != click, browser_ok=browser_ok)
    except Exception:  # best effort: the note is already open in Obsidian
        return "opened"


# Clicks that open nothing in wmux. wmux 2.69 and 2.70 (the
# same renderer) handle a clicked http(s) link in their own UI before any
# request reaches this server: a workspace with no browser gets a new browser
# split, and one with a browser has the first one navigated, without bringing it
# forward. file:// and obsidian:// links are not clickable at all, a file path
# opens wmux's own markdown pane, and the only setting sends every link to the
# system browser. So the server keeps a "link catcher": one browser tab in the
# CoS pane, behind the terminal. A click then loads in that hidden tab, this
# server opens Obsidian, and nothing appears in wmux (ensure_catcher, run by
# `ensure` every 10 minutes and after any click a split had to absorb).
# Fallback when the catcher is missing: the click's split is closed again
# (dismiss_click_panel), found by the one-time key in this click's redirect.
CLOSE_PANEL_ENV = "SWITCHBOARD_NOTE_LINK_CLOSE_PANEL"
CATCHER_ENV = "SWITCHBOARD_NOTE_LINK_CATCHER"
CATCHER_PATH = "/catcher"
CLOSE_PANEL_WAIT_SECONDS = 6.0
CLOSE_PANEL_POLL_SECONDS = 0.3
BACK_POLL_SECONDS = 0.3
BACK_EXTRA_SECONDS = 4.0   # a step back may finish after the search window
BACK_MAX_STEPS = 5
WMUX_CALL_TIMEOUT = 8.0
BRIDGE_HOSTS = (HOST, "localhost", PUBLIC_HOST)
COS_TITLE = re.compile(r"(?<![\w-])CoS(?![\w-])")


def close_panel_enabled() -> bool:
    return (os.environ.get(CLOSE_PANEL_ENV) or "").strip().lower() not in ("off", "0", "false", "no")


def catcher_enabled() -> bool:
    return (os.environ.get(CATCHER_ENV) or "").strip().lower() not in ("off", "0", "false", "no")


def wmux_json(args: list[str], timeout: float = WMUX_CALL_TIMEOUT, caller: str | None = None):
    """Run one wmux CLI verb and return its JSON, or None. Never under
    SWITCHBOARD_TEST_SANDBOX=1, and with no console window: the server runs hidden,
    and a window flashing up would take the owner's focus. `caller` runs the verb
    as that surface (WMUX_SURFACE_ID), which places a new surface in its workspace."""
    import lib.mux as mux

    if mux.sandboxed():
        return None
    argv, extra = mux.wmux_cli()
    if not argv:
        return None
    env = {**os.environ, **extra}
    env.pop("WMUX_SURFACE_ID", None)
    env.pop("CMUX_SURFACE_ID", None)
    if caller:
        env["WMUX_SURFACE_ID"] = caller
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0
    try:
        result = subprocess.run(mux.runnable([*argv, *args]), capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout,
                                stdin=subprocess.DEVNULL, env=env, creationflags=flags)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout or "null")
    except ValueError:
        return None


def leaves(tree) -> list[dict]:
    """The leaf panes of a wmux split tree, left to right (wmux's own order)."""
    if not isinstance(tree, dict):
        return []
    if tree.get("type") == "leaf":
        return [tree]
    out: list[dict] = []
    for child in tree.get("children") or []:
        out += leaves(child)
    return out


def browser_surfaces(call=wmux_json) -> list[tuple[str, bool]] | None:
    """(surface id, shown) for every browser in every workspace's split tree, the
    active workspace's first (a click lands there); shown is False for a tab
    behind another tab in its pane. None when wmux does not answer."""
    listing = call(["list-workspaces"])
    if not isinstance(listing, dict):
        return None
    spaces = [w for w in listing.get("workspaces") or [] if isinstance(w, dict) and w.get("id")]
    spaces.sort(key=lambda w: not w.get("isActive"))
    found: list[tuple[str, bool]] = []
    for space in spaces:
        tree = call(["tree", "--workspace", str(space["id"])])
        for leaf in leaves(tree.get("tree") if isinstance(tree, dict) else None):
            surfaces = [s for s in leaf.get("surfaces") or [] if isinstance(s, dict)]
            active = leaf.get("activeSurfaceIndex") or 0
            for i, surface in enumerate(surfaces):
                if surface.get("type") == "browser" and surface.get("id"):
                    found.append((str(surface["id"]), i == active))
    return found


def surface_page(surface: str, call=wmux_json) -> tuple[str, int] | None:
    """(location.href, history.length) of one browser surface, or None (also for a
    reply of an unexpected shape, so one odd surface never ends the search)."""
    out = call(["browser", "eval", "JSON.stringify([location.href, history.length])", "--surface", surface])
    if not isinstance(out, dict):
        return None
    try:
        href, length = json.loads(out.get("result") or "null")
        return str(href), int(length)
    except (TypeError, ValueError):
        return None


def is_opened_page(href: str, key: str | None = None) -> bool:
    """True when href is this server's "Opened in Obsidian" page; with key, only
    the page of the click that carried that one-time key."""
    parts = urlsplit(href)
    if parts.path != "/view" or (parts.hostname or "") not in BRIDGE_HOSTS:
        return False
    query = parse_qs(parts.query)
    if (query.get("opened") or [""])[0] != "1":
        return False
    return key is None or (query.get("k") or [""])[0] == key


def is_blank(href: str) -> bool:
    """A page that holds nothing of the owner's: about:blank and wmux's empty start."""
    return urlsplit(href).scheme in ("about", "") or href in ("about:blank", "")


def step_back(surface: str, href: str, call, clock, sleep, deadline: float) -> str:
    """Step a browser that held pages before the click back past every opened
    page. "back" when it shows another page, "blank" when it reached an empty
    start (closing is then safe), "back pending" when it did not move in time
    (a slow site or an error page): the pane is left alone, never closed."""
    for _ in range(BACK_MAX_STEPS):
        if call(["browser", "back", "--surface", surface]) is None:
            return "back pending"
        while True:
            sleep(BACK_POLL_SECONDS)
            after = surface_page(surface, call)
            if after is not None and after[0] != href:
                break
            if clock() >= deadline:
                return "back pending"
        href = after[0]
        if is_blank(href):
            return "blank"
        if not is_opened_page(href):
            return "back"
    return "back pending"


def dismiss_click_panel(key: str, wait: float = CLOSE_PANEL_WAIT_SECONDS, call=wmux_json,
                        clock=None, sleep=None) -> str:
    """Where this click's opened page landed, and what was done about it.
    "caught" when a hidden tab (the link catcher) holds it: nothing showed, so
    nothing is touched. For a shown browser (the fallback): "closed" when its
    split was closed, "back" when it held pages before the click and shows one
    of them again, "back pending" when it did not step back in time (it stays as
    it is). "not found" when no wmux browser showed the page within wait (a
    Ctrl+click to the system browser, or another terminal), "unavailable" when
    wmux never answered, "kept (off)" when SWITCHBOARD_NOTE_LINK_CLOSE_PANEL=off.
    One hard deadline covers every wmux call."""
    import time

    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    if not close_panel_enabled():
        return "kept (off)"
    deadline = clock() + wait
    hard = deadline + BACK_EXTRA_SECONDS

    def bounded(args: list[str]):
        left = hard - clock()
        if left <= 0:
            return None
        return call(args, timeout=min(WMUX_CALL_TIMEOUT, left)) if call is wmux_json else call(args)

    answered = False
    while True:
        surfaces = browser_surfaces(bounded)
        answered = answered or surfaces is not None
        for surface, shown in surfaces or []:
            if clock() >= hard:
                break
            state = surface_page(surface, bounded)
            if state is None or not is_opened_page(state[0], key):
                continue
            if not shown:
                return "caught"
            if state[1] > 1:
                stepped = step_back(surface, state[0], bounded, clock, sleep, hard)
                if stepped != "blank":
                    return stepped
            return "closed" if bounded(["close-surface", surface]) is not None else "close failed"
        if clock() >= deadline:
            return "not found" if answered else "unavailable"
        sleep(CLOSE_PANEL_POLL_SECONDS)


def ensure_catcher(call=wmux_json, port_: int | None = None) -> str:
    """Keep one hidden browser tab in the CoS pane so a note-link click opens
    nothing in wmux. "present" when the first browser wmux would use in the CoS
    workspace is already a hidden tab, "added" when one was added (behind the
    terminal), "shown browser first" when a visible browser split comes first
    (clicks go there; left alone), "no CoS" or "unavailable" otherwise, "off"
    when SWITCHBOARD_NOTE_LINK_CATCHER=off."""
    if not catcher_enabled():
        return "off"
    listing = call(["list-workspaces"])
    if not isinstance(listing, dict):
        return "unavailable"
    cos = next((w for w in listing.get("workspaces") or []
                if isinstance(w, dict) and w.get("id") and COS_TITLE.search(str(w.get("title") or ""))), None)
    if cos is None:
        return "no CoS"
    tree = call(["tree", "--workspace", str(cos["id"])])
    panes = leaves(tree.get("tree") if isinstance(tree, dict) else None)
    terminal = None
    for leaf in panes:
        surfaces = [s for s in leaf.get("surfaces") or [] if isinstance(s, dict)]
        active = leaf.get("activeSurfaceIndex") or 0
        for i, surface in enumerate(surfaces):
            if surface.get("type") == "browser":
                return "present" if i != active else "shown browser first"
            if surface.get("type") == "terminal" and terminal is None and i == active:
                terminal = str(surface.get("id") or "")
    if not terminal:
        return "no CoS"
    made = call(["new-surface", "--type", "browser"], caller=terminal)
    call(["focus-surface", terminal])   # the terminal stays in front
    surface = str(made.get("surfaceId") or "") if isinstance(made, dict) else ""
    if not surface:
        return "add failed"
    call(["browser", "open", f"http://{PUBLIC_HOST}:{port_ or port()}{CATCHER_PATH}", "--surface", surface])
    return "added"


def dismiss_in_background(key: str, rel: str) -> threading.Thread:
    """Find where the click landed, close a split if one showed, and make sure the
    next click lands in the catcher. Logs what happened."""
    def run() -> None:
        try:
            outcome = dismiss_click_panel(key)
            if outcome in ("closed", "back", "back pending", "close failed"):
                outcome += f"; catcher {ensure_catcher()}"
        except Exception as exc:  # best effort: Obsidian already has the note
            outcome = f"error {type(exc).__name__}"
        log(f"panel {rel}: {outcome}")

    thread = threading.Thread(target=run, name="note-links-dismiss", daemon=True)
    thread.start()
    return thread


def catcher_page() -> bytes:
    return page("Link catcher", "<p>This tab stays behind the CoS terminal. A click on an Open in Obsidian link "
                "loads here, out of sight, so wmux opens no panel. Switch back to the terminal tab; closing this "
                "tab brings the panel back until the next 10-minute check adds it again.</p>",
                heading="Link catcher")


def match_obsidian_title(title: str, stem: str, vault: str) -> str:
    """Obsidian titles its window "<note> - <vault> - Obsidian <version>".
    "note" when the title shows that note in that vault, "vault" when it is
    that vault's window on another note (or none), else ""."""
    suffix = re.search(r" - Obsidian(?: v?[\w.+-]+)?$", title or "")
    if not suffix:
        return ""
    head = title[:suffix.start()]
    if head == vault:
        return "vault"
    if not head.endswith(f" - {vault}"):
        return ""
    return "note" if head[:-len(f" - {vault}")] == stem else "vault"


# How long the vault's window may show another note before it is raised anyway.
# A running Obsidian behind wmux took more than 2.9 s to retitle its window for
# the new note, and the owner had started typing
# by then; raising the window first lets it switch notes in front.
NOTE_SETTLE_SECONDS = 0.3


def wait_for_window(find, wait: float, clock=None, sleep=None, cancelled=None,
                    settle: float = NOTE_SETTLE_SECONDS):
    """Poll ``find`` (returning (note_window, vault_window)). The note's window
    as soon as it shows; the vault's window once it has shown for ``settle``
    seconds without the note (Obsidian is running on another note); at ``wait``
    seconds whatever there is, else None. None at once when ``cancelled()``
    turns true (the owner moved on). Polls every 50 ms so a short key tap is
    still seen."""
    import time

    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    cancelled = cancelled or (lambda: False)
    deadline = clock() + wait
    vault_since = None
    while True:
        if cancelled():
            return None
        hwnd, fallback = find()
        if hwnd:
            return hwnd
        now = clock()
        if fallback and vault_since is None:
            vault_since = now
        if fallback and now - vault_since >= settle:
            return fallback
        if now >= deadline:
            return fallback
        sleep(0.05)


def wait_for_quiet(watch: KeyWatch, wait: float, clock=None, sleep=None, cancelled=None) -> bool:
    """Poll until ``watch.quiet()`` (no key down, none in the last moment). False
    when ``cancelled()`` turns true or ``wait`` seconds pass first."""
    import time

    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    cancelled = cancelled or watch.poll
    deadline = clock() + wait
    while True:
        if cancelled():
            return False
        if watch.quiet():
            return True
        if clock() >= deadline:
            return False
        sleep(0.05)


def raise_obsidian(stem: str, vault: str, watch: KeyWatch, wait: float | None = None,
                   superseded=None, browser_ok: bool = False) -> str:
    """Bring the Obsidian window for ``vault`` to the front once it shows ``stem``
    (see after_open). Waits up to ``wait`` seconds for the note (a cold start
    takes a few); when the title never names it, the vault's window is raised
    anyway. A keystroke after the grace period (``watch``), or a switch to
    another window, cancels the raise, before or after the window shows. The
    raise waits for a pause in typing that started inside the grace period.
    Windows only. ``browser_ok``: the click came through the system browser, so
    that browser coming to the front is part of the click, not a switch away."""
    import ctypes
    from ctypes import wintypes

    HWND, DWORD, BOOL = wintypes.HWND, wintypes.DWORD, wintypes.BOOL
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(BOOL, HWND, wintypes.LPARAM)
    for fn, args, res in (
            (user32.GetForegroundWindow, (), HWND),
            (user32.GetWindowThreadProcessId, (HWND, ctypes.POINTER(DWORD)), DWORD),
            (user32.GetWindowTextW, (HWND, wintypes.LPWSTR, ctypes.c_int), ctypes.c_int),
            (user32.IsWindowVisible, (HWND,), BOOL),
            (user32.IsIconic, (HWND,), BOOL),
            (user32.ShowWindow, (HWND, ctypes.c_int), BOOL),
            (user32.SetForegroundWindow, (HWND,), BOOL),
            (user32.BringWindowToTop, (HWND,), BOOL),
            (user32.AttachThreadInput, (DWORD, DWORD, BOOL), BOOL),
            (user32.EnumWindows, (enum_proc, wintypes.LPARAM), BOOL),
            (kernel32.GetCurrentThreadId, (), DWORD),
            (kernel32.OpenProcess, (DWORD, BOOL, DWORD), wintypes.HANDLE),
            (kernel32.QueryFullProcessImageNameW, (wintypes.HANDLE, DWORD, wintypes.LPWSTR, ctypes.POINTER(DWORD)), BOOL),
            (kernel32.CloseHandle, (wintypes.HANDLE,), BOOL)):
        fn.argtypes, fn.restype = args, res

    def is_obsidian(hwnd) -> bool:
        pid = DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = DWORD(len(buf))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return False
            return Path(buf.value).name.lower() == "obsidian.exe"
        finally:
            kernel32.CloseHandle(handle)

    def find() -> tuple:
        found: dict = {}

        def visit(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, buf, 512)
                kind = match_obsidian_title(buf.value, stem, vault)
                if kind and kind not in found and is_obsidian(hwnd):
                    found[kind] = hwnd
            return True

        user32.EnumWindows(enum_proc(visit), 0)
        return found.get("note"), found.get("vault")

    def pid_of(hwnd) -> int:
        pid = DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    click_pid = pid_of(watch.fg_at_click) if watch.fg_at_click else 0

    def exe_name(hwnd) -> str:
        handle = kernel32.OpenProcess(0x1000, False, pid_of(hwnd))
        if not handle:
            return "another window"
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = DWORD(len(buf))
            ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
            return Path(buf.value).name if ok else "another window"
        finally:
            kernel32.CloseHandle(handle)

    def same_app(hwnd) -> bool:
        return part_of_click(hwnd, click_pid, pid_of, exe_name, browser_ok)

    return raise_when_ready(
        find, watch, lambda: user32.GetForegroundWindow() or 0, is_obsidian, same_app, exe_name,
        lambda hwnd: bring_to_front(user32, kernel32, hwnd),
        RAISE_WAIT_SECONDS if wait is None else wait, superseded=superseded)


def raise_when_ready(find, watch: KeyWatch, foreground, is_obsidian, same_app, exe_name, bring,
                     wait: float, clock=None, sleep=None, superseded=None) -> str:
    """The raise's control flow, apart from Windows calls so it can be tested:
    wait for Obsidian's window (wait_for_window), then for a pause in typing
    (wait_for_quiet), check once more, and ``bring`` the window forward. A
    keystroke (``watch``), a switch to another app (focus_moved) or a newer
    click (``superseded``) stops it at any point, and the outcome says which."""
    import time

    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    superseded = superseded or (lambda: False)
    target = [0]
    why = [""]

    def stop() -> bool:
        if watch.poll():
            why[0] = watch.why
            return True
        if superseded():
            why[0] = "a newer click took over"
            return True
        fg = foreground() or 0
        if focus_moved(watch.fg_at_click, fg, target[0], is_obsidian, same_app):
            why[0] = f"owner switched to {exe_name(fg)}"
            return True
        return False

    began = clock()
    hwnd = wait_for_window(find, wait, clock, sleep, cancelled=stop)
    if why[0]:
        return f"opened ({why[0]})"
    if not hwnd:
        return "opened"
    target[0] = hwnd
    if not wait_for_quiet(watch, max(wait - (clock() - began), 1.0), clock, sleep, cancelled=stop):
        return f"opened ({why[0] or 'owner still typing'})"
    # Checked again just before the raise: a key or a switch after the window showed counts too.
    if stop():
        return f"opened ({why[0]})"
    return "front" if bring(hwnd) else "opened"


_CLICKS = [0]
_CLICKS_LOCK = threading.Lock()


def next_click() -> int:
    """A number per click; the raise for an older click stops once a newer one
    starts, so two clicks close together never both raise."""
    with _CLICKS_LOCK:
        _CLICKS[0] += 1
        return _CLICKS[0]


def latest_click() -> int:
    with _CLICKS_LOCK:
        return _CLICKS[0]


def bring_to_front(user32, kernel32, hwnd) -> bool:
    """Windows refuses SetForegroundWindow from a background process unless it
    shares input with the foreground thread or sent the last input event. Try
    the plain call, then shared input. Never a synthetic key:
    the Alt press this used to send went through the owner's keyboard state
    while they typed. When both are refused, Obsidian stays behind with the note
    open and its taskbar button flashes."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    if user32.SetForegroundWindow(hwnd) and user32.GetForegroundWindow() == hwnd:
        return True
    fg_thread = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
    me = kernel32.GetCurrentThreadId()
    attached = bool(fg_thread and fg_thread != me and user32.AttachThreadInput(me, fg_thread, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(me, fg_thread, False)
    return user32.GetForegroundWindow() == hwnd


def page(title: str, body: str, status_line: str = "", heading: str | None = None) -> bytes:
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>{html.escape(title)}</title>"
            "<style>body{font:15px/1.5 system-ui,sans-serif;margin:16px;max-width:860px;color:#1b1b1b;background:#fff}"
            "pre{white-space:pre-wrap;word-wrap:break-word;font:14px/1.5 ui-monospace,Consolas,monospace}"
            ".s{color:#555;font-size:13px}@media(prefers-color-scheme:dark){body{background:#1b1b1b;color:#e8e8e8}.s{color:#aaa}}</style>"
            f"<h3>{html.escape(title if heading is None else heading)}</h3>"
            + (f"<p class=s>{html.escape(status_line)}</p>" if status_line or heading is None else "")
            + body).encode("utf-8")


def opened_page(rel: str, text: str, close_tab: bool = False) -> bytes:
    """What the wmux panel shows after a click (rt-22c7f598a369): a short
    confirmation, not the bare /view page, with the note's text one click away
    and a link that opens and raises it again. ``close_tab``: the click came
    through the system browser, so the tab closes itself (rt-1a9b4d8ca260); the
    script is fixed text and never closes a wmux panel."""
    import review_surface

    name = Path(rel).stem
    again = f"/n/{review_surface.note_link_id(rel)}"
    body = (f"<p><b>{html.escape(name)}</b></p>"
            f"<p class=s>{html.escape(rel)}</p>"
            f"<p class=s>Not in front? <a href=\"{again}\">Open it in Obsidian again</a>"
            " or click Obsidian on the taskbar.</p>"
            f"<details><summary>Show the note here</summary>{text}</details>")
    if close_tab:
        body += "<p class=s>This tab closes once Obsidian is in front.</p>" + CLOSE_TAB_SCRIPT
    return page(f"Opened in Obsidian: {name}", body, heading="Opened in Obsidian")


_REFUSALS_LOGGED: dict[str, float] = {}
_REFUSALS_LOCK = threading.Lock()


def log_refusal_once(path: str, every_s: float = 60.0, clock=None) -> bool:
    """True at most once a minute per path, so a page that fires requests in a
    loop cannot fill the log. At most 256 paths are remembered."""
    import time

    now = (clock or time.monotonic)()
    key = path[:80]
    with _REFUSALS_LOCK:
        last = _REFUSALS_LOGGED.get(key)
        if last is not None and now - last < every_s:
            return False
        if len(_REFUSALS_LOGGED) >= 256:
            _REFUSALS_LOGGED.clear()
        _REFUSALS_LOGGED[key] = now
        return True


def log(line: str) -> None:
    """One line per open on stderr. ensure points a detached server's stderr at
    system/state/logs/note-links.server.log, so a click can be checked later."""
    import time

    try:
        print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {line}", file=sys.stderr, flush=True)
    except (OSError, ValueError, AttributeError):
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = "switchboard-note-links/1"

    def log_message(self, fmt: str, *args) -> None:  # quiet: no request log
        return

    def send(self, code: int, payload: bytes, ctype: str = "text/html; charset=utf-8", extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def allowed(self, top_level_from_anywhere: bool = False) -> bool:
        """Only a direct visit to this server. A Host other than 127.0.0.1 or
        localhost on our port is a DNS-rebinding page that wants to read notes;
        a cross-site Sec-Fetch-Site is another page firing /open (an <img> tag).
        A click in the wmux panel is a top-level visit (Sec-Fetch-Site none).
        A /page link may also be a click from another site (a Google Sheet), but
        only as a top-level document navigation, never a fetch, image, or frame."""
        port_ = self.server.server_address[1]
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in (f"127.0.0.1:{port_}", f"localhost:{port_}", f"{PUBLIC_HOST}:{port_}"):
            return False
        site = (self.headers.get("Sec-Fetch-Site") or "none").lower()
        if site in ("none", "same-origin"):
            return True
        if not top_level_from_anywhere:
            return False
        return ((self.headers.get("Sec-Fetch-Mode") or "").lower() == "navigate"
                and (self.headers.get("Sec-Fetch-Dest") or "").lower() == "document")

    def serve_page(self, name: str) -> None:
        page_path = resolve_page(name)
        if page_path is None:
            return self.send(404, page("Page not found", "", f"No local page named {name or '(empty)'}"))
        self.send(200, page_path.read_bytes(), extra={
            "Content-Security-Policy": PAGE_CSP,
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Cross-Origin-Opener-Policy": "same-origin",
            "Cross-Origin-Resource-Policy": "same-origin",
        })

    def serve_compare(self, link_id: str) -> None:
        found = compare_for_id(link_id)
        if found is None:
            return self.send(404, page("Compare page not found", "", f"No compare page with id {link_id or '(empty)'}"))
        note = compare_note_for(found[0])
        if note is not None:
            # The page's Obsidian compare note is on main: open that in Obsidian,
            # like a /n/ link, instead of serving the page into a narrow wmux split.
            return self.open_note(note)
        try:
            body = compare_body(*found)
        except OSError:
            return self.send(404, page("Compare page not found", "", "The compare page could not be read"))
        log(f"compare {found[0].name}: served")
        self.send(200, body, extra={
            "Content-Security-Policy": COMPARE_CSP,
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Cross-Origin-Opener-Policy": "same-origin",
            "Cross-Origin-Resource-Policy": "same-origin",
        })

    def do_GET(self) -> None:  # noqa: N802
        parts = urlsplit(self.path)
        is_page = parts.path.startswith("/page/")
        if not self.allowed(top_level_from_anywhere=is_page):
            # Logged: a click the owner made that never opened
            # anything shows here instead of leaving no trace at all.
            if log_refusal_once(parts.path):
                log(f"refused {parts.path[:80]}: Host {(self.headers.get('Host') or '(none)')[:80]!r}, "
                    f"Sec-Fetch-Site {(self.headers.get('Sec-Fetch-Site') or '(none)')[:40]!r}")
            return self.send(403, b"forbidden", "text/plain; charset=utf-8")
        if is_page:
            return self.serve_page(parts.path[len("/page/"):])
        if parts.path.startswith("/c/"):
            return self.serve_compare(parts.path[len("/c/"):])
        if parts.path == CATCHER_PATH:
            return self.send(200, catcher_page())
        if parts.path == "/health":
            return self.send(200, b"ok", "text/plain; charset=utf-8", extra={PROTOCOL_HEADER: PROTOCOL})
        short = parts.path.startswith("/n/")
        if parts.path not in ("/open", "/view") and not short:
            return self.send(404, page("Not found", "", "switchboard note links serve /n/<id>, /c/<id> and /open?file=<note>.md"))
        if short:
            # The short link review_surface.http_note_url renders: it
            # opens like /open, and an id that names no note is a 404 like a bad path.
            link_id = parts.path[len("/n/"):]
            rel = note_for_id(link_id) or ""
            if not rel:
                # A mid-task ask links a note still in its task's worktree.
                rel = live_note_for_id(link_id) or ""
        else:
            rel = (parse_qs(parts.query).get("file") or [""])[0]
            if parts.path == "/open" and rel and resolve_note(rel) is None:
                import review_surface

                rel = live_note_for_id(review_surface.note_link_id(rel)) or rel
        note = resolve_note(rel)
        if note is None:
            if parts.path != "/view":
                log(f"not found {parts.path[:80]}")
            return self.send(404, page("Note not found", "", f"No vault note at {rel or '(empty path)'}"))
        if parts.path == "/view":
            rel_path = note.relative_to(vault_root()).as_posix()
            text = f"<pre>{html.escape(note.read_text(encoding='utf-8', errors='replace'))}</pre>"
            query = parse_qs(parts.query)
            if (query.get("opened") or [""])[0] == "1":
                close_tab = (query.get("b") or [""])[0] == "1"
                return self.send(200, opened_page(rel_path, text, close_tab=close_tab))
            return self.send(200, page(rel_path, text))
        return self.open_note(note)

    def open_note(self, note: Path) -> None:
        """Open a vault note in Obsidian, answer with a redirect to its /view page,
        then bring Obsidian forward (Windows)."""
        rel_path = note.relative_to(vault_root()).as_posix()
        text = f"<pre>{html.escape(note.read_text(encoding='utf-8', errors='replace'))}</pre>"
        external = from_system_browser(self.headers.get("User-Agent") or "")
        started = input_tick()
        watch = key_watch()  # before the launch, so a press while Obsidian starts counts
        if not open_in_obsidian(rel_path):
            log(f"open {rel_path}: failed")
            return self.send(200, page(rel_path, text, "Obsidian did not open; the note is below."))
        # Answer first, then raise: the panel never waits on Obsidian, and the
        # redirect leaves a /view URL behind, so a reload or a restored panel tab
        # never opens Obsidian again.
        # The one-time key k names this click's page, so only the browser this
        # click opened is closed afterwards (dismiss_click_panel).
        # A click from the system browser opened no wmux panel, so there is none
        # to dismiss, and its tab closes itself (b=1).
        key = secrets.token_hex(6)
        self.send(303, b"", extra={"Location": f"/view?file={quote(rel_path, safe='/')}&opened=1&k={key}"
                                               + ("&b=1" if external else "")})
        if not external:
            dismiss_in_background(key, rel_path)
        outcome = after_open(rel_path, watch, browser_ok=external)
        took = (input_tick() - started) & 0xFFFFFFFF
        ignored = getattr(watch, "ignored", 0)
        log(f"open {rel_path}: {outcome}" + (" from the system browser" if external else "")
            + (f" after {took} ms" if IS_WINDOWS else "")
            + (f" ({ignored} key press{'es' if ignored != 1 else ''} in the first second ignored)" if ignored else ""))


# How long ensure waits on a server that holds the port but did not answer the short
# probe. Windows trims an idle server's memory, so its first request after a quiet
# spell can take 5 to 18 s under memory pressure.
SLOW_ANSWER_SECONDS = 30.0


class NoteLinksServer(ThreadingHTTPServer):
    """The bridge's server: one per port.

    HTTPServer binds with SO_REUSEADDR, and on Windows that lets a second socket
    listen on a port already in use. Every ensure whose probe missed a slow server
    started another, and connections then landed on any of them: eight were
    listening on 7472 at once. SO_EXCLUSIVEADDRUSE makes a second
    bind fail instead. POSIX SO_REUSEADDR never allows two listeners, so it stays."""

    daemon_threads = True
    if os.name == "nt":
        allow_reuse_address = False

        def server_bind(self) -> None:
            self.socket.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
            super().server_bind()


def port_held(p: int, timeout: float = 0.5) -> bool:
    """True when something accepts TCP connections on port ``p``. The kernel completes
    the handshake from the listen backlog, so this is fast even while the server's
    process is paged out and its /health reply is slow."""
    try:
        with socket.create_connection((HOST, p), timeout=timeout):
            return True
    except OSError:
        return False


def answers(p: int, timeout: float = 1.5) -> bool:
    return protocol(p, timeout) is not None


def protocol(p: int, timeout: float = 1.5) -> str | None:
    """The protocol the server on port ``p`` speaks ("1" when it sends none), or None when nothing answers."""
    try:
        with urllib.request.urlopen(f"http://{HOST}:{p}/health", timeout=timeout) as resp:
            return (resp.headers.get(PROTOCOL_HEADER) or "1").strip() if resp.status == 200 else None
    except (OSError, http.client.HTTPException):
        return None


def _protocol_number(value: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 1


def _serves_port(cmdline: str, p: int) -> bool:
    import re

    # The interpreter, optional flags, then note-links.py as the script and serve as its
    # command: a `python -c` whose code only mentions the script never matches.
    if not re.match(r'\s*(?:"[^"]*(?:python[\w.]*|\bpy(?:\.exe)?)"|[^"\s]*python[\w.]*|[^"\s]*\bpy(?:\.exe)?)(?:\s+-[XW]\s*\S+|\s+-\d[\d.]*|\s+-(?![cm]\b)[A-Za-z]+)*'
                    r'\s+(?:"[^"]*note-links\.py"|[^"\s]*note-links\.py)\s+serve\b',
                    cmdline, re.IGNORECASE):
        return False
    m = re.search(r"--port[= ]+(\d+)", cmdline)
    return int(m.group(1)) == p if m else p == DEFAULT_PORT


def stop_stale(p: int) -> list[str]:
    """Stop an older note-links server on port ``p`` so ensure can start this one.
    Only a process whose command line is note-links.py serve on that port is stopped."""
    import dataclasses

    import task_leftovers

    stopped = []
    for proc in task_leftovers.snapshot():
        if proc.pid != os.getpid() and proc.name.lower().startswith("python") and _serves_port(proc.cmdline, p):
            why = task_leftovers.kill(dataclasses.asdict(proc))
            stopped.append(f"{proc.pid}: {why or 'stopped'}")
    return stopped


def serve(p: int) -> int:
    vault_root()  # resolve before serving
    server = NoteLinksServer((HOST, p), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def server_log():
    """The detached server's stderr: system/state/logs/note-links.server.log when
    that folder exists, else nowhere."""
    logs = vault_root() / "system" / "state" / "logs"
    try:
        return open(logs / "note-links.server.log", "a", encoding="utf-8") if logs.is_dir() else subprocess.DEVNULL
    except OSError:
        return subprocess.DEVNULL


def prune_live_copies() -> None:
    """Remove live note copies whose note has landed, or that are old (best effort)."""
    try:
        import review_surface

        review_surface.prune_live_mirrors(vault_root())
    except Exception:  # noqa: BLE001  (housekeeping never fails ensure)
        pass


def ensure(p: int) -> int:
    running = protocol(p)
    if running is None and port_held(p):
        # A server holds the port but missed the short probe: wait for it rather
        # than start a second one beside it.
        running = protocol(p, SLOW_ANSWER_SECONDS)
        if running is None:
            stopped = stop_stale(p)
            print(f"note links: replacing a server that holds the port but does not answer ({', '.join(stopped) or 'no process found'})")
    if running is not None and _protocol_number(running) >= _protocol_number(PROTOCOL):
        # The same or a newer server: an older checkout's ensure never replaces it.
        print(f"note links: already serving on http://{HOST}:{p}")
        return 0
    if running is not None:
        # An older server (it predates /n/<id> links) keeps answering until stopped.
        stopped = stop_stale(p)
        print(f"note links: replacing protocol {running} server ({', '.join(stopped) or 'no process found'})")
        import time

        for _ in range(40):
            if protocol(p, 0.5) is None:
                break
            time.sleep(0.25)
        else:
            print(f"note links: protocol {running} server still answers on http://{HOST}:{p}", file=sys.stderr)
            return 1
    cmd = [sys.executable, str(Path(__file__).resolve()), "serve", "--port", str(p)]
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": server_log(), "close_fds": True}
    if os.name == "nt":
        # A hidden console its children share (DETACHED_PROCESS left git without one
        # and every request stalled).
        kwargs["creationflags"] = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    # The parent resolves the vault (git) so the detached child never has to.
    kwargs["env"] = {**os.environ, "SWITCHBOARD_VAULT_ROOT": str(vault_root())}
    subprocess.Popen(cmd, **kwargs)
    if hasattr(kwargs["stderr"], "close"):
        kwargs["stderr"].close()  # the child holds its own copy
    import time

    for _ in range(40):
        if answers(p, 0.5):
            print(f"note links: started on http://{HOST}:{p}")
            return 0
        time.sleep(0.25)  # a refused connection returns at once on macOS and Linux
    print(f"note links: did not answer on http://{HOST}:{p}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clickable vault-note links for wmux.")
    parser.add_argument("command", choices=("serve", "ensure", "status"))
    parser.add_argument("--port", type=int, default=port())
    args = parser.parse_args(argv)
    if args.command == "serve":
        return serve(args.port)
    if args.command == "ensure":
        rc = ensure(args.port)
        prune_live_copies()  # every 10 minutes from the scheduled task
        if rc == 0:
            # The link catcher (ensure_catcher): one hidden browser tab in the CoS pane,
            # so a note-link click opens nothing in wmux. Best effort, never fails ensure.
            try:
                outcome = ensure_catcher(port_=args.port)
            except Exception as exc:
                outcome = f"error {type(exc).__name__}"
            print(f"note links: catcher {outcome}")
        return rc
    ok = answers(args.port)
    print(f"note links: {'serving' if ok else 'not running'} on http://{HOST}:{args.port}")
    return 0 if ok else 1


if __name__ == "__main__":
    try:  # a console-less start must not open a window per child process (no_window.py)
        import no_window
        no_window.install()
    except ImportError:
        pass
    sys.exit(main())

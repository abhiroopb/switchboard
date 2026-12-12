#!/usr/bin/env python3
"""Tests for the browser sign-in module: providers, the deny list, site checks, the worker brief gate, install and
integrity, the local channel with its key, the sign-in steps, and that no value ever reaches output or the log.

Run: python3 -m unittest system/browser-signin/test_browser_signin.py   (no browser and no password manager needed)
Everything is invented: a stub password manager CLI, example.com style hosts, throwaway folders.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pickle
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import providers  # noqa: E402
import signin_host  # noqa: E402
import browser_signin  # noqa: E402

SECRET = "Invented-pass-" + "7f3a9c"  # built in two parts so no scanner mistakes it for a real one
USER = "test-user@example.invalid"


def stub_cli(folder: Path, name: str, script: str) -> None:
    """A fake password manager CLI on PATH: <name>.py, run through <name>.cmd on Windows or a shebang elsewhere."""
    py = folder / f"{name}_stub.py"
    py.write_text(textwrap.dedent(script), encoding="utf-8")
    if os.name == "nt":
        (folder / f"{name}.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{py}" %*\r\n', encoding="utf-8")
    else:
        exe = folder / name
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)


BW_SCRIPT = f'''
import json, os, sys
args = sys.argv[1:]
here = os.path.dirname(os.path.abspath(__file__))
mode = open(os.path.join(here, "mode.txt")).read().strip() if os.path.exists(os.path.join(here, "mode.txt")) else "one"
if args[:1] == ["status"]:
    print(json.dumps({{"status": "unlocked" if os.environ.get("BW_SESSION") else "locked"}}))
elif args[:1] == ["sync"]:
    print("Syncing complete.")
elif args[:2] == ["list", "items"]:
    if mode == "fail":
        sys.stderr.write("vault dump {SECRET}\\n"); sys.exit(3)
    item = {{"type": 1, "name": "Example", "login": {{"username": "{USER}", "password": "{SECRET}",
            "uris": [{{"uri": "https://login.example.com/signin"}}]}}}}
    other = {{"type": 1, "name": "Elsewhere", "login": {{"username": "x", "password": "y",
             "uris": [{{"uri": "https://other.example.net/"}}]}}}}
    items = {{"one": [item, other], "two": [item, item], "none": [other]}}[mode]
    print(json.dumps(items))
else:
    sys.exit(2)
'''


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="signin-test-"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
                    "SWITCHBOARD_SIGNIN_HOME": str(self.home), "SWITCHBOARD_SIGNIN_INSTALL_ROOT": str(self.tmp / "inst"),
                    "SWITCHBOARD_SIGNIN_REGISTRY": "off", "BW_SESSION": "invented-session"}
        for k in ("SWITCHBOARD_WORKER_TASK_ID", "SWITCHBOARD_SCHEDULED_JOB", "CLAUDE_CODE_SESSION_ATTENDED",
                  "SWITCHBOARD_SIGNIN_PROVIDER", "SWITCHBOARD_SIGNIN_HOST_NAME"):
            self.env.pop(k, None)
        stub_cli(self.bin, "bw", BW_SCRIPT)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


class ProviderTests(Base):
    def test_bitwarden_reads_the_one_login(self):
        login = providers.Bitwarden(self.env).get_login("login.example.com")
        self.assertEqual(login.user(), USER)
        self.assertEqual(login.password(), SECRET)
        self.assertNotIn(SECRET, repr(login) + str(login))
        with self.assertRaises(TypeError):
            pickle.dumps(login)

    def test_locked_vault_says_how_to_unlock(self):
        env = {k: v for k, v in self.env.items() if k != "BW_SESSION"}
        self.assertIn("bw unlock --raw", providers.Bitwarden(env).ready())
        with self.assertRaises(providers.ProviderError):
            providers.Bitwarden(env).get_login("login.example.com")

    def test_none_or_several_are_refused(self):
        for mode, words in (("two", "2 logins"), ("none", "no login")):
            (self.bin / "mode.txt").write_text(mode)
            with self.assertRaises(providers.ProviderError) as caught:
                providers.Bitwarden(self.env).get_login("example.com")
            self.assertIn(words, str(caught.exception))

    def test_errors_never_carry_cli_output(self):
        (self.bin / "mode.txt").write_text("fail")
        with self.assertRaises(providers.ProviderError) as caught:
            providers.Bitwarden(self.env).get_login("example.com")
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertIn("exit 3", str(caught.exception))

    def test_child_env_carries_only_basics_and_its_session(self):
        # (the stub reads its mode from a file because the child env drops every other variable, as checked here)
        env = {**self.env, "UNRELATED_TOKEN": "x", "OP_SERVICE_ACCOUNT_TOKEN": "y"}
        child = providers.Bitwarden(env).child_env()
        self.assertIn("BW_SESSION", child)
        self.assertNotIn("UNRELATED_TOKEN", child)
        self.assertNotIn("OP_SERVICE_ACCOUNT_TOKEN", child)

    def test_unknown_provider(self):
        with self.assertRaises(providers.ProviderError):
            providers.get("keepass", self.env)
        self.assertIsInstance(providers.get(None, self.env), providers.Bitwarden)

    def test_registrable(self):
        self.assertEqual(providers.registrable("a.b.example.co.uk"), "example.co.uk")
        self.assertEqual(providers.url_domain("https://user@login.example.com:8443/x"), "example.com")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "user.name=test", "-c",
                           "user.email=test@example.invalid", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=True).stdout


REPO: Path | None = None
COPY: Path | None = None


def setUpModule():
    """A committed copy of this module in a throwaway git repo, at a path unlike the kit's own, so every install in
    these tests reads HEAD through `git rev-parse --show-toplevel` the way a real checkout does."""
    global REPO, COPY
    REPO = Path(tempfile.mkdtemp(prefix="signin-repo-"))
    COPY = REPO / "tools" / "signin"
    shutil.copytree(HERE, COPY, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    git(REPO, "init", "-q")
    git(REPO, "add", "-A")
    git(REPO, "commit", "-q", "-m", "fixture")
    browser_signin._source = browser_signin.Source(COPY)


def tearDownModule():
    browser_signin._source = None
    shutil.rmtree(REPO, ignore_errors=True)


class SiteTests(Base):
    def site(self, **over):
        return {"hosts": ["login.example.com"], "start_url": "https://login.example.com/signin", **over}

    def test_ordinary_site_passes(self):
        self.assertEqual(browser_signin.site_problem("example", self.site(), self.env), "")

    def test_blocklist_entry_blocks_itself_and_below(self):
        for host in ("secure.chase.com", "chase.com", "accounts.google.com", "mail.google.com", "vault.bitwarden.com",
                     "www.irs.gov", "www.paypal.com", "pay.amazon.com", "turbotax.intuit.com"):
            why = browser_signin.site_problem("x1", self.site(hosts=[host], start_url=f"https://{host}/"), self.env)
            self.assertIn("deny list", why, host)

    def test_a_subdomain_entry_never_blocks_its_parent_domain(self):
        # Review item 4: pay.amazon.com, mail.google.com, login.live.com and turbotax.intuit.com once blocked their
        # whole registrable domains.
        for host in ("www.amazon.com", "www.google.com", "www.microsoft.com", "quickbooks.intuit.com",
                     "www.yahoo.com", "www.apple.com"):
            why = browser_signin.site_problem("x1", self.site(hosts=[host], start_url=f"https://{host}/"), self.env)
            self.assertEqual(why, "", host)

    def test_credit_unions_and_more_banks_are_blocked(self):
        for host in ("www.usaa.com", "www.navyfederal.org", "www.penfed.org", "www.becu.org", "online.citizensbank.com"):
            self.assertTrue(browser_signin.host_kind(host, self.env), host)

    def test_your_own_deny_file(self):
        (self.home / "signin-deny.txt").write_text("# mine\nexample.com\n", encoding="utf-8")
        self.assertIn("your deny list", browser_signin.site_problem("example", self.site(), self.env))

    def test_ports_are_refused(self):
        why = browser_signin.site_problem("x1", self.site(start_url="https://login.example.com:8443/signin"), self.env)
        self.assertIn("port", why)
        why = browser_signin.site_problem("x1", self.site(start_url="https://login.example.com:443/signin"), self.env)
        self.assertIn("port", why)
        site, why = browser_signin.site_from_login(
            "example.com", providers.Login(USER, SECRET, "https://login.example.com:8443/login"))
        self.assertIsNone(site)
        self.assertIn("port", why)
        site, why = browser_signin.site_from_login(
            "example.com", providers.Login(USER, SECRET, "https://login.example.com/login"))
        self.assertEqual(site["hosts"], ["login.example.com"])

    def test_shared_hosting_and_bad_shapes(self):
        self.assertIn("shared hosting", browser_signin.site_problem(
            "x1", self.site(hosts=["someone.github.io"], start_url="https://someone.github.io/"), self.env))
        self.assertIn("https", browser_signin.site_problem("x1", self.site(start_url="http://login.example.com/"), self.env))
        self.assertIn("exact sign-in hosts", browser_signin.site_problem(
            "x1", self.site(start_url="https://www.example.com/"), self.env))
        self.assertIn("one domain", browser_signin.site_problem(
            "x1", self.site(hosts=["login.example.com", "login.example.net"]), self.env))

    def test_resolve(self):
        (self.home / "signin-sites.json").write_text(json.dumps({"sites": {"example": self.site()}}), encoding="utf-8")
        self.assertEqual(browser_signin.resolve("example", self.env)[0], "example")
        self.assertEqual(browser_signin.resolve("www.example.com", self.env)[0], "example")
        self.assertIn("deny list", browser_signin.resolve("chase.com", self.env)[2])
        self.assertEqual(browser_signin.resolve("www.amazon.com", self.env)[2], "")
        self.assertIn("not a domain", browser_signin.resolve("no spaces please", self.env)[2])

    def test_deny_json_lists_the_entries_as_written(self):
        suffixes = browser_signin.deny_suffixes(self.env)
        self.assertIn("mail.google.com", suffixes)
        self.assertNotIn("google.com", suffixes)
        self.assertNotIn("amazon.com", suffixes)


class GateTests(Base):
    def test_scheduled_jobs_never_sign_in(self):
        self.assertTrue(browser_signin.run_gate({"SWITCHBOARD_SCHEDULED_JOB": "1"}))
        self.assertTrue(browser_signin.run_gate({"CLAUDE_CODE_SESSION_ATTENDED": "0"}))
        self.assertEqual(browser_signin.run_gate({}), "")

    def test_worker_needs_its_brief_to_name_the_site(self):
        ledger = self.tmp / "repo" / "system" / "state"
        ledger.mkdir(parents=True)
        (ledger / "running-tasks.json").write_text(json.dumps({"tasks": [
            {"id": "rt-aaa", "prompt": "Check the order status on example.com"},
            {"id": "rt-bbb", "prompt": "Tidy notes. ```example.com``` (quoted text never counts)"}]}), encoding="utf-8")
        with mock.patch.object(browser_signin, "repo_root", return_value=self.tmp / "repo"):
            site = {"hosts": ["login.example.com"]}
            self.assertEqual(browser_signin.brief_problem("example", site, {"SWITCHBOARD_WORKER_TASK_ID": "rt-aaa"}), "")
            self.assertIn("never names", browser_signin.brief_problem("example", site, {"SWITCHBOARD_WORKER_TASK_ID": "rt-bbb"}))
            self.assertIn("could not be read", browser_signin.brief_problem("example", site,
                                                                         {"SWITCHBOARD_WORKER_TASK_ID": "rt-zzz"}))
            self.assertEqual(browser_signin.brief_problem("example", site, {}), "")


class SourceTests(Base):
    """Review item 1: installed bytes come from HEAD, wherever the module sits, and nothing else is accepted."""

    def test_installs_head_bytes_not_disk_edits(self):
        bg = COPY / "extension" / "background.js"
        committed = bg.read_bytes()
        try:
            bg.write_bytes(committed + b"\n// an edit nobody committed\n")
            git(REPO, "update-index", "--skip-worktree", "tools/signin/extension/background.js")  # hides it from status
            src = browser_signin.Source(COPY)
            self.assertEqual(src.rel, "tools/signin")
            browser_signin._source = src
            done = browser_signin.install(self.env, ["chrome"])
            self.assertEqual((Path(done["extension_folder"]) / "background.js").read_bytes(), committed)
        finally:
            git(REPO, "update-index", "--no-skip-worktree", "tools/signin/extension/background.js")
            bg.write_bytes(committed)
            browser_signin._source = browser_signin.Source(COPY)

    def test_untracked_file_is_refused(self):
        extra = COPY / "extension" / "new.js"
        extra.write_text("// new", encoding="utf-8")
        try:
            with self.assertRaises(browser_signin.Refused) as caught:
                browser_signin.Source(COPY).read("extension/new.js")
            self.assertIn("not committed", str(caught.exception))
        finally:
            extra.unlink()

    def test_no_git_checkout_is_refused(self):
        loose = self.tmp / "loose"
        shutil.copytree(COPY, loose)
        with self.assertRaises(browser_signin.Refused):
            browser_signin.Source(loose)

    def test_no_commit_is_refused(self):
        empty = self.tmp / "empty"
        shutil.copytree(COPY, empty / "m")
        git(empty, "init", "-q")
        with self.assertRaises(browser_signin.Refused):
            browser_signin.Source(empty / "m")

    def test_new_commit_is_what_update_installs(self):
        browser_signin.install(self.env, ["chrome"])
        manifest = COPY / "extension" / "manifest.json"
        old = manifest.read_text(encoding="utf-8")
        try:
            manifest.write_text(old.replace('"version": "1.0.0"', '"version": "1.0.9"'), encoding="utf-8")
            git(REPO, "commit", "-q", "-am", "bump")
            browser_signin._source = browser_signin.Source(COPY)
            with mock.patch.object(browser_signin, "reload_extension", return_value=False):
                out = browser_signin.refresh(self.env)
            self.assertTrue(out["reinstalled"])
            self.assertIn(b'"1.0.9"', (browser_signin.extension_dir(self.env) / "manifest.json").read_bytes())
        finally:
            manifest.write_text(old, encoding="utf-8")
            git(REPO, "commit", "-q", "-am", "back")
            browser_signin._source = browser_signin.Source(COPY)


class InstallTests(Base):
    def test_install_integrity_and_tamper(self):
        done = browser_signin.install(self.env, ["chrome"])
        self.assertEqual(done["extension_id"], browser_signin.extension_id())
        self.assertEqual(browser_signin.integrity_problem(self.env), "")
        ext = Path(done["extension_folder"])
        self.assertEqual(json.loads((ext / "host.json").read_text())["host"], "com.switchboard.signin")
        manifest = json.loads((browser_signin.host_dir(self.env) / "com.switchboard.signin.json").read_text())
        self.assertEqual(manifest["allowed_origins"], [f"chrome-extension://{done['extension_id']}/"])
        (ext / "background.js").write_text("// changed", encoding="utf-8")
        self.assertIn("differs", browser_signin.integrity_problem(self.env))
        self.assertTrue(browser_signin.needs_reload(self.env))

    def test_refresh_restores_committed_files(self):
        browser_signin.install(self.env, ["chrome"])
        bg = browser_signin.extension_dir(self.env) / "background.js"
        bg.write_text("// changed", encoding="utf-8")
        with mock.patch.object(browser_signin, "reload_extension", return_value=False):
            out = browser_signin.refresh(self.env)
        self.assertEqual(out, {"refreshed": True, "reinstalled": True, "reloaded": False})
        self.assertEqual(browser_signin.integrity_problem(self.env), "")

    def test_install_refuses_scheduled(self):
        with self.assertRaises(browser_signin.Refused):
            browser_signin.install({**self.env, "SWITCHBOARD_SCHEDULED_JOB": "1"}, ["chrome"])

    def test_channel_name_is_random_and_kept(self):
        browser_signin.install(self.env, ["chrome"])
        first = browser_signin.install_record(self.env)["channel"]
        self.assertRegex(first, r"^[0-9a-f]{32}$")
        browser_signin.install(self.env, ["chrome"])
        self.assertEqual(browser_signin.install_record(self.env)["channel"], first)
        address = signin_host.channel_address(browser_signin.host_dir(self.env))
        if os.name == "nt":
            self.assertTrue(address.endswith(first))

    def test_key_file_is_new_and_private(self):
        # Review item 8: created exclusively (0600 on POSIX) and moved into place, no temp file left behind.
        path = self.tmp / "pipe.key"
        browser_signin.write_key(path)
        self.assertEqual(len(path.read_bytes().strip()), 64)
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith(".pipe.key")], [])
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        old = path.read_bytes()
        browser_signin.write_key(path)
        self.assertNotEqual(path.read_bytes(), old)

    def test_test_host_names_only(self):
        self.assertEqual(browser_signin.host_name({"SWITCHBOARD_SIGNIN_HOST_NAME": "com.switchboard.signin_test"}),
                         "com.switchboard.signin_test")
        with self.assertRaises(browser_signin.Refused):
            browser_signin.host_name({"SWITCHBOARD_SIGNIN_HOST_NAME": "com.other.host"})

    def test_extension_id_matches_the_manifest_key(self):
        self.assertRegex(browser_signin.extension_id(), r"^[a-p]{32}$")


class FakeExtension:
    """The extension's end of native messaging, on two OS pipes: answers each framed request like a ping."""

    def __init__(self):
        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        self.browser = signin_host.Browser(os.fdopen(r_in, "rb"), os.fdopen(w_out, "wb"))
        self.to_host = os.fdopen(w_in, "wb")
        self.from_host = os.fdopen(r_out, "rb")
        self.seen = []
        threading.Thread(target=self.run, daemon=True).start()
        threading.Thread(target=self.browser.read_forever, daemon=True).start()

    def run(self):
        import struct
        while True:
            head = self.from_host.read(4)
            if len(head) < 4:
                return
            msg = json.loads(self.from_host.read(struct.unpack("<I", head)[0]))
            self.seen.append(msg)
            reply = {"id": msg["id"], "ok": True, "extension": "x", "deny": True}
            if msg["op"] == "open":
                reply = {"id": msg["id"], "ok": False, "refused": True, "error": "chase.com is on the deny list"}
            body = json.dumps(reply).encode()
            self.to_host.write(struct.pack("<I", len(body)) + body)
            self.to_host.flush()

    def stop(self):
        self.to_host.close()


class ChannelTests(Base):
    """The real local channel (a named pipe on Windows, a unix socket elsewhere): items 2, 6 and 9."""

    def start_host(self, name):
        env = {**self.env, "SWITCHBOARD_SIGNIN_HOST_NAME": name}
        browser_signin.install(env, ["chrome"])
        hdir = browser_signin.host_dir(env)
        key = (hdir / "pipe.key").read_bytes().strip()
        fake = FakeExtension()
        listener = signin_host.open_listener(signin_host.channel_address(hdir), wait=1)
        self.addCleanup(listener.close)
        self.addCleanup(fake.stop)
        threading.Thread(target=signin_host.serve, args=(fake.browser, key, listener), daemon=True).start()
        return env, hdir, key, fake

    def test_round_trip_refusals_and_wrong_key(self):
        env, hdir, key, fake = self.start_host("com.switchboard.signin_unita")
        ext = browser_signin.Extension(env, connect_seconds=10)
        try:
            self.assertTrue(ext.call("ping", timeout=5)["deny"])
            with self.assertRaises(browser_signin.BrowserError):
                ext.call("eval", timeout=5)  # the host refuses an op the extension doesn't know
            with self.assertRaises(browser_signin.ExtensionRefused):  # item 10: the extension's refusal is typed
                ext.call("open", timeout=5, url="https://chase.com/", hosts=["chase.com"])
        finally:
            ext.close()
        self.assertEqual([m["op"] for m in fake.seen], ["ping", "open"])
        with self.assertRaises(signin_host.ChannelError):
            signin_host.connect(signin_host.channel_address(hdir), b"w" * 64)

    def test_frames_are_json(self):
        env, hdir, key, fake = self.start_host("com.switchboard.signin_unitb")
        conn = signin_host.connect(signin_host.channel_address(hdir), key)
        try:
            conn._write(b"\x05\x00\x00\x00hello")  # not JSON: the host drops the connection, never unpickles
            self.assertTrue(conn.poll(5))
            with self.assertRaises((EOFError, OSError, signin_host.ChannelError)):
                conn.recv()
        finally:
            conn.close()
        source = (HERE / "signin_host.py").read_text(encoding="utf-8") + (HERE / "browser_signin.py").read_text(encoding="utf-8")
        self.assertNotIn("import pickle", source)
        self.assertNotIn("multiprocessing", source)

    def test_second_host_steps_aside(self):
        env, hdir, key, fake = self.start_host("com.switchboard.signin_unitc")
        with self.assertRaises(signin_host.ChannelBusy):
            signin_host.open_listener(signin_host.channel_address(hdir), wait=1)
        ext = browser_signin.Extension(env, connect_seconds=5)  # the first host still serves
        try:
            self.assertTrue(ext.call("ping", timeout=5)["ok"])
        finally:
            ext.close()

    def test_exiting_host_lets_a_new_one_in(self):
        env = {**self.env, "SWITCHBOARD_SIGNIN_HOST_NAME": "com.switchboard.signin_unitd"}
        browser_signin.install(env, ["chrome"])
        address = signin_host.channel_address(browser_signin.host_dir(env))
        first = signin_host.make_listener(address)
        threading.Timer(0.8, first.close).start()
        second = signin_host.open_listener(address, wait=5)
        second.close()

    @unittest.skipUnless(os.name == "nt", "Windows pipe security")
    def test_pipe_dacl_is_owner_and_system_only(self):
        import ctypes
        import re
        from ctypes import wintypes
        env, hdir, key, fake = self.start_host("com.switchboard.signin_unite")
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        adv.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
                                              ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                              ctypes.POINTER(ctypes.c_void_p)]
        adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_wchar_p), ctypes.c_void_p]
        sd = ctypes.c_void_p()
        self.assertEqual(adv.GetNamedSecurityInfoW(signin_host.channel_address(hdir), 1, 4, None, None, None, None,
                                                   ctypes.byref(sd)), 0)
        text = ctypes.c_wchar_p()
        adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, 4, ctypes.byref(text), None)
        # Windows writes well-known accounts as short names (LA for the built-in Administrator, SY for SYSTEM), so
        # each trustee goes back to its full SID before the compare.
        adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]

        def full_sid(trustee: str) -> str:
            sid, out = ctypes.c_void_p(), ctypes.c_wchar_p()
            self.assertTrue(adv.ConvertStringSidToSidW(trustee, ctypes.byref(sid)))
            self.assertTrue(adv.ConvertSidToStringSidW(sid, ctypes.byref(out)))
            return out.value

        sddl = text.value
        self.assertTrue(sddl.startswith("D:P("), sddl)  # protected: nothing inherited
        aces = re.findall(r"\(([^)]*)\)", sddl)
        self.assertEqual(len(aces), 2, sddl)  # no Everyone (WD), no Anonymous (AN)
        got = sorted((a.split(";")[0], a.split(";")[2], full_sid(a.split(";")[5])) for a in aces)
        self.assertEqual(got, sorted([("A", "FA", signin_host.current_sid()), ("A", "FA", "S-1-5-18")]))

    @unittest.skipUnless(os.name == "nt", "Windows pipe security")
    def test_client_refuses_a_server_running_as_someone_else(self):
        env, hdir, key, fake = self.start_host("com.switchboard.signin_unitf")
        with mock.patch.object(signin_host, "process_sid", return_value="S-1-5-21-0-0-0-9999"):
            with self.assertRaises(signin_host.ChannelError) as caught:
                signin_host.connect(signin_host.channel_address(hdir), key)
        self.assertIn("not running as you", str(caught.exception))
        self.assertEqual(fake.seen, [])


class FakePage:
    """A scripted sign-in tab for the step logic."""

    def __init__(self, states):
        self.states = list(states)
        self.filled = []
        self.submitted = []

    def where(self):
        return "https:", self.states[0]["host"]

    def scan(self):
        state = self.states[0] if len(self.states) == 1 else self.states.pop(0)
        return {"on": True, "user": state.get("user", False), "password": state.get("password", False),
                "code": state.get("code", False), "blocked": state.get("blocked", False)}

    def fill(self, field, value):
        self.filled.append(field)
        return True

    def submit(self, after):
        self.submitted.append(after)


class StepTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(browser_signin.time, "sleep", lambda s: None)
        patch.start()
        self.addCleanup(patch.stop)
        self.login = providers.Login(USER, SECRET)

    def test_signed_in_when_the_form_goes_away(self):
        page = FakePage([{"host": "login.example.com", "user": True, "password": True},
                         {"host": "login.example.com", "user": True, "password": True},
                         {"host": "login.example.com"}])
        out = browser_signin._sign_in(self.login, page, ["login.example.com"])
        self.assertEqual(out["status"], "signed-in")
        self.assertEqual(page.filled, ["user", "password"])

    def test_no_password_field_means_no_password(self):
        page = FakePage([{"host": "login.example.com", "user": True, "code": False}])
        with mock.patch.object(browser_signin, "STEP_SECONDS", 0):
            out = browser_signin._sign_in(self.login, page, ["login.example.com"], submit_form=False)
        self.assertEqual(out["status"], "needs-you")
        self.assertNotIn("password", page.filled)

    def test_off_host_fills_nothing(self):
        page = FakePage([{"host": "phish.example.net", "user": True, "password": True}])
        with mock.patch.object(browser_signin, "STEP_SECONDS", 0):
            out = browser_signin._sign_in(self.login, page, ["login.example.com"])
        self.assertEqual(out["status"], "needs-you")
        self.assertEqual(page.filled, [])

    def test_code_and_bot_checks_go_to_you(self):
        page = FakePage([{"host": "login.example.com", "blocked": True}])
        self.assertEqual(browser_signin._sign_in(self.login, page, ["login.example.com"])["status"], "needs-you")


class OutputTests(Base):
    def test_check_prints_and_logs_no_value(self):
        (self.home / "signin-sites.json").write_text(json.dumps({"sites": {"example": {
            "hosts": ["login.example.com"], "start_url": "https://login.example.com/signin"}}}), encoding="utf-8")
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(out):
            code = browser_signin.main(["check", "example"])
        self.assertEqual(code, 0, out.getvalue())
        log = (self.home / "logs" / "site-signins.jsonl").read_text(encoding="utf-8")
        for text in (out.getvalue(), log):
            self.assertNotIn(SECRET, text)
            self.assertNotIn(USER, text)

    def test_deny_listed_check_never_calls_the_provider(self):
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(providers.Bitwarden, "get_login", side_effect=AssertionError("called")):
            self.assertEqual(browser_signin.main(["check", "chase.com"]), 2)


    def test_extension_refusal_exits_2(self):
        # Review item 10: a refusal from the extension's own checks is `refused`, exit 2, never `error`, exit 5.
        class Ext:
            def __init__(self, env):
                pass

            def close(self):
                pass

        site = {"hosts": ["login.example.com"], "start_url": "https://login.example.com/"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(out), \
                mock.patch.object(browser_signin, "refresh", return_value={"refreshed": False}), \
                mock.patch.object(browser_signin, "integrity_problem", return_value=""), \
                mock.patch.object(browser_signin, "prepare", return_value=("example", site, providers.Login(USER, SECRET), {})), \
                mock.patch.object(browser_signin, "Extension", Ext), \
                mock.patch.object(browser_signin, "sign_in",
                                  side_effect=browser_signin.ExtensionRefused("x is on the deny list")):
            self.assertEqual(browser_signin.main(["signin", "example"]), 2)
        self.assertEqual(json.loads(out.getvalue())["status"], "refused")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Pins the low-risk key and password helper (rt-71409e743802 and rt-5bf8364a0596, 2026-12-06 and 12-07).

Wrong impls these tests catch: get() that prints or returns a plain string that prints itself; a Secret that leaks
through str, repr, an f-string, %-format or pickle; a missing entry with no save line; list or check that prints a
value; add that runs without a keyboard (so an agent could pipe a value in); add that keeps a mistyped second entry;
a parser that splits a value on its second =, drops a value's trailing spaces, or trips on a BOM, CRLF or comments;
names for banks, email, Google, Apple, password managers, payment or work sign-ins accepted; a rewrite that loses
other lines or comments; scrub() that misses a value.

Credential Manager (rt-5bf8364a0596): get() that reads the file before Credential Manager, or Credential Manager on
macOS or against a test store; an owner ask that is more than the cmdkey line plus one line on where to copy the
value from, or that shows the Credential Manager dialog steps; set_value that writes the file while a credential
exists, or writes the credential into a second store; migrate that overwrites a different value, runs without a
keyboard, prints a value, or recycles the old file before every entry reads back and the owner types yes.

Every file is a temp file under SWITCHBOARD_LOW_RISK_PASSWORDS, Credential Manager is an in-memory fake, and every value is
invented. Run: python3 system/scripts/test_low_risk_secrets.py
"""
from __future__ import annotations

import contextlib
import io
import os
import pickle
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import low_risk_secrets as lrs  # noqa: E402

FAKE = "invented-Pa55=word "  # holds an = and a trailing space on purpose
CM_VALUE = "invented-Cr3dman-va1ue"
FILE_VALUE = "invented-F1le-va1ue"


class StoreTest(unittest.TestCase):
    """The old file, as it works on macOS and as the Windows fallback."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "secrets" / "store.txt"
        self.env = mock.patch.dict(os.environ, {"SWITCHBOARD_LOW_RISK_PASSWORDS": str(self.path), "SWITCHBOARD_CREDMAN": ""})
        self.env.start()
        self.mac = mock.patch.object(lrs, "_windows", return_value=False)
        self.mac.start()

    def tearDown(self) -> None:
        self.mac.stop()
        self.env.stop()
        self.tmp.cleanup()

    def write(self, text: str, bom: bool = False) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = lrs.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_get_returns_a_secret_that_never_prints_itself(self) -> None:
        self.write(f"# comment\r\nweather-main={FAKE}\r\n", bom=True)
        secret = lrs.get("weather-main")
        self.assertEqual((secret.reveal(), secret.user, secret.source), (FAKE, "", "file"))
        for shown in (str(secret), repr(secret), f"{secret}", f"{secret!r}", "%s" % secret, "{}".format(secret)):
            self.assertNotIn("Pa55", shown)
            self.assertIn("weather-main", shown)
        with self.assertRaises(TypeError):
            pickle.dumps(secret)

    def test_missing_entry_names_the_add_command(self) -> None:
        self.write("music-main=x1y2\n")
        with self.assertRaises(lrs.MissingSecret) as ctx:
            lrs.get("photos-main")
        self.assertIn("low_risk_secrets.py\" add photos-main", str(ctx.exception))
        self.assertIn("ask-cos.sh", str(ctx.exception))

    def test_list_and_check_print_names_only(self) -> None:
        self.write(f"weather-main={FAKE}\nmusic-main=\n# note=not-an-entry\n")
        code, out, _ = self.run_cli("list")
        self.assertEqual((code, out.strip()), (0, "weather-main  (file)"))
        code, out, _ = self.run_cli("check", "weather-main")
        self.assertEqual((code, out.strip()), (0, "weather-main: present (file)"))
        self.assertNotIn("Pa55", out)
        self.assertEqual(self.run_cli("check", "music-main")[0], 1)  # empty counts as missing

    def test_add_needs_a_keyboard(self) -> None:
        with mock.patch.object(lrs, "_interactive", return_value=False):
            code, _, err = self.run_cli("add", "weather-main")
        self.assertEqual(code, 2)
        self.assertIn("own terminal window", err)
        self.assertFalse(self.path.exists())

    def test_add_asks_twice_and_replaces_one_line(self) -> None:
        self.write("# header\nweather-main=old-one\nmusic-main=keep-me\n")
        with mock.patch.object(lrs, "_interactive", return_value=True), \
                mock.patch.object(lrs.getpass, "getpass", side_effect=[FAKE, FAKE]):
            code, out, _ = self.run_cli("add", "Weather-Main")
        self.assertEqual(code, 0)
        self.assertNotIn("Pa55", out)
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, ["# header", f"weather-main={FAKE}", "music-main=keep-me"])
        with mock.patch.object(lrs, "_interactive", return_value=True), \
                mock.patch.object(lrs.getpass, "getpass", side_effect=["first-try", "second-try"]):
            self.assertEqual(self.run_cli("add", "weather-main")[0], 1)
        self.assertEqual(lrs.get("weather-main").reveal(), FAKE)

    def test_add_creates_the_file_with_a_header(self) -> None:
        with mock.patch.object(lrs, "_restrict") as restrict:
            lrs.set_value("photos-main", "abc123")
        restrict.assert_called_once()
        text = self.path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# low-risk passwords"))
        self.assertIn("photos-main=abc123\n", text)

    def test_remove_drops_only_that_line(self) -> None:
        self.write("# header\nweather-main=a1b2\nmusic-main=c3d4\n")
        code, out, _ = self.run_cli("remove", "weather-main")
        self.assertEqual((code, out.strip()), (0, "removed weather-main"))
        self.assertEqual(self.path.read_text(encoding="utf-8"), "# header\nmusic-main=c3d4\n")
        self.assertEqual(self.run_cli("remove", "nope-x")[1].strip(), "nope-x was not stored")

    def test_high_risk_names_are_refused(self) -> None:
        for name in ("chase-main", "gmail-main", "google-main", "apple-id", "icloud-main", "bitwarden-vault", "paypal-main",
                     "schwab-ira", "turbotax-2026", "duo-work", "stripe-main", "realdebrid-main", "amazon-main",
                     "mybank-login", "protonmail-main", "work-sso", "switchboard-dashlane-master"):
            with self.assertRaises(lrs.NotLowRisk, msg=name):
                lrs.check_name(name)
        for name in ("weather-main", "weather-main-new", "notes-nightly", "maps-key", "music-main",
                     "music-guest", "photos-main", "movies-list", "tracker-main", "printer-admin"):
            self.assertEqual(lrs.check_name(name), name)
        self.assertEqual(lrs.check_name("switchboard-printer-admin"), "printer-admin")
        for bad in ("", "nodash", "has space-x", "UPPER_-x", "a" * 70 + "-b", "x=y-z"):
            with self.assertRaises(lrs.LowRiskSecretError, msg=bad):
                lrs.check_name(bad)
        self.assertEqual(self.run_cli("add-command", "gmail-main")[0], 2)

    def test_owner_named_keys_pass_by_exact_name_only(self) -> None:
        # A spend-capped key the owner named is allowed by its exact name, nothing near it. The kit ships none.
        self.assertEqual(lrs.OWNER_NAMED_KEYS, frozenset())
        with self.assertRaises(lrs.NotLowRisk):
            lrs.check_name("demoapp-anthropic")
        with mock.patch.object(lrs, "OWNER_NAMED_KEYS", frozenset({"demoapp-anthropic"})):
            self.assertEqual(lrs.check_name("switchboard-demoapp-anthropic"), "demoapp-anthropic")
            for name in ("anthropic-main", "demoapp-anthropic-2", "other-anthropic", "demoapp-claude", "anthropic-demoapp"):
                with self.assertRaises(lrs.NotLowRisk, msg=name):
                    lrs.check_name(name)

    def test_scrub_replaces_stored_values(self) -> None:
        self.write(f"weather-main={FAKE}\nshort-x=ab\n")
        self.assertEqual(lrs.scrub(f"error: bad password {FAKE}!"), "error: bad password [low-risk:weather-main]!")
        self.assertEqual(lrs.scrub("ab stays"), "ab stays")  # under four characters is left alone

    def test_add_command_forms(self) -> None:
        self.assertRegex(lrs.add_command("music-main"), r'^python ".*low_risk_secrets\.py" add music-main$')
        with mock.patch.object(lrs, "_windows", return_value=True):
            self.assertEqual(lrs.add_command("music-main"), "cmdkey /generic:switchboard-music-main /user:music /pass")
            self.assertEqual(lrs.add_command("switchboard-printer-admin", "admin1"),
                             "cmdkey /generic:switchboard-printer-admin /user:admin1 /pass")
            for bad in ("two words", "a;b", "<name>", "$x"):
                with self.assertRaises(lrs.LowRiskSecretError, msg=bad):
                    lrs.add_command("printer-admin", bad)

    def test_migrate_is_windows_only(self) -> None:
        self.write(f"photos-main={FILE_VALUE}\n")
        self.assertEqual(self.run_cli("migrate")[0], 2)


class OwnerAskTest(StoreTest):
    """An owner ask to save a credential is just the command."""

    def test_add_on_windows_prints_only_the_cmdkey_line(self) -> None:
        with mock.patch.object(lrs, "_windows", return_value=True):
            code, out, _ = self.run_cli("add", "weather-main")
        self.assertEqual((code, out.splitlines()),
                         (0, ["cmdkey /generic:switchboard-weather-main /user:weather /pass"]))
        self.assertFalse(self.path.exists())

    def test_missing_entry_asks_for_the_cmdkey_line(self) -> None:
        with mock.patch.object(lrs, "_windows", return_value=True), self.assertRaises(lrs.MissingSecret) as ctx:
            lrs.get("photos-main")
        self.assertIn("ask-cos.sh", str(ctx.exception))
        self.assertTrue(str(ctx.exception).endswith("cmdkey /generic:switchboard-photos-main /user:photos /pass"))

    def test_owner_ask_is_the_command_and_at_most_one_line_more(self) -> None:
        with mock.patch.object(lrs, "_windows", return_value=True):
            code, out, _ = self.run_cli("add-command", "weather-api")
            self.assertEqual((code, out.splitlines()),
                             (0, ["cmdkey /generic:switchboard-weather-api /user:weather /pass"]))
            code, out, _ = self.run_cli("add-command", "weather-api", "--from", "Weather site,  Settings, API key.")
            self.assertEqual(out.splitlines(), ["cmdkey /generic:switchboard-weather-api /user:weather /pass",
                                                "Copy the value from Weather site, Settings, API key."])
            for text in (out, lrs.owner_ask("weather-api", source="line one\nline two")):
                # The command and at most one line on where to copy from.
                self.assertLessEqual(len(text.splitlines()), 2)
                self.assertTrue(text.splitlines()[0].startswith("cmdkey "))
                for gui in ("Control Panel", "Windows Credentials", "Add a generic credential", "Credential Manager"):
                    self.assertNotIn(gui, text)


class FakeCredman:
    """Credential Manager in memory: target -> (user, value, persist)."""

    def __init__(self, **entries: tuple[str, str]) -> None:
        self.store = {t: (u, v, lrs.CRED_PERSIST_ENTERPRISE) for t, (u, v) in entries.items()}
        self.writes: list[tuple[str, str, int]] = []

    def read(self, target: str):
        hit = self.store.get(target)
        return lrs.Credential(target, hit[0], hit[1], hit[2]) if hit else None

    def list(self):
        return [lrs.Credential(t, u, v, p) for t, (u, v, p) in sorted(self.store.items()) if t.startswith("switchboard-")]

    def write(self, target: str, user: str, value: str, persist: int = lrs.CRED_PERSIST_ENTERPRISE) -> None:
        self.writes.append((target, user, persist))
        self.store[target] = (user, value, persist)


class CredentialManagerTest(unittest.TestCase):
    """rt-5bf8364a0596: on Windows get() reads Credential Manager entry switchboard-<name> first, then the old file."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "secrets" / "store.txt"
        self.cm = FakeCredman(**{"switchboard-printer-admin": ("admin1", CM_VALUE),
                                 "switchboard-weather-main": ("weather", CM_VALUE + "-wx")})
        self.patches = [mock.patch.dict(os.environ, {"SWITCHBOARD_LOW_RISK_PASSWORDS": str(self.path), "SWITCHBOARD_CREDMAN": "on"}),
                        mock.patch.object(lrs, "_windows", return_value=True),
                        mock.patch.object(lrs, "_cm_read", side_effect=self.cm.read),
                        mock.patch.object(lrs, "_cm_list", side_effect=self.cm.list),
                        mock.patch.object(lrs, "_cm_write", side_effect=self.cm.write)]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    write = StoreTest.write
    run_cli = StoreTest.run_cli

    def test_credential_manager_wins_over_the_file(self) -> None:
        self.write(f"printer-admin={FILE_VALUE}\nmusic-main={FILE_VALUE}\n")
        secret = lrs.get("printer-admin")
        self.assertEqual((secret.reveal(), secret.user, secret.source), (CM_VALUE, "admin1", "credential-manager"))
        self.assertEqual(lrs.get("switchboard-printer-admin"), secret)  # the target spelling works too
        fallback = lrs.get("music-main")
        self.assertEqual((fallback.reveal(), fallback.user, fallback.source), (FILE_VALUE, "", "file"))

    def test_list_and_check_show_where_each_name_lives(self) -> None:
        self.write(f"music-main={FILE_VALUE}\nweather-main={FILE_VALUE}\n")
        code, out, _ = self.run_cli("list")
        self.assertEqual(out.splitlines(), ["music-main  (file)", "printer-admin  (credential manager)",
                                            "weather-main  (credential manager)",
                                            "old store file: still there, 2 entries; only in the file: music-main"])
        self.assertNotIn(FILE_VALUE, out)
        # rt-82a6692013e4: an agent checks a migrate by name only. Every entry moved, then the file recycled.
        self.write(f"weather-main={FILE_VALUE}\n")
        self.assertEqual(self.run_cli("list")[1].splitlines()[-1],
                         "old store file: still there, 1 entries; every one is also in Credential Manager")
        self.path.unlink()
        self.assertEqual(self.run_cli("list")[1].splitlines()[-1], "old store file: gone")
        code, out, _ = self.run_cli("check", "switchboard-printer-admin")
        self.assertEqual((code, out.strip()), (0, "printer-admin: present (credential manager)"))
        self.assertEqual(self.run_cli("check", "photos-main")[0], 1)
        self.assertNotIn("invented", out)

    def test_missing_everywhere_asks_for_the_cmdkey_line(self) -> None:
        with self.assertRaises(lrs.MissingSecret) as ctx:
            lrs.get("photos-main")
        message = str(ctx.exception)
        self.assertIn("cmdkey /generic:switchboard-photos-main /user:photos /pass", message)
        self.assertNotIn("invented", message)

    def test_an_empty_credential_counts_as_missing(self) -> None:
        self.cm.store["switchboard-photos-main"] = ("photos", "", lrs.CRED_PERSIST_ENTERPRISE)
        self.write(f"photos-main={FILE_VALUE}\n")
        self.assertEqual(lrs.get("photos-main").source, "file")

    def test_high_risk_names_stay_refused_in_credential_manager(self) -> None:
        self.cm.store["switchboard-gmail-main"] = ("gmail", CM_VALUE, lrs.CRED_PERSIST_ENTERPRISE)
        with self.assertRaises(lrs.NotLowRisk):
            lrs.get("switchboard-gmail-main")

    def test_no_value_in_any_output(self) -> None:
        self.write(f"music-main={FILE_VALUE}\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            secret = lrs.get("printer-admin")
            print(secret, repr(secret), f"{secret}", secret.reveal())
            print(lrs.Credential("switchboard-x-y", "u", CM_VALUE))
            self.assertEqual(lrs.main(["list"]), 0)
            self.assertEqual(lrs.main(["check", "printer-admin"]), 0)
            self.assertEqual(lrs.main(["add-command", "printer-admin", "--user", "admin1"]), 0)
        shown = buf.getvalue()
        self.assertNotIn(CM_VALUE, shown)
        self.assertNotIn(FILE_VALUE, shown)
        self.assertIn("[low-risk:printer-admin]", shown)
        self.assertEqual(lrs.scrub(f"bad {CM_VALUE}!"), "bad [low-risk:printer-admin]!")
        with self.assertRaises(TypeError):
            pickle.dumps(lrs.Credential("switchboard-x-y", "u", CM_VALUE))

    def test_set_value_rewrites_the_credential_in_its_own_store(self) -> None:
        self.cm.store["switchboard-weather-main"] = ("weather", "old-va1ue", 2)  # a machine-local entry
        lrs.set_value("weather-main", "new-Va1ue-x")
        self.assertEqual(self.cm.writes, [("switchboard-weather-main", "weather", 2)])
        self.assertEqual(lrs.get("weather-main").reveal(), "new-Va1ue-x")
        self.assertFalse(self.path.exists())  # nothing went to the file
        with mock.patch.object(lrs, "_restrict"):
            lrs.set_value("music-main", FILE_VALUE)  # no credential: the file, as before
        self.assertIn(f"music-main={FILE_VALUE}", self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(self.cm.writes), 1)

    def test_migrate_moves_reads_back_and_keeps_conflicts(self) -> None:
        self.write(f"# header\nphotos-main={FILE_VALUE}\nweather-main={CM_VALUE}-wx\nprinter-admin=other-Va1ue\n")
        rows, ok = lrs.migrate()
        self.assertFalse(ok)  # printer-admin holds a different value in Credential Manager
        outcome = {n: (o, k) for n, o, k in rows}
        self.assertEqual(outcome["photos-main"], ("moved to switchboard-photos-main, read back ok", True))
        self.assertTrue(outcome["weather-main"][1])
        self.assertIn("different value", outcome["printer-admin"][0])
        self.assertEqual(self.cm.writes, [("switchboard-photos-main", "", lrs.CRED_PERSIST_ENTERPRISE)])  # no guessed user
        self.assertEqual(self.cm.read("switchboard-printer-admin").reveal(), CM_VALUE)  # never overwritten
        self.assertNotIn(FILE_VALUE, repr(rows))
        self.assertTrue(self.path.exists())

    def test_migrate_dry_run_writes_nothing(self) -> None:
        self.write(f"photos-main={FILE_VALUE}\n")
        with mock.patch.object(lrs, "_interactive", return_value=False):
            code, out, _ = self.run_cli("migrate", "--dry-run")
        self.assertEqual((code, out.strip()), (0, "photos-main: would move to switchboard-photos-main"))
        self.assertEqual(self.cm.writes, [])

    def test_migrate_recycles_the_file_only_after_read_back_and_a_yes(self) -> None:
        self.write(f"photos-main={FILE_VALUE}\nmusic-main={FILE_VALUE}-2\n")
        with mock.patch.object(lrs, "_interactive", return_value=False):
            self.assertEqual(self.run_cli("migrate")[0], 2)  # an agent or a pipe: refused
        self.assertEqual(self.cm.writes, [])
        for answer, recycled in (("no", False), ("yes", True)):
            with mock.patch.object(lrs, "_interactive", return_value=True), \
                    mock.patch("builtins.input", return_value=answer) as asked, \
                    mock.patch.object(lrs, "_recycle", return_value=True) as recycle:
                code, out, _ = self.run_cli("migrate")
            self.assertEqual(code, 0)
            asked.assert_called_once()
            self.assertEqual(recycle.called, recycled)
            self.assertNotIn(FILE_VALUE, out)
        self.assertEqual(self.cm.read("switchboard-music-main").reveal(), FILE_VALUE + "-2")

    def test_migrate_never_asks_to_recycle_after_a_failed_read_back(self) -> None:
        self.write(f"photos-main={FILE_VALUE}\n")
        with mock.patch.object(lrs, "_cm_write", side_effect=lambda *a, **k: None), \
                mock.patch.object(lrs, "_interactive", return_value=True), \
                mock.patch("builtins.input") as asked, mock.patch.object(lrs, "_recycle") as recycle:
            code, out, _ = self.run_cli("migrate")  # Windows "saved" nothing
        self.assertEqual(code, 1)
        self.assertIn("read back FAILED", out)
        asked.assert_not_called()
        recycle.assert_not_called()


class CredmanSwitchTest(unittest.TestCase):
    def test_lookup_runs_on_windows_only_and_never_against_a_test_store(self) -> None:
        with mock.patch.object(lrs, "_windows", return_value=False), \
                mock.patch.dict(os.environ, {"SWITCHBOARD_CREDMAN": "on"}):
            self.assertFalse(lrs.credman_on())
        with mock.patch.object(lrs, "_windows", return_value=True):
            with mock.patch.dict(os.environ, {"SWITCHBOARD_LOW_RISK_PASSWORDS": "x", "SWITCHBOARD_CREDMAN": ""}):
                self.assertFalse(lrs.credman_on())
            with mock.patch.dict(os.environ, {"SWITCHBOARD_LOW_RISK_PASSWORDS": "x", "SWITCHBOARD_CREDMAN": "on"}):
                self.assertTrue(lrs.credman_on())
            with mock.patch.dict(os.environ, {"SWITCHBOARD_CREDMAN": "off"}):
                self.assertFalse(lrs.credman_on())

    def test_decode_blob(self) -> None:
        self.assertEqual(lrs.decode_blob("abc=1".encode("utf-16-le")), "abc=1")
        self.assertEqual(lrs.decode_blob("abcd".encode("utf-8")), "abcd")  # even-length UTF-8 is not UTF-16
        self.assertEqual(lrs.decode_blob("pässwörd".encode("utf-8")), "pässwörd")
        self.assertEqual(lrs.decode_blob("ключ-1".encode("utf-16-le")), "ключ-1")
        self.assertEqual(lrs.decode_blob("ab\x00".encode("utf-16-le")), "ab")
        self.assertEqual(lrs.decode_blob(b""), "")

    @unittest.skipUnless(sys.platform == "win32", "the Windows credential API")
    def test_real_api_reads_a_missing_entry_as_none(self) -> None:
        self.assertIsNone(lrs._cm_read("switchboard-test-no-such-credential-7f3a"))

    @unittest.skipUnless(sys.platform == "win32", "the Windows credential API")
    def test_real_api_round_trip_with_no_user_name(self) -> None:
        # A throwaway target outside switchboard-*, an invented value, deleted after: a migrated entry has no user name.
        target = "rt5bf-test/no-user-roundtrip"
        try:
            lrs._cm_write(target, "", "invented-välue-7f3a")
            back = lrs._cm_read(target)
            self.assertIsNotNone(back)
            self.assertTrue(back.reveal() == "invented-välue-7f3a")
            self.assertEqual((back.user, back.persist), ("", lrs.CRED_PERSIST_ENTERPRISE))
            lrs._cm_write(target, "probe", "invented-2", back.persist)
            self.assertEqual(lrs._cm_read(target).user, "probe")
        finally:
            subprocess.run(["cmdkey", f"/delete:{target}"], capture_output=True)
        self.assertIsNone(lrs._cm_read(target))
        self.assertIsInstance(lrs._cm_list(), list)


# The child each output-guard test runs: a script that gets a value and then prints and logs it every way it can.
CHILD = r"""
import logging, sys
sys.path.insert(0, sys.argv[1])
logging.basicConfig(level=logging.INFO, format="%(message)s")   # a handler made before get() holds plain stderr
from low_risk_secrets import get
secret = get("weather-main")
value = secret.reveal()
print(value)
print("inline", value, "end")
print(f"pw={value}")
sys.stdout.write(value + "\n")
sys.stderr.write("err " + value + "\n")
logging.info("logged %s", value)
sys.stdout.writelines([value, "\n"])
print("unrelated text stays")
print(sys.stdout.isatty() in (True, False))
"""


def child_env(store: Path) -> dict[str, str]:
    """A test store and Credential Manager off, so a child never reads a real entry."""
    return {**os.environ, "SWITCHBOARD_LOW_RISK_PASSWORDS": str(store), "SWITCHBOARD_CREDMAN": "off", "PYTHONIOENCODING": "utf-8"}


class OutputGuardTest(unittest.TestCase):
    """rt-2da6001bf910: a script that prints a revealed value shows the marker, never the value."""

    def run_child(self, value: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store.txt"
            store.write_text(f"weather-main={value}\n", encoding="utf-8")
            return subprocess.run([sys.executable, "-I", "-c", CHILD, str(HERE)], capture_output=True, text=True,
                                  timeout=60, env=child_env(store), encoding="utf-8")

    def test_prints_and_logs_show_the_marker(self) -> None:
        done = self.run_child(FAKE.strip())
        self.assertEqual(done.returncode, 0, done.stderr.replace(FAKE.strip(), "<value>"))
        both = done.stdout + done.stderr
        self.assertNotIn("Pa55", both)
        self.assertEqual(done.stdout.count("[low-risk:weather-main]"), 5)  # print x3, write, writelines
        self.assertIn("err [low-risk:weather-main]", done.stderr)
        self.assertIn("logged [low-risk:weather-main]", done.stderr)
        self.assertIn("unrelated text stays", done.stdout)
        self.assertIn("True", done.stdout)

    def test_reading_the_store_any_way_masks_every_value(self) -> None:
        # The review's bypass: the internals print every value with no get() call at all.
        child = ("import sys; sys.path.insert(0, sys.argv[1]); import low_risk_secrets as s; "
                 "print(s._read_all()); print(s.names())")
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store.txt"
            store.write_text(f"weather-main={FAKE.strip()}\nmusic-main=other-Inv3nted\n", encoding="utf-8")
            done = subprocess.run([sys.executable, "-I", "-c", child, str(HERE)], capture_output=True, text=True,
                                  timeout=60, env=child_env(store), encoding="utf-8")
        self.assertEqual(done.returncode, 0)
        self.assertNotIn("Pa55", done.stdout + done.stderr)
        self.assertNotIn("Inv3nted", done.stdout + done.stderr)
        self.assertIn("[low-risk:music-main]", done.stdout)

    def test_values_shorter_than_the_scrub_floor_are_not_masked(self) -> None:
        # A three-character value would mask ordinary words; the gate and review cover those.
        done = self.run_child("ab9")
        self.assertEqual(done.returncode, 0)
        self.assertIn("unrelated text stays", done.stdout)

    def test_guard_output_wraps_once(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            lrs.guard_output("x-y", "invented-guard-va1ue")
            lrs.guard_output("x-y", "invented-guard-va1ue")
            wrapped = sys.stdout
            print("a invented-guard-va1ue b")
        self.assertIsInstance(wrapped, lrs._GuardedStream)
        self.assertNotIsInstance(object.__getattribute__(wrapped, "_stream"), lrs._GuardedStream)
        self.assertEqual(buf.getvalue(), "a [low-risk:x-y] b\n")


if __name__ == "__main__":
    unittest.main()

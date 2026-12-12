#!/usr/bin/env python3
"""Pins the Switchboard Files view, share payload and viewer hard-deny list (phone_files.py).

Wrong impls these catch: the Files list showing a private workstream, people/, local/, a hidden folder, a
gitignored-looking or unknown file type; a search that matches only the path, not the title; a bare file name a
report writes resolving to nothing or to a private file; an artifact folder that lets a path climb into a denied
sibling (signing, the router backups) through "..", a symlink or the config; a denied folder named in the config
being honoured; a key, certificate, .env or Dashlane file opening because it sits in an allowed folder; the share
button sending a refused file, frontmatter or an unredacted identifier; and the open log writing anything but the time and the path.

The /api/files routes are pinned in test_inbox.py (FilesRoutes).

Run: python3 system/scripts/test_phone_files.py
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import test_phone_console as tpc  # noqa: E402

PNG = tpc.PNG


def junction(target: Path, link: Path) -> bool:
    """A directory junction (Windows, no privilege needed); False where there are none."""
    try:
        import _winapi  # noqa: PLC0415
        _winapi.CreateJunction(str(target), str(link))
        return True
    except (ImportError, OSError):
        return False


class FilesBase(tpc.Base):
    def setUp(self) -> None:
        super().setUp()
        import phone_files
        self.pf = phone_files
        phone_files._cache.update(at=0.0, root="", items=[], refreshing=False)
        phone_files._memo.update(key=None, text={})
        self.art = Path(self.tmp) / "appdata-switchboard"
        self.home = Path(self.tmp) / "home"
        os.environ.update(PHONE_ARTIFACTS_DIR=str(self.art), PHONE_DENY_HOME=str(self.home),
                          INBOX_PRIVATE_DIR=str(Path(self.tmp) / "private"))
        for rel in ("ios-ports/app/docs/screenshots/notes.png", "signing/keys/shot.png",
                    "ios-ports/app/.git/shot.png"):
            (self.art / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.art / rel).write_bytes(PNG)
        (self.art / "ios-ports" / "app" / "README.md").write_text("# iOS port\n\nSteps.\n", encoding="utf-8")
        (self.art / "ios-ports" / "app" / "doc.pdf").write_bytes(b"%PDF-1.4\n")
        (self.art / "ios-ports" / "app" / "build.keystore").write_bytes(b"x")
        (self.art / "ios-ports" / "app" / ".env").write_text("A=1\n", encoding="utf-8")
        extra = {
            "system/config/phone-files.json": json.dumps({"artifact_roots": ["ios-ports", "signing", "../home", "x/y"]}),
            "workstreams/alpha/config.yaml": "name: Alpha Work\nemoji: '⚙️'\n",
            "workstreams/alpha/2026-12-10-viewer-plan.md": "---\ntitle: \"Viewer plan\"\n---\n# Viewer plan heading\n\nBody.\n",
            "workstreams/alpha/2026-12-09-older.md": "# Older note\n",
            "workstreams/alpha/dashlane-keys.md": "# Keys move\n",
            "workstreams/alpha/server.pem.md": "# not a key\n",
            "outputs/reviews/2026-12-10-cross-review.md": "# Cross review\n\nText.\n",
            "workstreams/alpha/assets/compare/shots.md": ("# Three tabs\n\n## Each image\n\n"
                                                          "1. App · CoS tab: [[workstreams/alpha/assets/pic.png]]\n"
                                                          "2. App · Leak: [[local/leak.png]]\n"),
        }
        for rel, text in extra.items():
            path = self.vault / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        old = time.time() - 3 * 86400
        os.utime(self.vault / "workstreams/alpha/2026-12-09-older.md", (old, old))

    def why(self, ref: str) -> str:
        got = self.pc.resolve(ref)
        return self.pc.refusal(got) if isinstance(got, self.pc.Target) else f"unresolved:{got}"


class Listing(FilesBase):
    def test_today_and_workstreams(self) -> None:
        data = self.pf.listing(now=time.time())
        today = [i["ref"] for i in data["today"]]
        self.assertIn("workstreams/alpha/2026-12-10-viewer-plan.md", today)
        self.assertIn("outputs/reviews/2026-12-10-cross-review.md", today)
        self.assertNotIn("workstreams/alpha/2026-12-09-older.md", today)
        alpha = next(w for w in data["workstreams"] if w["workstream"] == "alpha")
        self.assertEqual(alpha["name"], "Alpha Work")
        self.assertLessEqual(len(alpha["notes"]), self.pf.LATEST_PER_WS + 1)
        titles = {i["ref"]: i["title"] for i in data["today"]}
        self.assertEqual(titles["workstreams/alpha/2026-12-10-viewer-plan.md"], "Viewer plan")

    def test_never_listed(self) -> None:
        refs = {i["ref"] for i in self.pf.all_items(fresh=True)}
        for bad in (f"workstreams/{tpc.PRIVATE_SLUG}/CONTEXT.md", "local/notes.md", "people/someone.md",
                    "workstreams/alpha/.hidden/x.md", "workstreams/alpha/page.html", "workstreams/alpha/dashlane-keys.md"):
            self.assertNotIn(bad, refs, bad)
        # A note whose text names a private workstream may be listed by its own harmless title, but never opens.
        self.assertNotEqual(self.why("workstreams/alpha/names-private.md"), "")
        self.assertIn("workstreams/alpha/assets/compare/shots.html", refs)
        self.assertFalse(any(tpc.PRIVATE_SLUG in r or tpc.PRIVATE_NAME in json.dumps(self.pf.listing()) for r in refs))

    def test_search_matches_title_and_path(self) -> None:
        got = [i["ref"] for i in self.pf.listing("heading viewer")["results"]] or \
            [i["ref"] for i in self.pf.listing("viewer plan")["results"]]
        self.assertEqual(got, ["workstreams/alpha/2026-12-10-viewer-plan.md"])
        self.assertEqual(self.pf.listing("alpha older")["results"][0]["ref"], "workstreams/alpha/2026-12-09-older.md")
        self.assertEqual(self.pf.listing(tpc.PRIVATE_SLUG)["results"], [])

    def test_stale_list_answers_at_once(self) -> None:
        self.pf.all_items(fresh=True)
        self.pf._cache["at"] = 1.0
        started = time.time()
        self.assertTrue(self.pf.all_items())
        self.assertLess(time.time() - started, 0.5)


class Resolve(FilesBase):
    def test_bare_file_name(self) -> None:
        self.assertEqual(self.why("2026-12-10-viewer-plan.md"), "")
        self.assertEqual(self.pc.resolve("2026-12-10-viewer-plan.md").rel, "workstreams/alpha/2026-12-10-viewer-plan.md")
        self.assertEqual(self.pc.resolve("2026-12-10-viewer-plan").rel, "workstreams/alpha/2026-12-10-viewer-plan.md")
        self.assertNotEqual(self.why("CONTEXT.md"), "")          # undated names are never looked up
        self.assertNotEqual(self.why("someone.md"), "")          # people/ is never listed, so never found

    def test_bare_name_must_be_unique(self) -> None:
        """Two workstreams with the same dated name: a guess could open the wrong one, so neither opens."""
        twin = self.vault / "workstreams" / "beta" / "2026-12-10-viewer-plan.md"
        twin.parent.mkdir(parents=True, exist_ok=True)
        twin.write_text("# Twin\n", encoding="utf-8")
        self.pf.all_items(fresh=True)
        self.assertEqual(self.pf.by_file_name("2026-12-10-viewer-plan.md"), "")

    def test_artifact_root(self) -> None:
        shot = self.art / "ios-ports" / "app" / "docs" / "screenshots" / "notes.png"
        self.assertEqual(self.why(str(shot)), "")
        self.assertEqual(self.why(shot.as_uri()), "")
        self.assertEqual(self.why(str(self.art / "ios-ports" / "app" / "README.md")), "")
        for bad in (self.art / "signing" / "keys" / "shot.png",                       # denied even though configured
                    self.art / "ios-ports" / ".." / "signing" / "keys" / "shot.png",  # climbing out
                    self.art / "ios-ports" / "app" / ".git" / "shot.png",             # hidden folder
                    self.art / "ios-ports" / "app" / "doc.pdf",                       # no git to check a PDF
                    self.art / "ios-ports" / "app" / "build.keystore",
                    self.art / "ios-ports" / "app" / ".env"):
            self.assertNotEqual(self.why(str(bad)), "", str(bad))
        self.assertEqual([p.name for p in self.pf.artifact_roots()], ["ios-ports"])

    def test_artifact_symlink_escape(self) -> None:
        link = self.art / "ios-ports" / "app" / "sneaky.png"
        try:
            os.symlink(self.art / "signing" / "keys" / "shot.png", link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need privileges here")
        self.assertNotEqual(self.why(str(link)), "")

    def test_artifact_junction_escape(self) -> None:
        """A directory junction needs no privilege on Windows, so this one always runs there."""
        link = self.art / "ios-ports" / "app" / "keys"
        if not junction(self.art / "signing" / "keys", link):
            self.skipTest("no junctions on this platform")
        self.assertNotEqual(self.why(str(link / "shot.png")), "")

    def test_hard_deny(self) -> None:
        for path in (self.home / "Secure" / "x.png", self.home / "Downloads" / "Photos" / "a.jpg",
                     self.home / "Dropbox" / "Downloads" / "Photos" / "a.jpg", self.art / "router-backups" / "b.png",
                     Path("x/cert.pem"), Path("x/site.key"), Path("x/.env"), Path("x/.env.local"), Path("x/vault.kdbx"),
                     Path("x/export.dash"), Path("x/Dashlane/notes.md"), Path("x/credentials-export.md"),
                     Path("x/secrets.7z"), Path("x/id_ed25519")):
            self.assertNotEqual(self.pf.hard_deny(path), "", str(path))
        for path in (Path("workstreams/alpha/2026-12-10-viewer-plan.md"), Path("x/secret-garden-plan.md"),
                     Path("x/low-risk-secrets-plan.md")):
            self.assertEqual(self.pf.hard_deny(path), "", str(path))
        self.assertNotEqual(self.why("workstreams/alpha/dashlane-keys.md"), "")

    def test_vault_traversal_and_absolute(self) -> None:
        for ref in ("workstreams/alpha/../../local/notes.md", "..\\..\\x.md", str(self.home / "Secure" / "x.png"),
                    (self.home / "Secure" / "x.png").as_uri(), "\\\\server\\share\\x.md"):
            self.assertNotEqual(self.why(ref), "", ref)


class Share(FilesBase):
    def test_note_text(self) -> None:
        got = self.pf.share_payload("workstreams/alpha/2026-12-10-viewer-plan.md")
        self.assertEqual(got["kind"], "note")
        self.assertTrue(got["text"].startswith("# Viewer plan heading"))
        self.assertNotIn("title:", got["text"])

    def test_refused_and_redacted(self) -> None:
        for ref in ("local/notes.md", "workstreams/alpha/leak.md", f"workstreams/{tpc.PRIVATE_SLUG}/CONTEXT.md"):
            self.assertEqual(self.pf.share_payload(ref)["kind"], "refused", ref)

    def test_image_and_compare(self) -> None:
        img = self.pf.share_payload("workstreams/alpha/assets/pic.png")
        self.assertEqual((img["kind"], img["files"][0]["mime"]), ("image", "image/png"))
        self.assertTrue(img["files"][0]["url"].startswith("/file?ref="))
        cmp = self.pf.share_payload("workstreams/alpha/assets/compare/shots.html")
        self.assertEqual(cmp["kind"], "compare")
        self.assertEqual(len(cmp["files"]), 1)   # the local/ image is left out


class Log(FilesBase):
    def test_time_and_path_only(self) -> None:
        self.pf.log_open("workstreams/alpha/note.md\nfake line")
        text = (Path(self.tmp) / "private" / "phone-files.log").read_text(encoding="utf-8")
        lines = text.strip().split("\n")
        self.assertEqual(len(lines), 1)
        stamp, path = lines[0].split("\t")
        self.assertRegex(stamp, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(path, "workstreams/alpha/note.mdfake line")


class OwnerScope(FilesBase):
    """people/ profiles and private workstream notes open on the phone; every
    other deny stays, and private identifier values are never shown. Wrong impls: the switch also opening local/,
    notes/sensitive/, a hidden file, a private workstream's config.yaml or an image; an identifier line shown; a
    link out of people/; the switch off still opening them."""

    def setUp(self) -> None:
        super().setUp()
        conf = {"artifact_roots": ["ios-ports"], "show_people": True, "show_private_workstreams": True}
        (self.vault / "system/config/phone-files.json").write_text(json.dumps(conf), encoding="utf-8")
        extra = {"people/jane-doe.md": f"# Jane Doe\n\nRole: PM.\nAccount {tpc.ACCOUNT} on file.\nLikes short notes.\n",
                 "people/.hidden/x.md": "# h\n",
                 f"workstreams/{tpc.PRIVATE_SLUG}/2026-12-10-plan.md": f"# {tpc.PRIVATE_NAME} plan\n\nPay it.\n"}
        for rel, text in extra.items():
            (self.vault / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.vault / rel).write_text(text, encoding="utf-8")
        (self.vault / "people" / "face.png").write_bytes(PNG)

    def test_opens_and_withholds_identifiers(self) -> None:
        for ref in ("people/jane-doe.md", "people/jane-doe", f"workstreams/{tpc.PRIVATE_SLUG}/CONTEXT.md",
                    f"workstreams/{tpc.PRIVATE_SLUG}/2026-12-10-plan.md"):
            self.assertEqual(self.why(ref), "", ref)
        body = self.pc.render_view(self.pc.resolve("people/jane-doe.md")).decode()
        self.assertIn("Likes short notes.", body)
        self.assertNotIn(tpc.ACCOUNT, body)
        plan = self.pc.render_view(self.pc.resolve(f"workstreams/{tpc.PRIVATE_SLUG}/2026-12-10-plan.md")).decode()
        self.assertIn(tpc.PRIVATE_NAME, plan)
        self.assertNotIn(self.pc.PRIVATE_TEXT, plan)
        share = self.pf.share_payload("people/jane-doe.md")
        self.assertEqual(share["kind"], "note")
        self.assertNotIn(tpc.ACCOUNT, share["text"])

    def test_other_denies_stay(self) -> None:
        for ref in ("local/notes.md", "notes/sensitive/x.md", "system/state/x.md", ".state/x.md", "people/.hidden/x.md",
                    "people/face.png", f"workstreams/{tpc.PRIVATE_SLUG}/config.yaml", "people/../local/notes.md",
                    "workstreams/alpha/leak.md"):
            self.assertNotEqual(self.why(ref), "", ref)

    def test_identifier_in_file_name(self) -> None:
        """The path is printed on the page, in the list and in the share name, so a path holding an identifier
        never opens or lists, even where the owner let the folder show."""
        for rel in (f"people/acct-{tpc.ACCOUNT}.md", f"workstreams/{tpc.PRIVATE_SLUG}/2026-12-10-{tpc.ACCOUNT}-statement.md"):
            (self.vault / rel).write_text("# Statement\n", encoding="utf-8")
            self.assertNotEqual(self.why(rel), "", rel)
            self.assertEqual(self.pf.share_payload(rel)["kind"], "refused", rel)
        self.assertNotIn(tpc.ACCOUNT, json.dumps(self.pf.listing()))
        self.assertNotIn(tpc.ACCOUNT, json.dumps(self.pf.listing("statement")))

    def test_junction_out_of_people(self) -> None:
        link = self.vault / "people" / "linked"
        if not junction(self.vault / "local", link):
            self.skipTest("no junctions on this platform")
        self.assertNotEqual(self.why("people/linked/notes.md"), "")
        names = json.dumps(self.pf.listing())
        self.assertNotIn("linked", names)

    def test_link_out_of_people(self) -> None:
        link = self.vault / "people" / "sneaky.md"
        try:
            os.symlink(self.vault / "local" / "notes.md", link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need privileges here")
        self.assertNotEqual(self.why("people/sneaky.md"), "")

    def test_listed(self) -> None:
        data = self.pf.listing()
        groups = {w["workstream"]: w for w in data["workstreams"]}
        self.assertEqual(groups["people"]["name"], "People")
        self.assertIn("people/jane-doe.md", [n["ref"] for n in groups["people"]["notes"]])
        self.assertIn(tpc.PRIVATE_SLUG, groups)
        self.assertNotIn(tpc.ACCOUNT, json.dumps(data))

    def test_switch_off(self) -> None:
        self.assertIn("people", {w["workstream"] for w in self.pf.listing()["workstreams"]})
        (self.vault / "system/config/phone-files.json").write_text(json.dumps({"show_people": False}), encoding="utf-8")
        self.assertNotIn("people", {w["workstream"] for w in self.pf.listing()["workstreams"]})   # no stale list
        self.assertNotEqual(self.why("people/jane-doe.md"), "")
        self.assertNotEqual(self.why(f"workstreams/{tpc.PRIVATE_SLUG}/2026-12-10-plan.md"), "")
        (self.vault / "system/config/phone-files.json").write_text("{not json", encoding="utf-8")
        self.assertNotEqual(self.why("people/jane-doe.md"), "")   # an unreadable setting keeps them hidden


class ConsoleFiles(tpc.Files):
    """phone_console's own file rules, rerun here against the viewer changes (no server, no pairing)."""


class ConsoleReviewFixes(tpc.ReviewFixes):
    """phone_console's review-fix cases (files, redaction), rerun here against the viewer changes."""


if __name__ == "__main__":
    unittest.main()

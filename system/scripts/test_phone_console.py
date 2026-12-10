#!/usr/bin/env python3
"""Pins the Switchboard Remote app's console (phone_console.py and its inbox_server.py routes, rt-3c03453d8fe8).

Wrong impls these catch: a tool call, tool result, system reminder or sidechain turn reaching the phone; a split
assistant message shown twice; a private identifier, a token-shaped key or a private workstream's name in a chat
turn, a worker row or a rendered note; a send that types while CoS is busy, loses order, or keeps control or bidi
characters; a file from local/, people/, notes/sensitive/, system/state/, .state/, a private workstream (its
CONTEXT.md too), a hidden folder, a gitignored path, an unnamed scratch file, a path escape, or a note holding a
private identifier or key being served; raw HTML in a note passing through the renderer; and on the server: any
console route answering without the Tailscale login or the paired cookie, a send without the app header or from
another origin, and a refused file answered with anything but the "Not available on the phone" page.

Run: python3 system/scripts/test_phone_console.py
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import test_inbox as ti  # noqa: E402

PRIVATE_SLUG = "secret-garden"
PRIVATE_NAME = "Hidden Orchard"
ACCOUNT = "ZQ48213377561"           # invented, never a real value
FAKE_KEY = "sk-ant-api03-" + "Q" * 40
COS_SESSION = "11111111-2222-3333-4444-555555555555"
WORKER_SESSION = "66666666-7777-8888-9999-000000000000"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def line(kind: str, content, **extra) -> dict:
    row = {"type": kind, "uuid": extra.pop("uuid", f"u{abs(hash(json.dumps(content, default=str))) % 10**8}"),
           "timestamp": "2026-12-09T23:00:00Z", "message": {"role": kind, "content": content}}
    if "mid" in extra:
        row["message"]["id"] = extra.pop("mid")
    row.update(extra)
    return row


class Base(ti.Env):
    def setUp(self) -> None:
        super().setUp()
        vault = Path(self.tmp) / "vault"
        self.vault = vault
        files = {
            "system/config/private-workstreams.txt": f"{PRIVATE_SLUG}\n",
            f"workstreams/{PRIVATE_SLUG}/config.yaml": f"name: {PRIVATE_NAME}\n",
            f"workstreams/{PRIVATE_SLUG}/CONTEXT.md": "# Context\n\nNothing sensitive in this line.\n",
            "workstreams/alpha/note.md": ("---\ntitle: x\n---\n# Plan\n\nSome **bold** and *soft* text.\n\n"
                                         "- one\n- two\n\n![[workstreams/alpha/assets/pic.png]]\n\n"
                                         "<script>alert(1)</script>\n\n[other](workstreams/alpha/other.md)\n\n"
                                         "![[local/leak.png]]\n"),
            "workstreams/alpha/other.md": "# Other\n",
            "workstreams/alpha/leak.md": f"# Bank\n\nAccount {ACCOUNT}\n",
            "workstreams/alpha/key.md": f"# Key\n\ntoken {FAKE_KEY}\n",
            "workstreams/alpha/names-private.md": f"# Mixed\n\nThe {PRIVATE_NAME} plan.\n",
            "workstreams/alpha/assets/compare/shots.md": ("# Three tabs\n\n## Each image\n\n"
                                                          "1. App · CoS tab: [[workstreams/alpha/assets/pic.png]]\n"
                                                          "2. App · Leak: [[local/leak.png]]\n"),
            "workstreams/alpha/assets/compare/shots.html": "<html><title>Three tabs</title></html>",
            "workstreams/alpha/page.html": "<html></html>",
            "local/notes.md": "# local\n",
            "people/someone.md": "# person\n",
            "notes/sensitive/x.md": "# s\n",
            "notes/chrome-tabs/x.md": "# t\n",
            "system/state/x.md": "# st\n",
            ".state/x.md": "# st\n",
            ".obsidian/x.md": "# o\n",
            "workstreams/alpha/.hidden/x.md": "# h\n",
        }
        for rel, text in files.items():
            path = vault / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        for rel in ("workstreams/alpha/assets/pic.png", "local/leak.png", ".amp/in/rt-0123456789ab/shot.png"):
            (vault / rel).parent.mkdir(parents=True, exist_ok=True)
            (vault / rel).write_bytes(PNG)
        os.environ.update(PHONE_ROOT=str(vault), PHONE_NO_GIT="1",
                          SWITCHBOARD_PRIVATE_IDENTIFIERS=str(vault / "local" / "private-identifiers.txt"),
                          SWITCHBOARD_WORKTREES_DIR=str(Path(self.tmp) / "worktrees"),
                          PHONE_TRANSCRIPT_DIR=str(Path(self.tmp) / "transcripts"),
                          PHONE_COS_TRANSCRIPT=str(Path(self.tmp) / "transcripts" / f"{COS_SESSION}.jsonl"),
                          PHONE_COS_REF="workspace:1", PHONE_COS_SESSION=COS_SESSION,
                          PHONE_AGENT_STATE_FILE=str(Path(self.tmp) / "agent-state.json"),
                          PHONE_WORKSPACES_FILE=str(Path(self.tmp) / "workspaces.json"),
                          PHONE_SEND_DRY="1")
        (Path(self.tmp) / "worktrees").mkdir()
        import private_identifiers
        private_identifiers.add_values(vault, "account", [ACCOUNT])
        import phone_console
        self.pc = phone_console
        phone_console._private_cache.clear()
        phone_console._cache.clear()
        phone_console._tail_cache.clear()
        phone_console._turns_cache.clear()
        self.write_transcript(COS_SESSION, self.cos_rows())
        self.write_transcript(WORKER_SESSION, [
            line("assistant", [{"type": "text", "text": "Worker progress note."}], mid="w1"),
            line("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}], mid="w2"),
        ])
        self.write_json("agent-state.json", {"states": [
            {"sessionId": COS_SESSION, "state": "blocked", "blockedReason": "Permission prompt"},
            {"sessionId": WORKER_SESSION, "state": "working"},
        ]})
        self.write_json("workspaces.json", {"workspaces": [
            {"ref": "workspace:1", "title": "🧭 CoS", "description": "Chief of staff"},
            {"ref": "workspace:2", "title": "⚙️ Alpha Work", "description": "switchboard worker rt-0123456789ab"},
            {"ref": "workspace:3", "title": f"🔒 {PRIVATE_NAME}", "description": "switchboard worker rt-0123456789ac"},
        ]})
        self.set_ledger(lambda data: data["tasks"].extend([
            {"id": "rt-0123456789ab", "status": "running", "summary": "started", "workstream": "alpha",
             "prompt": f"Workstream: alpha\nBuild the alpha thing for account {ACCOUNT}.", "session_id": WORKER_SESSION,
             "started_at": "2026-12-09T02:15:00Z", "workspace_ref": "workspace:2"},
            {"id": "rt-0123456789ac", "status": "running", "summary": "Paid the thing", "workstream": PRIVATE_SLUG,
             "prompt": "x", "started_at": "2026-12-09T02:40:00Z", "workspace_ref": "workspace:3"},
        ]))

    def cos_rows(self) -> list[dict]:
        return [
            line("user", "Hello from the laptop", uuid="a1"),
            line("user", "<system-reminder>secret rules</system-reminder>", uuid="a2"),
            line("user", [{"type": "tool_result", "content": "file contents here"}], uuid="a3"),
            line("assistant", [{"type": "thinking", "thinking": "inner"}, {"type": "text", "text": "First half."}],
                 mid="m1", uuid="a4"),
            line("assistant", [{"type": "text", "text": "Second half."}], mid="m1", uuid="a5"),
            line("assistant", [{"type": "tool_use", "name": "Read", "input": {"file_path": "x"}}], mid="m1", uuid="a6"),
            line("assistant", [{"type": "text", "text": "From a subagent"}], mid="m2", uuid="a7", isSidechain=True),
            line("user", "[ROUTER REPORT] Alpha finished.", uuid="a8"),
            line("assistant", [{"type": "text", "text": f"The {PRIVATE_SLUG} bill is paid."}], mid="m3", uuid="a9"),
            line("assistant", [{"type": "text", "text": f"Account {ACCOUNT} is set.\nSee workstreams/alpha/note.md"}],
                 mid="m4", uuid="a10"),
            line("assistant", [{"type": "text", "text": f"Key {FAKE_KEY} rotated."}], mid="m5", uuid="a11"),
            line("user", "meta", uuid="a12", isMeta=True),
        ]

    def write_transcript(self, session: str, rows: list[dict]) -> None:
        path = Path(self.tmp) / "transcripts" / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    def write_json(self, name: str, data) -> None:
        (Path(self.tmp) / name).write_text(json.dumps(data), encoding="utf-8")


class Chat(Base):
    def test_only_visible_text_and_redacted(self) -> None:
        turns = self.pc.cos_view()["turns"]
        texts = [t["text"] for t in turns]
        self.assertEqual(texts[0], "Hello from the laptop")
        self.assertIn("First half.\n\nSecond half.", texts)
        blob = json.dumps(turns)
        for leaked in ("secret rules", "file contents here", "inner", "From a subagent", "meta", ACCOUNT, FAKE_KEY,
                       PRIVATE_SLUG):
            self.assertNotIn(leaked, blob)
        self.assertIn(self.pc.PRIVATE_TEXT, texts)
        self.assertEqual([t["role"] for t in turns if "Alpha finished" in t["text"]], ["report"])
        self.assertTrue(any("See workstreams/alpha/note.md" in t for t in texts))
        self.assertEqual(self.pc.cos_view()["status"], {"state": "blocked", "label": "waiting on a prompt"})

    def test_unreadable_identifier_list_withholds(self) -> None:
        Path(os.environ["SWITCHBOARD_PRIVATE_IDENTIFIERS"]).write_text("garbage line\n", encoding="utf-8")
        self.assertEqual(self.pc.redact("anything at all"), self.pc.WITHHELD_TEXT)
        self.assertTrue(self.pc.holds_private(b"plain text"))

    def test_tail_drops_cut_first_line(self) -> None:
        path = Path(os.environ["PHONE_COS_TRANSCRIPT"])
        rows = self.pc.tail_lines(path, limit=200)
        self.assertTrue(all(isinstance(r, dict) for r in rows))
        self.assertLess(len(rows), len(self.cos_rows()))

    def test_version_changes_with_transcript(self) -> None:
        first = self.pc.cos_view()["version"]
        self.assertEqual(first, self.pc.cos_view()["version"])
        rows = self.cos_rows() + [line("assistant", [{"type": "text", "text": "New reply."}], mid="m9", uuid="b1")]
        self.write_transcript(COS_SESSION, rows)
        os.utime(os.environ["PHONE_COS_TRANSCRIPT"], (2_000_000_000, 2_000_000_000))
        self.assertNotEqual(first, self.pc.cos_view()["version"])


class Workers(Base):
    def test_rows(self) -> None:
        rows = {r["ref"]: r for r in self.pc.workers()}
        self.assertEqual(list(rows), ["workspace:1", "workspace:2", "workspace:3"])
        cos, alpha, private = rows["workspace:1"], rows["workspace:2"], rows["workspace:3"]
        self.assertTrue(cos["is_cos"])
        self.assertEqual((cos["state_label"], cos["activity"]), ("Waiting on you", "Waiting on you"))
        self.assertEqual((alpha["emoji"], alpha["name"]), ("⚙️", "Alpha Work"))
        self.assertEqual((alpha["state_label"], alpha["activity"], alpha["age"]), ("Running", "Running command", "30 min"))
        self.assertIn("withheld", alpha["summary"])   # the whole line named a private identifier
        self.assertNotIn(ACCOUNT, json.dumps(rows))
        self.assertEqual((private["name"], private["emoji"], private["summary"]), ("Private workstream", "", ""))
        self.assertNotIn(PRIVATE_NAME, json.dumps(rows))

    def test_detail(self) -> None:
        got = self.pc.worker_detail("workspace:2")
        self.assertEqual([m["text"] for m in got["messages"]], ["Worker progress note."])
        self.assertEqual(got["report"], "")
        hidden = self.pc.worker_detail("workspace:3")
        self.assertEqual((hidden["name"], hidden["report"], hidden["messages"]),
                         ("Private workstream", self.pc.PRIVATE_TEXT, []))
        self.assertIsNone(self.pc.worker_detail("workspace:99"))

    def test_activity_labels(self) -> None:
        def act(name):
            return self.pc.activity_of([line("assistant", [{"type": "tool_use", "name": name}])])
        self.assertEqual([act(n) for n in ("Bash", "Edit", "Grep", "mcp__x__y", "Agent", "Zzz")],
                         ["Running command", "Writing file", "Reading files", "Using a connector",
                          "Running a subagent", "Using a tool"])


class Send(Base):
    def sends(self) -> list[str]:
        path = self.vault / "phone-sends.jsonl"
        return [json.loads(x)["text"] for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_clean(self) -> None:
        self.assertEqual(self.pc.clean_message("hi\x1b[2J there\u202e\r\nnext  line\x07"), "hi[2J there ⏎ next line")
        self.assertEqual(len(self.pc.clean_message("x" * 9000)), self.pc.SEND_MAX)

    def test_delivered_now(self) -> None:
        self.assertEqual(self.pc.send_to_cos("hello")["state"], "delivered")
        self.assertEqual(self.sends(), ["hello"])

    def test_queued_then_flushed_in_order(self) -> None:
        os.environ["PHONE_SEND_BUSY"] = "1"
        self.assertEqual(self.pc.send_to_cos("one")["state"], "queued")
        self.assertEqual(self.pc.flush_outbox(), 0)
        os.environ.pop("PHONE_SEND_BUSY")
        # A new message goes in behind the queued one, never ahead of it.
        self.assertEqual(self.pc.send_to_cos("two")["state"], "delivered")
        self.assertEqual(self.pc.flush_outbox(), 0)
        self.assertEqual(self.sends(), ["one", "two"])
        self.assertEqual([r["state"] for r in self.pc.outbox_view()], ["delivered", "delivered"])

    def test_unconfirmed_is_never_retried(self) -> None:
        os.environ["PHONE_SEND_UNSURE"] = "1"
        try:
            self.assertEqual(self.pc.send_to_cos("maybe")["state"], "unconfirmed")
        finally:
            os.environ.pop("PHONE_SEND_UNSURE")
        self.assertEqual(self.pc.flush_outbox(), 0)
        self.assertEqual(self.sends(), [])
        self.assertEqual([r["state"] for r in self.pc.outbox_view()], ["unconfirmed"])
        # The next message still goes in.
        self.assertEqual(self.pc.send_to_cos("next")["state"], "delivered")
        self.assertEqual(self.sends(), ["next"])

    def test_guard_exit_codes(self) -> None:
        import subprocess as sp
        os.environ.pop("PHONE_SEND_DRY", None)
        saved = (self.pc.subprocess.run, self.pc.cos_target, os.environ.pop("SWITCHBOARD_TEST_SANDBOX", None))
        self.pc.cos_target = lambda: {"ref": "workspace:1"}
        try:
            for code, want in ((0, "sent"), (2, "held"), (3, "unconfirmed"), (1, "held")):
                self.pc.subprocess.run = lambda *a, _c=code, **k: sp.CompletedProcess(a, _c, "", "")
                self.assertEqual(self.pc._type_into_cos("x"), want, code)

            def slow(*a, **k):
                raise sp.TimeoutExpired("bash", 60)
            self.pc.subprocess.run = slow
            self.assertEqual(self.pc._type_into_cos("x"), "unconfirmed")
        finally:
            self.pc.subprocess.run, self.pc.cos_target = saved[0], saved[1]
            if saved[2] is not None:
                os.environ["SWITCHBOARD_TEST_SANDBOX"] = saved[2]
            os.environ["PHONE_SEND_DRY"] = "1"

    def test_send_queues_while_typing_is_busy(self) -> None:
        self.pc._typing_lock.acquire()
        try:
            self.assertEqual(self.pc.send_to_cos("wait")["state"], "queued")
        finally:
            self.pc._typing_lock.release()
        self.assertEqual(self.pc.flush_outbox(), 1)
        self.assertEqual(self.sends(), ["wait"])

    def test_full_and_empty(self) -> None:
        os.environ["PHONE_SEND_BUSY"] = "1"
        for n in range(self.pc.OUTBOX_MAX):
            self.pc.send_to_cos(f"m{n}")
        self.assertEqual(self.pc.send_to_cos("over")["state"], "full")
        self.assertEqual(self.pc.send_to_cos(" \n ")["state"], "empty")

    def test_sandbox_never_types(self) -> None:
        os.environ.pop("PHONE_SEND_DRY")
        self.assertEqual(self.pc.send_to_cos("hello")["state"], "queued")


class Files(Base):
    def why(self, ref: str) -> str:
        got = self.pc.resolve(ref)
        return self.pc.refusal(got) if isinstance(got, self.pc.Target) else f"unresolved:{got}"

    def test_allowed(self) -> None:
        for ref in ("workstreams/alpha/note.md", "workstreams/alpha/note", "workstreams/alpha/assets/pic.png",
                    "obsidian://open?vault=switchboard&file=workstreams%2Falpha%2Fnote",
                    str(self.vault / "workstreams" / "alpha" / "note.md"),
                    (self.vault / "workstreams" / "alpha" / "note.md").as_uri(),
                    "workstreams/alpha/assets/compare/shots.html"):
            self.assertEqual(self.why(ref), "", ref)

    def test_refused(self) -> None:
        for ref in ("local/notes.md", "people/someone.md", "notes/sensitive/x.md", "notes/chrome-tabs/x.md",
                    "system/state/x.md", ".state/x.md", ".obsidian/x.md", "workstreams/alpha/.hidden/x.md",
                    f"workstreams/{PRIVATE_SLUG}/CONTEXT.md", f"Workstreams/{PRIVATE_SLUG.upper()}/config.yaml",
                    "LOCAL/notes.md", "workstreams/alpha/leak.md", "workstreams/alpha/key.md",
                    "workstreams/alpha/names-private.md", "workstreams/alpha/page.html", "../outside.md",
                    "workstreams/alpha/../../local/notes.md", "workstreams/alpha/missing.md",
                    "obsidian://open?vault=other&file=workstreams/alpha/note", "C:/Windows/win.ini",
                    ".amp/in/rt-0123456789ab/shot.png"):
            self.assertNotEqual(self.why(ref), "", ref)

    def test_scratch_file_named_in_a_report(self) -> None:
        self.set_ledger(lambda data: data["tasks"].append(
            {"id": "rt-0123456789ad", "status": "done", "summary": "Shot at .amp/in/rt-0123456789ab/shot.png"}))
        self.assertEqual(self.why(".amp/in/rt-0123456789ab/shot.png"), "")

    def test_gitignored_and_no_repo(self) -> None:
        os.environ.pop("PHONE_NO_GIT")
        self.assertEqual(self.why("workstreams/alpha/other.md"), "gitignored")   # not a repo: fails closed
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True)
        (self.vault / ".gitignore").write_text("workstreams/alpha/other.md\n", encoding="utf-8")
        self.assertEqual(self.why("workstreams/alpha/other.md"), "gitignored")
        self.assertEqual(self.why("workstreams/alpha/note.md"), "")

    def test_link_escape(self) -> None:
        link = self.vault / "workstreams" / "alpha" / "sneaky.md"
        try:
            os.symlink(self.vault / "local" / "notes.md", link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need privileges here")
        self.assertNotEqual(self.why("workstreams/alpha/sneaky.md"), "")

    def test_browser_links(self) -> None:
        self.assertEqual(self.pc.resolve_payload("https://claude.ai/artifact/abc"), {"kind": "browser"})
        self.assertEqual(self.pc.resolve_payload("https://example.com/x"), {"kind": "browser"})
        self.assertEqual(self.pc.resolve_payload("local/notes.md")["kind"], "refused")
        self.assertEqual(self.pc.resolve_payload("http://obsidian.localhost:7472/n/abcdef1234")["kind"], "refused")

    def test_note_render_is_escaped(self) -> None:
        body = self.pc.render_view(self.pc.resolve("workstreams/alpha/note.md")).decode()
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertIn("<b>bold</b>", body)
        self.assertIn("<i>soft</i>", body)
        self.assertIn("<li>one</li>", body)
        self.assertIn("/file?ref=", body)
        self.assertIn(self.pc.REFUSED, body)            # the local/ image stays a refusal
        self.assertNotIn("title: x", body)               # front matter is dropped
        self.assertIn('href="/view?ref=', body)

    def test_compare_render(self) -> None:
        body = self.pc.render_view(self.pc.resolve("workstreams/alpha/assets/compare/shots.html")).decode()
        self.assertIn("1 of 2", body)
        self.assertIn("App · CoS tab", body)
        self.assertEqual(body.count("/file?ref="), 1)
        self.assertIn(self.pc.REFUSED, body)

    def test_linkify(self) -> None:
        out = self.pc.linkify("see http://obsidian.localhost:7472/n/abcdef1234 and https://claude.ai/artifact/z")
        self.assertIn('<a href="/view?ref=http%3A%2F%2Fobsidian.localhost', out)
        self.assertIn('<a href="https://claude.ai/artifact/z">', out)


class ReviewFixes(Base):
    """The security-privacy review's findings, one test each."""

    def test_escape_spellings_and_leading_commands(self) -> None:
        self.assertEqual(self.pc.clean_message(r"open C:\new\report.md \x1b and \e"),
                         "open C:/new/report.md /x1b and /e")
        self.assertEqual(self.pc.clean_message(r"a \\r b"), "a \\/r b".replace("\\\\", "\\"))
        for lead in ("!rm -rf x", "/clear", "#remember", "--workspace x"):
            self.assertTrue(self.pc.clean_message(lead).startswith("(phone) "), lead)
        self.assertEqual(self.pc.clean_message("open 3"), "open 3")

    def test_compaction_summary_hidden(self) -> None:
        rows = [line("user", "This session is being continued from a previous conversation. Files: x", uuid="c1"),
                line("user", "summary text", uuid="c2", isCompactSummary=True),
                line("user", "shown only in transcript", uuid="c3", isVisibleInTranscriptOnly=True),
                line("user", "kept", uuid="c4")]
        self.assertEqual([t["text"] for t in self.pc.visible_turns(rows)], ["kept"])

    def test_long_code_block_folded(self) -> None:
        body = "```\n" + "\n".join(f"line {n}" for n in range(30)) + "\n```"
        turn = self.pc.visible_turns([line("assistant", [{"type": "text", "text": "Here:\n" + body}], mid="z")])[0]
        self.assertIn("Code block hidden on the phone", turn["text"])
        self.assertNotIn("line 20", turn["text"])
        short = self.pc.visible_turns([line("assistant", [{"type": "text", "text": "```\nok\n```"}], mid="y")])[0]
        self.assertIn("ok", short["text"])

    def test_private_list_unreadable_fails_closed(self) -> None:
        import private_workstreams
        real = private_workstreams.slugs

        def broken(_root):
            raise PermissionError("locked")
        private_workstreams.slugs = broken
        try:
            self.pc._private_cache.clear()
            self.assertEqual(self.pc.redact("ordinary text"), self.pc.WITHHELD_TEXT)
            self.assertTrue(self.pc.holds_private(b"ordinary"))
            self.assertEqual(self.pc.workers()[1]["name"], "Private workstream")
        finally:
            private_workstreams.slugs = real
            self.pc._private_cache.clear()

    def test_network_paths_never_touched(self) -> None:
        for ref in ("//evil.example/s/a.png", r"\\evil.example\s\a.png", "file:////evil.example/s/a.png",
                    "http://localhost:7472/open?file=//evil.example/s/a.png", r"\\?\C:\x.png"):
            self.assertEqual(self.pc.resolve_payload(ref)["kind"], "refused", ref)
        self.assertIsNone(self.pc._near(self.pc.Target(self.vault, "workstreams/alpha/note.md"), "/C:/Windows/win.ini"))

    def test_private_or_identifier_in_a_file_name(self) -> None:
        for name in (f"workstreams/alpha/{PRIVATE_SLUG}-chart.png", f"workstreams/alpha/{ACCOUNT}.png"):
            (self.vault / name).write_bytes(PNG)
            self.assertEqual(self.pc.refusal(self.pc.resolve(name)), "private name", name)

    def test_pdf_checked_inside_streams_and_tracked_only(self) -> None:
        import zlib
        stream = zlib.compress(f"BT ({ACCOUNT}) Tj ET".encode())
        pdf = b"%PDF-1.4\n1 0 obj << /Filter /FlateDecode >>\nstream\n" + stream + b"\nendstream\n"
        (self.vault / "workstreams/alpha/statement.pdf").write_bytes(pdf)
        self.assertNotEqual(self.pc.refusal(self.pc.resolve("workstreams/alpha/statement.pdf")), "")
        clean = zlib.compress(b"BT (hello) Tj ET")
        (self.vault / "workstreams/alpha/ok.pdf").write_bytes(
            b"%PDF-1.4\n<< /Filter /FlateDecode >>\nstream\n" + clean + b"\nendstream\n")
        self.assertEqual(self.pc.refusal(self.pc.resolve("workstreams/alpha/ok.pdf")), "")
        (self.vault / "workstreams/alpha/bad.pdf").write_bytes(b"%PDF-1.4\n<< /FlateDecode >>\nstream\nnot zlib\nendstream\n")
        self.assertNotEqual(self.pc.refusal(self.pc.resolve("workstreams/alpha/bad.pdf")), "")
        os.environ.pop("PHONE_NO_GIT")
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True)
        self.assertEqual(self.pc.refusal(self.pc.resolve("workstreams/alpha/ok.pdf")), "PDF git does not track")

    def test_scratch_file_needs_a_report_not_the_owner(self) -> None:
        rows = self.cos_rows() + [line("user", "show me .amp/in/rt-0123456789ab/shot.png", uuid="o1")]
        self.write_transcript(COS_SESSION, rows)
        self.pc._turns_cache.clear()
        self.assertEqual(self.pc.refusal(self.pc.resolve(".amp/in/rt-0123456789ab/shot.png")),
                         "scratch file no report names")
        rows.append(line("user", "[ROUTER REPORT] see x.amp/in/rt-0123456789ab/shot.png.bak", uuid="o2"))
        self.write_transcript(COS_SESSION, rows)
        self.pc._turns_cache.clear()
        self.assertEqual(self.pc.refusal(self.pc.resolve(".amp/in/rt-0123456789ab/shot.png")),
                         "scratch file no report names")
        rows.append(line("user", "[ROUTER REPORT] Shot: .amp/in/rt-0123456789ab/shot.png", uuid="o3"))
        self.write_transcript(COS_SESSION, rows)
        self.pc._turns_cache.clear()
        self.assertEqual(self.pc.refusal(self.pc.resolve(".amp/in/rt-0123456789ab/shot.png")), "")

    def test_links_to_refused_files_render_as_text(self) -> None:
        note = self.vault / "workstreams/alpha/links.md"
        note.write_text("[[local/notes]] and [p](people/someone.md) and [[workstreams/alpha/other]]", encoding="utf-8")
        body = self.pc.render_view(self.pc.resolve("workstreams/alpha/links.md")).decode()
        self.assertNotIn("local", body.split("</p>", 1)[1])
        self.assertNotIn("people", body.split("</p>", 1)[1])
        self.assertIn("other</a>", body)

    def test_outbox_text_redacted(self) -> None:
        self.pc.send_to_cos(f"pay {ACCOUNT} now")
        self.assertNotIn(ACCOUNT, json.dumps(self.pc.outbox_view()))


class Routes(Base):
    def setUp(self) -> None:
        super().setUp()
        import inbox_server
        from http.server import ThreadingHTTPServer
        import threading
        self.srv = inbox_server
        inbox_server._tokens.clear()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), inbox_server.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.origin = f"https://{ti.HOSTNAME}:8443"
        self.srv._write("pairing.json", {"hash": self.srv._hash("ABCD2345"), "expires_at": "2099-01-01T00:00:00Z",
                                         "attempts": 0, "label": "Phone"})
        resp = self.req("POST", "/pair", b"code=abcd-2345", ctype="application/x-www-form-urlencoded",
                        origin=self.origin)
        self.assertEqual(resp.status, 303, resp.body)
        self.cookie = resp.getheader("Set-Cookie").split(";")[0].partition("=")[2]

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def req(self, method: str, path: str, body: bytes = b"", *, cookie: str | None = None, login: str = "owner@x",
            origin: str | None = None, ctype: str = "", app: bool = False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Host": ti.HOSTNAME + ":8443"}
        if login:
            headers["Tailscale-User-Login"] = login
        if cookie:
            headers["Cookie"] = f"{self.srv.COOKIE}={cookie}"
        if origin:
            headers["Origin"] = origin
        if ctype:
            headers["Content-Type"] = ctype
        if app:
            headers[self.srv.APP_HEADER] = "1"
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.body = resp.read()   # type: ignore[attr-defined]
        return resp

    def test_gates(self) -> None:
        for path in ("/api/cos", "/api/workers", "/api/worker?ref=workspace:2", "/api/resolve?ref=x"):
            self.assertEqual(self.req("GET", path).status, 401, path)
            self.assertEqual(self.req("GET", path, cookie=self.cookie, login="").status, 403, path)
            self.assertEqual(self.req("GET", path, cookie=self.cookie, login="mallory@x").status, 401, path)
        for path in ("/view?ref=workstreams/alpha/note.md", "/file?ref=workstreams/alpha/assets/pic.png"):
            resp = self.req("GET", path)
            self.assertEqual(resp.status, 401)
            self.assertIn(self.pc.REFUSED.encode(), resp.body)

    def test_reads(self) -> None:
        cos = json.loads(self.req("GET", "/api/cos", cookie=self.cookie).body)
        self.assertEqual(cos["turns"][0]["text"], "Hello from the laptop")
        held = self.req("GET", f"/api/cos?v={cos['version']}&wait=1", cookie=self.cookie)
        self.assertEqual(json.loads(held.body)["version"], cos["version"])
        workers = json.loads(self.req("GET", "/api/workers", cookie=self.cookie).body)
        self.assertEqual(len(workers["workers"]), 3)
        self.assertEqual(self.req("GET", "/api/worker?ref=workspace:99", cookie=self.cookie).status, 404)
        got = json.loads(self.req("GET", "/api/resolve?ref=workstreams%2Falpha%2Fnote.md", cookie=self.cookie).body)
        self.assertEqual(got["kind"], "note")

    def test_send(self) -> None:
        body = json.dumps({"text": "hello"}).encode()
        self.assertEqual(self.req("POST", "/api/cos/send", body, cookie=self.cookie, ctype="application/json").status, 403)
        self.assertEqual(self.req("POST", "/api/cos/send", body, cookie=self.cookie, ctype="text/plain", app=True).status,
                         403)
        self.assertEqual(self.req("POST", "/api/cos/send", body, cookie=self.cookie, ctype="application/json", app=True,
                                  origin="https://evil.example").status, 403)
        self.assertEqual(self.req("POST", "/api/cos/send", body, ctype="application/json", app=True,
                                  origin=self.origin).status, 401)
        self.assertEqual(self.req("POST", "/api/cos/send", body, cookie=self.cookie, ctype="application/json", app=True,
                                  origin=f"https://{ti.HOSTNAME}").status, 403)   # wmux's port
        self.assertEqual(self.req("POST", "/api/cos/send", body, cookie=self.cookie, ctype="application/json",
                                  app=True).status, 403)                          # no Origin
        ok = self.req("POST", "/api/cos/send", body, cookie=self.cookie, ctype="application/json", app=True,
                      origin=self.origin)
        self.assertEqual((ok.status, json.loads(ok.body)["state"]), (200, "delivered"))
        empty = self.req("POST", "/api/cos/send", b'{"text": "  "}', cookie=self.cookie, ctype="application/json",
                         app=True, origin=self.origin)
        self.assertEqual(empty.status, 400)

    def test_files(self) -> None:
        note = self.req("GET", "/view?ref=workstreams%2Falpha%2Fnote.md", cookie=self.cookie)
        self.assertEqual(note.status, 200)
        self.assertIn(b"<h1>Plan</h1>", note.body)
        self.assertIn("default-src 'none'", note.getheader("Content-Security-Policy"))
        pic = self.req("GET", "/file?ref=workstreams%2Falpha%2Fassets%2Fpic.png", cookie=self.cookie)
        self.assertEqual((pic.status, pic.getheader("Content-Type"), pic.body), (200, "image/png", PNG))
        for path in ("/view?ref=local%2Fnotes.md", "/file?ref=local%2Fleak.png", "/file?ref=workstreams%2Falpha%2Fnote.md",
                     "/view?ref=workstreams%2Falpha%2Fleak.md", "/view?ref=..%2F..%2Fx.md"):
            resp = self.req("GET", path, cookie=self.cookie)
            self.assertEqual(resp.status, 403, path)
            self.assertIn(self.pc.REFUSED.encode(), resp.body)
        css = self.req("GET", "/view.css")
        self.assertEqual(css.status, 200)

    def test_protocol(self) -> None:
        self.assertEqual(self.srv.PROTOCOL, "switchboard-inbox 3")


if __name__ == "__main__":
    unittest.main()

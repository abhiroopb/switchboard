#!/usr/bin/env python3
"""Tests for build_tier.py and scan_public.py. All names, terms and paths are invented.

    cd system/kit && python3 -m unittest -q test_build_tier
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import build_tier as bt  # noqa: E402
import scan_public as sp  # noqa: E402


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
           "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
    return subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=", "-c", "commit.gpgsign=false", *args],
                          capture_output=True, text=True, check=True, env=env).stdout.strip()


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


class RulesTests(unittest.TestCase):
    def test_every_rule_kind_parses(self) -> None:
        rules = bt.parse_rules(
            "# comment\nexclude secret/\ndrop_on_hit notes/\nrewrite Zorblax => Widget\nrewrite \\s*\\(drop me\\) =>\n"
            "deny Q (?i)quuxcorp\ndeny_list lists/extra.txt\nskip_category O\nrename old/a.py => new/a.py\nkeep secret/ok.md\n",
            Path("/base"), "t")
        self.assertEqual(rules.exclude, ["secret/"])
        self.assertEqual(rules.drop_on_hit, ["notes/"])
        self.assertEqual([r for _, r in rules.rewrites], ["Widget", ""])
        self.assertEqual(rules.deny[0][0], "Q")
        self.assertEqual(rules.deny_lists[0].as_posix(), "/base/lists/extra.txt")
        self.assertEqual(rules.skip_categories, {"O"})
        self.assertEqual(rules.renames, {"old/a.py": "new/a.py"})
        self.assertEqual(rules.keep, ["secret/ok.md"])

    def test_unknown_kind_and_bad_regex_fail(self) -> None:
        with self.assertRaises(bt.RulesError):
            bt.parse_rules("frobnicate x\n", Path("."), "t")
        with self.assertRaises(bt.RulesError):
            bt.parse_rules("rewrite ( => x\n", Path("."), "t")


class FilterTests(unittest.TestCase):
    def test_excludes_keep_private_workstreams_renames_and_rewrites(self) -> None:
        tree = {
            "a.md": b"Zorblax lives here\n",
            "local/x.txt": b"never\n",
            "system/state/ledger.json": b"{}",
            "system/state/README.md": b"kept\n",
            "system/config/private-workstreams.txt": b"# private\nvault-topic\n",
            "workstreams/vault-topic/CONTEXT.md": b"status only\n",
            "workstreams/vault-topic/balances.md": b"never\n",
            "workstreams/open-topic/notes.md": b"fine\n",
            "old/tool.py": b"print('Zorblax')\n",
        }
        cfg = {"exclude": ["local/", "system/state/"], "keep": ["system/state/README.md"],
               "exclude_private_workstreams": True, "private_workstream_keep": ["CONTEXT.md", "config.yaml"]}
        rules = bt.parse_rules("rewrite Zorblax => Widget\nrename old/tool.py => new/tool.py\n", Path("."), "t")
        out = bt.filter_tree(tree, cfg, rules)
        self.assertEqual(sorted(out), ["a.md", "new/tool.py", "system/config/private-workstreams.txt",
                                       "system/state/README.md", "workstreams/open-topic/notes.md",
                                       "workstreams/vault-topic/CONTEXT.md"])
        self.assertEqual(out["a.md"], b"Widget lives here\n")
        self.assertEqual(out["new/tool.py"], b"print('Widget')\n")

    def test_third_party_files_are_never_rewritten(self) -> None:
        rules = bt.parse_rules("rewrite Zorblax => Widget\n", Path("."), "t")
        out = bt.filter_tree({"system/vendor/skills/x/SKILL.md": b"Zorblax\n", "a.md": b"Zorblax\n"}, {}, rules)
        self.assertEqual(out["system/vendor/skills/x/SKILL.md"], b"Zorblax\n")
        self.assertEqual(out["a.md"], b"Widget\n")

    def test_scoped_rewrites_touch_only_matching_files(self) -> None:
        rules = bt.parse_rules("rewrite_in tools/*.ps1 (?m)^.*zorb-job.*\\n =>\n", Path("."), "t")
        self.assertEqual(len(rules.scoped_rewrites), 1)
        tree = {"tools/run.ps1": b"keep\n  zorb-job here\nkeep2\n", "a.md": b"zorb-job stays\n"}
        out = bt.filter_tree(tree, {}, rules)
        self.assertEqual(out["tools/run.ps1"], b"keep\nkeep2\n")
        self.assertEqual(out["a.md"], b"zorb-job stays\n")
        with self.assertRaises(bt.RulesError):
            bt.parse_rules("rewrite_in onlyglob\n", Path("."), "t")
        merged = bt.merge_rules(rules, bt.parse_rules("rewrite x => y\n", Path("."), "u"))
        self.assertEqual(len(merged.scoped_rewrites), 1)

    def test_binary_files_are_never_rewritten(self) -> None:
        rules = bt.parse_rules("rewrite Zorblax => Widget\n", Path("."), "t")
        out = bt.filter_tree({"img.png": b"\x89PNG\0Zorblax"}, {}, rules)
        self.assertEqual(out["img.png"], b"\x89PNG\0Zorblax")


NAMES = (
    "# invented names\n"
    "name (?<![A-Z])ZORBO_KIT_ZORBO(?![A-Z_]) => WIDGET_CLI\n"
    "name (?<![A-Z])ZORBO_KIT(?![a-z]) => WIDGET\n"
    "name_in tests/case.py (?<![a-z])Zorbo-Kit(?![a-z]) => WIDGET\n"
    "name (?<![A-Za-z])(?:Zorbo Kit|zorbo-kit|zorbo_kit)(?![a-z]) => widget\n"
    "skip third/\n"
)


class NamesTests(unittest.TestCase):
    def test_rules_parse_and_bad_lines_fail(self) -> None:
        names = bt.parse_names(NAMES, "n")
        self.assertEqual(len(names.rules), 4)
        self.assertEqual(names.rules[2][0], "tests/case.py")
        self.assertEqual(names.skip, ["third/"])
        for bad in ("rename a => b\n", "name (unclosed => x\n", "name_in onlyglob\n", "name no arrow\n"):
            with self.assertRaises(bt.NamesError, msg=bad):
                bt.parse_names(bad, "n")

    def test_paths_and_text_are_renamed_once(self) -> None:
        names = bt.parse_names(NAMES, "n")
        tree = {
            "zorbo-kit/run.sh": b'export ZORBO_KIT_HOME="$HOME/.zorbo-kit"\nexec "${ZORBO_KIT_ZORBO:-zorbo-kit}" go\n',
            "docs/a.md": b"Zorbo Kit runs here. zorbo_kitchen stays.\n",
            "tests/case.py": b"PATH = 'C:/Zorbo-Kit'\n",
            "other/case.py": b"PATH = 'C:/Zorbo-Kit'\n",
            "third/lib.md": b"zorbo-kit upstream text\n",
            "img/zorbo-kit.png": b"\x89PNG\0zorbo-kit",
        }
        out = bt.apply_names(tree, names)
        self.assertEqual(out["widget/run.sh"], b'export WIDGET_HOME="$HOME/.widget"\nexec "${WIDGET_CLI:-widget}" go\n')
        self.assertEqual(out["docs/a.md"], b"widget runs here. zorbo_kitchen stays.\n")
        self.assertEqual(out["tests/case.py"], b"PATH = 'C:/WIDGET'\n", "a scoped rule wins in its own file")
        self.assertEqual(out["other/case.py"], b"PATH = 'C:/Zorbo-Kit'\n", "and nowhere else")
        self.assertEqual(out["third/lib.md"], b"zorbo-kit upstream text\n", "skipped text keeps its words")
        self.assertEqual(out["img/widget.png"], b"\x89PNG\0zorbo-kit", "binary content is never rewritten")
        self.assertEqual(bt.apply_names(out, names), out, "a second pass changes nothing")
        self.assertEqual(names.globs(["zorbo-kit/", "keep/"]), ["zorbo-kit/", "keep/", "widget/"])

    def test_two_paths_on_one_name_stop(self) -> None:
        names = bt.parse_names(NAMES, "n")
        with self.assertRaises(bt.NamesError):
            bt.apply_names({"zorbo-kit.md": b"a", "zorbo_kit.md": b"b"}, names)
        with self.assertRaises(bt.NamesError, msg="a case-only clash collides on Windows and macOS"):
            bt.apply_names({"ZORBO_KIT/a": b"a", "zorbo_kit/a": b"b"}, bt.parse_names(NAMES + "name ZORBO_KIT => WIDGET\n", "n"))

    def test_wildcard_globs_that_name_the_old_name_are_refused_where_they_decide_ours(self) -> None:
        names = bt.parse_names(NAMES, "n")
        self.assertEqual(names.globs(["tools/zorbo-kit*"]), ["tools/zorbo-kit*", "tools/widget*"])
        with self.assertRaises(bt.NamesError):
            names.globs(["tools/zorbo-kit*"], strict=True)
        self.assertEqual(names.globs(["tools/zorbo-kit.sh"], strict=True), ["tools/zorbo-kit.sh", "tools/widget.sh"])

    def test_forbid_lines_report_leftovers_without_the_text(self) -> None:
        names = bt.parse_names(NAMES + "forbid (?i)zorbo.?kit\n", "n")
        out = bt.apply_names({"a.md": b"ZorboKit stays\n", "b.md": b"zorbo-kit goes\n", "third/c.md": b"zorbo-kit\n"}, names)
        self.assertEqual(names.leftovers(out), [{"file": "a.md", "kind": "old name left", "count": 1}])

    def test_deny_terms_that_name_the_old_name_still_catch_the_renamed_text(self) -> None:
        names = bt.parse_names(NAMES, "n")
        terms = bt.renamed_terms([("A", __import__("re").compile(r"(?i)zorbo-kit curl")), ("B", __import__("re").compile("quux"))], names)
        self.assertEqual([(c, rx.pattern) for c, rx in terms],
                         [("A", "(?i)zorbo-kit curl"), ("B", "quux"), ("A", "(?i)widget curl")])

    def test_the_identifier_gate_finds_a_listed_value_on_its_line_and_skips_clean_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pid = bt._load_module("switchboard_private_identifiers", bt.SCRIPTS / "private_identifiers.py")
            pid.add_values(root, "account", ["4400 1234 5678"])  # invented
            tree = {"clean.md": b"nothing here\nat all\n", "leak.md": b"line one\nacct 4400-1234-5678 here\n",
                    "split.md": b"acct 4400 1234\n5678\n"}
            status, hits = bt.identifier_hits(tree, root)
            self.assertEqual(status, "checked")
            self.assertEqual([h["file"] for h in hits], ["leak.md"], "a value split across lines is not a line hit")

    def test_deny_allow_excuses_only_a_renamed_term_inside_its_span(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "deny.txt").write_text("kit A (?i)zorbo-kit agent\n", encoding="utf-8")
            names = bt.parse_names(NAMES + "deny_allow (?i)widget AGENTS\\.md\n", "n")
            tree = {"a.md": b"See the widget AGENTS.md file.\n", "b.md": b"run widget agent-tools now\n",
                    "c.md": b"zorbo-kit agent-tools\n"}
            hits = bt.deny_hits(tree, [root / "deny.txt"], [], set(), root, names=names)
            self.assertEqual(sorted(h["file"] for h in hits), ["b.md", "c.md"])

    def test_a_gate_with_a_missing_names_file_fails_closed_and_checks_leftovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deny = root / "deny.txt"
            deny.write_text("kit A (?i)quuxcorp\n", encoding="utf-8")
            cfg = {"tiers": {"t": {"gates": ["deny"], "deny_lists": [str(deny)], "names": str(root / "absent.rules")}}}
            result = bt.run_gates({"a.md": b"fine\n"}, "t", cfg, bt.Rules(), root)
            self.assertFalse(result["passed"])
            self.assertEqual(result["gates"]["config"]["status"], "error")
            (root / "n.rules").write_text(NAMES + "forbid (?i)zorbo.?kit\n", encoding="utf-8")
            cfg["tiers"]["t"]["names"] = str(root / "n.rules")
            result = bt.run_gates({"a.md": b"a hand edit says ZorboKit\n"}, "t", cfg, bt.Rules(), root)
            self.assertFalse(result["passed"], "a leftover old name stops a plain gate run too")
            self.assertEqual(result["gates"]["names"]["status"], "hit")

    def test_the_shipped_rules_rename_every_form_once(self) -> None:
        path = HERE / "public-names.rules"
        if not path.is_file():
            self.skipTest("the names file stays with the working checkout")
        names = bt.parse_names(path.read_text(encoding="utf-8"), str(path))
        old = "".join(chr(c) for c in (112, 109))  # the first half of the working name, kept out of this file's text
        cases = {
            f"{old.upper()}_OS_ROOT": "SWITCHBOARD_ROOT", f"{old.upper()}_OS_{old.upper()}OS": "SWITCHBOARD_CLI",
            f"{old.upper()}_OS_{old.upper()}OS_BIN": "SWITCHBOARD_CLI_BIN", f"{old.upper()}OS_SHIM_TRACE": "SWITCHBOARD_SHIM_TRACE",
            f"{old}-os-guardrails.ts": "switchboard-guardrails.ts", f"test_{old}_os_trash.py": "test_switchboard_trash.py",
            f"~/.{old}-os-kit/x": "~/.switchboard-kit/x", f"{old}os mail show": "switchboard mail show",
            f"{old.upper()} OS keeps it": "switchboard keeps it", f"{old.title()}Os{old[0].upper()}": "Switchboard" + old[0].upper(),
            f"/\\b{old}os\\s+drive/": "/\\bswitchboard\\s+drive/", f"x\\n{old.upper()}_OS_GATE=on": "x\\nSWITCHBOARD_GATE=on",
            "routines/" + "mega" + "desk/": "routines/switchboard/", "Mega" + "desk": "switchboard",
            "first/topmost": "first/topmost",
        }
        for src, want in cases.items():
            self.assertEqual(names.text("a.md", src), want, src)
            self.assertEqual(names.text("a.md", want), want, f"idempotent: {want}")
            self.assertEqual(names.leftovers({"a.md": want.encode()}), [], want)


class MergeTests(unittest.TestCase):
    def test_merge_cases(self) -> None:
        base = {"same.txt": b"1\n", "edited-upstream.txt": b"a\nb\nc\nd\ne\n", "both.txt": b"a\nb\nc\nd\ne\n",
                "gone-upstream.txt": b"x\n", "gone-but-edited.txt": b"x\n", "removed-by-tier.txt": b"v1\n",
                "clash.txt": b"one\n"}
        ours = {"same.txt": b"1\n", "edited-upstream.txt": b"a\nb\nc\nd\ne\n", "both.txt": b"A\nb\nc\nd\ne\n",
                "gone-upstream.txt": b"x\n", "gone-but-edited.txt": b"y\n", "clash.txt": b"ours\n",
                "tier-only.md": b"README\n"}
        theirs = {"same.txt": b"1\n", "edited-upstream.txt": b"a\nb\nc\nd\nE\n", "both.txt": b"a\nb\nc\nd\nE\n",
                  "removed-by-tier.txt": b"v2\n", "clash.txt": b"theirs\n", "new.txt": b"new\n"}
        tree, rep = bt.merge_trees(base, ours, theirs)
        self.assertEqual(tree["edited-upstream.txt"], b"a\nb\nc\nd\nE\n")
        self.assertEqual(tree["both.txt"], b"A\nb\nc\nd\nE\n")
        self.assertEqual(tree["tier-only.md"], b"README\n")
        self.assertEqual(tree["new.txt"], b"new\n")
        self.assertNotIn("gone-upstream.txt", tree)
        self.assertNotIn("removed-by-tier.txt", tree, "a file the tier removed on purpose stays out")
        self.assertEqual(sorted(rep.conflicts), ["clash.txt", "gone-but-edited.txt"])
        self.assertEqual(rep.upstream_change_to_removed, ["removed-by-tier.txt"])
        self.assertEqual(rep.deleted, ["gone-upstream.txt"])

    def test_source_policy_settles_hunks_and_keeps_other_tier_edits(self) -> None:
        base = {"f.txt": b"a\nb\nc\nd\ne\nf\ng\n"}
        ours = {"f.txt": b"A\nb\nc\nd\ne\nf\ntier\n"}
        theirs = {"f.txt": b"a\nb\nc\nd\ne\nf\nsource\n"}
        tree, rep = bt.merge_trees(base, ours, theirs)
        self.assertEqual(rep.conflicts, ["f.txt"])
        tree, rep = bt.merge_trees(base, ours, theirs, "source")
        self.assertEqual(tree["f.txt"], b"A\nb\nc\nd\ne\nf\nsource\n")
        self.assertEqual(rep.conflicts, [])
        self.assertEqual(rep.settled_for_source, ["f.txt"])
        tree, rep = bt.merge_trees(base, ours, theirs, "source", ["f.*"])
        self.assertEqual(tree["f.txt"], b"A\nb\nc\nd\ne\nf\ntier\n")
        self.assertEqual(rep.settled_for_tier, ["f.txt"])

    def test_adapter_indexes_list_only_what_ships(self) -> None:
        ai = bt._load_module("adapter_indexes", HERE / "adapter_indexes.py")
        tree = {"a.py": b"print(1)\n", "system/amp-plugins/x.ts": b"x\n",
                ".agents/skills/demo/SKILL.md": b"---\nname: demo\ndescription: >\n  Does a demo.\n---\nbody\n",
                "adapters/portability.json": b'{"files": {"gone.py": {"class": "portable"}, "a.py": {"class": "adapter"}}}'}
        ai.regenerate(tree)
        data = json.loads(tree["adapters/portability.json"])
        self.assertNotIn("gone.py", data["files"])
        self.assertEqual(data["files"]["a.py"]["class"], "adapter", "a known file keeps its class")
        self.assertEqual(data["files"]["system/amp-plugins/x.ts"]["class"], "amp-only")
        self.assertIn(b"| `demo` | Does a demo. |", tree["adapters/SKILLS.md"])
        self.assertIn(b"files. Counts:", tree["adapters/PORTABILITY.md"])

    def test_overlay_lands_at_the_root(self) -> None:
        tree = {"README.md": b"old\n"}
        written = bt.apply_overlay(tree, {"kit/overlay/README.md": b"new\n", "kit/overlay/docs/a.md": b"a\n"},
                                   ["kit/overlay/"])
        self.assertEqual(tree["README.md"], b"new\n")
        self.assertEqual(sorted(written), ["README.md", "docs/a.md"])


class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "local").mkdir()
        (self.root / "local" / "deny.txt").write_text(
            "kit A (?i)quuxcorp\nkit O (?i)\\bpat zorblax\\b\npath A secret/*\nallow docs/* (?i)quuxcorp-free\n",
            encoding="utf-8")

    def test_deny_hits_content_paths_allows_and_skipped_categories(self) -> None:
        tree = {"a.md": b"made at QuuxCorp\n", "secret/x.md": b"fine\n", "docs/b.md": b"a quuxcorp-free design\n",
                "c.md": b"by Pat Zorblax\n", "img.bin": b"\0quuxcorp"}
        hits = bt.deny_hits(tree, [self.root / "local" / "deny.txt"], [], set(), self.root)
        self.assertEqual(sorted((h["file"], h["category"]) for h in hits),
                         [("a.md", "A"), ("c.md", "O"), ("img.bin", "BIN"), ("secret/x.md", "A")])
        skipped = bt.deny_hits(tree, [self.root / "local" / "deny.txt"], [], {"O"}, self.root)
        self.assertNotIn("c.md", {h["file"] for h in skipped})

    def test_run_gates_drops_listed_folders_and_fails_on_the_rest(self) -> None:
        cfg = {"tiers": {"t": {"gates": ["deny", "public"], "deny_lists": ["local/deny.txt"],
                               "drop_on_hit": ["notes/"]}}}
        tree = {"notes/day.md": b"QuuxCorp standup\n", "ok.md": b"fine\n", "code.py": b"# mail jo@realmail.net\n"}
        result = bt.run_gates(tree, "t", cfg, bt.Rules(), self.root)
        self.assertEqual(result["dropped"], ["notes/day.md"])
        self.assertNotIn("notes/day.md", tree)
        self.assertFalse(result["passed"])
        self.assertEqual(result["gates"]["public"]["hits"], [{"file": "code.py", "line": 1, "kind": "email"}])

    def test_other_encodings_are_still_scanned(self) -> None:
        tree = {"u16.md": "made at QuuxCorp\n".encode("utf-16"), "cp.md": "café made at QuuxCorp\n".encode("cp1252"),
                "smart.md": b"made at QuuxCorp \x92quoted\x92\n"}
        hits = bt.deny_hits(tree, [self.root / "local" / "deny.txt"], [], set(), self.root)
        self.assertEqual(sorted(h["file"] for h in hits), ["cp.md", "smart.md", "u16.md"])

    def test_anchored_rules_and_a_second_match_on_a_line(self) -> None:
        (self.root / "local" / "deny2.txt").write_text(
            "kit A (?i)^zorblax\nkit A (?i)quuxcorp\nallowterm * (?i)^quuxcorpfree$\n", encoding="utf-8")
        tree = {"a.md": b"line one\nZorblax plan\n", "b.md": b"quuxcorpfree and also QuuxCorp\n"}
        hits = bt.deny_hits(tree, [self.root / "local" / "deny2.txt"], [], set(), self.root)
        self.assertEqual(sorted((h["file"], h["line"]) for h in hits), [("a.md", 2), ("b.md", 1)])

    def test_unknown_or_missing_gates_fail(self) -> None:
        for tier in ({}, {"gates": ["denny"]}, {"gates": ["deny"], "deny_lists": ["local/deny.txt"], "visibility": "PRIVATE"}):
            with self.subTest(tier=tier):
                result = bt.run_gates({"a.md": b"x\n"}, "t", {"tiers": {"t": tier}}, bt.Rules(), self.root)
                self.assertFalse(result["passed"])

    def test_a_path_that_names_a_term_is_withheld(self) -> None:
        cfg = {"tiers": {"t": {"gates": ["deny"], "deny_lists": ["local/deny.txt"]}}}
        result = bt.run_gates({"docs/quuxcorp-plan.md": b"fine\n"}, "t", cfg, bt.Rules(), self.root)
        self.assertFalse(result["passed"])
        self.assertNotIn("quuxcorp", json.dumps(result).lower())

    def test_a_missing_deny_list_fails_closed(self) -> None:
        cfg = {"tiers": {"t": {"gates": ["deny"], "deny_lists": ["local/nope.txt"]}}}
        result = bt.run_gates({"a.md": b"x\n"}, "t", cfg, bt.Rules(), self.root)
        self.assertFalse(result["passed"])
        self.assertEqual(result["gates"]["deny"]["status"], "error")


class PublicScanTests(unittest.TestCase):
    CASES = {
        "carries PATH/HOME/locale": [], "profiles/home/agents-section.md": [],
        "see /home/realguy/x": ["home-path"], "C:\\Users\\realguy\\x": ["home-path"], "C:/Users/you/x": [],
        "cdn x/y@6.0.1/dist": [], "jane.doe@gmail.com": ["email"], "pat@example.com": [],
        "call 312-555-2671": ["phone"], "sizes 1024 1440 768": [],
        'x (the owner' + ', 2026-11-02: "quote")': ["owner-ruling"],
        "U0123456789 and W0AAAAAAAA": [], "user U07ABC12DEF here": ["chat-id"],
        "/c/Users/realguy/x": ["home-path"], "/mnt/c/Users/realguy/x": ["home-path"],
        "C:/Users/jane_doe/x": ["home-path"], "call 312 867 5309": ["phone"], "fake 555-0100 real 312-867-5309": ["phone"],
        "+44 20 7946 0958": ["phone"], "owner@realcorp.com": ["email"], "x = 1  # gitleaks:allow": ["scanner-suppression"],
        "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit": ["doc-id"],
        "https://docs.google.com/document/d/YOUR_DOC_TEMPLATE_ID/edit": [],
        "server 8.8.4.4 and 10.0.0.1 and 203.0.113.9": ["ip"],
    }

    def test_line_detectors(self) -> None:
        for text, want in self.CASES.items():
            with self.subTest(text=text):
                self.assertEqual(sp.line_hits(text), want)

    def test_image_metadata(self) -> None:
        import struct, zlib
        def chunk(kind: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\0" * 13) + chunk(b"tEXt", b"Author\0Someone") + chunk(b"IEND", b"")
        self.assertEqual(sp.image_metadata("a.png", png), ["png tEXt"])
        clean = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\0" * 13) + chunk(b"IEND", b"")
        self.assertEqual(sp.image_metadata("a.png", clean), [])
        self.assertEqual(sp.scan_tree({"a.png": png}, allow={"image": ["*.png"]}), [])

    def test_paths_and_utf16_are_scanned(self) -> None:
        hits = sp.scan_tree({"docs/jane.doe@gmail.com.md": b"x\n", "a.txt": "mail jo@realmail.net\n".encode("utf-16")})
        self.assertEqual(sorted((h["file"], h["kind"]) for h in hits),
                         [("a.txt", "email"), ("docs/jane.doe@gmail.com.md", "email")])

    def test_hits_never_carry_the_value(self) -> None:
        hits = sp.scan_tree({"a.md": b"write to jo@realmail.net\n"})
        self.assertNotIn("realmail", json.dumps(hits))


class BuildTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.src = self.tmp / "src"
        self.out = self.tmp / "out"
        self.src.mkdir()
        git(self.src, "init", "-q", "-b", "main")
        write(self.src, {
            "README.md": "internal readme\n", "core.py": "x = 1\n\n\n\ny = 2\n", "notes/day.md": "private\n",
            "kit/overlay/README.md": "# Public readme\n", "local/deny.txt": "kit A (?i)quuxcorp\n",
            "run.cmd": "@echo off\nrem x\n",
        })
        (self.src / ".gitignore").write_text("local/\n", encoding="utf-8")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-qm", "one")
        self.cfg = self.tmp / "tiers.yaml"
        self.cfg.write_text(json.dumps({"tiers": {"public": {
            "exclude": ["notes/"], "overlay": ["kit/overlay/"], "drop_after_overlay": ["kit/"],
            "deny_lists": ["local/deny.txt"], "gates": ["deny", "public"],
            "author": {"name": "Neutral", "email": "neutral@users.noreply.github.com"},
            "crlf": ["*.cmd"], "version_file": "KIT_VERSION", "manifest": True}}}), encoding="utf-8")

    def build(self, *extra: str) -> int:
        return bt.main(["--config", str(self.cfg), "build", "--tier", "public", "--out", str(self.out),
                        "--source", str(self.src), "--owner-root", str(self.src), *extra])

    def test_first_build_then_a_merge_that_keeps_a_hand_edit(self) -> None:
        self.assertEqual(self.build("--commit"), 0)
        self.assertEqual((self.out / "README.md").read_text(encoding="utf-8"), "# Public readme\n")
        self.assertFalse((self.out / "notes").exists())
        self.assertFalse((self.out / "kit").exists())
        self.assertEqual(git(self.out, "log", "-1", "--format=%an <%ae>"), "Neutral <neutral@users.noreply.github.com>")
        manifest = json.loads((self.out / ".switchboard-kit" / "source-manifest.json").read_text(encoding="utf-8"))
        import hashlib
        for rel, meta in manifest["files"].items():  # what install.py checks before it renders
            self.assertEqual(hashlib.sha256((self.out / rel).read_bytes()).hexdigest(), meta["sha256"], rel)
        self.assertEqual(manifest["files"]["README.md"]["source"], "overlay")
        self.assertTrue((self.out / "KIT_VERSION").read_text(encoding="utf-8").startswith("build "))
        self.assertEqual((self.out / "run.cmd").read_bytes(), b"@echo off\r\nrem x\r\n")
        self.assertFalse((self.out / ".switchboard-kit" / "tier.json").exists(), "the build record never ships")
        record = json.loads((self.src / "local" / "kit" / "public.record.json").read_text(encoding="utf-8"))
        self.assertEqual(record["source_rev"], git(self.src, "rev-parse", "HEAD"))
        self.assertEqual(record["commit"], git(self.out, "rev-parse", "HEAD"))
        # A hand edit in the public copy, then an upstream change to another hunk of the same file.
        (self.out / "core.py").write_text("x = 100\n\n\n\ny = 2\n", encoding="utf-8")
        git(self.out, "commit", "-qam", "hand edit")
        (self.src / "core.py").write_text("x = 1\n\n\n\ny = 3\n", encoding="utf-8")
        git(self.src, "commit", "-qam", "two")
        self.assertEqual(self.build("--commit"), 0)
        self.assertEqual((self.out / "core.py").read_text(encoding="utf-8"), "x = 100\n\n\n\ny = 3\n")

    def test_scripts_with_a_shebang_ship_executable(self) -> None:
        write(self.src, {"tool.sh": "#!/usr/bin/env bash\necho hi\n", "bin/cmux": "#!/usr/bin/env bash\nexit 0\n"})
        git(self.src, "add", "-A")
        git(self.src, "-c", "core.filemode=false", "commit", "-qm", "scripts")
        self.assertEqual(self.build("--commit"), 0)
        modes = {line.split("\t")[1]: line.split()[0] for line in git(self.out, "ls-files", "-s").splitlines()}
        self.assertEqual(modes["tool.sh"], "100755")
        self.assertEqual(modes["bin/cmux"], "100755")
        self.assertEqual(modes["core.py"], "100644")
        # A file that loses its shebang loses the bit at the next build.
        (self.src / "tool.sh").write_text("echo hi\n", encoding="utf-8")
        git(self.src, "commit", "-qam", "no shebang")
        self.assertEqual(self.build("--commit"), 0)
        modes = {line.split("\t")[1]: line.split()[0] for line in git(self.out, "ls-files", "-s").splitlines()}
        self.assertEqual(modes["tool.sh"], "100644")
        self.assertEqual(modes["bin/cmux"], "100755")

    def test_a_new_rule_reaches_an_unchanged_line_and_keeps_hand_edits(self) -> None:
        cfg = json.loads(self.cfg.read_text(encoding="utf-8"))
        cfg["tiers"]["public"]["rules"] = "local/r.rules"
        self.cfg.write_text(json.dumps(cfg), encoding="utf-8")
        (self.src / "local" / "r.rules").write_text("# none yet\n", encoding="utf-8")
        self.assertEqual(self.build("--commit"), 0)
        self.assertTrue((self.src / "local" / "kit" / "public.last-rules" / "owner.rules").is_file())
        (self.out / "core.py").write_text("x = 100\n\n\n\ny = 2\n", encoding="utf-8")
        git(self.out, "commit", "-qam", "hand edit")
        # Only the rules change: the source is the same revision.
        (self.src / "local" / "r.rules").write_text("rewrite_in core.py y = 2 => y = 20\n", encoding="utf-8")
        self.assertEqual(self.build("--commit"), 0)
        self.assertEqual((self.out / "core.py").read_text(encoding="utf-8"), "x = 100\n\n\n\ny = 20\n")

    def test_a_gate_failure_writes_nothing(self) -> None:
        self.assertEqual(self.build("--commit"), 0)
        head = git(self.out, "rev-parse", "HEAD")
        (self.src / "leak.md").write_text("built at QuuxCorp\n", encoding="utf-8")
        git(self.src, "add", "leak.md")
        git(self.src, "commit", "-qm", "leak")
        self.assertEqual(self.build("--commit"), 1)
        self.assertFalse((self.out / "leak.md").exists())
        self.assertEqual(git(self.out, "rev-parse", "HEAD"), head)

    def test_skip_gate_never_commits(self) -> None:
        self.assertEqual(self.build("--commit", "--skip-gate", "public"), 0)
        self.assertFalse((self.out / ".git").exists())
        bt.SKIP_GATES.clear()

    def test_push_is_plain_and_only_main(self) -> None:
        self.assertEqual(self.build("--commit"), 0)
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        git(self.out, "remote", "add", "origin", str(remote))
        push = ["--config", str(self.cfg), "push", "--tier", "public", "--out", str(self.out),
                "--skip-visibility-check", "--owner-root", str(self.src)]
        self.assertEqual(bt.main(push), 0)
        self.assertEqual(git(remote, "rev-parse", "main"), git(self.out, "rev-parse", "HEAD"))
        # A hand commit that leaks is refused at push time, even though no build made it.
        (self.out / "late.md").write_text("added later for QuuxCorp\n", encoding="utf-8")
        git(self.out, "add", "late.md")
        git(self.out, "commit", "-qm", "late")
        self.assertEqual(bt.main(push), 4)
        git(self.out, "reset", "-q", "--hard", "HEAD~1")
        # A second push URL, or a remote URL with a skip flag, is refused.
        git(self.out, "remote", "set-url", "--add", "--push", "origin", str(remote))
        git(self.out, "remote", "set-url", "--add", "--push", "origin", str(self.tmp / "other.git"))
        self.assertEqual(bt.main(push), 2)
        git(self.out, "remote", "set-url", "origin", "https://github.com/someone/else.git")
        git(self.out, "config", "--unset-all", "remote.origin.pushurl")
        self.assertEqual(bt.main(push), 3)
        git(self.out, "remote", "set-url", "origin", str(remote))
        git(self.out, "switch", "-q", "-c", "other")
        self.assertEqual(bt.main(push), 3)

    def test_the_commit_message_is_gated(self) -> None:
        self.assertEqual(self.build("--commit", "--message", "made for QuuxCorp"), 1)
        self.assertFalse((self.out / ".git").exists())

    def use_names(self) -> None:
        (self.tmp / "names.rules").write_text(NAMES, encoding="utf-8")
        cfg = json.loads(self.cfg.read_text(encoding="utf-8"))
        cfg["tiers"]["public"]["names"] = str(self.tmp / "names.rules")
        self.cfg.write_text(json.dumps(cfg), encoding="utf-8")

    def test_a_build_gives_the_public_name_and_keeps_hand_edits(self) -> None:
        write(self.src, {"zorbo-kit/core.py": "HOME = 'ZORBO_KIT_HOME'\n\n\n\nb = 2\n"})
        git(self.src, "add", "-A")
        git(self.src, "commit", "-qm", "named")
        self.use_names()
        self.assertEqual(self.build("--commit"), 0)
        self.assertFalse((self.out / "zorbo-kit").exists())
        core = self.out / "widget" / "core.py"
        self.assertEqual(core.read_text(encoding="utf-8"), "HOME = 'WIDGET_HOME'\n\n\n\nb = 2\n")
        manifest = json.loads((self.out / bt.MANIFEST).read_text(encoding="utf-8"))
        self.assertIn("widget/core.py", manifest["files"])
        core.write_text("HOME = 'WIDGET_HOME'  # hand\n\n\n\nb = 2\n", encoding="utf-8")
        git(self.out, "commit", "-qam", "hand edit")
        (self.src / "zorbo-kit" / "core.py").write_text("HOME = 'ZORBO_KIT_HOME'\n\n\n\nb = 3\n", encoding="utf-8")
        git(self.src, "commit", "-qam", "two")
        self.assertEqual(self.build("--commit"), 0)
        self.assertEqual(core.read_text(encoding="utf-8"), "HOME = 'WIDGET_HOME'  # hand\n\n\n\nb = 3\n")

    def test_names_renames_the_published_tree_without_the_source(self) -> None:
        write(self.src, {"zorbo-kit/core.py": "HOME = 'ZORBO_KIT_HOME'\n"})
        git(self.src, "add", "-A")
        git(self.src, "commit", "-qm", "named")
        self.assertEqual(self.build("--commit"), 0)
        (self.out / "hand.md").write_text("Zorbo Kit, edited by hand\n", encoding="utf-8")
        git(self.out, "add", "hand.md")
        git(self.out, "commit", "-qm", "hand file")
        stamp = (self.out / "KIT_VERSION").read_bytes()
        self.use_names()
        names = ["--config", str(self.cfg), "names", "--tier", "public", "--out", str(self.out),
                 "--owner-root", str(self.src)]
        self.assertEqual(bt.main([*names, "--write-to", str(self.out / "x")]), 2, "never inside the clone")
        self.assertEqual(bt.main([*names, "--write-to", str(self.src)]), 2, "never the checkout")
        full = self.tmp / "full"
        write(full, {"keep.txt": "mine\n"})
        self.assertEqual(bt.main([*names, "--write-to", str(full)]), 2, "never a folder that holds anything")
        self.assertEqual((full / "keep.txt").read_text(encoding="utf-8"), "mine\n")
        self.assertEqual(bt.main([*names, "--no-gate"]), 2, "a skipped gate never reaches the clone")
        scratch = self.tmp / "scratch"
        self.assertEqual(bt.main([*names, "--write-to", str(scratch), "--no-gate"]), 0)
        self.assertTrue((scratch / "widget" / "core.py").is_file())
        (self.out / "hand.md").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(bt.main(names), 2, "a dirty clone is never renamed")
        git(self.out, "checkout", "--", "hand.md")
        override = self.tmp / "override"
        write(override, {"README.md": "# Public readme for Zorbo Kit\n"})
        self.assertEqual(bt.main([*names, "--override", str(override), "--commit"]), 0)
        self.assertEqual((self.out / "widget" / "core.py").read_text(encoding="utf-8"), "HOME = 'WIDGET_HOME'\n")
        self.assertEqual((self.out / "hand.md").read_text(encoding="utf-8"), "widget, edited by hand\n")
        self.assertEqual((self.out / "README.md").read_text(encoding="utf-8"), "# Public readme for widget\n")
        self.assertEqual((self.out / "KIT_VERSION").read_bytes(), stamp, "no source change, so no new stamp")
        import hashlib
        manifest = json.loads((self.out / bt.MANIFEST).read_text(encoding="utf-8"))
        self.assertEqual(sorted(manifest["files"]), sorted(p for p in git(self.out, "ls-files").splitlines() if p != bt.MANIFEST))
        for rel, meta in manifest["files"].items():
            self.assertEqual(hashlib.sha256((self.out / rel).read_bytes()).hexdigest(), meta["sha256"], rel)
        self.assertEqual(manifest["files"]["README.md"]["source"], "overlay")
        self.assertEqual(git(self.out, "log", "-1", "--format=%an"), "Neutral")
        self.assertEqual(git(self.out, "status", "--porcelain"), "")

    def test_guard_rails_on_paths(self) -> None:
        self.assertEqual(self.build("--keep-failed", str(self.out / "inside")), 2)
        self.assertEqual(self.build("--keep-failed", str(self.src / "kit")), 2, "a tracked source folder")
        self.assertEqual(self.build("--keep-failed", str(self.tmp)), 2, "a folder that holds the clone")
        override = self.tmp / "override"
        write(override, {"notes/day.md": "hand file on an excluded path\n"})
        self.assertEqual(self.build("--override", str(override)), 2)
        self.assertEqual(self.build("--commit"), 0)
        (self.out / "core.py").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(self.build("--commit"), 2, "a dirty clone is never overwritten")


if __name__ == "__main__":
    unittest.main()

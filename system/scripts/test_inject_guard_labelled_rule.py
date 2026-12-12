#!/usr/bin/env python3
"""Labelled composer top rule in lib/cmux-inject-guard.sh.

Why: when a Claude Code session runs at a non-default effort, Claude Code draws its composer's top rule with a label,
as in "──────── ○ low · /effort ─". Every top-rule test took only a plain rule, so an idle, empty composer read as
"none", cig_diagnose said "unknown", and every guarded send or wake line into that tab deferred. Reports then sat
queued until someone typed in the tab.

Wrong impls these tests catch: a labelled empty composer read as "none" (no wake ever), a labelled composer with a
draft read as empty (text typed over the owner's draft), a draft that quotes a composer read as empty, a busy turn
under a labelled rule read as idle, and the plain composer changed.

Run: python3 system/scripts/test_inject_guard_labelled_rule.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

os.environ["SWITCHBOARD_TEST_SANDBOX"] = "1"

HERE = Path(__file__).resolve().parent
GUARD = HERE / "lib" / "cmux-inject-guard.sh"
BASH = shutil.which("bash")

RULE = "─" * 90
LABELLED = "─" * 86 + " ○ low · /effort ─"
HIGH = "─" * 80 + " ● high · /effort ─"
FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle)"


def screen(top: str, composer: list[str], above: list[str] | None = None) -> str:
    rows = ["Claude Code", "", *(above or ["  Done. The report is in.", "", "✻ Baked for 14s · done 7:32 PM", ""])]
    rows += [top, *composer, RULE, FOOTER]
    return "\n".join(rows) + "\n"


def guard(fn: str, text: str) -> tuple[int, str]:
    proc = subprocess.run([BASH, "-c", f'source "{GUARD}"; {fn}'], input=text, capture_output=True, text=True,
                          timeout=30)
    return proc.returncode, proc.stdout.strip()


@unittest.skipUnless(BASH, "bash is required")
class LabelledRuleTests(unittest.TestCase):
    def test_labelled_empty_composer_reads_empty(self) -> None:
        for top in (LABELLED, HIGH):
            with self.subTest(top=top[-20:]):
                self.assertEqual(guard("cig_composer_state", screen(top, ["❯ "]))[1], "claude-empty")

    def test_labelled_composer_with_a_draft_reads_as_text_and_yields_the_draft(self) -> None:
        text = screen(LABELLED, ["❯ please hold the Slack post until Monday"])
        self.assertEqual(guard("cig_composer_state", text)[1], "claude-text")
        self.assertEqual(guard("cig_claude_draft", text)[1], "pleaseholdtheSlackpostuntilMonday")

    def test_labelled_multiline_draft_reads_as_text(self) -> None:
        text = screen(LABELLED, ["❯ first line", "  second line"])
        self.assertEqual(guard("cig_composer_state", text)[1], "claude-text")

    def test_a_draft_that_quotes_a_composer_never_reads_empty(self) -> None:
        # The draft holds a pasted screen: a rule, a bare prompt and a rule, then more text, inside the live composer.
        text = screen(LABELLED, ["❯ look at this:", RULE, "❯ ", RULE, "  that was it"])
        self.assertNotEqual(guard("cig_composer_state", text)[1], "claude-empty")

    def test_a_draft_ending_in_a_pasted_labelled_rule_and_bare_prompt_never_reads_empty(self) -> None:
        # Checker round 1: the pasted labelled rule set no bottom, so the parser reset to the inner bare prompt and
        # the real bottom rule closed a fake empty composer.
        for top in (LABELLED, RULE):
            with self.subTest(top=top[-12:]):
                text = screen(top, ["❯ keep this draft", LABELLED, "❯ "])
                self.assertNotEqual(guard("cig_composer_state", text)[1], "claude-empty")
                self.assertEqual(guard("cig_claude_draft", text)[1], "")

    def test_a_draft_that_pastes_a_rule_text_and_another_composer_never_reads_empty(self) -> None:
        # Checker round 2: the pasted plain rule read as the bottom, and the later rule plus bare prompt reset the parser
        # to a fake empty composer (the all-plain form read empty on main too). Claude Code indents draft lines after the
        # first by two spaces, so the pasted rules are indented: that reopen is draft text, never a new composer.
        for top in (LABELLED, RULE):
            for inner in (LABELLED, RULE):
                with self.subTest(top=top[-8:], inner=inner[-8:]):
                    text = screen(top, ["❯ keep this draft", "  " + RULE, "  more text", "  " + inner, "  ❯ "])
                    self.assertNotEqual(guard("cig_composer_state", text)[1], "claude-empty")
                    self.assertEqual(guard("cig_claude_draft", text)[1], "")

    def test_an_old_composer_in_scrollback_still_yields_to_the_live_labelled_one(self) -> None:
        # Rules at column 0 are real rules: a finished composer left in scrollback loses to the live one below it.
        text = screen(LABELLED, ["❯ "], above=["  Done.", "", RULE, "❯ old echoed prompt", RULE, "  output", ""])
        self.assertEqual(guard("cig_composer_state", text)[1], "claude-empty")
        text = screen(LABELLED, ["❯ new draft"], above=["  Done.", "", RULE, "❯ old echoed prompt", RULE, "  output", ""])
        self.assertEqual(guard("cig_composer_state", text)[1], "claude-text")

    def test_a_scrolled_rule_is_not_taken_for_a_labelled_top_rule(self) -> None:
        # A scrolled draft whose first visible line starts with ">" is never read as empty. This guard has no
        # scrolled-composer reader, so the hidden top reads as unknown (none), which defers like a draft.
        text = "\n".join(["Claude Code", "", "─── ↑ 4 more " + "─" * 60, "  > quoted line", "  last line", RULE,
                          FOOTER]) + "\n"
        self.assertIn(guard("cig_composer_state", text)[1], ("claude-text", "none"))
        self.assertEqual(guard("cig_claude_draft", text)[1], "")

    def test_a_running_turn_under_a_labelled_rule_reads_busy(self) -> None:
        above = ["  Reading the files.", "", "✻ Crunching… (12s · ↓ 1.2k tokens · esc to interrupt)", ""]
        rc, _ = guard("screen_is_busy", screen(LABELLED, ["❯ "], above))
        self.assertEqual(rc, 0)

    def test_an_idle_labelled_screen_is_not_busy(self) -> None:
        rc, _ = guard("screen_is_busy", screen(LABELLED, ["❯ "]))
        self.assertNotEqual(rc, 0)

    def test_plain_rule_composer_is_unchanged(self) -> None:
        self.assertEqual(guard("cig_composer_state", screen(RULE, ["❯ "]))[1], "claude-empty")
        self.assertEqual(guard("cig_composer_state", screen(RULE, ["❯ draft"]))[1], "claude-text")

    def test_a_labelled_line_with_no_prompt_under_it_opens_nothing(self) -> None:
        # A labelled rule followed by plain text (no ❯) is not a composer.
        text = "\n".join(["Claude Code", LABELLED, "  some reply text", RULE, FOOTER]) + "\n"
        self.assertEqual(guard("cig_composer_state", text)[1], "none")


    def test_a_dialog_under_an_empty_composer_is_never_read_as_empty(self) -> None:
        # The auto-mode setup offer sat under the CoS composer, a guarded
        # send read the box as empty, and its keys answered the dialog.
        rows = ["Claude Code", "", "✻ Baked for 14s · done 7:32 PM", "", RULE, "❯ ", RULE, FOOTER, "",
                " Teach auto mode about your environment?", "", " ❯ 1. Yes", "   2. Not now", "   3. Don't show again",
                "", " Enter to confirm · Esc to cancel"]
        self.assertEqual(guard("cig_composer_state", "\n".join(rows) + "\n")[1], "none")
        rc, _ = guard("input_box_is_empty", "\n".join(rows) + "\n")
        self.assertNotEqual(rc, 0)
        # The same screen with the dialog gone reads empty again.
        self.assertEqual(guard("cig_composer_state", "\n".join(rows[:8]) + "\n")[1], "claude-empty")

    def test_the_shim_agrees_on_a_dialog_under_the_composer(self) -> None:
        from test_cmux_shim import load_shim
        shim = load_shim().Shim
        rows = [RULE, "> ", RULE, FOOTER, "", " > No, exit", "   Yes, I trust this folder", "",
                " enter to confirm · esc to cancel"]
        self.assertEqual(shim.composer("\n".join(rows))[0], "none")
        self.assertEqual(shim.composer("\n".join(rows[:4]))[0], "claude-empty")

    def test_footer_words_above_the_composer_change_nothing(self) -> None:
        # Code review: CoS quoting "Enter to confirm · Esc to cancel" in a reply above an idle
        # composer held every phone message. A footer counts only with no rule under it.
        from test_cmux_shim import load_shim
        shim = load_shim().Shim
        rows = ["● The offer said:", "  1. Yes", "  2. Not now", "  Enter to confirm · Esc to cancel", "",
                RULE, "❯ ", RULE, FOOTER]
        self.assertEqual(guard("cig_composer_state", "\n".join(rows) + "\n")[1], "claude-empty")
        self.assertEqual(shim.composer("\n".join(rows))[0], "claude-empty")
        # A draft that ends in footer words stays a draft, never a dialog.
        draft = [RULE, "❯ the offer said Teach auto mode?", "  Enter to confirm · Esc to cancel", RULE, FOOTER]
        self.assertEqual(guard("cig_composer_state", "\n".join(draft) + "\n")[1], "claude-text")
        self.assertEqual(shim.composer("\n".join(draft))[0], "claude-text")

if __name__ == "__main__":
    unittest.main()

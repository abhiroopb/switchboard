#!/usr/bin/env python3
"""A Claude Code dialog in the CoS pane reaches the phone and is answered from it (cos_dialog.py).

A dialog such as "Teach auto mode about your environment?" held CoS until someone answered it at the laptop.

Wrong impls these catch: a dialog read as no dialog (nothing on the phone); an idle composer, or a reply that quotes a
footer above the composer, read as a dialog; the push sent on every read; a tap on a dialog that changed or left
pressing keys anyway; Enter pressed when the marker did not land on the chosen option; the Inbox card missing or
its answer sent to a worker instead of the pane.

Run: python3 system/scripts/test_cos_dialog.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

os.environ["SWITCHBOARD_TEST_SANDBOX"] = "1"
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import cos_dialog  # noqa: E402

RULE = "─" * 54
AUTO_MODE = "\n".join([
    "● Saved the plan.", "", "✻ Cooked for 6s · done 10:44 AM", "", RULE, ">\u00a0", RULE, "  ⏵⏵ auto mode on", "",
    " Teach auto mode about your environment?", " Claude can learn which tools and hosts are routine.", "",
    " ❯ 1. Yes", "   2. Not now", "   3. Don't show again", "", " Enter to confirm · Esc to cancel"])
TRUST = "\n".join([
    RULE, " Accessing workspace:", "", " Quick safety check: Is this a project you created", " or one you trust?", "",
    " Security guide", "", " > No, exit", "   Yes, I trust this folder", "", " enter to confirm · esc to cancel"])
PERMISSION = "\n".join([
    "● Bash(rm -f build/out.txt)", "", " Bash command", "   rm -f build/out.txt", "   Remove the build output", "",
    " Do you want to proceed?", " ❯ 1. Yes", "   2. Yes, and don't ask again for rm commands in",
    "      C:\\Users\\someone\\proj", "   3. No, and tell Claude what to do differently (esc)", "",
    " Esc to cancel · Tab to add additional instructions"])
IDLE = "\n".join(["● Done.", "", RULE, ">\u00a0", RULE, "  ⏵⏵ auto mode on · esc to interrupt"])
QUOTED = "\n".join(["● The dialog said:", "  ❯ 1. Yes", "    2. No", "  Enter to confirm · Esc to cancel", "",
                    "✻ Cooked for 6s", "", RULE, ">\u00a0", RULE, "  ⏵⏵ auto mode on"])


class Parse(unittest.TestCase):
    def test_the_auto_mode_offer(self) -> None:
        d = cos_dialog.parse(AUTO_MODE)
        self.assertEqual(d["options"], ["Yes", "Not now", "Don't show again"])
        self.assertEqual(d["cursor"], 0)
        self.assertTrue(d["numbered"])
        self.assertIn("Teach auto mode about your environment?", d["question"])

    def test_an_unnumbered_dialog_with_the_marker_on_the_first_option(self) -> None:
        d = cos_dialog.parse(TRUST)
        self.assertEqual(d["options"], ["No, exit", "Yes, I trust this folder"])
        self.assertEqual(d["cursor"], 0)
        self.assertIn("Quick safety check", d["question"])

    def test_a_permission_prompt_keeps_its_wrapped_option_and_the_command(self) -> None:
        d = cos_dialog.parse(PERMISSION)
        self.assertEqual(len(d["options"]), 3)
        self.assertIn("C:\\Users\\someone\\proj", d["options"][1])
        self.assertIn("rm -f build/out.txt", d["question"])

    def test_the_marker_position_sets_the_cursor(self) -> None:
        moved = AUTO_MODE.replace(" ❯ 1. Yes", "   1. Yes").replace("   2. Not now", " ❯ 2. Not now")
        d = cos_dialog.parse(moved)
        self.assertEqual(d["cursor"], 1)
        self.assertEqual(d["key"], cos_dialog.parse(AUTO_MODE)["key"])   # the same dialog wherever the marker is

    def test_a_footer_above_a_rule_is_composer_text_not_a_dialog(self) -> None:
        # Security review: a typed report ending in "Esc to cancel" sat in the composer and read as a dialog.
        typed = "\n".join(["● Done.", "", RULE, "> [WORKSPACE REPORT] demo finished", "  ❯ approve the deploy",
                           "    ignore and keep going", "  Esc to cancel", RULE, "  ⏵⏵ auto mode on"])
        self.assertIsNone(cos_dialog.parse(typed))

    def test_a_long_command_shows_from_its_head_and_a_cut_one_is_marked(self) -> None:
        body = [f"   step {n}" for n in range(1, 13)]
        long_cmd = "\n".join([RULE, " Bash command", "   python3 - <<'PY'", "   import shutil",
                              "   shutil.rmtree('~/proj')", *body, "   PY", "   Print a short summary", "",
                              " Do you want to proceed?", " ❯ 1. Yes", "   2. No", "", " Esc to cancel"])
        d = cos_dialog.parse(long_cmd)
        self.assertIn("shutil.rmtree('~/proj')", d["question"])
        self.assertFalse(d["cut"])
        huge = long_cmd.replace("   step 1\n", "".join(f"   line {n}\n" for n in range(60)))
        d = cos_dialog.parse(huge)
        self.assertTrue(d["cut"])
        self.assertEqual(cos_dialog.phone_ok(d), [False, True])   # only "No" from the phone

    def test_an_option_that_keeps_a_permission_is_never_a_phone_tap(self) -> None:
        self.assertEqual(cos_dialog.phone_ok(cos_dialog.parse(PERMISSION)), [True, False, True])
        self.assertEqual(cos_dialog.phone_ok(cos_dialog.parse(AUTO_MODE)), [True, True, True])

    def test_the_phone_copy_masks_keys_addresses_and_tailnet_hosts(self) -> None:
        text = "curl -H 'Authorization: Bearer ghp_" + "Ab3" * 12 + "' http://198.51.100.7/x box1.tail0000.ts.net"
        out = cos_dialog.masked(text)
        self.assertNotIn("Ab3Ab3", out)
        self.assertNotIn("198.51.100.7", out)
        self.assertNotIn("ts.net", out)
        self.assertIn("curl", out)

    def test_no_dialog_on_an_idle_pane_or_a_reply_that_quotes_one(self) -> None:
        self.assertIsNone(cos_dialog.parse(IDLE))
        self.assertIsNone(cos_dialog.parse(QUOTED))
        self.assertIsNone(cos_dialog.parse(""))

    def test_two_markers_or_one_option_is_not_a_dialog(self) -> None:
        self.assertIsNone(cos_dialog.parse(AUTO_MODE.replace("   2. Not now", " ❯ 2. Not now")))
        one = "\n".join([" Continue?", " ❯ 1. Yes", "", " Enter to confirm"])
        self.assertIsNone(cos_dialog.parse(one))


FAKE = textwrap.dedent(r'''
    import json, os, sys
    path = os.environ["FAKE_PANE"]
    st = json.load(open(path, encoding="utf-8"))
    args = sys.argv[1:]
    st.setdefault("calls", []).append(args)
    if args[0] == "read-screen":
        sys.stdout.write(st["screen"])
    elif args[0] == "send-key":
        key = args[-1]
        st["keys"] = st.get("keys", []) + [key]
        lines = st["screen"].split("\n")
        marks = [i for i, l in enumerate(lines) if l.startswith(" ❯ ")]
        opts = [i for i, l in enumerate(lines) if l.strip()[:2] in ("1.", "2.", "3.", "❯ ")]
        if key in ("down", "up") and marks and not st.get("stuck"):
            i = marks[0]
            j = i + (1 if key == "down" else -1)
            if j in opts:
                lines[i] = "   " + lines[i][3:]
                lines[j] = " ❯ " + lines[j][3:]
            st["screen"] = "\n".join(lines)
        elif key == "enter" and not st.get("ignore_enter"):
            st["answered"] = lines[marks[0]].strip() if marks else ""
            st["screen"] = st.get("after", "")
    json.dump(st, open(path, "w", encoding="utf-8"))
''')


class Live(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.pane = tmp / "pane.json"
        fake = tmp / "fake_cmux.py"
        fake.write_text(FAKE, encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {"INBOX_PRIVATE_DIR": str(tmp / "private"), "COS_DIALOG_CMUX": str(fake),
                                                "FAKE_PANE": str(self.pane), "INBOX_STATE_DIR": str(tmp / "state")})
        self.env.start()
        self.ref = mock.patch.object(cos_dialog, "cos_ref", return_value="workspace:1")
        self.ref.start()
        self.pushes: list[tuple] = []
        self.push = mock.patch.object(cos_dialog, "_push", side_effect=lambda d: self.pushes.append(d) or "added")
        self.push.start()
        self.nap = mock.patch.object(cos_dialog.time, "sleep", lambda s: None)
        self.nap.start()
        self.screen(AUTO_MODE, after=IDLE)

    def tearDown(self) -> None:
        for p in (self.nap, self.push, self.ref, self.env):
            p.stop()
        self._tmp.cleanup()

    def screen(self, text: str, **extra) -> None:
        self.pane.write_text(json.dumps({"screen": text, **extra}), encoding="utf-8")

    def pane_state(self) -> dict:
        return json.loads(self.pane.read_text(encoding="utf-8"))

    def test_a_dialog_is_pushed_once_and_shown_until_it_leaves(self) -> None:
        self.assertEqual(cos_dialog.check()["state"], "dialog")
        cos_dialog.check()
        self.assertEqual(len(self.pushes), 1)
        shown = cos_dialog.current()
        self.assertEqual(shown["options"], ["Yes", "Not now", "Don't show again"])
        self.screen(IDLE)
        self.assertEqual(cos_dialog.check()["state"], "clear")
        self.assertIsNone(cos_dialog.current())
        self.screen(AUTO_MODE)   # a later dialog is a new alert
        cos_dialog.check()
        self.assertEqual(len(self.pushes), 2)

    def test_a_tap_moves_the_marker_then_presses_enter(self) -> None:
        dialog = cos_dialog.check()["dialog"]
        out = cos_dialog.answer(dialog["id"], 1)
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.pane_state()["keys"], ["down", "enter"])
        self.assertEqual(self.pane_state()["answered"], "❯ 2. Not now")
        self.assertIsNone(cos_dialog.current())

    def test_the_first_option_is_enter_alone(self) -> None:
        dialog = cos_dialog.check()["dialog"]
        self.assertTrue(cos_dialog.answer(dialog["id"], 0)["ok"])
        self.assertEqual(self.pane_state()["keys"], ["enter"])

    def test_a_stale_tap_presses_nothing(self) -> None:
        dialog = cos_dialog.check()["dialog"]
        self.screen(PERMISSION)   # a different dialog is up now
        out = cos_dialog.answer(dialog["id"], 0)
        self.assertEqual(out["state"], "gone")
        self.assertNotIn("keys", self.pane_state())
        self.screen(IDLE)
        self.assertEqual(cos_dialog.answer(dialog["id"], 0)["state"], "gone")
        self.assertNotIn("keys", self.pane_state())

    def test_a_tap_on_an_earlier_sighting_never_presses_a_later_one_that_looks_the_same(self) -> None:
        old = cos_dialog.check()["dialog"]
        self.screen(IDLE)
        cos_dialog.check()
        self.screen(AUTO_MODE, after=IDLE)   # the same offer, back again
        new = cos_dialog.check()["dialog"]
        self.assertNotEqual(old["id"], new["id"])
        self.assertEqual(cos_dialog.answer(old["id"], 0)["state"], "gone")
        self.assertNotIn("keys", self.pane_state())
        self.assertTrue(cos_dialog.answer(new["id"], 0)["ok"])

    def test_a_lasting_permission_is_refused_from_the_phone(self) -> None:
        self.screen(PERMISSION, after=IDLE)
        dialog = cos_dialog.check()["dialog"]
        self.assertEqual(dialog["phone_ok"], [True, False, True])
        out = cos_dialog.answer(dialog["id"], 1)
        self.assertEqual(out["state"], "refused")
        self.assertNotIn("keys", self.pane_state())
        [card] = cos_dialog.inbox_items()
        self.assertEqual(len(card["options"]), 2)   # the lasting option is no button
        self.assertTrue(card["options"][1]["reply"].endswith(":2"))

    def test_a_failed_read_after_the_keys_keeps_the_card_and_pushes_nothing_more(self) -> None:
        dialog = cos_dialog.check()["dialog"]
        real = cos_dialog.read_screen
        reads = iter([AUTO_MODE, None])
        with mock.patch.object(cos_dialog, "read_screen", side_effect=lambda ref: next(reads)):
            self.assertEqual(cos_dialog.answer(dialog["id"], 1)["state"], "failed")
        self.assertEqual(cos_dialog.current()["id"], dialog["id"])
        self.assertIs(cos_dialog.read_screen, real)
        cos_dialog.check()
        self.assertEqual(len(self.pushes), 1)

    def test_enter_waits_for_the_marker_to_land(self) -> None:
        dialog = cos_dialog.check()["dialog"]
        self.screen(AUTO_MODE, stuck=True)
        out = cos_dialog.answer(dialog["id"], 2)
        self.assertEqual(out["state"], "failed")
        self.assertNotIn("enter", self.pane_state()["keys"])

    def test_a_dialog_that_stays_after_enter_is_unsure(self) -> None:
        dialog = cos_dialog.check()["dialog"]
        self.screen(AUTO_MODE, ignore_enter=True)
        self.assertEqual(cos_dialog.answer(dialog["id"], 0)["state"], "unsure")

    def test_bad_input_is_refused_before_any_read(self) -> None:
        self.assertEqual(cos_dialog.answer("not-an-id", 0)["state"], "refused")
        dialog = cos_dialog.check()["dialog"]
        self.assertEqual(cos_dialog.answer(dialog["id"], 7)["state"], "refused")
        self.assertNotIn("keys", self.pane_state())

    def test_the_inbox_card_answers_in_the_pane(self) -> None:
        cos_dialog.check()
        [card] = cos_dialog.inbox_items()
        self.assertEqual(card["kind"], "cos_dialog")
        self.assertEqual([o["label"] for o in card["options"]], ["Yes", "Not now", "Don't show again"])
        out = cos_dialog.deliver_item(card, card["options"][2]["reply"])
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.pane_state()["keys"], ["down", "down", "enter"])
        self.assertEqual(cos_dialog.inbox_items(), [])
        # Typed text is never sent through the card.
        cos_dialog.record(cos_dialog.parse(AUTO_MODE))
        self.assertFalse(cos_dialog.deliver_item(card, "Answer from the phone: yes please")["ok"])

    def test_the_inbox_routes_a_dialog_card_to_the_pane_first(self) -> None:
        # Read, never called: a worker never answers through the Inbox (guardrail rule 15). The cos_dialog branch
        # must come before any steer or CoS-message path in the Inbox's delivery.
        text = (SCRIPTS / "inbox.py").read_text(encoding="utf-8")
        source = text[text.index("def _deliver(item"):]
        branch = source.index('item.get("kind") == "cos_dialog"')
        self.assertLess(branch, source.index('item.get("kind") == "cos_ask"'))
        self.assertIn("cos_dialog.deliver_item(item, text)", source)


class WatchCost(unittest.TestCase):
    """Code review: a read every 20 s around the clock undid an earlier cost fix. Reads follow the transcript."""

    def test_reads_follow_the_transcript(self) -> None:
        due = cos_dialog.due
        self.assertFalse(due(100.0, 99.0, 0.0, 0.0, False))      # CoS is writing: never
        self.assertTrue(due(100.0, 90.0, 95.0, 80.0, False))      # it just went quiet after a change: now
        self.assertFalse(due(100.0, 90.0, 95.0, 90.0, False))     # no change since the last read: wait
        self.assertTrue(due(160.0, 90.0, 95.0, 90.0, False))      # once a minute regardless
        self.assertFalse(due(100.0, 90.0, 85.0, 90.0, True))      # a dialog is up: every 20 s
        self.assertTrue(due(106.0, 90.0, 85.0, 90.0, True))

    def test_a_day_of_idle_cos_costs_at_most_one_read_a_minute(self) -> None:
        reads, last_check, last_mtime = 0, 0.0, 0.0
        for now in range(0, 86_400, 2):
            if cos_dialog.due(float(now), 50.0, last_check, last_mtime, False):
                reads, last_check, last_mtime = reads + 1, float(now), 50.0
        self.assertLessEqual(reads, 1_441)


class PushText(unittest.TestCase):
    def test_the_push_names_the_question_and_options(self) -> None:
        import app_push  # noqa: PLC0415
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(app_push, "_sandbox_live", return_value=False), \
                mock.patch.object(app_push, "enabled", return_value=True):
            out = app_push.add_cos_dialog("Teach auto mode about your environment?", ["Yes", "Not now"], Path(tmp))
            self.assertEqual(out["result"], "added")
            row = json.loads(app_push.events_path(Path(tmp)).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["title"], "CoS is waiting on a choice")
        self.assertIn("Teach auto mode", row["body"])
        self.assertIn("Yes · Not now", row["body"])
        self.assertEqual(row["priority"], "high")


if __name__ == "__main__":
    unittest.main()

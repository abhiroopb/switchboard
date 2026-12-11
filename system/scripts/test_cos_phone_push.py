#!/usr/bin/env python3
"""CoS phone push (the owner's q1 (b), rt-000000000203).

cos_phone_push.py tells CoS to call PushNotification for owner asks (worker questions,
waiting prompts, blocked or failed reports, ruling asks) and every finished worker report,
only while the laptop has seen no input for 5 minutes, never 10 PM to 7 AM PT, at most one
push per 10 minutes with the rest named in the next push. Wrong impls these tests catch: a
push for the owner's own typing, a digest, or a usage-limit resume; a push while the owner is
at the laptop or overnight; two pushes inside 10 minutes; a held alert the next push forgets;
a message over 200 characters or with markdown; a missed push that leaves no log; a Stop
block that loops; a kill switch that does nothing; and a hook that cues outside CoS.
Every test runs on a temporary root and state folder; nothing reaches a phone or a tab.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SURFACE = ROOT / "system" / "claude-marketplace" / "plugins" / "switchboard" / "hooks" / "surface-context.py"
sys.path.insert(0, str(HERE))
import cos_phone_push as push  # noqa: E402

TASK = "rt-000000000205"  # invented
AFTERNOON = "2026-11-16T22:00:00Z"   # 2:00 PM PT on a Monday
DONE = f"[📊 Switchboard Maintenance · {TASK}] done: **Heartbeat hook cut landed:** the `cmux` heartbeat now runs inside the bridge."
QUESTION = (f"[WORKER QUESTION] Example Power worker ({TASK}, q1) asks: From 4:45 to 9:34 AM nobody used the laptop. "
            f"Options: (a) log it; (b) skip. Default (a).")


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="phone-push-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "repo"
        (self.root / "system" / "state").mkdir(parents=True)
        self.local = self.tmp / "local"
        (self.local / "machines").mkdir(parents=True)
        self.env = mock.patch.dict(os.environ, {
            "SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS": "900", "SWITCHBOARD_PHONE_PUSH_NOW": AFTERNOON,
            "SWITCHBOARD_LOCAL_DIR": str(self.local), "SWITCHBOARD_MACHINE": "TESTBOX",
            "SWITCHBOARD_PHONE_PUSH_STATE_DIR": str(self.tmp / "state"), "SWITCHBOARD_PHONE_PUSH_NO_TIMER": "1",
            push.PRESENCE_ENV: "1",   # a switchboard launch; Override drops it
            "SWITCHBOARD_PHONE_PUSH_CLAUDE": "on",   # these pin the Claude leg; AppOnly covers the default
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        # Pin the switches' defaults: a shared copy ships them off, and these tests need them on.
        for name in ("PUSH_DEFAULT", "REMOTE_CONTROL_DEFAULT"):
            patcher = mock.patch.object(push, name, "on")
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("SWITCHBOARD_TZ", None)
        os.environ.pop("SWITCHBOARD_PHONE_PUSH_QUIET", None)
        os.environ.pop("SWITCHBOARD_PHONE_PUSH", None)
        os.environ.pop("SWITCHBOARD_PHONE_PUSH_LOCKED", None)
        os.environ.pop("SWITCHBOARD_COS_REMOTE_CONTROL", None)
        os.environ.pop("SWITCHBOARD_COS_RESTART", None)

    def ledger(self, **row) -> None:
        (self.root / "system" / "state" / "running-tasks.json").write_text(
            json.dumps({"tasks": [{"id": TASK, "workstream": "switchboard-maintenance", **row}]}), encoding="utf-8")

    def decide(self, prompt: str, session: str = "cos-1", **env: str) -> dict:
        with mock.patch.dict(os.environ, env):
            return push.decide(prompt, session, self.root) or {}

    def decisions(self) -> list[dict]:
        path = self.tmp / "state" / "decisions.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class Classify(Base):
    def kind(self, prompt: str) -> str:
        event = push.classify(prompt, self.root)
        return event["kind"] if event else ""

    def test_owner_asks_and_reports(self) -> None:
        self.assertEqual(self.kind(QUESTION), "question")
        self.assertEqual(self.kind(f"[WORKER QUESTION] Example Power worker ({TASK}): a Windows admin prompt is on screen."),
                         "question")
        self.assertEqual(self.kind(DONE), "done")
        self.assertEqual(self.kind(f"[📱 Browser Control · {TASK}] blocked: the Brave bridge is missing."), "blocked")
        self.assertEqual(self.kind(f"[📱 Browser Control · {TASK}] failed: rebase conflict."), "failed")
        self.assertEqual(self.kind(f"[{TASK} switchboard-maintenance] done: fallback lead."), "done")

    def test_waiting_prompt_from_the_relay(self) -> None:
        line = (f"[ROUTER REPORT] 🔐 📊 Switchboard Maintenance 2, the Switchboard Maintenance worker for {TASK} (workspace:12) "
                f"is waiting on a permission prompt.\nPrompt: Allow rm?")
        event = push.classify(line, self.root)
        self.assertEqual(event["kind"], "waiting")
        self.assertEqual(event["name"], "Switchboard Maintenance")
        self.assertIn("permission prompt", push.compose(event, 0))
        # An own-task-files case is one CoS clears by itself.
        self.assertIsNone(push.classify(line + "\nCase: own task files. The only destructive part deletes ...", self.root))

    def test_ruling_from_the_row_or_an_owner_follow_up(self) -> None:
        self.ledger(needs_ruling=True, status="active")
        self.assertEqual(self.kind(f"[⚙️ Claude Remote Access · {TASK}] Which events should push? Options: (a) asks; (b) all."),
                         "ruling")
        self.ledger(status="done")
        self.assertEqual(self.kind(f"[⚙️ Claude Remote Access · {TASK}] done: Built it. Follow-up: the owner picks a vendor."),
                         "ruling")
        # The flag is never cleared, so a done report on that row stays a done push (code review).
        self.ledger(needs_ruling=True, status="done")
        self.assertEqual(self.kind(f"[⚙️ Claude Remote Access · {TASK}] done: all set."), "done")
        self.assertEqual(self.kind(f"[⚙️ Claude Remote Access · {TASK}] later progress line."), "")
        self.ledger(status="active")
        # An active mid-task update with no ask pushes nothing.
        self.assertEqual(self.kind(f"[⚙️ Claude Remote Access · {TASK}] halfway through the build."), "")

    def test_spilled_report_reads_the_full_message(self) -> None:
        self.ledger(status="done")
        spill = self.tmp / "msg.txt"
        spill.write_text(f"[⚙️ Claude Remote Access · {TASK}] done: long text. Follow-up: the owner approves the send.",
                         encoding="utf-8")
        line = f"[⚙️ Claude Remote Access · {TASK}] done: long text … [full message, 900 characters: {spill}: read that file and show it in full]"
        event = push.classify(line, self.root)
        self.assertEqual(event["kind"], "ruling")
        self.assertNotIn("full message", event["text"])

    def test_never_pushes(self) -> None:
        for prompt in ("I reset usage should be back", "2b", "show command-center digest now",
                       "[NEXT-UP AUTOPOST] 3 topics", "[ROUTER REPORT] Claude usage limit reset at 1:00 PM PT. CoS resumed.",
                       f"[WORKSPACE REPORT] Computer Upgrade ({TASK}): analysis is under way.",
                       "[auto-push-20261115] done: pushed main.",
                       f"[📊 Switchboard Maintenance · {TASK}] cancelled: owner dropped it.",
                       f"[📊 Switchboard Maintenance · {TASK}] deferred: later."):
            self.assertEqual(self.kind(prompt), "", prompt)


class Message(Base):
    def test_one_plain_line_under_200(self) -> None:
        event = push.classify(DONE + " " + "word " * 80, self.root)
        message = push.compose(event, 3)
        self.assertLess(len(message), 200)
        self.assertTrue(message.startswith("Switchboard Maintenance done: Heartbeat hook cut landed: the cmux heartbeat"), message)
        self.assertTrue(message.endswith(" (plus 3 more since the last push)"), message)
        for mark in ("**", "`", "\n", '"', "📊"):
            self.assertNotIn(mark, message)

    def test_question_lead(self) -> None:
        message = push.compose(push.classify(QUESTION, self.root), 0)
        self.assertTrue(message.startswith("Example Power asks: From 4:45 to 9:34 AM"), message)


class Gates(Base):
    def test_away_pushes_once_then_holds_then_names_the_held(self) -> None:
        first = self.decide(DONE)
        self.assertEqual(first["decision"], "cued")
        self.assertIn("PushNotification", first["cue"])
        self.assertIn(first["message"], first["cue"])
        second = self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:01:00Z")
        self.assertEqual((second["decision"], second["held"]), ("held", 1))
        self.assertNotIn("cue", second)
        third = self.decide(f"[📱 Browser Control · {TASK}] blocked: bridge missing.",
                            SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:10:01Z")
        self.assertEqual(third["decision"], "cued")
        self.assertIn("plus 1 more since the last push", third["message"])
        pending = json.loads((self.tmp / "state" / "pending" / "cos-1.json").read_text(encoding="utf-8"))
        self.assertEqual(len(pending), 2)

    def test_an_ask_leads_a_push_over_finished_reports(self) -> None:
        self.decide(DONE)
        self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:01:30Z")
        later = self.decide(f"[📊 Switchboard Maintenance · {TASK}] done: second report.", SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:11:00Z")
        self.assertEqual(later["lead"], "question")
        self.assertTrue(later["message"].startswith("Example Power asks:"), later["message"])
        self.assertIn("plus 1 more", later["message"])

    def test_a_held_question_flushes_on_the_next_callback(self) -> None:
        """Code review: a question held behind a push was never sent and never logged."""
        self.decide(DONE)
        self.assertEqual(self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:01:00Z")["decision"], "held")
        # Inside the window nothing flushes, and a non-event callback logs nothing.
        self.assertEqual(self.decide("[NEXT-UP AUTOPOST] 2 topics", SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:01:30Z"), {})
        flush = self.decide("[NEXT-UP AUTOPOST] 2 topics", SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:30:00Z")
        self.assertEqual((flush["decision"], flush["lead"]), ("cued", "question"))
        self.assertTrue(flush["message"].startswith("Example Power asks:"), flush["message"])
        self.assertNotIn("more since", flush["message"])
        self.assertEqual(self.decide("[NEXT-UP AUTOPOST] 2 topics", SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T23:00:00Z"), {})

    def test_quiet_hours_send_a_held_ask_to_the_missed_log(self) -> None:
        self.decide(DONE, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-17T05:55:00Z")   # 9:55 PM PT
        self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-17T05:56:00Z")
        self.assertEqual(self.decide("[NEXT-UP AUTOPOST] x", SWITCHBOARD_PHONE_PUSH_NOW="2026-11-17T06:30:00Z"), {})
        missed = (self.tmp / "state" / "missed.jsonl").read_text(encoding="utf-8")
        self.assertIn("held_quiet_hours", missed)
        self.assertIn('"kind": "question"', missed)

    def test_a_waiting_prompt_repeats_after_30_minutes(self) -> None:
        line = f"[ROUTER REPORT] 🔐 Tab, the Switchboard Maintenance worker for {TASK} (workspace:12) is waiting on a question."
        self.assertEqual(self.decide(line)["decision"], "cued")
        self.assertEqual(self.decide(line, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:20:00Z")["decision"], "repeat")
        self.assertEqual(self.decide(line, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:31:00Z")["decision"], "cued")

    def test_present_unknown_and_locked(self) -> None:
        self.assertEqual(self.decide(DONE, SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS="299")["decision"], "present")
        # A failed desktop open with recent input is a UAC prompt the owner is about to click (code review).
        self.assertEqual(self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS="12", SWITCHBOARD_PHONE_PUSH_LOCKED="1")["decision"],
                         "present")
        self.assertEqual(self.decide(QUESTION.replace("q1", "q2"), SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS="90",
                                     SWITCHBOARD_PHONE_PUSH_LOCKED="1")["decision"], "cued")

    def test_unknown_presence_never_pushes(self) -> None:
        with mock.patch.object(push, "_windows_presence", side_effect=OSError("no user32")), \
             mock.patch.object(push, "_mac_idle", return_value=None):
            os.environ.pop("SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS", None)
            self.assertEqual(push.presence()["state"], "unknown")
            self.assertEqual(push.decide(DONE, "cos-1", self.root)["decision"], "unknown")

    def test_held_alerts_clear_when_the_owner_is_back(self) -> None:
        self.decide(DONE)
        self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:01:00Z")
        self.decide(f"[📱 Browser Control · {TASK}] failed: x.", SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:20:00Z",
                    SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS="10")
        later = self.decide(f"[📱 Browser Control · {TASK}] blocked: y.", SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T23:00:00Z")
        self.assertEqual(later["decision"], "cued")
        self.assertNotIn("more since", later["message"])

    def test_quiet_hours_pacific(self) -> None:
        for moment, want in (("2026-11-17T06:00:00Z", "quiet"),    # 10:00 PM PT
                             ("2026-11-17T14:59:00Z", "quiet"),    # 6:59 AM PT
                             ("2026-11-17T05:59:00Z", "cued")):    # 9:59 PM PT
            decision = self.decide(f"[📊 Switchboard Maintenance · {TASK}] done: at {moment}.", session=moment,
                                   SWITCHBOARD_PHONE_PUSH_NOW=moment)
            self.assertEqual(decision["decision"], want, moment)
        seven = self.decide(f"[📊 Switchboard Maintenance · {TASK}] done: seven.", SWITCHBOARD_PHONE_PUSH_NOW="2026-11-17T15:20:00Z")
        self.assertEqual(seven["decision"], "cued")   # 7:20 AM PT, past the window of the 9:59 PM push

    def test_quiet_hours_follow_the_configured_zone_and_hours(self) -> None:
        # 3:00 AM UTC is 10 PM in New York and 7 PM in Los Angeles.
        moment = "2026-11-17T03:00:00Z"
        ny = self.decide(f"[📊 Switchboard Maintenance · {TASK}] done: ny.", session="ny", SWITCHBOARD_PHONE_PUSH_NOW=moment,
                         SWITCHBOARD_TZ="America/New_York")
        self.assertEqual(ny["decision"], "quiet")
        la = self.decide(f"[📊 Switchboard Maintenance · {TASK}] done: la.", session="la", SWITCHBOARD_PHONE_PUSH_NOW=moment)
        self.assertEqual(la["decision"], "cued")
        late = "2026-11-17T07:30:00Z"   # 11:30 PM PT
        off = self.decide(f"[📊 Switchboard Maintenance · {TASK}] done: off.", session="off", SWITCHBOARD_PHONE_PUSH_NOW=late,
                          SWITCHBOARD_PHONE_PUSH_QUIET="off")
        self.assertEqual(off["decision"], "cued")

    def test_quiet_window_parsing(self) -> None:
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_QUIET": "23-6"}):
            self.assertEqual(push.quiet_window(), (23, 6))
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_QUIET": "off"}):
            self.assertIsNone(push.quiet_window())
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_QUIET": "nonsense"}):
            self.assertEqual(push.quiet_window(), (push.QUIET_START, push.QUIET_END))
        (self.local / "machines" / "TESTBOX.env").write_text("SWITCHBOARD_PHONE_PUSH_QUIET=1-5\n", encoding="utf-8")
        self.assertEqual(push.quiet_window(self.root), (1, 5))
        when = push.parse_iso("2026-11-17T02:00:00Z")   # 6 PM PT, 9 PM ET
        self.assertFalse(push.in_quiet_hours(when, self.root))
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_QUIET": "18-19"}):
            self.assertTrue(push.in_quiet_hours(when))
        self.assertEqual(push.zone_label(when), "PT")
        with mock.patch.dict(os.environ, {"SWITCHBOARD_TZ": "America/New_York"}):
            self.assertEqual(push.zone_label(when), "EST")

    def test_an_unset_switch_uses_the_shipped_default(self) -> None:
        with mock.patch.object(push, "PUSH_DEFAULT", "off"):
            self.assertEqual(self.decide(QUESTION)["decision"], "off")
            self.assertEqual(self.decide(QUESTION, session="on", SWITCHBOARD_PHONE_PUSH="on")["decision"], "cued")
        with mock.patch.object(push, "REMOTE_CONTROL_DEFAULT", "off"):
            self.assertFalse(push.override_missing(self.root, {}))

    def test_the_same_report_twice_pushes_once(self) -> None:
        self.assertEqual(self.decide(DONE)["decision"], "cued")
        self.assertEqual(self.decide(DONE, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T23:00:00Z")["decision"], "repeat")

    def test_kill_switch_env_and_machine_file(self) -> None:
        self.assertEqual(self.decide(DONE, SWITCHBOARD_PHONE_PUSH="off")["decision"], "off")
        (self.local / "machines" / "TESTBOX.env").write_text("SWITCHBOARD_PHONE_PUSH=off\n", encoding="utf-8")
        self.assertEqual(self.decide(QUESTION)["decision"], "off")
        self.assertEqual(self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH="on")["decision"], "cued")   # the environment wins

    def test_non_events_are_not_logged(self) -> None:
        self.assertEqual(self.decide("what's the status of the rest"), {})
        self.assertEqual(self.decisions(), [])
        self.assertEqual(push.cue("2b", "cos-1", self.root), "")


class AppOnly(Base):
    """rt-8b37fec7be6f: Claude's own push is opt-in, so the phone app is the only path by default.
    Wrong impls these catch: CoS still told to call PushNotification (or audited for not calling it); a
    held alert typed into CoS as a flush line instead of pushed; a CoS restart for a presence override
    that no longer matters; the Claude leg not coming back when switched on."""

    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("SWITCHBOARD_PHONE_PUSH_CLAUDE", None)
        self.legs: list[tuple[str, int]] = []
        patcher = mock.patch.object(push, "app_leg", side_effect=lambda root, kind, held, lead=None: self.legs.append((kind, held)) or "added")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_cue_is_app_only_and_adds_nothing_to_cos(self) -> None:
        out = self.decide(QUESTION)
        self.assertEqual((out["decision"], out["channel"], out["cue"], out["app"]), ("cued", "app", "", "added"))
        self.assertEqual(self.legs, [("question", 0)])
        self.assertFalse(push.pending_path(self.root, "cos-1").exists())
        self.assertEqual(push.cue(DONE.replace("done:", "done: also"), "cos-1", self.root), "")

    def test_a_held_alert_flushes_straight_to_the_app(self) -> None:
        self.decide(DONE)
        self.assertEqual(self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:01:00Z")["decision"], "held")
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_NOW": "2026-11-16T22:02:05Z"}), \
             mock.patch.object(push, "send_flush_line") as send:
            out = push.flush(self.root)
        send.assert_not_called()
        self.assertEqual((out["status"], out["app"]), ("pushed", "added"))
        self.assertEqual(self.legs[-1], ("question", 0))

    def test_no_heal_for_a_missing_presence_override(self) -> None:
        with mock.patch.dict(os.environ, {push.PRESENCE_ENV: ""}):
            self.assertFalse(push.override_missing(self.root))
            self.assertNotIn("heal", self.decide(QUESTION))

    def test_the_claude_leg_comes_back_when_switched_on(self) -> None:
        out = self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_CLAUDE="on")
        self.assertEqual(out["channel"], "claude+app")
        self.assertIn("PushNotification", out["cue"])
        self.assertTrue(push.pending_path(self.root, "cos-1").exists())


class Flush(Base):
    """rt-000000000208: a held alert waited for another callback that never came (a ruling
    held, still unsent minutes later). Wrong impls these tests catch: a hold
    that never flushes on its own; a flush inside the window, overnight, or while the owner is at
    the laptop; two flush lines for one window; a failed send that never retries; a flush line
    the hook mistakes for a push event; a ruling ask stuck behind a done push; a timer per hold."""

    QUESTION_AT = "2026-11-16T22:01:00Z"   # one minute after the 2:00 PM PT done push: held

    def flush(self, at: str, sent: bool = True, **env: str) -> tuple[dict, mock.MagicMock]:
        reply = {"ok": True, "ref": "workspace:1"} if sent else {"ok": False, "reason": "no CoS tab"}
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_NOW": at, **env}), \
             mock.patch.object(push, "send_flush_line", return_value=reply) as send:
            return push.flush(self.root), send

    def hold_one(self) -> dict:
        self.decide(DONE)
        held = self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_NOW=self.QUESTION_AT)
        self.assertEqual(held["decision"], "held")
        return held

    def test_the_window_end_flushes_without_another_callback(self) -> None:
        held = self.hold_one()
        # An ask after a done push waits 2 minutes, not 10 (review: it waited the full window).
        self.assertEqual(held["flush_due"], "2026-11-16T22:02:00Z")
        early, send = self.flush("2026-11-16T22:01:30Z")
        self.assertEqual(early["status"], "in-window")
        send.assert_not_called()
        out, send = self.flush("2026-11-16T22:02:05Z")
        self.assertEqual(out["status"], "sent")
        text = send.call_args.args[1]
        self.assertTrue(text.startswith("[PHONE PUSH FLUSH] 1 phone alert held"), text)
        self.assertIn("Example Power asks (2:01 PM PT)", text)
        self.assertNotIn("rt-", text)
        # One flush line per window, even with the tick and the timer both running.
        again, send = self.flush("2026-11-16T22:04:00Z")
        self.assertEqual(again["status"], "already-sent")
        send.assert_not_called()
        # The line reaches CoS: the hook flushes the hold into one cue.
        self.assertIsNone(push.classify(text, self.root))
        cued = self.decide(text, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:02:20Z")
        self.assertEqual((cued["decision"], cued["lead"]), ("cued", "question"))
        self.assertTrue(cued["message"].startswith("Example Power asks:"), cued["message"])
        self.assertEqual(self.flush("2026-11-16T22:30:00Z")[0]["status"], "nothing-held")
        self.assertIn("flush-sent", [d["decision"] for d in self.decisions()])

    def test_no_flush_when_the_owner_is_back_overnight_or_off(self) -> None:
        self.hold_one()
        out, send = self.flush("2026-11-16T22:11:00Z", SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS="20")
        self.assertEqual(out["status"], "present")
        send.assert_not_called()
        self.assertEqual(self.flush("2026-11-16T22:12:00Z")[0]["status"], "nothing-held")   # cleared: CoS is in view
        shutil.rmtree(self.tmp / "state")
        self.hold_one()
        self.assertEqual(self.flush("2026-11-16T22:11:00Z", SWITCHBOARD_PHONE_PUSH="off")[0]["status"], "off")
        out, send = self.flush("2026-11-17T06:30:00Z")   # 10:30 PM PT
        self.assertEqual(out["status"], "quiet")
        send.assert_not_called()
        self.assertIn("held_quiet_hours", (self.tmp / "state" / "missed.jsonl").read_text(encoding="utf-8"))

    def test_unknown_presence_sends_nothing(self) -> None:
        self.hold_one()
        os.environ.pop("SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS", None)
        with mock.patch.object(push, "_windows_presence", side_effect=OSError("no user32")), \
             mock.patch.object(push, "_mac_idle", return_value=None):
            out, send = self.flush("2026-11-16T22:11:00Z")
        self.assertEqual(out["status"], "presence-unknown")
        send.assert_not_called()

    def test_a_failed_send_retries_on_the_next_tick(self) -> None:
        self.hold_one()
        self.assertEqual(self.flush("2026-11-16T22:11:00Z", sent=False)[0]["status"], "send-failed")
        out, send = self.flush("2026-11-16T22:21:00Z")
        self.assertEqual(out["status"], "sent")
        send.assert_called_once()

    def test_a_ruling_ask_skips_the_window_after_a_done_push(self) -> None:
        """A ruling 2.5 minutes after a done push pushes at once (q1 default (a))."""
        self.ledger(status="done")
        self.decide(DONE, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T23:13:35Z")
        ruling = self.decide(f"[🔋 Example Power · {TASK}] done: Wi-Fi wake will not work. Follow-up: the owner picks a charger.",
                             SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T23:16:08Z")
        self.assertEqual((ruling["decision"], ruling.get("skipped_window")), ("cued", True))
        self.assertTrue(ruling["message"].startswith("Example Power needs your ruling:"), ruling["message"])
        # That push was an ask, so the next ask and any finished report hold for the window.
        self.assertEqual(self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T23:19:00Z")["decision"], "held")
        self.assertEqual(self.decide(DONE.replace("landed", "shipped"), SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T23:20:00Z")["decision"],
                         "held")

    def test_a_finished_report_never_skips_the_window(self) -> None:
        self.decide(DONE)
        later = self.decide(DONE.replace("landed", "shipped"), SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:05:00Z")
        self.assertEqual(later["decision"], "held")

    def test_holds_in_one_window_start_one_timer(self) -> None:
        os.environ.pop("SWITCHBOARD_PHONE_PUSH_NO_TIMER", None)
        os.environ.pop("SWITCHBOARD_TEST_SANDBOX", None)
        self.decide(DONE)
        with mock.patch.object(push.subprocess, "Popen") as popen:
            popen.return_value.pid = 4242
            first = self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_NOW=self.QUESTION_AT)
            second = self.decide(DONE.replace("landed", "shipped"), SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:01:30Z")
        self.assertEqual((first["timer"], second["timer"]), ("started", "running"))
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0][-3:], ["flush", "--at", "2026-11-16T22:02:00Z"])
        self.assertEqual(popen.call_args.kwargs.get("creationflags", 0x08000200) if os.name == "nt" else 0x08000200, 0x08000200)
        marker = json.loads((self.tmp / "state" / "flush-timer.json").read_text(encoding="utf-8"))
        self.assertEqual((marker["pid"], marker["due"]), (4242, "2026-11-16T22:02:00Z"))

    def test_the_timer_sleeps_to_the_window_end(self) -> None:
        self.hold_one()
        with mock.patch("time.sleep") as sleep, \
             mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_NOW": "2026-11-16T22:01:00Z"}), \
             mock.patch.object(push, "send_flush_line", return_value={"ok": True}):
            out = push.flush(self.root, push.parse_iso("2026-11-16T22:10:00Z"))
        self.assertAlmostEqual(sleep.call_args.args[0], 9 * 60 + push.FLUSH_GRACE_SECONDS, delta=1)
        self.assertEqual(out["status"], "in-window")   # the frozen test clock never moved
        self.assertEqual(push.flush(self.root, push.parse_iso("2026-11-17T22:10:00Z"))["status"], "bad-time")

    def test_a_done_report_held_flushes_at_ten_minutes_in_the_next_window_too(self) -> None:
        self.decide(DONE)
        later = self.decide(DONE.replace("landed", "shipped"), SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:01:00Z")
        self.assertEqual(later["flush_due"], "2026-11-16T22:10:00Z")
        self.assertEqual(self.flush("2026-11-16T22:05:00Z")[0]["status"], "in-window")
        first, _ = self.flush("2026-11-16T22:10:05Z")
        self.assertEqual(first["status"], "sent")
        self.assertEqual(self.decide("[PHONE PUSH FLUSH] x", SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:10:10Z")["decision"], "cued")
        # A second window: hold again, and the next flush goes out once that window ends.
        again = self.decide(DONE.replace("landed", "merged"), SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:12:00Z")
        self.assertEqual((again["decision"], again["flush_due"]), ("held", "2026-11-16T22:20:10Z"))
        self.assertEqual(self.flush("2026-11-16T22:15:00Z")[0]["status"], "in-window")
        second, send = self.flush("2026-11-16T22:20:15Z")
        self.assertEqual(second["status"], "sent")
        send.assert_called_once()

    def test_an_unsent_done_push_restores_its_kind(self) -> None:
        """The restored last_push_kind decides the ask skip: an unsent done push frees the window,
        and an earlier ask-led push it restores keeps asks held."""
        self.decide(QUESTION)   # an ask-led push at 22:00
        done = self.decide(DONE, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:10:30Z")
        self.assertEqual(done["decision"], "cued")
        path = transcript(self.tmp / "t.jsonl", use(done["message"], at="2026-11-16T22:10:40Z"),
                          result("Not sent.", {"pushSent": False, "disabledReason": "no_transport"},
                                 at="2026-11-16T22:10:41Z"))
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_NOW": "2026-11-16T22:10:50Z"}):
            push.audit("cos-1", path, root=self.root)
        state = json.loads((self.tmp / "state" / "state.json").read_text(encoding="utf-8"))
        self.assertEqual((state["last_push_at"], state["last_push_kind"]), ("2026-11-16T22:00:00Z", "question"))

    def test_send_flush_line_needs_a_claude_cos(self) -> None:
        def fake(replies):
            calls = iter(replies)
            return lambda *a, **k: subprocess.CompletedProcess(a[0], *next(calls))
        with mock.patch.object(push.subprocess, "run", side_effect=fake([(0, '{"ref": "workspace:9", "agent": "amp"}', "")])):
            out = push.send_flush_line(self.root, "[PHONE PUSH FLUSH] x")
        self.assertFalse(out["ok"])
        self.assertIn("only Claude Code", out["reason"])
        with mock.patch.object(push.subprocess, "run", side_effect=fake([(0, '{"ref": "", "agent": ""}', "")])):
            self.assertEqual(push.send_flush_line(self.root, "x"), {"ok": False, "reason": "no CoS tab"})
        with mock.patch.object(push.subprocess, "run", side_effect=fake([
                (0, '{"ref": "workspace:9", "agent": "claude"}', ""), (1, '{"ok": false, "reason": "draft in composer"}', "")])):
            out = push.send_flush_line(self.root, "x")
        self.assertEqual((out["ok"], out["reason"]), (False, "draft in composer"))
        with mock.patch.object(push.subprocess, "run", side_effect=fake([
                (0, '{"ref": "workspace:9", "agent": "claude"}', ""), (0, '{"ok": true}', "")])) as run:
            out = push.send_flush_line(self.root, "[PHONE PUSH FLUSH] x")
        self.assertEqual(out, {"ok": True, "ref": "workspace:9"})
        self.assertEqual(run.call_args.args[0][2:], ["message", "--ref", "workspace:9", "--from", "switchboard phone push",
                                                     "--text", "[PHONE PUSH FLUSH] x"])

    def test_an_alert_unsent_twice_stays_in_the_missed_log(self) -> None:
        state = self.tmp / "state" / "state.json"
        item = {"cued_at": "2026-11-16T22:00:00Z", "prev_push_at": None,
                "covered": [{"key": "k", "kind": "question", "name": "Example Power", "text": "x"}]}
        push._unsent(self.root, item)
        once = json.loads(state.read_text(encoding="utf-8"))["held"]
        self.assertEqual(once[0]["retries"], 1)
        state.write_text(json.dumps({"held": []}), encoding="utf-8")   # the flush cue took them
        push._unsent(self.root, {**item, "covered": once})
        self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["held"], [])


def transcript(path: Path, *records: dict) -> str:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return str(path)


def use(message: str, at: str = "2026-11-16T22:00:10Z", use_id: str = "toolu_1") -> dict:
    return {"type": "assistant", "timestamp": at, "message": {"content": [
        {"type": "tool_use", "id": use_id, "name": "PushNotification", "input": {"message": message}}]}}


def result(text: str, data: dict | None = None, at: str = "2026-11-16T22:00:11Z", use_id: str = "toolu_1") -> dict:
    record = {"type": "user", "timestamp": at, "message": {"content": [
        {"type": "tool_result", "tool_use_id": use_id, "content": text}]}}
    if data is not None:
        record["toolUseResult"] = data
    return record


class Audit(Base):
    def missed(self) -> list[dict]:
        path = self.tmp / "state" / "missed.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_no_pending_cue_is_a_no_op(self) -> None:
        self.assertEqual(push.audit("cos-1", str(self.tmp / "none.jsonl"), root=self.root), {"pending": 0})

    def test_sent_settles_with_no_missed_line(self) -> None:
        message = self.decide(DONE)["message"]
        path = transcript(self.tmp / "t.jsonl", use(message),
                          result("Terminal notification sent. Mobile push requested.", {"pushSent": True}))
        out = push.audit("cos-1", path, root=self.root)
        self.assertEqual(out["settled"][0]["outcome"], "sent")
        self.assertNotIn("repeat", out)
        self.assertEqual(self.missed(), [])
        self.assertFalse((self.tmp / "state" / "pending" / "cos-1.json").exists())

    def test_user_present_and_config_off_are_logged(self) -> None:
        for text, data, reason in (
                ("Not sent — this terminal is active, so your output here already reaches the user.",
                 {"pushSent": False, "disabledReason": "user_present"}, "user_present"),
                ("Push not sent — mobile push is disabled in /config.", None, "config_off")):
            with self.subTest(reason=reason):
                shutil.rmtree(self.tmp / "state", ignore_errors=True)
                message = self.decide(DONE)["message"]
                path = transcript(self.tmp / "t.jsonl", use(message), result(text, data))
                push.audit("cos-1", path, root=self.root)
                self.assertEqual([m["reason"] for m in self.missed()], [reason])
                self.assertIn(f"{reason} 1", push.digest_line(self.root, push.parse_iso("2026-11-16T00:00:00Z")))

    def test_a_push_that_never_went_out_frees_the_window(self) -> None:
        """Code review: a user_present push still held the next 10 minutes."""
        message = self.decide(DONE)["message"]
        path = transcript(self.tmp / "t.jsonl", use(message),
                          result("Not sent.", {"pushSent": False, "disabledReason": "user_present"}))
        push.audit("cos-1", path, root=self.root)
        nxt = self.decide(QUESTION, SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:02:00Z")
        self.assertEqual(nxt["decision"], "cued")
        self.assertIn("plus 1 more", nxt["message"])   # the unsent report rides along
        self.assertTrue(nxt["message"].startswith("Example Power asks:"), nxt["message"])

    def test_an_ignored_cue_blocks_once_then_logs(self) -> None:
        message = self.decide(DONE)["message"]
        path = transcript(self.tmp / "t.jsonl", {"type": "assistant", "timestamp": "2026-11-16T22:00:10Z",
                                                 "message": {"content": [{"type": "text", "text": "Presented it."}]}})
        first = push.audit("cos-1", path, root=self.root)
        self.assertIn(message, first["repeat"])
        self.assertEqual(self.missed(), [])
        # The block's own continuation (stop_hook_active) never blocks again.
        second = push.audit("cos-1", path, stop_hook_active=True, root=self.root)
        self.assertNotIn("repeat", second)
        self.assertEqual([m["reason"] for m in self.missed()], ["ignored"])
        self.assertEqual(push.audit("cos-1", path, root=self.root), {"pending": 0})

    def test_block_then_push_settles_sent(self) -> None:
        message = self.decide(DONE)["message"]
        empty = transcript(self.tmp / "t.jsonl", {"type": "assistant", "timestamp": "2026-11-16T22:00:10Z",
                                                  "message": {"content": [{"type": "text", "text": "ok"}]}})
        self.assertIn("repeat", push.audit("cos-1", empty, root=self.root))
        pushed = transcript(self.tmp / "t.jsonl", use(message, at="2026-11-16T22:00:30Z"),
                            result("Mobile push requested.", at="2026-11-16T22:00:31Z"))
        out = push.audit("cos-1", pushed, stop_hook_active=True, root=self.root)
        self.assertEqual(out["settled"][0]["outcome"], "sent")
        self.assertEqual(self.missed(), [])

    def test_the_digest_names_a_miss_once(self) -> None:
        message = self.decide(DONE)["message"]
        path = transcript(self.tmp / "t.jsonl", use(message), result("Not sent — this terminal is active."))
        push.audit("cos-1", path, root=self.root)
        line = push.unseen_digest_line(self.root)
        self.assertTrue(line.startswith("Phone push: 1 missed since 2:00 PM PT (user_present 1)"), line)
        self.assertEqual(push.unseen_digest_line(self.root), "")

    def test_a_call_from_before_the_cue_does_not_count(self) -> None:
        self.decide(DONE)
        old = transcript(self.tmp / "t.jsonl", use("older push", at="2026-11-16T21:00:00Z"),
                         result("Mobile push requested.", at="2026-11-16T21:00:01Z"))
        self.assertIn("repeat", push.audit("cos-1", old, root=self.root))


class Override(Base):
    """A CoS without CLAUDE_CODE_DISABLE_NOTIFICATION_PRESENCE_CHECK=1 is loud and heals.

    wmux's restore typed a bare `claude --resume`, five pushes came back "this
    terminal is active", and nothing told the owner. Wrong impls caught: a cue with no owner
    line, a heal that loops, a miss the Stop check keeps quiet, a line lost on a continuation."""

    def setUp(self) -> None:
        super().setUp()
        os.environ.pop(push.PRESENCE_ENV, None)

    def missed(self) -> list[dict]:
        path = self.tmp / "state" / "missed.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_missing_override_is_detected_from_this_process(self) -> None:
        self.assertTrue(push.override_missing(self.root))
        self.assertFalse(push.override_missing(self.root, {push.PRESENCE_ENV: "1"}))
        self.assertTrue(push.override_missing(self.root, {push.PRESENCE_ENV: "0"}))
        with mock.patch.dict(os.environ, {"SWITCHBOARD_COS_REMOTE_CONTROL": "off"}):
            self.assertFalse(push.override_missing(self.root))   # launches leave it out on purpose then

    def test_every_cue_carries_the_owner_line_while_missing(self) -> None:
        first = self.decide(DONE)
        self.assertEqual(first["decision"], "cued")
        self.assertTrue(first["override_missing"])
        self.assertIn("Phone push is off", first["cue"])
        self.assertIn(push.RESTART_COMMAND, first["cue"])
        self.assertIn("Start your reply to the owner with this line", first["cue"])
        self.assertTrue(first["cue"].startswith("switchboard phone push"))   # the push call itself still leads
        later = self.decide(QUESTION.replace("q1", "q2"), SWITCHBOARD_PHONE_PUSH_NOW="2026-11-16T22:20:00Z")
        self.assertIn("Phone push is off", later["cue"])   # repeated, never silent
        pending = json.loads((self.tmp / "state" / "pending" / "cos-1.json").read_text(encoding="utf-8"))
        self.assertTrue(all(p["warned"] for p in pending))

    def test_no_owner_line_with_the_override(self) -> None:
        cued = self.decide(DONE, **{push.PRESENCE_ENV: "1"})
        self.assertNotIn("Phone push is off", cued["cue"])
        self.assertNotIn("override_missing", cued)

    def test_a_warned_miss_does_not_block_again(self) -> None:
        message = self.decide(DONE)["message"]
        path = transcript(self.tmp / "t.jsonl", use(message), result("Not sent — this terminal is active."))
        out = push.audit("cos-1", path, root=self.root)
        self.assertNotIn("repeat", out)
        self.assertEqual([m["reason"] for m in self.missed()], ["user_present"])

    def test_a_miss_with_the_override_set_names_the_update_risk(self) -> None:
        os.environ[push.PRESENCE_ENV] = "1"
        message = self.decide(DONE)["message"]
        path = transcript(self.tmp / "t.jsonl", use(message), result("Not sent — this terminal is active."))
        out = push.audit("cos-1", path, root=self.root)
        self.assertIn("Print this line to the owner", out["repeat"])
        self.assertIn("update may have dropped", out["repeat"])

    def test_no_transport_and_config_off_name_their_fix(self) -> None:
        os.environ[push.PRESENCE_ENV] = "1"
        for text, fix in (("Not sent — remote control inactive.", "type /rc"),
                          ("Push not sent — mobile push is disabled in /config.", "/config")):
            with self.subTest(fix=fix):
                shutil.rmtree(self.tmp / "state", ignore_errors=True)
                message = self.decide(DONE)["message"]
                out = push.audit("cos-1", transcript(self.tmp / "t.jsonl", use(message), result(text)), root=self.root)
                self.assertIn(fix, out["repeat"])

    def test_a_continuation_miss_rides_on_the_next_callback(self) -> None:
        os.environ[push.PRESENCE_ENV] = "1"
        message = self.decide(DONE)["message"]
        path = transcript(self.tmp / "t.jsonl", use(message), result("Not sent — this terminal is active."))
        out = push.audit("cos-1", path, stop_hook_active=True, root=self.root)
        self.assertNotIn("repeat", out)
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS": "0"}):   # owner back: no cue of its own
            text = push.cue(f"[📊 Switchboard Maintenance · {TASK}] halfway through.", "cos-1", self.root)
        self.assertIn("a push missed earlier", text)
        self.assertIn("update may have dropped", text)
        self.assertEqual(push.cue(f"[📊 Switchboard Maintenance · {TASK}] still going.", "cos-1", self.root), "")  # once

    def test_an_owed_line_reaches_the_owner_on_their_own_prompt(self) -> None:
        push.owe_line(self.root, "⚠️ Phone push missed: test line.")
        self.assertIn("test line", push.owed_text(self.root))
        self.assertEqual(push.owed_text(self.root), "")   # shown once

    def test_heal_starts_once_per_half_hour_and_caps(self) -> None:
        started: list[list[str]] = []

        class FakeProc:
            pid = 4242

        def fake_popen(cmd, **kwargs):
            started.append(cmd)
            return FakeProc()

        (self.root / "system" / "scripts").mkdir(parents=True)
        (self.root / "system" / "scripts" / "restart-cos.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        os.environ.pop("SWITCHBOARD_PHONE_PUSH_NO_TIMER", None)
        with mock.patch.object(push.subprocess, "Popen", fake_popen), \
                mock.patch.dict(os.environ, {"SWITCHBOARD_BASH": "bash", "SWITCHBOARD_TEST_SANDBOX": "0"}):
            at = push.parse_iso
            self.assertEqual(push.heal(self.root, "cos-1", at("2026-11-16T22:00:00Z")), "started")
            self.assertEqual(push.heal(self.root, "cos-1", at("2026-11-16T22:10:00Z")), "pending")
            self.assertEqual(push.heal(self.root, "cos-1", at("2026-11-16T22:31:00Z")), "started")
            self.assertEqual(push.heal(self.root, "cos-1", at("2026-11-16T23:02:00Z")), "started")
            self.assertEqual(push.heal(self.root, "cos-1", at("2026-11-16T23:40:00Z")), "capped")
            self.assertEqual(push.heal(self.root, "cos-2", at("2026-11-16T23:40:00Z")), "started")   # a new session
            self.assertEqual(push.heal(self.root, "cos-4", at("2026-11-16T23:41:00Z")), "started")
            self.assertEqual(push.heal(self.root, "cos-5", at("2026-11-16T23:42:00Z")), "started")   # six today
            self.assertEqual(push.heal(self.root, "cos-6", at("2026-11-16T23:43:00Z")), "capped")   # forked ids cannot loop
            with mock.patch.dict(os.environ, {"SWITCHBOARD_COS_RESTART": "off"}):
                self.assertEqual(push.heal(self.root, "cos-3", at("2026-11-16T23:40:00Z")), "off")
        self.assertEqual(len(started), 6)
        self.assertEqual(started[0][1:], [str(self.root / "system" / "scripts" / "restart-cos.sh"), "--when-idle",
                                          str(push.HEAL_IDLE_WAIT), "--reason", "phone-push heal",
                                          "--expect-session", "cos-1"])

    def test_session_start_heals_only_a_missing_override(self) -> None:
        out = push.session_start("cos-1", self.root)
        self.assertEqual(out, {"override_missing": True, "heal": "skipped"})   # NO_TIMER in tests
        self.assertEqual(self.decisions()[-1]["decision"], "override-missing")
        with mock.patch.dict(os.environ, {push.PRESENCE_ENV: "1"}):
            self.assertEqual(push.session_start("cos-1", self.root), {"override_missing": False})
        with mock.patch.dict(os.environ, {"SWITCHBOARD_PHONE_PUSH": "off"}):
            self.assertEqual(push.session_start("cos-1", self.root), {"override_missing": False})


class Hook(Base):
    """surface-context.py on a CoS prompt adds the cue; other surfaces and the owner's typing never do."""

    def hook(self, prompt: str, surface: str = "cos") -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CMUX_", "WMUX", "CLAUDE_ENV_FILE"))}
        env.update({"SWITCHBOARD_PHONE_PUSH": "on", "SWITCHBOARD_COS_REMOTE_CONTROL": "on"})   # a shared copy ships them off
        env.update({"SWITCHBOARD_TEST_SANDBOX": "1", "SWITCHBOARD_ROOT": str(ROOT), "SWITCHBOARD_SURFACE": surface,
                    "SURFACE_CONTEXT_STATE_DIR": str(self.tmp / "sc"), "COS_AUTOBIND_STATE_DIR": str(self.tmp / "ab"),
                    "COS_SURFACE_FILE": str(self.tmp / "cos-surface.json"), "SWITCHBOARD_COS_OUTBOX_DIR": str(self.tmp / "outbox"),
                    "SWITCHBOARD_PLUGIN_CONFIG": str(self.tmp / "config.json"), "CMUX_BIN": str(self.tmp / "no-such-cmux")})
        env.pop("SWITCHBOARD_WORKER_ID", None)
        r = subprocess.run([sys.executable, str(SURFACE), "user-prompt-submit"], capture_output=True, text=True,
                           encoding="utf-8", env=env, timeout=60,
                           input=json.dumps({"session_id": "hook-1", "prompt": prompt}))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    def test_cos_callback_gets_the_cue_first(self) -> None:
        text = self.hook(DONE)
        self.assertTrue(text.startswith("switchboard phone push"), text[:200])
        self.assertIn("switchboard CoS", text)   # the card still follows

    def test_owner_typing_and_launchpad_get_no_cue(self) -> None:
        self.assertNotIn("switchboard phone push", self.hook("what's left to do?"))
        self.assertNotIn("switchboard phone push", self.hook(DONE, surface="launchpad"))
        self.assertEqual(self.decisions(), [])

    def test_cos_session_start_without_the_override_logs_a_heal(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CMUX_", "WMUX", "CLAUDE_ENV_FILE"))}
        env.pop(push.PRESENCE_ENV, None)
        env.pop("SWITCHBOARD_WORKER_ID", None)
        env.update({"SWITCHBOARD_PHONE_PUSH": "on", "SWITCHBOARD_COS_REMOTE_CONTROL": "on"})
        env.update({"SWITCHBOARD_TEST_SANDBOX": "1", "SWITCHBOARD_ROOT": str(ROOT), "SWITCHBOARD_SURFACE": "cos",
                    "SURFACE_CONTEXT_STATE_DIR": str(self.tmp / "sc"), "COS_AUTOBIND_STATE_DIR": str(self.tmp / "ab"),
                    "COS_SURFACE_FILE": str(self.tmp / "cos-surface.json"), "SWITCHBOARD_COS_OUTBOX_DIR": str(self.tmp / "outbox"),
                    "SWITCHBOARD_PLUGIN_CONFIG": str(self.tmp / "config.json"), "CMUX_BIN": str(self.tmp / "no-such-cmux")})
        r = subprocess.run([sys.executable, str(SURFACE), "session-start"], capture_output=True, text=True,
                           encoding="utf-8", env=env, timeout=60,
                           input=json.dumps({"session_id": "hook-1", "source": "resume"}))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("switchboard CoS", r.stdout)   # the card still arrives
        self.assertEqual([(d["decision"], d["heal"]) for d in self.decisions()], [("override-missing", "skipped")])

    def test_plugin_kill_switch(self) -> None:
        (self.tmp / "config.json").write_text(json.dumps({"phone-push.disabled": True}), encoding="utf-8")
        self.assertNotIn("switchboard phone push", self.hook(DONE))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""ask_cos.py: a worker's mid-task question reaches CoS as one [WORKER QUESTION] line,
is recorded on the ledger row, never blocks the worker, and is answered by a steer.
The owner never has to look at a worker tab. Wrong impls:
wait for the answer; send a multi-line message (the wmux transport submits early);
drop the question when CoS is busy; ask without naming the default or the steer."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
LEDGER = Path(_TMP.name) / "running-tasks.json"
# setdefault: never clobber the env another suite set before it imported ask_cos (setUp repoints the ledger).
os.environ.setdefault("RUNNING_TASKS_FILE", str(LEDGER))
os.environ.setdefault("OWNER_TABS_ROOT", _TMP.name)

import ask_cos  # noqa: E402


def write_row(**extra) -> None:
    LEDGER.write_text(json.dumps({"version": 2, "tasks": [
        {"id": "rt-q1", "status": "active", "workstream": "switchboard-maintenance", "origin": "cos", **extra}]}), encoding="utf-8")


def row() -> dict:
    return json.loads(LEDGER.read_text(encoding="utf-8"))["tasks"][0]


def ask(*argv: str) -> dict:
    out = io.StringIO()
    with redirect_stdout(out):
        code = ask_cos.main(list(argv))
    assert code == 0
    return json.loads(out.getvalue().strip().splitlines()[-1])


class AskCosTests(unittest.TestCase):
    def setUp(self) -> None:
        # Hermetic when run in one process with other suites that import ask_cos first: ask_cos.ledger() reloads
        # the ledger module on every call and reads RUNNING_TASKS_FILE then, so point it at this file's temp row;
        # keep the question's to-do capture (a detached process) off the real list.
        patcher = patch.dict(os.environ, {"RUNNING_TASKS_FILE": str(LEDGER), "OWNER_ACTION_CAPTURE_DISABLED": "1",
                                          "SWITCHBOARD_TEST_SANDBOX": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        dry = patch.dict(os.environ)   # another suite sets ASK_COS_DRY_RUN=1 at import; these tests patch send_once instead
        dry.start()
        self.addCleanup(dry.stop)
        os.environ.pop("ASK_COS_DRY_RUN", None)
        write_row()

    def test_question_is_recorded_and_sent_as_one_line_with_default_and_steer(self) -> None:
        sent: list[str] = []
        with patch.object(ask_cos, "send_once", lambda line: sent.append(line) or {"ok": True, "ref": "workspace:1"}):
            result = ask("--task-id", "rt-q1", "--option", "Keep the name", "--option", "Rename it",
                         "--default", "a", "Rename the\nworkstream?")
        self.assertTrue(result["asked"] and result["delivered"])
        self.assertEqual(len(sent), 1)
        line = sent[0]
        self.assertTrue(line.startswith("[WORKER QUESTION] "))
        self.assertNotIn("\n", line)
        self.assertIn("(a) Keep the name; (b) Rename it", line)
        self.assertIn("Default: (a) Keep the name; the worker is continuing on it.", line)
        self.assertIn("router-dispatch.sh --origin cos --steer rt-q1", line)
        q = row()["worker_questions"][0]
        self.assertEqual((q["id"], q["delivered"], q["answered"], q["cos_ref"]), ("q1", True, False, "workspace:1"))

    def test_a_busy_cos_queues_a_background_retry_and_the_worker_is_not_held(self) -> None:
        spawned: list[tuple[str, str]] = []
        with patch.object(ask_cos, "send_once", lambda line: {"ok": False, "reason": "the recipient's composer holds a draft"}), \
                patch.object(ask_cos, "spawn_retry", lambda tid, qid: spawned.append((tid, qid))):
            result = ask("--task-id", "rt-q1", "Which option?")
        self.assertEqual((result["asked"], result["delivered"]), (True, False))
        self.assertEqual(spawned, [("rt-q1", "q1")])
        self.assertIn("draft", row()["worker_questions"][0]["last_refusal"])

    def test_retry_delivers_once_cos_frees_up_and_stops_after_a_report(self) -> None:
        with patch.object(ask_cos, "send_once", lambda line: {"ok": False, "reason": "busy"}), \
                patch.object(ask_cos, "spawn_retry", lambda tid, qid: None):
            ask("--task-id", "rt-q1", "Which option?")
        replies = iter([{"ok": False, "reason": "busy"}, {"ok": True, "ref": "workspace:1"}])
        with patch.object(ask_cos, "send_once", lambda line: next(replies)), patch.object(ask_cos.time, "sleep", lambda s: None), \
                redirect_stdout(io.StringIO()):
            ask_cos.main(["retry", "--task-id", "rt-q1", "--qid", "q1"])
        self.assertTrue(row()["worker_questions"][0]["delivered"])

    def test_answered_marks_the_newest_open_question(self) -> None:
        with patch.object(ask_cos, "send_once", lambda line: {"ok": True, "ref": "workspace:1"}):
            ask("--task-id", "rt-q1", "First?")
            ask("--task-id", "rt-q1", "Second?")
        with redirect_stdout(io.StringIO()):
            ask_cos.main(["answered", "--task-id", "rt-q1", "--answer", "go with b"])
        qs = row()["worker_questions"]
        self.assertEqual([q["answered"] for q in qs], [False, True])
        self.assertEqual(qs[1]["answer"], "go with b")

    def test_unknown_task_is_reported_not_raised(self) -> None:
        self.assertEqual(ask("--task-id", "rt-nope", "Anything?")["asked"], False)


INSPECTOR_Q = ("Personal website: the design skill's page inspector starts its own throwaway headless Chrome profile, "
               "which AGENTS.md rules out. It would only open local preview pages, never a sign-in. Allow it for this "
               "task, or stay on the sanctioned headless browser?")
INSPECTOR_OPTIONS = ["Keep to the headless MCP browser for screenshots and checks (no new browser profile)",
                     "Allow the taste-skill page inspector to start its own throwaway headless Chrome on local pages"]
ALLOW_Q = ("The example topic needs your signed-in Brave for a list filter on its site. Brave is showing its remote "
           "debugging Allow dialog: please click Allow once.")
ALLOW_OPTIONS = ["Click Allow in Brave's remote debugging dialog now", "Skip browser steps this pass"]


class BrowserRuleTests(unittest.TestCase):
    """Browser questions stop reaching the owner. Wrong impls: send a browser-tool choice to CoS; auto-answer with the throwaway option; refuse an
    Allow ask from a worker that never had the extension or already logged why it could not use it; touch a
    question about sign-ins, passwords, or the owner's own action."""

    def setUp(self) -> None:
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        patcher = patch.dict(os.environ, {"RUNNING_TASKS_FILE": str(LEDGER), "OWNER_ACTION_CAPTURE_DISABLED": "1",
                                          "SWITCHBOARD_TEST_SANDBOX": "1", "SWITCHBOARD_OWNER_BROWSER_STATE": self.state.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("ASK_COS_DRY_RUN", None)
        os.environ.pop("SWITCHBOARD_CHROME_NEED", None)
        write_row()
        self.sent: list[str] = []
        sender = patch.object(ask_cos, "send_once", lambda line: self.sent.append(line) or {"ok": True, "ref": "w:1"})
        sender.start()
        self.addCleanup(sender.stop)

    def log_fallback(self, task: str) -> None:
        (Path(self.state.name) / "owner-browser.jsonl").write_text(
            json.dumps({"at": "2026-12-06T10:00:00Z", "profile": "owner", "decision": "fallback",
                        "why": "the extension is not connected", "task": task}) + "\n", encoding="utf-8")

    def test_a_browser_tool_choice_is_answered_with_the_sanctioned_option_and_never_sent(self) -> None:
        result = ask("--task-id", "rt-q1", "--option", INSPECTOR_OPTIONS[0], "--option", INSPECTOR_OPTIONS[1],
                     "--default", "b", INSPECTOR_Q)
        self.assertEqual((result["asked"], result["auto_answered"]), (False, True))
        self.assertTrue(result["answer"].startswith("(a) Keep to the headless MCP browser"))
        self.assertEqual(self.sent, [])
        q = row()["worker_questions"][0]
        self.assertEqual((q["answered"], q["delivered"], q["auto_answer"]), (True, False, "browser rule"))

    def test_an_allow_ask_from_a_worker_with_the_extension_is_refused_until_it_logs_a_fallback(self) -> None:
        os.environ["SWITCHBOARD_CHROME_NEED"] = "workstream config: the owner's example site sign-in"
        refused = ask("--task-id", "rt-q1", "--option", ALLOW_OPTIONS[0], "--option", ALLOW_OPTIONS[1], ALLOW_Q)
        self.assertEqual((refused["asked"], refused["refused"]), (False, True))
        self.assertIn("mcp__claude-in-chrome__", refused["reason"])
        self.assertEqual((self.sent, row().get("worker_questions")), ([], None))
        self.log_fallback("rt-other")  # another task's fallback never opens this one
        self.assertTrue(ask("--task-id", "rt-q1", "--option", ALLOW_OPTIONS[0], ALLOW_Q).get("refused"))
        self.log_fallback("rt-q1")
        sent = ask("--task-id", "rt-q1", "--option", ALLOW_OPTIONS[0], "--option", ALLOW_OPTIONS[1], ALLOW_Q)
        self.assertEqual((sent["asked"], sent["delivered"]), (True, True))
        self.assertEqual(len(self.sent), 1)

    def test_other_allow_wordings_are_caught_but_a_phone_allow_is_not(self) -> None:
        os.environ["SWITCHBOARD_CHROME_NEED"] = "x"
        for question in ("Brave is asking to allow the DevTools connection. Can you approve it?",
                         "A debugging permission prompt is up in Brave. Please accept it."):
            self.assertTrue(ask("--task-id", "rt-q1", "--option", "Done", "--option", "Skip", question).get("refused"),
                            question)
        phone = ask("--task-id", "rt-q1", "--option", "Done: I tapped Allow", "--option", "Skip",
                    "A sign-in Allow is on the phone's screen now (Brave). Please tap Allow.")
        self.assertTrue(phone["asked"])

    def test_an_allow_ask_from_a_worker_without_the_extension_still_reaches_cos(self) -> None:
        result = ask("--task-id", "rt-q1", "--option", ALLOW_OPTIONS[0], "--option", ALLOW_OPTIONS[1], ALLOW_Q)
        self.assertEqual((result["asked"], result["delivered"]), (True, True))

    def test_an_allow_ask_is_marked_and_tells_cos_a_yes_writes_the_grant(self) -> None:
        # rt-35e2b67933be: the owner's yes, sent back as the steer, is what unlocks one attach.
        ask("--task-id", "rt-q1", "--option", ALLOW_OPTIONS[0], "--option", ALLOW_OPTIONS[1], ALLOW_Q)
        self.assertIs(row()["worker_questions"][0].get("allow_ask"), True)
        self.assertIn("one-time Allow grant", self.sent[0])
        self.assertIn("send yes back as the steer", self.sent[0])
        ask("--task-id", "rt-q1", "--option", "Ship it", "--option", "Wait", "Ready to land the fix?")
        self.assertNotIn("allow_ask", row()["worker_questions"][1])
        self.assertNotIn("Allow grant", self.sent[1])

    def test_owner_steps_and_other_browser_mentions_still_reach_cos(self) -> None:
        questions = [
            ("Album check: confirming the count needs the signed-in photo site. Who checks it?",
             ["The owner reopens the photo site and checks the count", "Relaunch the worker signed in, in Brave"]),
            ("A sign-in Allow is on the phone's screen now (Brave). Please sign in there and tap Allow.",
             ["Done: I tapped Allow", "Skip the phone for now"]),
            ("Free RAM is 2.5 GB, and Brave uses 2.2 GB. Can the owner close most Brave tabs?",
             ["The owner closes most Brave tabs now", "Keep Brave as is, and the run stops cleanly"]),
            ("Which browser profile holds the example site sign-in?",
             ["The owner's Brave profile, where they type the password", "The agent profile"]),
            # the owner step is in the question only (code review, 2026-12-06)
            ("To read the card statement, which browser should this use?",
             ["The headless MCP browser", "The Brave profile"]),
            ("The example site needs a login. Which browser?",
             ["{{OWNER_FIRST}}'s Brave profile (he types the 2FA code)", "The agent profile"]),
            # no single sanctioned option: an owner or destructive choice, never a generic auto-answer
            ("Which browser should be restarted?", ["Restart Brave now", "Restart Chrome now"]),
            ("The headless profile looks stale. Delete the browser profile folder?",
             ["Delete the headless profile folder", "Keep the browser profile"]),
        ]
        for question, options in questions:
            argv = ["--task-id", "rt-q1"]
            for option in options:
                argv += ["--option", option]
            result = ask(*argv, question)
            self.assertTrue(result["asked"], question)
        self.assertEqual(len(self.sent), len(questions))


class SignInRuleTests(unittest.TestCase):
    """Sign-ins are the worker's on a Claude in Chrome machine. Wrong impls: send "you sign in, or the worker
    signs in?" to CoS; accept an ask that defaults to the owner signing in; swallow a real hard limit (2FA, no saved
    sign-in, a bank); apply the rule on a machine without the extension."""

    def setUp(self) -> None:
        patcher = patch.dict(os.environ, {"RUNNING_TASKS_FILE": str(LEDGER), "OWNER_ACTION_CAPTURE_DISABLED": "1",
                                          "SWITCHBOARD_TEST_SANDBOX": "1", "SWITCHBOARD_CLAUDE_IN_CHROME": "on"})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("ASK_COS_DRY_RUN", None)
        os.environ.pop("SWITCHBOARD_CHROME_NEED", None)
        write_row()
        self.sent: list[str] = []
        sender = patch.object(ask_cos, "send_once", lambda line: self.sent.append(line) or {"ok": True, "ref": "w:1"})
        sender.start()
        self.addCleanup(sender.stop)

    def test_who_signs_in_is_answered_with_the_worker_and_never_sent(self) -> None:
        result = ask("--task-id", "rt-q1", "--option", "{{OWNER_FIRST}} signs in to OpenRouter himself",
                     "--option", "The worker signs in with Brave's saved password", "--default", "a",
                     "OpenRouter needs a sign-in before the key page. Who signs in?")
        self.assertEqual((result["asked"], result["auto_answered"]), (False, True))
        self.assertTrue(result["answer"].startswith("(b) The worker signs in"))
        self.assertIn("never read, type, copy, or export a password", result["answer"])
        self.assertEqual(self.sent, [])
        self.assertEqual(row()["worker_questions"][0]["auto_answer"], "sign-in rule")

    def test_a_default_of_the_owner_signing_in_is_refused(self) -> None:
        result = ask("--task-id", "rt-q1", "--option", "You sign in to Tailscale and tell me when", "--option",
                     "Skip the DNS step", "--default", "a", "The Tailscale admin console needs a sign-in.")
        self.assertEqual((result["asked"], result["refused"]), (False, True))
        self.assertIn("sign-ins are the worker's", result["reason"])
        self.assertEqual((self.sent, row().get("worker_questions")), ([], None))

    def test_hard_limits_still_reach_cos(self) -> None:
        for question, options in (
            ("Tailscale wants a 2FA code after the saved sign-in. Who enters it?",
             ["{{OWNER_FIRST}} enters the 2FA code", "The worker waits"]),
            ("OpenRouter has no saved sign-in and no Google sign-in. Who signs in?",
             ["{{OWNER_FIRST}} signs in once and saves the password in Brave", "The worker signs in"]),
            ("Fly.io wants a card before the sign-up finishes. Who signs in and pays?",
             ["{{OWNER_FIRST}} signs in and adds the card", "The worker signs in"]),
            ("The bank statement needs a sign-in. Who signs in?", ["{{OWNER_FIRST}} signs in", "The worker signs in"]),
            # code review, 2026-12-09
            ("Tailscale asks to approve the login on your phone. Who signs in?", ["{{OWNER_FIRST}} signs in", "The worker signs in"]),
            ("The site wants a security question answer. Who signs in?", ["{{OWNER_FIRST}} signs in", "The worker signs in"]),
            ("The Apple developer portal needs a sign-in. Who signs in?", ["{{OWNER_FIRST}} signs in", "The worker signs in"]),
            ("AWS needs the root account sign-in. Who signs in?", ["{{OWNER_FIRST}} signs in", "The worker signs in"]),
            ("The Microsoft account page needs a sign-in. Who signs in?", ["{{OWNER_FIRST}} signs in", "The worker signs in"]),
        ):
            argv = ["--task-id", "rt-q1", "--default", "a"]
            for option in options:
                argv += ["--option", option]
            self.assertTrue(ask(*argv, question)["asked"], question)
        self.assertEqual(len(self.sent), 9)

    def test_other_questions_and_machines_without_the_extension_are_untouched(self) -> None:
        self.assertTrue(ask("--task-id", "rt-q1", "--option", "Ship it", "--option", "Wait", "--default", "a",
                            "Ready to land the fix?")["asked"])
        os.environ["SWITCHBOARD_CLAUDE_IN_CHROME"] = "off"
        self.assertTrue(ask("--task-id", "rt-q1", "--option", "{{OWNER_FIRST}} signs in", "--option", "The worker signs in",
                            "--default", "a", "Tailscale needs a sign-in. Who signs in?")["asked"])


class StoreAskTests(unittest.TestCase):
    """An ask to save a key or password is the one command. Wrong impls: send the Credential
    Manager dialog steps, two ways to save it, a cmdkey line with the value in it, or a request to paste the value
    in chat; refuse the one-line ask, or a question that only mentions a key."""

    def setUp(self) -> None:
        patcher = patch.dict(os.environ, {"RUNNING_TASKS_FILE": str(LEDGER), "OWNER_ACTION_CAPTURE_DISABLED": "1",
                                          "SWITCHBOARD_TEST_SANDBOX": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("ASK_COS_DRY_RUN", None)
        os.environ.pop("SWITCHBOARD_CHROME_NEED", None)
        write_row()
        self.sent: list[str] = []
        sender = patch.object(ask_cos, "send_once", lambda line: self.sent.append(line) or {"ok": True, "ref": "w:1"})
        sender.start()
        self.addCleanup(sender.stop)

    def test_the_one_line_ask_goes_through(self) -> None:
        for question in (
            "Save the example API key: cmdkey /generic:switchboard-example-api /user:example /pass "
            "Copy the value from the example site, Preferences, API key.",
            "Run in your own PowerShell: `cmdkey /generic:switchboard-nas-admin /user:admin1 /pass`",
        ):
            result = ask("--task-id", "rt-q1", "--option", "Saved", "--option", "Skip", "--default", "b", question)
            self.assertTrue(result.get("asked"), question)
        self.assertEqual(len(self.sent), 2)

    def test_the_credential_backup_ask_is_not_a_key_save(self) -> None:
        """rt-aae04be9671a: the Back up Credentials steps were refused as a key save. A backup or restore ask with
        no cmdkey line and no add-a-credential step goes through; one that slips a save in is still refused."""
        backup = ("Credential backup: Credential Manager is open on your screen. Step 1: in the password manager, add an entry "
                  "named Windows credentials backup with a 6-word passphrase. Step 4: select Windows Credentials, then "
                  "Back up Credentials, browse to a private folder, name the file credentials-backup. "
                  "Step 5: press Ctrl+Alt+Del and type the backup passphrase twice, then Next and Finish.")
        self.assertIsNone(ask_cos.store_ask_problem(backup, ["Done", "Later"]))
        self.assertIsNone(ask_cos.store_ask_problem(
            "Open Credential Manager, Windows Credentials, Restore Credentials, and pick the newest file.", []))
        for slipped in (backup + " Then Add a generic credential named switchboard-example-api.",
                        backup + " Also run cmdkey /generic:switchboard-a-b /user:a /pass:invented-va1ue",
                        # code review: asks the first exemption let through
                        backup + " Then expand example-api, click Edit, and enter the new API key as the password.",
                        backup + " Then click Add, type switchboard-x as the address and the key as the password.",
                        backup + " Then run $n='x'; $v=Read-Host -AsSecureString and save it.",
                        backup + " Then run rundll32 keymgr.dll,KRShowKeyMgr and add the key."):
            self.assertIsNotNone(ask_cos.store_ask_problem(slipped, []), slipped)

    def test_dialog_steps_alternatives_values_and_paste_asks_are_refused(self) -> None:
        for question, options in (
            ("Open Credential Manager > Windows Credentials > Add a generic credential, name switchboard-example-api.", []),
            ("Save it: cmdkey /generic:switchboard-example-api /user:example /pass", ["Or use Control Panel", "Skip"]),
            ("Run cmdkey /generic:switchboard-example-api /user:example /pass:invented-va1ue", []),
            ("Save it with cmdkey /generic:switchboard-example-api /user:example /pass, or python low_risk_secrets.py add "
             "example-api", []),
            ("Paste the example API key here in chat so the worker can save it.", []),
            ("Save it: cmdkey /add:switchboard-example-api /user:example /pass", []),
            ("Save both: cmdkey /generic:switchboard-a-b /user:a /pass and cmdkey /generic:switchboard-c-d /user:c /pass", []),
            # code review, 2026-12-07: asks the first version let through
            ("Please send me the NAS password.", []),
            ("What's the NAS admin password? Reply with it.", []),
            ("Paste the NAS admin password in the CoS thread", []),
            ("Save the NAS password in Windows Credential Manager under switchboard-nas-admin, then reply done.", []),
        ):
            with self.subTest(question=question):
                argv = ["--task-id", "rt-q1"] + [x for o in options for x in ("--option", o)] + [question]
                result = ask(*argv)
                self.assertEqual((result["asked"], result.get("refused")), (False, True))
                self.assertIn("add-command <name>", result["reason"])
        self.assertEqual(self.sent, [])
        self.assertIsNone(row().get("worker_questions"))

    def test_questions_that_only_mention_a_key_still_reach_cos(self) -> None:
        for question in ("Should the dashboard config keep the old API key until Friday?",
                         "The NAS key rotation note is ready. Publish it to the doc?",
                         "Should I send the key findings here or in the review note?",
                         "switchboard-nas-admin is in Credential Manager and the NAS check passed. Read the log too?",
                         "Send the token usage report to the doc, or keep it in the note?"):
            self.assertTrue(ask("--task-id", "rt-q1", "--option", "Yes", "--option", "No", question).get("asked"))


if __name__ == "__main__":
    unittest.main()

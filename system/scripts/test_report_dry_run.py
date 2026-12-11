#!/usr/bin/env python3
"""report-to-cos.sh never turns a probe into a real report.

Incident: a Example Notes worker's real done report was
refused because it named its review note by bare file name. To see why, the worker ran
`report-to-cos.sh ... --status done "probe" --dry-run`. The script had no dry-run flag,
its option loop stopped at "probe", "--dry-run" joined the summary, and "probe --dry-run"
became the task's done report: the branch landed, the ledger and the CONTEXT result card
kept it, and CoS got it. The retry with the real text then replayed the stored line.

Each test names the wrong implementation it catches.

Run: python3 system/scripts/test_report_dry_run.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_report_delivery import REPORT, Harness  # noqa: E402
import review_surface as rs  # noqa: E402

TASK = "rt-dryrun000001"
BASE = ["--task-id", TASK, "--origin", "cos", "--workstream", "switchboard-maintenance", "--status", "done",
        "--delivery", "direct"]


class ReportCalls(Harness):
    def call(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(REPORT), *args], env=self.env, capture_output=True, text=True)

    def last_json(self, out: subprocess.CompletedProcess) -> dict:
        lines = [l for l in out.stdout.strip().splitlines() if l.startswith("{")]
        self.assertTrue(lines, out.stdout + out.stderr)
        return json.loads(lines[-1])

    def assert_untouched(self) -> None:
        row = self.row(TASK)
        self.assertNotIn(row.get("status"), {"done", "blocked", "failed"}, row)
        self.assertNotIn("probe", row.get("summary") or "")
        self.assertEqual(self.sent(), [], "nothing may be sent to CoS")
        feed = self.state / "thread-status-feed.jsonl"
        rows = [json.loads(l) for l in feed.read_text(encoding="utf-8").splitlines() if l.strip()] if feed.exists() else []
        self.assertEqual([r for r in rows if r.get("task_id") == TASK], [], "no report-log row may be written")


class DryRunWritesNothing(ReportCalls):
    """Wrong impls: no --dry-run flag (it joins the summary); a flag honoured only
    before the summary; a dry run that still lands, writes the row, or sends."""

    def test_dry_run_after_the_summary_is_a_dry_run(self) -> None:
        self.seed(TASK)
        out = self.call(*BASE, "probe", "--dry-run")
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        res = self.last_json(out)
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["delivered"])
        self.assertEqual(res["summary"], "probe")
        self.assertFalse(res["would_send"], "a placeholder summary would be refused for real")
        self.assert_untouched()

    def test_dry_run_and_probe_before_the_summary(self) -> None:
        self.seed(TASK)
        for flag in ("--dry-run", "--probe"):
            with self.subTest(flag=flag):
                out = self.call(*BASE, flag, "Finished the fix and the tests pass.")
                self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
                res = self.last_json(out)
                self.assertTrue(res["dry_run"])
                self.assertTrue(res["would_send"], res)
                self.assertEqual(res["summary"], "Finished the fix and the tests pass.")
                self.assert_untouched()

    def test_dry_run_shows_a_review_gate_refusal_without_writing(self) -> None:
        self.seed(TASK)
        out = self.call(*BASE, "--dry-run", "Done. Review note: outputs/reviews/1999-01-01-no-such-note.md")
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        res = self.last_json(out)
        self.assertFalse(res["would_send"])
        self.assertEqual(res["review_gate"].get("reason"), "review_note_not_in_vault")
        self.assert_untouched()


class NonReportsAreRefused(ReportCalls):
    """Wrong impls: send any non-empty text as a terminal report; read an option
    placed after the summary as part of the summary."""

    def test_placeholder_summaries_are_refused_before_any_write(self) -> None:
        self.seed(TASK)
        for text in ("probe", "test", "probe --dry-run", "TBD", "ping"):
            with self.subTest(text=text):
                out = self.call(*BASE, text)
                self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
                self.assertIn(self.last_json(out)["reason"], {"placeholder_report"})
                self.assert_untouched()

    def test_an_option_after_the_summary_is_refused(self) -> None:
        self.seed(TASK)
        out = self.call(*BASE, "Finished the fix.", "--urgent")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertEqual(self.last_json(out)["reason"], "option_after_summary")
        self.assert_untouched()

    def test_a_real_report_still_goes_through(self) -> None:
        self.seed(TASK)
        res = self.report(*BASE, summary="finished: x")
        self.assertTrue(res["delivered"], res)
        self.assertEqual(self.row(TASK)["status"], "done")


class SettledRowRetry(ReportCalls):
    """Wrong impl: resend the stored line on a retry and report success with no
    word that the caller's new text was dropped."""

    def test_retry_with_new_text_warns_that_the_stored_report_was_kept(self) -> None:
        self.seed(TASK)
        self.report(*BASE, summary="finished: first")
        out = self.call(*BASE, "finished: second text")
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertIn("already settled", out.stderr)
        self.assertIn("--replace-report", out.stderr)
        self.assertEqual(self.row(TASK)["summary"], "finished: first")


class PlaceholderReport(unittest.TestCase):
    """Wrong impls: a word-count floor (short real reports exist); a substring match
    (a real report may say "probe" or "test")."""

    def test_placeholders(self) -> None:
        for text in ("probe", "probe --dry-run", "--dry-run", "test", "Testing", "x", "TBD.", "dry run", "", "  "):
            with self.subTest(text=text):
                self.assertTrue(rs.placeholder_report(text))

    def test_real_reports(self) -> None:
        for text in (
            "finished: x",
            "finished: raced",
            "done",
            "Blocked on the owner's sign-in.",
            "All eight answers are handled. 4K now beats Premiumize 1080p in both AIOStreams copies.",
            "The probe found 3 stale tabs; the test suite passes.",
            "Ran the suite with --dry-run first, then for real: 12 rows fixed.",
        ):
            with self.subTest(text=text):
                self.assertIsNone(rs.placeholder_report(text))


class BareNoteName(unittest.TestCase):
    """The refusal that started the chain: "Review note: <date>-<slug>.md" with no
    folder. Wrong impls: refuse a bare name that names exactly one note; guess
    between two notes of the same name."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._old = os.environ.get("SWITCHBOARD_VAULT_ROOT")
        os.environ["SWITCHBOARD_VAULT_ROOT"] = str(self.root)

    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("SWITCHBOARD_VAULT_ROOT", None)
        else:
            os.environ["SWITCHBOARD_VAULT_ROOT"] = self._old
        self._tmp.cleanup()

    def note(self, rel: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# note\n", encoding="utf-8")

    def test_a_unique_bare_name_resolves_to_its_workstream_note(self) -> None:
        self.note("workstreams/example-notes/2026-11-28-quality-first.md")
        self.assertEqual(rs.vault_relative_note("2026-11-28-quality-first.md"),
                         "workstreams/example-notes/2026-11-28-quality-first.md")
        verdict = rs.evaluate(["Done. Review note: 2026-11-28-quality-first.md."], status="done")
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertIn("workstreams/example-notes/2026-11-28-quality-first", verdict.review_url or "")

    def test_an_ambiguous_bare_name_is_not_guessed(self) -> None:
        self.note("workstreams/a/2026-11-28-same.md")
        self.note("workstreams/b/2026-11-28-same.md")
        self.assertIsNone(rs.vault_relative_note("2026-11-28-same.md"))

    def test_a_missing_bare_name_is_still_refused(self) -> None:
        verdict = rs.evaluate(["Done. Review note: 2026-11-28-missing.md."], status="done")
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.reason, "review_note_not_in_vault")


if __name__ == "__main__":
    unittest.main()

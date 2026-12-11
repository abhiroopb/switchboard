#!/usr/bin/env python3
"""A rerun's success replaces an automation job's failed row.

Why: an automation job that reports under a dated task id (the backup digest, `--create-if-missing` and no attempt
id) failed, a fix landed, and the rerun for the same date succeeded. The ledger still said failed, because a settled
row takes one report only, so the digest kept showing a failure that was already fixed.

Wrong impls these tests catch: the rerun's done report deduped as a duplicate (row stays failed); a worker row (with a
thread or a branch) moved by a later report; the exception applied without the flag or with an attempt id; a failure
that replaces a success; and report-to-cos.sh treating the rerun as a replay of the failed row.

Run: python3 -m unittest -v test_report_rerun_success   (from system/scripts)
"""

from __future__ import annotations

import os
import unittest

os.environ["SWITCHBOARD_TEST_SANDBOX"] = "1"

from test_report_delivery import Harness  # noqa: E402

JOB = "drive-backup-20261204"


class LedgerRerunSuccess(Harness):
    def fail_job(self, task_id: str = JOB, *extra: str) -> dict:
        return self.ledger_cmd("update", "--task-id", task_id, "--status", "failed", "--summary", "backup failed",
                               "--create-if-missing", *extra)

    def test_a_rerun_done_replaces_the_failed_automation_row(self) -> None:
        self.fail_job()
        out = self.ledger_cmd("update", "--task-id", JOB, "--status", "done", "--summary", "backup sealed",
                              "--create-if-missing", "--rerun-success")
        self.assertNotIn("_duplicate_terminal", out)
        row = self.row(JOB)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["summary"], "backup sealed")
        self.assertFalse(row.get("report_delivered"))

    def test_without_the_flag_the_old_dedupe_holds(self) -> None:
        self.fail_job()
        out = self.ledger_cmd("update", "--task-id", JOB, "--status", "done", "--summary", "backup sealed",
                              "--create-if-missing")
        self.assertTrue(out.get("_duplicate_terminal"))
        self.assertEqual(self.row(JOB)["status"], "failed")

    def test_an_attempt_id_keeps_the_old_dedupe(self) -> None:
        self.fail_job()
        out = self.ledger_cmd("update", "--task-id", JOB, "--status", "done", "--summary", "backup sealed",
                              "--create-if-missing", "--rerun-success", "--attempt-id", f"{JOB}.a2")
        self.assertEqual(self.row(JOB)["status"], "failed", out)

    def test_a_worker_row_with_a_thread_never_moves(self) -> None:
        self.fail_job(JOB, "--thread-id", "00000000-0000-0000-0000-000000000001")
        self.ledger_cmd("update", "--task-id", JOB, "--status", "done", "--summary", "later",
                        "--create-if-missing", "--rerun-success")
        self.assertEqual(self.row(JOB)["status"], "failed")

    def test_a_failure_never_replaces_a_success(self) -> None:
        self.ledger_cmd("update", "--task-id", JOB, "--status", "done", "--summary", "backup sealed",
                        "--create-if-missing")
        out = self.ledger_cmd("update", "--task-id", JOB, "--status", "failed", "--summary", "backup failed",
                              "--create-if-missing", "--rerun-success")
        self.assertTrue(out.get("_duplicate_terminal"))
        self.assertEqual(self.row(JOB)["status"], "done")

    def test_done_stays_done(self) -> None:
        self.ledger_cmd("update", "--task-id", JOB, "--status", "done", "--summary", "first",
                        "--create-if-missing")
        out = self.ledger_cmd("update", "--task-id", JOB, "--status", "done", "--summary", "second",
                              "--create-if-missing", "--rerun-success")
        self.assertTrue(out.get("_duplicate_terminal"))
        self.assertEqual(self.row(JOB)["summary"], "first")


class ReportRerunSuccess(Harness):
    def test_report_to_cos_lands_the_rerun_and_delivers_it_once(self) -> None:
        self.report("--task-id", JOB, "--origin", "cos", "--status", "failed", "--create-if-missing",
                    "--delivery", "direct", summary="backup failed: drive quota")
        sends_after_failure = len(self.sent())
        out = self.report("--task-id", JOB, "--origin", "cos", "--status", "done", "--create-if-missing",
                          "--delivery", "direct", summary="backup sealed on rerun")
        self.assertFalse(out.get("duplicate"), out)
        row = self.row(JOB)
        self.assertEqual(row["status"], "done")
        self.assertIn("backup sealed on rerun", row["summary"])
        self.assertEqual(len(self.sent()), sends_after_failure + 1)
        again = self.report("--task-id", JOB, "--origin", "cos", "--status", "done", "--create-if-missing",
                            "--delivery", "direct", summary="backup sealed on rerun")
        self.assertTrue(again.get("duplicate"), again)
        self.assertEqual(len(self.sent()), sends_after_failure + 1)

    def test_a_worker_report_on_a_failed_worker_row_is_still_a_replay(self) -> None:
        self.seed("rt-rerun0000001")
        self.ledger_cmd("update", "--task-id", "rt-rerun0000001", "--status", "failed", "--summary", "broke",
                        "--thread-id", "00000000-0000-0000-0000-000000000002")
        self.report("--task-id", "rt-rerun0000001", "--origin", "cos", "--status", "done", "--create-if-missing",
                    "--delivery", "direct", summary="fixed")
        self.assertEqual(self.row("rt-rerun0000001")["status"], "failed")


if __name__ == "__main__":
    unittest.main()

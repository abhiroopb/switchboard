#!/usr/bin/env python3
"""gemini_budget.py: the cap on switchboard use of the paid Gemini key (rt-f326dcd62574, 2026-12-06).

Every case uses a throwaway config and ledger folder and turns alerts off, so the real ledger in
local/gemini-usage/ and the CoS tab are never touched. No case calls Gemini.

  python3 system/scripts/test_gemini_budget.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("gemini_budget", SCRIPTS / "gemini_budget.py")
gb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gb)

PRICES = {"gemini-test-priced": {"input": 3.0, "cached_input": 0.15, "output": 15.0}}


class BudgetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gemini-budget-"))
        self.cfg = self.tmp / "gemini-budget.json"
        self.write_config()
        self.env = {
            "SWITCHBOARD_GEMINI_ROOT": str(self.tmp),
            "SWITCHBOARD_GEMINI_BUDGET_CONFIG": str(self.cfg),
            "SWITCHBOARD_GEMINI_LEDGER_DIR": str(self.tmp / "ledger"),
            "SWITCHBOARD_GEMINI_ALERTS": "off",
            "SWITCHBOARD_GEMINI_NOW": "2026-12-06T10:00:00-08:00",
            "SWITCHBOARD_TEST_SANDBOX": "1",
        }
        self.saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)

    def tearDown(self) -> None:
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_config(self, **over) -> None:
        cfg = {"monthly_cap_usd": 10.0, "per_call_max_usd": 1.0, "daily_call_limit": 40,
               "alert_thresholds": [0.5, 0.8], "pricing_usd_per_million_tokens": PRICES}
        cfg.update(over)
        self.cfg.write_text(json.dumps(cfg), encoding="utf-8")

    def ledger(self) -> list[dict]:
        path = self.tmp / "ledger" / "2026-12.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = gb.main(list(argv))
        return rc, out.getvalue().strip(), err.getvalue()

    def check(self, model: str = "gemini-test-priced", chars: int = 100) -> tuple[int, str, str]:
        return self.run_cli("check", "--model", model, "--prompt-chars", str(chars), "--task-id", "rt-test")

    def record(self, rid: str, result: dict | str, rc: int = 0) -> None:
        f = self.tmp / f"result-{rid}.json"
        f.write_text(result if isinstance(result, str) else json.dumps(result), encoding="utf-8")
        code, _, err = self.run_cli("record", "--reservation", rid, "--model", "gemini-test-priced", "--result", str(f),
                                    "--exit-code", str(rc), "--task-id", "rt-test")
        self.assertEqual(code, 0, err)

    @staticmethod
    def usage(prompt: int, out: int, cached: int = 0, thoughts: int = 0, tool: int = 0) -> dict:
        return {"response": "x", "stats": {"models": {"gemini-test-priced": {"tokens": {
            "prompt": prompt, "cached": cached, "candidates": out, "thoughts": thoughts, "tool": tool}}}}}

    def test_price_counts_cached_thoughts_and_tool_tokens(self) -> None:
        cost, tokens, unpriced = gb.price(self.usage(1_000_000, 100_000, cached=200_000, thoughts=100_000, tool=50_000)["stats"]["models"], PRICES)
        # billed input 850k at $3, cached 200k at $0.15, output 200k at $15
        self.assertAlmostEqual(cost, 2.55 + 0.03 + 3.0, places=6)
        self.assertEqual(tokens, {"input": 850_000, "cached": 200_000, "output": 200_000})
        self.assertEqual(unpriced, [])

    def test_unknown_model_in_stats_is_priced_at_the_highest_rates(self) -> None:
        cost, _, unpriced = gb.price({"surprise-model": {"tokens": {"prompt": 1_000_000, "candidates": 0}}}, PRICES)
        self.assertEqual(unpriced, ["surprise-model"])
        self.assertAlmostEqual(cost, 3.0)

    def test_check_reserves_and_record_settles(self) -> None:
        rc, rid, _ = self.check()
        self.assertEqual(rc, 0)
        self.record(rid, self.usage(10_000, 1_000))
        rows = self.ledger()
        self.assertEqual([r["kind"] for r in rows], ["reserve", "settle"])
        self.assertAlmostEqual(rows[1]["cost_usd"], 0.045)
        status = gb.summarize(rows, "2026-12-06")
        self.assertEqual(status["open_reservations"], 0)
        self.assertAlmostEqual(status["spent_usd"], 0.045)

    def test_unpriced_or_missing_model_is_refused(self) -> None:
        self.assertEqual(self.check(model="gemini-9-unknown")[0], gb.EXIT_REFUSED)
        self.assertEqual(self.check(model="")[0], gb.EXIT_REFUSED)
        self.assertTrue(all(r["kind"] in ("refuse", "alert") for r in self.ledger()))

    def test_cap_counts_open_reservations(self) -> None:
        self.write_config(monthly_cap_usd=2.5)
        self.assertEqual(self.check()[0], 0)
        self.assertEqual(self.check()[0], 0)
        rc, _, err = self.check()  # 2 reserved + 1 more would pass 2.50
        self.assertEqual(rc, gb.EXIT_REFUSED)
        self.assertIn("monthly cap", err)

    def test_daily_call_limit(self) -> None:
        self.write_config(daily_call_limit=2)
        for _ in range(2):
            rc, rid, _ = self.check()
            self.record(rid, self.usage(100, 10))
        rc, _, err = self.check()
        self.assertEqual(rc, gb.EXIT_REFUSED)
        self.assertIn("limit of 2", err)

    def test_prompt_over_the_per_call_ceiling_is_refused(self) -> None:
        rc, _, err = self.check(chars=4 * 400_000)  # 400k tokens at $3/M = $1.20
        self.assertEqual(rc, gb.EXIT_REFUSED)
        self.assertIn("per-call ceiling", err)

    def test_broken_config_fails_closed(self) -> None:
        self.cfg.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.check()[0], gb.EXIT_REFUSED)

    def test_thresholds_alert_once_each(self) -> None:
        self.write_config(per_call_max_usd=2.0)
        for _ in range(4):  # $1.65 each at Neon rates (0.5M in, 10k out): $6.60 crosses 50%
            rc, rid, _ = self.check()
            self.assertEqual(rc, 0)
            self.record(rid, self.usage(500_000, 10_000))
        levels = [r["level"] for r in self.ledger() if r["kind"] == "alert"]
        self.assertEqual(levels, ["50%"])
        rc, rid, _ = self.check()
        self.record(rid, self.usage(500_000, 10_000))  # $8.25 total: crosses 80%
        levels = [r["level"] for r in self.ledger() if r["kind"] == "alert"]
        self.assertEqual(levels, ["50%", "80%"])

    def test_refusal_alerts_at_most_once_an_hour_per_reason(self) -> None:
        self.check(model="gemini-9-unknown")
        self.check(model="gemini-9-unknown")
        alerts = [r for r in self.ledger() if r["kind"] == "alert"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["level"], "refused")

    def test_rejected_and_failed_calls(self) -> None:
        rc, rid, _ = self.check()
        stream_error = ('{"type":"init"}\n{"type":"result","status":"error","error":{"type":"ApiError","message":"quota"},'
                        '"stats":{"models":{}}}\n')
        self.record(rid, stream_error, rc=1)  # the CLI's stream: a 429 with no usage
        rc, rid2, _ = self.check()
        self.record(rid2, "", rc=41)  # auth failure before any request
        rc, rid3, _ = self.check()
        self.record(rid3, "", rc=124)  # timeout with no output: charged the ceiling
        settles = {r["id"]: r for r in self.ledger() if r["kind"] == "settle"}
        self.assertEqual(settles[rid]["cost_usd"], 0.0)
        self.assertEqual(settles[rid2]["cost_usd"], 0.0)
        self.assertEqual(settles[rid3]["cost_usd"], 1.0)

    def test_stream_result_is_priced_with_thinking_as_output(self) -> None:
        rc, rid, _ = self.check()
        stream = ('{"type":"message","role":"assistant","content":"hi"}\n'
                  '{"type":"result","status":"error","error":{"type":"ApiError","message":"late failure"},'
                  '"stats":{"models":{"gemini-test-priced":{"total_tokens":130000,"input_tokens":100000,'
                  '"output_tokens":10000,"cached":0,"input":100000}}}}\n')
        self.record(rid, stream, rc=1)
        settle = [r for r in self.ledger() if r["kind"] == "settle"][-1]
        # 100k input at $3/M plus 30k output (10k text + 20k thinking or tool) at $15/M
        self.assertAlmostEqual(settle["cost_usd"], 0.30 + 0.45, places=6)
        self.assertEqual(settle["priced_from"], "stats")

    def test_neon_is_denied_by_config_and_by_the_built_in_floor(self) -> None:
        # rt-02fc2696bd41: no money is spent on Neon.
        cfg = {"denied_models": {"ids": ["gemini-4-neon"], "id_substrings": ["neon"], "free_routes": "Use agy."}}
        self.assertIn("Use agy.", gb.denied_reason("gemini-4-neon", cfg))
        self.assertIsNotNone(gb.denied_reason("Gemini-4-Neon-High", cfg))
        self.assertIsNotNone(gb.denied_reason("models/gemini-4-neon", {"denied_models": {"ids": ["gemini-4-neon"]}}))
        self.assertIsNotNone(gb.denied_reason("gemini-4-neon-xhigh", {}))  # floor, no config block
        self.assertIsNotNone(gb.denied_reason("gemini-4-neon", None))
        self.assertIsNone(gb.denied_reason("gemini-4-hydrogen", cfg))
        self.assertIsNone(gb.denied_reason("", cfg))
        extra = {"denied_models": {"ids": ["gemini-9-costly"]}}
        self.assertIsNotNone(gb.denied_reason("gemini-9-costly", extra))

    def test_real_config_denies_every_neon_variant(self) -> None:
        real = json.loads((SCRIPTS.parent / "config" / "gemini-budget.json").read_text(encoding="utf-8"))
        for model in ("gemini-4-neon", "gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high",
                      "gemini-4-neon-xhigh"):
            self.assertIn(model, real["denied_models"]["ids"])
            self.assertIn("Antigravity", gb.denied_reason(model, real))
        for model in real["pricing_usd_per_million_tokens"]:
            if "neon" not in model:
                self.assertIsNone(gb.denied_reason(model, real), model)

    def test_check_refuses_neon_even_when_priced_and_under_budget(self) -> None:
        prices = dict(PRICES, **{"gemini-4-neon": {"input": 3.0, "cached_input": 0.15, "output": 15.0}})
        self.write_config(pricing_usd_per_million_tokens=prices, monthly_cap_usd=1000.0)
        rc, rid, err = self.check(model="gemini-4-neon")
        self.assertEqual(rc, gb.EXIT_REFUSED)
        self.assertEqual(rid, "")
        self.assertIn("deny list", err)
        self.assertFalse(any(r["kind"] == "reserve" for r in self.ledger()))

    def test_deny_check_command(self) -> None:
        self.assertEqual(self.run_cli("deny-check", "--model", "gemini-4-neon")[0], gb.EXIT_REFUSED)
        self.assertEqual(self.run_cli("deny-check", "--model", "gemini-test-priced")[0], 0)
        self.assertEqual(self.run_cli("deny-check", "--env-model", "gemini-4-neon-low")[0], gb.EXIT_REFUSED)
        settings = self.tmp / "settings.json"
        settings.write_text('{"model":{"name":"gemini-4-neon"}}', encoding="utf-8")
        self.assertEqual(self.run_cli("deny-check", "--settings", str(settings))[0], gb.EXIT_REFUSED)
        self.assertEqual(self.run_cli("deny-check", "--model", "gemini-test-priced", "--settings", str(settings))[0], 0)
        self.assertEqual(self.run_cli("deny-check")[0], 0)  # no model named: the budget check decides
        self.cfg.write_text("{not json", encoding="utf-8")  # unreadable config: the floor still holds
        self.assertEqual(self.run_cli("deny-check", "--model", "gemini-4-neon")[0], gb.EXIT_REFUSED)

    def test_overrides_are_ignored_outside_the_test_sandbox(self) -> None:
        os.environ["SWITCHBOARD_TEST_SANDBOX"] = "0"
        try:
            self.assertIsNone(gb.test_env("SWITCHBOARD_GEMINI_LEDGER_DIR"))
        finally:
            os.environ["SWITCHBOARD_TEST_SANDBOX"] = "1"

    def test_a_later_settle_corrects_an_earlier_one(self) -> None:
        rows = [{"kind": "reserve", "id": "a", "day": "2026-12-06", "reserved_usd": 1.0},
                {"kind": "settle", "id": "a", "cost_usd": 1.0},
                {"kind": "settle", "id": "a", "cost_usd": 0.0}]
        self.assertEqual(gb.summarize(rows, "2026-12-06")["spent_usd"], 0.0)

    def test_ledger_holds_no_prompt_or_response_text(self) -> None:
        rc, rid, _ = self.check()
        result = self.usage(100, 10)
        result["response"] = "SECRET-RESPONSE-TEXT"
        self.record(rid, result)
        text = (self.tmp / "ledger" / "2026-12.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("SECRET-RESPONSE-TEXT", text)


if __name__ == "__main__":
    unittest.main()

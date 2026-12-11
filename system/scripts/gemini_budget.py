#!/usr/bin/env python3
"""gemini_budget.py: the spending cap on switchboard use of the paid Gemini API key.

Use of the key stays under the owner's monthly cap (rt-f326dcd62574). The cap defaults to $10 a month
in system/config/gemini-budget.json (monthly_cap_usd), the one value to change.

system/scripts/gemini-run.sh calls this around every call that uses the key:

  check   before the call. Refuses (exit 3) when the config or price table is unreadable, the model
          has no price, today's calls reached daily_call_limit, the month's spend plus one
          per_call_max_usd would pass the cap, or the prompt alone would cost more than
          per_call_max_usd. Otherwise reserves per_call_max_usd and prints the reservation id.
  record  after the call. Reads token usage from the CLI's JSON output, prices it, settles the
          reservation, and alerts CoS when the month crosses 50% or 80% of the cap.
  status  month spend, open reservations, today's calls, and the cap.
  deny-check  before anything else, on every run (keyed or not). Refuses (exit 3) a denied model:
          denied_models in the config, plus a built-in "neon" floor that holds even when the config
          is unreadable (rt-02fc2696bd41: the owner spends no money on Neon). check refuses the
          same models again.

Ledger: <repo>/local/gemini-usage/<YYYY-MM>.jsonl (gitignored; a worktree's local/ links to main's,
so every worker shares one ledger). Lines hold times, model, token counts, cost, task id, and
reasons. Never a key, never prompt or response text. Months and days are Pacific time.

A reservation counts at per_call_max_usd until it is settled, so parallel workers cannot overspend
between check and record, and a crashed call keeps counting (conservative). One call can still
cost more than per_call_max_usd, because tokens are known only afterwards: that call is recorded
at its real cost and alerts CoS. Google's own spend cap on the project is the backstop.

Alerts go to the CoS tab through owner_tabs.py message --park-on-fail: 50% and 80% once a month
each, and an urgent line on every refusal (the same reason at most once an hour).
SWITCHBOARD_GEMINI_ALERTS=off records alerts in the ledger without sending them (tests). Alerts are sent after
the ledger lock is released, and an undelivered one is printed to stderr.

  python3 system/scripts/gemini_budget.py status
Tests: python3 system/scripts/test_gemini_budget.py
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")
EXIT_REFUSED = 3
CHARS_PER_TOKEN = 4
REFUSAL_ALERT_GAP_S = 3600
# Alerts are queued while the ledger lock is held and sent after it is released (a send can take a minute).
PENDING_ALERTS: list[str] = []
LOCK_STALE_S = 60
# Exit codes the CLI returns before it sends anything to the API (auth, input, config, cancelled).
NO_REQUEST_EXITS = {41, 42, 44, 52, 55}
# Built-in floor for the Neon deny rule (rt-02fc2696bd41): holds even if gemini-budget.json is unreadable
# or loses its denied_models block. Any model id containing one of these (case-insensitive) is refused.
DENIED_SUBSTRINGS_FLOOR = ("neon",)
FREE_ROUTES_FLOOR = ("Neon runs only on free routes: the Antigravity CLI (agy) or the free Gemini web app in the "
                     "owner's browser.")


def test_env(name: str) -> str | None:
    """Overrides for tests only: honored only under SWITCHBOARD_TEST_SANDBOX=1, so no caller can swap the ledger or config."""
    return os.environ.get(name) if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1" else None


def repo_root() -> Path:
    override = test_env("SWITCHBOARD_GEMINI_ROOT")
    if override:
        return Path(override)
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError("not inside the switchboard repo (git rev-parse failed); run from a worktree or the main checkout")
    return Path(out.stdout.strip())


def config_path(root: Path) -> Path:
    return Path(test_env("SWITCHBOARD_GEMINI_BUDGET_CONFIG") or root / "system" / "config" / "gemini-budget.json")


def ledger_dir(root: Path) -> Path:
    return Path(test_env("SWITCHBOARD_GEMINI_LEDGER_DIR") or root / "local" / "gemini-usage")


def load_config(root: Path) -> dict:
    cfg = json.loads(config_path(root).read_text(encoding="utf-8"))
    for key in ("monthly_cap_usd", "per_call_max_usd", "daily_call_limit"):
        if not isinstance(cfg.get(key), (int, float)) or cfg[key] <= 0:
            raise ValueError(f"gemini-budget.json: {key} must be a positive number")
    prices = cfg.get("pricing_usd_per_million_tokens")
    if not isinstance(prices, dict) or not prices:
        raise ValueError("gemini-budget.json: pricing_usd_per_million_tokens is empty")
    for model, p in prices.items():
        for rate in ("input", "cached_input", "output"):
            if not isinstance(p.get(rate), (int, float)) or p[rate] < 0:
                raise ValueError(f"gemini-budget.json: {model}.{rate} must be a number")
    return cfg


def raw_config(root: Path) -> dict:
    """The config without validation, so a broken price table never switches the deny list off."""
    try:
        data = json.loads(config_path(root).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def denied_reason(model: str, cfg: dict | None) -> str | None:
    """Why a model is denied, or None. ids match exactly; id_substrings and the built-in floor match anywhere."""
    m = (model or "").strip().lower()
    if not m:
        return None
    deny = (cfg or {}).get("denied_models")
    deny = deny if isinstance(deny, dict) else {}
    ids = {str(x).strip().lower() for x in deny.get("ids") or [] if str(x).strip()}
    subs = {str(x).strip().lower() for x in deny.get("id_substrings") or [] if str(x).strip()}
    subs.update(DENIED_SUBSTRINGS_FLOOR)
    short = m.rsplit("/", 1)[-1]  # models/gemini-4-neon
    if m in ids or short in ids or any(sub in m for sub in subs):
        routes = deny.get("free_routes") or FREE_ROUTES_FLOOR
        return (f"{model} is on the deny list (denied_models in system/config/gemini-budget.json): "
                f"the owner spends no money on Neon, whatever the budget or billing state. {routes}")
    return None


def settings_model(path: str) -> str:
    """model.name from the CLI's settings.json: the model a run without -m or GEMINI_MODEL would use."""
    if not path:
        return ""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    model = (data.get("model") if isinstance(data, dict) else None) or {}
    name = model.get("name") if isinstance(model, dict) else model
    return name if isinstance(name, str) else ""


def now_pt() -> datetime:
    fixed = test_env("SWITCHBOARD_GEMINI_NOW")  # tests: an ISO time
    if fixed:
        return datetime.fromisoformat(fixed).astimezone(PT)
    return datetime.now(PT)


def month_file(root: Path, when: datetime) -> Path:
    return ledger_dir(root) / f"{when:%Y-%m}.jsonl"


def read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def append(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")


class Lock:
    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / ".lock"

    def __enter__(self) -> "Lock":
        deadline = time.time() + 20
        self.token = f"{os.getpid()}-{uuid.uuid4().hex}"
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, self.token.encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > LOCK_STALE_S:
                        self.path.unlink()
                        continue
                except FileNotFoundError:
                    continue
                if time.time() > deadline:
                    raise RuntimeError("gemini budget ledger is locked by another call")
                time.sleep(0.2)

    def __exit__(self, *exc) -> None:
        # Remove the lock only while it is still ours: after a stale takeover it belongs to another call.
        try:
            if self.path.read_text(encoding="utf-8") == self.token:
                self.path.unlink()
        except FileNotFoundError:
            pass


def summarize(rows: list[dict], today: str) -> dict:
    latest: dict = {}
    for r in rows:  # a later settle line for the same call corrects an earlier one
        if r.get("kind") == "settle":
            latest[r.get("id")] = r
    settled = set(latest)
    spent = sum(float(r.get("cost_usd") or 0) for r in latest.values())
    open_res = [r for r in rows if r.get("kind") == "reserve" and r.get("id") not in settled]
    reserved = sum(float(r.get("reserved_usd") or 0) for r in open_res)
    calls_today = sum(1 for r in rows if r.get("kind") == "reserve" and str(r.get("day")) == today)
    return {"spent_usd": spent, "reserved_usd": reserved, "open_reservations": len(open_res),
            "calls_today": calls_today}


def price(model_stats: dict, prices: dict) -> tuple[float, dict, list[str]]:
    """Cost of a CLI run's stats.models. A model with no price is billed at the highest rates."""
    worst = {k: max(float(p[k]) for p in prices.values()) for k in ("input", "cached_input", "output")}
    total = 0.0
    tokens = {"input": 0, "cached": 0, "output": 0}
    unpriced: list[str] = []
    for model, data in (model_stats or {}).items():
        t = (data or {}).get("tokens") or {}
        prompt = int(t.get("prompt") or 0)
        cached = int(t.get("cached") or 0)
        tool = int(t.get("tool") or 0)
        billed_in = max(0, prompt - cached) + tool
        out = int(t.get("candidates") or 0) + int(t.get("thoughts") or 0)
        rate = prices.get(model)
        if rate is None:
            unpriced.append(model)
            rate = worst
        total += (billed_in * float(rate["input"]) + cached * float(rate["cached_input"])
                  + out * float(rate["output"])) / 1_000_000
        tokens["input"] += billed_in
        tokens["cached"] += cached
        tokens["output"] += out
    return round(total, 6), tokens, unpriced


def read_result(path: str) -> tuple[dict | None, object]:
    """Per-model token counts and the API error code from the CLI's output.

    gemini-run.sh runs the CLI with -o stream-json: one JSON event per line, ending with a `result`
    event that carries stats even when the call failed. Its per-model stats give total, prompt
    (input_tokens), and cached counts but no thinking split, so output is priced as total minus prompt,
    which also bills tool-use tokens at the output rate (errs high). A single -o json object is read too.
    Returns ({model: {"tokens": {...}}}, error) or (None, error) when no stats were written."""
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    result = None
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            result = event
    if result is not None:
        err = result.get("error")
        error = (err.get("code") or err.get("type") or "error") if isinstance(err, dict) else err
        models = ((result.get("stats") or {}).get("models")) or {}
        stats = {}
        for model, m in models.items():
            prompt = int(m.get("input_tokens") or 0)
            total = int(m.get("total_tokens") or 0)
            stats[model] = {"tokens": {"prompt": prompt, "cached": int(m.get("cached") or 0),
                                       "candidates": max(0, total - prompt), "thoughts": 0, "tool": 0}}
        return (stats or None), error
    try:
        data = json.loads(raw)
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    err = data.get("error")
    error = (err.get("code") or err.get("type") or "error") if isinstance(err, dict) else err
    return (data.get("stats") or {}).get("models"), error


def money(x: float) -> str:
    return f"${x:,.2f}"


def send_alert(root: Path, text: str) -> bool:
    if os.environ.get("SWITCHBOARD_GEMINI_ALERTS", "").lower() == "off":
        return False
    script = root / "system" / "scripts" / "owner_tabs.py"
    try:
        raw = subprocess.run([sys.executable, str(script), "cos-target"], capture_output=True, text=True,
                             timeout=30).stdout.strip()
        try:
            ref = json.loads(raw).get("ref") or ""
        except (ValueError, AttributeError):
            ref = raw
        if not ref:
            return False
        sent = subprocess.run([sys.executable, str(script), "message", "--ref", ref, "--from", "switchboard Gemini budget",
                               "--text", text, "--park-on-fail"], capture_output=True, text=True, timeout=60)
        return sent.returncode in (0, 4)
    except (OSError, subprocess.SubprocessError):
        return False


def refuse(root: Path, path: Path, rows: list[dict], cfg: dict | None, model: str, task: str, reason: str,
           when: datetime) -> int:
    row = {"ts": when.isoformat(timespec="seconds"), "kind": "refuse", "model": model, "task_id": task,
           "reason": reason}
    recent = [r for r in rows if r.get("kind") == "alert" and r.get("level") == "refused"
              and r.get("reason") == reason
              and (when - datetime.fromisoformat(r["ts"])).total_seconds() < REFUSAL_ALERT_GAP_S]
    append(path, row)
    if not recent:
        spent = summarize(rows, f"{when:%Y-%m-%d}")
        cap = cfg["monthly_cap_usd"] if cfg else 0
        who = f" for {task}" if task else ""
        text = (f"🚨 Gemini budget: refused a {model or 'Gemini'} call{who}. {reason} "
                f"This month so far: {money(spent['spent_usd'])} spent, {money(spent['reserved_usd'])} reserved, "
                f"cap {money(cap)} (system/config/gemini-budget.json).")
        append(path, {"ts": row["ts"], "kind": "alert", "level": "refused", "reason": reason})
        PENDING_ALERTS.append(text)
    print(f"gemini-budget: refused. {reason}", file=sys.stderr)
    return EXIT_REFUSED


def cmd_check(args: argparse.Namespace) -> int:
    root = repo_root()
    when = now_pt()
    path = month_file(root, when)
    with Lock(ledger_dir(root)):
        rows = read_lines(path)
        try:
            cfg = load_config(root)
        except (OSError, ValueError) as exc:
            return refuse(root, path, rows, None, args.model, args.task_id, f"The budget config is unreadable: {exc}.", when)
        prices = cfg["pricing_usd_per_million_tokens"]
        if not args.model:
            return refuse(root, path, rows, cfg, "", args.task_id,
                          "No model was named. Pass -m with a priced model, for example -m gemini-4-hydrogen.", when)
        denied = denied_reason(args.model, cfg)
        if denied:
            return refuse(root, path, rows, cfg, args.model, args.task_id, denied, when)
        if args.model not in prices:
            return refuse(root, path, rows, cfg, args.model, args.task_id,
                          f"{args.model} has no price in gemini-budget.json, so its cost cannot be capped.", when)
        today = f"{when:%Y-%m-%d}"
        s = summarize(rows, today)
        cap, per_call, limit = cfg["monthly_cap_usd"], cfg["per_call_max_usd"], int(cfg["daily_call_limit"])
        if s["calls_today"] >= limit:
            return refuse(root, path, rows, cfg, args.model, args.task_id,
                          f"Today's limit of {limit} keyed calls is used up.", when)
        if s["spent_usd"] + s["reserved_usd"] + per_call > cap:
            return refuse(root, path, rows, cfg, args.model, args.task_id,
                          f"The next call could pass the {money(cap)} monthly cap "
                          f"({money(s['spent_usd'] + s['reserved_usd'])} used or reserved, up to {money(per_call)} a call).",
                          when)
        prompt_cost = (args.prompt_chars / CHARS_PER_TOKEN) * float(prices[args.model]["input"]) / 1_000_000
        if prompt_cost > per_call:
            return refuse(root, path, rows, cfg, args.model, args.task_id,
                          f"The prompt alone would cost about {money(prompt_cost)}, over the {money(per_call)} per-call ceiling.",
                          when)
        rid = uuid.uuid4().hex[:12]
        append(path, {"ts": when.isoformat(timespec="seconds"), "kind": "reserve", "id": rid, "day": today,
                      "model": args.model, "reserved_usd": per_call, "task_id": args.task_id})
    print(rid)
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    root = repo_root()
    when = now_pt()
    cfg = load_config(root)
    prices = cfg["pricing_usd_per_million_tokens"]
    stats, api_error = read_result(args.result)
    zero = {"input": 0, "cached": 0, "output": 0}
    if stats:
        cost, tokens, unpriced = price(stats, prices)
        source = "stats"
    elif args.exit_code in NO_REQUEST_EXITS:
        cost, tokens, unpriced, source = 0.0, zero, [], "no-request"
    elif api_error is not None:
        # The API refused the request (quota, auth, bad request) and reported no usage: nothing billed.
        cost, tokens, unpriced, source = 0.0, zero, [], f"api-error-{api_error}"
    else:
        cost, tokens, unpriced, source = float(cfg["per_call_max_usd"]), None, [], "no-stats-charged-ceiling"
    with Lock(ledger_dir(root)):
        # The reservation may sit in last month's file when a call crosses midnight on the 1st.
        path = month_file(root, when)
        rows = read_lines(path)
        if not any(r.get("kind") == "reserve" and r.get("id") == args.reservation for r in rows):
            year, month = (when.year - 1, 12) if when.month == 1 else (when.year, when.month - 1)
            prev_path = month_file(root, datetime(year, month, 1, tzinfo=PT))
            if any(r.get("kind") == "reserve" and r.get("id") == args.reservation for r in read_lines(prev_path)):
                path, rows = prev_path, read_lines(prev_path)
        before = summarize(rows, f"{when:%Y-%m-%d}")
        row = {"ts": when.isoformat(timespec="seconds"), "kind": "settle", "id": args.reservation,
               "model": args.model, "tokens": tokens, "cost_usd": round(cost, 6), "priced_from": source,
               "exit_code": args.exit_code, "task_id": args.task_id}
        if unpriced:
            row["unpriced_models"] = unpriced
        append(path, row)
        rows.append(row)
        after = summarize(rows, f"{when:%Y-%m-%d}")
        cap = cfg["monthly_cap_usd"]
        alerted = {r.get("level") for r in rows if r.get("kind") == "alert"}
        used_before = before["spent_usd"]
        used_after = after["spent_usd"]
        notes = []
        for t in sorted(cfg.get("alert_thresholds") or []):
            level = f"{int(round(t * 100))}%"
            if used_before < t * cap <= used_after and level not in alerted:
                notes.append((level, f"⚠️ Gemini budget: switchboard has used {money(used_after)} of its {money(cap)} monthly cap "
                                     f"({level}) on the paid Gemini key. Calls stop before the cap; change "
                                     f"monthly_cap_usd in system/config/gemini-budget.json to adjust."))
        if cost > float(cfg["per_call_max_usd"]):
            notes.append(("overrun", f"🚨 Gemini budget: one {args.model} call cost {money(cost)}, over the "
                                     f"{money(cfg['per_call_max_usd'])} per-call ceiling. Month so far {money(used_after)} of {money(cap)}."))
        for level, text in notes:
            append(path, {"ts": row["ts"], "kind": "alert", "level": level})
            PENDING_ALERTS.append(text)
    print(f"gemini-budget: {args.model} call cost {money(cost)}; month {money(used_after)} of {money(cap)}.",
          file=sys.stderr)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    root = repo_root()
    when = now_pt()
    cfg = load_config(root)
    s = summarize(read_lines(month_file(root, when)), f"{when:%Y-%m-%d}")
    if args.line:
        print(f"budget: {when:%Y-%m} spent {money(s['spent_usd'])} of {money(cfg['monthly_cap_usd'])}, "
              f"{s['open_reservations']} open, {s['calls_today']} of {cfg['daily_call_limit']} calls today")
        return 0
    print(json.dumps({"month": f"{when:%Y-%m}", "cap_usd": cfg["monthly_cap_usd"],
                      "per_call_max_usd": cfg["per_call_max_usd"], "daily_call_limit": cfg["daily_call_limit"],
                      **{k: round(v, 4) if isinstance(v, float) else v for k, v in s.items()},
                      "ledger": str(month_file(root, when))}, indent=2))
    return 0


def cmd_deny_check(args: argparse.Namespace) -> int:
    """The model the CLI would run, in its own order: -m, then GEMINI_MODEL, then settings.json model.name."""
    model = args.model or args.env_model or settings_model(args.settings)
    try:
        cfg = raw_config(repo_root())
    except Exception:
        cfg = {}  # the built-in floor still applies
    reason = denied_reason(model, cfg)
    if reason:
        print(f"gemini-run: refused before any call. {reason}", file=sys.stderr)
        return EXIT_REFUSED
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--model", default="")
    c.add_argument("--prompt-chars", type=int, default=0)
    c.add_argument("--task-id", default=os.environ.get("SWITCHBOARD_TASK_ID", ""))
    r = sub.add_parser("record")
    r.add_argument("--reservation", required=True)
    r.add_argument("--model", default="")
    r.add_argument("--result", required=True)
    r.add_argument("--exit-code", type=int, required=True)
    r.add_argument("--task-id", default=os.environ.get("SWITCHBOARD_TASK_ID", ""))
    d = sub.add_parser("deny-check")
    d.add_argument("--model", default="")
    d.add_argument("--env-model", default="", help="GEMINI_MODEL, used when --model is empty")
    d.add_argument("--settings", default="", help="the CLI's settings.json, for model.name when neither is set")
    st = sub.add_parser("status")
    st.add_argument("--line", action="store_true", help="one line for gemini-run.sh doctor")
    args = ap.parse_args(argv)
    PENDING_ALERTS.clear()
    try:
        return {"check": cmd_check, "record": cmd_record, "status": cmd_status,
                "deny-check": cmd_deny_check}[args.cmd](args)
    except Exception as exc:  # fail closed: a broken budget or deny check never lets a call through
        print(f"gemini-budget: {args.cmd} failed: {exc}", file=sys.stderr)
        return EXIT_REFUSED if args.cmd in ("check", "deny-check") else 1
    finally:
        if PENDING_ALERTS:
            try:
                root = repo_root()
            except Exception:
                root = None
            for text in PENDING_ALERTS:
                if root is None or not send_alert(root, text):
                    print(f"gemini-budget: alert not delivered to CoS: {text}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())

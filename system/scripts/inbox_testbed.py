#!/usr/bin/env python3
"""inbox_testbed.py: a sandboxed Switchboard Inbox with a matrix of test cards, for a phone, tablet or emulator.

A way to try the Inbox and the companion app with invented cards. The test cards must never reach a real worker,
CoS, or a paired phone. So this runs the worktree's own inbox_server.py on a
separate port (9795, or INBOX_TESTBED_PORT) under SWITCHBOARD_TEST_SANDBOX=1 and INBOX_DRY_RUN=1, on its own ledger, feed, to-do list, state and
pairing, all in a scratch folder. The companion app's debug build (built with -PsbSandbox=true) reaches it on a device or emulator over
`adb reverse tcp:9795 tcp:9795`. Every card starts "Switchboard test" and uses invented content and test task ids
(rt-5b00000000xx and the demo fixture's rt-aaaa...).

  build <dir>             write the testbed (ledger, feed, to-dos, empty CoS transcript, a pairing code) and print
                          the debug app's pair link
  serve <dir> [--port N]  run the sandboxed server in the foreground
  step <dir> <name>       a lifecycle step: cos-answer, end-task, steer-open, vanish, many, restore
  check <dir>             build the view in-process and print each card's section, and any rule problem

Never run against the live state: every path is inside <dir>, and the server refuses the live port anyway.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent   # this file sits next to inbox_server.py
FIX = SCRIPTS / "fixtures"
FIX_NOW = datetime(2026, 12, 9, 2, 45, tzinfo=timezone.utc)
PORT = int(os.environ.get("INBOX_TESTBED_PORT") or 9795)
P = "Switchboard test: "
TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def now() -> datetime:
    return datetime.now(timezone.utc)


def shift(obj, delta: timedelta):
    """Every ISO timestamp in a fixture, moved so the fixture's "now" is the real now."""
    if isinstance(obj, dict):
        return {k: shift(v, delta) for k, v in obj.items()}
    if isinstance(obj, list):
        return [shift(v, delta) for v in obj]
    if isinstance(obj, str) and TS.match(obj):
        return iso(datetime.fromisoformat(obj.replace("Z", "+00:00")) + delta)
    return obj


def tagged(text: str) -> str:
    return text if not text or text.startswith("Switchboard test") else P + text


def tag_all(obj, fields=("summary", "question", "title", "report_markdown", "step")):
    if isinstance(obj, dict):
        return {k: (tagged(v) if k in fields and isinstance(v, str) else tag_all(v, fields)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [tag_all(v, fields) for v in obj]
    return obj


def q(qid: str, asked: datetime, summary: str, options: list[str], default: str, **extra) -> dict:
    out = {"id": qid, "asked_at": iso(asked), "answered": False, "delivered": True, "summary": tagged(summary),
           "question": tagged(summary + ". Invented for the Inbox test pass; nothing here is real."),
           "options": options, "default": default}
    out.update(extra)
    return out


def task(n: int, status: str, ws: str, at: datetime, questions: list[dict], **extra) -> dict:
    out = {"id": f"rt-5b00000000{n:02d}", "attempt_id": f"rt-5b00000000{n:02d}.a1.000001", "status": status,
           "workstream": ws, "created_at": iso(at - timedelta(minutes=30)), "updated_at": iso(at),
           "summary": tagged(extra.pop("summary", "working on it")), "worker_questions": questions}
    if status in ("done", "failed", "cancelled"):
        out["finished_at"] = iso(at)
    out.update(extra)
    return out


def build(d: Path) -> None:
    t = now()
    delta = t - FIX_NOW
    d.mkdir(parents=True, exist_ok=True)
    ledger = tag_all(shift(json.loads((FIX / "inbox-demo-ledger.json").read_text(encoding="utf-8")), delta))
    feed = tag_all(shift(json.loads((FIX / "inbox-demo-feed.json").read_text(encoding="utf-8")), delta))
    long_q = ("Switchboard test: a long question with **bold**, a list and a link. The worker compared three venues "
              "for the invented offsite:\n\n1. **Harbour hall**: seats 40, has a projector\n2. **Garden room**: "
              "seats 25, quiet\n3. **Roof deck**: seats 60, weather risk\n\n- All three hold the date until Friday\n"
              "- See [the venue sheet](https://example.com/venues)\n\n" + "More detail. " * 40 + " 🎉🌿🚲")
    extra = [
        task(1, "active", "switchboard-test", t - timedelta(minutes=5), [q(
            "q1", t - timedelta(minutes=5), "Switchboard test: pick the invented tea (2 options)",
            ["Green tea: lighter", "Black tea: stronger"], "(a) Green tea: lighter")]),
        task(2, "active", "switchboard-test", t - timedelta(minutes=9), [q(
            "q1", t - timedelta(minutes=9), "Switchboard test: pick the invented venue (3 options, long text)",
            ["Harbour hall: seats 40", "Garden room: seats 25", "Roof deck: seats 60"],
            "(b) Garden room: seats 25", question=long_q)]),
        task(3, "active", "switchboard-test", t - timedelta(minutes=20), [q(
            "q1", t - timedelta(minutes=20), "Switchboard test: the worker continues on its default",
            ["Blue: the first colour", "Red: the second colour"], "(a) Blue: the first colour",
            answered=True, answered_at=iso(t - timedelta(minutes=15)),
            answer="Heads-up from CoS: Switchboard test, an unrelated note to this task")],
            delivered_steers=[{"origin": "cos", "text": "Heads-up from CoS: Switchboard test, an unrelated note",
                               "delivered_at": iso(t - timedelta(minutes=15))}]),
        task(4, "active", "switchboard-test", t - timedelta(minutes=12), [q(
            "q1", t - timedelta(minutes=12), "Switchboard test: click your example.test login in the password manager",
            ["Signed in: you clicked the saved login", "Not now: the worker skips the sign-in"],
            "(b) Not now: the worker skips the sign-in")]),
        task(5, "active", "switchboard-test", t - timedelta(minutes=3), [q(
            "q1", t - timedelta(minutes=3), "Switchboard test: type the sign-in code for example.test",
            ["Code sent: you typed it", "No code: the worker stops the sign-in"], "(b) No code: the worker stops",
            code={"site": "example.test", "expires_at": iso(t + timedelta(minutes=10))})]),
        task(6, "done", "switchboard-test", t - timedelta(hours=14), [q(
            "q1", t - timedelta(hours=15), "Switchboard test: a finished task's ask past the 12 h fold",
            ["Keep: the worker keeps it", "Drop: the worker drops it"], "(a) Keep")],
            summary="Switchboard test: finished. Follow-up: the owner picks keep or drop (q1)."),
        task(7, "active", "switchboard-test-two", t - timedelta(minutes=7), [
            q("q1", t - timedelta(minutes=40), "Switchboard test: first question of a two-question task",
              ["Yes: go ahead", "No: wait"], "(a) Yes: go ahead", answered=True,
              answered_at=iso(t - timedelta(minutes=30)), answer="Answer to your question: (a) Yes: go ahead"),
            q("q2", t - timedelta(minutes=7), "Switchboard test: second question of the same task",
              ["Left: the left path", "Right: the right path"], "(a) Left: the left path")],
            delivered_steers=[{"origin": "cos", "text": "Answer to your question: (a) Yes: go ahead",
                               "delivered_at": iso(t - timedelta(minutes=30))}]),
    ]
    ledger["tasks"] += extra
    feed.setdefault("for_review", [])
    for n, title, summary in (
            (8, "Switchboard test: short report", "Switchboard test: done. One line."),
            (9, "Switchboard test: long report", "Switchboard test: **Done.** The invented checklist ran.\n\n"
                                                 "- Step one passed\n- Step two passed\n- [The note](https://example.com/n)\n\n"
                                                 + "Detail sentence. " * 30)):
        rid = f"rt-5b00000000{n:02d}"
        ledger["tasks"].append(task(n, "done", "switchboard-test", t - timedelta(minutes=n), [], summary=summary))
        feed["for_review"].append({"id": f"task:{rid}", "task_id": rid, "kind": "report", "status": "done",
                                   "workstream": "switchboard-test", "updated_at": iso(t - timedelta(minutes=n)),
                                   "title": title, "summary": summary,
                                   "links": [{"label": "Note: test", "url": "https://example.com/note"}]})
    todo_items = [
        {"id": "sbt-p0", "title": "Switchboard test: P0 sign the invented form", "status": "open", "priority": "P0",
         "due": (t - timedelta(hours=8)).date().isoformat(), "requires_user": True, "source": "manual"},
        {"id": "sbt-over", "title": "Switchboard test: overdue, book the invented bus", "status": "open",
         "priority": "P1", "due": (t - timedelta(days=2)).date().isoformat(), "requires_user": True, "source": "manual",
         "context": "Physical-world step: invented."},
        {"id": "sbt-today", "title": "Switchboard test: restart the invented backup and click Continue",
         "status": "open", "priority": "P1", "due": (t - timedelta(hours=8)).date().isoformat(),
         "requires_user": True, "source": "manual"},
        {"id": "sbt-later", "title": "Switchboard test: buy an invented SIM", "status": "open", "priority": "P2",
         "due": (t + timedelta(days=9)).date().isoformat(), "requires_user": True, "source": "manual"},
        {"id": "sbt-switchboard", "title": "Switchboard test: switchboard does this itself (must not show)", "status": "open",
         "priority": "P1", "requires_user": False, "source": "worker"},
    ]
    (d / "ledger.json").write_text(json.dumps(ledger, indent=1), encoding="utf-8")
    (d / "feed.json").write_text(json.dumps(feed, indent=1), encoding="utf-8")
    (d / "todo.json").write_text(json.dumps({"items": todo_items}, indent=1), encoding="utf-8")
    (d / "actions.json").write_text("{}", encoding="utf-8")
    (d / "cos.jsonl").write_text("", encoding="utf-8")
    (d / "state").mkdir(exist_ok=True)
    (d / "private").mkdir(exist_ok=True)
    (d / "original-ledger.json").write_text(json.dumps(ledger, indent=1), encoding="utf-8")
    code = pairing(d)
    print(json.dumps({"dir": str(d), "tasks": len(ledger["tasks"]), "todos": len(todo_items),
                      "pair": f"{'pm' + 'osinbox'}://pair?host=127.0.0.1&port={PORT}&code={code}"}))


def env(d: Path, port: int = PORT) -> dict:
    e = dict(os.environ)
    e.update(SWITCHBOARD_TEST_SANDBOX="1", INBOX_DRY_RUN="1", PHONE_SEND_DRY="1", INBOX_NO_FEED_REBUILD="1",
             INBOX_HOST="127.0.0.1", INBOX_TS_PORT=str(port), INBOX_TEST_HTTP="1",
             RUNNING_TASKS_FILE=str(d / "ledger.json"), INBOX_FEED_FILE=str(d / "feed.json"),
             COS_REVIEW_ACTIONS_FILE=str(d / "actions.json"), INBOX_STATE_DIR=str(d / "state"),
             INBOX_PRIVATE_DIR=str(d / "private"), SWITCHBOARD_OWNER_REMINDERS_TODO=str(d / "todo.json"),
             SWITCHBOARD_OWNER_REMINDERS_STATE=str(d / "reminders.json"), PHONE_COS_TRANSCRIPT=str(d / "cos.jsonl"),
             PHONE_TRANSCRIPT_DIR=str(d / "transcripts"), PHONE_AGENT_STATE_FILE=str(d / "agents.json"),
             PHONE_WORKSPACES_FILE=str(d / "workspaces.json"), PHONE_COS_SESSION="switchboard-test",
             PHONE_NO_GIT="1", PHONE_ROOT=str(d), SWITCHBOARD_INBOX_STALL_GUARD="off", SWITCHBOARD_APP_PUSH_ROOT=str(d / "push"),
             SWITCHBOARD_WORKTREES_DIR=str(d / "worktrees"), INBOX_REMINDERS="off")
    return e


def pairing(d: Path) -> str:
    """A one-time pairing code for the sandbox only (its own private folder), never the live server's."""
    out = subprocess.run([sys.executable, "-c", (
        "import secrets, sys, inbox_server as s, inbox\n"
        "from datetime import datetime, timedelta, timezone\n"
        "code = ''.join(secrets.choice(s.CODE_ALPHABET) for _ in range(8))\n"
        "exp = datetime.now(timezone.utc) + timedelta(minutes=s.CODE_MINUTES)\n"
        "s._write('pairing.json', {'hash': s._hash(code), 'expires_at': inbox.iso(exp), 'attempts': 0,"
        " 'label': s.DEVICE_LABELS[-1]})\n"
        "print(code)\n")], capture_output=True, text=True, cwd=SCRIPTS, env=env(d), timeout=60)
    if out.returncode:
        raise SystemExit(out.stderr[-800:])
    return out.stdout.strip().splitlines()[-1]


def serve(d: Path, port: int) -> int:
    return subprocess.call([sys.executable, str(SCRIPTS / "inbox_server.py"), "serve", "--port", str(port)],
                           cwd=SCRIPTS, env=env(d, port))


def edit_ledger(d: Path, fn) -> None:
    path = d / "ledger.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


def find(data: dict, n: int) -> dict:
    return next(x for x in data["tasks"] if x["id"] == f"rt-5b00000000{n:02d}")


def step(d: Path, name: str) -> None:
    t = iso(now())
    if name == "cos-answer":       # T1 answered in CoS with (b)
        text = "Answer to your question: (b) Black tea: stronger"

        def fn(data):
            x = find(data, 1)
            x["worker_questions"][0].update(answered=True, answered_at=t, answer=text)
            x.setdefault("delivered_steers", []).append({"origin": "cos", "text": text, "delivered_at": t})
        edit_ledger(d, fn)
    elif name == "end-task":       # T3 (going with default) and T4 (open) end
        def fn(data):
            for n in (3, 4):
                find(data, n).update(status="done", finished_at=t, updated_at=t,
                                     summary="Switchboard test: finished on its default.")
        edit_ledger(d, fn)
    elif name == "steer-open":     # an unrelated steer reaches T2 while its question is open
        def fn(data):
            x = find(data, 2)
            x["worker_questions"][0].update(answered=True, answered_at=t,
                                            answer="Heads-up from CoS: Switchboard test, unrelated while open")
            x.setdefault("delivered_steers", []).append({"origin": "cos", "text": "Heads-up from CoS: Switchboard "
                                                         "test, unrelated while open", "delivered_at": t})
        edit_ledger(d, fn)
    elif name == "vanish":         # T5's question disappears with no answer (the rule's repair must catch it)
        edit_ledger(d, lambda data: find(data, 5).update(worker_questions=[]))
    elif name == "vanish-burst":   # two burst questions vanish together: kept, alerted, and one phone push only
        def fn(data):
            for n in (25, 26):
                find(data, n).update(worker_questions=[])
        edit_ledger(d, fn)
    elif name == "many":           # ten questions arrive at once
        def fn(data):
            base = now()
            for n in range(20, 30):
                data["tasks"].append(task(n, "active", "switchboard-test-many", base, [q(
                    "q1", base - timedelta(seconds=n), f"Switchboard test: burst question {n - 19} of 10",
                    ["Up: the first way", "Down: the second way"], "(a) Up: the first way")]))
        edit_ledger(d, fn)
    elif name == "restore":
        (d / "ledger.json").write_text((d / "original-ledger.json").read_text(encoding="utf-8"), encoding="utf-8")
    else:
        raise SystemExit(f"unknown step {name}")
    print(json.dumps({"step": name, "at": t}))


def check(d: Path) -> None:
    code = ("import json, inbox_server as s, inbox_cards as c\n"
            "v = s.inbox_view()\n"
            "out = {sec: [(i['key'], (i.get('situation') or i.get('title') or '')[:60]) for i in v[name]]"
            " for sec, name in c.VIEW_LISTS.items()}\n"
            "print(json.dumps({'counts': v['counts'], 'problems': c.check(v), 'cards': out}, indent=1))\n")
    subprocess.call([sys.executable, "-c", code], cwd=SCRIPTS, env=env(d))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("build", "serve", "check"):
        p = sub.add_parser(name)
        p.add_argument("dir")
        if name == "serve":
            p.add_argument("--port", type=int, default=PORT)
    p = sub.add_parser("step")
    p.add_argument("dir")
    p.add_argument("name")
    a = ap.parse_args()
    d = Path(a.dir).resolve()
    if a.cmd == "build":
        build(d)
    elif a.cmd == "serve":
        return serve(d, a.port)
    elif a.cmd == "step":
        step(d, a.name)
    else:
        check(d)
    return 0


if __name__ == "__main__":
    sys.exit(main())

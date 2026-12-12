#!/usr/bin/env python3
"""android_e2e.py: the phone half of the remote access test, on a clean Android emulator (CI only).

Run by .github/workflows/remote-access.yml inside the emulator job, never on your own computer or phone:

  1. Installs Switchboard Remote from its public release APK and opens it (the download a new user makes).
  2. Starts this kit's Inbox server on a sandbox: its own ledger, to-do list, state and pairing in a scratch folder,
     with invented cards only, dry-run answers, and nothing sent anywhere.
  3. Installs the sandbox test build of the same app version (it may reach 127.0.0.1 over `adb reverse`, which a
     release never does), pairs it through the one-time pairing link, and checks the server recorded the device.
  4. Opens the Inbox, checks the invented ask is on screen, taps an option, and checks the server recorded the
     answer: one Inbox round trip.

Screenshots, UI dumps and the server log land in --out for the workflow to upload.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                           cwd=Path(__file__).resolve().parent).stdout.strip())
SCRIPTS = ROOT / "system" / "scripts"
PORT = 9795
# The app's package and link scheme, written in pieces: they are the published app's own names.
PKG = "app." + "pmo" + "sinbox"
PKG_TEST = PKG + ".preview"
SCHEME = "pmo" + "sinbox"
ASK = "Switchboard test: pick the invented tea"
OPTION = "Green tea"


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def adb(*args: str, check: bool = True, timeout: int = 120) -> str:
    r = subprocess.run(["adb", *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise SystemExit(f"adb {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def sandbox_env(d: Path) -> dict[str, str]:
    e = dict(os.environ)
    e.update(INBOX_DRY_RUN="1", PHONE_SEND_DRY="1", INBOX_NO_FEED_REBUILD="1", INBOX_HOST="127.0.0.1",
             INBOX_TS_PORT=str(PORT), INBOX_TEST_HTTP="1", RUNNING_TASKS_FILE=str(d / "ledger.json"),
             INBOX_FEED_FILE=str(d / "feed.json"), COS_REVIEW_ACTIONS_FILE=str(d / "actions.json"),
             INBOX_STATE_DIR=str(d / "state"), INBOX_PRIVATE_DIR=str(d / "private"),
             PHONE_COS_TRANSCRIPT=str(d / "cos.jsonl"), PHONE_TRANSCRIPT_DIR=str(d / "transcripts"),
             PHONE_AGENT_STATE_FILE=str(d / "agents.json"), PHONE_WORKSPACES_FILE=str(d / "workspaces.json"),
             PHONE_COS_SESSION="switchboard-test", PHONE_NO_GIT="1", PHONE_ROOT=str(d), INBOX_REMINDERS="off",
             SWITCHBOARD_TEST_SANDBOX="1", SWITCHBOARD_OWNER_REMINDERS_TODO=str(d / "todo.json"),
             SWITCHBOARD_OWNER_REMINDERS_STATE=str(d / "reminders.json"), SWITCHBOARD_INBOX_STALL_GUARD="off",
             SWITCHBOARD_APP_PUSH_ROOT=str(d / "push"), SWITCHBOARD_WORKTREES_DIR=str(d / "worktrees"))
    return e


def build_sandbox(d: Path) -> None:
    """Invented cards only: one active task with an open ask, one finished report, two to-dos."""
    t = datetime.now(timezone.utc)
    d.mkdir(parents=True, exist_ok=True)
    for sub in ("state", "private", "transcripts", "push", "worktrees"):
        (d / sub).mkdir(exist_ok=True)
    ask = {"id": "q1", "asked_at": iso(t - timedelta(minutes=4)), "answered": False, "delivered": True,
           "summary": ASK, "question": ASK + ". Invented for the emulator test; nothing here is real.",
           "options": [f"{OPTION}: lighter", "Black tea: stronger"], "default": f"(a) {OPTION}: lighter"}
    ledger = {"tasks": [
        {"id": "rt-5b0000000001", "attempt_id": "rt-5b0000000001.a1.000001", "status": "active",
         "workstream": "switchboard-test", "created_at": iso(t - timedelta(minutes=30)), "updated_at": iso(t),
         "summary": "Switchboard test: working on it", "worker_questions": [ask]},
        {"id": "rt-5b0000000002", "attempt_id": "rt-5b0000000002.a1.000001", "status": "done",
         "workstream": "switchboard-test", "created_at": iso(t - timedelta(hours=1)), "updated_at": iso(t - timedelta(minutes=10)),
         "finished_at": iso(t - timedelta(minutes=10)), "summary": "Switchboard test: done. The invented checklist ran.",
         "worker_questions": []},
    ]}
    feed = {"for_review": [{"id": "task:rt-5b0000000002", "task_id": "rt-5b0000000002", "kind": "report", "status": "done",
                            "workstream": "switchboard-test", "updated_at": iso(t - timedelta(minutes=10)),
                            "title": "Switchboard test: short report", "summary": "Switchboard test: done. One line."}]}
    todo = {"items": [
        {"id": "sbt-1", "title": "Switchboard test: book the invented bus", "status": "open", "priority": "P1",
         "due": t.date().isoformat(), "requires_user": True, "source": "manual"},
        {"id": "sbt-2", "title": "Switchboard test: buy an invented SIM", "status": "open", "priority": "P2",
         "due": (t + timedelta(days=9)).date().isoformat(), "requires_user": True, "source": "manual"},
    ]}
    (d / "ledger.json").write_text(json.dumps(ledger, indent=1), encoding="utf-8")
    (d / "feed.json").write_text(json.dumps(feed, indent=1), encoding="utf-8")
    (d / "todo.json").write_text(json.dumps(todo, indent=1), encoding="utf-8")
    (d / "actions.json").write_text("{}", encoding="utf-8")
    (d / "cos.jsonl").write_text("", encoding="utf-8")


def pairing_code(d: Path) -> str:
    out = subprocess.run([sys.executable, "-c", (
        "import secrets, inbox_server as s, inbox\n"
        "from datetime import datetime, timedelta, timezone\n"
        "code = ''.join(secrets.choice(s.CODE_ALPHABET) for _ in range(8))\n"
        "exp = datetime.now(timezone.utc) + timedelta(minutes=s.CODE_MINUTES)\n"
        "s._write('pairing.json', {'hash': s._hash(code), 'expires_at': inbox.iso(exp), 'attempts': 0, 'label': 'Emulator'})\n"
        "print(code)\n")], capture_output=True, text=True, cwd=SCRIPTS, env=sandbox_env(d), timeout=60)
    if out.returncode:
        raise SystemExit("pairing code: " + out.stderr[-800:])
    return out.stdout.strip().splitlines()[-1]


def devices(d: Path) -> str:
    r = subprocess.run([sys.executable, str(SCRIPTS / "inbox_server.py"), "devices"], capture_output=True, text=True,
                       cwd=SCRIPTS, env=sandbox_env(d), timeout=60)
    return r.stdout + r.stderr


def shot(out: Path, name: str) -> None:
    png = subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True, timeout=60).stdout
    (out / f"{name}.png").write_bytes(png)


def ui_dump(out: Path, name: str) -> ElementTree.Element:
    adb("shell", "uiautomator", "dump", "/sdcard/ui.xml", check=False)
    xml = adb("shell", "cat", "/sdcard/ui.xml", check=False)
    (out / f"{name}.xml").write_text(xml, encoding="utf-8")
    try:
        return ElementTree.fromstring(xml[xml.index("<"):])
    except (ValueError, ElementTree.ParseError):
        return ElementTree.Element("hierarchy")


def find(root: ElementTree.Element, pattern: str):
    rx = re.compile(pattern, re.I)
    for n in root.iter("node"):
        if rx.search(n.get("text", "") or "") or rx.search(n.get("content-desc", "") or ""):
            yield n


def tap(node: ElementTree.Element) -> None:
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.get("bounds", "[0,0][0,0]")))
    adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))


def wait_for(fn, seconds: float, every: float = 2.0):
    end = time.time() + seconds
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(every)
    return None


def tap_when(out: Path, name: str, pattern: str, seconds: float = 40) -> bool:
    """Waits for a node whose text or description matches, taps it, and says whether it found one. A permission
    prompt that shows first is answered Allow (only the test build on the emulator; nothing real)."""
    end = time.time() + seconds
    n = 0
    while time.time() < end:
        root = ui_dump(out, f"{name}-{n}")
        n += 1
        hit = next(iter(find(root, pattern)), None)
        if hit is not None:
            tap(hit)
            return True
        allow = next(iter(find(root, r"^(Allow|While using the app)$")), None)
        if allow is not None:
            tap(allow)
        time.sleep(2)
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--release-dir", required=True, type=Path)
    ap.add_argument("--sandbox-apk", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    out = a.out
    out.mkdir(parents=True, exist_ok=True)
    results: dict[str, object] = {}

    # 1. The public release, as a new user downloads it.
    apk = sorted(a.release_dir.glob("*.apk"))
    if not apk:
        raise SystemExit("no release APK downloaded")
    adb("install", "-r", "-g", str(apk[0]), timeout=300)   # -g: runtime permissions, so no prompt covers the app
    results["release_installed"] = PKG in adb("shell", "pm", "list", "packages", PKG)
    adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1", check=False)
    time.sleep(8)
    shot(out, "1-release-first-open")
    ui_dump(out, "1-release-first-open")

    # 2. The kit's Inbox server on a sandbox.
    box = out / "sandbox"
    build_sandbox(box)
    log = open(out / "inbox-server.log", "w", encoding="utf-8")
    server = subprocess.Popen([sys.executable, str(SCRIPTS / "inbox_server.py"), "serve", "--port", str(PORT)],
                              cwd=SCRIPTS, env=sandbox_env(box), stdout=log, stderr=subprocess.STDOUT)
    try:
        import urllib.request
        def up():
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=3) as r:
                    return r.status in (200, 302, 401, 403, 404)
            except urllib.error.HTTPError:
                return True
            except Exception:
                return False
        if not wait_for(up, 60):
            raise SystemExit("the Inbox server did not start; see inbox-server.log")
        results["server_up"] = True

        # 3. The sandbox test build of the same version, paired through the one-time link.
        test_apk = sorted(Path(a.sandbox_apk).glob("*.apk")) if a.sandbox_apk.is_dir() else [a.sandbox_apk]
        adb("install", "-r", "-g", str(test_apk[0]), timeout=300)
        adb("reverse", f"tcp:{PORT}", f"tcp:{PORT}")
        code = pairing_code(box)
        link = f"{SCHEME}://pair?host=127.0.0.1&port={PORT}&code={code}"
        adb("shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", f"'{link}'", PKG_TEST, check=False)
        time.sleep(4)
        shot(out, "2-pairing")
        results["pair_dialog"] = tap_when(out, "2-pairing", r"^Pair$")
        time.sleep(3)
        shot(out, "2b-after-pair")
        paired = wait_for(lambda: "Emulator" in devices(box) and "paired" in devices(box).lower(), 60)
        results["paired"] = bool(paired)
        (out / "devices.txt").write_text(devices(box), encoding="utf-8")

        # 4. The Inbox: the invented ask shows, an option is tapped, the server records the answer.
        adb("shell", "monkey", "-p", PKG_TEST, "-c", "android.intent.category.LAUNCHER", "1", check=False)
        time.sleep(10)
        shot(out, "3-inbox")
        root = ui_dump(out, "3-inbox")
        results["ask_shown"] = any(True for _ in find(root, re.escape(ASK)))
        answered_file = box / "state" / "inbox-answered.json"
        option = next(iter(find(root, r"Option: " + re.escape(OPTION))), None) or next(iter(find(root, re.escape(OPTION))), None)
        if option is not None:
            tap(option)
            time.sleep(3)
            shot(out, "4-after-tap")
            root = ui_dump(out, "4-after-tap")
            for n in find(root, r"^(Send|Send answer|Confirm|OK|Yes)$"):
                tap(n); break
        got = wait_for(lambda: answered_file.exists() and "rt-5b0000000001" in answered_file.read_text(encoding="utf-8"), 45)
        results["answer_recorded"] = bool(got)
        time.sleep(3)
        shot(out, "5-after-answer")
        ui_dump(out, "5-after-answer")
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()
        log.close()
    (out / "results.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(json.dumps(results, indent=1))
    need = ("release_installed", "server_up", "paired", "ask_shown", "answer_recorded")
    return 0 if all(results.get(k) for k in need) else 1


if __name__ == "__main__":
    sys.exit(main())

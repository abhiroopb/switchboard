#!/usr/bin/env python3
"""cos_dialog.py: a Claude Code dialog in the CoS pane reaches the phone as a card with its options as buttons.

A Claude Code dialog, such as "Teach auto mode about your environment?" (1. Yes / 2. Not now / 3. Don't show again),
can hold the CoS session until someone answers it at the laptop. No hook fires for it, so wmux never marked CoS
blocked, the phone saw nothing, and phone messages read as "unsent text" behind it.

So the laptop reads the CoS pane's screen itself:

- **Watch.** `start_watch()` (inbox_server at start) reads the CoS screen when CoS's transcript goes quiet after a
  change (a dialog comes up at the end of a turn or a tool call), every HELD_CHECK_S while a dialog is up, and
  otherwise once every IDLE_CHECK_S. Never while the transcript is being written. A read is the shim's read-screen
  (two wmux CLI calls: the workspace's surface, then the screen) plus a cached CoS tab lookup. Code review: reading
  every 20 s around the clock undid an earlier cost fix. `SWITCHBOARD_COS_DIALOG=off` stops it.
- **Parse.** A dialog is a block of options (one marked by `❯` or `>`), optionally numbered, directly above a footer
  that says "enter to confirm" or "esc to cancel", at the bottom of the screen. The question is the text just above.
- **Tell the phone.** A new dialog pushes once through app_push (the laptop's own push over Tailscale, never ntfy)
  and shows in the CoS tab (`cos_view()["dialog"]`) and in the Inbox (`inbox_items()`), each option a button.
- **Answer.** `answer(id, index)` re-reads the screen and refuses unless the same dialog is still up, moves the
  marker with arrow keys, checks it landed on the chosen option, presses Enter, and checks the dialog left. Nothing
  else can be typed through it, and a stale tap (the dialog changed or went) sends nothing.

State: <inbox private dir>/cos-dialog.json (outside Dropbox). Log lines name no option text.
Tests: system/scripts/test_cos_dialog.py

  cos_dialog.py check     one read now (prints JSON)
  cos_dialog.py parse     parse a screen dump on stdin
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

HELD_CHECK_S = 20     # a dialog is up: read often enough that its card leaves soon after it is answered
SETTLED_S = 3         # the transcript went quiet this long after a change: a turn or a tool call just ended
IDLE_CHECK_S = 60     # otherwise one read a minute, for a dialog that follows no transcript write
KEY_GAP_S = 0.25
SETTLE_S = 1.5
KILL_KEY = "SWITCHBOARD_COS_DIALOG"

FOOTER = re.compile(r"(?i)enter to (?:confirm|select|continue)|esc to (?:cancel|go back|close)")
RULE = re.compile(r"^\s*─{10,}")
MARK = re.compile(r"^(\s*)(❯|>|›)\s+(\S.*)$")
NUMBERED = re.compile(r"^\s*(?:(?:❯|>|›)\s+)?(\d{1,2})[.)]\s+(\S.*)$")
FOOTER_WINDOW = 3     # the footer is among the last few non-blank lines: a dialog sits at the bottom
MAX_OPTIONS = 9
# Security review: the owner approves from the phone with only what the card shows, so the card
# carries the whole dialog, from its top edge down, up to these caps. A dialog that does not fit is marked cut, and
# then only its "no" options can be pressed from the phone.
QUESTION_LINES = 40
QUESTION_CHARS = 2000
# Where the dialog's text starts: its top rule, or the conversation and status lines Claude Code draws above it.
TOP_EDGE = re.compile(r"^\s*(?:─{10,}|[●✻⏺]|⏵⏵)")
# Options a phone tap never presses: they keep a permission for good ("Yes, and don't ask again ...").
LASTING = re.compile(r"(?i)\b(?:don'?t|do not) ask again\b|\balways allow\b")
# Options that decline: the only ones a cut dialog can be answered with from the phone.
DECLINE = re.compile(r"(?i)^(?:no\b|not now\b|cancel\b|deny\b|skip\b|exit\b|don'?t show again\b|esc\b)")
IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
TAILNET_HOST = re.compile(r"(?i)\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net\b")


def _clean(line: str) -> str:
    return line.replace(" ", " ").rstrip()


def parse(screen: str) -> dict[str, Any] | None:
    """{"id", "question", "options": [label, ...], "cursor": index, "numbered": bool} for a dialog at the bottom of
    a screen dump, else None."""
    lines = [_clean(x) for x in (screen or "").split("\n")]
    filled = [i for i, x in enumerate(lines) if x.strip()]
    footer = next((i for i in reversed(filled[-FOOTER_WINDOW:]) if FOOTER.search(lines[i])), None)
    if footer is None:
        return None
    # A real dialog is the last thing drawn: a rule under the footer means the words sit in the composer or in
    # CoS's own text above it (security review: a typed report ending in "Esc to cancel" read as a dialog).
    if any(RULE.match(lines[i]) for i in filled if i > footer):
        return None
    # The option block: the non-blank lines just above the footer (one blank line may sit between).
    end = footer - 1
    while end >= 0 and not lines[end].strip():
        end -= 1
    if end < 0 or footer - end > 3:
        return None
    start = end
    while start - 1 >= 0 and lines[start - 1].strip() and not RULE.match(lines[start - 1]) \
            and end - start < 3 * MAX_OPTIONS:
        start -= 1
    block = list(range(start, end + 1))
    marked = [i for i in block if MARK.match(lines[i])]
    if len(marked) != 1:
        return None
    cursor_line = marked[0]
    numbered = NUMBERED.match(lines[cursor_line]) is not None
    options: list[str] = []
    cursor = -1
    first = None
    if numbered:
        # Options are "N. label" lines, numbered 1..n with nothing skipped; deeper-indented lines continue a label.
        expect = 1
        for i in block:
            m = NUMBERED.match(lines[i])
            if m and int(m.group(1)) == expect:
                options.append(m.group(2).strip())
                first = i if first is None else first
                if i == cursor_line:
                    cursor = expect - 1
                expect += 1
            elif options:
                options[-1] = f"{options[-1]} {lines[i].strip()}"
            # else: question text inside the block, above the first option
    else:
        # Unnumbered: the marked line sets the label column; every option starts there with only spaces before it.
        m = MARK.match(lines[cursor_line])
        col = len(lines[cursor_line]) - len(m.group(3))
        for i in block:
            line = lines[i]
            head, body = line[:col], line[col:]
            is_option = (i == cursor_line) or (not head.strip() and body[:1].strip() != "")
            if is_option:
                options.append(body.strip())
                first = i if first is None else first
                if i == cursor_line:
                    cursor = len(options) - 1
            elif options and not head.strip():
                options[-1] = f"{options[-1]} {line.strip()}"
            elif options:
                return None   # text in the margin after the options began: not a plain option list
    if not 2 <= len(options) <= MAX_OPTIONS or cursor < 0 or first is None:
        return None
    # The question: every line from the dialog's top edge down to the first option, so a long command shows whole.
    top = first - 1
    while top >= 0 and not TOP_EDGE.match(lines[top]):
        top -= 1
    cut = top < 0 or first - top - 1 > QUESTION_LINES
    q_lines: list[str] = []
    for i in range(max(top + 1, first - QUESTION_LINES) if cut and top >= 0 else top + 1, first):
        text = " ".join(lines[i].split())
        if text or (q_lines and q_lines[-1]):
            q_lines.append(text)
    question = "\n".join(q_lines).strip()
    if len(question) > QUESTION_CHARS:
        question, cut = question[:QUESTION_CHARS].rstrip() + " …", True
    options = [" ".join(o.split()) for o in options]
    if any(len(o) > 300 for o in options):
        options, cut = [o[:300] for o in options], True
    key = hashlib.sha1(json.dumps([question, options]).encode("utf-8")).hexdigest()[:12]
    return {"key": key, "question": question or "Claude Code is asking for a choice",
            "options": options, "cursor": cursor, "numbered": numbered, "cut": cut}


def phone_ok(dialog: dict[str, Any]) -> list[bool]:
    """Per option: True when a phone tap may press it. Never an option that keeps a permission for good; on a cut
    dialog, only the options that decline."""
    cut = bool(dialog.get("cut"))
    return [not LASTING.search(o) and (not cut or bool(DECLINE.match(o))) for o in dialog.get("options") or []]


def masked(text: str) -> str:
    """Pane text for the phone: keys, codes and identifier values masked (phone_console.phone_text), and IP
    addresses and tailnet host names too. Fails closed to phone_console's withheld line."""
    try:
        import phone_console  # noqa: PLC0415
        text = phone_console.phone_text(text, limit=QUESTION_CHARS + 200)
    except Exception:  # noqa: BLE001
        return "Hidden on the phone: the laptop could not check this text."
    return TAILNET_HOST.sub("[host hidden]", IPV4.sub("[address hidden]", text))


# --- reading and keying the CoS pane -----------------------------------------------------------------------------

def _run(args: list[str], timeout: float = 10.0):
    """The cmux CLI (the wmux shim on Windows), bounded. None when it could not run. Tests set COS_DIALOG_CMUX."""
    sandbox = os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1"
    forced = os.environ.get("COS_DIALOG_CMUX") if sandbox else None   # a test's fake pane, never outside the sandbox
    if sandbox and not forced:
        return None
    import bounded_run  # noqa: PLC0415
    if forced:
        argv = [sys.executable, forced]
    else:
        import owner_tabs  # noqa: PLC0415
        argv = owner_tabs._cmux_argv()
    how, proc = bounded_run.run_status([*argv, *args], timeout, env={**os.environ, "CMUX_QUIET": "1"})
    return proc if how == "ok" else None


def cos_ref(fresh: bool = False) -> str:
    """The CoS tab's ref. `fresh` for keys: never a cached read older than 20 s (phone_console.cos_target)."""
    try:
        import phone_console  # noqa: PLC0415
        return str(phone_console.cos_target(fresh=fresh).get("ref") or "")
    except Exception:  # noqa: BLE001
        return ""


def read_screen(ref: str) -> str | None:
    if not ref:
        return None
    proc = _run(["read-screen", "--workspace", ref, "--lines", "60"])
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout or ""


def send_key(ref: str, key: str) -> bool:
    proc = _run(["send-key", "--workspace", ref, key])
    return proc is not None and proc.returncode == 0


# --- state ---------------------------------------------------------------------------------------------------------

_lock = threading.Lock()
_answer_lock = threading.Lock()


def state_path() -> Path:
    import inbox_server  # noqa: PLC0415
    return inbox_server.private_dir() / "cos-dialog.json"


def _load() -> dict[str, Any]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict[str, Any]) -> None:
    import inbox  # noqa: PLC0415  write_json retries Windows' sharing error while a reader has the file open
    inbox.write_json(state_path(), data)


def _iso(moment: float | None = None) -> str:
    stamp = datetime.fromtimestamp(moment if moment is not None else time.time(), timezone.utc)
    return stamp.isoformat(timespec="seconds").replace("+00:00", "Z")


def _log(line: str) -> None:
    try:
        import inbox  # noqa: PLC0415
        inbox.log(f"cos dialog: {line}")
    except Exception:  # noqa: BLE001
        pass


def _push(dialog: dict[str, Any]) -> str:
    try:
        import app_push  # noqa: PLC0415
        shown = current() or {}
        return str(app_push.add_cos_dialog(shown.get("question", ""), shown.get("options") or []).get("result") or "")
    except Exception as error:  # noqa: BLE001
        return "error:" + type(error).__name__


def _wake() -> None:
    """A held CoS request on the phone redraws at once (the dialog card comes or goes)."""
    try:
        import phone_console  # noqa: PLC0415
        phone_console.wake_cos_watch()
    except Exception:  # noqa: BLE001
        pass


def record(found: dict[str, Any] | None, now: float | None = None) -> dict[str, Any]:
    """Store what one screen read found; push once for a dialog not seen before. Returns the stored state.

    Each sighting of a dialog gets its own id (its text plus when it was first seen), so a tap meant for one
    dialog never presses the next one that looks the same (security review: the same guardrail ask, again)."""
    now = time.time() if now is None else now
    with _lock:
        data = _load()
        current_ = data.get("dialog") or {}
        if found is None:
            if current_:
                data["dialog"] = {}
                data["last_gone_at"] = _iso(now)
                _save(data)
                _log("the dialog left the CoS pane")
                _wake()
            return data
        if current_.get("key") == found["key"]:
            if current_.get("cursor") != found["cursor"]:
                current_["cursor"] = found["cursor"]
                data["dialog"] = current_
                _save(data)
                _wake()
            return data
        seen = _iso(now)
        instance = hashlib.sha1(f"{found['key']}|{seen}|{os.getpid()}|{time.monotonic_ns()}".encode()).hexdigest()[:12]
        data["dialog"] = {**found, "id": instance, "seen_at": seen}
        _save(data)
    _log(f"a dialog with {len(found['options'])} options is up in the CoS pane")
    _wake()
    result = _push(found)
    with _lock:
        data = _load()
        if (data.get("dialog") or {}).get("id") == instance:
            data["dialog"]["pushed"] = result
            _save(data)
    _log(f"phone alert {result}")
    return data


def check(now: float | None = None) -> dict[str, Any]:
    ref = cos_ref()
    screen = read_screen(ref)
    if screen is None:
        return {"state": "unreadable"}
    found = parse(screen)
    record(found, now)
    shown = current() if found else None
    return {"state": "dialog" if found else "clear", **({"dialog": shown} if shown else {})}


def current() -> dict[str, Any] | None:
    """The dialog up in the CoS pane, as the last read found it, for the CoS tab."""
    dialog = _load().get("dialog") or {}
    if not dialog.get("id"):
        return None
    options = list(dialog.get("options") or [])
    return {"id": dialog["id"], "question": masked(dialog.get("question", "")), "options": [masked(o) for o in options],
            "cursor": int(dialog.get("cursor", 0)), "seen_at": dialog.get("seen_at", ""),
            "cut": bool(dialog.get("cut")), "phone_ok": phone_ok(dialog)}


# --- answering -----------------------------------------------------------------------------------------------------

def answer(dialog_id: str, index: int) -> dict[str, Any]:
    """Pick option `index` (0-based) of dialog `dialog_id` in the CoS pane. Refuses unless that same dialog is on
    screen now. Returns {"ok", "state", "text"}; state is answered | gone | refused | failed | unsure."""
    if not re.fullmatch(r"[0-9a-f]{12}", str(dialog_id or "")):
        return {"ok": False, "state": "refused", "text": "That is not a CoS dialog."}
    if not _answer_lock.acquire(timeout=5):
        return {"ok": False, "state": "failed", "text": "The laptop is still answering the last tap."}
    try:
        held = _load().get("dialog") or {}
        if held.get("id") != dialog_id:
            return {"ok": False, "state": "gone", "text": "That dialog is no longer up in CoS. Nothing was pressed."}
        ref = cos_ref(fresh=True)
        screen = read_screen(ref)
        if screen is None:
            return {"ok": False, "state": "failed", "text": "The laptop could not read the CoS pane."}
        live = parse(screen)
        if not live or live["key"] != held.get("key"):
            record(live)
            return {"ok": False, "state": "gone",
                    "text": "That dialog is no longer up in CoS. Nothing was pressed."}
        if not 0 <= int(index) < len(live["options"]):
            return {"ok": False, "state": "refused", "text": "That option is not on the dialog."}
        if not phone_ok(live)[int(index)]:
            why = ("it keeps a permission for good" if LASTING.search(live["options"][int(index)])
                   else "part of the dialog does not fit on the phone")
            return {"ok": False, "state": "refused",
                    "text": f"Answer that one at the laptop: {why}. Nothing was pressed."}
        label = masked(live["options"][index])
        steps = int(index) - int(live["cursor"])
        key = "down" if steps > 0 else "up"
        for _ in range(abs(steps)):
            if not send_key(ref, key):
                return {"ok": False, "state": "failed", "text": "The laptop's wmux did not take the key."}
            time.sleep(KEY_GAP_S)
        # A failed read is no news: it never clears the card (code review: it pushed the same dialog again).
        moved_screen = read_screen(ref)
        moved = parse(moved_screen) if moved_screen is not None else None
        if not moved or moved["key"] != live["key"] or moved["cursor"] != int(index):
            if moved_screen is not None:
                record(moved)
            return {"ok": False, "state": "failed",
                    "text": "The marker did not land on that option, so Enter was not pressed."}
        if not send_key(ref, "enter"):
            return {"ok": False, "state": "failed", "text": "The laptop's wmux did not take Enter."}
        time.sleep(SETTLE_S)
        after_screen = read_screen(ref)
        if after_screen is None:
            return {"ok": False, "state": "unsure", "text": "Enter was pressed. The laptop could not read CoS after."}
        after = parse(after_screen)
        record(after)
        if after and after["key"] == live["key"]:
            _log("pressed Enter on a CoS dialog; it is still up")
            return {"ok": False, "state": "unsure", "text": "Enter was pressed but the dialog is still up."}
        _log(f"answered a CoS dialog from the phone (option {int(index) + 1})")
        return {"ok": True, "state": "answered", "text": f"Answered in CoS: {label}"}
    finally:
        _answer_lock.release()


# --- the Inbox card ------------------------------------------------------------------------------------------------

LETTERS = "abcdefghij"


def inbox_items() -> list[dict[str, Any]]:
    """One Inbox card for the dialog up in CoS, its options as buttons (inbox.collect)."""
    dialog = current()
    if not dialog:
        return []
    import inbox  # noqa: PLC0415
    # Only the options a tap may press are buttons; the card says when the rest wait for the laptop.
    usable = [(i, label) for i, (label, ok) in enumerate(zip(dialog["options"], dialog["phone_ok"])) if ok]
    options = [inbox._option(LETTERS[i], label, f"cos-dialog:{dialog['id']}:{i}") for i, label in usable]
    for opt, (_, label) in zip(options, usable):
        opt["label"], opt["sentence"] = label, ""
    seen = inbox.parse_time(dialog.get("seen_at"))
    return [{
        "key": f"cd:{dialog['id']}", "kind": "cos_dialog", "task_id": "", "qid": "",
        "workstream": "", "workstream_name": "CoS",
        "summary": "CoS is waiting on a choice at the laptop: " + inbox.plain(dialog["question"]),
        "context": "A dialog in the CoS pane holds CoS until it is answered. A tap presses that option there." + (
            " The other options are answered at the laptop." if len(usable) < len(dialog["options"]) else ""),
        "at": inbox.iso(seen), "age": inbox.age_label(seen), "state": "CoS waiting", "tab": "CoS",
        "continues": False, "options": options, "version": dialog["id"], "note": "",
    }]


def deliver_item(item: dict[str, Any], reply: str) -> dict[str, Any]:
    """inbox._deliver for a cos_dialog card: the reply names the dialog and the option index."""
    m = re.fullmatch(r"cos-dialog:([0-9a-f]{12}):(\d)", str(reply or "").strip())
    if not m:
        return {"ok": False, "state": "refused", "message": "type an answer at the laptop; this card takes its buttons"}
    out = answer(m.group(1), int(m.group(2)))
    return {"ok": bool(out.get("ok")), "state": out.get("state", ""), "message": out.get("text", "")}


# --- the watch thread ----------------------------------------------------------------------------------------------

_watch: dict[str, Any] = {}
_stop = threading.Event()


def enabled() -> bool:
    return (os.environ.get(KILL_KEY) or "on").strip().lower() not in {"off", "0", "false", "no"}


def _transcript_mtime() -> float:
    """When CoS's transcript last changed, or 0.0 when unknown."""
    try:
        import phone_console  # noqa: PLC0415
        path = phone_console.cos_transcript()
        return path.stat().st_mtime if path else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def due(now: float, mtime: float, last_check: float, last_mtime: float, held: bool) -> bool:
    """Whether the watch reads the CoS screen now. Pure, for the tests."""
    if mtime and now - mtime < SETTLED_S:
        return False   # CoS is writing: no dialog holds it
    if held:
        return now - last_check >= HELD_CHECK_S
    if mtime and mtime != last_mtime:
        return True    # a turn or a tool call just ended: the moment a dialog comes up
    return now - last_check >= IDLE_CHECK_S


def start_watch() -> None:
    if _watch.get("thread") or not enabled():
        return

    def loop() -> None:
        last_check, last_mtime = 0.0, 0.0
        while not _stop.is_set():
            now, mtime = time.time(), _transcript_mtime()
            if due(now, mtime, last_check, last_mtime, bool(_load().get("dialog"))):
                last_check, last_mtime = now, mtime
                try:
                    check(now)
                except Exception as error:  # noqa: BLE001  the thread never dies
                    _log(f"check failed ({type(error).__name__})")
            _stop.wait(2.0)

    thread = threading.Thread(target=loop, name="cos-dialog", daemon=True)
    thread.start()
    _watch["thread"] = thread


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("parse")
    args = parser.parse_args(argv)
    if args.cmd == "parse":
        print(json.dumps(parse(sys.stdin.read()), ensure_ascii=False, indent=1))
        return 0
    print(json.dumps(check(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

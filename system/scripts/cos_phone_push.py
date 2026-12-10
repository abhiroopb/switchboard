#!/usr/bin/env python3
"""cos_phone_push.py: push CoS alerts to the owner's phone while the owner is away.

What pushes: the owner's asks plus every finished worker report, with three guards:
away only, quiet hours, at most one push per 10 minutes.

Only Claude Code can reach the Claude app, through its PushNotification tool, and a hook
can only add context. So the switchboard plugin hook `surface-context.py` calls `cue()` on
every CoS prompt. When the prompt is a callback that should push, and every gate passes,
it returns one line telling CoS to call PushNotification once with an exact message.
CoS calls it only on that cue (the cue says so), because with the presence check off a
push CoS sent on its own would reach the phone even while the owner is at the keyboard.

What pushes (the callback lines CoS receives):
  question  `[WORKER QUESTION] <Name> worker (rt-…, qN) asks: …`
  waiting   `[ROUTER REPORT] 🔐 … is waiting on a permission prompt|question` from
            permission_relay.py, except an own-task-files case CoS clears by itself
  blocked   `[<emoji> <Name> · rt-…] blocked: …`, and `failed: …`
  ruling    a report whose ledger row has needs_ruling, or whose Follow-up line names
            the owner as the one who acts (an active needs-ruling callback has no
            status word: `[<emoji> <Name> · rt-…] <text>`)
  done      every finished worker report, `[<emoji> <Name> · rt-…] done: …`
Never: the owner's own prompts, next-up digests, command-center ticks, usage-limit and
API resumes, system notices (auto-push-…, skill-sync-…), cancelled and deferred rows.
A long callback arrives as its first part plus `[full message, N characters: <path>: …]`;
the file at that path is read for the Follow-up line.

Gates, in order (each decision is one line in .state/phone-push/decisions.jsonl):
  off       SWITCHBOARD_PHONE_PUSH=off in the environment or local/machines/<MACHINE>.env
            (an unset switch means PUSH_DEFAULT)
  repeat    the same event already pushed or held (a report typed twice)
  quiet     10 PM to 7 AM in SWITCHBOARD_TZ (America/Los_Angeles when unset); SWITCHBOARD_PHONE_PUSH_QUIET
            sets other hours ("23-6") or turns them off. Not queued and not replayed: the
            alerts stay in CoS, and a held ask that quiet hours cut off goes to the missed log.
  present   Windows saw keyboard or mouse input in the last 5 minutes and the screen is
            not locked (GetLastInputInfo; the wmux typing of a callback is not input).
            macOS reads HIDIdleTime. Elsewhere presence is unknown and nothing pushes.
  held      a push went out less than 10 minutes ago. The next push leads with the most
            urgent alert (an ask before a finished report) and counts the rest: "…, plus 2
            more since the last push". Any later CoS callback past the window flushes the
            hold, the next-up autopost included, so a held question is not stranded.
            An ask (question, waiting, ruling, blocked, failed) waits only 2 minutes after a
            finished-report push (q1 (a) default, rt-000000000208), so a ruling ask never
            waits 10 minutes behind a done report.
  cued      CoS was told to push; the cue is saved under .state/phone-push/pending/.

Flush at the window end (rt-000000000208: a held ruling stayed unsent past its window
because no later callback came). A hold starts one detached timer
(`flush --at <window end>`), and every command-center tick runs `flush` as the backstop. When
the window has ended with alerts held, the owner away, and no quiet hours, `flush` sends CoS
one `[PHONE PUSH FLUSH]` line by cmux agent message (the next-up digest's path: hooks, never
the composer). That line is a callback with no event of its own, so `decide` flushes the hold
into one cue as usual. One flush line per window; a cue that never went out re-holds as before.

Parked asks: a callback CoS refused waits in the CoS outbox
(cos_outbox.py) and never reaches CoS as a prompt, so no decision ran for it. `hold_parked`
now holds it when it is parked (seen once, quiet hours logged as missed) and starts the flush
timer; the next CoS callback past the window, the flush line, or the parked line itself
arriving typed later pushes it once.

Missed-push check: the bridge Stop hook (amp-bridge.ts) runs `audit` for a session with a
pending cue. It reads the turn's PushNotification result from the transcript. A cue CoS
ignored gets one Stop block that repeats it (never while stop_hook_active). A result of
config_off, user_present, or no_transport, or a cue ignored twice, goes to
.state/phone-push/missed.jsonl, and the next-up digest names it (`digest_line`).

The phone app is the delivery path (app_push.py, rt-8b37fec7be6f). Every push decision adds one event with generic
text ("CoS needs you" or "A task finished") for the paired Switchboard Remote app, which the inbox server hands to the
phone over Tailscale. Kill switch for the app channel alone: SWITCHBOARD_APP_PUSH=off. The Claude leg
(the cue that tells CoS to call PushNotification, the Stop audit, the presence-override heal, and the flush line typed
into CoS) runs only with SWITCHBOARD_PHONE_PUSH_CLAUDE=on; unset means off (CLAUDE_LEG_DEFAULT). With it off, a held
alert flushes straight to the app from `flush`, and nothing is added to CoS. Tests never send (SWITCHBOARD_PHONE_PUSH_NO_TIMER=1).

CoS launches add CLAUDE_CODE_DISABLE_NOTIFICATION_PRESENCE_CHECK=1 (cmux-helpers.sh
cos_remote_control_env), so Claude Code's own 60-second presence check, which every
typed callback trips, leaves the decision to this script.

Dropped override: wmux's restore and a hand-typed `claude` start
CoS without it, and every push then comes back user_present. The hook runs inside CoS, so
`override_missing` reads CoS's own environment. On a CoS SessionStart and on every callback
it starts one detached restart-cos.sh (`heal`, at most once per 30 minutes, three a day per
session, six a day in all), and every cue while it is missing tells CoS to open its reply with
one owner line naming the fix. Any other miss gets one Stop block with its own owner line
(`miss_line`); one a Stop block cannot carry waits in owed-lines.json for the next CoS prompt.
Kill switch for the restart: SWITCHBOARD_COS_RESTART=off.

  cos_phone_push.py cue --session-id S [--prompt-file F]    the cue text, or nothing
  cos_phone_push.py audit --session-id S --transcript-path T [--stop-hook-active]
  cos_phone_push.py status                                   gates, state, recent decisions
  cos_phone_push.py digest-line [--since ISO]
  cos_phone_push.py flush [--at ISO]                         send the flush line when one is due

Test overrides: SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS (observed idle), SWITCHBOARD_PHONE_PUSH_LOCKED=1,
SWITCHBOARD_PHONE_PUSH_NOW (ISO time), SWITCHBOARD_PHONE_PUSH_ROOT (repo root), SWITCHBOARD_PHONE_PUSH_STATE_DIR,
SWITCHBOARD_PHONE_PUSH_NO_TIMER=1 (a hold starts no timer; tests and SWITCHBOARD_TEST_SANDBOX set it).
Kill switch: SWITCHBOARD_PHONE_PUSH=off. Never raises into the hook: callers wrap it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
KILL_KEY = "SWITCHBOARD_PHONE_PUSH"
# What an unset switch means. One line each, so a shared copy can ship them off (opt-in).
PUSH_DEFAULT = "off"
REMOTE_CONTROL_DEFAULT = "off"
CLAUDE_LEG_DEFAULT = "off"   # Claude's own push is opt-in; the phone app carries every push
QUIET_KEY = "SWITCHBOARD_PHONE_PUSH_QUIET"   # "22-7" (the default), "off", or any "<start>-<end>" in whole hours
AWAY_SECONDS = 300           # no laptop input for 5 minutes
LOCKED_MIN_IDLE = 60         # a locked screen counts as away after one quiet minute
WINDOW_SECONDS = 600         # at most one push per 10 minutes
ASK_GAP_SECONDS = 120        # an ask skips the window this long after a finished-report push
FLUSH_GRACE_SECONDS = 5      # the timer wakes just after the window ends
FLUSH_MAX_WAIT = WINDOW_SECONDS + 60
FLUSH_TAG = "[PHONE PUSH FLUSH]"
FLUSH_SENDER = "switchboard phone push"
QUIET_START, QUIET_END = 22, 7   # 10 PM to 7 AM local time (SWITCHBOARD_TZ, else this machine's zone)
MESSAGE_LIMIT = 190          # the tool asks for under 200 characters
PENDING_TTL = timedelta(hours=2)
SEEN_KEEP = 200
SEEN_TTL = timedelta(hours=12)
SEEN_TTL_WAITING = timedelta(minutes=30)
TOOL = "PushNotification"
PRESENCE_ENV = "CLAUDE_CODE_DISABLE_NOTIFICATION_PRESENCE_CHECK"
HEAL_RETRY = timedelta(minutes=30)      # one restart attempt per session per half hour
HEAL_MAX_PER_DAY = 3                    # then only the owner line, so a broken restart never loops
HEAL_MAX_ALL_PER_DAY = 6                # across sessions too: a resume that forks a new id cannot loop
HEAL_IDLE_WAIT = 1800                   # restart-cos.sh waits up to 30 minutes for an idle CoS
RESTART_COMMAND = "bash system/scripts/restart-cos.sh --when-idle 600"

WORKER_QUESTION = re.compile(r"^\[WORKER QUESTION\]\s*(?P<name>.+?) worker \((?P<task>rt-[0-9a-f]+)(?:,\s*(?P<qid>q\d+))?\)"
                             r"(?:\s+asks)?\s*:\s*(?P<body>.*)", re.S)
PROMPT_RELAY = re.compile(r"^\[ROUTER REPORT\]\s*🔐\s*(?P<who>.+?) is waiting on a (?P<what>permission prompt|question)", re.S)
REPORT_LEAD = re.compile(r"^\[(?P<lead>[^\]\n]*?)(?P<task>rt-[0-9a-f]{6,})(?P<rest>[^\]\n]*)\]\s*(?P<body>.*)", re.S)
STATUS_HEAD = re.compile(r"^(?P<status>done|blocked|failed|cancelled|deferred)\s*:\s*", re.I)
SPILL = re.compile(r"\s*…?\s*\[full message, \d+ characters: (?P<path>.+?)(?::\s*read that file[^\]]*)?\]\s*$", re.S)
OWN_CASE = re.compile(r"^Case: own task files", re.M)
WORKER_TAB_WHO = re.compile(r", the (?P<name>.+?) worker for rt-[0-9a-f]+")
MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\((?:[^)]+)\)")
SLACK_LINK = re.compile(r"<(?:https?://[^|>]+)\|([^>]+)>")
FENCE = re.compile(r"```.*?(?:```|$)", re.S)

LABELS = {"question": "asks", "waiting": "is waiting on", "blocked": "blocked", "failed": "failed",
          "ruling": "needs your ruling", "done": "done"}


# --- paths and state -------------------------------------------------------------------

def repo_root(explicit: str | os.PathLike | None = None) -> Path:
    if explicit:
        return Path(explicit)
    if os.environ.get("SWITCHBOARD_PHONE_PUSH_ROOT"):
        return Path(os.environ["SWITCHBOARD_PHONE_PUSH_ROOT"])
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10,
                             stdin=subprocess.DEVNULL)
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return Path.cwd()


def state_dir(root: Path) -> Path:
    override = os.environ.get("SWITCHBOARD_PHONE_PUSH_STATE_DIR")
    return Path(override) if override else root / ".state" / "phone-push"


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name or "unknown")


def pending_path(root: Path, session_id: str) -> Path:
    return state_dir(root) / "pending" / f"{_safe(session_id)}.json"


def now_utc() -> datetime:
    raw = os.environ.get("SWITCHBOARD_PHONE_PUSH_NOW")
    if raw:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(raw: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


DEFAULT_TZ = "America/Los_Angeles"   # the zone when SWITCHBOARD_TZ is unset, as in AGENTS.md's time rule


def _zone() -> Any:
    try:
        from zoneinfo import ZoneInfo
    except Exception:
        return None
    for name in ((os.environ.get("SWITCHBOARD_TZ") or "").strip(), DEFAULT_TZ):
        if not name:
            continue
        try:
            return ZoneInfo(name)
        except Exception:
            continue
    return None


def local_time(moment: datetime) -> datetime:
    """The moment in the owner's zone: SWITCHBOARD_TZ when set and known, else America/Los_Angeles."""
    zone = _zone()
    if zone is None:  # no tz database: UTC minus 8 is close enough for quiet hours
        return moment.astimezone(timezone(timedelta(hours=-8)))
    return moment.astimezone(zone)


def zone_label(moment: datetime) -> str:
    """'PT' for Pacific time, else the zone's own abbreviation (EST, CET) or nothing."""
    local = local_time(moment)
    if getattr(local.tzinfo, "key", "") == "America/Los_Angeles":
        return "PT"
    name = local.tzname() or ""
    return name if 0 < len(name) <= 5 else ""


def quiet_window(root: Path | None = None) -> tuple[int, int] | None:
    """(start hour, end hour) of quiet hours, or None when SWITCHBOARD_PHONE_PUSH_QUIET=off."""
    raw = os.environ.get(QUIET_KEY)
    if raw is None and root is not None:
        try:
            sys.path.insert(0, str(root / "system" / "scripts"))
            import machine_role  # noqa: PLC0415
            raw = machine_role.value(QUIET_KEY)
        except Exception:
            raw = ""
    raw = (raw or "").strip().lower()
    if raw in {"off", "0", "false", "no", "none"}:
        return None
    match = re.fullmatch(r"(\d{1,2})\s*-\s*(\d{1,2})", raw)
    if match and int(match.group(1)) < 24 and int(match.group(2)) < 24:
        return int(match.group(1)), int(match.group(2))
    return QUIET_START, QUIET_END


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def append_jsonl(path: Path, row: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


class Lock:
    """One writer at a time for state.json (two callbacks can land in the same second)."""

    def __init__(self, root: Path) -> None:
        self.path = state_dir(root) / "state.lock"
        self.handle = None

    def __enter__(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.handle = open(self.path, "a+")
            try:
                import fcntl
            except ImportError:
                sys.path.insert(0, str(SCRIPTS))
                import flock_compat as fcntl  # type: ignore
            fcntl.flock(self.handle, fcntl.LOCK_EX)
        except Exception:
            pass   # a lock failure never stops a push decision
        return self

    def __exit__(self, *exc):
        try:
            if self.handle:
                self.handle.close()
        except Exception:
            pass


# --- gates ------------------------------------------------------------------------------

def setting(root: Path) -> str:
    raw = os.environ.get(KILL_KEY)
    if raw is None:
        try:
            sys.path.insert(0, str(root / "system" / "scripts"))
            import machine_role  # noqa: PLC0415
            raw = machine_role.value(KILL_KEY)
        except Exception:
            raw = ""
    return (raw or PUSH_DEFAULT).strip().lower()


def enabled(root: Path) -> bool:
    return setting(root) not in {"off", "0", "false", "no"}


def _switch(root: Path, key: str, default: str = "on") -> str:
    raw = os.environ.get(key)
    if raw is None:
        try:
            sys.path.insert(0, str(root / "system" / "scripts"))
            import machine_role  # noqa: PLC0415
            raw = machine_role.value(key)
        except Exception:
            raw = ""
    return (raw or default).strip().lower()


def claude_leg(root: Path) -> bool:
    """Whether CoS is also told to call PushNotification (SWITCHBOARD_PHONE_PUSH_CLAUDE, default off)."""
    return _switch(root, "SWITCHBOARD_PHONE_PUSH_CLAUDE", CLAUDE_LEG_DEFAULT) not in {"off", "0", "false", "no"}


def override_missing(root: Path, env: Any = None) -> bool:
    """True when this CoS process runs without CLAUDE_CODE_DISABLE_NOTIFICATION_PRESENCE_CHECK=1.

    The hook and the Stop audit are child processes of CoS's Claude Code, so their own
    environment is CoS's (rt-000000000207: wmux's restore typed a bare `claude --resume`, and
    every push since came back "this terminal is active"). False when Remote Control is off
    for CoS, because launches then leave the override out on purpose (cmux-helpers.sh)."""
    env = os.environ if env is None else env
    if not claude_leg(root):   # the override only matters for Claude's own push
        return False
    if _switch(root, "SWITCHBOARD_COS_REMOTE_CONTROL", REMOTE_CONTROL_DEFAULT) in {"off", "0", "false", "no"}:
        return False
    return str(env.get(PRESENCE_ENV) or "").strip() != "1"


def override_line(started: str) -> str:
    """The owner-visible line for a CoS running without the override; `started` is heal()'s result."""
    if started == "started":
        fix = ("CoS restarts itself onto this same session once it is idle (restart-cos.sh, started now). "
               f"If this line comes back, run {RESTART_COMMAND}.")
    else:
        fix = f"Fix: run {RESTART_COMMAND} (it restarts CoS onto this same session once CoS is idle)."
    return (f"⚠️ Phone push is off: this CoS started without {PRESENCE_ENV}=1 (a wmux restore or a hand-typed "
            f"claude), so every push comes back 'this terminal is active'. {fix}")


def _bash() -> str | None:
    explicit = os.environ.get("SWITCHBOARD_BASH")
    if explicit:
        return explicit
    if os.name == "nt":   # Git Bash, never WSL's System32 bash
        for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"):
            if Path(candidate).exists():
                return candidate
        return None
    import shutil  # noqa: PLC0415
    return shutil.which("bash")


def _in_job() -> bool:
    """Windows: is this process in a job object? Unknown counts as yes (fail safe)."""
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415
        result = wintypes.BOOL()
        kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
        if not kernel.IsProcessInJob(kernel.GetCurrentProcess(), None, ctypes.byref(result)):
            return True
        return bool(result.value)
    except Exception:
        return True


def heal(root: Path, session_id: str, moment: datetime | None = None) -> str:
    """Start one detached restart-cos.sh for this CoS session: started, pending, capped, skipped, or failed: ….

    At most one attempt per HEAL_RETRY and HEAL_MAX_PER_DAY a day per session, so a restart that
    cannot fix the launch never loops; the owner line keeps naming the fix either way."""
    if os.environ.get("SWITCHBOARD_PHONE_PUSH_NO_TIMER") == "1" or os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return "skipped"
    if _switch(root, "SWITCHBOARD_COS_RESTART") in {"off", "0", "false", "no"}:
        return "off"
    moment = moment or now_utc()
    path = state_dir(root) / "heal.json"
    state = read_json(path, {})
    state = state if isinstance(state, dict) else {}
    tries = [parse_iso(t) for t in ((state.get("sessions") or {}).get(session_id) or [])]
    tries = [t for t in tries if t and moment - t < timedelta(hours=24)]
    if tries and moment - max(tries) < HEAL_RETRY:
        return "pending"
    if len(tries) >= HEAL_MAX_PER_DAY:
        return "capped"
    every = [parse_iso(t) for times in (state.get("sessions") or {}).values() for t in (times or [])]
    if len([t for t in every if t and moment - t < timedelta(hours=24)]) >= HEAL_MAX_ALL_PER_DAY:
        return "capped"
    bash = _bash()
    script = root / "system" / "scripts" / "restart-cos.sh"
    if not bash or not script.exists():
        return "failed: no bash or no restart-cos.sh"
    cmd = [bash, str(script), "--when-idle", str(HEAL_IDLE_WAIT), "--reason", "phone-push heal"]
    if session_id:
        cmd += ["--expect-session", session_id]
    env = {**os.environ, "RESTART_COS_REASON": "phone-push heal"}
    # Its own process group with no console, and out of Claude Code's job when Windows allows it:
    # the restart ends the very CoS process whose hook started it.
    base_flags = 0x08000200   # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    try:
        state_dir(root).mkdir(parents=True, exist_ok=True)
        with open(state_dir(root) / "restart-cos.log", "ab") as log:
            if os.name == "nt":
                try:
                    proc = subprocess.Popen(cmd, cwd=str(root), env=env, stdin=subprocess.DEVNULL, stdout=log,
                                            stderr=log, close_fds=True, creationflags=base_flags | 0x01000000)
                except OSError:   # the job forbids breakaway
                    if _in_job():   # a kill-on-close job would end the restart with this very CoS
                        return "failed: inside a job that forbids breakaway"
                    proc = subprocess.Popen(cmd, cwd=str(root), env=env, stdin=subprocess.DEVNULL, stdout=log,
                                            stderr=log, close_fds=True, creationflags=base_flags)
            else:
                proc = subprocess.Popen(cmd, cwd=str(root), env=env, stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=log, close_fds=True, start_new_session=True)
    except OSError as error:
        return f"failed: {error}"
    sessions = dict(state.get("sessions") or {})
    sessions[session_id] = [iso(t) for t in tries] + [iso(moment)]
    write_json(path, {"sessions": dict(list(sessions.items())[-20:]), "last": {"session": session_id, "pid": proc.pid,
                                                                             "started_at": iso(moment)}})
    return "started"


def session_start(session_id: str, root: Path | None = None) -> dict[str, Any]:
    """CoS SessionStart (surface-context.py): heal a CoS that came up without the override,
    as wmux's restore brings it up, before its first push can miss."""
    root = repo_root(root)
    if not enabled(root) or not override_missing(root):
        return {"override_missing": False}
    started = heal(root, session_id)
    log_decision(root, {"at": iso(now_utc()), "kind": "session-start", "session": session_id,
                        "decision": "override-missing", "heal": started})
    return {"override_missing": True, "heal": started}


def in_quiet_hours(moment: datetime, root: Path | None = None) -> bool:
    window = quiet_window(root)
    if window is None:
        return False
    start, end = window
    hour = local_time(moment).hour
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def _windows_presence() -> tuple[float | None, bool]:
    import ctypes
    import ctypes.wintypes as wintypes

    class LastInput(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    info = LastInput()
    info.cbSize = ctypes.sizeof(info)
    idle = None
    if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        idle = ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0
    # A locked screen moves input to the Winlogon desktop, which this session cannot open.
    desktop = ctypes.windll.user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    locked = not desktop
    if desktop:
        ctypes.windll.user32.CloseDesktop(desktop)
    return idle, locked


def _mac_idle() -> float | None:
    out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=5,
                         stdin=subprocess.DEVNULL).stdout
    match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
    return int(match.group(1)) / 1e9 if match else None


def presence() -> dict[str, Any]:
    """{"state": away|present|unknown, "idle_s": float|None, "locked": bool}."""
    idle: float | None = None
    locked = False
    if os.environ.get("SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS") or os.environ.get("SWITCHBOARD_PHONE_PUSH_LOCKED"):
        try:
            idle = float(os.environ.get("SWITCHBOARD_PHONE_PUSH_IDLE_SECONDS") or 0)
        except ValueError:
            idle = None
        locked = os.environ.get("SWITCHBOARD_PHONE_PUSH_LOCKED") == "1"
    else:
        try:
            if os.name == "nt":
                idle, locked = _windows_presence()
            elif sys.platform == "darwin":
                idle = _mac_idle()
        except Exception:
            idle, locked = None, False
    if locked and (idle is None or idle >= LOCKED_MIN_IDLE):
        # OpenInputDesktop also fails while a UAC prompt holds the secure desktop, and the owner
        # who must click it is often at the laptop: a real lock has had no input for a minute.
        state = "away"
    elif idle is None:
        state = "unknown"
    else:
        state = "away" if idle >= AWAY_SECONDS else "present"
    return {"state": state, "idle_s": None if idle is None else round(idle), "locked": locked}


# --- the event ----------------------------------------------------------------------------

def plain(text: str) -> str:
    """One line of plain text: no fences, markdown marks, link syntax, or spill pointer."""
    text = SPILL.sub("", text or "")
    text = FENCE.sub(" ", text)
    text = MARKDOWN_LINK.sub(r"\1", text)
    text = SLACK_LINK.sub(r"\1", text)
    text = text.replace(" ⏎ ", " ").replace("**", "").replace("__", "").replace("`", "")
    text = re.sub(r"(?<!\w)[*_](\S[^*_]*?)[*_](?!\w)", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def full_text(prompt: str) -> str:
    """The callback, with the spilled full message when the typed line points at one."""
    match = SPILL.search(prompt or "")
    if not match:
        return prompt or ""
    try:
        return Path(match.group("path").strip()).read_text(encoding="utf-8")
    except OSError:
        return prompt


def ledger_row(root: Path, task_id: str) -> dict[str, Any]:
    data = read_json(root / "system" / "state" / "running-tasks.json", {})
    rows = data.get("tasks") if isinstance(data, dict) else data
    if isinstance(rows, dict):
        row = rows.get(task_id)
        return row if isinstance(row, dict) else {}
    for row in rows or []:
        if isinstance(row, dict) and (row.get("id") or row.get("task_id")) == task_id:
            return row
    return {}


def owner_followup(root: Path, text: str) -> bool:
    """A Follow-up line that names the owner as the one who acts (owner_action_capture's reading)."""
    try:
        sys.path.insert(0, str(root / "system" / "scripts"))
        import owner_action_capture  # noqa: PLC0415
        return any(a.kind == "followup" for a in owner_action_capture.extract_actions(text, "done"))
    except Exception:
        return False


def workstream_name(lead: str, row: dict[str, Any]) -> str:
    """"Switchboard Maintenance" from "📊 Switchboard Maintenance · ", else the row's slug."""
    name = re.sub(r"[·\s]+$", "", lead or "").strip()
    name = re.sub(r"^[^\w(]+", "", name).strip()
    if not name:
        slug = str(row.get("workstream") or "")
        name = " ".join(part.capitalize() for part in slug.split("-")) or "A worker"
    return name


def classify(prompt: str, root: Path) -> dict[str, Any] | None:
    """The push event a CoS prompt carries, or None (the owner typing, digests, notices)."""
    text = (prompt or "").lstrip()
    if not text.startswith("["):
        return None
    match = WORKER_QUESTION.match(text)
    if match:
        task = match.group("task")
        qid = match.group("qid") or ""
        return {"kind": "question", "task": task, "name": match.group("name").strip(),
                "text": plain(match.group("body")), "key": f"question:{task}:{qid or digest(match.group('body'))}"}
    match = PROMPT_RELAY.match(text)
    if match:
        if OWN_CASE.search(text):
            return None   # own task files: CoS clears it without the owner
        who = match.group("who")
        named = WORKER_TAB_WHO.search(who)
        name = named.group("name") if named else re.sub(r"\s*\(workspace:\d+\)", "", who).strip()
        task = re.search(r"rt-[0-9a-f]+", who)
        return {"kind": "waiting", "task": task.group(0) if task else "", "name": name,
                "text": f"a {match.group('what')}", "key": f"waiting:{digest(text[:400])}"}
    match = REPORT_LEAD.match(text)
    if not match or "REPORT]" in text[:20]:
        return None
    task = match.group("task")
    row = ledger_row(root, task)
    body = match.group("body")
    head = STATUS_HEAD.match(body)
    status = head.group("status").lower() if head else ""
    body = body[head.end():] if head else body
    name = workstream_name(match.group("lead"), row)
    whole = full_text(text)
    if status in {"blocked", "failed"}:
        kind = status
    elif status in {"cancelled", "deferred"}:
        return None
    elif status == "done":
        kind = "ruling" if owner_followup(root, whole) else "done"
    elif row.get("needs_ruling") and str(row.get("status") or "active") in {"active", "routing"}:
        # report-to-cos.sh --status active --needs-ruling: the line has no status word. The flag
        # is never cleared, so it counts only here, never on a done report or a later row.
        kind = "ruling"
    else:
        return None   # a mid-task update with no ask
    return {"kind": kind, "task": task, "name": name, "text": plain(body),
            "key": f"{kind}:{task}:{status}:{digest(plain(body)[:300])}"}


def digest(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:10]


def clip(text: str, room: int) -> str:
    if len(text) <= room:
        return text
    cut = text[: max(0, room - 1)].rsplit(" ", 1)[0].rstrip(" ,;:.")
    return cut + "…"


def compose(event: dict[str, Any], held: int) -> str:
    kind = event["kind"]
    if kind == "waiting":
        head = f"{event['name']} {LABELS[kind]} {event['text']}"
        body = ""
    elif kind == "question":
        head, body = f"{event['name']} {LABELS[kind]}:", event["text"]
    else:
        head, body = f"{event['name']} {LABELS[kind]}:", event["text"]
    tail = f" (plus {held} more since the last push)" if held else ""
    room = MESSAGE_LIMIT - len(tail)
    line = clip(f"{head} {body}".strip(), room) + tail
    return line.replace('"', "'")


def cue_text(message: str) -> str:
    return (f"switchboard phone push (cos_phone_push.py): the owner is away from the laptop. Call the {TOOL} tool once now "
            f"with exactly this message, then handle the callback as usual: \"{message}\" "
            f"Call {TOOL} only when a switchboard phone push cue says so, never on your own, and do not mention the push "
            f"in your reply unless the tool says it was not sent.")


def warn_text(line: str) -> str:
    """The instruction that puts one owner-visible line at the top of CoS's reply."""
    return f"Start your reply to the owner with this line, verbatim, on its own line: \"{line}\""


# --- decisions ---------------------------------------------------------------------------

def log_decision(root: Path, row: dict[str, Any]) -> None:
    append_jsonl(state_dir(root) / "decisions.jsonl", row)


RANK = {"question": 0, "waiting": 0, "ruling": 1, "blocked": 1, "failed": 1, "done": 2}


def _seen(state: dict[str, Any], moment: datetime) -> dict[str, str]:
    """Event keys already handled, newest kept: a waiting prompt repeats after 30 minutes, the rest after 12 hours."""
    raw = state.get("seen") or {}
    if isinstance(raw, list):   # the first format: keys with no time
        raw = {key: iso(moment) for key in raw}
    keep: dict[str, str] = {}
    for key, at in raw.items():
        stamp = parse_iso(at)
        ttl = SEEN_TTL_WAITING if str(key).startswith("waiting:") else SEEN_TTL
        if stamp and moment - stamp < ttl:
            keep[str(key)] = iso(stamp)
    return keep


def _hold_entry(event: dict[str, Any], moment: datetime) -> dict[str, Any]:
    return {"at": iso(moment), "kind": event["kind"], "task": event["task"], "name": event["name"],
            "text": event["text"], "key": event["key"]}


def _cue(root: Path, state: dict[str, Any], session_id: str, items: list[dict[str, Any]], moment: datetime,
         base: dict[str, Any], warned: bool = False) -> dict[str, Any]:
    """One push for `items`: the most urgent leads (an ask before a finished report, then the newest)."""
    order = sorted(range(len(items)), key=lambda i: (RANK.get(items[i]["kind"], 2), -i))
    lead = items[order[0]]
    message = compose(lead, len(items) - 1)
    cue_id = f"pp-{digest(lead['key'] + iso(moment))}"
    claude = claude_leg(root) and bool(session_id)
    if claude:   # the Stop audit checks CoS made the PushNotification call
        pending = [p for p in read_json(pending_path(root, session_id), []) if isinstance(p, dict)]
        pending.append({"id": cue_id, "message": message, "cued_at": iso(moment), "kind": lead["kind"], "task": lead["task"],
                        "forced": False, "prev_push_at": state.get("last_push_at"),
                        "prev_push_kind": state.get("last_push_kind"), "covered": items, "warned": warned})
        write_json(pending_path(root, session_id), pending)
    state.update({"last_push_at": iso(moment), "last_push_kind": lead["kind"], "held": [], "last_message": message})
    app = app_leg(root, lead["kind"], len(items) - 1, lead)
    channels = (["claude"] if claude else []) + (["app"] if app == "added" else [])
    return {**base, "decision": "cued", "id": cue_id, "message": message, "held_named": len(items) - 1,
            "lead": lead["kind"], "cue": cue_text(message) if claude else "", "app": app,
            "channel": "+".join(channels) or "none"}


def app_leg(root: Path, kind: str, held: int, lead: dict[str, Any] | None = None) -> str:
    """The phone app channel (rt-8b37fec7be6f): one event in .state/phone-push/app-events.jsonl, which the inbox server
    hands to the paired phone app over Tailscale. Kill switch SWITCHBOARD_APP_PUSH=off. Tests never write. Never raises."""
    if os.environ.get("SWITCHBOARD_PHONE_PUSH_NO_TIMER") == "1" or os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return "skipped"
    try:
        sys.path.insert(0, str(SCRIPTS))
        import app_push  # noqa: PLC0415
        workstream = summary = ""
        if lead:
            workstream, summary = app_push.detail(root, str(lead.get("task") or ""), str(lead.get("name") or ""),
                                                  str(lead.get("text") or ""), str(lead.get("kind") or ""))
        return str(app_push.add(kind, held, root, workstream, summary).get("result"))
    except Exception as exc:
        return f"error:{type(exc).__name__}"


def _drop_held(root: Path, state: dict[str, Any], reason: str, moment: datetime) -> None:
    """Held alerts that will never push (quiet hours began): asks go to the missed log, so the digest names them."""
    for item in state.get("held") or []:
        if item.get("kind") != "done":
            append_jsonl(state_dir(root) / "missed.jsonl", {"at": iso(moment), "kind": item.get("kind"),
                                                           "task": item.get("task"), "message": item.get("text"),
                                                           "reason": reason})
    state["held"] = []


def decide(prompt: str, session_id: str, root: Path | None = None) -> dict[str, Any] | None:
    """The decision for one CoS prompt (logged), or None when it pushes nothing and holds nothing.

    A callback that is no push event of its own (a next-up autopost, a mid-task update) still
    flushes alerts held past the 10-minute window, so a held worker question reaches the phone
    at the next CoS callback instead of waiting for another push event.
    """
    root = repo_root(root)
    event = classify(prompt, root)
    if event is None and not (prompt or "").lstrip().startswith("["):
        return None
    moment = now_utc()
    base = {"at": iso(moment), "kind": event["kind"] if event else "flush", "task": event["task"] if event else "",
            "name": event["name"] if event else "", "session": session_id}
    if not enabled(root):
        if event is None:
            return None
        decision = {**base, "decision": "off"}
        log_decision(root, decision)
        return decision
    missing = override_missing(root)
    if missing:
        base["override_missing"] = True
    timer_due: datetime | None = None
    with Lock(root):
        state_path = state_dir(root) / "state.json"
        state = read_json(state_path, {})
        seen = _seen(state, moment)
        if event is not None and event["key"] in seen:
            if not any(isinstance(h, dict) and h.get("parked") and h.get("key") == event["key"]
                       for h in state.get("held") or []):
                decision = {**base, "decision": "repeat"}
                log_decision(root, decision)
                return decision
            # A parked ask (hold_parked) that now reaches CoS typed: it is held already, so it is
            # no new event, but its arrival flushes the hold like any other callback.
            event = None
            base.update({"kind": "flush", "task": "", "name": "", "parked_arrival": True})
        if event is not None:
            seen[event["key"]] = iso(moment)
        state["seen"] = dict(list(seen.items())[-SEEN_KEEP:])
        held = list(state.get("held") or [])
        decision: dict[str, Any] | None
        if in_quiet_hours(moment, root):
            # Overnight alerts are never replayed as pushes; held asks go to the missed log instead.
            _drop_held(root, state, "held_quiet_hours", moment)
            decision = {**base, "decision": "quiet"} if event is not None else None
        elif event is None and not held:
            decision = None   # nothing to push and nothing held: no presence read, no log line
        else:
            seen_presence = presence()
            base.update({"idle_s": seen_presence["idle_s"], "locked": seen_presence["locked"]})
            last = parse_iso(state.get("last_push_at"))
            kinds = [str(h.get("kind")) for h in held] + ([event["kind"]] if event is not None else [])
            ends = window_end(state, kinds)
            in_window = bool(ends and moment < ends)
            if last and not in_window and (moment - last).total_seconds() < WINDOW_SECONDS:
                base["skipped_window"] = True   # an ask after a done push (q1 default (a))
            if seen_presence["state"] != "away":
                if seen_presence["state"] == "present":
                    state["held"] = []   # the owner is at the laptop and sees CoS
                decision = {**base, "decision": seen_presence["state"]} if event is not None else None
            elif in_window:
                if event is not None:
                    state["held"] = held + [_hold_entry(event, moment)]
                    due = window_end(state, kinds) or moment
                    decision = {**base, "decision": "held", "held": len(state["held"]), "flush_due": iso(due)}
                    timer_due = due
                else:
                    decision = None
            else:
                items = held + ([_hold_entry(event, moment)] if event is not None else [])
                decision = _cue(root, state, session_id, items, moment, base, warned=missing)
        write_json(state_path, state)
        if timer_due is not None:   # under the lock: two holds in one second start one timer
            decision["timer"] = start_flush_timer(root, timer_due)   # type: ignore[index]
    if missing and (event is not None or decision is not None):
        started = heal(root, session_id, moment)
        if decision is not None:
            decision["heal"] = started
            if decision.get("cue"):
                # Loud on every cue while the override is missing: the push about to be sent will miss.
                decision["cue"] = f"{decision['cue']} {warn_text(override_line(started))}"
    if decision is not None:
        log_decision(root, {k: v for k, v in decision.items() if k != "cue"})
    return decision


def hold_parked(line: str, root: Path | None = None) -> dict[str, Any]:
    """A callback CoS could not be reached with (cos_outbox.park) becomes a held phone alert.

    Why: the push decision runs in the CoS prompt hook, on the
    line that reaches CoS. An ask parked in the CoS outbox never reached CoS as a prompt, so
    it never pushed, and the owner away from the laptop heard nothing. Now the ask is held
    at park time (key marked seen, so it pushes once), a flush timer starts for the window
    end, and the command-center tick's `flush` is the backstop. Presence is read at flush
    time, as for any hold. Quiet hours log it as missed, never queued for the morning.
    Returns the decision; never raises into the caller (cos_outbox wraps it too)."""
    root = repo_root(root)
    event = classify(line, root)
    if event is None:
        return {"status": "no-event"}
    if not enabled(root):
        return {"status": "off"}
    moment = now_utc()
    base = {"at": iso(moment), "kind": event["kind"], "task": event["task"], "name": event["name"], "parked": True}
    with Lock(root):
        state_path = state_dir(root) / "state.json"
        state = read_json(state_path, {})
        seen = _seen(state, moment)
        if event["key"] in seen:
            out = {**base, "decision": "repeat"}
            log_decision(root, out)
            return {"status": "repeat", **out}
        seen[event["key"]] = iso(moment)
        state["seen"] = dict(list(seen.items())[-SEEN_KEEP:])
        if in_quiet_hours(moment, root):
            if event["kind"] != "done":
                append_jsonl(state_dir(root) / "missed.jsonl", {"at": iso(moment), "kind": event["kind"],
                                                               "task": event["task"], "message": event["text"],
                                                               "reason": "parked_quiet_hours"})
            write_json(state_path, state)
            out = {**base, "decision": "quiet"}
            log_decision(root, out)
            return {"status": "quiet", **out}
        held = [h for h in state.get("held") or [] if isinstance(h, dict)]
        state["held"] = held + [{**_hold_entry(event, moment), "parked": True}]
        due = window_end(state, [str(h.get("kind")) for h in state["held"]]) or moment
        if due < moment:
            due = moment
        write_json(state_path, state)
        timer = start_flush_timer(root, due)
    out = {**base, "decision": "held-parked", "held": len(state["held"]), "flush_due": iso(due), "timer": timer}
    log_decision(root, out)
    return {"status": "held", **out}


def window_end(state: dict[str, Any], kinds: list[str]) -> datetime | None:
    """When the push window ends for alerts of these kinds, or None with no push yet.
    Ten minutes after the last push, except that an ask (question, waiting, ruling, blocked,
    failed) waits only ASK_GAP_SECONDS after a finished-report push (q1 default (a),
    rt-000000000208): a ruling 2.5 minutes after a done push pushes at once, and one
    held at +1 minute flushes at +2."""
    last = parse_iso(state.get("last_push_at"))
    if last is None:
        return None
    if state.get("last_push_kind") == "done" and any(RANK.get(k, 2) < 2 for k in kinds):
        return last + timedelta(seconds=ASK_GAP_SECONDS)
    return last + timedelta(seconds=WINDOW_SECONDS)


def owe_line(root: Path, line: str) -> None:
    """Keep an owner line a Stop block could not show; the next CoS callback's context carries it."""
    path = state_dir(root) / "owed-lines.json"
    owed = [x for x in read_json(path, []) if isinstance(x, str)]
    if line not in owed:
        write_json(path, (owed + [line])[-3:])


def take_owed_lines(root: Path) -> list[str]:
    path = state_dir(root) / "owed-lines.json"
    owed = [x for x in read_json(path, []) if isinstance(x, str)]
    if owed:
        try:
            path.unlink()
        except OSError:
            pass
    return owed


def owed_text(root: Path | None = None) -> str:
    """The owed owner lines for a CoS prompt the owner typed (no push decision runs for those)."""
    root = repo_root(root)
    return " ".join(f"switchboard phone push: a push missed earlier. {warn_text(line)}" for line in take_owed_lines(root))


def cue(prompt: str, session_id: str, root: Path | None = None) -> str:
    """The context line for surface-context.py: the cue plus any owed owner line, or "" (nothing this prompt)."""
    root = repo_root(root)
    decision = decide(prompt, session_id, root)
    text = str((decision or {}).get("cue") or "")
    owed = take_owed_lines(root)
    for line in owed:
        if line in text:
            continue
        note = f"switchboard phone push: a push missed earlier. {warn_text(line)}"
        text = f"{text} {note}".strip()
    return text


# --- the flush at the window end ---------------------------------------------------------

def start_flush_timer(root: Path, due: datetime) -> str:
    """One detached `flush --at <due>` per window; later holds in the same window reuse it.
    The command-center tick runs `flush` too, so a timer that dies costs one tick, not the alert."""
    if os.environ.get("SWITCHBOARD_PHONE_PUSH_NO_TIMER") == "1" or os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return "skipped"
    marker = state_dir(root) / "flush-timer.json"
    current = read_json(marker, {})
    started = parse_iso(current.get("started_at")) if isinstance(current, dict) else None
    if (isinstance(current, dict) and current.get("due") == iso(due) and started
            and (now_utc() - started).total_seconds() < FLUSH_MAX_WAIT):
        return "running"
    cmd = [sys.executable, str(Path(__file__).resolve()), "flush", "--at", iso(due)]
    env = {**os.environ, "SWITCHBOARD_PHONE_PUSH_ROOT": str(root)}
    # Own process group with no console: the hook that holds the alert exits at once, and a
    # console-less start must not open a window (CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW).
    flags = {"creationflags": 0x08000200} if os.name == "nt" else {"start_new_session": True}
    try:
        state_dir(root).mkdir(parents=True, exist_ok=True)
        with open(state_dir(root) / "flush-timer.log", "ab") as log:
            proc = subprocess.Popen(cmd, cwd=str(root), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    close_fds=True, **flags)
    except OSError as error:
        return f"failed: {error}"
    write_json(marker, {"pid": proc.pid, "due": iso(due), "started_at": iso(now_utc())})
    return "started"


def flush_text(held: list[dict[str, Any]]) -> str:
    """The CoS line that makes the hook flush the hold. No rt- id, so it is no push event itself."""
    order = sorted(range(len(held)), key=lambda i: (RANK.get(held[i].get("kind"), 2), -i))
    named = []
    for i in order[:3]:
        item = held[i]
        stamp = parse_iso(item.get("at"))
        when = f" ({local_time(stamp).strftime('%I:%M %p').lstrip('0')} {zone_label(stamp)})".replace(" )", ")") if stamp else ""
        named.append(f"{item.get('name') or 'A worker'} {LABELS.get(str(item.get('kind')), 'reported')}{when}")
    more = f"; plus {len(held) - 3} more" if len(held) > 3 else ""
    count = f"{len(held)} phone alert{'' if len(held) == 1 else 's'}"
    return (f"{FLUSH_TAG} {count} held past the 10-minute push limit: {'; '.join(named)}{more}. "
            "Do not route this message. Follow the switchboard phone push cue if one came with it, otherwise do nothing. "
            "Reply in one short line.")


def send_flush_line(root: Path, text: str) -> dict[str, Any]:
    """Send `text` to the live CoS by cmux agent message (owner_tabs.py, the next-up digest's path)."""
    script = root / "system" / "scripts" / "owner_tabs.py"

    def run(args: list[str], timeout: float) -> tuple[int, dict[str, Any]]:
        try:
            out = subprocess.run([sys.executable, str(script), *args], cwd=str(root), capture_output=True, text=True,
                                 timeout=timeout, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as error:
            return 1, {"reason": str(error)[:200]}
        try:
            data = json.loads(out.stdout or "{}")
        except ValueError:
            data = {"reason": (out.stdout or out.stderr).strip()[:200]}
        return out.returncode, data if isinstance(data, dict) else {}

    _, target = run(["cos-target"], 30)
    ref = str(target.get("ref") or "")
    agent = str(target.get("agent") or "")
    if not ref:
        return {"ok": False, "reason": "no CoS tab"}
    if agent and agent != "claude":
        return {"ok": False, "reason": f"CoS runs {agent}; only Claude Code can push", "ref": ref}
    code, sent = run(["message", "--ref", ref, "--from", FLUSH_SENDER, "--text", text], 60)
    return {"ok": code == 0 and bool(sent.get("ok")), "ref": ref,
            **({} if code == 0 else {"reason": str(sent.get("reason") or f"exit {code}")})}


def flush(root: Path | None = None, at: datetime | None = None) -> dict[str, Any]:
    """Send CoS the flush line when the window has ended with alerts held, else say why not."""
    root = repo_root(root)
    if at is not None:
        wait = (at - now_utc()).total_seconds() + FLUSH_GRACE_SECONDS
        if wait > FLUSH_MAX_WAIT:
            return {"status": "bad-time", "at": iso(at)}
        if wait > 0:
            import time
            time.sleep(wait)
    if not enabled(root):
        return {"status": "off"}
    moment = now_utc()
    held: list[dict[str, Any]] = []
    with Lock(root):
        state_path = state_dir(root) / "state.json"
        state = read_json(state_path, {})
        held = [h for h in state.get("held") or [] if isinstance(h, dict)]
        if not held:
            return {"status": "nothing-held"}
        ends = window_end(state, [str(h.get("kind")) for h in held])
        sent = parse_iso(state.get("flush_sent_at"))
        if in_quiet_hours(moment, root):
            _drop_held(root, state, "held_quiet_hours", moment)
            out: dict[str, Any] = {"status": "quiet", "dropped": len(held)}
        elif ends and moment < ends:
            return {"status": "in-window", "held": len(held), "due": iso(ends)}
        elif sent and (moment - sent).total_seconds() < WINDOW_SECONDS:
            # One flush line per window: a later push opens a new window at least 10 minutes on.
            return {"status": "already-sent", "held": len(held), "flush_sent_at": iso(sent)}
        else:
            seen_presence = presence()
            if seen_presence["state"] == "present":
                state["held"] = []   # the owner is at the laptop and sees CoS
                out = {"status": "present", "held": len(held), "idle_s": seen_presence["idle_s"]}
            elif seen_presence["state"] == "unknown":
                return {"status": "presence-unknown", "held": len(held)}
            elif not claude_leg(root):
                # app only: push the hold now, from here, and type nothing into CoS.
                pushed = _cue(root, state, "", held, moment, {"at": iso(moment), "kind": "flush"})
                out = {"status": "pushed", "held": len(held), "app": pushed.get("app"), "idle_s": seen_presence["idle_s"]}
            else:
                state["flush_sent_at"] = iso(moment)
                out = {"status": "due", "held": len(held), "idle_s": seen_presence["idle_s"]}
        write_json(state_path, state)
    if out["status"] == "due":
        result = send_flush_line(root, flush_text(held))
        out.update({"status": "sent" if result.get("ok") else "send-failed",
                    **{k: v for k, v in result.items() if k != "ok"}})
        if not result.get("ok"):
            with Lock(root):   # the next tick retries
                state = read_json(state_dir(root) / "state.json", {})
                if state.get("flush_sent_at") == iso(moment):
                    state.pop("flush_sent_at", None)
                    write_json(state_dir(root) / "state.json", state)
    log_decision(root, {"at": iso(moment), "kind": "flush", "decision": f"flush-{out['status']}",
                        **{k: v for k, v in out.items() if k != "status"}})
    return out


# --- the missed-push check ---------------------------------------------------------------

def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return ""


def push_calls(transcript_path: str, since: datetime) -> list[dict[str, Any]]:
    """PushNotification calls at or after `since`, each with its outcome."""
    calls: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    try:
        handle = open(transcript_path, encoding="utf-8")
    except OSError:
        return []
    floor = since - timedelta(seconds=5)
    with handle:
        for line in handle:
            if TOOL not in line and "tool_result" not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            stamp = parse_iso(record.get("timestamp"))
            if stamp and stamp < floor:
                continue
            content = (record.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use" and part.get("name") == TOOL:
                    use_id = str(part.get("id") or len(order))
                    calls[use_id] = {"message": str((part.get("input") or {}).get("message") or ""), "outcome": "no_result"}
                    order.append(use_id)
                elif part.get("type") == "tool_result" and str(part.get("tool_use_id") or "") in calls:
                    calls[str(part["tool_use_id"])]["outcome"] = outcome_of(record.get("toolUseResult"), _result_text(part.get("content")))
    return [calls[i] for i in order]


def outcome_of(data: Any, text: str) -> str:
    if isinstance(data, dict):
        if data.get("pushSent") is True:
            return "sent"
        if data.get("disabledReason"):
            return str(data["disabledReason"])
    lowered = (text or "").lower()
    if "mobile push requested" in lowered:
        return "sent"
    if "disabled in /config" in lowered:
        return "config_off"
    if "terminal is active" in lowered:
        return "user_present"
    if "remote control inactive" in lowered:
        return "no_transport"
    return "unknown"


def _unsent(root: Path, item: dict[str, Any]) -> None:
    """A cued push that never went out: free the 10-minute window it took and hold what it covered again."""
    state_path = state_dir(root) / "state.json"
    state = read_json(state_path, {})
    if state.get("last_push_at") == item.get("cued_at"):   # no later push has taken the window since
        state["last_push_at"] = item.get("prev_push_at")
        state["last_push_kind"] = item.get("prev_push_kind")
    # Each re-hold counts; after two unsent pushes an alert stays only in the missed log, so a
    # CoS that keeps ignoring cues does not get a flush line every window.
    covered = [{**c, "retries": int(c.get("retries") or 0) + 1} for c in item.get("covered") or []
               if isinstance(c, dict) and int(c.get("retries") or 0) < 1]
    known = {h.get("key") for h in state.get("held") or []}
    state["held"] = [c for c in covered if c.get("key") not in known] + list(state.get("held") or [])
    write_json(state_path, state)


MISS_FIXES = ("user_present", "no_transport", "config_off")


def miss_line(root: Path, reason: str, session_id: str) -> str:
    """The owner line for one missed push, naming the fix for its reason."""
    if reason == "user_present" and override_missing(root):
        return override_line(heal(root, session_id))
    if reason == "user_present":
        return (f"⚠️ Phone push missed: Claude Code said 'this terminal is active' although CoS runs with "
                f"{PRESENCE_ENV}=1, so a Claude Code update may have dropped that switch. Fix: dispatch "
                f"switchboard-maintenance to recheck the switch. Log: .state/phone-push/missed.jsonl")
    if reason == "no_transport":
        return ("⚠️ Phone push missed: Remote Control is off in this CoS. Fix: type /rc in CoS, or run "
                f"{RESTART_COMMAND}. Log: .state/phone-push/missed.jsonl")
    return ("⚠️ Phone push missed: push is turned off in Claude Code. Fix: /config, turn on 'Push when Claude "
            "decides'. Log: .state/phone-push/missed.jsonl")


def audit(session_id: str, transcript_path: str, stop_hook_active: bool = False,
          root: Path | None = None) -> dict[str, Any]:
    """Settle this session's pending cues. {"repeat": reason} asks the Stop hook to repeat an ignored cue."""
    root = repo_root(root)
    path = pending_path(root, session_id)
    if not path.exists():
        return {"pending": 0}
    moment = now_utc()
    keep: list[dict[str, Any]] = []
    settled: list[dict[str, Any]] = []
    block = ""
    # The lock covers the pending file too: a queued callback's cue written while this Stop
    # runs must survive the rewrite below (code review, rt-000000000203).
    with Lock(root):
        pending = [p for p in read_json(path, []) if isinstance(p, dict)]
        for item in pending:
            cued_at = parse_iso(item.get("cued_at")) or moment
            calls = push_calls(transcript_path, cued_at)
            match = next((c for c in calls if c["message"].strip() == str(item.get("message") or "").strip()), None)
            match = match or (calls[0] if calls else None)
            row = {"at": iso(moment), "id": item.get("id"), "kind": item.get("kind"), "task": item.get("task"),
                   "message": item.get("message"), "session": session_id, "cued_at": item.get("cued_at")}
            failed = ""
            if match:
                outcome = match["outcome"]
                if outcome == "no_result" and moment - cued_at < PENDING_TTL:
                    keep.append(item)   # the call is still running
                    continue
                settled.append({**row, "outcome": outcome})
                failed = "" if outcome == "sent" else outcome
            elif moment - cued_at >= PENDING_TTL:
                settled.append({**row, "outcome": "expired"})
                failed = "expired"
            elif not item.get("forced") and not stop_hook_active and not block:
                item["forced"] = True
                keep.append(item)
                block = (f"switchboard phone push: this turn's cue was not acted on. Call the {TOOL} tool once now with "
                         f"exactly this message, then stop: \"{item.get('message')}\"")
                settled.append({**row, "outcome": "repeated"})
            else:
                settled.append({**row, "outcome": "ignored"})
                failed = "ignored"
            if failed:
                append_jsonl(state_dir(root) / "missed.jsonl", {**row, "reason": failed})
                _unsent(root, item)
                # Every miss is loud (rt-000000000207: five misses reached nobody,
                # because only the weekday digest named them). One line per miss, unless the cue
                # already carried the override warning or a block is already going out.
                if failed in MISS_FIXES and not item.get("warned"):
                    line = miss_line(root, failed, session_id)
                    if not stop_hook_active and not block:
                        block = (f"switchboard phone push: the push did not reach the phone. Print this line to the owner, "
                                 f"verbatim, then stop: \"{line}\"")
                    else:   # no Stop block this time: the next CoS callback carries the line
                        owe_line(root, line)
        if keep:
            write_json(path, keep)
        else:
            try:
                path.unlink()
            except OSError:
                pass
    for row in settled:
        log_decision(root, {**row, "decision": "audit"})
    out: dict[str, Any] = {"pending": len(keep), "settled": settled}
    if block:
        out["repeat"] = block
    return out


# --- reporting ---------------------------------------------------------------------------

def missed_since(root: Path, since: datetime | None) -> list[dict[str, Any]]:
    rows = []
    try:
        lines = (state_dir(root) / "missed.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        stamp = parse_iso(row.get("at"))
        if since is None or (stamp and stamp >= since):
            rows.append(row)
    return rows


def digest_line(root: Path | None = None, since: datetime | None = None) -> str:
    """"Phone push: 2 missed since 1:05 PM PT (user_present 2). Log: .state/phone-push/missed.jsonl", or ""."""
    root = repo_root(root)
    if since is None:
        since = now_utc() - timedelta(hours=24)
    rows = missed_since(root, since)
    if not rows:
        return ""
    reasons: dict[str, int] = {}
    for row in rows:
        reasons[str(row.get("reason"))] = reasons.get(str(row.get("reason")), 0) + 1
    first = min((parse_iso(r.get("at")) for r in rows if parse_iso(r.get("at"))), default=since)
    when = f"{local_time(first).strftime('%I:%M %p').lstrip('0')} {zone_label(first)}".rstrip()
    why = ", ".join(f"{k} {v}" for k, v in sorted(reasons.items()))
    return (f"Phone push: {len(rows)} missed since {when} ({why}). "
            f"Log: .state/phone-push/missed.jsonl")


def unseen_digest_line(root: Path | None = None) -> str:
    """The digest line for missed pushes no digest has shown yet, then marks them shown."""
    root = repo_root(root)
    stamp = state_dir(root) / "digest-shown.json"
    shown = parse_iso(read_json(stamp, {}).get("through"))
    rows = [r for r in missed_since(root, None) if parse_iso(r.get("at")) and (shown is None or parse_iso(r["at"]) > shown)]
    if not rows:
        return ""
    newest = max(parse_iso(r["at"]) for r in rows)
    first = min(parse_iso(r["at"]) for r in rows)
    line = digest_line(root, first)
    try:
        write_json(stamp, {"through": iso(newest)})
    except OSError:
        pass
    return line


def status(root: Path) -> dict[str, Any]:
    state = read_json(state_dir(root) / "state.json", {})
    try:
        recent = (state_dir(root) / "decisions.jsonl").read_text(encoding="utf-8").splitlines()[-10:]
    except OSError:
        recent = []
    moment = now_utc()
    return {"setting": setting(root), "enabled": enabled(root), "quiet_hours": in_quiet_hours(moment, root),
            "presence": presence(), "last_push_at": state.get("last_push_at"), "held": len(state.get("held") or []),
            "flush_sent_at": state.get("flush_sent_at"), "flush_timer": read_json(state_dir(root) / "flush-timer.json", {}),
            "recent": [json.loads(line) for line in recent if line.strip()], "claude_leg": claude_leg(root)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("cue")
    c.add_argument("--session-id", default="")
    c.add_argument("--prompt-file", default="-")
    a = sub.add_parser("audit")
    a.add_argument("--session-id", required=True)
    a.add_argument("--transcript-path", required=True)
    a.add_argument("--stop-hook-active", action="store_true")
    sub.add_parser("status")
    d = sub.add_parser("digest-line")
    d.add_argument("--since", default="")
    f = sub.add_parser("flush")
    f.add_argument("--at", default="", help="sleep until this window end first (the timer a hold starts)")
    args = parser.parse_args(argv)
    root = repo_root()
    if args.command == "flush":
        try:  # a console-less timer must not open a window per child process
            sys.path.insert(0, str(SCRIPTS))
            import no_window  # noqa: PLC0415
            no_window.install()
        except Exception:
            pass
        at = parse_iso(args.at) if args.at else None
        print(json.dumps(flush(root, at), ensure_ascii=False))
        return 0
    if args.command == "cue":
        prompt = sys.stdin.read() if args.prompt_file == "-" else Path(args.prompt_file).read_text(encoding="utf-8")
        print(json.dumps(decide(prompt, args.session_id, root) or {"decision": "none"}, ensure_ascii=False))
    elif args.command == "audit":
        print(json.dumps(audit(args.session_id, args.transcript_path, args.stop_hook_active, root), ensure_ascii=False))
    elif args.command == "status":
        print(json.dumps(status(root), indent=1, ensure_ascii=False))
    else:
        line = digest_line(root, parse_iso(args.since) if args.since else None)
        if line:
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())

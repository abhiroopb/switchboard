#!/usr/bin/env python3
"""dropbox_drift.py: tell CoS when Dropbox has rewritten the switchboard checkout behind git.

Why (rt-a6f76764c45b): when Dropbox is reinstalled while its uploads are stuck, its
re-check can keep the older online copy of every file this machine changed and rename
the newer local file to "<name> (<Device>'s conflicted copy <date>).<ext>". Tracked
files can go missing (dispatch.py, report-to-cos.sh, router.yaml, AGENTS.md among
them) or hold older content, conflicted copies pile up beside them, gitignored owner
files under local/ go back to an older copy, files deleted on purpose come back, and
the background runner can log "Tasks file not found" every tick with nobody told.
This check finds that state early and sends CoS one urgent line.

    python3 system/scripts/dropbox_drift.py check [--alert] [--json] [--repo PATH]

It looks for three signs, all read-only:

  conflicted copies   any file or folder under the checkout whose name holds
                      "conflicted copy" (Dropbox's rename), outside .git and the
                      bulky scratch and build folders in SKIP_DIRS
  tracked drift       on the main checkout, tracked files deleted (DELETED_LIMIT or
                      more) or changed (MODIFIED_LIMIT or more) outside any commit;
                      workers write their own worktrees, so main rarely has more
                      than a few hand edits
  core files missing  any file in CORE_FILES absent from the working tree
  config off HEAD     any file in WATCHED_CONFIG (system/config/router.yaml) that
                      differs from git HEAD on the main checkout, staged or not:
                      on its own, with no other sign (rt-5173ebc3e043). Holds live in
                      `dispatch.py hold`, never in router.yaml, so a router.yaml that
                      is not HEAD is either a hand edit nobody committed or Dropbox
                      putting an old copy back; both need a look

With --alert, a problem sends CoS one urgent line through report-to-cos.sh, once per
distinct finding and again at most every ALERT_REPEAT_HOURS while it lasts; a clean
check clears it. State lives in .state/dropbox-drift.json. Exit 0 when clean, 1 when
drift is found (0 under --alert, because the alert carries it), 2 on a usage error.

The background runner also starts this check straight from git HEAD
(`git show HEAD:system/scripts/dropbox_drift.py`) when its own tasks file is missing,
so the alert still goes out when Dropbox has removed the working copy of this script.
It never changes, restores, or deletes a file: the fix stays a reviewed step.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

MARKER = "conflicted copy"
# Never walked: git's own store, the per-task scratch (180k+ files on Windows),
# dependency and bytecode folders. A Dropbox conflict there does not break switchboard.
SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv"})
SKIP_PATHS = frozenset({".amp/in"})
DELETED_LIMIT = 3
MODIFIED_LIMIT = 15
CORE_FILES = (
    "AGENTS.md",
    "system/background-tasks.yaml",
    "system/config/router.yaml",
    "system/scripts/dispatch.py",
    "system/scripts/report-to-cos.sh",
    "system/scripts/router-dispatch.sh",
    "system/scripts/running-task-state.py",
    ".claude/settings.json",
)
# Config whose working copy must match git HEAD (rt-5173ebc3e043): a hand-edited TEMP
# hold in router.yaml was reverted by CoS, then put back by a worker that took the revert
# for Dropbox, and no worker started for hours.
WATCHED_CONFIG = ("system/config/router.yaml",)
STATE_FILE = ".state/dropbox-drift.json"
ALERT_REPEAT_HOURS = 6
CLEAR_AFTER_CLEAN = 2  # clean checks in a row before an alert counts as resolved
GIT_TIMEOUT = 60
# Paths whose names never go into a CoS line (people, sensitive notes, owner files,
# and private workstreams from system/config/private-workstreams.txt).
PRIVATE_PREFIXES = ("people/", "notes/sensitive/", "local/")
SHOW = 4  # names quoted in the alert line
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def repo_root(start: Path | None = None) -> Path:
    """The checkout this runs in, from git (never this file's own path)."""
    try:
        done = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(start or Path.cwd()),
                              capture_output=True, text=True, creationflags=NO_WINDOW, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise SystemExit("dropbox_drift: git did not answer; pass --repo")
    if done.returncode != 0 or not done.stdout.strip():
        raise SystemExit("dropbox_drift: not inside a git checkout; pass --repo")
    return Path(done.stdout.strip())


def find_conflicts(repo: Path) -> list[str]:
    hits: list[str] = []
    for current, dirs, files in os.walk(repo):
        rel_dir = Path(current).relative_to(repo).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        keep = []
        for name in dirs:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if name in SKIP_DIRS or rel in SKIP_PATHS:
                continue
            if MARKER in name.lower():
                hits.append(rel + "/")
                continue  # the copied folder's contents are one finding
            keep.append(name)
        dirs[:] = keep
        hits.extend(f"{rel_dir}/{n}" if rel_dir else n for n in files if MARKER in n.lower())
    return sorted(hits)


def tracked_drift(repo: Path) -> dict[str, list[str]]:
    """Tracked files deleted or changed in the working tree, from one git status call.

    --no-optional-locks keeps git from refreshing the index, so this never holds
    .git/index.lock while a worker lands on main. Only the working-tree column
    counts: a staged `git rm` or an unmerged path is git's own doing."""
    out: dict[str, list[str]] = {"deleted": [], "modified": [], "config": [], "error": []}
    try:
        done = subprocess.run(["git", "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=no"],
                              cwd=str(repo), capture_output=True, creationflags=NO_WINDOW, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        out["error"].append(f"git status took over {GIT_TIMEOUT} s")
        return out
    except OSError as exc:
        out["error"].append(f"git not runnable: {exc}")
        return out
    if done.returncode != 0:
        out["error"].append(done.stderr.decode("utf-8", "replace").strip()[:200] or "git status failed")
        return out
    entries = done.stdout.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            i += 1  # a rename or copy carries its source path as the next entry
        if "U" in code or code in ("DD", "AA"):
            continue  # unmerged: a merge in progress, not Dropbox
        if path in WATCHED_CONFIG and code.strip():
            out["config"].append(path)  # staged or not: any copy that is not HEAD
        if code[1] == "D":
            out["deleted"].append(path)
        elif code[1] in "MT":
            out["modified"].append(path)
    return out


def check(repo: Path) -> dict[str, Any]:
    conflicts = find_conflicts(repo)
    drift = tracked_drift(repo)
    missing = [rel for rel in CORE_FILES if not (repo / rel).exists()]
    reasons: list[str] = []
    kinds: list[str] = []
    if conflicts:
        kinds.append("conflicts")
        reasons.append(f"{len(conflicts)} Dropbox conflicted cop{'y' if len(conflicts) == 1 else 'ies'}")
    if missing:
        kinds.append("missing")
        reasons.append(f"{len(missing)} core file{'' if len(missing) == 1 else 's'} missing")
    if len(drift["deleted"]) >= DELETED_LIMIT:
        kinds.append("deleted")
        reasons.append(f"{len(drift['deleted'])} tracked files deleted outside git")
    if len(drift["modified"]) >= MODIFIED_LIMIT:
        kinds.append("modified")
        reasons.append(f"{len(drift['modified'])} tracked files changed outside git")
    if drift["config"]:
        kinds.append("config")
        reasons.append(f"{', '.join(drift['config'])} differs from git HEAD")
    if drift["error"]:
        kinds.append("git-error")
        reasons.append("git status failed: " + drift["error"][0])
    return {
        "status": "drift" if reasons else "ok",
        "reasons": reasons,
        "kinds": kinds,
        "conflicts": conflicts,
        "missing": missing,
        "deleted": drift["deleted"],
        "modified": drift["modified"],
        "config": drift["config"],
        "checked_at": iso(now_utc()),
    }


def signature(report: dict[str, Any]) -> str:
    """What changed enough to tell CoS again: the set of signs, not their exact counts."""
    return "|".join(sorted(report["kinds"])) + "|" + ",".join(report["missing"]) + "|" + ",".join(report.get("config") or [])


def private_prefixes(repo: Path) -> tuple[str, ...]:
    extra: list[str] = []
    try:
        for line in (repo / "system/config/private-workstreams.txt").read_text(encoding="utf-8").splitlines():
            slug = line.split("#", 1)[0].strip()
            if slug:
                extra += [f"workstreams/{slug}/", f"workstreams/_archive/{slug}/"]
    except OSError:
        pass
    return PRIVATE_PREFIXES + tuple(extra)


def alert_text(report: dict[str, Any], private: tuple[str, ...] = PRIVATE_PREFIXES) -> str:
    if report["kinds"] == ["config"]:
        return config_alert_text(report)
    named_ok = [p for p in report["missing"] + report["deleted"] + report["conflicts"]
                if not p.lower().startswith(tuple(x.lower() for x in private))]
    examples = named_ok[:SHOW]
    named = f" (for example {', '.join(examples)})" if examples else ""
    return ("Dropbox has rewritten the switchboard folder behind git: " + "; ".join(report["reasons"]) + named + ". "
            "Workers and commits on main may now run on old or missing files. "
            "Options: (a) hold new workers and dispatch a switchboard-maintenance restore (compare each conflicted copy "
            "with git HEAD and the original, keep the newest, move proven-redundant copies to the Recycle Bin); "
            "(b) look first with python3 system/scripts/dropbox_drift.py check --json. "
            "Lean: a because a worker that lands on reverted files can commit the old versions.")


def config_alert_text(report: dict[str, Any]) -> str:
    """The line for watched config off HEAD with no other Dropbox sign."""
    files = ", ".join(report.get("config") or [])
    return (f"{files} differs from git HEAD on the main checkout. Holds live only in dispatch.py hold, never in "
            "router.yaml, so this is a hand edit nobody committed or Dropbox putting back an old copy; either way "
            "dispatch may be running on settings nobody chose. See it with git diff -- system/config/router.yaml. "
            "Options: (a) dispatch a switchboard-maintenance check that restores HEAD, or commits the edit if the owner "
            "wants it, and moves any hold into dispatch.py hold on; (b) leave it while the owner decides. "
            "Lean: a because an uncommitted config edit can leave a hold stuck on overnight.")


def read_state(repo: Path) -> dict[str, Any]:
    try:
        return json.loads((repo / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(repo: Path, state: dict[str, Any]) -> bool:
    """Best effort: a locked state file (Dropbox or a scanner holding it) never stops an alert."""
    try:
        _write_state(repo, state)
        return True
    except OSError as exc:
        print(f"dropbox_drift: state not saved ({exc.__class__.__name__}: {exc})", file=sys.stderr)
        return False


def _write_state(repo: Path, state: dict[str, Any]) -> None:
    path = repo / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(state, indent=1) + "\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def send_cos_alert(repo: Path, text: str) -> bool:
    """One urgent CoS line through report-to-cos.sh, the path local_backup.py health uses."""
    if os.environ.get("SWITCHBOARD_TEST_SANDBOX") == "1":
        return False
    script = repo / "system/scripts/report-to-cos.sh"
    if not script.exists():
        return False  # Dropbox took the sender too; the state file and the log still show it
    # This runs the working-tree copy, which Dropbox may have reverted; a copy too old
    # for these flags fails, the stamp is cleared, and the next tick tries again.
    # One task id per send: report-to-cos.sh treats a second report on a terminal id as
    # already delivered and sends nothing, so a per-day id would drop every later alert.
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    env = {k: v for k, v in os.environ.items() if not k.startswith("SWITCHBOARD_WORKER")}
    env["REPORT_TO_COS_NO_HOOKS"] = "1"
    cmd = ["bash", str(script), "--task-id", f"dropbox-drift-{stamp}", "--origin", "cos",
           "--workstream", "switchboard-maintenance", "--status", "blocked", "--urgent", "--create-if-missing", text]
    try:
        done = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, env=env, timeout=180,
                              stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def alert_if_needed(repo: Path, report: dict[str, Any], send: Callable[[Path, str], bool] = send_cos_alert,
                    now: datetime | None = None) -> bool:
    """Send one CoS line per distinct finding, repeated at most every ALERT_REPEAT_HOURS.

    CLEAR_AFTER_CLEAN clean checks in a row clear it, so a count hovering at a limit
    (a folder moved by hand on main, then committed) does not alert on every crossing."""
    now = now or now_utc()
    state = read_state(repo)
    state["last_checked_at"] = iso(now)
    state["last_status"] = report["status"]
    state["last_reasons"] = report["reasons"]
    if report["status"] == "ok":
        state["last_kinds"] = []
        state["clean_streak"] = int(state.get("clean_streak") or 0) + 1
        if state["clean_streak"] >= CLEAR_AFTER_CLEAN:
            state.pop("alert_signature", None)
            state.pop("alert_sent_at", None)
        write_state(repo, state)
        return False
    state["clean_streak"] = 0
    seen_before = "config" in (state.get("last_kinds") or [])
    state["last_kinds"] = report["kinds"]
    if report["kinds"] == ["config"] and not seen_before:
        # A landing that touches router.yaml can show it off HEAD for a moment (file
        # written, index not yet updated): a config-only finding alerts only when the
        # next check, 30 minutes on, still sees it (code review, rt-5173ebc3e043).
        write_state(repo, state)
        return False
    sig = signature(report)
    last = parse_iso(state.get("alert_sent_at"))
    if state.get("alert_signature") == sig and last and now - last < timedelta(hours=ALERT_REPEAT_HOURS):
        write_state(repo, state)
        return False
    # Stamped before the send: a job time limit can kill this mid-send, and a lost
    # stamp would send the line again on every tick.
    state["alert_signature"] = sig
    state["alert_sent_at"] = iso(now)
    write_state(repo, state)
    sent = send(repo, alert_text(report, private_prefixes(repo)))
    if not sent:
        state = read_state(repo)
        state.pop("alert_signature", None)
        state.pop("alert_sent_at", None)
        state["last_alert_failed_at"] = iso(now)
        write_state(repo, state)
    return sent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, default=None, help="switchboard checkout (default: from git in the cwd)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("check", help="look for Dropbox drift; read-only")
    run.add_argument("--alert", action="store_true", help="send CoS one urgent line when drift is found")
    run.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)
    repo = (args.repo or repo_root()).resolve()
    report = check(repo)
    if args.json:
        print(json.dumps(report, indent=1))
    elif report["status"] == "ok":
        print("ok: no Dropbox conflicted copies, no tracked drift, core files present")
    else:
        print("drift: " + "; ".join(report["reasons"]))
        for label in ("config", "missing", "deleted", "modified", "conflicts"):
            for rel in report[label][:20]:
                print(f"  {label}: {rel}")
    if args.alert:
        sent = alert_if_needed(repo, report)
        if report["status"] != "ok":
            print("alert sent to CoS" if sent else "alert not sent (already sent recently, or no sender)")
        return 0
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())

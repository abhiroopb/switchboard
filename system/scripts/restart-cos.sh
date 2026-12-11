#!/usr/bin/env bash
# restart-cos.sh: restart the live CoS onto its same session with the CoS launch env
# (CLAUDE_CODE_DISABLE_NOTIFICATION_PRESENCE_CHECK=1, SWITCHBOARD_COS_REMOTE_CONTROL_LAUNCH=1) and
# --remote-control CoS, only while CoS is idle.
#
#   bash system/scripts/restart-cos.sh                    # restart now if CoS is idle, else give up
#   bash system/scripts/restart-cos.sh --when-idle 1800   # wait up to 30 minutes for an idle CoS
#   bash system/scripts/restart-cos.sh --expect-session S # only if CoS still runs session S
#   bash system/scripts/restart-cos.sh --if-bare          # only if CoS's command line has no --remote-control
#   bash system/scripts/restart-cos.sh --dry-run          # print the plan and the line, touch nothing
#
# Why: wmux's session restore (after a
# reboot or a wmux restart) types a bare `claude --resume <id>` into each Claude pane, and it
# has no setting for env or flags. The sign-in task then kept that CoS (it is live), so CoS ran
# without the presence-check override and every PushNotification came back "this terminal is
# active". The phone-push hook (cos_phone_push.py heal) now starts this script on its own when
# it sees CoS running without the override; the owner can also run it by hand.
#
# Steps: find the CoS tab (owner_tabs.py cos-target) and its Claude session (wmux agent-state,
# else system/state/cos-surface.json). Wait until CoS has been idle with an empty composer on
# two reads RESTART_COS_SETTLE_SECONDS apart (default 20), checked by cmux-inject-guard.sh. Send
# `/exit` through the guard, wait for the pane's shell prompt, then type the line from
# cmux-helpers.sh cos_restart_command (PowerShell or POSIX form, from the prompt it sees). Wait
# for Claude's footer, then for a new Remote Control record in the session transcript.
#
# --if-bare (launch-cos.sh --at-logon after it keeps a restored CoS): read the command line of
# the Claude process that runs the CoS session. A switchboard launch always carries --remote-control
# with the override, so a line without it is a wmux restore or a hand-typed claude. No such
# process found means unknown: nothing restarts (the phone-push hook still catches it).
#
# Exit codes: 0 restarted (Remote Control confirmed), 1 failed, 2 bad arguments, 3 CoS never
# idle within --when-idle (nothing typed), 4 no CoS tab or no session, 5 the session changed,
# 6 locked by another run, 7 restarted but Remote Control not confirmed, 8 the launch line failed
# and a bare `claude --resume` brought CoS back without the override, 9 a fresh CoS was opened
# beside the tab. Any failure after /exit goes through recover(), so CoS is never left down
# silently. Every run appends one line to .state/phone-push/restart-cos.jsonl.
# Switches: SWITCHBOARD_COS_RESTART=off (environment or local/machines/<MACHINE>.env) skips every run.
# Tests: system/scripts/test_restart_cos.py.
set -uo pipefail
# Git Bash rewrites a lone "/exit" argument into "C:/Program Files/Git/exit" when it calls a
# native program. Only that argument is excluded; every path still converts.
export MSYS2_ARG_CONV_EXCL="/exit${MSYS2_ARG_CONV_EXCL:+;$MSYS2_ARG_CONV_EXCL}"

say() { printf '[restart-cos %s] %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$*"; }

CODE_ROOT="$(git rev-parse --show-toplevel 2>/dev/null)" || { say "failed: run inside the switchboard repo"; exit 2; }
common="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || common="$CODE_ROOT/.git"
COS_ROOT="${RESTART_COS_ROOT:-$(dirname "$common")}"
[[ -d "$COS_ROOT/system" ]] || COS_ROOT="$CODE_ROOT"
cd "$CODE_ROOT" || exit 2

when_idle=0 expect="" dry_run=0 if_bare=0 reason="${RESTART_COS_REASON:-by hand}"
while (( $# )); do
    case "$1" in
        --when-idle) when_idle="${2:-}"; shift ;;
        --expect-session) expect="${2:-}"; shift ;;
        --reason) reason="${2:-}"; shift ;;
        --dry-run) dry_run=1 ;;
        --if-bare) if_bare=1 ;;
        -h|--help) sed -n '2,39p' "$0"; exit 0 ;;
        *) say "unknown argument: $1"; exit 2 ;;
    esac
    shift
done
[[ "$when_idle" =~ ^[0-9]+$ ]] || { say "failed: --when-idle takes whole seconds"; exit 2; }
SETTLE="${RESTART_COS_SETTLE_SECONDS:-20}"
POLL="${RESTART_COS_POLL_SECONDS:-15}"
EXIT_WAIT="${RESTART_COS_EXIT_WAIT_SECONDS:-60}"
BOOT_WAIT="${RESTART_COS_BOOT_WAIT_SECONDS:-120}"
RC_WAIT="${RESTART_COS_RC_WAIT_SECONDS:-60}"
for v in SETTLE POLL EXIT_WAIT BOOT_WAIT RC_WAIT; do
    [[ "${!v}" =~ ^[0-9]+$ ]] || { say "failed: $v must be whole seconds"; exit 2; }
done

REPO_ROOT="$CODE_ROOT"
# shellcheck source=/dev/null
source "$CODE_ROOT/system/scripts/lib/machine-role.sh" || { say "failed: machine-role.sh did not load"; exit 1; }
case "$(switchboard_machine_value SWITCHBOARD_COS_RESTART | tr '[:upper:]' '[:lower:]')" in
    off|0|false|no) say "skipped: SWITCHBOARD_COS_RESTART=off"; exit 0 ;;
esac
# shellcheck source=/dev/null
source "$CODE_ROOT/system/cmux-helpers.sh" >/dev/null || { say "failed: cmux-helpers.sh did not load"; exit 1; }
# shellcheck source=/dev/null
source "$CODE_ROOT/system/scripts/lib/cmux-inject-guard.sh" || { say "failed: cmux-inject-guard.sh did not load"; exit 1; }
# cmux-helpers.sh turns on errexit. Off again: a screen read that comes back empty (wmux
# returns no text for the PowerShell prompt right after Claude quits) must not end the run
# halfway, as it did live with CoS left at a bare prompt.
set +e
REPO_ROOT="$CODE_ROOT"
PY="${SWITCHBOARD_PYTHON:-python3}"
MUX="$CIG_CMUX"
LOG_DIR="${SWITCHBOARD_PHONE_PUSH_STATE_DIR:-$COS_ROOT/.state/phone-push}"

record() {  # <outcome> <detail>
    (( dry_run )) && return 0
    mkdir -p "$LOG_DIR" 2>/dev/null
    "$PY" - "$LOG_DIR/restart-cos.jsonl" "$1" "$2" "${ref:-}" "${session:-}" "$reason" <<'PY' 2>/dev/null || true
import json, sys
from datetime import datetime, timezone
path, outcome, detail, ref, session, reason = sys.argv[1:7]
row = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "outcome": outcome, "detail": detail,
       "ref": ref, "session": session, "reason": reason}
with open(path, "a", encoding="utf-8") as handle:
    handle.write(json.dumps(row) + "\n")
PY
}
finish() { record "$2" "$3"; say "$2: $3"; exit "$1"; }

# --- find CoS ------------------------------------------------------------------------------
COS_JSON="$("$PY" "$CODE_ROOT/system/scripts/owner_tabs.py" cos-target 2>/dev/null)"
field() { printf '%s' "$COS_JSON" | "$PY" -c 'import json,sys
try: print(json.load(sys.stdin).get(sys.argv[1]) or "")
except Exception: print("")' "$1"; }
ref="$(field ref)"
workspace_id="$(field workspace_id)"
session=""
[[ -n "$ref" ]] || finish 4 no_cos "no CoS tab is open"

wmux_session() {  # the Claude session wmux sees in the CoS surface, or ""
    local wmux="${WMUX_BIN:-}" sid state
    [[ -n "$wmux" && -n "$workspace_id" ]] || return 0
    sid="$("$wmux" list-surfaces --workspace "$workspace_id" 2>/dev/null | grep -oE 'surf-[0-9a-fA-F-]+' | head -1)"
    [[ -n "$sid" ]] || return 0
    state="$("$wmux" agent-state --surface "$sid" 2>/dev/null)" || return 0
    printf '%s' "$state" | "$PY" -c 'import json,sys
try: s=(json.load(sys.stdin).get("state") or {})
except Exception: sys.exit(0)
print(s.get("sessionId") or "")'
}
session="$(wmux_session)"
if [[ -z "$session" ]]; then
    session="$("$PY" -c 'import json,sys
try: print(json.load(open(sys.argv[1], encoding="utf-8")).get("session_id") or "")
except Exception: print("")' "${COS_SURFACE_FILE:-$COS_ROOT/system/state/cos-surface.json}")"
fi
[[ -n "$session" ]] || finish 4 no_session "CoS tab $ref has no Claude session to resume"
if [[ -n "$expect" && "$expect" != "$session" ]]; then
    finish 5 session_changed "CoS now runs session $session, not $expect; it was restarted already"
fi

# The command line of the Claude process running this session: "switchboard" (has --remote-control),
# "bare" (no --remote-control), or "" (no such process seen).
launch_kind() {
    local lines
    if [[ -n "${RESTART_COS_PROCESS_LINES+set}" ]]; then lines="$RESTART_COS_PROCESS_LINES"   # tests
    elif [[ "${OS:-}" == "Windows_NT" ]]; then
        lines="$(powershell.exe -NoProfile -NonInteractive -Command \
            "Get-CimInstance Win32_Process -Filter \"Name='claude.exe'\" | ForEach-Object { \$_.CommandLine }" \
            2>/dev/null | tr -d '\r')"
    else
        lines="$(ps -axo command= 2>/dev/null | grep -E '(^|/)claude( |$)')"
    fi
    printf '%s\n' "$lines" | "$PY" -c 'import sys
sid = sys.argv[1]
hits = [l for l in sys.stdin.read().splitlines() if sid in l and ("--resume" in l or "--session-id" in l)]
print("" if not hits else ("switchboard" if any("--remote-control" in l for l in hits) else "bare"))' "$session"
}
# The shell the CoS Claude process runs under (its parent): pwsh, posix, cmd, or "" unknown.
pane_shell() {
    local name=""
    if [[ -n "${RESTART_COS_PARENT_SHELL+set}" ]]; then name="$RESTART_COS_PARENT_SHELL"   # tests
    elif [[ "${OS:-}" == "Windows_NT" ]]; then
        local script
        script="\$p = Get-CimInstance Win32_Process -Filter \"Name='claude.exe'\" | Where-Object { \$_.CommandLine -like '*$session*' } | Select-Object -First 1; if (\$p) { (Get-CimInstance Win32_Process -Filter \"ProcessId=\$(\$p.ParentProcessId)\").Name }"
        name="$(powershell.exe -NoProfile -NonInteractive -Command "$script" 2>/dev/null | tr -d '\r' | head -1)"
    else
        local pid
        pid="$(ps -axo pid=,command= 2>/dev/null | grep -F -- "$session" | grep -v grep | awk 'NR==1{print $1}')"
        [[ -n "$pid" ]] && name="$(ps -o comm= -p "$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')" 2>/dev/null)"
    fi
    case "$(printf '%s' "${name##*/}" | tr '[:upper:]' '[:lower:]')" in
        pwsh|pwsh.exe|powershell|powershell.exe) echo pwsh ;;
        bash|bash.exe|-bash|zsh|-zsh|sh|dash|fish) echo posix ;;
        cmd|cmd.exe) echo cmd ;;
        *) echo "" ;;
    esac
}

if (( if_bare )); then
    # A bare line is only a problem when CoS should run with Remote Control: with it off, a
    # scripted launch is bare too, and restarting it would change nothing.
    cos_remote_control_enabled switchboard || finish 0 remote_control_off "Remote Control is off for CoS; nothing to heal"
    kind="$(launch_kind)"
    case "$kind" in
        switchboard) finish 0 already_launched "CoS session $session runs a switchboard launch line (--remote-control); nothing to do" ;;
        bare) say "CoS session $session runs a bare command line (wmux restore or hand-typed); restarting it" ;;
        *) finish 0 unknown "no Claude process names session $session; leaving CoS alone (the phone-push hook still checks)" ;;
    esac
fi

mode="$(REPO_ROOT="$COS_ROOT" resolve_agent_mode switchboard 2>/dev/null)" || mode="ultra"
[[ -n "$mode" ]] || mode="ultra"
line_for() { REPO_ROOT="$COS_ROOT" cos_restart_command "$1" "$session" "$mode"; }

if (( dry_run )); then
    say "dry run: CoS $ref, session $session, waits up to ${when_idle}s for idle"
    printf 'pwsh:  %s\n' "$(line_for pwsh)"
    printf 'posix: %s\n' "$(line_for posix)"
    exit 0
fi

# --- one run at a time ---------------------------------------------------------------------
lock="${RESTART_COS_LOCK_DIR:-$COS_ROOT/.state/restart-cos.lock}"
mkdir -p "$(dirname "$lock")" 2>/dev/null
# The holder writes "<pid> <deadline>" into the lock. Another run takes it over only when that
# pid is gone or its own deadline has passed (code review: a 600 s run must never steal a
# 1800 s run's lock), and a run removes the lock only while it still holds its own token.
token="$$ $(( $(date +%s) + when_idle + 900 ))"
take_lock() { mkdir "$lock" 2>/dev/null && printf '%s\n' "$token" > "$lock/owner"; }
if ! take_lock; then
    held_pid="" held_deadline=""
    { read -r held_pid held_deadline < "$lock/owner"; } 2>/dev/null
    held_deadline="${held_deadline%$'\r'}"   # a file written with Windows line ends
    alive=0
    [[ "${held_pid:-}" =~ ^[0-9]+$ ]] && kill -0 "$held_pid" 2>/dev/null && alive=1
    if (( alive )) && [[ "${held_deadline:-}" =~ ^[0-9]+$ ]] && (( $(date +%s) < held_deadline )); then
        finish 6 locked "restart run $held_pid holds $lock"
    fi
    if (( ! alive )) && [[ -z "${held_pid:-}" ]]; then   # no owner file yet: a run that is just taking it
        age=$(( $(date +%s) - $(stat -c %Y "$lock" 2>/dev/null || date +%s) ))
        (( age < 60 )) && finish 6 locked "another restart is taking $lock"
    fi
    rm -f "$lock/owner" 2>/dev/null; rmdir "$lock" 2>/dev/null
    take_lock || finish 6 locked "could not take $lock"
fi
release_lock() {
    local mine
    mine="$(cat "$lock/owner" 2>/dev/null)"
    [[ "$mine" == "$token" ]] && { rm -f "$lock/owner"; rmdir "$lock"; } 2>/dev/null
    return 0
}
trap release_lock EXIT

# --- wait for an idle CoS ------------------------------------------------------------------
settled() { cig_safe "$ref" || return 1; sleep "$SETTLE"; cig_safe "$ref"; }
start=$SECONDS
until settled; do
    (( SECONDS - start >= when_idle )) && finish 3 never_idle "CoS was busy or held a draft for ${when_idle}s; nothing typed"
    sleep "$POLL"
done

transcript="${RESTART_COS_TRANSCRIPT:-}"
[[ -n "$transcript" ]] || transcript="$("$PY" - "$session" <<'PY'
import glob, os, sys
hits = glob.glob(os.path.join(os.path.expanduser("~"), ".claude", "projects", "*", sys.argv[1] + ".jsonl"))
print(max(hits, key=os.path.getmtime) if hits else "")
PY
)"
bridge_count() {
    local n=""
    [[ -n "$transcript" && -f "$transcript" ]] && n="$(grep -c '"bridge-session"' "$transcript" 2>/dev/null)"
    printf '%s' "${n:-0}"
}
before="$(bridge_count)"
hint="$(pane_shell)"
[[ "$hint" == cmd ]] && finish 1 unsupported_shell "CoS runs under cmd.exe, which restart-cos.sh does not type for; nothing typed"

tail_screen() { { "$MUX" read-screen --workspace "$ref" 2>/dev/null | grep -v '^[[:space:]]*$' | tail -n 6; } || true; }
# Claude's footer is back (or, with no readable screen, a Claude process names the session).
booted() {
    local i
    for (( i = 0; i < BOOT_WAIT; i += 2 )); do
        sleep "${RESTART_COS_STEP_SECONDS:-2}"
        tail_screen | grep -qE "bypass permissions on|$CLAUDE_READY_MARKER" && return 0
        [[ -n "${RESTART_COS_PROCESS_LINES+set}" ]] || { [[ -n "$(launch_kind)" ]] && (( i >= 10 )) && return 0; }
    done
    return 1
}

# After /exit nothing may leave CoS down (code review): type a bare `claude --resume <id>`,
# which needs nothing but the session, and if Claude still does not come back, open a fresh
# CoS beside the tab (launch-cos.sh --if-missing). A bare resume lacks the override, so the
# phone-push hook flags it on the next callback and heals it again.
recover() {  # <what failed>
    local why="$1" bare="claude --resume $session"
    say "recovering: $why"
    if [[ -n "${shell:-$hint}" ]]; then
        "$MUX" send --workspace "$ref" "$bare" >/dev/null 2>&1 && "$MUX" send-key --workspace "$ref" enter >/dev/null 2>&1
        if booted; then finish 8 recovered_bare "$why; CoS is back on session $session by a bare resume, without the override"; fi
    fi
    if bash "$CODE_ROOT/system/scripts/launch-cos.sh" --if-missing >/dev/null 2>&1; then
        finish 9 reopened "$why; a fresh CoS was opened beside $ref (launch-cos.sh --if-missing)"
    fi
    finish 1 cos_down "$why; CoS in $ref may be down. Fix: claude --resume $session in that tab"
}

# --- /exit, then the launch line in the same pane ------------------------------------------
say "CoS $ref is idle; sending /exit (session $session, $reason)"
# 2 means the guard refused at its last check (nothing typed). 3 is the usual outcome: Claude
# quits on /exit, so the composer the guard watches for its submit never comes back.
exit_rc=0
cig_safe_send "$ref" "/exit" 0 || exit_rc=$?
(( exit_rc == 2 )) && finish 3 never_idle "the guard refused /exit at the last check; nothing typed"
shell=""
for (( i = 0; i < EXIT_WAIT; i += 2 )); do
    sleep "${RESTART_COS_STEP_SECONDS:-2}"
    screen_now="$(tail_screen)"
    last="$(printf '%s\n' "$screen_now" | tail -n 1)"
    if printf '%s' "$last" | grep -qE '^PS [A-Za-z]:\\.*>[[:space:]]*$'; then shell=pwsh; break; fi
    if printf '%s' "$last" | grep -qE '[$#][[:space:]]*$'; then shell=posix; break; fi
    # wmux can return no text at all for the bare prompt. Once no Claude process names this
    # session and no Claude footer shows, the pane is at the shell its Claude ran under.
    if [[ -n "$hint" ]] && ! printf '%s' "$screen_now" | grep -qE "bypass permissions on|$CLAUDE_READY_MARKER" \
            && [[ -z "$(launch_kind)" ]]; then
        sleep "${RESTART_COS_STEP_SECONDS:-2}"
        shell="$hint"; break
    fi
done
if [[ -z "$shell" ]]; then
    if tail_screen | grep -qE "bypass permissions on|$CLAUDE_READY_MARKER" || [[ -n "$(launch_kind)" ]]; then
        # Claude never quit. A /exit left in its composer would wedge every guarded send and
        # end CoS at the owner's next Enter, so take it back (code review).
        draft="$("$MUX" read-screen --workspace "$ref" 2>/dev/null | cig_claude_draft)"
        if [[ "$draft" == "/exit" ]]; then
            for _ in 1 2 3 4 5; do "$MUX" send-key --workspace "$ref" backspace >/dev/null 2>&1; done
        fi
        finish 1 no_exit "CoS did not quit on /exit within ${EXIT_WAIT}s and still runs session $session; nothing else typed"
    fi
    [[ -n "$hint" ]] || recover "no shell prompt within ${EXIT_WAIT}s of /exit and the pane's shell is unknown"
    shell="$hint"
fi

line="$(line_for "$shell")"
say "typing the $shell launch line"
"$MUX" send --workspace "$ref" "$line" >/dev/null 2>&1 || recover "could not type the launch line into $ref"
"$MUX" send-key --workspace "$ref" enter >/dev/null 2>&1 || "$MUX" send-key --workspace "$ref" enter >/dev/null 2>&1
cig_log_send "$ref" "$line" "restart-cos"

if ! booted; then
    # The line may sit typed but unrun: one more Enter, then the fallback.
    "$MUX" send-key --workspace "$ref" enter >/dev/null 2>&1
    booted || recover "Claude's footer did not come back within ${BOOT_WAIT}s in $ref"
fi

for (( i = 0; i < RC_WAIT; i += 2 )); do
    (( $(bridge_count) > before )) && finish 0 restarted "CoS is back on session $session with the presence-check override and Remote Control"
    sleep "${RESTART_COS_STEP_SECONDS:-2}"
done
finish 7 no_remote_control "CoS is back on session $session, but no new Remote Control record within ${RC_WAIT}s; type /rc in CoS"

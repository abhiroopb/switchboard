#!/usr/bin/env bash
# cos-ack.sh: one tool call per CoS routing turn. CoS is an orchestrator that routes
# and then moves on to the next thing.
#
# CoS used to spend 4 to 8 tool calls before replying to a routing ask: close a todo,
# look up an id, record a CoS Review ruling, read a note to print a parked draft, then
# dispatch. Each call costs a model round trip at 5 to 7 s. This script folds every
# deterministic bookkeeping step and the dispatch into one call and prints the dispatch
# `message` line last, so CoS copies it and stops.
#
# Usage:
#   cos-ack.sh [--origin cos|launchpad] [bookkeeping...] --dispatch [dispatch args...] '<prompt>'
#   cos-ack.sh [--origin cos|launchpad] '<prompt>'   # no bookkeeping: the prompt is the dispatch
#   cos-ack.sh [bookkeeping...]                      # bookkeeping only, no dispatch
#
# With bookkeeping flags, trailing text dispatches only behind --dispatch, a router-dispatch.sh
# flag (--steer, --task-id, --depends-on, ...), or a "Workstream: <slug>" line in the prompt.
# Bare trailing text ("Obsidian test passed") is refused with exit 2 before any step runs: it
# once queued two junk tasks. Put a note for a close in --reason instead.
#
# Bookkeeping (each repeatable, all run before the dispatch, all best-effort):
#   --close <todo-id> [--reason "<why>"]   todo_cli.py complete --id <todo-id> (full id or a unique prefix such as the 8-hex short id)
#   --rule <rt-id>:<go|veto|drop|hold|sent|approved>[:"<reason>"]
#                                          cos_review_actions.py complete (go, sent, approved) or skip
#                                          (veto, drop, hold), --by cos; drop also cancels the row
#                                          when it is still queued and never started
#                                          (running-task-state.py drop-queued)
#   --dismiss-draft <N>                    triage_ledger.py draft --draft-id draft-N --status dismissed --by owner
#   --print-draft <note.md>                print the note's "Draft for the owner to send" block verbatim, fenced,
#                                          so CoS reads it with one call (external-replies Rule 8)
# Dispatch: --dispatch says the call dispatches (it may sit anywhere and is never forwarded);
# every argument that is not a cos-ack flag is passed to router-dispatch.sh unchanged (--steer,
# --task-id, --depends-on, --continuation-of, --delivery, ... and the prompt).
#
# Output: one JSON object on stdout with bookkeeping results and the dispatch JSON, then the
# dispatch `message` line alone on the final line (or `ack: <bookkeeping summary>` when nothing
# was dispatched). Exit code is router-dispatch.sh's when it ran, else 0, or 1 when a bookkeeping
# step failed. A failure is recorded in the JSON (`ok: false`, `bookkeeping_ok: false`), printed as
# `ack: FAILED ...` on stderr and above the final line, and never blocks the dispatch (start-first).
# With no dispatch, `ack: FAILED ...` is the final line instead of `ack: bookkeeping done`.
set -uo pipefail

REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
export REPO_ROOT
SCRIPTS="$REPO_ROOT/system/scripts"
TODO_CLI="${TODO_CLI:-$HOME/.agents/skills/todo/scripts/todo_cli.py}"
PY="${PYTHON:-python3}"

if (( $# == 0 )) || [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    sed -n '2,40p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit $(( $# == 0 ? 2 : 0 ))
fi

ORIGIN="${SWITCHBOARD_DISPATCH_ORIGIN:-cos}"
CLOSE_IDS=()
CLOSE_REASON=""
RULES=()
DISMISS_DRAFTS=()
PRINT_DRAFTS=()
DISPATCH_ARGS=()
DISPATCH_FLAG=0
BOOKKEEPING=0
while (( $# > 0 )); do
    case "$1" in
        --origin|--close|--reason|--rule|--dismiss-draft|--print-draft)
            # A flag with no value used to loop forever: `shift 2` with one argument left shifts nothing.
            if (( $# < 2 )); then
                printf 'cos-ack: %s needs a value; nothing ran.\n' "$1" >&2
                echo "ack: refused: $1 needs a value; nothing ran"
                exit 2
            fi ;;
    esac
    case "$1" in
        --dispatch) DISPATCH_FLAG=1; shift ;;
        --origin) ORIGIN="${2:-cos}"; shift 2 ;;
        --close) CLOSE_IDS+=("${2:-}"); BOOKKEEPING=1; shift 2 ;;
        --reason) CLOSE_REASON="${2:-}"; BOOKKEEPING=1; shift 2 ;;
        --rule) RULES+=("${2:-}"); BOOKKEEPING=1; shift 2 ;;
        --dismiss-draft) DISMISS_DRAFTS+=("${2:-}"); BOOKKEEPING=1; shift 2 ;;
        --print-draft) PRINT_DRAFTS+=("${2:-}"); BOOKKEEPING=1; shift 2 ;;
        *) DISPATCH_ARGS+=("$1"); shift ;;
    esac
done

# Trailing text after bookkeeping flags is a dispatch only when the call says so (2026-11-27:
# `--close <id> --reason "..." "Obsidian test passed"` queued the text as a new task). Refuse
# before any step runs, so the corrected call starts clean.
if (( BOOKKEEPING && ${#DISPATCH_ARGS[@]} > 0 && ! DISPATCH_FLAG )); then
    explicit=0
    for arg in "${DISPATCH_ARGS[@]}"; do
        # A here-string, not printf | grep: under pipefail a long prompt's printf can take SIGPIPE.
        if [[ "$arg" == --* ]] || grep -qiE '^[[:space:]]*workstream:[[:space:]]*[^[:space:]]' <<<"$arg"; then
            explicit=1; break
        fi
    done
    if (( ! explicit )); then
        text="${DISPATCH_ARGS[*]}"
        (( ${#text} > 80 )) && text="${text:0:77}..."
        printf 'cos-ack: refused: trailing text "%s" after bookkeeping flags is not a dispatch; nothing ran.\n' "$text" >&2
        printf 'cos-ack: add --dispatch before the prompt (or a "Workstream: <slug>" line) to dispatch it, or move a note into --reason.\n' >&2
        echo "ack: refused: trailing text without --dispatch; nothing ran"
        exit 2
    fi
fi

RESULTS_FILE="$(mktemp "${TMPDIR:-/tmp}/cos-ack.XXXXXX")"
trap 'rm -f "$RESULTS_FILE"' EXIT
printf '[]' >"$RESULTS_FILE"

record() {  # record <kind> <target> <ok 0|1> <detail>
    "$PY" - "$RESULTS_FILE" "$1" "$2" "$3" "$4" <<'PYEOF'
import json, sys
path, kind, target, ok, detail = sys.argv[1:6]
rows = json.load(open(path))
good = ok == "0"
detail = detail.strip()
rows.append({"kind": kind, "target": target, "ok": good, "detail": detail.splitlines()[0][:160] if good and detail else detail[-400:]})
json.dump(rows, open(path, "w"))
PYEOF
}

for tid in ${CLOSE_IDS[@]+"${CLOSE_IDS[@]}"}; do
    [[ -z "$tid" ]] && continue
    if [[ -f "$TODO_CLI" ]]; then
        args=(complete --id "$tid")
        [[ -n "$CLOSE_REASON" ]] && args+=(--reason "$CLOSE_REASON")
        out="$("$PY" "$TODO_CLI" "${args[@]}" 2>&1)"; rc=$?
        record close "$tid" "$rc" "$out"
    else
        record close "$tid" 1 "todo_cli.py not found at $TODO_CLI"
    fi
done

for rule in ${RULES[@]+"${RULES[@]}"}; do
    IFS=':' read -r rt verdict reason <<<"$rule"
    if [[ ! "$rt" =~ ^rt-[0-9a-f]{12}$ ]]; then
        record rule "$rule" 1 "expected rt-xxxxxxxxxxxx:<go|veto|drop|hold|sent|approved>[:reason]"
        continue
    fi
    case "$verdict" in
        go|sent|approved|scheduled) action=complete ;;
        veto|drop|hold|skip) action=skip ;;
        *) record rule "$rule" 1 "unknown verdict '$verdict'"; continue ;;
    esac
    args=("$action" --task-id "$rt" --by cos --reason "${reason:-the owner: $verdict}")
    out="$("$PY" "$SCRIPTS/cos_review_actions.py" "${args[@]}" 2>&1)"; rc=$?
    record rule "$rt:$verdict" "$rc" "$out"
    if [[ "$verdict" == drop ]]; then
        # A drop also ends a queued row that never started; any other row is left as it is.
        out="$("$PY" "$SCRIPTS/running-task-state.py" drop-queued --task-id "$rt" --by cos \
               --reason "${reason:-the owner: drop}" 2>&1)"; rc=$?
        record drop-queued "$rt" "$rc" "$out"
    fi
done

for n in ${DISMISS_DRAFTS[@]+"${DISMISS_DRAFTS[@]}"}; do
    [[ -z "$n" ]] && continue
    n="${n#draft-}"
    out="$("$PY" "$SCRIPTS/triage_ledger.py" draft --draft-id "draft-$n" --status dismissed --by owner 2>&1)"; rc=$?
    record dismiss-draft "draft-$n" "$rc" "$out"
    if (( rc == 0 )); then
        out2="$("$PY" "$SCRIPTS/cos_review_actions.py" skip --item-id "draft:$n" --by cos --reason "the owner: dismiss draft $n" 2>&1)" || true
        record rule "draft:$n:skip" 0 "$out2"
    fi
done

DRAFT_BLOCKS=""
for note in ${PRINT_DRAFTS[@]+"${PRINT_DRAFTS[@]}"}; do
    [[ -z "$note" ]] && continue
    path="$note"
    [[ "$path" != /* ]] && path="$REPO_ROOT/$path"
    block="$("$PY" - "$path" <<'PYEOF'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
if not p.exists():
    print(f"(note not found: {p})"); sys.exit(1)
text = p.read_text(encoding="utf-8", errors="replace")
m = re.search(r"^#{2,6}\s*Draft for the owner to send.*?$", text, re.M)
if not m:
    print("(no 'Draft for the owner to send' heading in note)"); sys.exit(1)
body = text[m.end():]
nxt = re.search(r"^#{1,6}\s", body, re.M)
if nxt:
    body = body[:nxt.start()]
fence = re.search(r"```[^\n]*\n(.*?)```", body, re.S)
print((fence.group(1) if fence else body).strip())
PYEOF
)"; rc=$?
    record print-draft "$note" "$rc" "$(printf '%s' "$block" | head -c 200)"
    DRAFT_BLOCKS+=$'\n'"Draft (from $note):"$'\n''```'$'\n'"$block"$'\n''```'$'\n'
done

DISPATCH_JSON=""
DISPATCH_RC=0
if (( ${#DISPATCH_ARGS[@]} > 0 )); then
    DISPATCH_JSON="$(bash "$SCRIPTS/router-dispatch.sh" --origin "$ORIGIN" ${DISPATCH_ARGS[@]+"${DISPATCH_ARGS[@]}"} 2>&1)" || DISPATCH_RC=$?
fi

"$PY" - "$RESULTS_FILE" "$DISPATCH_RC" "$ORIGIN" <<'PYEOF' "$DISPATCH_JSON"
import json, sys
results = json.load(open(sys.argv[1]))
rc = int(sys.argv[2]); origin = sys.argv[3]
raw = sys.argv[4] if len(sys.argv) > 4 else ""
dispatch = None
message = ""
if raw.strip():
    try:
        dispatch = json.loads(raw)
        message = str(dispatch.get("message") or "").strip() or f"{dispatch.get('status', 'unknown')}"
    except json.JSONDecodeError:
        dispatch = {"status": "failed", "raw": raw.strip()[-600:]}
        message = "failed: router-dispatch.sh returned no JSON; see raw"
summary = ", ".join(f"{r['kind']} {r['target']} {'ok' if r['ok'] else 'FAILED'}" for r in results) or "nothing to do"
out = {"origin": origin, "bookkeeping": results, "bookkeeping_ok": all(r["ok"] for r in results),
       "dispatch": dispatch, "dispatch_rc": rc, "message": message or f"ack: {summary}"}
print(json.dumps(out, indent=2))
PYEOF
[[ -n "$DRAFT_BLOCKS" ]] && printf '%s' "$DRAFT_BLOCKS"
# A failed bookkeeping step is never reported as done, so a --close of an unknown id
# never prints "ack: bookkeeping done". FAILED_LINE names each failed step
# with its error; it goes to stderr and, just above the final line, to stdout.
FAILED_LINE="$("$PY" - "$RESULTS_FILE" <<'PYEOF'
import json, sys
bad = [r for r in json.load(open(sys.argv[1])) if not r["ok"]]
if bad:
    parts = []
    for r in bad:
        detail = (r.get("detail") or "").strip().splitlines()
        parts.append(f"{r['kind']} {r['target']} ({detail[-1][:160] if detail else 'no output'})")
    print(f"ack: FAILED {len(bad)} bookkeeping step(s): " + "; ".join(parts))
PYEOF
)"
if [[ -n "$FAILED_LINE" ]]; then
    printf '%s\n' "$FAILED_LINE" >&2
fi
# Final line: the message CoS replies with verbatim.
if [[ -n "$DISPATCH_JSON" ]]; then
    [[ -n "$FAILED_LINE" ]] && printf '%s\n' "$FAILED_LINE"
    "$PY" -c 'import json,sys
try: print(json.loads(sys.argv[1]).get("message") or "")
except Exception: print("failed: router-dispatch.sh returned no JSON")' "$DISPATCH_JSON"
    exit "$DISPATCH_RC"
fi
if [[ -n "$FAILED_LINE" ]]; then
    printf '%s\n' "$FAILED_LINE"
    exit 1
fi
echo "ack: bookkeeping done"
exit 0

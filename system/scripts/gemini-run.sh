#!/usr/bin/env bash
# gemini-run.sh: run the Gemini CLI for switchboard workers, headless, with the right home and auth.
#
# rt-f326dcd62574: GEMINI_CLI_HOME must name the folder that holds .gemini, because the CLI appends
# .gemini to that value. A value that names <config>\.gemini itself makes the CLI read
# <config>\.gemini\.gemini and find no settings or sign-in. Processes started before a fix to the
# variable still carry the old value until they restart, so this wrapper corrects it per run.
# With GEMINI_CLI_HOME unset, SWITCHBOARD_GEMINI_CONFIG_DIR (a folder holding .gemini/settings.json)
# is used when set.
#
# Usage:
#   gemini-run.sh doctor                  Home, auth mode, key file present, CLI version. Prints no secret.
#   gemini-run.sh home                    Print the resolved GEMINI_CLI_HOME.
#   gemini-run.sh <gemini args...>        Headless run, for example:
#       bash system/scripts/gemini-run.sh -m gemini-4-hydrogen -p "Review this page: ..."
#
# Per run it:
#   - refuses a denied model before anything else (exit 3), whatever the budget, auth path, or billing
#     state: denied_models in system/config/gemini-budget.json, Neon and every Neon variant.
#     The model checked is the one the CLI would run: -m, else GEMINI_MODEL, else settings.json.
#     Neon reviews stay on free routes: the Antigravity CLI (agy) or the Gemini web app;
#   - fixes a GEMINI_CLI_HOME that names the .gemini folder itself (uses its parent);
#   - loads GEMINI_API_KEY from the key file when one exists and the variable is unset, and then
#     selects API-key auth for this run only through GEMINI_CLI_AUTH_OVERRIDE (the owner's
#     settings.json stays as it is);
#   - with the paid key, checks the call against the spending cap first and records its cost after
#     (system/scripts/gemini_budget.py, system/config/gemini-budget.json); a refused call exits 3.
#     A keyed call needs -m with a priced model, and only -o text or -o json;
#   - loads system/config/gemini-worker-policy.toml as an admin policy: no shell, no file writes, no
#     MCP servers, whatever the owner's user policies allow, and turns on the CLI's strict environment
#     redaction, so nothing the model runs sees the key;
#   - runs only inside the switchboard repo (main checkout or a worktree), where the policy and budget live;
#   - trusts the current folder for this run (--skip-trust), because worker worktrees under
#     %LOCALAPPDATA%\switchboard\worktrees are not in trustedFolders.json and headless runs refuse
#     untrusted folders;
#   - sets NO_BROWSER=true and closes stdin, so an expired sign-in fails fast with exit 41 instead
#     of waiting on "Opening authentication page in your browser? [Y/n]"; it never starts a sign-in;
#   - stops the run after GEMINI_RUN_TIMEOUT seconds (default 600).
#
# Environment: GEMINI_BIN (default gemini), GEMINI_RUN_TIMEOUT, SWITCHBOARD_GEMINI_CONFIG_DIR, SWITCHBOARD_GEMINI_KEY_FILE
# (default ~/.switchboard/secrets/gemini-api-key.txt, one line, the key only).
#
# Exit codes: the CLI's own; 3 means refused (budget, model, or not in the repo); 41 or 55 means no
# key and no working sign-in, and a hint goes to stderr.
set -uo pipefail

# Test overrides (a stub CLI, another policy) count only under SWITCHBOARD_TEST_SANDBOX=1, so no caller can
# point the wrapper at a program that would see the key, or at a looser policy.
if [ "${SWITCHBOARD_TEST_SANDBOX:-}" = "1" ]; then
  GEMINI_BIN="${GEMINI_BIN:-gemini}"
else
  GEMINI_BIN=gemini
  unset SWITCHBOARD_GEMINI_POLICY
fi
TIMEOUT_S="${GEMINI_RUN_TIMEOUT:-600}"
KEY_FILE="${SWITCHBOARD_GEMINI_KEY_FILE:-$HOME/.switchboard/secrets/gemini-api-key.txt}"

resolve_home() {
  local h="${GEMINI_CLI_HOME:-}"
  h="${h//\\//}"
  h="${h%/}"
  if [ -n "$h" ]; then
    # The old value named the .gemini folder itself; the CLI appends .gemini to whatever it gets. A stray
    # nested .gemini\.gemini (made by runs under the old value) may hold its own settings.json, so the test
    # is only that this folder is named .gemini and holds the config.
    if [ "${h##*/}" = ".gemini" ] && [ -f "$h/settings.json" ]; then
      h="${h%/*}"
    fi
  else
    local d="${SWITCHBOARD_GEMINI_CONFIG_DIR:-}"
    d="${d//\\//}"
    d="${d%/}"
    if [ -n "$d" ] && [ -f "$d/.gemini/settings.json" ]; then h="$d"; fi
  fi
  printf '%s' "$h"
}

key_from_file() {
  [ -f "$KEY_FILE" ] || return 1
  local k
  k="$(tr -d ' \t\r\n' < "$KEY_FILE")"
  [ -n "$k" ] || return 1
  printf '%s' "$k"
}

settings_auth_type() {
  local f="$1/.gemini/settings.json"
  [ -f "$f" ] || { printf 'none (no settings.json)'; return; }
  python3 - "$f" <<'PY' 2>/dev/null || printf 'unreadable'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
print(((d.get("security") or {}).get("auth") or {}).get("selectedType") or "none", end="")
PY
}

oauth_state() {
  local f="$1/.gemini/oauth_creds.json"
  [ -f "$f" ] || { printf 'no saved Google sign-in'; return; }
  python3 - "$f" <<'PY' 2>/dev/null || printf 'saved Google sign-in (unreadable)'
import json, sys, time
d = json.load(open(sys.argv[1], encoding="utf-8"))
exp = d.get("expiry_date")
when = time.strftime("%Y-%m-%d", time.gmtime(exp / 1000)) if exp else "unknown"
print(f"saved Google sign-in, access token dated {when}, refresh token {'present' if d.get('refresh_token') else 'missing'}"
      " (a refresh token Google rejects shows up as exit 41)", end="")
PY
}

INHERITED_HOME="${GEMINI_CLI_HOME:-<unset>}"
HOME_DIR="$(resolve_home)"
[ -n "$HOME_DIR" ] && export GEMINI_CLI_HOME="$HOME_DIR"

case "${1:-}" in
  home)
    printf '%s\n' "${GEMINI_CLI_HOME:-<unset: the CLI uses ~/.gemini>}"
    exit 0
    ;;
  doctor)
    echo "cli: $("$GEMINI_BIN" --version 2>/dev/null || echo 'not found')"
    echo "GEMINI_CLI_HOME: ${GEMINI_CLI_HOME:-<unset>} (inherited: $INHERITED_HOME)"
    if [ -n "${GEMINI_CLI_HOME:-}" ]; then
      echo "settings auth type: $(settings_auth_type "$GEMINI_CLI_HOME")"
      echo "google sign-in: $(oauth_state "$GEMINI_CLI_HOME")"
    fi
    if [ -n "${GEMINI_API_KEY:-}" ]; then
      echo "api key: from the environment; this wrapper runs with API-key auth"
    elif key_from_file >/dev/null; then
      echo "api key: present in $KEY_FILE; this wrapper runs with API-key auth"
    else
      echo "api key: none ($KEY_FILE missing or empty); this wrapper runs with the settings auth type"
    fi
    root="$(git rev-parse --show-toplevel 2>/dev/null)"
    if [ -n "$root" ]; then
      python3 "$root/system/scripts/gemini_budget.py" status --line 2>/dev/null || echo "budget: status unavailable"
    fi
    exit 0
    ;;
esac

if [ "$#" -eq 0 ]; then
  echo "usage: gemini-run.sh doctor | home | <gemini args>, for example -m gemini-4-hydrogen -p \"...\"" >&2
  exit 2
fi

ROOT="$(git rev-parse --show-toplevel 2>/dev/null)"
POLICY="${SWITCHBOARD_GEMINI_POLICY:-$ROOT/system/config/gemini-worker-policy.toml}"
if [ -z "$ROOT" ] || [ ! -f "$POLICY" ]; then
  echo "gemini-run: refused. Run it from the switchboard repo (main checkout or a worktree): the tool policy and budget live there." >&2
  exit 3
fi
TASK_ID="${SWITCHBOARD_TASK_ID:-$(git rev-parse --abbrev-ref HEAD 2>/dev/null | sed -n 's#^task/##p')}"

# Read the model, the output format, and the prompt size from the caller's arguments.
MODEL=""
WANT_FORMAT="text"
PROMPT_CHARS=0
ARGS=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    -m|--model) MODEL="${2:-}"; ARGS+=("$1" "${2:-}"); shift 2 || shift; continue ;;
    --model=*) MODEL="${1#--model=}" ;;
    -o|--output-format) WANT_FORMAT="${2:-text}"; shift 2 || shift; continue ;;
    --output-format=*) WANT_FORMAT="${1#--output-format=}"; shift; continue ;;
  esac
  PROMPT_CHARS=$((PROMPT_CHARS + ${#1}))
  ARGS+=("$1")
  shift
done

# Hard deny list, before the key is loaded and before any network call (rt-02fc2696bd41). The check runs
# with the key removed from its environment and fails closed: any error refuses the run.
env -u GEMINI_API_KEY python3 "$ROOT/system/scripts/gemini_budget.py" deny-check --model "$MODEL" \
  --env-model "${GEMINI_MODEL:-}" --settings "${GEMINI_CLI_HOME:+$GEMINI_CLI_HOME/.gemini/settings.json}" || exit 3

if [ -z "${GEMINI_API_KEY:-}" ]; then
  if KEY="$(key_from_file)"; then
    export GEMINI_API_KEY="$KEY"
  fi
  unset KEY
fi

COMMON=(--skip-trust --admin-policy "$POLICY")
# NO_BROWSER: a dead sign-in throws "Manual authorization is required" (exit 41) at once instead of
# asking to open a sign-in page. SURFACE=Github switches on the CLI's strict environment redaction,
# so tools the model runs never see GEMINI_API_KEY; GEMINI_CLI_SURFACE keeps the usage label honest.
RUN_ENV=(NO_BROWSER=true SURFACE=Github GEMINI_CLI_SURFACE=switchboard)

hint() {
  case "$1" in
    41|55)
      echo "gemini-run: Gemini auth failed (exit $1). No API key and no working Google sign-in." >&2
      echo "gemini-run: Workers never sign in. Ask the owner through ask-cos.sh; 'bash system/scripts/gemini-run.sh doctor' shows the state." >&2
      ;;
    124) echo "gemini-run: stopped after ${TIMEOUT_S}s (GEMINI_RUN_TIMEOUT)." >&2 ;;
  esac
}

if [ -z "${GEMINI_API_KEY:-}" ]; then
  # Google sign-in path: no per-token cost to switchboard, so no budget.
  if [ "$WANT_FORMAT" != "text" ]; then ARGS+=(-o "$WANT_FORMAT"); fi
  env "${RUN_ENV[@]}" timeout --kill-after=10 "$TIMEOUT_S" "$GEMINI_BIN" "${COMMON[@]}" "${ARGS[@]}" < /dev/null
  rc=$?
  hint "$rc"
  exit "$rc"
fi

# Paid key path: every call is checked and recorded by gemini_budget.py (system/config/gemini-budget.json).
if [ -z "${GEMINI_CLI_AUTH_OVERRIDE:-}" ]; then
  # settings.json selects oauth-personal, and a configured type wins over GEMINI_API_KEY. The CLI
  # reads GEMINI_CLI_AUTH_OVERRIDE (0.72) as the user's selectedType for this process only.
  export GEMINI_CLI_AUTH_OVERRIDE=gemini-api-key
fi
case "$WANT_FORMAT" in
  text|json) ;;
  *) echo "gemini-run: refused. With the key only -o text or -o json is supported (the wrapper reads usage from the CLI's event stream)." >&2; exit 3 ;;
esac
BUDGET=(python3 "$ROOT/system/scripts/gemini_budget.py")  # run with the key removed from its environment
RID="$(env -u GEMINI_API_KEY "${BUDGET[@]}" check --model "$MODEL" --prompt-chars "$PROMPT_CHARS" --task-id "$TASK_ID")" || exit 3

OUT="$(mktemp "${TMPDIR:-/tmp}/gemini-run.XXXXXX")"
trap 'rm -f "$OUT"' EXIT
# stream-json: errors and usage both arrive on stdout as a final `result` event, even when the call fails.
env "${RUN_ENV[@]}" timeout --kill-after=10 "$TIMEOUT_S" "$GEMINI_BIN" "${COMMON[@]}" -o stream-json "${ARGS[@]}" < /dev/null > "$OUT"
rc=$?
env -u GEMINI_API_KEY "${BUDGET[@]}" record --reservation "$RID" --model "$MODEL" --result "$OUT" --exit-code "$rc" --task-id "$TASK_ID" \
  || echo "gemini-run: the budget ledger did not record this call; run 'python3 system/scripts/gemini_budget.py status'." >&2

env -u GEMINI_API_KEY python3 - "$OUT" "$WANT_FORMAT" <<'PY2'
import json, sys
path, want = sys.argv[1], sys.argv[2]
text, result = [], None
for line in open(path, encoding="utf-8", errors="replace"):
    line = line.strip()
    if not line.startswith("{"):
        continue
    try:
        event = json.loads(line)
    except ValueError:
        continue
    if event.get("type") == "message" and event.get("role") == "assistant":
        text.append(event.get("content") or "")
    elif event.get("type") == "result":
        result = event
response = "".join(text)
error = (result or {}).get("error")
if want == "json":
    print(json.dumps({"response": response, "status": (result or {}).get("status"), "error": error,
                      "stats": (result or {}).get("stats")}, indent=2))
elif response:
    sys.stdout.write(response.rstrip("\n") + "\n")
if error:
    sys.stderr.write(f"gemini-run: {error.get('message') if isinstance(error, dict) else error}\n")
PY2
hint "$rc"
exit "$rc"

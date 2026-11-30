#!/usr/bin/env bash
# archive-workstream.sh — Move a workstream to workstreams/_archive/ and
# refresh the README index.
#
# Called by switchboard-guardrails plugin when a workstream's config.yaml status
# flips to Done/Cancelled/Resolved.
#
# Usage: archive-workstream.sh <slug>
#
# Also run by command-center-action.sh archive. Idempotent: an archived slug
# gets its status and any uncommitted move fixed; a missing slug exits 0.

set -euo pipefail

SWITCHBOARD_DIR="${SWITCHBOARD_DIR:-${SWITCHBOARD_ROOT:-$(git rev-parse --show-toplevel 2>/dev/null || printf '%s' "$HOME/Development/switchboard")}}"
# On Windows the lock blocks below import flock_compat from this script's folder.
# Without it the fallback was $SWITCHBOARD_ROOT or ~/Development/switchboard, so an install
# elsewhere with no root set (a fresh kit install) failed the import. pwd -W gives
# the C:/ form native Python can open.
LOCK_SCRIPTS_DIR="${SWITCHBOARD_SCRIPTS_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && { pwd -W 2>/dev/null || pwd; })}"
LOG_FILE="$SWITCHBOARD_DIR/.state/archive-workstream.log"
mkdir -p "$(dirname "$LOG_FILE")"

log() {
  echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] $*" >> "$LOG_FILE"
}

slug="${1:-}"
if [ -z "$slug" ]; then
  echo "Usage: archive-workstream.sh <slug>" >&2
  exit 1
fi

src="$SWITCHBOARD_DIR/workstreams/$slug"
dst_root="$SWITCHBOARD_DIR/workstreams/_archive"

if [ ! -d "$src" ] && [ ! -f "$dst_root/$slug/CONTEXT.md" ]; then
  log "skip: $slug not found at $src or in _archive"
  exit 0
fi

# Status done (config.yaml and the CONTEXT status line), the move, the README
# re-render, and on the main checkout one commit of exactly those paths
# (workstream_archive.py). An archived slug whose move was left uncommitted is
# repaired here (example-list 2026-11-28, example-scans 2026-11-15). A name
# conflict refuses with nothing moved.
if ! archive_out="$(python3 "$LOCK_SCRIPTS_DIR/workstream_archive.py" archive "$slug" --root "$SWITCHBOARD_DIR" --json)"; then
  log "refused: $slug: $archive_out"
  echo "archive-workstream: $slug not archived: $archive_out" >&2
  exit 1
fi
log "archived: $slug → _archive/ ($archive_out)"

# Shared state lives on the main checkout. Run from a task worktree (the owner's
# done emit inside a worker), its own system/state copy never lands.
MAIN_DIR="$SWITCHBOARD_DIR"
if common="$(git -C "$SWITCHBOARD_DIR" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" && [ -n "$common" ]; then
  [ -d "$(dirname "$common")/system/state" ] && MAIN_DIR="$(dirname "$common")"
fi

# Keep open todos visible after their owning workstream leaves the active tree.
TODO_FILE="${TODO_FILE:-$MAIN_DIR/system/state/todo.json}"
if [ -f "$TODO_FILE" ]; then
  python3 - "$TODO_FILE" "$slug" <<'PY' >> "$LOG_FILE" 2>&1
import json
import sys
from datetime import date
from pathlib import Path

path = Path(sys.argv[1])
slug = sys.argv[2]
payload = json.loads(path.read_text())
terminal = {"done", "completed", "complete", "closed", "resolved", "cancelled", "canceled", "dropped"}
note = f"workstream archived {date.today().isoformat()}"
matched = 0
for item in payload.get("items", []):
    if not isinstance(item, dict) or str(item.get("status") or "open").strip().lower() in terminal:
        continue
    if str(item.get("workstream") or "").strip() != slug:
        continue
    context = str(item.get("context") or "").strip()
    if note not in context:
        item["context"] = f"{context} | {note}" if context else note
    item["workstream"] = ""
    matched += 1
if matched:
    path.write_text(json.dumps(payload, indent=2) + "\n")
print(f"todo reconcile: cleared {matched} open link(s) for {slug}")
PY
fi

# Drop the workstream's entries from sidebar-publisher state so
# publish-workspace-status.sh stops retrying a closed workspace forever.
for STATE_FILE in \
  "$MAIN_DIR/system/state/sources/workspace-updates.json" \
  "$MAIN_DIR/system/state/sources/workspace-status-published.json"; do
  if [ -f "$STATE_FILE" ]; then
    SWITCHBOARD_SCRIPTS_DIR="$LOCK_SCRIPTS_DIR" python3 - "$STATE_FILE" "$slug" <<'PY' >> "$LOG_FILE" 2>&1
try:
    import fcntl
except ImportError:  # Windows: flock() over msvcrt, system/scripts/flock_compat.py
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.environ.get("SWITCHBOARD_SCRIPTS_DIR") or _os.path.join(_os.environ.get("SWITCHBOARD_ROOT") or _os.path.expanduser("~/Development/switchboard"), "system", "scripts"))
    import flock_compat as fcntl
import json
import os
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
slug = sys.argv[2]
key = f"workstream:{slug}"
lock_path = path.with_name(f".{path.name}.lock")
lock_path.parent.mkdir(parents=True, exist_ok=True)
removed = 0
with lock_path.open("w") as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    payload = json.loads(path.read_text())
    for section in ("updates", "published"):
        entries = payload.get(section)
        if isinstance(entries, dict) and key in entries:
            del entries[key]
            removed += 1
    if isinstance(payload, dict) and key in payload:
        del payload[key]
        removed += 1
    if removed:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            Path(tmp_name).replace(path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise
print(f"state prune: removed {removed} entr{'y' if removed == 1 else 'ies'} for {key} from {path.name}")
PY
  fi
done

# Drop a one-line note in today's daily log if the directory exists
TODAY="$(date +%Y-%m-%d)"
DAILY="$SWITCHBOARD_DIR/notes/daily/$TODAY.md"
if [ -d "$SWITCHBOARD_DIR/notes/daily" ] && [ -f "$DAILY" ]; then
  printf '\n- Archived workstream: %s (auto, via switchboard-guardrails plugin)\n' "$slug" >> "$DAILY"
fi

echo "Archived $slug: $archive_out"

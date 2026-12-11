# Changes

## 2026-12-11

### Skills

- **Demo videos.** New skill `making-demo-videos` turns a narrated screen recording into a finished 1080p (or 4K) video: intro, body and outro cards from a brand profile, click-only zooms, the whole timeline kept with fillers silenced in place, voice cleanup, -16 LUFS loudness, a ducked music bed, captions from a reviewed SRT (speech-to-text optional), quality frames, a sound-off companion cut, and retention that keeps one rollback. It needs only ffmpeg plus numpy, OpenCV and Pillow, and `scripts/sample.py` makes a short video from invented inputs.

### Windows kit

- **Scripts ship executable.** The build marks every file that opens with a shebang executable and clears the bit on the rest, so a fresh clone on macOS or Linux runs `system/scripts/mux/cmux` and the other scripts by path. Builds made on Windows used to commit every script without it.
- **Seed with wmux closed.** `seed-session.ps1 -DryRun` no longer stops with "The property 'Count' cannot be found" when wmux is not running, or runs as a single process. The `Windows kit (wmux)` workflow passes again.

## 2026-12-09

### Landing and reports

- **Python floor check.** A done report is refused (exit 3, reason `python_floor_check`) when the branch adds Python that only 3.12 or later can parse, such as a quote reused inside an f-string field or a backslash inside one. `py_floor_check.py` compiles with `SWITCHBOARD_PY_FLOOR_PYTHON` when it names an older python, and otherwise runs a token check that finds the same forms. Kill switch `SWITCHBOARD_PY_FLOOR_CHECK_DISABLED=1`.
- **Landing survives a busy index.** When git says main's `.git/index.lock` exists, landing waits 1, 2, 3, 5, 8 and 11 seconds (one 30 second budget across rebase retries). A lock that outlasts the waits makes the report `blocked` with the worker's result kept, and the sweep's `stale-lock-landings` step lands the branch once the lock is gone. No lock file is ever deleted. Settings `SWITCHBOARD_FF_LOCK_WAITS` and `SWITCHBOARD_STALE_LOCK_RELAND_DISABLED=1`.
- **Rerun success replaces a failure.** A scheduled job's successful rerun (`--create-if-missing`, no attempt id) replaces its own failed row and is delivered once (`running-task-state.py update --rerun-success`). Worker rows never move, and a failure never replaces a success.
- **Partial reports land.** A blocked, deferred or needs-ruling report lands the worker's edits on main first (`dispatch.py land-partial`), and the row keeps its status.
- **Worktree retries.** Creating a task worktree retries while git reports the branch ref busy.
- **Faster close.** Closing a workstream the owner calls done takes seconds and commits its own archive move and README.

### Queue and CoS

- **Hold and jump.** `dispatch.py hold on --by <who> --reason "<why>" [--tell-running]` holds new workers with one command, and `hold off` lifts it. `router-dispatch.sh --jump-queue --jump-reason "<the owner's words>"` and `dispatch.py jump-queue` let an urgent ask start ahead of the queue.
- **Waiting workers free their slot.** A worker that is only waiting on the owner and has been idle for 10 minutes no longer holds a worker slot.
- **Sweep timeouts.** Each sweep step has its own time limit, and one slow release no longer ends the sweep before reap.
- **CoS stall watch.** `cos_stuck_watch.py` sends the owner a phone notice when the CoS tab sits on a dialog, or a worker prompt never reached CoS. The CoS delivery gate reads quoted heredocs correctly.
- **Blocked tabs close.** Blocked and deferred worker tabs close once their report is delivered, and stranded worktrees are cleared.

### Phone inbox (server side)

- **Inbox.** `inbox.py` builds the owner's list of open asks from the ledger and the feed, and `inbox_closure.py` drops asks a steer already settled, so the list shows only what is truly open. `inbox_server.py` serves it as cards on 127.0.0.1, reached from the phone only through a private Tailscale serve port. `app_push.py` sends phone notices over Tailscale with no third-party push service, and `phone_console.py` serves the app's CoS chat, workers view and note viewer. Demo fixtures sit in `system/scripts/fixtures/`. The companion Android app is its own repository, Switchboard Remote.

### Guardrails and secrets

- **Guardrails everywhere.** The Claude Code guardrail hook runs on both Bash and PowerShell, in every worker tab as well as the main checkout. `install-claude-skills.py` wires it into `~/.claude/settings.json` from `claude_hooks` in the skills manifest, and the Amp bridge runs the same rules on PowerShell.
- **Force push.** The force-push rule refuses every force form (plus-sign refspecs, `--mirror`, `--delete`, `--prune`, `--force-with-lease`), and `force_push_grant.py` records a one-time owner grant for a single named push.
- **Low-risk secrets.** `low_risk_secrets.py` keeps keys and low-risk passwords in Windows Credential Manager (`switchboard-<name>`) or `~/.switchboard/secrets` elsewhere, and scripts read them only through `get()`. The secrets gate refuses agent reads of either store. The skill-copy gate refuses edits to an installed skill copy and names the source to edit instead.
- **Paid model key.** `gemini-run.sh` is the one way to call the paid Gemini key, with a spending cap in `system/config/gemini-budget.json`.
- **Asks stay the owner's.** A worker can never answer an ask meant for the owner.

### Browser

- **Web steps.** A brief whose own text asks for a website action starts its worker with the signed-in browser extension (`claude_in_chrome_guard.py`), unless the brief says `Browser: none`.
- **One Allow.** The DevTools Allow dialog in the owner's browser appears at most once per browser start, and only after the owner says yes through CoS.

### Tools

- **Headless agent on stdin.** `switchboard-headless-agent.sh --stdin < file` reads the prompt from stdin, so a whole document no longer hits the Windows command line limit.
- **Pasted drafts.** The inject guard never reads a pasted draft as an empty composer, so a guarded send waits instead of typing over it.
- **Backups.** The nightly backup can no longer be blocked by a sync client holding its folder.
- **Scheduled tasks on Windows.** A task the laptop slept through no longer exits 127 when Task Scheduler runs it at wake (`system/windows/task-run.sh`).
- **Dropbox drift.** `dropbox_drift.py` tells CoS when Dropbox has rewritten the checkout behind git, for example with conflicted copies after a reinstall.


## 2026-12-05

### Finished-worker guard

- **One turn only.** A prompt the owner types in a finished worker tab opens that tab for that one turn. The hook records where the session transcript stood and closes the tab again once the transcript shows the turn ended. An unreadable transcript counts as ended.
- **Fails closed.** A turn record with no transcript to watch, or one that cannot be read, keeps the tab closed. An unreadable injected-prompt log keeps the tab closed too.
- **Harness rows do not end a turn.** A background task notice or an auto-compact summary that arrives mid-turn no longer cuts the owner's turn short.
- **Report retries.** Only two exact variable settings may sit in front of a report retry: `REPORT_TO_COS_NO_HOOKS=1` and `SWITCHBOARD_NO_ROBOT=1`. Command substitution, backticks, unquoted `#` and unusual `$` forms are refused, and plain `$NAME` is allowed. Script and `cd` targets resolve through real paths, and the main checkout behind a task worktree counts as trusted.
- **Adopted tabs.** An old live row that shares a finished tab no longer reopens it.

### Time and links

- **`owner_time.py`.** `python3 system/scripts/owner_time.py now` prints the owner's time with its zone and UTC beside it, and `convert <time>` does the same for a ledger time. The zone is `SWITCHBOARD_TZ`, else America/Los_Angeles. Launch prompts carry a Clock line, steers say when they were sent, and `running-task-state.py show` lists each time in the owner's zone under `_times`.
- **Live review notes.** A review link in a mid-task ask opens the note while it is still only in the worker's worktree: the note-links bridge (protocol 9) opens a live copy at `local/live-notes/` until the task lands, then the same link opens the landed note. `review_surface.py link` from main finds the task that holds the note.

### Landing and backups

- **Rulings land cleanly.** A ruling or close-out written into a workstream `CONTEXT.md` on main is written and committed under the landing lock, so a worker's finish never refuses that line as a stray write. Finish also logs git's message when a rebase fails.
- **Busy backup folder.** On Windows, the backup's final rename retries "access denied" and "in use" for about 20 seconds, waits longer while a sync client holds the folder, and then names the program holding it.

### Scheduling and people

- **Weekday schedule.** `scheduled_jobs.py` adds a `weekdays` schedule, Monday to Friday. A missed Friday run is a catch-up, never a weekend run.
- **`people_maintenance.py`.** The people-profile tool that start of day, context sync and the worker prompt already call is now included. It audits profiles, rebuilds `people/index.md`, and with `--archive-stale` (and `--dry-run` first) moves profiles of people with no two-way contact in 6 months to `people/_archive/`. Owner identity comes from install placeholders, and extra keeps go in `system/config/people-maintenance.json`.

### Kit

- **Public scan.** The home-folder pattern in `scan_public.py` is written so the kit's own scan does not flag it.

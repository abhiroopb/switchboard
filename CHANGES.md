# Changes

## 2026-12-12 (1.2.0)

### Phone Inbox server

- **Everything Switchboard Remote 1.7.0 calls.** The Inbox server now answers `/api/read` (a shared read point per chat, so the phone and the tablet open a chat at the same unread line), `/api/wmux/scroll` (Page Up and Page Down in a pane), `/api/cos/dialog` (a Claude Code dialog in the CoS pane, answered from the phone) and `/api/feed` (the phone feed below). The protocol is `switchboard-inbox 12`.
- **CoS dialogs reach the phone.** `cos_dialog.py` reads the CoS pane when its transcript goes quiet and finds a Claude Code dialog: a block of options above an "enter to confirm" or "esc to cancel" footer at the bottom of the screen. The dialog shows in the CoS tab and in Needs you with each option as a button, secret values masked, and one push. A tap re-reads the screen, sends nothing when the dialog changed or left, and presses Enter only after the marker lands on the chosen option. A dialog too long to show whole allows only its "no" options from the phone. `SWITCHBOARD_COS_DIALOG=off` stops the watch.
- **Phone messages wait behind a dialog.** The inject guard and the cmux shim count a dialog footer in the last three non-blank lines, with no input rule under it, as a held composer. A phone message is never typed into a dialog, and the phone says it is waiting on one.
- **Phone feed, log only.** `phone_feed.py` keeps notifications from the apps you allow (Google Home and Nest by default, or the package names in `SWITCHBOARD_PHONE_FEED_APPS`) for 14 days in the server's private folder, purged every hour, with daily counts per app and channel and the app's own health numbers. A resent batch is stored once, and the rate limit counts per paired device. It makes no cards, pushes or CoS messages, and no notification text reaches the log. `SWITCHBOARD_PHONE_FEED=off` refuses every post. Read it at the computer with `phone_feed.py summary`, `health` and `purge`.
- **One delivery per message.** A long phone message that Claude Code wraps in pasted-content tags counts as delivered, so it is never typed a second time. An answer on a Needs you card reaches CoS once and whole, and a CoS chat ask about a reported task no longer shows beside that task's own card.
- **Answers in the CoS chat close their cards.** A CoS chat reply that names one option closes that ask, and `inbox.py settle` closes a task's rulings and linked asks after a steer. A CoS message with no options or question never becomes a card.
- **Decisions stay until answered.** A done report with options and a lean, and every decision CoS records, shows in Needs you titled by its question until it is answered, closed or steered. A step that names a later date waits until then.
- **CoS tab.** Phone messages sit at the time they were sent, the outbox follows the transcript, notice lines are shorter, and the header names the reason a message waits.
- **Workers tab.** The worker lists are cached and kept on disk, so the first request after a restart answers at once, and the wire copy drops empty fields.

### Guardrails

- **Only the owner answers a CoS dialog.** The guardrails hook refuses an agent command that calls the dialog module's answer path, under its own name or another.

## 2026-12-11 (1.1.0)

### Remote access (optional, Windows)

- **Reach this computer from your phone.** `system/remote-access/remote-access.ps1` sets up Tailscale on your own tailnet, RustDesk locked to that tailnet (direct IP on 21118, your password, no public ID server or relay, Windows Firewall rules on every adapter but Tailscale's), a phone-only access policy with its own tests, a Tailscale watchdog, the Inbox server shared on the tailnet with `tailscale serve`, the Switchboard Remote download, and pairing by QR code. Off until you run it. Every step shows a plan first, is safe to run again and has an undo, installers are checked against their published SHA-256 and their maker's signature, and the admin part runs under one UAC prompt. See [docs/remote-access.md](docs/remote-access.md).
- **Travel mode, light.** `system/remote-access/travel-light.ps1 on` with the toggles you pick (keep awake on mains power, screen off and lock, a Windows Update pause renewed daily), checks for the remote apps it finds, and one `off` that puts every change back.
- **Tested on clean machines.** `.github/workflows/remote-access.yml` installs, re-runs, turns travel mode on and off, and undoes everything on a fresh Windows runner, then pairs Switchboard Remote with the Inbox server on a fresh Android emulator and answers a card.

### Browser sign-in (optional)

- **An agent signs in with your password manager's login, in your own browser.** `system/browser-signin/` is a Chrome extension (Brave and Edge too) with a native host and a CLI. Bitwarden is the default provider, with 1Password and Dashlane as options. It fills only on the site's exact https sign-in host, only into a password field and only in a tab it opened, refuses bank, payment, tax, email and password-manager sites, installs only committed code and updates itself. Install is one Load unpacked. See [docs/browser-signin.md](docs/browser-signin.md).

### Phone Inbox server

- **Everything Switchboard Remote 1.5.6 calls.** The Inbox server now answers the app's Inbox (Needs you, Done, to-dos, Later, swipes, undo), Workers (list, detail, report, hide, New worker), CoS chat, uploads, files and the viewer, with the app's own header, cookie and pairing link. Device names come from `SWITCHBOARD_INBOX_DEVICES`. `inbox_testbed.py` runs a sandboxed server with invented cards for trying the app.
- **Answers name their question.** An answer that names its question answers only that one, so changing an earlier answer never settles a newer question, and an inbox close never closes your matching to-do.
- **Home time zone.** `owner_time.py` uses `SWITCHBOARD_TZ` or this computer's own zone, never a fixed default.
- **Leftover child processes.** On macOS and Linux a finished program's leftover child is stopped, so its output comes back.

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

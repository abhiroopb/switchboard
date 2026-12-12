# switchboard

**Run a team of AI coding agents from one chat.**

![switchboard running in wmux: the Chief of Staff tab in the center routes two asks to workers, the sidebar lists the worker tabs with their status above a file tree of the repo, and the browser panel on the right shows a finished draft for review. All content is invented.](docs/images/wmux-switchboard.png)

One agent in one chat is fine for a quick question. Give it a week of real work and you end up babysitting: re-explaining context, waiting for it to finish before you can ask the next thing, and scrolling back to find what it decided yesterday.

switchboard turns that into a team. You talk to one agent, the Chief of Staff. It plans your day, turns each ask into a task, and hands every task to its own worker agent, in its own terminal tab and its own copy of the code. Workers run side by side and report back in one line. You stay in one thread the whole time.

I built it to run my own working day, so the examples lean toward product work: drafting docs, reviewing pull requests, preparing meetings. Nothing in it is PM-specific, though. If you can describe the work to an agent, switchboard can hand it out.

## Why you might want this

You already use a coding agent, and you keep wishing it could do three things at once. switchboard is probably for you if one of these sounds familiar:

- **The list is longer than one chat.** A doc to draft, two pull requests to review and a meeting to prep, all before lunch. Here each one goes to its own agent, and they run at the same time.
- **You keep re-explaining.** Context lives in plain files every agent reads, so the agent working on Thursday knows what you decided on Monday.
- **You want to walk away.** A worker that needs a decision picks a sensible default and keeps going, and the question waits for you in one place. With [Switchboard Remote](https://github.com/abhiroopb/switchboard-remote), the phone app, you can answer from anywhere.
- **You want the last word.** Emails and messages to other people are drafted for you to read, and nothing is sent until you say so.

If you mostly ask one-off questions, a plain chat is simpler and you'll be happier with it.

## What you get

- **Parallel work.** Each task gets its own tab, its own branch and its own copy of the code, so workers don't trip over each other. Finished work lands on your local `main`, and the rare conflict comes back to you as a question.
- **One place to talk.** Workers never sit waiting in their own tabs. When one needs a decision, the question comes to the Chief of Staff with options and a default, and the worker carries on with the default until you answer.
- **A day with a shape.** `start of day` builds a plan from your to-do list, calendar and open work. `end of day` writes down what happened and what's next, so tomorrow's agents don't start from a blank page.
- **Plain files on your machine.** The rules are one `AGENTS.md`. Context is Markdown in the same folder, which doubles as an Obsidian vault. Nothing goes to other services unless you connect one and ask. Your agents' model provider sees what they read, as usual.
- **Guardrails.** Hooks block risky commands like force pushes, blanket `git add -A` and deletes outside scratch folders. Messages to other people are drafted for you to approve, and never sent on their own.
- **Bring your own agent.** Running several workers at once needs [Claude Code](https://claude.com/claude-code) or [Amp](https://ampcode.com). Codex CLI, Cursor, Gemini CLI and chat tools get the same rules and skills in a single session.
- **A phone remote, if you want one.** [Switchboard Remote](https://github.com/abhiroopb/switchboard-remote) is a separate Android app that talks to switchboard on your laptop over your own Tailscale network. It shows what needs you, what finished and what's running, and sends your answers back. switchboard's Inbox server (`system/scripts/inbox_server.py`) is what it pairs with. Its README covers the app itself.
- **Remote access, if you want it.** One optional script sets up the phone side on Windows: Tailscale on your own tailnet, RustDesk locked to that tailnet for the full screen, the Inbox server shared only on the tailnet, a watchdog, a phone-only access policy with tests, and pairing by QR code. Every step shows a dry run first, is safe to run again and has an undo. A light travel mode (keep awake, lock the screen, pause Windows Update) has a toggle for each change and one `off`. See [docs/remote-access.md](docs/remote-access.md).
- **Browser sign-in, if you want it.** An optional Chrome extension (Brave and Edge work too) lets an agent sign in to an ordinary site with a login from your password manager: Bitwarden by default, 1Password or Dashlane if you use those. The password goes from the manager's CLI to the sign-in form and nowhere else. It fills only on the site's exact sign-in host and only into a password field, and refuses banks, payment, email and password-manager sites. Install is one Load unpacked; updates arrive on their own. See [docs/browser-signin.md](docs/browser-signin.md).

## What a day looks like

![A day with switchboard: start of day builds the plan, you dispatch work through the day, workers report back, end of day saves context for tomorrow](docs/images/day.svg)

1. **Start of day.** Type `start of day` in the Chief of Staff tab. You get today's plan: what's due, what's waiting on you, and what's still running.
2. **Hand things off.** Describe a task in plain words, like `Draft the Q3 planning doc from my notes in workstreams/planning`. The Chief of Staff files it under a workstream (a folder for one ongoing project, holding its notes and history), opens a worker, and replies with one line.
3. **Keep going.** Hand off more. Workers run side by side. Their questions and results show up in the Chief of Staff thread, and anything only you can do lands on your to-do list.
4. **Review.** Finished work arrives as a Markdown review note you can open in Obsidian or any editor, with drafts shown in full.
5. **End of day.** Type `end of day`. The Chief of Staff saves notes, closes finished tabs and leaves tomorrow a clear starting point.

![An illustration of the Chief of Staff thread with invented example data](docs/images/chief-of-staff.svg)

## Try it

Open your coding agent (Claude Code, Codex, Amp, Cursor or another) in an empty folder and paste:

```
Install switchboard from https://github.com/abhiroopb/switchboard. Clone it into ~/Development/switchboard-src, read INSTALL.md, and follow it. Ask me only the questions it lists.
```

The agent checks your machine and asks up to nine short questions: your name and email, where to install, which agents to set up, the full loop or a single session, your time zone, which services to connect now, how agents may use a browser, and which tabs open each day. Then it shows a dry run, installs, and runs the checks. You do every sign-in yourself, and no token is written into the repo. The steps are in [INSTALL.md](INSTALL.md) if you'd rather run them by hand.

### What you need

- **Everywhere:** Python 3.11 or newer with PyYAML, git and ripgrep.
- **The full parallel loop:** macOS with [cmux](https://github.com/manaflow-ai/cmux), or Windows 11 with [wmux](https://wmux.org), and workers running Claude Code or Amp.
- **A single session (any OS, any terminal):** any coding agent that reads `AGENTS.md`, or any chat tool that takes a system prompt. You get the rules, skills, to-do list, routines and review notes, and the agent works through tasks one at a time.
- **Optional:** Obsidian for reading notes, `gh` for GitHub work, Bun for the Claude Code plugin hooks.

## How it works

![How switchboard works: you talk to the Chief of Staff, which dispatches tasks to parallel workers in their own worktrees and tabs, and each worker reports back](docs/images/architecture.svg)

| Piece | What it does | Where |
|---|---|---|
| Rules | What every agent follows: routing, reporting, writing style, safety. | `AGENTS.md` |
| Chief of Staff | Plans, routes and summarizes. It never does the work itself. | `system/chief-of-staff-prompt.md`, `routines/` |
| Dispatcher | One working copy (a git worktree), branch and tab per task, plus landing, retries and cleanup. | `system/scripts/dispatch.py`, `router-dispatch.sh`, `report-to-cos.sh` |
| Terminal | cmux on macOS, wmux on Windows, behind one shared interface. | `system/scripts/lib/mux.py`, `system/windows/` |
| To-do list | Local to-dos with priorities, due dates and optional calendar holds. | `system/skill-overrides/todo/` |
| Skills | Chief of staff, closing the day, drafting docs, recall, link triage, prototypes, presentations, git and pull request helpers, and 31 bundled third-party skills. | `.agents/skills/`, `system/vendor/skills/` |
| Reviewers | Reviewer personas (engineer, designer, skeptic, security and more) for a second opinion on any draft. | `sub-agents/` |
| Connectors | Optional Google (Gmail, Calendar, Drive, Docs, Sheets, Slides), Dropbox, GitHub and Slack, through your own apps and sign-ins. | `system/connectors/` |
| Guardrails | Hooks and plugins that block risky commands and unapproved sends. | `.claude/hooks/`, `system/amp-plugins/` |
| Templates | PRD, decision, meeting, status and review note templates. | `templates/` |

Want more?

- [How it works](docs/how-it-works.md) covers every moving part.
- [Your first day](docs/first-day.md) walks through day one, step by step.
- [Customize](docs/customize.md) covers your own skills, workstreams, rules and an organization profile.
- [Connectors](docs/connectors.md) sets up Google, Dropbox, GitHub and Slack.
- [Browser control](docs/browser-control.md) explains how agents use a browser safely.

## Safety and privacy

- **Local first.** Your notes, to-do list, people profiles and state live in your install folder. The folders that hold private data (`local/`, `people/`, `notes/sensitive/`, `system/state/`) are gitignored.
- **No sends without you.** Slack messages and emails are drafted and shown in full. They go out only when you say "send it" for that exact text.
- **No pushes by default.** Your switchboard folder has no git remote, and automatic push stays off unless you turn it on.
- **Leak checks.** If you share your own copy, `system/kit/` builds a filtered public version and refuses to publish anything that matches your private deny lists, a personal-data detector or a secret scanner. See [SECURITY.md](SECURITY.md).

Background jobs run under your own accounts. Read `AGENTS.md` and the guardrail hooks before you turn on background jobs.

## FAQ

**Is this a product or a framework?** It's a working setup you install and then make your own. It has opinions about how agents should behave, and every one of them lives in a file you can edit.

**Does it work on Linux?** The single-session mode does. The parallel loop needs cmux or wmux, which run on macOS and Windows.

**Can two agents edit the same file?** Each worker has its own worktree, so edits never collide while work is running. If two workers change the same lines, the second one to land gets a rebase conflict, and the dispatcher tells you.

**What are the names in the code?** Folders, scripts, plugins and skills use `switchboard`, environment variables start with `SWITCHBOARD_`, per-user state lives in `~/.switchboard`, and the install manifest is in `.switchboard-kit/`.

**What does it cost?** switchboard is free for noncommercial use. Your agents bill you as usual.

## License

switchboard's own code and docs are free for personal and other noncommercial use under the [PolyForm Noncommercial License 1.0.0](LICENSE.md). Commercial use isn't permitted. The bundled third-party skills keep their own MIT or Apache-2.0 licenses, listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

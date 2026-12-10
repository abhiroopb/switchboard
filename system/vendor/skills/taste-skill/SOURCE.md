# Source

- Repository: https://github.com/Leonxlnx/taste-skill.git
- Commit: `12af471f627f866411b4bd785b19646d3672784c`
- Path: `skills/taste-skill`
- Fetched: 2026-11-01
- Safety review: 2026-11-01
- License file copied to `LICENSE.upstream` (MIT).
- Local edit: replaced `name: design-taste-frontend` with `name: taste-skill` (1 place(s) in SKILL.md)
- Local edit: `scripts/lib/cdp.mjs` runs the page inspector headless in the switchboard sanctioned profile (`~/.cache/chrome-devtools-mcp/chrome-profile`, or `SWITCHBOARD_TASTE_PROFILE`) instead of a throwaway profile, only with Chrome itself and off the record (`--incognito`) so its stored sign-ins are never read or written, never deletes it, stops Chrome gently before a forced kill, and when a chrome-devtools-headless session holds it says to take the checks with those tools (9 edits, listed in `system/config/claude-skills-manifest.yaml`).
- Local edit: `SKILL.md` gains an "Owner exemplars first" section before "Page or app screen": when the project has `knowledge/build-exemplars.md`, the owner's closest exemplar sets structure, components and look, and `draw.mjs` deals a direction only when nothing fits (1 edit, listed in `system/config/claude-skills-manifest.yaml`).

Refresh with `python3 system/scripts/install-claude-skills.py vendor taste-skill` after updating `ref` in `system/config/claude-skills-manifest.yaml`.

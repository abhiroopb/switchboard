# Building a shareable copy

The working checkout is the one source of truth, and it stays on this machine: no remote, no automatic push. `build_tier.py` makes a filtered copy for sharing, built from the checkout and never edited by hand except through the override step below.

## What an update carries

A request to update the shareable copy means systemic changes only: generic tooling, scripts, tests, prompts and the rules that describe how the system works (for example how note links open). It never carries personal rules or data: no names, machines, devices, accounts, workstreams, private topics or the owner's own rulings, even when a source commit mixes them with a generic change. Bring over every systemic change since the copy was last synced, not only the latest ones, and list what went in by area and what was left out as personal.

## Files

| File | Ships | What it is |
|---|---|---|
| `build_tier.py` | yes | The engine: filter, three-way merge, overlay, gates, write, commit, push. |
| `tiers.yaml` | yes | The targets and their generic rules (excludes, overlay, gates, author, visibility). |
| `adapter_indexes.py` | yes | Rewrites `adapters/PORTABILITY.md`, `portability.json` and `SKILLS.md` from the files that ship (`adapter_indexes: true`). |
| `public-names.rules` | no | The public name: the checkout's own names in paths and text become the tier's name. |
| `adapter_indexes.py` | yes | Rewrites `adapters/PORTABILITY.md`, `portability.json` and `SKILLS.md` from the files that ship (`adapter_indexes: true`). |
| `scan_public.py` | yes | Generic personal-data detectors: emails, phones, chat and document ids, IPs, home paths, image metadata, quoted rulings. |
| `gitleaks.toml` | yes | gitleaks defaults plus reviewed false positives. |
| `overlay/public/` | yes | The public repository's own files: README, INSTALL, LICENSE, notices, docs, images, original skills. |
| `local/kit/public.rules` | never | Owner-local excludes, renames and rewrites that name a company term or a private topic. |
| `local/kit/personal-deny.txt` | never | Owner-local deny list: your identity, private paths, workstream names, every people profile name. |
| `local/kit-deny-list.txt` | never | Owner-local employer deny list (`check-profile-leaks.py` format). |

## Build

```
python3 system/kit/build_tier.py build --tier public --out <clone> [--report r.json] [--keep-failed <dir>]
python3 system/kit/build_tier.py build --tier public --out <clone> --commit
python3 system/kit/build_tier.py push --tier public --out <clone>
```

1. **Filter.** The source is read at the last built revision (base) and at the new one (theirs). Tracked files only, minus the excludes, with renames and rewrites applied. A `rewrite_in <glob> <regex> => <text>` rule rewrites only the files that match the glob. `--rev WORKTREE` reads an unlanded task branch from disk.
   **Names.** `names:` in `tiers.yaml` points at `public-names.rules`: ordered `name <regex> => <text>` rules (plus `name_in <glob> ...` and `skip <glob>`) that rename every path and every text file. They run after the filter on base, theirs and ours alike, so the merge compares like with like and a hand edit survives the rename. The rules must stay idempotent, and a rule's output is permanent: base and ours get today's rules too, so changing an output reaches only lines that change. `forbid <regex>` lines are the coverage check: a match left after renaming stops the build. Two paths that would land on one name (case-insensitively) stop it too. Glob lists in `tiers.yaml` stay written for source paths; the engine also matches them under the public name, refuses a wildcard exclude or keep that names a renamed path, and checks deny terms in both forms.
2. **Merge.** The change from base to theirs is merged into the last published tree (ours, the clone's `HEAD`), file by file, with `git merge-file`. Edits made for the public copy survive later builds. A conflict stops the build and names the file. `--conflicts source` settles each conflicting hunk with the source's side instead (other public edits in that file stay), and the report lists those files under `settled_for_source` so a reviewer can read them.
   The base is filtered with the rules the last committed build used (`local/kit/<tier>.last-rules/`, saved by every `--commit`, or `--base-rules <dir>`), and the new source with today's rules. A rule change therefore merges like a source change, and a new rule reaches lines that did not change.
3. **Override.** `--override <dir>` replaces files with hand-resolved versions. It is for conflicts and for the rare line no rule can fix. The next build keeps the result, because it is now in ours.
4. **Overlay.** `overlay/public/` lands at the root of the copy.
5. **Gate.** The checks are the deny lists, the private identifier guard, `scan_public.py` and gitleaks (`SWITCHBOARD_GITLEAKS` names the binary). A file under a `drop_on_hit` glob that fails is left out and listed. Any other failure stops the build, and a stopped build writes nothing into the clone. `--skip-gate` is for fix-up passes and turns the build into a dry run.
6. **Write.** The tree is synced into the clone, `.switchboard-kit/tier.json` records the source revision, and `--commit` commits under the target's neutral author.

## Rename the published tree

```
python3 system/kit/build_tier.py names --tier public --out <clone> [--override <dir>] [--write-to <dir> [--no-gate]] [--commit]
```

Gives the clone's `HEAD` tree the public name with no source change: the names stage, then the adapter indexes, the manifest and the full gates. The version stamp stays as it was. `--override` adds hand files (renamed too), `--write-to` writes a scratch copy outside the clone for tests, and `--no-gate` is allowed only there. Use it when the build record no longer matches the clone, where a source build would replace the reviewed public tree. The next source build after that needs `--base-rev <the source revision the published tree matches>`, or it takes the source's copy of every file.

## Push

`push` refuses unless the clone is on `main`, the remote exists, and `gh repo view` reports the visibility `tiers.yaml` expects. It never forces. The repository is created private, and it becomes public only on the owner's explicit word, after which `visibility` in `tiers.yaml` changes to `PUBLIC`.

## Install tests

A fresh-install test of the built clone clones it with `git clone --no-hardlinks` into scratch outside Dropbox (for example `%LOCALAPPDATA%\switchboard\worktrees\<task>\.amp\in\<task>\itest`). A plain local clone hard-links every git object, and Dropbox cannot sync a hard-linked file: all 1,868 objects in the synced switchboard clone showed as "give Dropbox permission" sync issues. The guardrail hook refuses the plain form, and `python3 system/scripts/dropbox_hardlinks.py scan|fix <path>` finds and splits existing links.

## First build

A first build into an existing tree can start from it with `--bootstrap-ours <tree>` and take an older source folder as base with `--bootstrap-base <folder>`, so earlier hand edits carry over. Later builds need neither flag.

## Tests

`python3 -m unittest test_build_tier` from `system/kit` covers the rules parser, filters, merge cases, overlay, the deny and public gates, and a full build into a temporary repository, all with invented data.

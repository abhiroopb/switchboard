#!/usr/bin/env python3
"""Copy manifest skills into ~/.claude/skills so Claude Code and Amp both read them.

Manifest: system/config/claude-skills-manifest.yaml. Each installed copy carries a
`.switchboard-source` file (origin, content hash, time) so `--check` can tell a source
update from a hand edit, and `--prune` only ever removes copies this script made.

Usage:
  install-claude-skills.py                 install or refresh every manifest entry
  install-claude-skills.py --check         report drift; exit 1 when any
  install-claude-skills.py --prune         remove managed copies not in the manifest
                                           (refused when more than 5 would go at once)
  install-claude-skills.py --dry-run       print the plan only
  install-claude-skills.py --skip-missing  treat every entry whose source is absent as dormant
                                           (one `·` line each, no failure); for kit installs
                                           where a source library is not present
  install-claude-skills.py vendor <name>   refresh system/vendor/skills/<name> from its pinned repo
  install-claude-skills.py vendor --all    refresh every vendor entry

An entry with `absent_ok_on: [win32]` is dormant on those platforms when its source
is absent, with no flag needed. On any other platform, and for any entry without the
field, a missing source still fails, so a skill that should exist cannot go quiet.

An entry with `only_on: [win32]` does not exist for any other platform: it is not
installed, not checked, and --prune removes a managed copy there.

A pattern entry with `machine_gate: <KEY>` is dormant unless <KEY> is on for this machine,
in the environment or in local/machines/<MACHINE>.env. The default is off.

A dormant pattern never counts as a delete. Copies that came from its source and match it
stay in place through --prune and pass --check, so a missing or empty source root or a
closed gate cannot remove anything.

A real folder at the destination with no marker and the same content as its source is
adopted: the marker is written and no other file changes. A folder that differs is still
refused without --force.

Copies are protected:
- An installed copy edited by hand is saved to gitignored local/skill-edits/<name>-<time>/
  before the source version replaces it, and before --prune removes it. Nothing edited is
  lost; move the wanted lines into the source. The CoS line (an `edit-backup` notice) says
  whether the saved copy differs from the restored source and in which files, names the task
  whose Claude session log wrote into the copy (else the tasks running then), and carries a
  Follow-up for the port (rt-a16bfe0c2e4e). The skill-copy guard (plugin hooks/skill-copy-gate.ts)
  refuses such writes in the first place.
- Each copy is built in ~/.claude/.skills-staging and swapped in with two renames, so one
  locked file fails that skill alone and never leaves a half-deleted folder.
- A link or junction at the destination is unlinked, never followed, so no run can delete
  a source folder. A destination inside a source root, or a source root inside it, is refused.
- Install and prune refuse to run from a task worktree against the real home: a worktree
  holds the branch's skills, which would replace main's. `sync-skills.py` always uses main.
- `--check` fails when a skill's folder name and its frontmatter `name` differ (Claude reads
  the folder, Amp the frontmatter), and lists unmanaged folders, ignoring synced/ and wmux/.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "system/config/claude-skills-manifest.yaml"
MARKER = ".switchboard-source"
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store", ".git")
SKIP_IN_HASH = {MARKER, ".DS_Store"}


LISTING_STATES = ("on", "name-only", "user-invocable-only", "off")
PLATFORM = sys.platform
GATE_ON_VALUES = {"on", "1", "true", "yes"}
# Folders in ~/.claude/skills that other installers own: Claude's account sync (synced/)
# and the wmux install (wmux/). Never managed, never reported as unmanaged.
FOREIGN_FOLDERS = {"synced", "wmux"}
PRUNE_CAP = 5
STAGING_MAX_AGE = 3600
NOTICES: list[dict] = []


def _os_replace(src, dst):
    """os.replace, retried for up to 5 s on Windows while another process has dst open."""
    for attempt in range(50):
        try:
            return os.replace(src, dst)
        except PermissionError:
            if os.name != "nt" or attempt == 49:
                raise
            __import__("time").sleep(0.1)


def notice(kind: str, name: str, text: str, **extra) -> None:
    """One event worth a CoS line (sync-skills.py sends and dedupes them)."""
    NOTICES.append({"kind": kind, "name": name, "text": text, **extra})


def is_link(path: Path) -> bool:
    """A symlink or a Windows junction. Either is unlinked, never walked or deleted through."""
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def unlink_link(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        os.rmdir(path)  # a junction: rmdir removes the link, never its target


def is_linked_worktree(root: Path) -> bool:
    """A task worktree has a .git file pointing at main's git dir; main has a .git folder."""
    return (root / ".git").is_file()


def frontmatter_name(skill: Path) -> str | None:
    try:
        lines = (skill / "SKILL.md").read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, sep, value = line.partition(":")
        if sep and key.strip() == "name":
            return value.strip().strip("\"'")
    return None


def absent_ok(entry: dict, skip_missing: bool = False) -> bool:
    """True when this entry having no source is dormant rather than a failure."""
    return skip_missing or PLATFORM in (entry.get("absent_ok_on") or [])


def machine_setting(key: str) -> str:
    """The value from the environment, else this machine's local/machines/<MACHINE>.env.

    Same file and host rule as comms_triage_setting.py. A file a sync client carried from
    another machine has that machine's name, so it never switches this one on.
    """
    if os.environ.get(key):
        return os.environ[key]
    machine = (os.environ.get("SWITCHBOARD_MACHINE") or socket.gethostname()).split(".")[0].upper()
    try:
        lines = (ROOT / "local" / "machines" / f"{machine}.env").read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    value = ""
    for line in lines:
        name, sep, val = line.strip().partition("=")
        if sep and name.strip() == key:
            value = val.strip().strip("\"'")
    return value


def load_manifest(path: Path = MANIFEST, home: Path | None = None, skip_missing: bool = False) -> dict:
    """Read the manifest and expand `pattern:` entries into one entry per skill.

    A pattern entry (`pattern: "example-*"`, `source: agents`) stands for every
    directory under that source root whose name matches the glob and holds a
    SKILL.md. An explicit `name:` entry wins over a pattern match for the same
    name, so a family can be listed as `name-only` with a few named exceptions.

    With `skip_missing`, or when the entry's `absent_ok_on` names this platform, a
    pattern that matches nothing is recorded under `data["dormant_patterns"]` instead
    of stopping the run. A kit install on a machine without an organization skill catalog
    has no `example-*` skills; that is a dormant family, not an error. A `machine_gate`
    that is not on for this machine makes a pattern dormant without reading its root.
    """
    data = yaml.safe_load(path.read_text()) or {}
    data.setdefault("skills", [])
    # A name that only_on leaves out on this platform stays out: a pattern over the same
    # source root must not bring it back (a skill listed only_on: [windows] stays off macOS).
    excluded = {e["name"] for e in data["skills"] if "name" in e and e.get("only_on") and PLATFORM not in e["only_on"]}
    data["skills"] = [e for e in data["skills"] if not e.get("only_on") or PLATFORM in e["only_on"]]
    # The organisation profile (apply-profile.py) may list extra skills, such as a
    # profile's own site builders, in claude-skills-manifest.profile.yaml.
    extra_path = path.with_name("claude-skills-manifest.profile.yaml")
    if extra_path.exists():
        extra = yaml.safe_load(extra_path.read_text()) or {}
        data["skills"] = list(data["skills"]) + list(extra.get("skills") or [])
    data.setdefault("sources", {})
    data.setdefault("destination", "~/.claude/skills")
    data.setdefault("claude_settings", {})
    data["deny_rules"] = parse_deny_rules(data.get("claude_permissions"))
    data["hook_specs"] = parse_hooks(data.get("claude_hooks"))
    data["allow_rules"] = parse_allow_rules(data.get("claude_permissions"))
    home = home or Path.home()
    named = [e for e in data["skills"] if "name" in e]
    names = [entry["name"] for entry in named]
    foreign = sorted(set(names) & FOREIGN_FOLDERS)
    if foreign:
        raise SystemExit(f"manifest names a folder another installer owns: {', '.join(foreign)}")
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise SystemExit(f"manifest lists a skill twice: {', '.join(duplicates)}")
    expanded: list[dict] = list(named)
    seen = set(names)
    data["dormant_patterns"] = []
    for entry in data["skills"]:
        if "pattern" not in entry:
            continue
        try:
            root = resolve(data["sources"][entry["source"]], home)
        except KeyError:
            raise SystemExit(f"pattern {entry['pattern']}: unknown source '{entry.get('source')}'")
        gate = entry.get("machine_gate")
        if gate and machine_setting(gate).strip().lower() not in GATE_ON_VALUES:
            data["dormant_patterns"].append({"pattern": entry["pattern"], "source": entry["source"],
                                             "why": f"{gate} is not on for this machine"})
            continue
        matches = sorted(p for p in root.glob(entry["pattern"]) if (p / "SKILL.md").exists())
        if not matches:
            if absent_ok(entry, skip_missing):
                data["dormant_patterns"].append({"pattern": entry["pattern"], "source": entry["source"],
                                                 "why": f"no source under {root}"})
                continue
            raise SystemExit(f"pattern {entry['pattern']}: no skill matches under {root}")
        for match in matches:
            if match.name in seen or match.name in excluded or match.name in FOREIGN_FOLDERS:
                continue
            seen.add(match.name)
            child = {k: v for k, v in entry.items() if k != "pattern"}
            child["name"] = match.name
            child["from_pattern"] = entry["pattern"]
            expanded.append(child)
    for entry in expanded:
        state = entry.get("listing", "on")
        if state not in LISTING_STATES:
            raise SystemExit(f"{entry['name']}: listing must be one of {', '.join(LISTING_STATES)}, got {state!r}")
    data["skills"] = expanded
    return data


def sync_claude_settings(data: dict, home: Path, dry_run: bool, skip: set[str] | None = None) -> list[str]:
    """Write the manifest's listing states and listing budget into ~/.claude/settings.json.

    Touches only `skillOverrides` keys that belong to manifest skills (sets the
    non-default ones, removes a stale key when a skill goes back to `on`), the
    keys under the manifest's `claude_settings:` block, and `permissions.deny`,
    where it adds each rule in the manifest's `claude_permissions.deny:` list that
    is missing, and `permissions.allow`, where it adds each missing rule from
    `claude_permissions.allow:` the same way. It never removes a deny or allow
    rule: one the owner added stays, and a rule dropped from the manifest is
    removed by hand. It also keeps each `claude_hooks:` entry in `hooks`
    (merge_hooks): only the switchboard hook commands that run a manifest script are
    added, replaced or moved. Everything else in the
    file is left as it is. Names in `skip` (dormant skills with no source on this
    machine) get no override, so a later install of the source starts clean.
    Returns one line per change; empty when nothing moved.
    """
    path = home / ".claude" / "settings.json"
    settings = read_settings(path)
    overrides = dict(settings.get("skillOverrides") or {})
    changes: list[str] = []
    for entry in data["skills"]:
        name, state = entry["name"], entry.get("listing", "on")
        if skip and name in skip:
            continue
        if state == "on":
            if name in overrides:
                overrides.pop(name)
                changes.append(f"skillOverrides[{name}]: removed (back to on)")
        elif overrides.get(name) != state:
            overrides[name] = state
            changes.append(f"skillOverrides[{name}]: {state}")
    for key, value in (data.get("claude_settings") or {}).items():
        if settings.get(key) != value:
            settings[key] = value
            changes.append(f"{key}: {value!r}")
    changes.extend(merge_hooks(settings, data))
    changes.extend(merge_allow_rules(data, settings))
    missing = missing_deny_rules(data, settings, home)
    if missing:
        permissions = dict(settings.get("permissions") or {})
        permissions["deny"] = list(permissions.get("deny") or []) + missing
        settings["permissions"] = permissions
        changes.extend(f"permissions.deny: added {rule}" for rule in missing)
    if overrides:
        settings["skillOverrides"] = dict(sorted(overrides.items()))
    else:
        settings.pop("skillOverrides", None)
    if changes and not dry_run:
        if path.exists():
            backup = path.with_name(f"settings.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
            shutil.copy2(path, backup)
            changes.append(f"backup written to {backup}")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)  # a running Claude Code session never reads a half-written file
    return changes


class SettingsUnreadable(Exception):
    """~/.claude/settings.json cannot be merged safely; the run reports it and leaves the file alone."""


def read_settings(path: Path) -> dict:
    """settings.json as a dict ({} when absent). Refuses what a merge would have to overwrite.

    Accepts a UTF-8 byte-order mark (PowerShell 5.1 writes one). Raises SettingsUnreadable for bad JSON, a root
    that is not an object, or a `permissions` / `permissions.deny` of the wrong type, so the owner's file is
    never replaced with a guess.
    """
    if not path.exists():
        return {}
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise SettingsUnreadable(f"{path} is not readable JSON ({exc.__class__.__name__})") from exc
    if not isinstance(settings, dict):
        raise SettingsUnreadable(f"{path} does not hold a JSON object")
    permissions = settings.get("permissions")
    if permissions is not None and not isinstance(permissions, dict):
        raise SettingsUnreadable(f"{path}: permissions is not an object")
    if isinstance(permissions, dict) and not isinstance(permissions.get("deny", []), list):
        raise SettingsUnreadable(f"{path}: permissions.deny is not a list")
    if isinstance(permissions, dict) and not isinstance(permissions.get("allow", []), list):
        raise SettingsUnreadable(f"{path}: permissions.allow is not a list")
    return settings


def parse_deny_rules(block: object) -> list[str]:
    """The manifest's claude_permissions.deny list: native rules every session loads (rt-b4c4b86b4728).

    They live in ~/.claude/settings.json because worker tabs start in workstreams/<slug> and never load the
    repo .claude/settings.json. Checked once in load_manifest, before anything is installed or pruned.
    """
    if block is None:
        return []
    rules = block.get("deny") if isinstance(block, dict) else None
    if not isinstance(block, dict) or not isinstance(rules or [], list) or \
            not all(isinstance(r, str) and r.strip() for r in rules or []):
        raise SystemExit("claude_permissions must be a map whose deny is a list of rule strings, "
                         "such as Read(~/.switchboard/secrets/**)")
    return list(dict.fromkeys(r.strip() for r in rules or []))


def parse_allow_rules(block: object) -> list[str]:
    """The manifest's claude_permissions.allow list: routine CoS commands that must never prompt (rt-7ba64c748b09).

    One prompt once held the CoS tab overnight while every callback waited.
    These rules let CoS run its own orchestration commands in any permission mode. A deny rule and the
    guardrail hooks still win: an allow rule never overrides a deny, and a hook's ask or deny still applies.
    Rules may not allow everything (`Bash`, `Bash(*)`, `Edit`, ...): each names one script or path.
    """
    if block is None:
        return []
    rules = block.get("allow") if isinstance(block, dict) else None
    if not isinstance(block, dict) or not isinstance(rules or [], list) or \
            not all(isinstance(r, str) and r.strip() for r in rules or []):
        raise SystemExit("claude_permissions.allow must be a list of rule strings, "
                         "such as Bash(bash system/scripts/router-dispatch.sh:*)")
    clean = list(dict.fromkeys(r.strip() for r in rules or []))
    broad = [r for r in clean if BROAD_ALLOW_RE.match(r)]
    if broad:
        raise SystemExit(f"claude_permissions.allow may not allow a whole tool: {', '.join(broad)}")
    return clean


BROAD_ALLOW_RE = re.compile(r"^\w+(?:\(\s*(?:\*|\*\*|:\*|\*\*/\*|//\*\*)?\s*\))?$")


def wanted_allow_rules(data: dict) -> list[str]:
    """The checked allow rules load_manifest stored (parsed here for a hand-built data dict)."""
    if "allow_rules" not in data:
        data["allow_rules"] = parse_allow_rules(data.get("claude_permissions"))
    return data["allow_rules"]


def merge_allow_rules(data: dict, settings: dict) -> list[str]:
    """Add each manifest allow rule settings.json lacks, in manifest order. Never removes one."""
    permissions = dict(settings.get("permissions") or {})
    have = {r for r in permissions.get("allow") or [] if isinstance(r, str)}
    missing = [r for r in wanted_allow_rules(data) if r not in have]
    if not missing:
        return []
    permissions["allow"] = list(permissions.get("allow") or []) + missing
    settings["permissions"] = permissions
    return [f"permissions.allow: added {rule}" for rule in missing]


def wanted_deny_rules(data: dict) -> list[str]:
    """The checked deny rules load_manifest stored (parsed here for a hand-built data dict)."""
    if "deny_rules" not in data:
        data["deny_rules"] = parse_deny_rules(data.get("claude_permissions"))
    return data["deny_rules"]


HOME_RULE_RE = re.compile(r"^(\w+)\(~/(.+)\)$")


def windows_short_path(path: Path) -> str | None:
    """The 8.3 short form of an existing path on Windows (C:\\Users\\x\\switchboard~1), else None."""
    if os.name != "nt":
        return None
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf))
    return buf.value if 0 < size < len(buf) else None


def short_name_aliases(rule: str, home: Path, shorten=windows_short_path) -> list[str]:
    """The same rule spelled with Windows short names, when a folder in its path has one.

    A Read deny on ~/.switchboard/secrets/** does not match C:\\Users\\x\\switchboard~1\\secrets\\file: Claude Code compares
    spellings, and a short-name path read straight through it (tested in rt-b4c4b86b4728). Rule matching
    ignores case, so one alias per short spelling is enough.
    """
    match = HOME_RULE_RE.match(rule)
    if not match:
        return []
    tool, rest = match.groups()
    parts = rest.split("/")
    literal: list[str] = []
    for part in parts:
        if not part or any(ch in part for ch in "*?["):
            break
        literal.append(part)
    while literal and not home.joinpath(*literal).exists():
        literal.pop()
    if not literal:
        return []
    short, short_home = shorten(home.joinpath(*literal)), shorten(home)
    if not short or not short_home:
        return []
    short_parts = re.split(r"[\\/]+", short.rstrip("\\/"))
    home_parts = re.split(r"[\\/]+", short_home.rstrip("\\/"))
    rel = short_parts[len(home_parts):]
    if len(rel) != len(literal) or [r.lower() for r in rel] == [p.lower() for p in literal]:
        return []
    return [f"{tool}(~/{'/'.join(rel + parts[len(literal):])})"]


def settings_deny_rules(data: dict, home: Path) -> list[str]:
    """Manifest deny rules plus their short-name spellings on this machine, without repeats."""
    rules = list(wanted_deny_rules(data))
    for rule in list(rules):
        rules.extend(short_name_aliases(rule, home))
    return list(dict.fromkeys(rules))


def missing_deny_rules(data: dict, settings: dict, home: Path | None = None) -> list[str]:
    """Deny rules (with short-name aliases for `home`) that settings.json does not hold yet, in manifest order."""
    deny = (settings.get("permissions") or {}).get("deny") or []
    have = {rule for rule in deny if isinstance(rule, str)}
    wanted = settings_deny_rules(data, home) if home is not None else wanted_deny_rules(data)
    return [rule for rule in wanted if rule not in have]


def settings_missing_deny(data: dict, home: Path) -> bool:
    """True when ~/.claude/settings.json lacks a manifest deny rule, or cannot be merged (so the sync runs and says so)."""
    if not wanted_deny_rules(data) and not wanted_allow_rules(data):
        return False
    try:
        settings = read_settings(home / ".claude" / "settings.json")
    except SettingsUnreadable:
        return True
    allow = {r for r in (settings.get("permissions") or {}).get("allow") or [] if isinstance(r, str)}
    return bool(missing_deny_rules(data, settings, home)) or any(r not in allow for r in wanted_allow_rules(data))


HOOK_EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit", "SessionStart", "Stop", "Notification")


def parse_hooks(block: object) -> list[dict]:
    """The manifest's claude_hooks list: hooks every Claude Code session loads (rt-e53e98e5b7be).

    Worker tabs start in workstreams/<slug>, so Claude Code never reads the repo's .claude/settings.json there, and the
    guardrail hook never ran in a worker on either shell tool (found by a guardrail probe). Each entry
    names a repo script; the sync writes `python3 "<main checkout>/<script>" <args>` into ~/.claude/settings.json, so
    every session runs main's copy, which a worker's own branch cannot weaken.
    """
    if block is None:
        return []
    if not isinstance(block, list):
        raise SystemExit("claude_hooks must be a list of {event, matcher, script, args, timeout} entries")
    specs: list[dict] = []
    for entry in block:
        ok = isinstance(entry, dict) and entry.get("event") in HOOK_EVENTS and isinstance(entry.get("script"), str) \
            and entry["script"].strip() and not re.match(r"^(?:[\\/~]|[A-Za-z]:)", entry["script"].strip()) \
            and ".." not in re.split(r"[\\/]", entry["script"]) \
            and isinstance(entry.get("matcher", ""), str) and isinstance(entry.get("args", []), list) \
            and all(isinstance(a, str) and re.fullmatch(r"--?[\w-]+", a) for a in entry.get("args", [])) \
            and isinstance(entry.get("timeout", 10), int) and 0 < entry.get("timeout", 10) <= 600
        if not ok:
            raise SystemExit(f"claude_hooks entry {entry!r}: needs an event ({', '.join(HOOK_EVENTS)}), a repo-relative "
                             f"script, an optional matcher, flag-only args and a timeout of 1 to 600 s")
        specs.append({"event": entry["event"], "matcher": entry.get("matcher", ""), "script": entry["script"].strip(),
                      "args": list(entry.get("args", [])), "timeout": int(entry.get("timeout", 10))})
    return specs


def hook_specs(data: dict) -> list[dict]:
    if "hook_specs" not in data:
        data["hook_specs"] = parse_hooks(data.get("claude_hooks"))
    return data["hook_specs"]


def main_checkout(start: Path | None = None) -> Path:
    """The main checkout, never a task worktree: the folder holding git's common dir. A hook in ~/.claude/settings.json
    serves every session, so it must run main's copy. A worktree path would vanish at reap (and Python's exit 2 for a
    missing file would then refuse every shell call), and a worker could edit its own copy (code review,
    rt-e53e98e5b7be)."""
    start = start or ROOT
    probe = subprocess.run(["git", "-C", str(start), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
    common = Path(probe.stdout.strip()) if probe.returncode == 0 and probe.stdout.strip() else None
    if common and common.name == ".git" and common.parent.is_dir():
        return common.parent
    return start


def hook_command(spec: dict, root: Path | None = None) -> str:
    script = ((root or main_checkout()) / spec["script"]).as_posix()
    return " ".join([f'python3 "{script}"', *spec["args"]])


def _runs_script(command: object, script: str) -> bool:
    """A hook command that runs this manifest script from any checkout (main, a moved repo, an old worktree)."""
    return isinstance(command, str) and ("/" + script.replace("\\", "/")) in command.replace("\\", "/")


def merge_hooks(settings: dict, data: dict, root: Path | None = None) -> list[str]:
    """Keep one group per manifest hook in settings["hooks"][event]; other hooks are never touched. A stale switchboard
    command for the same script (another path, matcher or flag) is replaced, and a group it leaves empty goes."""
    specs = hook_specs(data)
    if not specs:
        return []
    hooks = settings.get("hooks")
    if hooks is not None and not isinstance(hooks, dict):
        raise SettingsUnreadable("hooks is not an object")
    hooks = dict(hooks or {})
    changes: list[str] = []
    for spec in specs:
        wanted = {"matcher": spec["matcher"], "hooks": [{"type": "command", "command": hook_command(spec, root),
                                                         "timeout": spec["timeout"]}]}
        groups = hooks.get(spec["event"]) or []
        if not isinstance(groups, list):
            raise SettingsUnreadable(f"hooks.{spec['event']} is not a list")
        mine = [g for g in groups if isinstance(g, dict) and
                any(isinstance(h, dict) and _runs_script(h.get("command"), spec["script"]) for h in g.get("hooks") or [])]
        if mine == [wanted]:
            continue
        kept: list = []
        for g in groups:
            if g in mine:
                rest = [h for h in g.get("hooks") or [] if not (isinstance(h, dict) and _runs_script(h.get("command"), spec["script"]))]
                if rest:
                    kept.append({**g, "hooks": rest})
                continue
            kept.append(g)
        hooks[spec["event"]] = [*kept, wanted]
        changes.append(f"hooks.{spec['event']}: {'replaced' if mine else 'added'} {spec['script']} "
                       f"(matcher {spec['matcher'] or '*'})")
    if changes:
        settings["hooks"] = hooks
    return changes


def hook_problems(data: dict, home: Path) -> list[str]:
    """Why a session started now would miss a manifest hook: not in settings.json, another matcher or flags, or its
    script missing on disk. Empty when every hook is wired. The path is not compared, so a worktree's check passes
    against main's install."""
    specs = hook_specs(data)
    if not specs:
        return []
    try:
        settings = read_settings(home / ".claude" / "settings.json")
    except SettingsUnreadable as exc:
        return [f"settings.json unreadable ({exc})"]
    problems: list[str] = []
    for spec in specs:
        groups = (settings.get("hooks") or {}).get(spec["event"]) if isinstance(settings.get("hooks"), dict) else None
        found = [(g.get("matcher", ""), h.get("command", "")) for g in groups or [] if isinstance(g, dict)
                 for h in g.get("hooks") or [] if isinstance(h, dict) and _runs_script(h.get("command"), spec["script"])]
        if not found:
            problems.append(f"{spec['event']} hook {spec['script']} is not in ~/.claude/settings.json")
            continue
        matcher, command = found[-1]
        if matcher != spec["matcher"] or not all(a in command.split() for a in spec["args"]):
            problems.append(f"{spec['event']} hook {spec['script']} has matcher {matcher!r}, not {spec['matcher']!r}, "
                            f"or lacks {' '.join(spec['args'])}")
        script = re.search(r'"([^"]+)"', command)
        if script and not Path(script.group(1)).exists():
            problems.append(f"{spec['event']} hook runs {script.group(1)}, which does not exist")
    return problems


def settings_missing_hooks(data: dict, home: Path) -> bool:
    """True when settings.json lacks a manifest hook or holds a stale one for this checkout, so the sync runs."""
    if not hook_specs(data):
        return False
    try:
        settings = read_settings(home / ".claude" / "settings.json")
        return bool(merge_hooks(json.loads(json.dumps(settings)), data))
    except SettingsUnreadable:
        return True


def resolve(raw: str, home: Path) -> Path:
    if raw.startswith("~"):
        return home / raw[1:].lstrip("/")
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


def source_dir(entry: dict, data: dict, home: Path) -> Path:
    try:
        root = data["sources"][entry["source"]]
    except KeyError:
        raise SystemExit(f"{entry['name']}: unknown source '{entry.get('source')}'")
    return resolve(root, home) / entry["name"]


def tree_hash(path: Path) -> str:
    digest = hashlib.sha256()
    for file in sorted(p for p in path.rglob("*") if p.is_file()):
        rel = file.relative_to(path)
        if rel.name in SKIP_IN_HASH or "__pycache__" in rel.parts or ".git" in rel.parts or rel.suffix == ".pyc":
            continue
        digest.update(str(rel).encode())
        digest.update(b"\0")
        digest.update(file.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def read_marker(dest: Path) -> dict | None:
    marker = dest / MARKER
    if not marker.exists():
        return None
    try:
        return json.loads(marker.read_text())
    except json.JSONDecodeError:
        return {}


def held_by_dormant(name: str, marker: dict, data: dict) -> bool:
    """True when this managed copy belongs to a dormant pattern, so it is not a delete.

    A marker that does not say where it came from counts as held: keeping a copy is
    the mistake that can be undone.
    """
    return any(marker.get("source_kind") in (None, d["source"]) and fnmatch.fnmatchcase(name, d["pattern"])
               for d in data.get("dormant_patterns", []))


def write_marker(dest: Path, src: Path, entry: dict, src_hash: str) -> None:
    (dest / MARKER).write_text(json.dumps({
        "source": str(src),
        "source_kind": entry["source"],
        "hash": src_hash,
        "repo": entry.get("repo"),
        "ref": entry.get("ref"),
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }, indent=2) + "\n")


def backup_copy(dest: Path, backup_root: Path) -> Path:
    """Copy an installed folder aside before it is replaced or removed. Links are copied as links."""
    backup_root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = backup_root / f"{dest.name}-{stamp}"
    n = 1
    while target.exists():
        target = backup_root / f"{dest.name}-{stamp}-{n}"
        n += 1
    shutil.copytree(dest, target, symlinks=True)
    return target


def _content_files(path: Path) -> dict[str, Path]:
    """Relative path -> file, with the same skips as tree_hash (marker, caches, .git)."""
    out: dict[str, Path] = {}
    if not path.is_dir():
        return out
    for file in path.rglob("*"):
        rel = file.relative_to(path)
        if not file.is_file() or rel.name in SKIP_IN_HASH or "__pycache__" in rel.parts or ".git" in rel.parts or rel.suffix == ".pyc":
            continue
        out[rel.as_posix()] = file
    return out


def saved_vs_source(saved: Path, src: Path) -> list[str]:
    """The files where a saved edited copy differs from the source restored over it, sorted.

    Empty means the edits are already in the source and nothing was lost. A file only on one
    side is named with that side.
    """
    a, b = _content_files(saved), _content_files(src)
    out = []
    for rel in sorted(set(a) | set(b)):
        if rel not in b:
            out.append(f"{rel} (only in the saved copy)")
        elif rel not in a:
            out.append(f"{rel} (only in the source)")
        elif a[rel].read_bytes() != b[rel].read_bytes():
            out.append(rel)
    return out


EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}
DEST_VERBS = {"cp", "mv", "rsync", "install", "copy-item", "move-item", "copy", "move"}
ANY_PATH_VERBS = {"rm", "rmdir", "unlink", "touch", "mkdir", "truncate", "remove-item", "del", "set-content", "add-content",
                  "out-file", "new-item", "clear-content", "rename-item"}
SCRIPT_WRITE = re.compile(r"write_text|write_bytes|writeFileSync|appendFileSync|shutil\.(?:copy|move|rmtree)|os\.(?:remove|unlink|replace)"
                          r"|\bopen\s*\([^)]*,\s*['\"][^'\"]*[wa]", re.IGNORECASE)


def shell_writes_into(command: str, needles: tuple[str, ...]) -> bool:
    """True when a shell command writes a path that holds one of the needles (lowercase, forward slashes).

    Reads the write target of each command (redirects, tee, cp/mv destinations, rm, touch,
    sed -i, Set-Content, ...) and script lines that both write and name the path, so a
    command that only reads, runs or diffs the installed copy does not count.
    """
    # A needle ends at a path boundary, so .claude/skills/foo never matches .claude/skills/foobar.
    patterns = [re.compile(re.escape(n) + r"(?=$|[/\s\"'`);])") for n in needles if n]
    hit = lambda text: any(p.search(text.replace("\\", "/").lower()) for p in patterns)  # noqa: E731
    if not hit(command):
        return False
    if any(SCRIPT_WRITE.search(line) and hit(line) for line in command.splitlines()):
        return True
    for segment in re.split(r"\n|;|&&|\|\||\|", command):
        if not hit(segment):
            continue
        for target in re.findall(r"\d?>{1,2}\s*([\"'][^\"']+[\"']|[^\s;|&]+)", segment):
            if not target.startswith("&") and hit(target):
                return True
        words = [w.strip("\"'") for w in re.findall(r"\"[^\"]*\"|'[^']*'|\S+", segment)]
        while words and (re.match(r"^[A-Za-z_]\w*=", words[0]) or words[0] in ("sudo", "env", "&", "command")):
            words.pop(0)
        if not words:
            continue
        verb = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
        args = [w for w in words[1:] if not w.startswith("-")]
        if verb in ("tee", "tee-object") and any(hit(w) for w in args):
            return True
        if verb in DEST_VERBS:
            flags = [w.lower() for w in words[1:]]
            if "-destination" in flags:
                i = flags.index("-destination")
                if i + 2 <= len(words) - 1 and hit(words[i + 2]):
                    return True
            elif args and hit(args[-1]):
                return True
        if verb in ANY_PATH_VERBS:
            return True
        if verb in ("sed", "perl") and any(re.match(r"^-[a-zA-Z]*i", w) or w.startswith("--in-place") for w in words[1:]):
            return True
    return False
ATTRIBUTION_SLACK = 600  # seconds around the edit window a task may have started or finished
TRANSCRIPT_MAX_BYTES = 80 * 1024 * 1024


def _norm(path: str, home: Path) -> str:
    """A path from a tool call as one lowercase forward-slash form, for prefix checks."""
    p = path.strip().strip("\"'")
    for token in ("$env:USERPROFILE", "${env:USERPROFILE}", "%USERPROFILE%", "$HOME", "${HOME}", "~"):
        if p.startswith(token):
            p = str(home) + p[len(token):]
            break
    p = p.replace("\\", "/")
    m = re.match(r"^/([a-zA-Z])(/.*)$", p)
    if m:
        p = f"{m.group(1)}:{m.group(2)}"
    return re.sub(r"/+", "/", p).lower()


def edit_window(saved: Path, files: list[str]) -> tuple[float, float] | None:
    """First and last modification time of the differing files in the saved copy (copytree keeps mtimes)."""
    times = []
    for item in files:
        rel = item.split(" (only in", 1)[0]
        if item.endswith("(only in the source)"):
            continue
        with contextlib.suppress(OSError):
            times.append((saved / rel).stat().st_mtime)
    return (min(times), max(times)) if times else None


def _iso_epoch(text) -> float | None:
    if not text:
        return None
    try:
        from datetime import datetime, timezone
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def _ledger_rows(ledger: Path) -> list[dict]:
    try:
        rows = json.loads(ledger.read_text(encoding="utf-8")).get("tasks") or []
    except (OSError, ValueError, AttributeError):
        return []
    return [r for r in rows if isinstance(r, dict) and r.get("id")]


def _session_edits_copy(transcript: Path, dest_norm: str, name: str, home: Path) -> bool:
    """True when this Claude session log has a write tool call into the installed copy."""
    try:
        if transcript.stat().st_size > TRANSCRIPT_MAX_BYTES:
            return False
        with transcript.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if '"tool_use"' not in line or name not in line:
                    continue
                try:
                    content = (json.loads(line).get("message") or {}).get("content") or []
                except ValueError:
                    continue
                for item in content if isinstance(content, list) else []:
                    if not isinstance(item, dict) or item.get("type") != "tool_use":
                        continue
                    tool, data = item.get("name"), item.get("input") or {}
                    if tool in EDIT_TOOLS:
                        target = _norm(str(data.get("file_path") or data.get("notebook_path") or ""), home)
                        if target == dest_norm or target.startswith(dest_norm + "/"):
                            return True
                    elif tool in SHELL_TOOLS:
                        if shell_writes_into(str(data.get("command") or ""), (dest_norm, f".claude/skills/{name.lower()}")):
                            return True
    except OSError:
        return False
    return False


def edit_authors(name: str, dest: Path, window: tuple[float, float] | None, home: Path,
                 ledger: Path | None = None) -> dict:
    """Which task edited the installed copy: {"made_by": [rows], "active": [rows]}.

    Candidates are ledger tasks running in the edit window (with ATTRIBUTION_SLACK either side).
    A candidate whose Claude session log (~/.claude/projects/*<task id>*/*.jsonl) holds an Edit,
    Write or shell write into the copy made the edits. The rest are only "active then".
    """
    result: dict = {"made_by": [], "active": []}
    if not window:
        return result
    first, last = window
    ledger = ledger or Path(os.environ.get("RUNNING_TASKS_FILE") or ROOT / "system" / "state" / "running-tasks.json")
    projects = home / ".claude" / "projects"
    dest_norm = _norm(str(dest), home)
    for row in _ledger_rows(ledger):
        if str(row["id"]).startswith("skill-sync-"):
            continue  # the sync's own report rows, never an editor
        begun = min(filter(None, (_iso_epoch(row.get(k)) for k in ("attempt_began_at", "launched_at", "started_at", "created_at"))),
                    default=None)
        if begun is None or begun > last + ATTRIBUTION_SLACK:
            continue
        ended = _iso_epoch(row.get("finished_at"))
        if ended is not None and ended < first - ATTRIBUTION_SLACK:
            continue
        brief = {"id": row["id"], "workstream": row.get("workstream") or ""}
        logs = sorted(projects.glob(f"*{row['id']}*/*.jsonl")) if projects.is_dir() else []
        if any(_session_edits_copy(log, dest_norm, name, home) for log in logs):
            result["made_by"].append(brief)
        else:
            result["active"].append(brief)
    return result


def _when(epoch: float) -> str:
    try:
        spec_ = importlib.util.spec_from_file_location("owner_time", Path(__file__).resolve().parent / "owner_time.py")
        mod = importlib.util.module_from_spec(spec_)
        spec_.loader.exec_module(mod)
        from datetime import datetime, timezone
        return mod.label(datetime.fromtimestamp(epoch, tz=timezone.utc), weekday=False)
    except Exception:  # noqa: BLE001 - a label must never stop a sync
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))


def _task_names(rows: list[dict]) -> str:
    return ", ".join(f"{r['workstream'] or 'a task'} ({r['id']})" for r in rows)


def backup_report(name: str, dest: Path, src: Path, saved: Path, home: Path, ledger: Path | None = None) -> tuple[str, dict]:
    """The CoS line for an edited copy that was saved and replaced, and the facts behind it.

    Says whether the saved edits differ from the restored source (and in which files), and which
    task made them, so CoS can route the edits back without a manual diff.
    """
    files = saved_vs_source(saved, src)
    head = f"The installed copy of {name} had edits; saved them to {saved} and restored the source version"
    if not files:
        return (f"{head}. The saved edits match the restored source, so nothing was lost",
                {"differs": False, "files": [], "made_by": [], "active": []})
    shown = ", ".join(files[:6]) + (f" and {len(files) - 6} more" if len(files) > 6 else "")
    window = edit_window(saved, files)
    authors = edit_authors(name, dest, window, home, ledger)
    text = (f"{head}. The saved copy differs from the restored source in {len(files)} file(s): {shown}, so those edits "
            f"are no longer active")
    if authors["made_by"]:
        owner = authors["made_by"][0]
        text += f". Made by {_task_names(authors['made_by'])}, per its session log"
    elif authors["active"]:
        owner = authors["active"][0] if len(authors["active"]) == 1 else None
        text += (f". No session log names the copy; tasks running when they were made "
                 f"({_when(window[1])}): {_task_names(authors['active'][:4])}")
    else:
        owner = None
        when = f" (last edit {_when(window[1])})" if window else ""
        text += f". No task was running when they were made{when}, so an owner tab or CoS made them"
    route = f" to the {owner['workstream']} workstream" if owner and owner.get("workstream") else ""
    text += (f". Follow-up: CoS dispatches the port of these edits into the source ({src}){route}: diff {saved} "
             f"against it, apply the intended changes, and reinstall with install-claude-skills.py --only {name}")
    return text, {"differs": True, "files": files, "made_by": authors["made_by"], "active": authors["active"]}


def edited(dest: Path, marker: dict | None) -> bool:
    """True when the installed copy differs from what this script last wrote there."""
    return dest.is_dir() and not is_link(dest) and (marker is None or tree_hash(dest) != marker.get("hash"))


def staging_root(dest_root: Path) -> Path:
    return dest_root.parent / ".skills-staging"


def clear_stale_staging(dest_root: Path) -> None:
    """Leftovers from a run that died between its two renames. Younger ones may belong to a live run."""
    root = staging_root(dest_root)
    if not root.is_dir():
        return
    cutoff = time.time() - STAGING_MAX_AGE
    for child in root.iterdir():
        try:
            if child.lstat().st_mtime >= cutoff:
                continue
            if is_link(child):
                unlink_link(child)
            else:
                shutil.rmtree(child, ignore_errors=True)
        except OSError:
            pass


def swap_in(src: Path, dest: Path, entry: dict, src_hash: str) -> None:
    """Build the copy in staging, then rename the old copy out and the new one in.

    A locked file makes a rename fail before anything is deleted; the old copy is put
    back if the second rename fails. The old copy is deleted only after the new one is
    in place, and a delete that a locked file stops is left for the next run.
    """
    root = staging_root(dest.parent)
    root.mkdir(parents=True, exist_ok=True)
    token = f"{dest.name}.{os.getpid()}.{time.time_ns()}"
    new, old = root / f"{token}.new", root / f"{token}.old"
    try:
        shutil.copytree(src, new, ignore=IGNORE)
        # The marker records what was copied, so a source that changes mid-copy reads as a
        # source change next run, never as a hand edit of the installed copy.
        write_marker(new, src, entry, tree_hash(new))
    except OSError:
        shutil.rmtree(new, ignore_errors=True)
        raise
    moved = False
    try:
        if is_link(dest):
            unlink_link(dest)  # skills are copied, never linked
        elif dest.exists():
            _os_replace(dest, old)
            moved = True
        _os_replace(new, dest)
    except OSError:
        if moved and not dest.exists():
            _os_replace(old, dest)
        shutil.rmtree(new, ignore_errors=True)
        raise
    if moved:
        shutil.rmtree(old, ignore_errors=True)


def install_one(entry: dict, data: dict, home: Path, dry_run: bool, force: bool, skip_missing: bool = False,
                backup_root: Path | None = None) -> str:
    name = entry["name"]
    src = source_dir(entry, data, home)
    dest = resolve(data["destination"], home) / name
    if not (src / "SKILL.md").exists():
        if absent_ok(entry, skip_missing):
            return f"· {name}: dormant (no source at {src})"
        return f"✗ {name}: source has no SKILL.md at {src}"
    marker = read_marker(dest)
    src_hash = tree_hash(src)
    if marker is None and dest.is_dir() and not is_link(dest) and tree_hash(dest) == src_hash:
        if dry_run:
            return f"→ {name}: would adopt {dest}, same content as {src}"
        write_marker(dest, src, entry, src_hash)
        return f"✓ {name}: adopted, same content as {src}, no file changed"
    if (dest.exists() or is_link(dest)) and marker is None and not force:
        kind = "is a link" if is_link(dest) else "exists"
        return f"✗ {name}: {dest} {kind} and was not installed by this script (use --force)"
    if marker and not is_link(dest) and marker.get("hash") == src_hash and tree_hash(dest) == src_hash:
        return f"= {name}: up to date"
    hand_edited = edited(dest, marker)
    if dry_run:
        extra = ", saving the edited copy first" if hand_edited else ""
        return f"→ {name}: would copy {src} -> {dest}{extra}"
    saved = None
    if hand_edited:
        try:
            saved = backup_copy(dest, backup_root or ROOT / "local" / "skill-edits")
        except OSError as error:
            return f"✗ {name}: could not save the edited copy ({error}); left it in place"
    try:
        swap_in(src, dest, entry, src_hash)
    except OSError as error:
        return f"✗ {name}: could not replace {dest} ({error}); the installed copy is unchanged"
    if saved:
        try:
            text, facts = backup_report(name, dest, src, saved, home)
        except Exception as error:  # noqa: BLE001 - the report must never undo a finished install
            text, facts = (f"The installed copy of {name} had edits; saved them to {saved} and restored the source version "
                           f"(comparison failed: {error})"), {}
        notice("edit-backup", name, text, backup=str(saved), source=str(src), **facts)
        return f"✓ {name}: installed from {src} (edited copy saved to {saved})"
    return f"✓ {name}: installed from {src}"


def unmanaged_folders(data: dict, home: Path) -> list[str]:
    """Skill folders in the destination that no manifest entry and no marker explains, minus foreign ones."""
    dest_root = resolve(data["destination"], home)
    if not dest_root.is_dir():
        return []
    listed = {entry["name"] for entry in data["skills"]}
    found = []
    for child in sorted(dest_root.iterdir()):
        if child.name in FOREIGN_FOLDERS or child.name.startswith(".") or child.name in listed:
            continue
        if child.is_dir() and read_marker(child) is None and (child / "SKILL.md").exists():
            found.append(child.name)
    return found


def check(data: dict, home: Path, skip_missing: bool = False) -> int:
    dest_root = resolve(data["destination"], home)
    drift = 0
    listed = set()
    if is_linked_worktree(ROOT):
        print(f"· note: checking this worktree's sources ({ROOT}); run from the main checkout for the installed truth")
    for dormant in data.get("dormant_patterns", []):
        print(f"· pattern {dormant['pattern']}: dormant ({dormant['why']})")
    for entry in data["skills"]:
        name = entry["name"]
        listed.add(name)
        src = source_dir(entry, data, home)
        dest = dest_root / name
        if not (src / "SKILL.md").exists():
            if absent_ok(entry, skip_missing):
                print(f"· {name}: dormant (no source at {src})")
                continue
            print(f"✗ {name}: source missing {src}")
            drift += 1
            continue
        declared = frontmatter_name(src)
        if declared != name:
            print(f"✗ {name}: folder name differs from its frontmatter name {declared!r} "
                  f"(Claude reads the folder name, Amp the frontmatter)")
            drift += 1
        if not dest.exists():
            print(f"✗ {name}: not installed")
            drift += 1
            continue
        marker = read_marker(dest)
        if marker is None:
            print(f"? {name}: present but unmanaged (no {MARKER})")
            drift += 1
            continue
        src_hash, dest_hash = tree_hash(src), tree_hash(dest)
        if src_hash != marker.get("hash"):
            print(f"↑ {name}: source changed since install (the next sync copies it)")
            drift += 1
        elif dest_hash != marker.get("hash"):
            print(f"✎ {name}: copy edited by hand (edit the source; the next sync saves this copy and restores the source)")
            drift += 1
        else:
            print(f"= {name}: in sync")
    if dest_root.exists():
        for child in sorted(dest_root.iterdir()):
            marker = read_marker(child) if child.is_dir() and child.name not in listed else None
            if marker is None:
                continue
            if held_by_dormant(child.name, marker, data):
                print(f"· {child.name}: kept, its source is dormant")
                continue
            print(f"− {child.name}: managed copy not in manifest (run --prune)")
            drift += 1
    for name in unmanaged_folders(data, home):
        print(f"? {name}: unmanaged folder in {dest_root} (loads in both agents; move it to .agents/skills or local/skills)")
    for problem in hook_problems(data, home):
        print(f"✗ hooks: {problem} (the next sync writes it)")
        drift += 1
    return 1 if drift else 0


def prune(data: dict, home: Path, dry_run: bool, backup_root: Path | None = None,
          allow_mass: bool = False, source_kinds: set[str] | None = None) -> int:
    """Remove managed copies the manifest no longer lists. Returns the failure count.

    Only folders with this script's marker are candidates; a dormant source holds its
    copies; an edited copy is saved first; a link is unlinked, never walked; more than
    PRUNE_CAP removals at once is refused, because that looks like a moved repo, not a cleanup.
    """
    dest_root = resolve(data["destination"], home)
    listed = {entry["name"] for entry in data["skills"]}
    if not dest_root.exists():
        return 0
    victims = []
    for child in sorted(dest_root.iterdir()):
        if child.name in FOREIGN_FOLDERS:
            continue
        marker = read_marker(child) if child.is_dir() and child.name not in listed else None
        if marker is None:
            continue
        if source_kinds and marker.get("source_kind") not in source_kinds:
            continue
        if held_by_dormant(child.name, marker, data):
            print(f"· {child.name}: kept, its source is dormant")
            continue
        victims.append((child, marker))
    if len(victims) > PRUNE_CAP and not allow_mass:
        names = ", ".join(child.name for child, _ in victims)
        print(f"✗ prune refused: {len(victims)} copies would go at once (cap {PRUNE_CAP}): {names}. "
              f"Check the sources, then rerun with --allow-mass-prune.")
        notice("prune-refused", "*", f"prune refused: {len(victims)} skill copies would go at once ({names})")
        return 1
    failures = 0
    for child, marker in victims:
        if dry_run:
            print(f"→ {child.name}: would remove {child}")
            continue
        try:
            if is_link(child):
                unlink_link(child)
            else:
                saved = backup_copy(child, backup_root or ROOT / "local" / "skill-edits") if edited(child, marker) else None
                shutil.rmtree(child)
                if saved:
                    notice("edit-backup", child.name,
                           f"{child.name} left the manifest; its installed copy had edits, saved to {saved}", backup=str(saved))
            print(f"− {child.name}: removed")
        except OSError as error:
            failures += 1
            print(f"✗ {child.name}: could not remove ({error})")
    return failures


def guard_destination(data: dict, home: Path, kinds: set[str] | None = None) -> str | None:
    """A reason to refuse when the destination and a source root this run reads overlap, else None.

    Codex mode installs only switchboard skills into ~/.agents/skills, which is also the `agents`
    root; with kinds limited to switchboard that root is not read, so it is not an overlap.
    """
    dest = Path(os.path.realpath(resolve(data["destination"], home)))
    for kind, raw in (data.get("sources") or {}).items():
        if kinds and kind not in kinds:
            continue
        root = Path(os.path.realpath(resolve(raw, home)))
        if dest == root or root in dest.parents or dest in root.parents:
            return f"destination {dest} overlaps the {kind} source root {root}; refusing so no sync can delete a source"
    return None


def apply_edits(entry: dict, target: Path) -> list[str]:
    """Apply the manifest's `drop` and `edits` to a fresh vendored copy.

    drop:  list of paths (relative to the skill dir) to delete.
    edits: list of {files: glob, find: str, replace: str}; `find` must match in at
           least one file, so a stale edit fails loudly when upstream changes.
    Returns one human-readable line per applied edit for SOURCE.md.
    """
    applied: list[str] = []
    for rel in entry.get("drop", []) or []:
        victim = target / rel
        if victim.is_dir():
            shutil.rmtree(victim)
        elif victim.exists():
            victim.unlink()
        else:
            raise SystemExit(f"{entry['name']}: drop path {rel} does not exist upstream")
        applied.append(f"dropped `{rel}`")
    for edit in entry.get("edits", []) or []:
        files = sorted(p for p in target.glob(edit.get("files", "SKILL.md")) if p.is_file())
        hits = 0
        for file in files:
            text = file.read_text()
            if edit["find"] in text:
                hits += text.count(edit["find"])
                file.write_text(text.replace(edit["find"], edit["replace"]))
        if not hits:
            raise SystemExit(f"{entry['name']}: edit `{edit['find']}` matched nothing in {edit.get('files', 'SKILL.md')}")
        applied.append(f"replaced `{edit['find']}` with `{edit['replace']}` ({hits} place(s) in {edit.get('files', 'SKILL.md')})")
    return applied


def vendor(entry: dict, data: dict, home: Path, dry_run: bool) -> str:
    name = entry["name"]
    if entry.get("source") != "vendor":
        return f"✗ {name}: not a vendor entry"
    for key in ("repo", "ref", "path"):
        if not entry.get(key):
            return f"✗ {name}: vendor entry needs '{key}'"
    target = source_dir(entry, data, home)
    if dry_run:
        return f"→ {name}: would fetch {entry['repo']}@{entry['ref']}:{entry['path']} -> {target}"
    with tempfile.TemporaryDirectory(prefix="switchboard-vendor-") as tmp:
        clone = Path(tmp) / "repo"
        subprocess.run(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout",
                        entry["repo"], str(clone)], check=True)
        subprocess.run(["git", "-C", str(clone), "checkout", "--quiet", entry["ref"]], check=True)
        head = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        if not head.startswith(entry["ref"]):
            return f"✗ {name}: ref {entry['ref']} resolved to {head}; pin a commit sha"
        src = clone / entry["path"]
        if not (src / "SKILL.md").exists():
            return f"✗ {name}: no SKILL.md at {entry['path']} in {entry['repo']}@{head[:12]}"
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(src, target, ignore=IGNORE)
        applied = apply_edits(entry, target)
        license_text = ""
        for candidate in ("LICENSE", "LICENSE.md", "LICENSE.txt"):
            if (clone / candidate).exists():
                shutil.copy2(clone / candidate, target / "LICENSE.upstream")
                license_text = f"License file copied to `LICENSE.upstream` ({entry.get('license', 'see file')})."
                break
        (target / "SOURCE.md").write_text(
            f"# Source\n\n"
            f"- Repository: {entry['repo']}\n"
            f"- Commit: `{head}`\n"
            f"- Path: `{entry['path']}`\n"
            f"- Fetched: {time.strftime('%Y-%m-%d')}\n"
            f"- Safety review: {entry.get('reviewed', 'not recorded')}\n"
            f"- {license_text or 'License: ' + str(entry.get('license', 'not recorded'))}\n"
            + ("".join(f"- Local edit: {line}\n" for line in applied) if applied else "")
            + "\n"
            f"Refresh with `python3 system/scripts/install-claude-skills.py vendor {name}` after "
            f"updating `ref` in `system/config/claude-skills-manifest.yaml`.\n"
        )
    return f"✓ {name}: vendored {entry['repo']}@{head[:12]} -> {target}"


def settings_fingerprint(data: dict, skip: set[str]) -> str:
    """What the settings sync would write: listing states and claude_settings, nothing else."""
    wanted = sorted((e["name"], e.get("listing", "on")) for e in data["skills"] if e["name"] not in skip)
    blob = json.dumps({"listing": wanted, "claude_settings": data.get("claude_settings") or {},
                       "deny": wanted_deny_rules(data), "hooks": hook_specs(data),
                       "allow": wanted_allow_rules(data)}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def main(argv: list[str]) -> int:
    with contextlib.suppress(AttributeError, ValueError):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Task Scheduler gives a cp1252 pipe
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--home", type=Path, default=Path.home(), help="alternate home for tests")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--prune", action="store_true")
    parser.add_argument("--allow-mass-prune", action="store_true",
                        help=f"let --prune remove more than {PRUNE_CAP} copies in one run")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help="replace an unmanaged directory at the destination (saved first)")
    parser.add_argument("--only", action="append", default=[], metavar="NAME", help="limit to these skills")
    parser.add_argument("--skip-missing", action="store_true",
                        help="treat skills and patterns with no source on this machine as dormant, not failures")
    parser.add_argument("--destination", help="install somewhere other than the manifest destination (Codex's ~/.agents/skills)")
    parser.add_argument("--source-kind", action="append", default=[], metavar="KIND",
                        help="limit install and prune to entries from these sources (switchboard, local, vendor, agents)")
    parser.add_argument("--backup-dir", type=Path, default=None,
                        help="where edited copies are saved before replacement (default local/skill-edits)")
    parser.add_argument("--notices-json", type=Path, default=None, help="write events worth a CoS line here as JSON")
    parser.add_argument("--settings-state", type=Path, default=None,
                        help="skip the settings.json sync while the wanted listing matches the hash stored here")
    parser.add_argument("--no-settings", action="store_true", help="leave ~/.claude/settings.json alone")
    parser.add_argument("--allow-worktree", action="store_true",
                        help="with --only: install those skills from a task worktree (testing one skill)")
    sub = parser.add_subparsers(dest="command")
    vend = sub.add_parser("vendor", help="refresh pinned third-party copies")
    vend.add_argument("names", nargs="*")
    vend.add_argument("--all", action="store_true")
    args = parser.parse_args(argv)

    home = args.home
    data = load_manifest(args.manifest, home, skip_missing=args.skip_missing)
    if args.destination:
        data["destination"] = args.destination
    entries = data["skills"]
    if args.only:
        entries = [e for e in entries if e["name"] in args.only]
    kinds = set(args.source_kind)
    if kinds:
        entries = [e for e in entries if e.get("source") in kinds]

    if args.command == "vendor":
        wanted = [e for e in entries if e.get("source") == "vendor"]
        if not args.all:
            wanted = [e for e in wanted if e["name"] in args.names]
            missing = set(args.names) - {e["name"] for e in wanted}
            if missing:
                print(f"✗ not vendor entries in manifest: {', '.join(sorted(missing))}")
                return 1
        failures = 0
        for entry in wanted:
            line = vendor(entry, data, home, args.dry_run)
            print(line)
            failures += line.startswith("✗")
        return 1 if failures else 0

    if args.check:
        return check(data, home, args.skip_missing)

    real_dest = Path(os.path.realpath(resolve(data["destination"], home)))
    real_roots = [Path(os.path.realpath(Path.home() / sub)) for sub in (".claude", ".agents")]
    real_home = (os.path.realpath(home) == os.path.realpath(Path.home())
                 or any(real_dest == r or r in real_dest.parents for r in real_roots))
    if not args.dry_run and real_home and is_linked_worktree(ROOT) and not (args.allow_worktree and args.only):
        print(f"✗ refusing to install from a task worktree ({ROOT}): its skills are this branch's, and installing them "
              f"would replace main's and could prune newer ones. Run `python3 system/scripts/sync-skills.py`, which always "
              f"uses the main checkout, or pass --only NAME --allow-worktree to test one skill.")
        return 2
    overlap = guard_destination(data, home, kinds or None)
    if overlap:
        print(f"✗ {overlap}")
        return 2

    failures = 0
    dormant: set[str] = set()
    dest_root = resolve(data["destination"], home)
    dest_root.mkdir(parents=True, exist_ok=True)
    if not args.dry_run:
        clear_stale_staging(dest_root)
    for dormant_pattern in data.get("dormant_patterns", []):
        print(f"· pattern {dormant_pattern['pattern']}: dormant ({dormant_pattern['why']})")
    for entry in entries:
        line = install_one(entry, data, home, args.dry_run, args.force, args.skip_missing, backup_root=args.backup_dir)
        print(line)
        failures += line.startswith("✗")
        if line.startswith("✗"):
            notice("install-failed", entry["name"], line[2:])
        if line.startswith("·"):
            dormant.add(entry["name"])
    if args.prune and not args.only:
        failures += prune(data, home, args.dry_run, backup_root=args.backup_dir, allow_mass=args.allow_mass_prune,
                          source_kinds=kinds or None)
    default_dest = os.path.realpath(resolve("~/.claude/skills", home)) == os.path.realpath(dest_root)
    if not args.dry_run and default_dest:
        for name in unmanaged_folders(data, home):
            notice("unmanaged", name, f"{name} is an unmanaged skill folder in {dest_root}; it loads in both agents",
                   path=str(dest_root / name))
    if not args.only and not kinds and not args.no_settings and default_dest:
        fingerprint = settings_fingerprint(data, dormant)
        stored = ""
        if args.settings_state:
            with contextlib.suppress(OSError):
                stored = args.settings_state.read_text(encoding="utf-8").strip()
        # A missing deny rule is a guard that is off, so it is put back even when the listing has not moved.
        if stored == fingerprint and not settings_missing_deny(data, home) and not settings_missing_hooks(data, home):
            print("· settings: listing unchanged since the last sync; settings.json left alone")
        else:
            try:
                changes = sync_claude_settings(data, home, args.dry_run, skip=dormant)
            except SettingsUnreadable as exc:
                print(f"✗ settings: {exc}; left as it is, so its deny rules and listing are not applied")
                notice("settings-unreadable", "settings.json",
                       f"~/.claude/settings.json could not be merged ({exc}), so the secrets deny rules may be missing; "
                       f"fix the file and the next sync applies them")
                failures += 1
                changes = None
            prefix = "→ would set " if args.dry_run else "⚙ settings "
            shown = changes or []
            shown = shown if len(shown) <= 12 else shown[:6] + [f"... {len(shown) - 12} more skillOverrides"] + shown[-6:]
            for line in shown:
                print(prefix + line)
            if args.settings_state and not args.dry_run and changes is not None:
                args.settings_state.parent.mkdir(parents=True, exist_ok=True)
                args.settings_state.write_text(fingerprint + "\n", encoding="utf-8")
    if args.notices_json:
        args.notices_json.parent.mkdir(parents=True, exist_ok=True)
        args.notices_json.write_text(json.dumps(NOTICES, indent=2) + "\n", encoding="utf-8")
    summary = f"{len(entries)} manifest skill(s) processed, {failures} failure(s)"
    if dormant:
        summary += f", {len(dormant)} dormant"
    print(summary + ".")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

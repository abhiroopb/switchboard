// The installed-skill-copy guard, run from inside the bridge (rt-a16bfe0c2e4e).
//
// Workers kept editing installed skill copies under ~/.claude/skills/<name> instead of the skill's
// source. The skill sync then saves the edited copy to local/skill-edits/ and restores the source,
// so the fix silently stops working (two skills lost real fixes this way). This gate refuses a write into an installed copy: a direct child of ~/.claude/skills
// (or ~/.agents/skills, for Codex) that holds a `.switchboard-source` marker, the file
// install-claude-skills.py writes into every copy it makes. A marker carried elsewhere by a recursive
// copy does not count. The refusal names the source that marker records, plus the reinstall command.
//
// Covered: Edit, MultiEdit, Write and NotebookEdit by path; Bash and PowerShell by their write
// targets (redirects, tee, cp/mv/Copy-Item destinations, rm, touch, mkdir, sed -i, Set-Content,
// Out-File, Remove-Item and friends, relative paths after a `cd`, simple `F=path` / `$p = "path"`
// variables), and by script-level writes whose target is a copy (Path(...).write_text, open(..., 'w'),
// shutil.copy's destination, writeFileSync, ..., including a variable bound to a literal path).
// Reading, running and testing an installed copy, and copying files out of one, stay allowed. The
// installer itself (install-claude-skills.py, sync-skills.py) is allowed. Known gaps, all covered for
// Edit and Write: paths built at run time (Join-Path, Path.home() / '.claude' / ...).
//
// It runs in process: no program starts for it, so a tool call costs a few file checks, and only
// when the call names "skills" or the session sits inside a copy. Fails closed: a crash on a call
// that names a .claude/skills path refuses that call. Kill switch (the owner's, never a worker's):
// {"skill-copy-guard.disabled": true} in ~/.claude/switchboard-plugin-config.json.
// Tests: system/amp-plugins/switchboard/skill-copy-gate.test.ts.

import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import { homedir } from 'node:os'
import { posix } from 'node:path'

export const KILL_SWITCH = 'skill-copy-guard.disabled'
export const MARKER = '.switchboard-source'
export const FILE_TOOLS = new Set(['Edit', 'MultiEdit', 'Write', 'NotebookEdit'])
export const SHELL_TOOLS = new Set(['Bash', 'PowerShell'])
const INSTALLER_RE = /(?:^|[\s"'\/\\])(?:install-claude-skills|sync-skills)\.py(?=$|[\s"'])/
const SKILLS_PATH_RE = /[\\/]\.claude[\\/]skills(?:[\\/]|$|["'\s])/i
const MAX_DEPTH = 14
const MAX_CHILDREN = 400

type Env = Record<string, string | undefined>
export interface ManagedCopy { dir: string; name: string; source: string | null }

const IS_WIN = process.platform === 'win32'

function homeOf(env: Env): string {
  return slash(env.USERPROFILE || env.HOME || homedir())
}

function slash(p: string): string {
  return p.replace(/\\/g, '/')
}

function same(a: string, b: string): boolean {
  return IS_WIN ? a.toLowerCase() === b.toLowerCase() : a === b
}

function isAbs(p: string): boolean {
  return p.startsWith('/') || /^[A-Za-z]:\//.test(p)
}

/** A shell or tool path as an absolute forward-slash path. Expands ~, $HOME, $env:USERPROFILE, %USERPROFILE%; maps /c/... to C:/... on Windows. */
export function normPath(raw: string, cwd: string, env: Env = process.env): string {
  let p = raw.trim().replace(/^(["'])(.*)\1$/s, '$2')
  const home = homeOf(env)
  p = p.replace(/^~(?=$|[\\/])/, home)
    .replace(/^(?:\$\{?env:(?:USERPROFILE|HOME)\}?|\$\{?HOME\}?|\$\{?USERPROFILE\}?|%USERPROFILE%|%HOME%)(?=$|[\\/])/i, home)
  p = slash(p)
  if (IS_WIN) {
    const m = /^\/([a-zA-Z])(\/.*|$)/.exec(p)
    if (m) p = `${m[1].toUpperCase()}:${m[2] || '/'}`
  }
  if (!isAbs(p)) p = `${slash(cwd).replace(/\/+$/, '')}/${p}`
  const drive = /^[A-Za-z]:/.exec(p)?.[0] ?? ''
  const norm = posix.normalize(p.slice(drive.length) || '/')
  return drive + norm
}

function readMarker(dir: string): { source: string | null } {
  try {
    const data = JSON.parse(readFileSync(`${dir}/${MARKER}`, 'utf8')) as { source?: unknown }
    return { source: typeof data?.source === 'string' ? data.source : null }
  } catch {
    return { source: null }
  }
}

/** The folders installed copies live in: ~/.claude/skills, and ~/.agents/skills for Codex copies. */
export function destinationRoots(env: Env = process.env): string[] {
  const home = homeOf(env).replace(/\/+$/, '')
  return [`${home}/.claude/skills`, `${home}/.agents/skills`]
}

/**
 * The installed managed copy that holds this absolute path, or null. Only a marker in a direct child
 * of a destination root counts: a marker carried into a source or a saved edit folder by a copy
 * (cp -r, Copy-Item -Recurse, copytree) never turns that folder into a "copy".
 */
export function managedCopyFor(path: string, env: Env = process.env): ManagedCopy | null {
  const roots = destinationRoots(env)
  let p = path.replace(/\/+$/, '') || '/'
  for (let i = 0; i < MAX_DEPTH; i++) {
    const parent0 = posix.dirname(p)
    if (roots.some(r => same(r, parent0)) && existsSync(`${p}/${MARKER}`)) {
      return { dir: p, name: posix.basename(p), source: readMarker(p).source }
    }
    const parent = posix.dirname(p)
    if (parent === p || parent === '.' || /^[A-Za-z]:$/.test(parent)) break
    p = parent
  }
  return null
}

/** A directory that holds a destination root (rm -rf ~/.claude/skills, or ~/.claude): its first copy, or null. */
function copyInside(path: string, env: Env = process.env): ManagedCopy | null {
  const base = path.replace(/\/+$/, '')
  for (const root of destinationRoots(env)) {
    if (!same(root, base) && !root.toLowerCase().startsWith(`${base.toLowerCase()}/`)) continue
    try {
      for (const child of readdirSync(root).slice(0, MAX_CHILDREN)) {
        const dir = `${root}/${child}`
        if (existsSync(`${dir}/${MARKER}`)) return { dir, name: child, source: readMarker(dir).source }
      }
    } catch { /* missing or unreadable: nothing inside */ }
  }
  return null
}

// ---------------------------------------------------------------------------
// Shell parsing: a deliberately small reader. It finds the paths a command writes, not every path
// it mentions, so reading and running an installed copy stay free.

/** Split into commands on newlines, ;, &&, || and |, outside quotes. */
export function shellSegments(cmd: string): string[] {
  const out: string[] = []
  let cur = ''
  let quote = ''
  for (let i = 0; i < cmd.length; i++) {
    const c = cmd[i]
    if (quote) {
      cur += c
      if (c === quote) quote = ''
      continue
    }
    if (c === '"' || c === "'") { quote = c; cur += c; continue }
    if (c === '\n' || c === ';' || c === '|' || (c === '&' && cmd[i + 1] === '&')) {
      out.push(cur)
      cur = ''
      if ((c === '|' && cmd[i + 1] === '|') || (c === '&' && cmd[i + 1] === '&')) i++
      continue
    }
    cur += c
  }
  out.push(cur)
  return out.map(s => s.trim()).filter(Boolean)
}

/** Shell-like words, quotes kept off. Redirect operators come out as their own words. */
export function shellWords(segment: string): string[] {
  const words: string[] = []
  const re = /(\d?>{1,2}\|?|\*>{1,2})|"((?:\\.|[^"])*)"|'([^']*)'|([^\s"'<>]+(?:"(?:\\.|[^"])*"|'[^']*'|[^\s"'<>]+)*)/g
  for (const m of segment.matchAll(re)) {
    if (m[1] !== undefined) words.push(m[1])
    else if (m[2] !== undefined) words.push(m[2])
    else if (m[3] !== undefined) words.push(m[3])
    else if (m[4] !== undefined) words.push(m[4].replace(/^(["'])(.*)\1$/s, '$2'))
  }
  return words
}

const DEST_VERBS = new Set(['cp', 'mv', 'rsync', 'install', 'ln', 'copy-item', 'move-item', 'copy', 'move', 'cpi', 'mi', 'xcopy', 'robocopy'])
const ANY_PATH_VERBS = new Set(['rm', 'rmdir', 'unlink', 'touch', 'mkdir', 'truncate', 'chmod', 'chown', 'patch', 'dos2unix', 'unix2dos',
  'remove-item', 'ri', 'del', 'erase', 'rd', 'set-content', 'add-content', 'ac', 'out-file', 'clear-content', 'clc', 'new-item', 'ni',
  'rename-item', 'rni', 'ren', 'shred', 'trash'])
const IN_PLACE_VERBS = new Set(['sed', 'perl', 'gsed'])
// Script-level writes (a heredoc or a -c body), each naming its write target in group "t" (a quoted
// literal) or group "v" (a variable). Only the target counts, so reading a copy and writing elsewhere,
// or copying out of a copy (shutil.copy(copy, source)), stays free.
const Q = String.raw`r?(?<q>["'\x60])(?<t>[^"'\x60]+)\k<q>`
const QV = String.raw`(?:${Q}|(?<v>[A-Za-z_]\w*))`
const SCRIPT_TARGET_RES: RegExp[] = [
  new RegExp(String.raw`Path\(\s*${QV}\s*\)\s*\.(?:write_text|write_bytes|touch|unlink|mkdir|rename|replace|rmdir)\b`, 'g'),
  new RegExp(String.raw`(?<![\w.])(?<v>[A-Za-z_]\w*)\s*\.(?:write_text|write_bytes|touch|unlink|rmdir)\s*\(`, 'g'),
  new RegExp(String.raw`\bopen\s*\(\s*${QV}\s*,\s*(?:mode\s*=\s*)?r?["'][^"']*[wax+]`, 'g'),
  new RegExp(String.raw`shutil\.(?:copy|copy2|copyfile|copytree|move)\s*\([^,()]+(?:\([^()]*\))?[^,()]*,\s*(?:Path\(\s*)?${QV}`, 'g'),
  new RegExp(String.raw`(?:shutil\.rmtree|os\.(?:remove|unlink|rmdir|makedirs|mkdir))\s*\(\s*${QV}`, 'g'),
  new RegExp(String.raw`os\.(?:rename|replace)\s*\([^,]+,\s*${QV}`, 'g'),
  new RegExp(String.raw`(?:writeFileSync|appendFileSync|rmSync|unlinkSync|mkdirSync|copyFileSync\s*\([^,]+,)\s*\(?\s*${QV}`, 'g'),
  new RegExp(String.raw`WriteAll(?:Text|Lines|Bytes)\s*\(\s*${QV}`, 'g'),
]
const SCRIPT_ASSIGN_RE = new RegExp(String.raw`(?<![\w.])(?<n>[A-Za-z_]\w*)\s*=\s*(?:Path\(\s*)?${Q}`, 'g')

/** Script write targets: literal paths, and variables bound to a literal path in the same command. */
export function scriptWriteTargets(cmd: string): string[] {
  const vars = new Map<string, string>()
  for (const m of cmd.matchAll(SCRIPT_ASSIGN_RE)) if (m.groups?.n && m.groups?.t) vars.set(m.groups.n, m.groups.t)
  const out: string[] = []
  for (const re of SCRIPT_TARGET_RES) {
    for (const m of cmd.matchAll(re)) {
      const t = m.groups?.t ?? (m.groups?.v ? vars.get(m.groups.v) : undefined)
      if (t) out.push(t)
    }
  }
  return out
}

function verbOf(words: string[]): { verb: string; rest: string[] } {
  let i = 0
  while (i < words.length && (/^[A-Za-z_][A-Za-z0-9_]*=/.test(words[i]) || ['sudo', 'command', 'builtin', 'exec', 'env', '&', 'nohup', 'time'].includes(words[i]))) i++
  const raw = words[i] ?? ''
  const verb = slash(raw).split('/').pop()!.replace(/\.exe$/i, '').toLowerCase()
  return { verb, rest: words.slice(i + 1) }
}

// PowerShell switches take no value; every other -Name on a cmdlet does, so its value is never a path.
const PS_SWITCHES = new Set(['-recurse', '-force', '-nonewline', '-append', '-whatif', '-confirm', '-passthru', '-noclobber',
  '-container', '-asbytestream', '-raw'])

function positional(rest: string[], cmdlet = false): string[] {
  const out: string[] = []
  for (let i = 0; i < rest.length; i++) {
    const w = rest[i]
    if (/^\d?>{1,2}\|?$|^\*>{1,2}$/.test(w)) { i++; continue }
    if (w.startsWith('-')) {
      if (cmdlet && !PS_SWITCHES.has(w.toLowerCase().replace(/:.*$/, '')) && !w.includes(':')) i++
      continue
    }
    out.push(w)
  }
  return out
}

const isCmdlet = (verb: string) => /^[a-z]+-[a-z]+$/.test(verb)

function flagValue(rest: string[], names: string[]): string | null {
  for (let i = 0; i < rest.length; i++) {
    const w = rest[i]
    const lower = w.toLowerCase()
    for (const n of names) {
      if (lower === n && i + 1 < rest.length) return rest[i + 1]
      if (lower.startsWith(`${n}=`) || lower.startsWith(`${n}:`)) return w.slice(n.length + 1)
    }
  }
  return null
}

/** The paths one command segment writes, unresolved. */
export function segmentWriteTargets(segment: string): string[] {
  // A (...) subexpression is a value being computed (Set-Content x -Value (Get-Content copy)), never a target.
  let flat = segment
  for (let i = 0; i < 5 && /\([^()]*\)/.test(flat); i++) flat = flat.replace(/\$?\([^()]*\)/g, ' __expr__ ')
  const words = shellWords(flat)
  const targets: string[] = []
  for (let i = 0; i < words.length; i++) {
    if (/^\d?>{1,2}\|?$|^\*>{1,2}$/.test(words[i]) && i + 1 < words.length && !words[i + 1].startsWith('&')) targets.push(words[i + 1])
  }
  const { verb, rest } = verbOf(words)
  if (!verb) return targets
  const cmdlet = isCmdlet(verb)
  if (verb === 'tee' || verb === 'tee-object') {
    targets.push(...(flagValue(rest, ['-filepath', '-path']) ? [flagValue(rest, ['-filepath', '-path'])!] : positional(rest, cmdlet)))
  } else if (DEST_VERBS.has(verb)) {
    const named = flagValue(rest, ['-t', '--target-directory', '-destination'])
    const pos = positional(rest, cmdlet)
    if (named) targets.push(named)
    else if (verb === 'robocopy' && pos.length >= 2) targets.push(pos[1])
    else if (pos.length >= 2) targets.push(pos[pos.length - 1])
  } else if (ANY_PATH_VERBS.has(verb)) {
    const named = flagValue(rest, ['-path', '-literalpath', '-filepath'])
    if (named) targets.push(named)
    targets.push(...positional(rest, cmdlet).slice(0, cmdlet ? 1 : undefined))
  } else if (IN_PLACE_VERBS.has(verb) && rest.some(w => /^-[a-zA-Z]*i/.test(w) || w.startsWith('--in-place'))) {
    targets.push(...positional(rest))
  }
  return targets
}

function cdTarget(segment: string): string | null {
  const words = shellWords(segment)
  const { verb, rest } = verbOf(words)
  if (!['cd', 'set-location', 'sl', 'pushd', 'chdir'].includes(verb)) return null
  return flagValue(rest, ['-path', '-literalpath']) ?? positional(rest)[0] ?? null
}

/** A variable bound by a whole segment: `F=~/x` (shell) or `$p = "C:\x"` (PowerShell). */
function assignment(segment: string): [string, string] | null {
  const m = /^\s*(?:export\s+)?([A-Za-z_]\w*)=(["']?)([^\s"']+)\2\s*$/.exec(segment)
    ?? /^\s*\$([A-Za-z_]\w*)\s*=\s*(["']?)([^"'\s]+)\2\s*$/.exec(segment)
  return m ? [m[1], m[3]] : null
}

function expandVars(raw: string, vars: Map<string, string>): string {
  return raw.replace(/\$\{?([A-Za-z_]\w*)\}?/g, (whole, name: string) => vars.get(name) ?? whole)
}

/** Every managed copy a shell command would write into, with the path that reached it. */
export function shellWriteHits(cmd: string, cwd: string, env: Env = process.env): Array<{ path: string; copy: ManagedCopy }> {
  const hits: Array<{ path: string; copy: ManagedCopy }> = []
  const vars = new Map<string, string>()
  let here = cwd
  const check = (raw: string, wholeDir: boolean) => {
    const value = expandVars(raw, vars)
    if (!value || value.startsWith('$(') || value === '-' || value === '__expr__' || /^\/dev\//.test(value) || /^\$null$/i.test(value) || /^nul$/i.test(value)) return
    const path = normPath(value, here, env)
    const copy = managedCopyFor(path, env) ?? (wholeDir ? copyInside(path, env) : null)
    if (copy) hits.push({ path, copy })
  }
  for (const segment of shellSegments(cmd)) {
    const bound = assignment(segment)
    if (bound) { vars.set(bound[0], expandVars(bound[1], vars)); continue }
    const cd = cdTarget(segment)
    if (cd) { here = normPath(expandVars(cd, vars), here, env); continue }
    if (INSTALLER_RE.test(segment) && /^\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:&\s*)?["']?\S*python[0-9.]*(?:\.exe)?["']?\s/i.test(segment)) continue
    for (const t of segmentWriteTargets(segment)) check(t, true)
  }
  // Script-level writes (a heredoc or a -c body): only a path in the write-target position counts.
  if (/skills/i.test(cmd)) for (const t of scriptWriteTargets(cmd)) check(t, false)
  return hits
}

// ---------------------------------------------------------------------------

function worktreeRoot(cwd: string): string | null {
  let p = slash(cwd).replace(/\/+$/, '')
  for (let i = 0; i < MAX_DEPTH; i++) {
    try {
      const st = statSync(`${p}/.git`)
      return st.isFile() ? p : null // a .git file is a linked worktree; a .git folder is main
    } catch { /* keep climbing */ }
    const parent = posix.dirname(p)
    if (parent === p || parent === '.' || /^[A-Za-z]:$/.test(parent)) break
    p = parent
  }
  return null
}

/** The refusal text: what was refused, why, where to edit instead, and how to reinstall. */
export function denyMessage(path: string, copy: ManagedCopy, repo: string, cwd: string): string {
  const src = copy.source ? slash(copy.source) : null
  const repoSlash = slash(repo).replace(/\/+$/, '')
  const installer = `python3 ${repoSlash}/system/scripts/install-claude-skills.py --only ${copy.name}`
  let where = src ? `Edit the skill's source instead: ${copy.source}.` :
    `Edit the skill's source instead (${copy.dir}/${MARKER} names no source; look in .agents/skills, local/skills or system/vendor/skills).`
  const tree = worktreeRoot(cwd)
  if (src && tree && !same(tree, repoSlash) && src.toLowerCase().startsWith(`${repoSlash.toLowerCase()}/`)) {
    const rel = src.slice(repoSlash.length + 1)
    if (!/^local\//i.test(rel)) {
      where = `Edit the skill's source in your task worktree instead: ${tree}/${rel} (main's copy is ${copy.source}); the sync installs it once your branch lands.`
    } else {
      where += ' local/ is shared between main and every worktree, so edit it there.'
    }
  }
  return `skill-copy guard: ${path} is inside the installed copy of the ${copy.name} skill (${copy.dir}). The skill sync ` +
    `overwrites installed copies: an edit there is saved to local/skill-edits/ and the source version comes back, so the change ` +
    `silently stops working. ${where} Then reinstall: ${installer}. Reading, running and testing the installed copy, and copying ` +
    `files out of it (cp, Copy-Item), stay allowed.`
}

function deny(reason: string): Record<string, unknown> {
  return { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: `[switchboard] ${reason}` } }
}

/** A call that names an installed-skills path: the fail-closed test when the gate itself breaks. */
export function namesSkillsCopyPath(input: Record<string, unknown>): boolean {
  try {
    const tool = String(input.tool_name ?? '')
    if (!FILE_TOOLS.has(tool) && !SHELL_TOOLS.has(tool)) return false
    return SKILLS_PATH_RE.test(JSON.stringify(input.tool_input ?? {}).replace(/\\\\/g, '\\'))
  } catch {
    return false
  }
}

/**
 * The PreToolUse deny for a write into an installed managed skill copy, or null (allow).
 * Never throws: an internal failure on a call that names a .claude/skills path is a deny.
 */
export function skillCopyGate(kind: string, input: Record<string, unknown>, config: Record<string, unknown>,
                              repo: string, env: Env = process.env): Record<string, unknown> | null {
  try {
    if (kind !== 'pre-tool-use' || config[KILL_SWITCH] === true) return null
    const tool = String(input.tool_name ?? '')
    const toolInput = (input.tool_input ?? {}) as Record<string, unknown>
    const cwd = slash(String(input.cwd ?? process.cwd()))
    if (FILE_TOOLS.has(tool)) {
      const raw = String(toolInput.file_path ?? toolInput.notebook_path ?? toolInput.path ?? '')
      if (!raw) return null
      const path = normPath(raw, cwd, env)
      const copy = managedCopyFor(path, env)
      return copy ? deny(denyMessage(path, copy, repo, cwd)) : null
    }
    if (SHELL_TOOLS.has(tool)) {
      const cmd = String(toolInput.command ?? '')
      if (!cmd) return null
      if (!/skills/i.test(cmd) && !managedCopyFor(normPath('.', cwd, env), env)) return null
      const hits = shellWriteHits(cmd, cwd, env)
      return hits.length ? deny(denyMessage(hits[0].path, hits[0].copy, repo, cwd)) : null
    }
    return null
  } catch (e) {
    if (namesSkillsCopyPath(input)) {
      return deny(`skill-copy guard failed (${(e as Error)?.message ?? e}) on a call that names an installed skill path, so the ` +
        `call is refused. Edit the skill's source (.agents/skills, local/skills or system/vendor/skills) instead.`)
    }
    return null
  }
}

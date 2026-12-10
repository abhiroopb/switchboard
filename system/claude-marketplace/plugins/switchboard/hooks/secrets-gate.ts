// The ~/.switchboard/secrets guard, run from inside the bridge (rt-71409e743802; gaps closed in rt-2da6001bf910).
//
// {{OWNER_FIRST}} keeps low-risk site and add-on passwords in one file, ~/.switchboard/secrets/low-risk-passwords.txt, so workers stop asking
// for them to be typed, and API keys (gemini-api-key.txt and the like) sit beside it. Agents never see a value: scripts
// read the store in-process through system/scripts/low_risk_secrets.py (get() returns a Secret that does not print
// itself) and each key file only through its own wrapper (gemini-run.sh). This gate refuses every other way an agent
// could reach the folder:
//
//   * shell (Bash, PowerShell): a command that reaches a file in ~/.switchboard/secrets, under any spelling the command
//     shows: the store's name; a path into the folder as ~, ~user, $HOME, %USERPROFILE%, C:\..., /c/..., the switchboard~1
//     short name, or a wildcard or brace pattern that could match it (also inside inline code: .switchb?ard/secret?/*);
//     the folder named in pieces (Path.home() / ".switchboard" / "secrets"); a redirect into it. A command that names the
//     folder passes only when every step of it is a listing (ls, Test-Path, icacls, test, echo of literal text), so
//     `ls <folder> | xargs cat` and `Get-Item <file> | Get-Content` are refused. Also refused: a recursive search,
//     copy or archive of a folder above it (grep -r ~, tar ~), the helper's add or remove (only {{OWNER_FIRST}} changes the
//     store, in their own window), inline code that imports the helper, a shell inside the folder doing anything but a
//     listing, a command that prints a revealed value, and any command that names this guard's kill switch.
//     Allowed: the helper's list, check and add-command; listings; reading the helper's source; a code search of the
//     repo for the names; heredoc text that goes to a file or git rather than an interpreter; ask-cos.sh and
//     report-to-cos.sh text; gh and git text that names the folder in prose.
//   * file tools (Read, Edit, MultiEdit, Write, NotebookEdit, Grep, Glob): any file in the folder; a Grep or Glob of
//     a folder above it; a code file (.py, .ps1, .sh, .js, .ts, ...) whose new code (comment lines aside) names the
//     store or the folder, because a script reaches a value only through low_risk_secrets.get() or its own wrapper;
//     code that prints or logs a revealed value or reaches the helper's internals (_read_all, sys.__stdout__); and a
//     write that names the kill switch. The helper, its tests, this gate, the backup, the Gemini wrapper and the
//     guard files are the exceptions.
//   * any other tool except text-only ones (Agent, SendMessage, Skill, ...): an input that names the store, the
//     folder or the kill switch, such as an MCP call, a WebFetch of file://, or an Artifact publish of it.
//
//   * Windows Credential Manager (rt-5bf8364a0596): on Windows the keys and low-risk passwords live there as switchboard-*
//     generic credentials, and get() reads them first. Inline code that reads Credential Manager (CredRead,
//     CredEnumerate, Get-StoredCredential, keyring get_password, PasswordVault, Get-Secret) is refused, and so is a
//     code file that does, outside the helper and the guards. Saving or deleting a switchboard-*
//     credential is switchboard-guardrails.py rule 12.
//
// Read, Grep, Glob, Edit and Write are also denied natively (~/.claude/settings.json permissions.deny, written by
// install-claude-skills.py from system/config/claude-skills-manifest.yaml), because a hook on them starts a process
// per call (rt-2249de8effc0). Amp runs the same function from its guardrails plugin (switchboard-guardrails.ts, rule 9g).
//
// Runs in process. Shell and file calls are always parsed (no pre-filter a spelling could slip past); other tools
// are checked only when their input names the store, .switchboard or the kill switch. Fails closed: a crash on a call that
// names the store, the folder, a dotfile wildcard or the home folder refuses that call.
// Kill switch ({{OWNER_FIRST}}'s, never a worker's, and the gate refuses any agent call that names it):
// {"low-risk-secrets-guard.disabled": true} in ~/.claude/switchboard-plugin-config.json (Amp: the same key in its plugin
// configuration). Tests: system/amp-plugins/switchboard/secrets-gate.test.ts.
//
// What no text guard can see, so review and the backstops cover it: a path assembled at run time from pieces the
// command never spells (a variable set in an earlier call, string arithmetic, base64, a command's own output), and a
// script that writes a revealed value somewhere other than its own stdout or stderr. The backstops: Secret never
// prints itself, the helper masks every stored value in the script's own stdout, stderr and logging as soon as it
// reads the store, and the nightly backup replaces every stored value in transcripts (local_backup.py, known-secret).

import { realpathSync } from 'node:fs'
import { posix } from 'node:path'
import { homedir } from 'node:os'
import { normPath, shellSegments, shellWords } from './skill-copy-gate'

export const KILL_SWITCH = 'low-risk-secrets-guard.disabled'
export const STORE_RE = /low[-_]risk[-_]passwords|low-ri~\d/i
export const MODULE_RE = /low_risk_secrets/i
/** The secrets folder named in one string or in pieces: .switchboard/secrets, ".switchboard", "secrets", switchboard~1\secrets. */
export const FOLDER_RE = /(?:\.switchboard|switchboard~\d+)\W{0,8}secrets/i
const KILL_RE = /low-risk-secrets-guard/i
const SHORT_HOME_RE = /switchboard~\d+/i
const REVEAL_RE = /\.reveal\s*\(/
const QUICK_RE = /low[-_ ]?risk|low-ri~\d|low_risk_secrets|\.switchboard|switchboard~\d|\.reveal\s*\(/i
// A dotfile wildcard (.switchb?ard, .s*) or a wildcard path from the home folder (~/.switchb?ard/secr*): the fail-closed test.
const DOT_GLOB_RE = /(?:^|[\s"'\/\\(=,])\.[^\s"'\/\\]*[*?[{]/
const HOME_GLOB_RE = /(?:~|\$\{?(?:env:)?(?:HOME|USERPROFILE)\}?|%USERPROFILE%|users[\\/]+[^\\/\s"']*)[\\/]+[^\s"']*[*?[{]/i
const WILDCARD_RE = /[*?[{]/
// Regular-expression text in code: the pattern given to a Python re call or to RegExp, and a JavaScript regex
// literal. Its .* and \s* read as wildcard pieces of the folder name, so it is left out before the wildcard check
// (rt-43b1d857027f). A path in any other string is still checked.
const REGEX_CALL_RE = /\b(?:re\.(?:compile|match|fullmatch|search|sub|subn|split|findall|finditer)|RegExp)\s*\(\s*[rbuRBU]{0,2}(?:"""[\s\S]*?"""|'''[\s\S]*?'''|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)/g
const JS_REGEX_LITERAL_RE = /(^|[=(,]|\breturn)(\s*)\/(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n[])+\/[dgimsuy]*/gm
const JS_EXT = /\.(?:js|mjs|cjs|ts|tsx)$/i

function withoutRegexText(code: string, path: string): string {
  const calls = code.replace(REGEX_CALL_RE, m => m.slice(0, m.indexOf('(') + 1))
  return JS_EXT.test(path) ? calls.replace(JS_REGEX_LITERAL_RE, '$1$2') : calls
}
const FILE_URL_RE = /file:[\\/]*[^"\s]*(?:\.switchboard|switchboard~\d+)[\\/]+secrets/i
const FILE_TOOLS = new Set(['Edit', 'MultiEdit', 'Write', 'NotebookEdit', 'Read', 'Grep', 'Glob', 'NotebookRead'])
const SHELL_TOOLS = new Set(['Bash', 'PowerShell'])
// Tools whose input is text for a person or another agent, not an action on a file.
const TEXT_ONLY_TOOLS = new Set(['Agent', 'Task', 'SendMessage', 'AskUserQuestion', 'TodoWrite', 'ScheduleWakeup',
  'TaskOutput', 'BashOutput', 'WebSearch', 'PushNotification', 'Skill', 'ToolSearch', 'EnterPlanMode', 'ExitPlanMode'])
// Shell verbs that only show a name, a size, a permission, a folder change or literal text, never contents.
const EXISTENCE_VERBS = new Set(['test', '[', '[[', 'ls', 'dir', 'stat', 'test-path', 'get-item', 'gi', 'get-acl', 'cd',
  'set-location', 'sl', 'pushd', 'popd', 'du', 'icacls', 'echo', 'true', 'false', ':'])
const SEARCH_VERBS = new Set(['grep', 'egrep', 'rg', 'ag', 'ack', 'git', 'select-string', 'sls', 'findstr', 'find',
  'get-childitem', 'gci', 'tree', 'fd', 'where.exe'])
// Verbs whose arguments are prose for a person (a PR body, a commit message), not files to open.
const TEXT_VERBS = new Set(['echo', 'printf', 'gh', 'git', 'write-host', 'write-output'])
const INTERPRETER_RE = /^(?:python[\d.]*|pythonw|py|uv|uvx|node|bun|bunx|deno|npx|bash|sh|zsh|dash|pwsh|powershell|cmd|ruby|perl|php|lua|osascript|iex|invoke-expression)$/
// Search, copy and archive verbs that walk a folder: always, or with a recursive flag.
const RECURSIVE_ALWAYS = new Set(['rg', 'ag', 'ack', 'find', 'fd', 'tar', 'bsdtar', 'zip', '7z', 'compress-archive',
  'robocopy', 'xcopy', 'tree', 'rsync'])
const RECURSIVE_UNIX = new Set(['grep', 'egrep', 'cp', 'scp'])
const RECURSIVE_PS = new Set(['copy-item', 'cpi', 'copy', 'get-childitem', 'gci', 'select-string', 'sls'])
const PY_VERBS = /^(?:python[\d.]*|pythonw|py|uv|uvx)$/
const HELPER_READ_OK = new Set(['list', 'check', 'add-command', '-h', '--help', 'help'])
const MESSAGING = /(?:^|[\\/])(?:ask-cos\.sh|report-to-cos\.sh|router-dispatch\.sh|owner_tabs\.py|emit-workspace-update\.py)$/i
const SOURCE_FILES = /(?:^|[\\/])(?:test_)?low_risk_secrets\.py$/i
const REDIRECT_RE = /^(?:\d|\*)?>{1,2}\|?$/
const CODE_EXT = /\.(?:py|pyw|ps1|psm1|sh|bash|zsh|js|mjs|cjs|ts|tsx|bat|cmd|rb|pl|go|rs|java|cs|php|lua)$/i
// A statement that prints or logs, for the reveal() check.
const PRINTS_RE = /\b(?:print|pprint|echo|printf|console\.(?:log|error|warn|info|debug)|Write-(?:Host|Output|Error|Warning|Verbose)|(?:logging|logger|log|LOG)\.(?:debug|info|warning|warn|error|exception|critical)|sys\.std(?:out|err)\.write|puts|fmt\.Print\w*)\b/
// The helper's internals and the raw streams its output guard does not wrap.
// rt-5bf8364a0596 code review: the Credential Manager layer (_cm_read, _cm_write, credentials(), credential_values(),
// a Credential's _value) and the writers (set_value, migrate) are internals too, so an agent's script can neither
// print an unguarded value nor overwrite the owner's entries.
const INTERNALS_RE = /\b(?:_read_all|_parse|_GUARDED|_mask|_GuardedStream|_cm_\w+|_credential|credential_values|_from_struct|set_value)\b|\bcredentials\s*\(|\.migrate\s*\(|\._value\b|__std(?:out|err)__|sys\.std(?:out|err)\.buffer|\bos\.write\s*\(/
// Files allowed to use those internals: the backup's redaction list.
const INTERNALS_ALLOW = [/system\/scripts\/(?:test_)?local_backup\.py$/i]
// Files allowed to name the store or the folder in code: the helper, the guards and their tests, the backup that
// leaves the folder out and redacts its values, the Gemini wrapper that owns its key file, and the installer that
// writes the native deny rules.
const CONTENT_ALLOW = [/system\/scripts\/(?:test_)?low_risk_secrets\.py$/i, /hooks\/secrets-gate\.ts$/i,
  /amp-plugins\/switchboard\/secrets-gate(?:-amp)?\.test\.ts$/i, /system\/scripts\/(?:test_)?local_backup\.py$/i,
  /hooks\/amp-bridge\.ts$/i, /amp-plugins\/switchboard-guardrails\.ts$/i, /amp-plugins\/switchboard\/secrets-amp\.ts$/i,
  /\.claude\/hooks\/switchboard-guardrails\.py$/i,
  /system\/scripts\/(?:gemini-run\.sh|test_gemini_run\.py|test_gemini_key_guard\.py)$/i,
  /system\/scripts\/(?:test_)?install[-_]claude[-_]skills\.py$/i, /system\/scripts\/(?:test_)?dispatch\.py$/i]
// Code that reads Windows Credential Manager directly (rt-5bf8364a0596): scripts read a switchboard-* entry only through
// low_risk_secrets.get(), and agents never from inline code.
export const CREDMAN_READ_RE = /\bCred(?:Read|Enumerate)[AW]?\b|Get-StoredCredential|\bkeyring\W+(?:get_password|get_credential)\b|\bPasswordVault\b|\bGet-Secret\b/i
// Files allowed to read Credential Manager in code: the helper and its tests, the guards.
const CREDMAN_ALLOW = [/system\/scripts\/(?:test_)?low_risk_secrets\.py$/i,
  /hooks\/secrets-gate\.ts$/i, /amp-plugins\/switchboard\/secrets-gate(?:-amp)?\.test\.ts$/i, /\.claude\/hooks\/switchboard-guardrails\.py$/i]
// Files allowed to print a revealed value: the helper's own tests check that its output guard replaces it.
const REVEAL_ALLOW = [/system\/scripts\/(?:test_)?low_risk_secrets\.py$/i, /hooks\/secrets-gate\.ts$/i,
  /amp-plugins\/switchboard\/secrets-gate(?:-amp)?\.test\.ts$/i]
// Files allowed to name the kill switch: the guard sources and docs (never a config file).
const KILL_DOC_ALLOW = [...REVEAL_ALLOW, ...CONTENT_ALLOW, /\.md$/i, /claude-marketplace\/plugins\/switchboard\/hooks\/hooks\.json$/i]

type Env = Record<string, string | undefined>

function homeOf(env: Env): string {
  return (env.USERPROFILE || env.HOME || homedir()).replace(/\\/g, '/').replace(/\/+$/, '')
}

const IS_WIN = process.platform === 'win32'

function lower(p: string): string {
  return IS_WIN ? p.toLowerCase() : p
}

/** ~/.switchboard and ~/.switchboard/secrets, as absolute forward-slash paths. */
function storeDirs(env: Env): { home: string; secrets: string } {
  const home = `${homeOf(env)}/.switchboard`
  return { home, secrets: `${home}/secrets` }
}

function within(path: string, dir: string): boolean {
  const p = lower(path.replace(/\/+$/, ''))
  const d = lower(dir.replace(/\/+$/, ''))
  return p === d || p.startsWith(`${d}/`)
}

/**
 * The spellings of one normalized path to test: as written, with ~/switchboard~N read as ~/.switchboard (the folder's 8.3 short
 * name on Windows), and, for any other ~N component on Windows, the long path the file system reports.
 */
function spellings(path: string, env: Env): string[] {
  const out = [path]
  if (!/~\d/.test(path)) return out
  const userHome = homeOf(env)
  if (within(path, userHome)) {
    const rest = path.slice(userHome.length)
    const mapped = rest.replace(/^\/switchboard~\d+(?=\/|$)/i, '/.switchboard')
    if (mapped !== rest) out.push(userHome + mapped)
  }
  if (IS_WIN) {
    // The longest existing ancestor, expanded by the file system, plus the rest as written.
    let head = path
    let tail = ''
    for (let i = 0; i < 12 && head && /~\d/.test(head); i++) {
      try {
        const long = realpathSync.native(head).replace(/\\/g, '/')
        out.push(long + tail)
        break
      } catch {
        const cut = head.lastIndexOf('/')
        if (cut <= 0) break
        tail = head.slice(cut) + tail
        head = head.slice(0, cut)
      }
    }
  }
  return out
}

/**
 * A bracket expression's contents as a regular-expression class, read the way bash and Python's fnmatch read it:
 * a leading ! or ^ negates, a backslash makes the next character literal, a-b is a range, and a range written
 * backwards ([y-r], as in "[--dry-run]" or "ignore[union-attr]") matches nothing instead of throwing and counting as
 * a match. Every other character is escaped, a "-" included, so dropping a backwards range never joins its
 * neighbours into a new one (code review, rt-43b1d857027f).
 */
function globClass(raw: string): string {
  let i = 0
  const negate = raw[0] === '!' || raw[0] === '^'
  if (negate) i = 1
  const items: Array<{ c: string; escaped: boolean }> = []
  for (; i < raw.length; i++) {
    if (raw[i] === '\\' && i + 1 < raw.length) items.push({ c: raw[++i], escaped: true })
    else items.push({ c: raw[i], escaped: false })
  }
  const esc = (c: string) => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`
  const out: string[] = []
  for (let k = 0; k < items.length; k++) {
    const dash = items[k + 1]
    if (dash && dash.c === '-' && !dash.escaped && k + 2 < items.length) {
      const lo = items[k].c
      const hi = items[k + 2].c
      if (lo <= hi) out.push(`${esc(lo)}-${esc(hi)}`)
      k += 2
      continue
    }
    out.push(esc(items[k].c))
  }
  if (!out.length) return negate ? '[^]' : '(?!)'
  return `[${negate ? '^' : ''}${out.join('')}]`
}

/** A glob component as a whole-string regular expression. `*` also matches a leading dot, as PowerShell's does. */
function globPart(part: string): RegExp {
  let re = ''
  let brace = 0
  for (let i = 0; i < part.length; i++) {
    const c = part[i]
    if (c === '*') re += '.*'
    else if (c === '?') re += '.'
    else if (c === '[') {
      const end = part.indexOf(']', i + 1)
      if (end < 0) { re += '\\['; continue }
      re += globClass(part.slice(i + 1, end))
      i = end
    } else if (c === '{') { re += '(?:'; brace++ }
    else if (c === '}' && brace) { re += ')'; brace-- }
    else if (c === ',' && brace) re += '|'
    else re += c.replace(/[.+^$()|\\]/g, '\\$&')
  }
  while (brace-- > 0) re += ')'
  return new RegExp(`^${re}$`, IS_WIN ? 'i' : '')
}

/** Whether a glob component could match name. A pattern the shell would reject counts as a match (fail closed). */
function globMatches(part: string, name: string): boolean {
  try {
    return globPart(part).test(name)
  } catch {
    return true
  }
}

/** Whether a wildcard path could match the secrets folder or a file in it, or ~/.switchboard itself. */
function globReaches(path: string, env: Env): { secrets: boolean; switchboard: boolean } {
  const none = { secrets: false, switchboard: false }
  if (!WILDCARD_RE.test(path)) return none
  const target = storeDirs(env).secrets.split('/')
  const parts = path.split('/')
  let matched = 0
  for (let i = 0; i < parts.length && matched < target.length; i++) {
    if (parts[i] === '**') return { secrets: true, switchboard: true }
    const ok = WILDCARD_RE.test(parts[i]) ? globMatches(parts[i], target[matched]) : lower(parts[i]) === lower(target[matched])
    if (!ok) return none
    matched++
  }
  return { secrets: matched === target.length, switchboard: matched === target.length - 1 && parts.length === matched }
}

type Reach = { inside: boolean; whole: boolean; inSwitchboard: boolean; ancestor: boolean }

/** Where a path word lands: inside the secrets folder, on ~/.switchboard or its secrets folder as a whole, or above them. */
function reach(raw: string, here: string, env: Env): Reach {
  const { home, secrets } = storeDirs(env)
  const out: Reach = { inside: false, whole: false, inSwitchboard: false, ancestor: false }
  // ~user is that user's home folder, beside this one.
  const userHome = homeOf(env)
  const expanded = raw.replace(/^~([^\\/~\s]+)(?=$|[\\/])/, (_m, user: string) => `${posix.dirname(userHome)}/${user}`)
  // Git Bash reads a backslash before an ordinary character as that character, so [n-\p] is n to p there, while the
  // Windows reading takes it as a folder break. Both spellings are checked (code review, rt-43b1d857027f).
  const unescaped = expanded.replace(/\\([^\\/\s])/g, '$1')
  const words = unescaped === expanded ? [expanded] : [expanded, unescaped]
  for (const p of words.flatMap(w => spellings(normPath(w, here, env), env))) {
    const bare = lower(p.replace(/\/+$/, ''))
    const glob = globReaches(p, env)
    if (within(p, secrets) || glob.secrets) out.inside = true
    if (bare === lower(home) || bare === lower(secrets) || glob.switchboard ||
      (within(p, secrets) && WILDCARD_RE.test(posix.basename(p)))) out.whole = true
    if (within(p, home) || glob.switchboard || glob.secrets) out.inSwitchboard = true
    if (within(home, p) && bare !== lower(home)) out.ancestor = true
  }
  return out
}

/** Whether this verb walks the folders it is given. */
function recursive(verb: string, args: string[]): boolean {
  if (RECURSIVE_ALWAYS.has(verb)) return true
  if (RECURSIVE_UNIX.has(verb)) return args.some(a => /^-[a-zA-Z]{0,5}$/.test(a) && /[rR]/.test(a) || a === '--recursive')
  if (RECURSIVE_PS.has(verb)) return args.some(a => /^-r(?:e(?:c(?:u(?:r(?:s(?:e)?)?)?)?)?)?$/i.test(a))
  if (verb === 'findstr') return args.some(a => /^\/s$/i.test(a))
  return false
}

/** A wildcard word that could spell the folder in pieces (.switchb?ard/secret?/*), inside inline code or anywhere. */
function globPieces(segment: string): boolean {
  const tokens = segment.match(/[\w.*?[\]{}~-]+/g) ?? []
  const sb = tokens.some(t => WILDCARD_RE.test(t) && !/^[*?]/.test(t) && globMatches(t, '.switchboard'))
  return sb && tokens.some(t => t === '**' || (WILDCARD_RE.test(t) ? globMatches(t, 'secrets') : /^secrets$/i.test(t)))
}

function verbAt(words: string[]): { verb: string; index: number } {
  let i = 0
  while (i < words.length && (/^\$?(?:env:)?[A-Za-z_][A-Za-z0-9_]*=/.test(words[i]) ||
    ['sudo', 'command', 'builtin', 'exec', 'env', '&', 'nohup', 'time', 'winpty', 'xargs'].includes(words[i].toLowerCase()))) i++
  const raw = words[i] ?? ''
  return { verb: raw.replace(/\\/g, '/').split('/').pop()!.replace(/\.exe$/i, '').toLowerCase(), index: i }
}

function wordVerb(w: string): string {
  return w.replace(/\\/g, '/').split('/').pop()!.replace(/\.exe$/i, '').toLowerCase()
}

/**
 * The command with heredoc bodies that are data (going to a text file, git or the screen) blanked, so a commit
 * message or a note that names the folder is not read as commands. A body piped to an interpreter or written to a
 * code file stays, because it runs.
 */
function dataHeredocs(cmd: string): string {
  const lines = cmd.split('\n')
  for (let i = 0; i < lines.length; i++) {
    const m = /<<-?\s*(['"]?)([A-Za-z_][\w-]*)\1/.exec(lines[i])
    if (!m) continue
    const words = shellWords(lines[i].replace(/<<-?\s*(['"]?)[A-Za-z_][\w-]*\1/, ' '))
    const runs = words.some(w => INTERPRETER_RE.test(wordVerb(w)))
    const targets = words.filter((w, j) => j > 0 && (REDIRECT_RE.test(words[j - 1]) || /^tee$/i.test(wordVerb(words[j - 1]))))
    const data = !runs && !targets.some(t => CODE_EXT.test(t))
    let end = i + 1
    while (end < lines.length && lines[end].trim() !== m[2]) end++
    if (data) for (let j = i + 1; j < end; j++) lines[j] = ''
    i = end
  }
  return lines.join('\n')
}

/** Segments of a command, with a single & (run in the background, or PowerShell's call operator) as a separator too. */
function segmentsOf(cmd: string): string[] {
  const out: string[] = []
  for (const segment of shellSegments(dataHeredocs(cmd))) {
    let cur = ''
    let quote = ''
    for (let i = 0; i < segment.length; i++) {
      const c = segment[i]
      if (quote) { cur += c; if (c === quote) quote = ''; continue }
      if (c === '"' || c === "'") { quote = c; cur += c; continue }
      if (c === '&' && segment[i - 1] !== '>' && segment[i + 1] !== '>' && segment[i + 1] !== '&') {
        out.push(cur)
        cur = ''
        continue
      }
      cur += c
    }
    out.push(cur)
  }
  return out.map(s => s.trim()).filter(Boolean)
}

const MSG = 'Agents never read, copy, search or write anything in ~/.switchboard/secrets, and never read Windows Credential ' +
  'Manager. Scripts get a key or password through low_risk_secrets.get() (system/scripts/low_risk_secrets.py), which ' +
  'reads Credential Manager entry switchboard-<name> first on Windows, and a key file only through its own wrapper ' +
  '(system/scripts/gemini-run.sh for the Gemini key). To see what is stored, run ' +
  '`python3 system/scripts/low_risk_secrets.py list` (names only) or `check <name>`. For a missing entry, send {{OWNER_FIRST}} ' +
  'once through ask-cos.sh just the one line `python3 system/scripts/low_risk_secrets.py add-command <name>` prints ' +
  '(on Windows a cmdkey line they run in their own PowerShell window), plus at most one line on where to copy the value from.'

/**
 * The names a text assigns from reveal() (`pw = get("x").reveal()`, `$pw = ...reveal()`), and the names assigned
 * from those in turn (`w = pw`, `w = pw.strip()`), so a copy is followed too.
 */
function revealedNames(text: string): string[] {
  const names = new Set([...text.matchAll(/(?:^|[\s;(,])\$?([A-Za-z_]\w*)\s*:?=\s*[^\n;]*\.reveal\s*\(/g)].map(m => m[1]))
  const assignments = [...text.matchAll(/(?:^|[\s;(,])\$?([A-Za-z_]\w*)\s*:?=(?!=)\s*([^\n;]*)/g)].map(m => [m[1], m[2]] as const)
  for (let grew = true; grew;) {
    grew = false
    for (const [target, expr] of assignments) {
      if (names.has(target)) continue
      if ([...names].some(n => new RegExp(`(?<![\\w.])\\$?${n}\\b`).test(expr))) { names.add(target); grew = true }
    }
  }
  return [...names]
}

/** A line of code or a shell segment that prints or logs a revealed value, or null. */
export function printsRevealed(text: string): string | null {
  if (!REVEAL_RE.test(text)) return null
  const names = revealedNames(text)
  for (const line of text.split(/\r?\n/)) {
    if (!PRINTS_RE.test(line) || /\bscrub\s*\(/.test(line)) continue
    if (REVEAL_RE.test(line) || names.some(n => new RegExp(`(?<![\\w.])\\$?${n}\\b`).test(line.replace(/^[^(]*\b(?:print|log)\w*/, '')))) {
      return line.trim().slice(0, 120)
    }
  }
  return null
}

/** Code with whole-line comments removed: a comment that names the folder never runs. */
function codeLines(text: string): string {
  return text.split(/\r?\n/).filter(l => !/^\s*(?:#|\/\/|\*|\/\*|--|REM\b|::)/i.test(l)).join('\n')
}

/** Why this shell command is refused, or null. */
export function shellViolation(cmd: string, cwd: string, env: Env = process.env): string | null {
  const { home } = storeDirs(env)
  let here = normPath('.', cwd, env)
  const segments = segmentsOf(cmd)
  const runsCode = segments.some(s => shellWords(s).some(w => INTERPRETER_RE.test(wordVerb(w))))
  let touches: string | null = null  // the first way the command reaches the folder
  let listingOnly = true             // every step only lists, so naming the folder is harmless
  for (const segment of segments) {
    const words = shellWords(segment)
    if (!words.length) continue
    const { verb, index } = verbAt(words)
    const args = words.slice(index + 1)
    if (words.slice(0, 4).some(w => MESSAGING.test(w))) {
      // A question or report may name the file in its text; a command substitution inside it would run.
      if (/\$\(|`|<\(/.test(segment) && (STORE_RE.test(segment) || MODULE_RE.test(segment) || FOLDER_RE.test(segment))) {
        return 'a command substitution inside a message would read the store.'
      }
      continue
    }
    if (KILL_RE.test(segment) && !SEARCH_VERBS.has(verb)) return 'only {{OWNER_FIRST}} turns this guard off.'
    // A redirect into the folder writes there, whatever the verb (echo pw >> the store).
    for (let i = 0; i < words.length - 1; i++) {
      if (REDIRECT_RE.test(words[i]) && reach(words[i + 1], here, env).inside) return 'this command writes into ~/.switchboard/secrets.'
    }
    // ( ) runs code in PowerShell (echo (gc x)) and in inline scripts, so a listing verb with them is no listing.
    const existence = EXISTENCE_VERBS.has(verb) && !/\$\(|`|<\(|[()]/.test(segment) && !words.includes('<') &&
      !(verb === 'icacls' && args.some(a => /^\/(?:grant|setowner|reset|remove|deny|inheritance:e|restore)/i.test(a)))
    const hereReach = reach('.', here, env)
    if (hereReach.inside && !existence) return 'this shell sits in ~/.switchboard/secrets.'
    if (['cd', 'set-location', 'sl', 'pushd'].includes(verb)) {
      const target = args.find(a => !a.startsWith('-')) ?? '~'
      if (existence) here = normPath(target === '~' ? homeOf(env) : target, here, env)
      else listingOnly = false
      continue
    }
    if (!existence) listingOnly = false
    // The helper itself: list, check and add-command are open; add and remove are {{OWNER_FIRST}}'s, in their own window.
    // It runs only as the script python starts: `python -m py_compile a.py low_risk_secrets.py b.py` does not run it.
    const helperAt = words.findIndex(w => /(?:^|[\\/])low_risk_secrets\.py$/i.test(w))
    const pyAt = words.findIndex(w => PY_VERBS.test(wordVerb(w)))
    const runsHelper = helperAt > pyAt && pyAt >= 0 && !words.slice(pyAt + 1, helperAt).some(w => w === '-m' || w === '-c') &&
      words.slice(pyAt + 1, helperAt).every(w => w.startsWith('-') || ['run', '--no-project', 'python', 'python3'].includes(w.toLowerCase()))
    if (runsHelper) {
      const sub = (words[helperAt + 1] ?? '').toLowerCase()
      if (sub && !HELPER_READ_OK.has(sub)) {
        return `only {{OWNER_FIRST}} runs \`low_risk_secrets.py ${sub}\`, in their own PowerShell window.`
      }
    }
    const search = SEARCH_VERBS.has(verb)
    const prose = TEXT_VERBS.has(verb) && !runsCode
    if (!search && !prose && CREDMAN_READ_RE.test(segment)) {
      return 'inline code that reads Windows Credential Manager would put a key or password in the transcript; a ' +
        'script reads a switchboard-* entry only through low_risk_secrets.get(name).'
    }
    if (!search && printsRevealed(segment)) {
      return 'this prints a revealed value, which would put it in the transcript.'
    }
    const inSwitchboard = hereReach.inSwitchboard || within(here, home)
    const walks = recursive(verb, args)
    if (walks && hereReach.ancestor && !args.some(a => !a.startsWith('-') && /[\\/~$%]/.test(a))) {
      return 'a recursive search, copy or archive from a folder above ~/.switchboard would read the store and the keys.'
    }
    // Every word, assignments included, so F=<the file>; cat "$F" is caught at the assignment.
    for (const w of words) {
      if (!w || (/^-/.test(w) && !/[\\/]/.test(w))) continue
      if (MODULE_RE.test(w) && !SOURCE_FILES.test(w) && !search && !prose) {
        return 'inline code that imports the helper could print a value; use its list or check command, or a script.'
      }
      const value = w.replace(/^\$?(?:env:)?[A-Za-z_]\w*=/, '')
      if (prose && /\s/.test(value)) continue  // a sentence in a PR body or a message, not a path
      const pathy = inSwitchboard || walks || /[\\/~]/.test(value) || /\.switchboard|switchboard~\d/i.test(value) || value === '.' || value === '..'
      const where = pathy ? reach(value, here, env) : { inside: false, whole: false, inSwitchboard: false, ancestor: false }
      if (STORE_RE.test(w)) {
        if ((search || prose) && !where.inSwitchboard) continue  // a code search of the repo, or a sentence
        touches ??= 'this command names the low-risk password file.'
        continue
      }
      if (walks && where.ancestor) {
        return 'a recursive search, copy or archive of a folder above ~/.switchboard would read the store and the keys.'
      }
      if (where.inside && !where.whole) touches ??= 'this command names a file in ~/.switchboard/secrets.'
      else if (where.whole || (search && where.inSwitchboard)) {
        touches ??= 'this command reads or copies ~/.switchboard or its secrets folder as a whole, which holds the store and the keys.'
      }
    }
    // The folder named in pieces or in a form no path parser reads (inline code, a UNC path, a wildcard in code).
    if (!search && !prose && FOLDER_RE.test(segment)) touches ??= 'this command names ~/.switchboard/secrets.'
    if (!prose && globPieces(segment)) touches ??= 'this wildcard could match ~/.switchboard/secrets.'
  }
  return touches && !listingOnly ? touches : null
}

function newText(tool: string, input: Record<string, unknown>): string {
  if (tool === 'Write') return String(input.content ?? '')
  if (tool === 'Edit') return String(input.new_string ?? '')
  if (tool === 'NotebookEdit') return String(input.new_source ?? '')
  if (tool === 'MultiEdit' && Array.isArray(input.edits)) {
    return (input.edits as Array<Record<string, unknown>>).map(e => String(e?.new_string ?? '')).join('\n')
  }
  return ''
}

/** Why this file-tool call is refused, or null. */
export function fileViolation(tool: string, input: Record<string, unknown>, cwd: string, env: Env = process.env): string | null {
  const raw = String(input.file_path ?? input.notebook_path ?? input.path ?? '')
  const path = raw ? normPath(raw, cwd, env) : ''
  if (path && STORE_RE.test(posix.basename(path))) return 'this is the low-risk password file.'
  // A Glob pattern is a path too, relative to its folder (or the session's).
  const targets = [raw]
  if (tool === 'Glob' && typeof input.pattern === 'string') {
    targets.push(input.pattern, `${(raw || cwd).replace(/[\\/]+$/, '')}/${input.pattern}`)
  }
  for (const target of targets.filter(Boolean)) {
    const where = reach(target, cwd, env)
    if (where.inside) return 'this file is in ~/.switchboard/secrets.'
    if (['Grep', 'Glob'].includes(tool) && (where.whole || where.ancestor)) {
      return 'a search across ~/.switchboard, or a folder above it, would read the store and the keys.'
    }
  }
  if (['Read', 'Grep', 'Glob', 'NotebookRead'].includes(tool)) return null
  const text = newText(tool, input)
  if (!text) return null
  if (KILL_RE.test(text) && !KILL_DOC_ALLOW.some(re => re.test(path))) return 'only {{OWNER_FIRST}} turns this guard off.'
  if (!CODE_EXT.test(path)) return null
  const code = codeLines(text)
  if ((STORE_RE.test(code) || FOLDER_RE.test(code) || globPieces(withoutRegexText(code, path))) &&
    !CONTENT_ALLOW.some(re => re.test(path))) {
    return 'a script reaches a stored value only through low_risk_secrets.get(name), or a key through its own ' +
      'wrapper, never by opening a file in ~/.switchboard/secrets itself.'
  }
  if (CREDMAN_READ_RE.test(code) && !CREDMAN_ALLOW.some(re => re.test(path))) {
    return 'a script reads a switchboard key or password only through low_risk_secrets.get(name), which reads Windows ' +
      'Credential Manager for it, never through the credential API itself.'
  }
  if (REVEAL_ALLOW.some(re => re.test(path))) return null
  if (MODULE_RE.test(code) && INTERNALS_RE.test(code) && !INTERNALS_ALLOW.some(re => re.test(path))) {
    return 'code that reaches the helper\'s internals or the raw output streams gets past its output guard; use get() ' +
      'and pass reveal() straight into the request that needs it.'
  }
  const printed = printsRevealed(code)
  if (printed) {
    return `this code prints or logs a revealed value (${printed}), which would put it in the transcript. Pass ` +
      'reveal() straight into the request that needs it, and print low_risk_secrets.scrub(text) for anything that may echo it.'
  }
  return null
}

function deny(reason: string): Record<string, unknown> {
  return { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny',
    permissionDecisionReason: `[switchboard] low-risk password guard: ${reason} ${MSG}` } }
}

function flatInput(input: Record<string, unknown>): string {
  try {
    return JSON.stringify(input.tool_input ?? {}).replace(/\\\\/g, '\\')
  } catch {
    return ''
  }
}

/** True for a call whose input names the store, the helper, ~/.switchboard, reveal() or a dotfile or home wildcard. */
export function namesStore(input: Record<string, unknown>): boolean {
  const flat = flatInput(input)
  return QUICK_RE.test(flat) || HOME_GLOB_RE.test(flat) || DOT_GLOB_RE.test(flat)
}

/**
 * The PreToolUse deny for a call that would reach ~/.switchboard/secrets, or null (allow).
 * Never throws: an internal failure on a call that names the store, the folder or a risky wildcard is a deny.
 */
export function secretsGate(kind: string, input: Record<string, unknown>, config: Record<string, unknown>,
                            _repo = '', env: Env = process.env): Record<string, unknown> | null {
  try {
    if (kind !== 'pre-tool-use' || config[KILL_SWITCH] === true) return null
    const tool = String(input.tool_name ?? '')
    if (TEXT_ONLY_TOOLS.has(tool)) return null
    const cwd = String(input.cwd ?? process.cwd()).replace(/\\/g, '/')
    const toolInput = (input.tool_input ?? {}) as Record<string, unknown>
    let why: string | null
    // Shell and file calls are always parsed: a pre-filter is one more spelling to slip past.
    if (SHELL_TOOLS.has(tool)) why = shellViolation(String(toolInput.command ?? ''), cwd, env)
    else if (FILE_TOOLS.has(tool)) why = fileViolation(tool, toolInput, cwd, env)
    else {
      const inSwitchboard = reach('.', cwd, env).inSwitchboard || SHORT_HOME_RE.test(cwd)
      if (!inSwitchboard && !namesStore(input)) return null
      const flat = flatInput(input)
      why = STORE_RE.test(flat) ? 'this call names the low-risk password file.' :
        FILE_URL_RE.test(flat) ? 'a file:// address inside ~/.switchboard/secrets would show the store.' :
          FOLDER_RE.test(flat) ? 'this call names ~/.switchboard/secrets.' :
            KILL_RE.test(flat) ? 'only {{OWNER_FIRST}} turns this guard off.' : null
    }
    return why ? deny(why) : null
  } catch (e) {
    if (namesStore(input) || FOLDER_RE.test(flatInput(input))) {
      return deny(`the guard could not check this call (${(e as Error)?.message ?? e}), and it names the store.`)
    }
    return null
  }
}

/** The stand-in while this file is missing from a plugin copy: refuse any call that names the store or the folder. */
export function secretsGateMissing(input: Record<string, unknown>): Record<string, unknown> | null {
  const tool = String(input.tool_name ?? '')
  const flat = flatInput(input)
  if (TEXT_ONLY_TOOLS.has(tool) || !(STORE_RE.test(flat) || FOLDER_RE.test(flat))) return null
  return deny('the guard file is unavailable, so a call that names the store is refused.')
}

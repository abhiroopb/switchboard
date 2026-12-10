// Rule 2: no `git push` that can overwrite or delete remote history (rt-a798f62b6aa6).
// The old check read only --force, -f and --no-verify, so `git push origin +main` (a plus-sign refspec) went through:
// found by a worker. The parser of record and the owner's one-time grant live in
// system/scripts/force_push_grant.py, which the Claude hook imports; this module asks its `check` command, so Amp, the
// Claude plugin bridge and the hook decide the same way, and a worker holding a `Force-push grant:` from CoS may run
// exactly the push it names. When that script can't run, the local detection below refuses on its own (fails closed).
// Tests: force-push.test.ts (bun) and system/scripts/test_force_push_guard.py (the rule and the grant).
import { spawnSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import { join } from 'node:path'

// On the text with quotes, escapes and backticks removed, so `g''it p''ush` still reaches the check.
const mentionsPush = (cmd: string) => /push|mirror|hookspath|\s-e(?:n|c|\s|$)/i.test(cmd.replace(/["'`\\^]/g, ''))
const PREFIX_WORDS = new Set(['env', 'sudo', 'nohup', 'command', 'exec', 'time', '&', '.', '!', 'nice', 'doas', 'call',
  'xargs', 'builtin', 'winpty', 'noglob', 'stdbuf', 'timeout'])
const PREFIX_VALUE_OPTS = new Set(['-u', '--unset', '-C', '--chdir', '-S', '-g', '-n', '-s', '--signal', '-k',
  '--kill-after', '-a', '-d', '-E', '-I', '-L', '-P', '-i', '-o', '-e', '-f', '-h', '-p'])
const GIT_VALUE_OPTS =new Set(['-C', '-c', '--git-dir', '--work-tree', '--namespace', '--super-prefix', '--config-env',
  '--list-cmds'])
const PUSH_VALUE_OPTS = new Set(['--repo', '-o', '--push-option', '--receive-pack', '--exec'])
const DESTRUCTIVE_LONG = ['force', 'force-with-lease', 'mirror', 'delete', 'prune', 'no-verify']

/** Commands as token lists; quoted text stays one token without its quotes. Not a full shell parser. */
export function segments(cmd: string): string[][] {
  const out: string[][] = [[]]
  let token = ''
  let has = false
  let quote = ''
  const flush = () => {
    if (has) out[out.length - 1].push(token)
    token = ''
    has = false
  }
  for (let i = 0; i < cmd.length; i++) {
    const ch = cmd[i]
    if (quote) {
      if (ch === quote) quote = ''
      else token += ch
    } else if (ch === '"' || ch === "'") {
      quote = ch
      has = true
    } else if ((ch === '\\' || ch === '`') && (cmd[i + 1] === '\n' || (cmd[i + 1] === '\r' && cmd[i + 2] === '\n'))) {
      i += cmd[i + 1] === '\n' ? 1 : 2   // a Bash or PowerShell line continuation
    } else if (ch === '\\' && i + 1 < cmd.length && '+:-\'"\\ $`;&|(){}<>!#?~@,='.includes(cmd[i + 1])) {
      token += cmd[++i]                  // a Bash escape: `\+main` is `+main`
      has = true
    } else if (ch === '`' && i + 1 < cmd.length && !/\s/.test(cmd[i + 1]) && !cmd.slice(i + 1).split('\n')[0].includes('`')) {
      token += cmd[++i]                  // a PowerShell escape (no closing backtick on the line)
      has = true
    } else if (ch === '$' && cmd[i + 1] === "'") {
      token += '\u0000'                  // $'...' quoting: read as unknown
      has = true
    } else if ((ch === '{' && i + 1 < cmd.length && !/[\s;|&]/.test(cmd[i + 1])) || (ch === '}' && has)) {
      token += ch                        // brace expansion ({+main,}): read as unknown
      has = true
    } else if (';|&\n(){}`'.includes(ch)) {
      flush()
      out.push([])
    } else if (/\s/.test(ch)) {
      flush()
    } else {
      token += ch
      has = true
    }
  }
  flush()
  return out.filter(s => s.length)
}

const word = (t: string) => (t.split(/[\\/]/).pop() ?? '').toLowerCase().replace(/\.(?:exe|cmd|bat)$/, '')

/** Why one `git push` (its arguments after `push`) is destructive, or null. */
export function pushProblem(args: string[], config: string[] = []): string | null {
  const found: string[] = []
  const positional: string[] = []
  let repoOpt = false
  for (let i = 0; i < args.length; i++) {
    const a = args[i]
    if (a === '--') {
      positional.push(...args.slice(i + 1))
      break
    }
    if (!a.startsWith('-') || a === '-') {
      positional.push(a)
      continue
    }
    if (a.startsWith('--')) {
      const [rawName, ...rest] = a.slice(2).split('=')
      const name = rawName.toLowerCase()
      if (PUSH_VALUE_OPTS.has('--' + name) && !rest.length) {
        if (name === 'repo') repoOpt = true
        i++
        continue
      }
      if (name === 'repo') {
        repoOpt = true
        continue
      }
      if (name.startsWith('no-') && !'no-verify'.startsWith(name)) continue
      const hit = DESTRUCTIVE_LONG.find(full => full.startsWith(name))
      if (hit) found.push(`--${hit}`)
      continue
    }
    for (let k = 1; k < a.length; k++) {
      const ch = a[k]
      if (ch === 'f') found.push('-f')
      else if (ch === 'd') found.push('-d')
      else if (ch === 'o') {
        if (k === a.length - 1) i++
        break
      }
    }
  }
  for (const a of args) {
    if (/[\u0000{}]/.test(a) || a.startsWith('@')) found.push(`an unreadable argument ${a.replace(/\u0000/g, "$'")}`)
  }
  // A + anywhere: with --repo, git still reads the first positional as the repository.
  for (const spec of positional) if (spec.startsWith('+')) found.push(`+refspec ${spec}`)
  for (const spec of positional.slice(1)) {
    if (spec.startsWith(':') && spec.length > 1) found.push(`delete refspec ${spec}`)
  }  for (const item of config) {
    const [key, value = ''] = item.split(/=(.*)/s)
    if (/^remote\..+\.push$/i.test(key) && value.trim().startsWith('+')) found.push(`-c ${key}`)
    if (/^remote\..+\.mirror$/i.test(key)) found.push(`-c ${key}`)
    if (/^alias\./i.test(key) && /\bpush\b/.test(value)) found.push(`-c ${key}`)
  }
  return found.length ? [...new Set(found)].join(', ') : null
}

/** The local detection: every destructive `git push` in a command line, unwrapping shells, PowerShell and cmd /c. */
export function localForcePush(cmd: string, depth = 0): string | null {
  if (depth > 4) return null
  for (const inner of cmd.match(/\$\(([^()]*)\)/g) ?? []) {
    const hit = localForcePush(inner.slice(2, -1), depth + 1)
    if (hit) return hit
  }
  for (let seg of segments(cmd)) {
    let i = 0
    while (i < seg.length) {
      if (/^\w+=/.test(seg[i])) { i++; continue }
      const w = word(seg[i])
      if (!PREFIX_WORDS.has(w)) break
      i++
      // The prefix's own options (env -u HOME, nice -n 5, timeout -s KILL 60), so they never read as the command.
      while (i < seg.length && (seg[i].startsWith('-') || (w === 'timeout' && /^\d/.test(seg[i])))) {
        i += PREFIX_VALUE_OPTS.has(seg[i]) ? 2 : 1
      }
    }
    seg = seg.slice(i)
    if (!seg.length) continue
    const w = word(seg[0])
    const args = seg.slice(1)
    const lower = args.map(a => a.toLowerCase())
    let payload = ''
    if (['bash', 'sh', 'zsh', 'dash', 'ksh', 'fish'].includes(w)) {
      const k = lower.findIndex(t => /^-\w*c\w*$/.test(t))
      if (k >= 0 && k + 1 < args.length) payload = args[k + 1]
    } else if (w === 'pwsh' || w === 'powershell') {
      if (lower.some(t => ['-e', '-ec', '-enc', '-encodedcommand'].includes(t))) return 'an encoded PowerShell command'
      const k = lower.findIndex(t => ['-c', '-command', '-cmd'].includes(t))
      if (k >= 0) payload = args.slice(k + 1).join(' ')
    } else if (w === 'cmd') {
      const k = lower.findIndex(t => t === '/c' || t === '/k')
      if (k >= 0) payload = args.slice(k + 1).join(' ')
    } else if (['invoke-expression', 'iex', 'eval'].includes(w)) {
      payload = args.filter(a => !a.startsWith('-')).join(' ')
    }
    if (payload) {
      const hit = localForcePush(payload, depth + 1)
      if (hit) return hit
      continue
    }
    if (w !== 'git') continue
    const config: string[] = []
    let k = 0
    while (k < args.length && args[k].startsWith('-')) {
      const [name, ...rest] = args[k].split('=')
      if (GIT_VALUE_OPTS.has(name) && !rest.length) {
        if (name === '-c' && k + 1 < args.length) config.push(args[k + 1])
        k += 2
      } else {
        if (name === '-c') config.push(rest.join('='))
        k++
      }
    }
    if (k < args.length && args[k].toLowerCase() === 'push') {
      const hit = pushProblem(args.slice(k + 1), config)
      if (hit) return hit
    }
  }
  return null
}

const FIX = 'Ask the owner through ask-cos.sh; with their yes, CoS steers this task with a flush-left line ' +
  '`Force-push grant: <repo> <refs>: <the owner\'s words>` and dispatch.py writes a one-time, 30-minute grant for ' +
  'exactly that push.'

export type CheckRunner = (script: string, cmd: string, cwd: string) => { status: number | null, stdout: string }

const runPython: CheckRunner = (script, cmd, cwd) => {
  const run = spawnSync('python3', [script, 'check', '--cwd', cwd], {
    input: cmd, encoding: 'utf8', timeout: 15000, windowsHide: true,
  })
  return { status: run.status, stdout: run.stdout ?? '' }
}

/** The refusal for a destructive push with no matching owner grant, or null. */
export function forcePushViolation(cmd: string, cwd: string, repo: string, runner: CheckRunner = runPython): string | null {
  if (!mentionsPush(cmd)) return null
  const script = join(repo, 'system', 'scripts', 'force_push_grant.py')
  if (existsSync(script)) {
    try {
      const run = runner(script, cmd, cwd)
      if (run.status === 0 && run.stdout.trim()) {
        const result = JSON.parse(run.stdout.trim())
        if (typeof result?.destructive === 'boolean') {
          return result.destructive && result.allowed !== true
            ? `Blocked by switchboard-guardrails: ${String(result.reason || 'this `git push` can overwrite or delete remote history.')}`
            : null
        }
      }
    } catch {
      // fall through to the local detection
    }
  }
  const local = localForcePush(cmd)
  return local
    ? `Blocked by switchboard-guardrails: this \`git push\` can overwrite or delete remote history (${local}), and the ` +
      `grant check could not run. ${FIX}`
    : null
}

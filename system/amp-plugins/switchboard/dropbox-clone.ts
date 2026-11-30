// Rule 9f: no local `git clone` that puts hard links where Dropbox syncs.
// A plain local clone hard-links every git object; Dropbox cannot sync a hard-linked file and lists each
// one as "give Dropbox permission to access it". The check itself is rule 10 of
// .claude/hooks/switchboard-guardrails.py, so the two runtimes never drift: this module only pre-filters
// (no program starts unless the command, or a script it runs, mentions `git ... clone`) and then asks
// that hook. Any failure of the hook allows the command, like every other hook failure.
// Tests: dropbox-clone.test.ts (bun) and system/scripts/test_dropbox_hardlink_guard.py (the rule).
import { spawnSync } from 'node:child_process'
import { existsSync, readFileSync, statSync } from 'node:fs'
import { isAbsolute, join } from 'node:path'

const CLONE_RE = /\bgit\b[^\n]*\bclone\b/
const SCRIPT_RUNNER_RE = /^(?:python[\d.]*|py|bash|sh|node|bun|pwsh|powershell|deno)(?:\.exe)?$/i
const SCRIPT_EXT_RE = /\.(?:py|sh|js|mjs|cjs|ts|ps1)$/i

function scriptsRun(cmd: string, cwd: string): string[] {
  const found: string[] = []
  for (const segment of cmd.split(/&&|\|\||[;|\n]/)) {
    const tokens = (segment.match(/"[^"]*"|'[^']*'|\S+/g) ?? []).map(t => t.replace(/^["']|["']$/g, ''))
    while (tokens.length && /^\w+=/.test(tokens[0])) tokens.shift()
    if (!tokens.length || !SCRIPT_RUNNER_RE.test(tokens[0].split(/[\\/]/).pop() ?? '')) continue
    const script = tokens.slice(1).find(t => !t.startsWith('-'))
    if (script && SCRIPT_EXT_RE.test(script)) found.push(isAbsolute(script) ? script : join(cwd, script))
  }
  return found
}

/** True when the command, or a script file it runs, mentions a git clone. Cheap: no program starts. */
export function mentionsClone(cmd: string, cwd: string): boolean {
  if (CLONE_RE.test(cmd)) return true
  for (const path of scriptsRun(cmd, cwd)) {
    try {
      if (existsSync(path) && statSync(path).size < 2_000_000 && CLONE_RE.test(readFileSync(path, 'utf8'))) return true
    } catch {
      continue
    }
  }
  return false
}

/** The hook's refusal reason for a clone that hard-links into Dropbox, or null. */
export function dropboxCloneViolation(cmd: string, cwd: string, repo: string): string | null {
  if (!mentionsClone(cmd, cwd)) return null
  const hook = join(repo, '.claude', 'hooks', 'switchboard-guardrails.py')
  if (!existsSync(hook)) return null
  const payload = JSON.stringify({ tool_name: 'Bash', tool_input: { command: cmd }, cwd })
  const run = spawnSync('python3', [hook], { input: payload, encoding: 'utf8', timeout: 8000, windowsHide: true })
  if (run.status !== 0 || !run.stdout?.trim()) return null
  try {
    const spec = JSON.parse(run.stdout).hookSpecificOutput
    const reason: string = spec?.permissionDecisionReason ?? ''
    return spec?.permissionDecision === 'deny' && reason.includes('Dropbox') ? reason : null
  } catch {
    return null
  }
}

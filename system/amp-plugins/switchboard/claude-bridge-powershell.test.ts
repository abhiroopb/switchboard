import { expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

// rt-e53e98e5b7be: a guardrail probe found the guardrails held on the Bash tool only. The
// bridge listed PowerShell for the heartbeat alone, so no guardrail plugin loaded for it, and a worker's PowerShell
// launch went through unchecked. PowerShell now runs the plugins as a Bash call; a rule that would rewrite the command
// (Bash syntax) refuses the PowerShell call with the line to run on Bash. Runs the real bridge the way hooks.json does.

const BRIDGE = resolve(import.meta.dir, '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge.ts')
const PLUGINS = resolve(import.meta.dir, '..')
const HELPER = resolve(import.meta.dir, '../../scripts/switchboard-trash.py')
const SESSION = '0fd3afb0-4321-4abc-8def-0123456789ac'

async function preToolUse(tool: string, command: string, cwd = '/Users/someone/proj', extra: Record<string, string> = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'claude-bridge-ps-'))
  mkdirSync(join(dir, 'Development', 'switchboard'), { recursive: true })
  const base: Record<string, string> = {}
  for (const [k, v] of Object.entries(process.env)) {
    if (v === undefined || k.startsWith('SWITCHBOARD_') || k.startsWith('CMUX_')) continue
    base[k] = v
  }
  const proc = Bun.spawn(['bun', BRIDGE, 'pre-tool-use'], {
    stdin: new TextEncoder().encode(JSON.stringify({
      session_id: SESSION, transcript_path: join(dir, 'none.jsonl'), cwd,
      hook_event_name: 'PreToolUse', tool_name: tool, tool_input: { command, description: 'test' },
    })),
    stdout: 'pipe', stderr: 'pipe',
    env: {
      ...base, HOME: dir, SWITCHBOARD_AMP_PLUGINS_DIR: PLUGINS, SWITCHBOARD_BRIDGE_ONLY: 'switchboard-guardrails',
      SWITCHBOARD_TRASH_HELPER: HELPER, SWITCHBOARD_STATE_DIR: join(dir, 'state'),
      SWITCHBOARD_GUARDRAILS_WS_TITLE_OVERRIDE: '🔧 Switchboard Maintenance 2',
      SWITCHBOARD_WORKER_TASK_ID: 'rt-0123456789ac', CMUX_WORKSPACE_ID: 'WS-TEST', SWITCHBOARD_RM_GUARD_PLATFORM: 'darwin',
      SWITCHBOARD_TEST_SANDBOX: '1', ...extra,
    },
  })
  const out = await new Response(proc.stdout).text()
  await proc.exited
  return out.trim() ? JSON.parse(out).hookSpecificOutput ?? {} : {}
}

test('a rule that denies on Bash denies the same command on PowerShell', async () => {
  // Wrong impl (the gap): PowerShell in the heartbeat-only list, so the plugin never loads and this runs.
  // rt-a798f62b6aa6: a plus-sign refspec force-pushes too.
  for (const command of ['git push --force origin main', 'git push origin +main', 'git add -A']) {
    for (const tool of ['Bash', 'PowerShell']) {
      const hook = await preToolUse(tool, command)
      expect(hook.permissionDecision, `${tool}: ${command}`).toBe('deny')
    }
  }
}, 60_000)

test('a rewrite on PowerShell is refused with the line to run on Bash', async () => {
  // Bash gets the Recycle Bin rewrite; handing that Bash line to PowerShell would run the wrong syntax.
  const bash = await preToolUse('Bash', 'rm -rf /Users/someone/scratch-folder')
  expect(bash.permissionDecision).toBe('allow')
  expect(String(bash.updatedInput?.command)).toContain('switchboard-trash.py')
  const ps = await preToolUse('PowerShell', 'rm -rf /Users/someone/scratch-folder')
  expect(ps.permissionDecision).toBe('deny')
  expect(ps.permissionDecisionReason).toContain('Run it on the Bash tool')
  expect(ps.updatedInput).toBeUndefined()
}, 60_000)

test('an ordinary PowerShell command passes', async () => {
  for (const command of ['git status', 'Get-ChildItem -Name', 'python3 system/scripts/owner_time.py now']) {
    const hook = await preToolUse('PowerShell', command)
    expect(hook.permissionDecision, command).toBeUndefined()
  }
}, 60_000)

test('a PowerShell redirect to nul is left alone, the Git Bash one is still fixed', async () => {
  // Code review: the nul-redirect fix counted as a rewrite, so `git status 2>nul` was refused on PowerShell.
  const win = { SWITCHBOARD_RM_GUARD_PLATFORM: 'win32' }
  const ps = await preToolUse('PowerShell', 'git status 2>nul', 'C:/Users/someone/proj', win)
  expect(ps.permissionDecision).toBeUndefined()
  const bash = await preToolUse('Bash', 'git status 2>nul', 'C:/Users/someone/proj', win)
  expect(String(bash.updatedInput?.command ?? '')).toContain('/dev/null')
}, 60_000)

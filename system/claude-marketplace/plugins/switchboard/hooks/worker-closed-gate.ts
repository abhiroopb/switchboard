// The finished-worker guard, run from inside the bridge (port of macOS's worker-closed hook).
//
// hooks/worker-closed.py stops a worker tab whose task is already reported from acting on a late
// message (a sibling's note, a typed steer, a permission relay). On macOS it is its own hook on
// every PreToolUse and UserPromptSubmit. On a Windows machine each hook is four program starts
// (the Git Bash launcher, bash, a console host, the program), the cost the heartbeat gate removed
//, so the bridge checks the one cheap fact here, in process: is this worker's
// own ledger row terminal? Only then does it start the Python hook, which makes the whole
// decision (an adopting live row, the owner typing in the tab, the report-retry allow list) and
// stays the one place that decides. A live worker or a non-worker session starts nothing.
//
// Fails open, as the hook does: a missing ledger, a parse error, a timeout, or a crash lets the
// tool run. Kill switch: {"worker-closed.disabled": true} in ~/.claude/switchboard-plugin-config.json.
// Tests: system/amp-plugins/switchboard/worker-closed-gate.test.ts.

import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { spawnSync } from 'node:child_process'

export const KILL_SWITCH = 'worker-closed.disabled'
/** Same set as running-task-state.py TERMINAL_STATUSES and worker-closed.py TERMINAL. */
export const TERMINAL = new Set(['blocked', 'deferred', 'done', 'failed', 'cancelled'])
export const RUN_TIMEOUT_MS = 4_000
export const GATE_KINDS = new Set(['pre-tool-use', 'user-prompt-submit'])

type Env = Record<string, string | undefined>
type Runner = (cmd: string, args: string[], opts: Record<string, unknown>) => { status: number | null; stdout?: string | Buffer }

export function ledgerPath(repo: string, env: Env = process.env): string {
  return env.RUNNING_TASKS_FILE || join(repo, 'system', 'state', 'running-tasks.json')
}

/** True when the row with this id is terminal. Missing file, bad JSON, or no row: false. */
export function ownRowTerminal(path: string, taskId: string): boolean {
  try {
    const rows = (JSON.parse(readFileSync(path, 'utf8')) as { tasks?: unknown }).tasks
    if (!Array.isArray(rows)) return false
    const own = rows.find(r => r && typeof r === 'object' && (r as { id?: unknown }).id === taskId) as { status?: unknown } | undefined
    return Boolean(own) && TERMINAL.has(String(own?.status ?? ''))
  } catch {
    return false
  }
}

/**
 * The PreToolUse deny the hook printed, or null (allow). On user-prompt-submit the hook only
 * records a typed marker, so this returns null. Never throws.
 */
export function workerClosed(kind: string, input: Record<string, unknown>, config: Record<string, unknown>,
                             repo: string, script: string, env: Env = process.env,
                             run: Runner = spawnSync as unknown as Runner): Record<string, unknown> | null {
  try {
    const taskId = env.SWITCHBOARD_WORKER_TASK_ID ?? ''
    if (!GATE_KINDS.has(kind) || !taskId || config[KILL_SWITCH] === true) return null
    const ledger = ledgerPath(repo, env)
    if (!ownRowTerminal(ledger, taskId)) {
      if (!existsSync(ledger)) process.stderr.write(`[worker-closed] ledger not found at ${ledger}; the guard is off for ${taskId}\n`)
      return null
    }
    const proc = run(env.SWITCHBOARD_PYTHON || 'python3', [script, kind], {
      input: JSON.stringify(input), encoding: 'utf-8', timeout: RUN_TIMEOUT_MS, windowsHide: true,
      env: { ...env, SWITCHBOARD_REPO: repo, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
    })
    if (kind !== 'pre-tool-use' || proc.status !== 0) return null
    const lines = String(proc.stdout ?? '').trim().split('\n').filter(Boolean)
    if (!lines.length) return null
    const out = JSON.parse(lines[lines.length - 1]) as { hookSpecificOutput?: { permissionDecision?: unknown } }
    return out?.hookSpecificOutput?.permissionDecision === 'deny' ? out as Record<string, unknown> : null
  } catch {
    return null
  }
}

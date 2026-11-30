import { expect, test } from 'bun:test'
import { mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { ownRowTerminal, workerClosed } from '../../claude-marketplace/plugins/switchboard/hooks/worker-closed-gate'

// The finished-worker guard on Windows (port of macOS's worker-closed hook). The
// bridge checks the worker's own ledger row in process and starts worker-closed.py only when it
// is terminal. Wrong impls these tests catch: a gate that starts Python for a live worker or a
// non-worker session (four program starts per tool call on Windows), one that ignores
// the kill switch, one that drops the hook's deny, one that passes an allow or a garbled reply off
// as a deny, one that throws into the bridge, and one that never reaches the real hook.

const HOOK = resolve(import.meta.dir, '../../claude-marketplace/plugins/switchboard/hooks/worker-closed.py')
const BRIDGE = resolve(import.meta.dir, '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge.ts')

/** The real bridge on one PreToolUse, with no plugins and a scratch HOME, ledger and state. */
async function bridgeOut(dir: string, ledgerFile: string, tool: string): Promise<string> {
  const base: Record<string, string> = {}
  for (const [k, v] of Object.entries(process.env)) {
    if (v === undefined || k.startsWith('SWITCHBOARD_') || k.startsWith('CMUX_') || k.startsWith('WMUX')) continue
    base[k] = v
  }
  const proc = Bun.spawn(['bun', BRIDGE, 'pre-tool-use'], {
    stdin: new TextEncoder().encode(JSON.stringify({ session_id: 's-1', cwd: dir, hook_event_name: 'PreToolUse',
                                                     tool_name: tool, tool_input: { command: 'echo hi' } })),
    stdout: 'pipe', stderr: 'pipe',
    env: { ...base, HOME: dir, USERPROFILE: dir, SWITCHBOARD_REPO: dir, RUNNING_TASKS_FILE: ledgerFile, SWITCHBOARD_WORKER_TASK_ID: TASK,
           SWITCHBOARD_AMP_PLUGINS_DIR: join(dir, 'no-plugins'), SWITCHBOARD_PLUGIN_CONFIG: join(dir, 'cfg.json'),
           SWITCHBOARD_WORKER_CLOSED_DIR: join(dir, 'typed'), SWITCHBOARD_STATE_HOME: dir, SWITCHBOARD_TEST_SANDBOX: '1' },
  })
  await proc.exited
  return (await new Response(proc.stdout).text()).trim()
}
const TASK = 'rt-000000000205'
const DENY = { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: 'closed' } }

function ledger(rows: unknown[]): { dir: string; env: Record<string, string> } {
  const dir = mkdtempSync(join(tmpdir(), 'worker-closed-gate-'))
  const file = join(dir, 'running-tasks.json')
  writeFileSync(file, JSON.stringify({ tasks: rows }))
  return { dir, env: { RUNNING_TASKS_FILE: file, SWITCHBOARD_WORKER_TASK_ID: TASK } }
}

function counting(reply: { status: number | null; stdout?: string }) {
  const calls: { cmd: string; args: string[]; opts: Record<string, unknown> }[] = []
  const run = (cmd: string, args: string[], opts: Record<string, unknown>) => { calls.push({ cmd, args, opts }); return reply }
  return { calls, run }
}

const EDIT = { session_id: 's-1', tool_name: 'Edit', tool_input: {} }

test('ownRowTerminal reads only this task\'s row and fails closed to false', () => {
  const { dir, env } = ledger([{ id: TASK, status: 'done' }, { id: 'rt-other', status: 'active' }])
  expect(ownRowTerminal(env.RUNNING_TASKS_FILE, TASK)).toBe(true)
  expect(ownRowTerminal(env.RUNNING_TASKS_FILE, 'rt-other')).toBe(false)
  expect(ownRowTerminal(env.RUNNING_TASKS_FILE, 'rt-missing')).toBe(false)
  expect(ownRowTerminal(join(dir, 'nope.json'), TASK)).toBe(false)
  writeFileSync(env.RUNNING_TASKS_FILE, '{not json')
  expect(ownRowTerminal(env.RUNNING_TASKS_FILE, TASK)).toBe(false)
  for (const status of ['blocked', 'deferred', 'failed', 'cancelled']) {
    writeFileSync(env.RUNNING_TASKS_FILE, JSON.stringify({ tasks: [{ id: TASK, status }] }))
    expect(ownRowTerminal(env.RUNNING_TASKS_FILE, TASK)).toBe(true)
  }
})

test('a live worker, a non-worker, the kill switch and other events start nothing', () => {
  const live = ledger([{ id: TASK, status: 'active' }])
  const { calls, run } = counting({ status: 0, stdout: JSON.stringify(DENY) })
  expect(workerClosed('pre-tool-use', EDIT, {}, '/repo', HOOK, live.env, run)).toBeNull()
  const closed = ledger([{ id: TASK, status: 'done' }])
  expect(workerClosed('pre-tool-use', EDIT, {}, '/repo', HOOK, { ...closed.env, SWITCHBOARD_WORKER_TASK_ID: '' }, run)).toBeNull()
  expect(workerClosed('pre-tool-use', EDIT, { 'worker-closed.disabled': true }, '/repo', HOOK, closed.env, run)).toBeNull()
  for (const kind of ['post-tool-use', 'stop', 'session-start']) {
    expect(workerClosed(kind, EDIT, {}, '/repo', HOOK, closed.env, run)).toBeNull()
  }
  expect(calls.length).toBe(0)
})

test('a closed row starts the hook once with the event and input, and passes its deny through', () => {
  const { env } = ledger([{ id: TASK, status: 'done' }])
  const { calls, run } = counting({ status: 0, stdout: `noise\n${JSON.stringify(DENY)}\n` })
  expect(workerClosed('pre-tool-use', EDIT, {}, '/repo', HOOK, env, run)).toEqual(DENY)
  expect(calls.length).toBe(1)
  expect(calls[0].args).toEqual([HOOK, 'pre-tool-use'])
  expect(JSON.parse(String(calls[0].opts.input))).toEqual(EDIT)
  expect((calls[0].opts.env as Record<string, string>).SWITCHBOARD_REPO).toBe('/repo')
  expect(calls[0].opts.windowsHide).toBe(true)
})

test('an allow, a failure, garbage, or a prompt event is never a deny', () => {
  const { env } = ledger([{ id: TASK, status: 'done' }])
  for (const reply of [{ status: 0, stdout: '' }, { status: 1, stdout: JSON.stringify(DENY) }, { status: null, stdout: '' },
                       { status: 0, stdout: '{"hookSpecificOutput":{"permissionDecision":"allow"}}' }, { status: 0, stdout: 'not json' }]) {
    expect(workerClosed('pre-tool-use', EDIT, {}, '/repo', HOOK, env, counting(reply).run)).toBeNull()
  }
  const prompt = counting({ status: 0, stdout: JSON.stringify(DENY) })
  expect(workerClosed('user-prompt-submit', { session_id: 's-1', prompt: 'hi' }, {}, '/repo', HOOK, env, prompt.run)).toBeNull()
  expect(prompt.calls.length).toBe(1)   // it still runs, to record the owner's typed marker
  const thrower = () => { throw new Error('spawn failed') }
  expect(workerClosed('pre-tool-use', EDIT, {}, '/repo', HOOK, env, thrower)).toBeNull()
})

test('the real bridge denies a closed worker before any fast path, and lets a live one through', async () => {
  const closed = ledger([{ id: TASK, status: 'done', session_id: 's-1', finished_at: '2026-01-02T10:00:00Z' }])
  for (const tool of ['Edit', 'PowerShell', 'Agent']) {
    const out = await bridgeOut(closed.dir, closed.env.RUNNING_TASKS_FILE, tool)
    expect(JSON.parse(out.split('\n').pop() || '{}').hookSpecificOutput?.permissionDecision).toBe('deny')
  }
  const live = ledger([{ id: TASK, status: 'active', session_id: 's-1' }])
  expect(await bridgeOut(live.dir, live.env.RUNNING_TASKS_FILE, 'Edit')).not.toContain('deny')
}, 60_000)

test('end to end with the real hook: a closed worker is denied an Edit, a read is not asked about', () => {
  const { dir, env } = ledger([{ id: TASK, status: 'done', session_id: 's-1', workspace_ref: 'workspace:9', finished_at: '2026-01-02T10:00:00Z' }])
  const full = { ...process.env, ...env, SWITCHBOARD_PLUGIN_CONFIG: join(dir, 'cfg.json'), SWITCHBOARD_WORKER_CLOSED_DIR: join(dir, 'typed'),
                 SWITCHBOARD_STATE_HOME: dir, SWITCHBOARD_TEST_SANDBOX: '1' }
  const out = workerClosed('pre-tool-use', EDIT, {}, dir, HOOK, full)
  expect((out?.hookSpecificOutput as Record<string, unknown>)?.permissionDecision).toBe('deny')
  expect(String((out?.hookSpecificOutput as Record<string, unknown>)?.permissionDecisionReason)).toContain(TASK)
  // The retry runs from the repo the gate names (SWITCHBOARD_REPO), so its relative script path is trusted.
  const retry = { session_id: 's-1', tool_name: 'Bash', cwd: dir, tool_input: { command: `bash system/scripts/report-to-cos.sh --task-id ${TASK} --status done 'x'` } }
  expect(workerClosed('pre-tool-use', retry, {}, dir, HOOK, full)).toBeNull()
  // The same retry from a folder a message names is denied.
  const elsewhere = { ...retry, cwd: join(dir, 'elsewhere') }
  expect((workerClosed('pre-tool-use', elsewhere, {}, dir, HOOK, full)?.hookSpecificOutput as Record<string, unknown>)?.permissionDecision).toBe('deny')
  // PowerShell reaches the gate too (bridge matcher) and is denied.
  const ps = { session_id: 's-1', tool_name: 'PowerShell', tool_input: { command: 'Remove-Item x' } }
  expect((workerClosed('pre-tool-use', ps, {}, dir, HOOK, full)?.hookSpecificOutput as Record<string, unknown>)?.permissionDecision).toBe('deny')
})

import { expect, test } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, utimesSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { heartbeatBody, heartbeatPlan, stampPath } from '../../claude-marketplace/plugins/switchboard/hooks/heartbeat-gate'

// rt-000000000202: cmux-heartbeat.py was its own hook on every tool call. On the
// Windows laptop each hook is four programs (Git Bash launcher, bash, a console host, the
// program), and the heartbeat sends at most once per 90 s, so almost every one of those starts
// did nothing. The bridge now checks the stamps in-process and starts the script only when a
// send is due. Wrong impls these tests catch: a gate that starts the script on a throttled call
// (no saving), one that never starts it (⚡ goes dark on macOS), a stop or prompt that leaves
// the throttle in place (a Stop-hook continuation waits 90 s), a send for the interactive tools,
// a heartbeat that swallows or delays the guardrail decision, and a body that carries the
// tool's output to cmux.

const BRIDGE = resolve(import.meta.dir, '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge.ts')
const PLUGINS = resolve(import.meta.dir, '..')
const SESSION = '5ab637ef-7e83-4aa9-95f7-097e8d160bb4'
const NOW = Date.now()

function sandbox() {
  const dir = mkdtempSync(join(tmpdir(), 'heartbeat-gate-'))
  const stamps = join(dir, 'stamps')
  mkdirSync(stamps, { recursive: true })
  const cmuxEnv = { CMUX_SURFACE_ID: 'SURFACE-1', SWITCHBOARD_CMUX_HEARTBEAT_DIR: stamps, CLAUDE_CONFIG_DIR: join(dir, 'claude') }
  return { dir, stamps, cmuxEnv }
}

function age(path: string, seconds: number) {
  writeFileSync(path, '')
  const t = (NOW - seconds * 1000) / 1000
  utimesSync(path, t, t)
}

test('a tool call in a cmux pane runs the script only when the stamp is old', () => {
  const { cmuxEnv } = sandbox()
  const input = { session_id: SESSION, tool_name: 'Bash' }
  expect(heartbeatPlan('pre-tool-use', input, {}, cmuxEnv, NOW)).toEqual({ action: 'run', reason: 'due', arg: 'pre-tool-use' })
  expect(heartbeatPlan('post-tool-use', { ...input, tool_name: 'Read' }, {}, cmuxEnv, NOW).action).toBe('run')
  age(stampPath(SESSION, cmuxEnv), 10)
  expect(heartbeatPlan('pre-tool-use', input, {}, cmuxEnv, NOW)).toEqual({ action: 'skip', reason: 'throttled' })
  expect(heartbeatPlan('post-tool-use', input, {}, cmuxEnv, NOW).reason).toBe('throttled')
  age(stampPath(SESSION, cmuxEnv), 91)
  expect(heartbeatPlan('pre-tool-use', input, {}, cmuxEnv, NOW).action).toBe('run')
})

test('a failed send backs off for 30 s', () => {
  const { cmuxEnv } = sandbox()
  age(`${stampPath(SESSION, cmuxEnv)}.fail`, 5)
  expect(heartbeatPlan('pre-tool-use', { session_id: SESSION, tool_name: 'Bash' }, {}, cmuxEnv, NOW).reason).toBe('backoff')
  age(`${stampPath(SESSION, cmuxEnv)}.fail`, 31)
  expect(heartbeatPlan('pre-tool-use', { session_id: SESSION, tool_name: 'Bash' }, {}, cmuxEnv, NOW).action).toBe('run')
})

test('turn edges clear the throttle in a cmux pane and start nothing', () => {
  const { cmuxEnv } = sandbox()
  for (const kind of ['user-prompt-submit', 'stop'] as const) {
    expect(heartbeatPlan(kind, { session_id: SESSION }, {}, cmuxEnv, NOW).action).toBe('clear')
  }
  expect(heartbeatPlan('session-start', { session_id: SESSION }, {}, cmuxEnv, NOW).action).toBe('skip')
})

test('skips: kill switch, no session, outside cmux, interactive tools, hooks disabled', () => {
  const { cmuxEnv } = sandbox()
  const input = { session_id: SESSION, tool_name: 'Bash' }
  expect(heartbeatPlan('pre-tool-use', input, { 'cmux-heartbeat.disabled': true }, cmuxEnv, NOW).reason).toBe('disabled')
  expect(heartbeatPlan('pre-tool-use', { tool_name: 'Bash' }, {}, cmuxEnv, NOW).reason).toBe('no-session')
  expect(heartbeatPlan('pre-tool-use', input, {}, { SWITCHBOARD_CMUX_HEARTBEAT_DIR: cmuxEnv.SWITCHBOARD_CMUX_HEARTBEAT_DIR }, NOW).reason).toBe('not-cmux')
  for (const tool of ['AskUserQuestion', 'ExitPlanMode', 'EnterPlanMode']) {
    expect(heartbeatPlan('pre-tool-use', { session_id: SESSION, tool_name: tool }, {}, cmuxEnv, NOW).reason).toBe('interactive-tool')
  }
  expect(heartbeatPlan('pre-tool-use', input, {}, { ...cmuxEnv, CMUX_CLAUDE_HOOKS_DISABLED: '1' }, NOW).reason).toBe('not-cmux')
})

test('a wmux-only pane defers to wmux hooks when they are installed, else runs turn edges and due calls', () => {
  const { dir, stamps } = sandbox()
  const claude = join(dir, 'claude')
  mkdirSync(claude, { recursive: true })
  const env = { WMUX: '1', WMUX_SURFACE_ID: 'S1', SWITCHBOARD_CMUX_HEARTBEAT_DIR: stamps, CLAUDE_CONFIG_DIR: claude }
  writeFileSync(join(claude, 'settings.json'), JSON.stringify({ hooks: { PreToolUse: [{ hooks: [{ command: 'node wmux-hook.js' }] }] } }))
  expect(heartbeatPlan('pre-tool-use', { session_id: SESSION, tool_name: 'Bash' }, {}, env, NOW).reason).toBe('wmux-hooks')
  expect(heartbeatPlan('stop', { session_id: SESSION }, {}, env, NOW).reason).toBe('wmux-hooks')
  writeFileSync(join(claude, 'settings.json'), '{}')
  expect(heartbeatPlan('stop', { session_id: SESSION }, {}, env, NOW)).toEqual({ action: 'run', reason: 'turn-edge', arg: 'stop' })
  expect(heartbeatPlan('user-prompt-submit', { session_id: SESSION }, {}, env, NOW).arg).toBe('user-prompt-submit')
  expect(heartbeatPlan('pre-tool-use', { session_id: SESSION, tool_name: 'Bash' }, {}, env, NOW).action).toBe('run')
})

test('the resent body is a PreToolUse without the tool output', () => {
  const body = heartbeatBody({ session_id: SESSION, tool_name: 'Read', tool_input: { file_path: 'a' }, tool_response: 'x'.repeat(10_000), hook_event_name: 'PostToolUse' })
  expect(body).toEqual({ session_id: SESSION, tool_name: 'Read', tool_input: { file_path: 'a' }, hook_event_name: 'PreToolUse' })
})

// ── End to end: the real bridge, the real cmux-heartbeat.py, a fake cmux ───────────

const FAKE_CMUX = `import json, os, sys
from pathlib import Path
d = Path(os.environ["FAKE_CMUX_DIR"])
with (d / "calls.jsonl").open("a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read(), "pid": os.environ.get("CMUX_CLAUDE_PID")}) + "\\n")
print("{}")
`

function bridgeEnv(dir: string, stamps: string): Record<string, string> {
  const base: Record<string, string> = {}
  for (const [k, v] of Object.entries(process.env)) {
    if (v === undefined || k.startsWith('SWITCHBOARD_') || k.startsWith('CMUX_') || k.startsWith('WMUX')) continue
    base[k] = v
  }
  const script = join(dir, 'fake_cmux.py')
  writeFileSync(script, FAKE_CMUX)
  let bin = join(dir, 'cmux')
  if (process.platform === 'win32') {
    bin = join(dir, 'fakecmux.cmd')
    writeFileSync(bin, `@python "${script}" %*\r\n`)
  } else {
    writeFileSync(bin, `#!/bin/sh\nexec python3 "${script}" "$@"\n`, { mode: 0o755 })
  }
  return {
    ...base, HOME: dir, USERPROFILE: dir, CLAUDE_CONFIG_DIR: join(dir, 'claude'),
    SWITCHBOARD_TEST_SANDBOX: '1', SWITCHBOARD_AMP_PLUGINS_DIR: PLUGINS, SWITCHBOARD_STATE_DIR: join(dir, 'state'),
    SWITCHBOARD_REPO: 'C:/Users/someone/Development/switchboard', SWITCHBOARD_PLUGIN_CONFIG: join(dir, 'config.json'),
    CMUX_SURFACE_ID: 'SURFACE-1', CMUX_CLAUDE_HOOK_CMUX_BIN: bin, CMUX_CLAUDE_PID: '4242',
    FAKE_CMUX_DIR: dir, SWITCHBOARD_CMUX_HEARTBEAT_DIR: stamps,
  }
}

async function runBridge(kind: string, body: Record<string, unknown>, env: Record<string, string>) {
  const proc = Bun.spawn(['bun', BRIDGE, kind], {
    stdin: new TextEncoder().encode(JSON.stringify({ session_id: SESSION, cwd: env.HOME, transcript_path: join(env.HOME, 'none.jsonl'), ...body })),
    stdout: 'pipe', stderr: 'pipe', env,
  })
  const killer = setTimeout(() => proc.kill(), 25_000)
  const [stdout, stderr, code] = await Promise.all([new Response(proc.stdout).text(), new Response(proc.stderr).text(), proc.exited])
  clearTimeout(killer)
  return { stdout, stderr, code }
}

function calls(dir: string): Array<{ argv: string[]; stdin: string; pid: string }> {
  const path = join(dir, 'calls.jsonl')
  return existsSync(path) ? readFileSync(path, 'utf8').trim().split('\n').filter(Boolean).map(l => JSON.parse(l)) : []
}

test('the bridge sends one heartbeat per window, clears it at a turn edge, and keeps the guardrail decision', async () => {
  const { dir, stamps } = sandbox()
  const env = bridgeEnv(dir, stamps)

  // A guarded command: the deny still comes back while the heartbeat is sent.
  const first = await runBridge('pre-tool-use', { hook_event_name: 'PreToolUse', tool_name: 'Bash', tool_input: { command: 'git add -A' } }, env)
  expect(first.code).toBe(0)
  const decision = JSON.parse(first.stdout.trim().split('\n').pop() ?? '{}')
  expect(decision.hookSpecificOutput?.permissionDecision).toBe('deny')
  let sent = calls(dir)
  expect(sent.length).toBe(1)
  expect(sent[0].argv.slice(-4)).toEqual(['hooks', 'enqueue', 'claude', 'pre-tool-use'])
  const resent = JSON.parse(sent[0].stdin)
  expect(resent.hook_event_name).toBe('PreToolUse')
  expect(resent.session_id).toBe(SESSION)
  expect(sent[0].pid).toBe('4242')

  // Throttled: neither side of the next calls starts the script.
  await runBridge('post-tool-use', { hook_event_name: 'PostToolUse', tool_name: 'Read', tool_input: { file_path: 'x' }, tool_response: 'big' }, env)
  await runBridge('pre-tool-use', { hook_event_name: 'PreToolUse', tool_name: 'Bash', tool_input: { command: 'echo hi' } }, env)
  expect(calls(dir).length).toBe(1)

  // Stop clears the throttle, so a Stop-hook continuation's first tool call sends at once.
  await runBridge('stop', { hook_event_name: 'Stop' }, env)
  expect(existsSync(stampPath(SESSION, env))).toBe(false)
  await runBridge('post-tool-use', { hook_event_name: 'PostToolUse', tool_name: 'Read', tool_input: { file_path: 'x' }, tool_response: 'big' }, env)
  sent = calls(dir)
  expect(sent.length).toBe(2)
  expect(JSON.parse(sent[1].stdin).tool_response).toBeUndefined()
}, 120_000)

test('the kill switch stops the bridge heartbeat', async () => {
  const { dir, stamps } = sandbox()
  const env = bridgeEnv(dir, stamps)
  writeFileSync(env.SWITCHBOARD_PLUGIN_CONFIG, JSON.stringify({ 'cmux-heartbeat.disabled': true }))
  await runBridge('pre-tool-use', { hook_event_name: 'PreToolUse', tool_name: 'Bash', tool_input: { command: 'echo hi' } }, env)
  expect(calls(dir).length).toBe(0)
}, 60_000)

// ── Review fixes (rt-000000000202, code reviewer) ───────────────────────────────

const HOOKS = resolve(import.meta.dir, '../../claude-marketplace/plugins/switchboard/hooks/hooks.json')

test('waiting and long-running tools reach the PreToolUse bridge, so a long wait keeps its heartbeat', async () => {
  const { HEARTBEAT_ONLY_PRE_TOOLS } = await import('../../claude-marketplace/plugins/switchboard/hooks/amp-bridge')
  const pre = JSON.parse(readFileSync(HOOKS, 'utf8')).hooks.PreToolUse as Array<{ matcher?: string; hooks: Array<{ command: string }> }>
  const bridged = (tool: string) => pre.some(g => g.hooks.some(h => h.command.includes('amp-bridge.ts')) && new RegExp(`^(?:${g.matcher ?? '.*'})$`).test(tool))
  for (const tool of ['Monitor', 'TaskOutput', 'BashOutput', 'Task', 'Agent', 'WebFetch', 'WebSearch', 'Bash', 'Edit', 'Write', 'mcp__x__y']) {
    expect(bridged(tool)).toBe(true)
  }
  for (const tool of HEARTBEAT_ONLY_PRE_TOOLS) expect(bridged(tool)).toBe(true)
})

test('a Monitor call sends the heartbeat with no plugin decision on stdout', async () => {
  const { dir, stamps } = sandbox()
  const env = bridgeEnv(dir, stamps)
  const out = await runBridge('pre-tool-use', { hook_event_name: 'PreToolUse', tool_name: 'Monitor', tool_input: { command: 'until false; do sleep 60; done' } }, env)
  expect(out.code).toBe(0)
  expect(out.stdout.trim()).toBe('')
  expect(calls(dir).length).toBe(1)
}, 60_000)

test('the heartbeat still runs with the bridge kill switch on', async () => {
  const { dir, stamps } = sandbox()
  const env = bridgeEnv(dir, stamps)
  writeFileSync(env.SWITCHBOARD_PLUGIN_CONFIG, JSON.stringify({ 'switchboard-bridge.disabled': true }))
  const out = await runBridge('pre-tool-use', { hook_event_name: 'PreToolUse', tool_name: 'Bash', tool_input: { command: 'git add -A' } }, env)
  expect(out.stdout.trim()).toBe('')
  expect(calls(dir).length).toBe(1)
}, 60_000)

test('the gate and the script share one stamp folder even when TMPDIR differs', async () => {
  const { dir, stamps } = sandbox()
  const env = bridgeEnv(dir, stamps)
  delete (env as Record<string, string | undefined>).SWITCHBOARD_CMUX_HEARTBEAT_DIR
  env.TMPDIR = join(dir, 'other-tmp')
  mkdirSync(env.TMPDIR, { recursive: true })
  const session = `gate-tmpdir-${Date.now()}`
  await runBridge('pre-tool-use', { session_id: session, hook_event_name: 'PreToolUse', tool_name: 'Bash', tool_input: { command: 'echo hi' } }, env)
  const stamp = stampPath(session, env)
  expect(existsSync(stamp)).toBe(true)
  // The next call is throttled: the gate reads the stamp the script wrote.
  await runBridge('pre-tool-use', { session_id: session, hook_event_name: 'PreToolUse', tool_name: 'Bash', tool_input: { command: 'echo hi' } }, env)
  expect(calls(dir).length).toBe(1)
  const { unlinkSync } = await import('node:fs')
  try { unlinkSync(stamp) } catch { /* already gone */ }
}, 60_000)

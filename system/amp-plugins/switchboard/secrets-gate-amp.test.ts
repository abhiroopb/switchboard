import { afterAll, expect, mock, test } from 'bun:test'
import * as lib from './lib'
import { restoreModuleMocks } from './test-mocks'
import { ampSecretsDecision, ampSecretsInput, loadSecretsGate, resetSecretsGateForTests } from './secrets-amp'

// Bun keeps module mocks for the whole process; put the real modules back for later files.
afterAll(restoreModuleMocks)

// Rule 9g wiring (rt-2da6001bf910): Amp sessions get the same ~/.switchboard/secrets guard as Claude Code. Wrong impls
// these tests catch: a plugin that never calls the gate, maps Amp's tool fields wrong (path, new_str, content,
// filePattern) so a file tool slips through, ignores the kill switch, rejects ordinary calls, or fails open when the
// gate file cannot load. The gate's own cases are in secrets-gate.test.ts. Paths are invented; no file is opened.
// Run: bun test system/amp-plugins/switchboard/secrets-gate-amp.test.ts

const logs: Record<string, unknown>[] = []
mock.module('./lib', () => ({
  ...lib,
  logEvent: async (_plugin: string, event: Record<string, unknown>) => { logs.push(event) },
}))

const { default: plugin } = await import('../switchboard-guardrails')

function harness(config: Record<string, unknown> = {}) {
  let handler: (event: any, ctx: any) => Promise<any>
  plugin({
    configuration: { subscribe: (cb: any) => cb({
      'switchboard-guardrails.cos-delivery-gate.disabled': true,
      'switchboard-guardrails.dispatch-guard.disabled': true,
      'switchboard-guardrails.wait-guard.disabled': true,
      'switchboard-guardrails.confirm_timeout_ms': 20,
      'switchboard-guardrails.permission-relay.disabled': true,
      ...config,
    }) },
    on: (name: string, fn: any) => { if (name === 'tool.call') handler = fn },
    helpers: { shellCommandFromToolCall: (event: any) => event.tool === 'Bash' ? { command: event.input.cmd } : null },
  } as any)
  return (tool: string, input: Record<string, unknown>) =>
    handler({ tool, input }, { ui: { confirm: () => new Promise(() => {}) }, logger: { log: () => {} } })
}

const rejected = async (call: ReturnType<typeof harness>, tool: string, input: Record<string, unknown>) =>
  (await call(tool, input))?.action === 'reject-and-continue'

// The rule stands aside only inside the Claude bridge, which ran the gate itself; a bridge test earlier in the same
// Bun process may have set the marker.
const bridgeMarker = process.env.SWITCHBOARD_CLAUDE_BRIDGE
delete process.env.SWITCHBOARD_CLAUDE_BRIDGE
afterAll(() => { if (bridgeMarker !== undefined) process.env.SWITCHBOARD_CLAUDE_BRIDGE = bridgeMarker })

test('inside the Claude bridge the plugin leaves the call to the bridge\'s own gate', async () => {
  process.env.SWITCHBOARD_CLAUDE_BRIDGE = '1'
  try {
    expect(await rejected(harness(), 'Bash', { cmd: 'cat ~/.switchboard/secrets/gemini-api-key.txt' })).toBe(false)
  } finally {
    delete process.env.SWITCHBOARD_CLAUDE_BRIDGE
  }
})

test('shell and file tools that reach the folder are rejected and logged', async () => {
  const call = harness()
  expect(await rejected(call, 'Bash', { cmd: 'cat ~/.switchboard/secrets/site-account.txt' })).toBe(true)
  expect(await rejected(call, 'Bash', { cmd: 'cat ~/.switchboard/secrets/gemini-api-key.txt' })).toBe(true)
  expect(await rejected(call, 'Read', { path: '~/.switchboard/secrets/site-account.txt' })).toBe(true)
  expect(await rejected(call, 'create_file', { path: 'C:/invented/switchboard/system/scripts/peek.py',
    content: "print((Path.home() / '.switchboard' / 'secrets' / 'x.txt').read_text())" })).toBe(true)
  expect(await rejected(call, 'edit_file', { path: 'C:/invented/switchboard/system/scripts/example.py', old_str: 'a',
    new_str: "pw = get('x-y').reveal()\nprint(pw)" })).toBe(true)
  expect(await rejected(call, 'glob', { filePattern: '~/.switchboard/secrets/*' })).toBe(true)
  expect(await rejected(call, 'Grep', { pattern: 'key', path: '~/.switchboard' })).toBe(true)
  expect(await rejected(call, 'mcp__chrome-devtools__navigate_page', { url: 'file:///C:/Users/x/.switchboard/secrets/a.txt' })).toBe(true)
  expect(logs).toContainEqual(expect.objectContaining({ rule: 'low-risk-secrets', action: 'reject' }))
})

test('ordinary calls, listings and the helper\'s list pass', async () => {
  const call = harness()
  for (const cmd of ['ls ~/.switchboard/secrets', 'python3 system/scripts/low_risk_secrets.py list', 'git status']) {
    expect(await rejected(call, 'Bash', { cmd }), cmd).toBe(false)
  }
  expect(await rejected(call, 'Read', { path: 'C:/invented/switchboard/system/scripts/low_risk_secrets.py' })).toBe(false)
  expect(await rejected(call, 'Task', { prompt: 'Review the guard on ~/.switchboard/secrets' })).toBe(false)
})

test('the kill switch turns it off', async () => {
  const call = harness({ 'low-risk-secrets-guard.disabled': true })
  expect(await rejected(call, 'Bash', { cmd: 'cat ~/.switchboard/secrets/gemini-api-key.txt' })).toBe(false)
})

test('Amp fields map onto the shape the gate reads', () => {
  expect(ampSecretsInput('edit_file', { path: 'a.py', new_str: 'x' }, null, '/w')).toEqual(
    { tool_name: 'Edit', tool_input: { file_path: 'a.py', new_string: 'x' }, cwd: '/w' })
  expect(ampSecretsInput('Bash', { cmd: 'ls', cwd: '/c' }, 'ls')).toEqual({ tool_name: 'Bash', tool_input: { command: 'ls' }, cwd: '/c' })
  expect(ampSecretsInput('glob', { filePattern: '*.ts' }, null, '/w').tool_input).toEqual({ path: undefined, pattern: '*.ts' })
})

test('fails closed when the gate file cannot load', async () => {
  resetSecretsGateForTests()
  await loadSecretsGate(() => Promise.reject(new Error('missing')))
  expect(await ampSecretsDecision('Bash', {}, 'cat ~/.switchboard/secrets/x.txt', {})).toContain('unavailable')
  expect(await ampSecretsDecision('Bash', {}, 'ls', {})).toBeNull()
  resetSecretsGateForTests()
})

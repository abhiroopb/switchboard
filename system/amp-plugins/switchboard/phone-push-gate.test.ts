import { expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { pendingFile, phonePushAudit } from '../../claude-marketplace/plugins/switchboard/hooks/phone-push-gate'

// rt-000000000203: the CoS phone push. surface-context.py cues CoS to call
// PushNotification; at Stop the bridge checks the cue was acted on. Wrong impls these tests
// catch: a gate that starts Python on every turn of every session (one program per turn on
// a Windows machine), one that runs for a worker, one that ignores the kill switch, one that
// throws into the hook, and a bridge that drops the block decision so an ignored cue is lost.

const BRIDGE = resolve(import.meta.dir, '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge.ts')
const REPO = resolve(import.meta.dir, '../../..')
const SESSION = 'b7c1d2e3-0000-4000-8000-000000000001'

function scratch(): { dir: string; env: Record<string, string> } {
  const dir = mkdtempSync(join(tmpdir(), 'phone-push-gate-'))
  return { dir, env: { SWITCHBOARD_PHONE_PUSH_STATE_DIR: join(dir, 'state') } }
}

function cue(dir: string, message: string): void {
  const file = pendingFile(REPO, SESSION, { SWITCHBOARD_PHONE_PUSH_STATE_DIR: join(dir, 'state') })
  mkdirSync(join(dir, 'state', 'pending'), { recursive: true })
  writeFileSync(file, JSON.stringify([{ id: 'pp-1', message, cued_at: '2026-11-16T22:00:00Z', kind: 'done', task: 'rt-x', forced: false }]))
}

test('no pending cue: nothing starts', () => {
  const { dir, env } = scratch()
  let calls = 0
  const run = () => { calls++; return { status: 0, stdout: '{}' } }
  const out = phonePushAudit(REPO, { session_id: SESSION, transcript_path: join(dir, 't.jsonl') }, {}, env, run)
  expect(out).toEqual({ ran: false })
  expect(calls).toBe(0)
})

test('a pending cue runs the audit once and passes a block through', () => {
  const { dir, env } = scratch()
  cue(dir, 'Switchboard Maintenance done: built it')
  const seen: string[][] = []
  const run = (_cmd: string, args: string[]) => { seen.push(args); return { status: 0, stdout: '{"pending": 1, "repeat": "Call PushNotification now"}\n' } }
  const out = phonePushAudit(REPO, { session_id: SESSION, transcript_path: join(dir, 't.jsonl'), stop_hook_active: true }, {}, env, run)
  expect(out).toEqual({ ran: true, block: 'Call PushNotification now' })
  expect(seen[0]).toContain('audit')
  expect(seen[0]).toContain('--stop-hook-active')
})

test('workers, the kill switch, a failed run, and bad output never block', () => {
  const { dir, env } = scratch()
  cue(dir, 'x')
  const input = { session_id: SESSION, transcript_path: join(dir, 't.jsonl') }
  const ok = () => ({ status: 0, stdout: '{"repeat": "b"}' })
  expect(phonePushAudit(REPO, input, {}, { ...env, SWITCHBOARD_WORKER_ID: 'w-1' }, ok)).toEqual({ ran: false })
  expect(phonePushAudit(REPO, input, { 'phone-push.disabled': true }, env, ok)).toEqual({ ran: false })
  expect(phonePushAudit(REPO, input, {}, env, () => ({ status: 1, stdout: '' }))).toEqual({ ran: true })
  expect(phonePushAudit(REPO, input, {}, env, () => ({ status: 0, stdout: 'not json' }))).toEqual({ ran: false })
  expect(phonePushAudit(REPO, input, {}, env, () => { throw new Error('spawn failed') })).toEqual({ ran: false })
})

test('the bridge Stop step emits the block for an ignored cue (real script)', () => {
  const { dir, env } = scratch()
  cue(dir, 'Switchboard Maintenance done: built it')
  const transcript = join(dir, 't.jsonl')
  writeFileSync(transcript, JSON.stringify({ type: 'assistant', timestamp: '2026-11-16T22:00:10Z',
    message: { content: [{ type: 'text', text: 'Presented the report.' }] } }) + '\n')
  const childEnv: Record<string, string> = {}
  for (const [k, v] of Object.entries(process.env)) if (v !== undefined && !k.startsWith('SWITCHBOARD_WORKER') && !k.startsWith('CMUX')) childEnv[k] = v
  // No plugins load (an empty plugin folder), so the Stop step runs only the phone push check:
  // the real task-liveness and workspace-report handlers never see this fake session.
  mkdirSync(join(dir, 'no-plugins'))
  Object.assign(childEnv, env, { SWITCHBOARD_TEST_SANDBOX: '1', SWITCHBOARD_PHONE_PUSH_NOW: '2026-11-16T22:01:00Z',
    SWITCHBOARD_REPO: REPO, SWITCHBOARD_ROOT: REPO, SWITCHBOARD_AMP_PLUGINS_DIR: join(dir, 'no-plugins'),
    SWITCHBOARD_PLUGIN_CONFIG: join(dir, 'config.json'), SWITCHBOARD_CMUX_HEARTBEAT_DIR: join(dir, 'hb'), TURN_WAIT_DISABLED: '1' })
  const proc = Bun.spawnSync(['bun', BRIDGE, 'stop'], {
    stdin: Buffer.from(JSON.stringify({ session_id: SESSION, transcript_path: transcript, stop_hook_active: false, cwd: dir })),
    env: childEnv, cwd: dir,
  })
  const out = proc.stdout.toString().trim().split('\n').filter(Boolean).pop() ?? '{}'
  const parsed = JSON.parse(out)
  expect(parsed).toMatchObject({ decision: 'block' })
  expect(parsed.reason).toContain('Switchboard Maintenance done: built it')
}, 60_000)

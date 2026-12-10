import { expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { readTranscript, readTranscriptTail, runHandlersUntilDeadline, stopEvent, transcriptMessages, transcriptSource } from '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge'

// Hook 3 (rt-14078b3b29aa): "UserPromptSubmit hook [command hook 3] timed out after
// 20s" in CoS. The bridge read and parsed the whole 116 MB CoS transcript on every hook and had
// no overall bound on its plugin handlers. It now reads the tail and stops waiting on handlers
// at SWITCHBOARD_BRIDGE_PROMPT_DEADLINE_MS.

const BRIDGE = resolve(import.meta.dir, '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge.ts')

function row(type: 'user' | 'assistant', text: string, uuid: string) {
  return JSON.stringify({ type, uuid, message: { content: [{ type: 'text', text }] } })
}

function longTranscript(dir: string, fillerRows: number, tail: number): string {
  const lines: string[] = [row('user', 'the seed prompt', 'seed')]
  const blob = 'x'.repeat(2_000)
  for (let i = 0; i < fillerRows; i++) {
    lines.push(JSON.stringify({ type: 'user', uuid: `tr-${i}`, message: { content: [{ type: 'tool_result', content: blob }] } }))
    lines.push(row('assistant', `filler reply ${i}`, `fa-${i}`))
  }
  for (let i = 0; i < tail; i++) {
    lines.push(row('user', `prompt ${i}`, `u-${i}`))
    lines.push(row('assistant', `reply ${i}`, `a-${i}`))
  }
  const path = join(dir, 'session.jsonl')
  writeFileSync(path, lines.join('\n') + '\n')
  return path
}

const last = <T>(items: T[], n: number) => items.slice(Math.max(items.length - n, 0))

test('the tail answers end reads and matches a full parse', () => {
  const dir = mkdtempSync(join(tmpdir(), 'bridge-tail-'))
  const path = longTranscript(dir, 400, 25)
  const full = readTranscript(path)
  const tail = readTranscriptTail(path, 16 * 1024)
  expect(tail.complete).toBe(false)
  expect(tail.messages.length).toBeLessThan(full.length)
  for (const role of ['user', 'assistant'] as const) {
    expect(last(tail.messages.filter(m => m.role === role), 20)).toEqual(last(full.filter(m => m.role === role), 20))
  }
  expect(tail.messages.at(-1)).toEqual(full.at(-1)!)
})

test('messages() reads the whole file only when the tail cannot answer', () => {
  const dir = mkdtempSync(join(tmpdir(), 'bridge-tail-'))
  const path = longTranscript(dir, 400, 25)
  const full = readTranscript(path)
  const reads = { full: 0 }
  const counted = () => {
    const src = transcriptSource(path, 16 * 1024)
    const loadFull = src.full
    src.full = () => { reads.full++; return loadFull() }
    return src
  }
  const near = counted()
  expect(transcriptMessages(near, { roles: ['user'], limit: 20 })).toEqual(last(full.filter(m => m.role === 'user'), 20))
  expect(reads.full).toBe(0)
  // From the start, or further back than the tail holds: the whole file, read once.
  const far = counted()
  expect(transcriptMessages(far, { roles: ['user'], from: 'start', limit: 1 })[0].id).toBe('seed')
  expect(transcriptMessages(far, { roles: ['user'], offset: 20, limit: 20 })).toEqual(full.filter(m => m.role === 'user').slice(-40, -20))
  expect(reads.full).toBeGreaterThan(0)
  expect(far.full()).toBe(far.full())   // parsed once, then cached
})

test('a worker-shaped transcript (one prompt, a long turn) is read once, never re-read in growing windows', () => {
  const dir = mkdtempSync(join(tmpdir(), 'bridge-tail-'))
  const path = longTranscript(dir, 3000, 0)   // only the seed prompt, then about 6 MB of tool rows
  const full = readTranscript(path)
  const src = transcriptSource(path, 64 * 1024)
  // The stop event needs the turn since the last prompt: the tail has none, so the whole file once.
  expect(src.sinceLastPrompt()).toEqual(full)
  const event = stopEvent(src.sinceLastPrompt(), {}, 's', { id: 's', title: '' }) as { messages?: unknown[] }
  expect(JSON.stringify(event)).toContain('the seed prompt')
  // A recent-assistant read stays on the tail.
  expect(transcriptMessages(src, { roles: ['assistant'], limit: 5 })).toEqual(last(full.filter(m => m.role === 'assistant'), 5))
})

test('a short transcript is read whole, a missing one is empty, and nothing is read until asked', () => {
  const dir = mkdtempSync(join(tmpdir(), 'bridge-tail-'))
  const path = longTranscript(dir, 2, 2)
  expect(readTranscriptTail(path)).toEqual({ messages: readTranscript(path), complete: true })
  expect(readTranscriptTail(join(dir, 'missing.jsonl'))).toEqual({ messages: [], complete: true })
  const lazy = transcriptSource(join(dir, 'later.jsonl'))
  writeFileSync(join(dir, 'later.jsonl'), row('user', 'written after the source was made', 'late') + '\n')
  expect(lazy.tail().messages.map(m => m.id)).toEqual(['late'])
})

test('runHandlersUntilDeadline keeps results ready before the deadline and leaves a hung handler behind', async () => {
  const started = Date.now()
  const handlers = [
    { fn: () => ({ message: { content: 'ready' } }) },
    { fn: () => new Promise(() => {}) },
    { fn: () => ({ message: { content: 'never reached' } }) },
  ]
  const out = await runHandlersUntilDeadline(handlers, {}, {}, 'user-prompt-submit', Date.now() + 300)
  expect(out.timedOut).toBe(true)
  expect(out.results).toEqual([{ message: { content: 'ready' } }])
  expect(Date.now() - started).toBeLessThan(2_000)
})

test('a user-prompt-submit hook whose plugin never answers exits at the deadline with the context it has', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'bridge-deadline-'))
  const plugins = join(dir, 'plugins')
  mkdirSync(plugins)
  writeFileSync(join(plugins, 'auto-pilot-router.ts'),
    "export default function (amp: any) { amp.on('agent.start', async () => ({ message: { content: 'early context' } })) }\n")
  writeFileSync(join(plugins, 'switchboard-guardrails.ts'),
    "export default function (amp: any) { amp.on('agent.start', () => new Promise(() => {})) }\n")
  const base: Record<string, string> = {}
  for (const [k, v] of Object.entries(process.env)) {
    if (v === undefined || k.startsWith('SWITCHBOARD_') || k.startsWith('CMUX_') || k.startsWith('WMUX')) continue
    base[k] = v
  }
  const started = performance.now()
  const proc = Bun.spawn(['bun', BRIDGE, 'user-prompt-submit'], {
    stdin: new TextEncoder().encode(JSON.stringify({
      session_id: 'deadline-test', transcript_path: join(dir, 'none.jsonl'), cwd: dir,
      hook_event_name: 'UserPromptSubmit', prompt: 'hello',
    })),
    stdout: 'pipe', stderr: 'pipe',
    env: {
      ...base, HOME: dir, USERPROFILE: dir, SWITCHBOARD_AMP_PLUGINS_DIR: plugins, SWITCHBOARD_STATE_DIR: join(dir, 'state'),
      SWITCHBOARD_REPO: dir, SWITCHBOARD_TEST_SANDBOX: '1', SWITCHBOARD_BRIDGE_PROMPT_DEADLINE_MS: '1500',
      SWITCHBOARD_BRIDGE_ONLY: 'auto-pilot-router,switchboard-guardrails',
    },
  })
  const killer = setTimeout(() => proc.kill(), 20_000)
  const out = await new Response(proc.stdout).text()
  const err = await new Response(proc.stderr).text()
  const code = await proc.exited
  clearTimeout(killer)
  const ms = performance.now() - started
  expect(code).toBe(0)
  expect(ms).toBeLessThan(8_000)   // 1.5 s deadline plus a cold Bun start and the bounded heartbeat
  expect(err).toContain('deadline in switchboard-guardrails')
  const hook = JSON.parse(out.trim().split('\n').pop()!)
  expect(hook.hookSpecificOutput.additionalContext).toContain('early context')
}, 30_000)

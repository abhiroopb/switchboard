// The cmux / wmux heartbeat, run from inside the bridge.
//
// hooks/cmux-heartbeat.py used to be its own hook on every PreToolUse, UserPromptSubmit,
// and Stop. On a Windows machine each hook is four programs (the Git Bash launcher,
// bash, a console host, the program), so it cost four program starts on every tool
// call, although it sends at most once per 90 s per session and exits at once
// otherwise. The bridge already runs on those events, so it now checks the same
// stamp files in-process and starts the Python heartbeat only when a send is due. A
// throttled tool call starts nothing.
//
// The Python script stays the one place that sends: it re-checks every rule, retries,
// and writes the stamps. This file mirrors only its cheap checks (kill switch, cmux or
// wmux pane, interactive tools, the 90 s stamp, the 30 s failure backoff) so the
// decision to start it matches its own. Tests: system/amp-plugins/switchboard/heartbeat-gate.test.ts.

import { existsSync, readFileSync, statSync, unlinkSync } from 'node:fs'
import { spawn } from 'node:child_process'
import { join } from 'node:path'
import { tmpdir, homedir } from 'node:os'

export const THROTTLE_SECONDS = 90
export const FAIL_BACKOFF_SECONDS = 30
export const KILL_SWITCH = 'cmux-heartbeat.disabled'
const SKIP_TOOLS = new Set(['AskUserQuestion', 'ExitPlanMode', 'EnterPlanMode'])
/** The script's own send budget is 3 s; this bounds a stuck start. */
export const RUN_TIMEOUT_MS = 4_500

type Env = Record<string, string | undefined>
export type HeartbeatKind = 'pre-tool-use' | 'post-tool-use' | 'user-prompt-submit' | 'stop' | 'session-start'

export interface HeartbeatPlan {
  /** run: start the script with `arg`; clear: delete this session's stamps; skip: nothing to do. */
  action: 'run' | 'clear' | 'skip'
  reason: string
  arg?: 'pre-tool-use' | 'user-prompt-submit' | 'stop'
}

export function stateDir(env: Env = process.env): string {
  return env.SWITCHBOARD_CMUX_HEARTBEAT_DIR || join(tmpdir(), 'switchboard-cmux-heartbeat')
}

/** Same name as cmux-heartbeat.py stamp_path(). */
export function stampPath(sessionId: string, env: Env = process.env): string {
  return join(stateDir(env), sessionId.replace(/[^A-Za-z0-9_.-]/g, '_') || 'unknown')
}

function youngerThan(path: string, seconds: number, nowMs: number): boolean {
  try { return nowMs - statSync(path).mtimeMs < seconds * 1000 } catch { return false }
}

function inCmux(env: Env): boolean {
  return Boolean(env.CMUX_SURFACE_ID) && env.CMUX_CLAUDE_HOOKS_DISABLED !== '1'
}

function inWmux(env: Env): boolean {
  return env.WMUX === '1' && Boolean(env.WMUX_SURFACE_ID) && env.CMUX_CLAUDE_HOOKS_DISABLED !== '1'
}

/** wmux's own Claude hooks report run state, so the wmux-only branch has nothing to add. */
export function wmuxHooksInstalled(env: Env = process.env): boolean {
  const base = env.CLAUDE_CONFIG_DIR || join(env.HOME || env.USERPROFILE || homedir(), '.claude')
  try { return readFileSync(join(base, 'settings.json'), 'utf8').includes('wmux-hook') } catch { return false }
}

/** What the heartbeat needs for this hook event. Pure apart from reading stamp times and settings.json. */
export function heartbeatPlan(kind: HeartbeatKind, input: { session_id?: unknown; tool_name?: unknown },
  config: Record<string, unknown>, env: Env = process.env, nowMs: number = Date.now()): HeartbeatPlan {
  if (config[KILL_SWITCH] === true) return { action: 'skip', reason: 'disabled' }
  const sessionId = String(input.session_id ?? '')
  if (!sessionId) return { action: 'skip', reason: 'no-session' }
  if (kind === 'session-start') return { action: 'skip', reason: 'event' }
  const toolEvent = kind === 'pre-tool-use' || kind === 'post-tool-use'
  const tool = String(input.tool_name ?? '')
  const stamp = stampPath(sessionId, env)
  const due = (): HeartbeatPlan => {
    if (youngerThan(stamp, THROTTLE_SECONDS, nowMs)) return { action: 'skip', reason: 'throttled' }
    if (youngerThan(`${stamp}.fail`, FAIL_BACKOFF_SECONDS, nowMs)) return { action: 'skip', reason: 'backoff' }
    return { action: 'run', reason: 'due', arg: 'pre-tool-use' }
  }

  if (inWmux(env) && !inCmux(env)) {
    if (wmuxHooksInstalled(env)) return { action: 'skip', reason: 'wmux-hooks' }
    if (!toolEvent) return { action: 'run', reason: 'turn-edge', arg: kind as 'user-prompt-submit' | 'stop' }
    if (SKIP_TOOLS.has(tool)) return { action: 'skip', reason: 'interactive-tool' }
    return due()
  }
  if (!toolEvent) return { action: 'clear', reason: 'turn-edge' }
  if (!inCmux(env)) return { action: 'skip', reason: 'not-cmux' }
  if (SKIP_TOOLS.has(tool)) return { action: 'skip', reason: 'interactive-tool' }
  return due()
}

export function clearStamps(sessionId: string, env: Env = process.env): void {
  const stamp = stampPath(sessionId, env)
  for (const path of [stamp, `${stamp}.fail`]) {
    try { if (existsSync(path)) unlinkSync(path) } catch { /* never fail a hook */ }
  }
}

/** The event body the script resends: the hook payload as PreToolUse, without the tool's output. */
export function heartbeatBody(input: Record<string, unknown>): Record<string, unknown> {
  const { tool_response: _dropped, ...rest } = input
  return { ...rest, hook_event_name: 'PreToolUse' }
}

/**
 * Start cmux-heartbeat.py and wait for it, bounded. Resolves to the exit code, or null when it
 * could not start or ran past the bound. Never rejects: a heartbeat must never break a tool call.
 */
export function runHeartbeat(script: string, arg: string, body: Record<string, unknown>,
  env: Env = process.env, timeoutMs: number = RUN_TIMEOUT_MS): Promise<number | null> {
  return new Promise(resolvePromise => {
    let settled = false
    const done = (code: number | null) => { if (!settled) { settled = true; resolvePromise(code) } }
    try {
      const python = env.SWITCHBOARD_PYTHON || 'python3'
      const child = spawn(python, [script, arg], {
        // cmux attributes the event to the Claude process: the script would otherwise
        // take its own parent, which is now this bridge rather than Claude's hook shell.
        // One stamp folder for both sides: on Windows Bun's tmpdir() ignores TMPDIR and Python's reads it.
        env: { ...env, CMUX_CLAUDE_PID: env.CMUX_CLAUDE_PID || String(process.ppid), SWITCHBOARD_CMUX_HEARTBEAT_DIR: stateDir(env) },
        stdio: ['pipe', 'ignore', 'pipe'], windowsHide: true,
      })
      const timer = setTimeout(() => { try { child.kill() } catch { /* gone */ } done(null) }, timeoutMs)
      child.stderr?.on('data', chunk => { process.stderr.write(chunk) })
      child.on('error', () => { clearTimeout(timer); done(null) })
      child.on('exit', code => { clearTimeout(timer); done(code) })
      child.stdin?.on('error', () => { /* child exited before reading */ })
      child.stdin?.end(JSON.stringify(body))
    } catch {
      done(null)
    }
  })
}

/** The bridge's entry point: decide, then clear stamps or run the script. Resolves to the plan taken. */
export async function heartbeat(kind: HeartbeatKind, input: Record<string, unknown>, config: Record<string, unknown>,
  script: string, env: Env = process.env): Promise<HeartbeatPlan> {
  let plan: HeartbeatPlan
  try { plan = heartbeatPlan(kind, input, config, env) } catch { return { action: 'skip', reason: 'error' } }
  if (env.SWITCHBOARD_CMUX_HEARTBEAT_DEBUG) process.stderr.write(`[cmux-heartbeat] bridge ${kind}: ${plan.action} (${plan.reason})\n`)
  if (plan.action === 'clear') clearStamps(String(input.session_id), env)
  if (plan.action === 'run' && plan.arg) await runHeartbeat(script, plan.arg, heartbeatBody(input), env)
  return plan
}

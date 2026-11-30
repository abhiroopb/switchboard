// The CoS phone push missed-push check, run from the bridge's Stop step.
//
// surface-context.py tells CoS to call PushNotification when a callback should reach the
// owner's phone (system/scripts/cos_phone_push.py cue) and saves the cue under
// .state/phone-push/pending/<session>.json. At Stop this module checks for that file with
// one stat call, so every other session and every turn with no cue starts no program. When
// the file is there it runs `cos_phone_push.py audit`, which reads the turn's
// PushNotification result from the transcript, logs a missed push, and may ask for one Stop
// block that repeats a cue CoS ignored. Kill switch: {"phone-push.disabled": true} in
// ~/.claude/switchboard-plugin-config.json, or SWITCHBOARD_PHONE_PUSH=off (the script's own switch).
// Tests: system/amp-plugins/switchboard/phone-push-gate.test.ts.

import { existsSync } from 'node:fs'
import { join } from 'node:path'
import { spawnSync } from 'node:child_process'

export const KILL_SWITCH = 'phone-push.disabled'
export const AUDIT_TIMEOUT_MS = 8_000

type Env = Record<string, string | undefined>
type Runner = (cmd: string, args: string[], opts: Record<string, unknown>) => { status: number | null; stdout?: string | Buffer }

export function pendingFile(repo: string, sessionId: string, env: Env = process.env): string {
  const dir = env.SWITCHBOARD_PHONE_PUSH_STATE_DIR || join(repo, '.state', 'phone-push')
  return join(dir, 'pending', `${sessionId.replace(/[^A-Za-z0-9_.-]/g, '_') || 'unknown'}.json`)
}

export interface AuditOutcome {
  ran: boolean
  block?: string
}

/** Settle this session's phone push cue, if it has one. Never throws. */
export function phonePushAudit(repo: string, input: Record<string, unknown>, config: Record<string, unknown>,
                               env: Env = process.env, run: Runner = spawnSync as unknown as Runner): AuditOutcome {
  try {
    if (config[KILL_SWITCH] === true || env.SWITCHBOARD_WORKER_ID) return { ran: false }
    const sessionId = String(input.session_id ?? '')
    const transcript = String(input.transcript_path ?? '')
    if (!sessionId || !transcript || !existsSync(pendingFile(repo, sessionId, env))) return { ran: false }
    const args = [join(repo, 'system', 'scripts', 'cos_phone_push.py'), 'audit', '--session-id', sessionId,
                  '--transcript-path', transcript]
    if (input.stop_hook_active === true) args.push('--stop-hook-active')
    const proc = run(env.SWITCHBOARD_PYTHON || 'python3', args, {
      cwd: repo, encoding: 'utf-8', timeout: AUDIT_TIMEOUT_MS, windowsHide: true,
      env: { ...env, SWITCHBOARD_PHONE_PUSH_ROOT: repo },
    })
    if (env.SWITCHBOARD_BRIDGE_DEBUG) process.stderr.write(`[phone-push] audit status=${proc.status} out=${String(proc.stdout ?? "").trim()} err=${String((proc as { stderr?: unknown }).stderr ?? "").slice(-300)}
`)
    if (proc.status !== 0) return { ran: true }
    const lines = String(proc.stdout ?? '').trim().split('\n')
    const parsed = JSON.parse(lines[lines.length - 1] || '{}') as { repeat?: unknown }
    const block = typeof parsed.repeat === 'string' && parsed.repeat.trim() ? parsed.repeat.trim() : undefined
    return block ? { ran: true, block } : { ran: true }
  } catch {
    return { ran: false }
  }
}

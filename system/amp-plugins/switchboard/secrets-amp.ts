// The ~/.switchboard/secrets guard for Amp (rt-2da6001bf910): switchboard-guardrails.ts rule 9g.
//
// Claude Code runs hooks/secrets-gate.ts from its bridge on every PreToolUse. Amp had no guard at all, only the
// written rule. This maps an Amp tool call onto the Claude Code shape the gate reads (Bash, Read, Edit, Write, Grep,
// Glob) and runs the same function, so both runtimes refuse the same calls with the same reasons.
//
// Loaded on demand, from the tracked source next to this folder. Fails closed: when the gate file cannot load, a
// call that names the store or the folder is refused. Kill switch ({{OWNER_FIRST}}'s): `low-risk-secrets-guard.disabled` in the
// Amp plugin configuration, the same key the Claude bridge reads.
// Tests: system/amp-plugins/switchboard/secrets-gate-amp.test.ts.

type GateFn = (kind: string, input: Record<string, unknown>, config: Record<string, unknown>, repo?: string) =>
  Record<string, unknown> | null

const FALLBACK_RE = /low[-_]risk[-_]passwords|(?:\.switchboard|switchboard~\d+)\W{0,8}secrets/i
// Amp tools whose input is text for another agent or a list, not an action on a file.
const TEXT_ONLY = new Set(['Task', 'oracle', 'librarian', 'create_thread', 'send_thread_message', 'todo_write',
  'todo_read', 'read_thread', 'find_thread', 'web_search', 'skill'])

let loading: Promise<GateFn> | null = null

function fallbackGate(_kind: string, input: Record<string, unknown>): Record<string, unknown> | null {
  if (!FALLBACK_RE.test(JSON.stringify(input.tool_input ?? {}).replace(/\\\\/g, '\\'))) return null
  return { hookSpecificOutput: { permissionDecision: 'deny', permissionDecisionReason:
    '[switchboard] low-risk password guard unavailable, so a call that names ~/.switchboard/secrets is refused. Scripts use ' +
    'low_risk_secrets.get() (system/scripts/low_risk_secrets.py).' } }
}

/** The gate function; a test may pass a loader that fails to check the fallback. */
export function loadSecretsGate(load: () => Promise<{ secretsGate: unknown }> =
  () => import('../../claude-marketplace/plugins/switchboard/hooks/secrets-gate')): Promise<GateFn> {
  loading ??= load().then(m => m.secretsGate as GateFn).catch(() => fallbackGate)
  return loading
}

export function resetSecretsGateForTests(): void {
  loading = null
}

function text(...values: unknown[]): string | undefined {
  const found = values.find(v => typeof v === 'string')
  return found as string | undefined
}

/** An Amp tool call in the Claude Code shape hooks/secrets-gate.ts reads. */
export function ampSecretsInput(tool: string, input: Record<string, unknown>, shellCommand: string | null,
                                fallbackCwd = process.cwd()): Record<string, unknown> {
  const cwd = text(input.workdir, input.cwd) ?? fallbackCwd
  if (shellCommand !== null) return { tool_name: 'Bash', tool_input: { command: shellCommand }, cwd }
  const path = text(input.path, input.file_path)
  if (TEXT_ONLY.has(tool)) return { tool_name: 'Agent', tool_input: input, cwd }
  switch (tool) {
    case 'Read': case 'read_file': case 'look_at':
      return { tool_name: 'Read', tool_input: { file_path: path }, cwd }
    case 'edit_file': case 'undo_edit': case 'format_file':
      return { tool_name: 'Edit', tool_input: { file_path: path, new_string: text(input.new_str, input.new_string) ?? '' }, cwd }
    case 'create_file':
      return { tool_name: 'Write', tool_input: { file_path: path, content: text(input.content) ?? '' }, cwd }
    case 'Grep': case 'grep':
      return { tool_name: 'Grep', tool_input: { path, pattern: input.pattern, glob: input.glob }, cwd }
    case 'glob': case 'Glob':
      return { tool_name: 'Glob', tool_input: { path, pattern: text(input.filePattern, input.pattern) }, cwd }
    default:
      return { tool_name: tool, tool_input: input, cwd }
  }
}

/** The refusal message for an Amp tool call that would reach ~/.switchboard/secrets, or null. Never throws. */
export async function ampSecretsDecision(tool: string, input: Record<string, unknown>, shellCommand: string | null,
                                         config: Record<string, unknown>): Promise<string | null> {
  let mapped: Record<string, unknown> = { tool_name: tool, tool_input: input }
  try {
    mapped = ampSecretsInput(tool, input, shellCommand)
    const verdict = (await loadSecretsGate())('pre-tool-use', mapped, config)
    const out = (verdict?.hookSpecificOutput ?? {}) as Record<string, unknown>
    return out.permissionDecision === 'deny' ? String(out.permissionDecisionReason ?? 'refused') : null
  } catch (e) {
    const verdict = fallbackGate('pre-tool-use', mapped)
    return verdict ? `[switchboard] low-risk password guard could not check this call (${(e as Error)?.message ?? e}).` : null
  }
}

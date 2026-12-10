import { expect, test } from 'bun:test'
import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { cosMemoryProjects, gatedBashWriteTargets, isCosAllowlistedPath, isDispatchInvocation } from '../switchboard-guardrails'
import { HOME, SWITCHBOARD_REPO } from './lib'
import { slashPath } from './rm-guard'

// rt-7ba64c748b09: overnight, the CoS tab sat on
// one dialog. The CoS delivery gate asked about CoS's own restart snapshot
// (`cat > local/cos-pending-after-restart.md <<'EOF'`), so every callback, report and worker
// question waited behind it. Over the week before, every prompt CoS raised came from this gate, on
// CoS's own state (that snapshot, local/cos-held-briefs/, its auto-memory) or on
// `timeout 115 bash system/scripts/router-dispatch.sh --steer … '<owner text with > in it>'`.

const REPO = slashPath(SWITCHBOARD_REPO)
const BRIDGE = resolve(import.meta.dir, '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge.ts')
const PLUGINS = resolve(import.meta.dir, '..')
const FAKE_REPO = 'C:/Users/someone/Development/switchboard'

test('CoS restart snapshot and held briefs are orchestration paths', () => {
  expect(isCosAllowlistedPath(`${REPO}/local/cos-pending-after-restart.md`)).toBe(true)
  expect(isCosAllowlistedPath('local/cos-pending-after-restart.md')).toBe(true)
  expect(isCosAllowlistedPath(`${REPO}/local/cos-held-briefs/rt-bfe145a3dde1.txt`)).toBe(true)
})

test('other local/ files and deliverables still hit the gate', () => {
  expect(isCosAllowlistedPath(`${REPO}/local/machines/example-machine.env`)).toBe(false)
  expect(isCosAllowlistedPath(`${REPO}/local/cos-held-briefs/nested/x.txt`)).toBe(false)
  expect(isCosAllowlistedPath(`${REPO}/local/cos-pending-after-restart.md.bak`)).toBe(false)
  expect(isCosAllowlistedPath(`${REPO}/projects/x/draft.md`)).toBe(false)
  expect(isCosAllowlistedPath(`${REPO}/workstreams/x/CONTEXT.md`)).toBe(false)
})

test('CoS auto-memory notes are orchestration paths; the rest of ~/.claude is not', () => {
  const home = slashPath(HOME)
  const [own, parent] = cosMemoryProjects()
  for (const project of [own, parent]) {
    expect(isCosAllowlistedPath(`${home}/.claude/projects/${project}/memory/note.md`)).toBe(true)
    expect(isCosAllowlistedPath(`${home}/.claude/projects/${project}/memory/MEMORY.md`)).toBe(true)
    expect(isCosAllowlistedPath(`${home}/.claude/projects/${project}/memory/sub/x.md`)).toBe(false)
    expect(isCosAllowlistedPath(`${home}/.claude/projects/${project}/memory/x.sh`)).toBe(false)
  }
  expect(isCosAllowlistedPath(`${home}/.claude/settings.json`)).toBe(false)
  // another project's memory is not CoS's (code review, rt-43b1d857027f)
  expect(isCosAllowlistedPath(`${home}/.claude/projects/C--Users-x-Somewhere-Else/memory/MEMORY.md`)).toBe(false)
})

test('the CoS memory projects follow Claude Code folder naming', () => {
  expect(cosMemoryProjects('C:/Users/someone/Development/switchboard'))
    .toEqual(['c--users-someone-development-switchboard', 'c--users-someone-development'])
  expect(cosMemoryProjects('/Users/someone/Development/switchboard')).toEqual(['-users-someone-development-switchboard', '-users-someone-development'])
  expect(cosMemoryProjects('C:/switchboard')).toEqual(['c--switchboard'])
})

test('the overnight heredoc no longer has a gated target', () => {
  const cmd = `cd ${REPO} && cat > local/cos-pending-after-restart.md <<'EOF'\n# CoS restart snapshot\n- a > b\nEOF\necho ok`
  expect(gatedBashWriteTargets(cmd)).toEqual([])
})

test('router-dispatch.sh under timeout counts as the dispatch handoff', () => {
  const steer = `cd ${REPO} && timeout 115 bash system/scripts/router-dispatch.sh --origin cos --steer rt-6f6d62de2a3f '{{OWNER_FIRST}}: "I'"'"'d do 1 > 2" so'`
  expect(isDispatchInvocation(steer)).toBe(true)
  expect(isDispatchInvocation('timeout -k 5 60 bash system/scripts/router-dispatch.sh --origin cos "x"')).toBe(true)
  expect(isDispatchInvocation('timeout 60 bash system/scripts/cos-ack.sh --origin cos --rule "a:drop:b"')).toBe(false)
  expect(isDispatchInvocation('timeout 60 bash /tmp/x/router-dispatch.sh --origin cos "x"')).toBe(false)
  expect(isDispatchInvocation('bash system/scripts/router-dispatch.sh --origin cos "x"')).toBe(true)
})

test('a quoted mention of the dispatch script is still not a handoff', () => {
  expect(isDispatchInvocation(`echo 'timeout 5 bash router-dispatch.sh' > projects/x/draft.md`)).toBe(false)
  expect(isDispatchInvocation('timeout 115 bash system/scripts/other.sh > projects/x/draft.md')).toBe(false)
})

async function preToolUse(tool: string, input: Record<string, unknown>, title: string) {
  const dir = mkdtempSync(join(tmpdir(), 'cos-gate-stall-'))
  const base: Record<string, string> = {}
  for (const [k, v] of Object.entries(process.env)) {
    if (v === undefined || k.startsWith('SWITCHBOARD_') || k.startsWith('CMUX_') || k.startsWith('WMUX')) continue
    base[k] = v
  }
  const proc = Bun.spawn(['bun', BRIDGE, 'pre-tool-use'], {
    stdin: new TextEncoder().encode(JSON.stringify({
      session_id: 'cos-gate-stall-test', transcript_path: join(dir, 'none.jsonl'), cwd: FAKE_REPO,
      hook_event_name: 'PreToolUse', tool_name: tool, tool_input: input,
    })),
    stdout: 'pipe', stderr: 'pipe',
    env: {
      ...base, HOME: dir, USERPROFILE: dir, SWITCHBOARD_AMP_PLUGINS_DIR: PLUGINS, SWITCHBOARD_STATE_DIR: join(dir, 'state'),
      SWITCHBOARD_REPO: FAKE_REPO, SWITCHBOARD_ROOT: FAKE_REPO, SWITCHBOARD_GUARDRAILS_WS_TITLE_OVERRIDE: title, SWITCHBOARD_TEST_SANDBOX: '1',
    },
  })
  const killer = setTimeout(() => proc.kill(), 20_000)
  const out = await new Response(proc.stdout).text()
  await proc.exited
  clearTimeout(killer)
  return out.trim() ? JSON.parse(out.trim().split('\n').pop()!).hookSpecificOutput ?? {} : {}
}

test('bridge: the overnight CoS snapshot write raises no prompt', async () => {
  const hook = await preToolUse('Bash', {
    command: `cd ${FAKE_REPO} && cat > local/cos-pending-after-restart.md <<'EOF'\n# snapshot\nEOF\necho ok`,
    description: 'test',
  }, '🧭 CoS')
  expect(hook.permissionDecision).not.toBe('ask')
}, 30_000)

test('bridge: a timeout-wrapped steer with > in the owner text raises no prompt', async () => {
  const hook = await preToolUse('Bash', {
    command: `cd ${FAKE_REPO} && timeout 115 bash system/scripts/router-dispatch.sh --origin cos --steer rt-1 '{{OWNER_FIRST}}: "do 1 > 2" now'`,
    description: 'test',
  }, '🧭 CoS')
  expect(hook.permissionDecision).not.toBe('ask')
}, 30_000)

test('bridge: a CoS deliverable write is refused with a reason, never a dialog (rt-7ad704f9f54e)', async () => {
  const hook = await preToolUse('Bash', {
    command: `cd ${FAKE_REPO} && cat > projects/x/draft.md <<'EOF'\ndraft\nEOF`,
    description: 'test',
  }, '🧭 CoS')
  expect(hook.permissionDecision).toBe('deny')
  expect(String(hook.permissionDecisionReason)).toContain('router-dispatch.sh')
}, 30_000)

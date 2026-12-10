import { expect, test } from 'bun:test'
import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { bashWriteTargets, cosGateDenyMessage, COS_WRITE_OK, gatedBashWriteTargets, legacyBashWriteTargets } from '../switchboard-guardrails'
import { SWITCHBOARD_REPO } from './lib'
import { analyzeRm, shellWriteTargets, slashPath } from './rm-guard'

// rt-7ad704f9f54e: the CoS delivery gate held CoS on a dialog for a
// read-only command. Its redirect regex read the `>=` inside a double-quoted grep pattern as a write
// to a file named "=" ("bash file write to non-orchestration path: ="). The gate now reads redirects
// with the shell parser in rm-guard.ts, and in CoS it refuses with a reason instead of asking.

const REPO = slashPath(SWITCHBOARD_REPO)
const OPTS = { home: '/home/x', repo: REPO }

// The incident command, as CoS ran it.
const INCIDENT = 'cd {{SWITCHBOARD_ROOT}} && grep -nE "^LIMIT_RESUME_GRACE|^LIMIT_.*CAP|^USAGE_.*CAP|streak >=|MAX_.*RESUME" system/scripts/dispatch.py | head; grep -E "LIMIT_RESUME|NETWORK_RESUME" local/machines/example-machine.env 2>/dev/null; grep -c "" system/state/usage-limit.json 2>/dev/null; ls system/state | grep -i limit'

test('the incident read-only command has no gated write target', () => {
  expect(gatedBashWriteTargets(INCIDENT)).toEqual([])
  expect(bashWriteTargets(INCIDENT)).toEqual(['/dev/null', '/dev/null'])
  // The old regex is what misread it.
  expect(legacyBashWriteTargets(INCIDENT)).toContain('=')
})

test('a greater-than inside quotes is text', () => {
  for (const cmd of [
    `grep 'a > b' notes.txt`,
    `grep "a > b" notes.txt`,
    `grep "x >= 3" notes.txt`,
    `echo "it's > 5"`,
    `echo 'a >> b' "c > d"`,
    `grep "a \\" > b" notes.txt`,          // an escaped quote does not end the string
    `echo $'tab\\t> x'`,
    `printf '%s\\n' "$(echo 'a > b')"`,
  ]) expect(bashWriteTargets(cmd), cmd).toEqual([])
})

test('an escaped greater-than is text', () => {
  expect(bashWriteTargets('grep a\\>b notes.txt')).toEqual([])
  expect(bashWriteTargets('echo 5 \\> 3')).toEqual([])
})

test('here-strings are input, not writes', () => {
  expect(bashWriteTargets(`grep x <<< "a > b"`)).toEqual([])
  expect(bashWriteTargets(`cat <<< 'x >> y'`)).toEqual([])
  expect(bashWriteTargets('read -r a <<< $line')).toEqual([])
})

test('arithmetic compares, it does not redirect', () => {
  for (const cmd of [
    '(( a > 3 )) && echo big',
    '((n >= 2)) || echo small',
    'for ((i=0; i>-3; i--)); do :; done',
    'echo $(( 1 > 0 ))',
    'x=$((a >> 2))',
    'echo "$(( n > 5 ))"',
    'if (( $(wc -l < f) > 10 )); then echo long; fi',
  ]) expect(bashWriteTargets(cmd), cmd).toEqual([])
})

test('awk comparisons in its program are text', () => {
  for (const cmd of [
    `awk '$3 > 5 {print}' data.tsv`,
    `awk -F, '$2 >= 100 && $3 < 7' data.csv`,
    `awk "{ if (\\$1 > 2) print }" data.tsv`,
    `ls -l | awk '{ s += $5 } END { if (s > 1e6) print s }'`,
  ]) expect(bashWriteTargets(cmd), cmd).toEqual([])
})

test('grep patterns with redirect characters are text', () => {
  for (const cmd of [
    `grep -nE "^LIMIT_.*CAP|streak >=" system/scripts/dispatch.py | head`,
    `grep -E '->|=>' src/app.ts`,
    `rg -n ">>|<<" system/scripts`,
    `grep -c "" system/state/usage-limit.json 2>/dev/null`,
    `git log --format='%h > %s' -5`,
  ]) expect(gatedBashWriteTargets(cmd), cmd).toEqual([])
})

test('test brackets: [[ ]] compares, [ ] really redirects', () => {
  expect(bashWriteTargets('[[ $a > $b && $c < $d ]] && echo y')).toEqual([])
  expect(bashWriteTargets('[[ "$x" > "m" ]] || echo n')).toEqual([])
  // In single brackets `>` is a real redirect: bash writes a file named b.
  expect(bashWriteTargets('[ a > b ]')).toEqual(['b'])
})

test('stderr and fd redirects to devices are not gated', () => {
  for (const cmd of ['ls 2>/dev/null', 'ls >/dev/null 2>&1', 'ls &>/dev/null', 'echo x >&2', 'cmd 3>&- 2>&1'])
    expect(gatedBashWriteTargets(cmd), cmd).toEqual([])
})

test('real writes are still found', () => {
  expect(bashWriteTargets('echo hi > projects/x/out.txt')).toEqual(['projects/x/out.txt'])
  expect(bashWriteTargets('echo hi >> "projects/x y.txt"')).toEqual(['"projects/x y.txt"'])
  expect(bashWriteTargets('cmd &> log.txt')).toEqual(['log.txt'])
  expect(bashWriteTargets('cmd >| clobber.txt')).toEqual(['clobber.txt'])
  expect(bashWriteTargets('grep "a > b" in.txt > projects/out.txt')).toEqual(['projects/out.txt'])
  expect(bashWriteTargets('echo x | tee -a a.txt "b c.txt"')).toEqual(['a.txt', '"b c.txt"'])
  expect(bashWriteTargets('echo x | sudo tee /etc/x')).toEqual(['/etc/x'])
})

test('writes inside a shell script, a substitution or a shell heredoc are still found', () => {
  expect(bashWriteTargets(`bash -c 'echo x > projects/inner.txt'`)).toEqual(['projects/inner.txt'])
  expect(bashWriteTargets('echo "$(cat a > projects/sub.txt)"')).toEqual(['projects/sub.txt'])
  expect(bashWriteTargets("bash <<'EOF'\necho x > projects/h.txt\nEOF")).toEqual(['projects/h.txt'])
  expect(bashWriteTargets('tee >(grep x > projects/ps.txt) < in')).toEqual(['projects/ps.txt'])
  // A data heredoc's body is text.
  expect(bashWriteTargets("python3 - <<'PY'\nprint('a > b')\nPY")).toEqual([])
  expect(bashWriteTargets("cat > local/cos-pending-after-restart.md <<'EOF'\n- a > b\nEOF")).toEqual(['local/cos-pending-after-restart.md'])
})

test('text the parser cannot close falls back to the old reading', () => {
  expect(shellWriteTargets('echo "unterminated > x', OPTS)).toBeNull()
  expect(bashWriteTargets('echo "unterminated > x')).toEqual(['x'])
})

test('the refusal tells CoS how to go on', () => {
  const msg = cosGateDenyMessage('bash file write to non-orchestration path', ['projects/x/draft.md'])
  expect(msg).toContain('projects/x/draft.md')
  expect(msg).toContain('router-dispatch.sh')
  expect(msg).toContain(COS_WRITE_OK)
  // The bridge turns a refusal that mentions confirmation into a dialog; this one must stay a refusal.
  expect(msg).not.toMatch(/confirmation/i)
})

// ── The Claude hook bridge, end to end ─────────────────────────────────

const BRIDGE = resolve(import.meta.dir, '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge.ts')
const PLUGINS = resolve(import.meta.dir, '..')
const FAKE_REPO = 'C:/Users/someone/Development/switchboard'

async function preToolUse(tool: string, input: Record<string, unknown>, title: string) {
  const dir = mkdtempSync(join(tmpdir(), 'cos-gate-quoting-'))
  const base: Record<string, string> = {}
  for (const [k, v] of Object.entries(process.env)) {
    if (v === undefined || k.startsWith('SWITCHBOARD_') || k.startsWith('CMUX_') || k.startsWith('WMUX')) continue
    base[k] = v
  }
  const proc = Bun.spawn(['bun', BRIDGE, 'pre-tool-use'], {
    stdin: new TextEncoder().encode(JSON.stringify({
      session_id: 'cos-gate-quoting-test', transcript_path: join(dir, 'none.jsonl'), cwd: FAKE_REPO,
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

test('bridge: the incident command passes in CoS with no prompt', async () => {
  const hook = await preToolUse('Bash', { command: INCIDENT, description: 'test' }, '🧭 CoS')
  expect(hook.permissionDecision ?? 'allow').toBe('allow')
}, 30_000)

test('bridge: a real CoS deliverable write is refused, never asked', async () => {
  for (const [tool, input] of [
    ['Bash', { command: `echo "x > y" > projects/x/out.txt`, description: 'test' }],
    ['Write', { file_path: `${FAKE_REPO}/projects/x/draft.md`, content: 'draft' }],
  ] as const) {
    const hook = await preToolUse(tool, input, '🧭 CoS')
    expect(hook.permissionDecision, tool).toBe('deny')
    expect(String(hook.permissionDecisionReason), tool).toContain(COS_WRITE_OK)
  }
}, 60_000)

test('bridge: the write-ok marker lets CoS make a write the owner asked for', async () => {
  const hook = await preToolUse('Bash', { command: `${COS_WRITE_OK} cat > projects/x/out.txt <<'EOF'\nowner asked\nEOF`, description: 'test' }, '🧭 CoS')
  expect(hook.permissionDecision ?? 'allow').toBe('allow')
}, 30_000)

test('bridge: the marker only counts as the first word', async () => {
  const hook = await preToolUse('Bash', { command: `echo ${COS_WRITE_OK} > projects/x/out.txt`, description: 'test' }, '🧭 CoS')
  expect(hook.permissionDecision).toBe('deny')
}, 30_000)

test('bridge: a worker tab is not gated at all', async () => {
  const hook = await preToolUse('Bash', { command: 'echo hi > projects/x/out.txt', description: 'test' }, '📊 Switchboard Maintenance 1')
  expect(hook.permissionDecision ?? 'allow').toBe('allow')
}, 30_000)

// Arithmetic is text for redirects, but a command substitution inside it still runs, so the delete
// guard (which shares this parser) must keep seeing an rm there.
test('an rm inside arithmetic is still seen by the delete analysis', () => {
  for (const cmd of [
    '(( $(rm -rf /home/x/Documents) ))',
    'if (( $(rm -rf /home/x/Documents; echo 1) > 0 )); then :; fi',
    'echo $(( $(rm -rf /home/x/Documents) + 1 ))',
    'echo "$(( `rm -rf /home/x/Documents` ))"',
    'echo $((rm -rf /home/x/Documents) )',
  ]) {
    const targets = analyzeRm(cmd, OPTS).invocations.flatMap(inv => inv.targets)
    expect(targets, cmd).toContain('/home/x/Documents')
  }
})

// Code review (rt-7ad704f9f54e): bash runs these as commands, so the delete guard must still see the rm.
test('arithmetic-looking or test-looking text that bash runs as commands keeps its rm visible', () => {
  for (const cmd of [
    'echo $((cd /tmp) && (rm -rf /home/x/Documents))',
    'echo "$((true) ; (rm -rf /home/x/Documents))"',
    '((cd /tmp) && (rm -rf /home/x/Documents))',
    '>/dev/null [[ a || rm -rf /home/x/Documents',
    '2>/dev/null [[ -z x || rm -rf /home/x/Documents ]]',
    '<<<x [[ a || rm -rf /home/x/Documents',
    '<<EOF [[ a || rm -rf /home/x/Documents\nbody\nEOF',
    "echo $(( '$(rm -rf /home/x/Documents)' ))",
  ]) {
    const targets = analyzeRm(cmd, OPTS).invocations.flatMap(inv => inv.targets)
    expect(targets, cmd).toContain('/home/x/Documents')
  }
})

test('[[ … ]] after a keyword still compares', () => {
  for (const cmd of ['if [[ a > b ]]; then :; fi', 'while [[ $a > $b ]]; do :; done', '! [[ a > b ]]', 'elif [[ x > y ]]'])
    expect(bashWriteTargets(cmd), cmd).toEqual([])
})

test('an fd held in a variable is not a file', () => {
  expect(bashWriteTargets('echo x >&$fd')).toEqual([])
  expect(bashWriteTargets('echo x >&out.txt')).toEqual(['out.txt'])
})

test('scripts for another shell, and the PowerShell tool, keep the old reading so their writes are caught', () => {
  for (const cmd of [
    'cmd /c "echo x > projects/w.md"',
    `powershell -Command "'x' > projects/p.md"`,
    `find . -exec sh -c 'echo > projects/f.md' \;`,
    `ls | xargs -I{} bash -c 'echo {} > projects/x.md'`,
  ]) expect(gatedBashWriteTargets(cmd).length, cmd).toBeGreaterThan(0)
  // PowerShell reads no backslash escape, so this `>` really redirects there.
  expect(gatedBashWriteTargets('echo "x\\" > projects/p.md "y\\"', { powershell: true })).toEqual(['projects/p.md'])
})

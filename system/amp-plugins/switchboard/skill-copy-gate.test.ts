import { expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync, realpathSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { managedCopyFor, normPath, shellWriteHits, skillCopyGate, KILL_SWITCH }
  from '../../claude-marketplace/plugins/switchboard/hooks/skill-copy-gate'
import { skillCopyGateMissing } from '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge'

// The installed-skill-copy guard (rt-a16bfe0c2e4e). Workers edited
// ~/.claude/skills/<name> instead of the source; the skill sync saved the copy to local/skill-edits
// and restored the source, and the fixes silently stopped working. Wrong impls these tests catch: a
// guard that misses Edit or Write into a copy, misses a shell write (redirect, sed -i, cp into it,
// Set-Content, a relative path after cd, rm -rf of the whole folder, a heredoc write_text), blocks
// reading, running, testing or copying out of a copy, blocks the source or a saved edit folder,
// blocks the installer, ignores the kill switch, names no source or reinstall command, gives a
// worker main's path for a tracked source, throws into the bridge, or fails open on a crash.

const slash = (p: string) => p.replace(/\\/g, '/')

function fixture() {
  const root = slash(realpathSync(mkdtempSync(join(tmpdir(), 'skill-copy-gate-'))))
  const home = `${root}/home`
  const repo = `${root}/repo`
  const copy = `${home}/.claude/skills/foo`
  const src = `${repo}/local/skills/foo`
  for (const d of [`${copy}/scripts`, `${src}/scripts`, `${home}/.claude/skills/bar`, `${repo}/local/skill-edits/foo-20261205-171759`])
    mkdirSync(d, { recursive: true })
  writeFileSync(`${copy}/SKILL.md`, '# foo\n')
  writeFileSync(`${src}/SKILL.md`, '# foo\n')
  writeFileSync(`${copy}/.switchboard-source`, JSON.stringify({ source: src.replace(/\//g, '\\'), source_kind: 'local', hash: 'x' }))
  writeFileSync(`${home}/.claude/skills/bar/.switchboard-source`, JSON.stringify({ source: `${repo}/.agents/skills/bar`, source_kind: 'switchboard' }))
  writeFileSync(`${repo}/local/skill-edits/foo-20261205-171759/.switchboard-source`, '{}')
  const env = { USERPROFILE: home, HOME: home }
  return { root, home, repo, copy, src, env }
}

const reason = (out: Record<string, unknown> | null) =>
  String(((out?.hookSpecificOutput ?? {}) as Record<string, unknown>).permissionDecisionReason ?? '')

function gate(f: ReturnType<typeof fixture>, tool: string, toolInput: Record<string, unknown>, cwd = f.root, config = {}) {
  return skillCopyGate('pre-tool-use', { tool_name: tool, tool_input: toolInput, cwd }, config, f.repo, f.env)
}

test('Edit, Write, MultiEdit and NotebookEdit into an installed copy are refused with the source and the reinstall command', () => {
  const f = fixture()
  for (const [tool, input] of [
    ['Edit', { file_path: `${f.copy}/SKILL.md`.replace(/\//g, '\\') }],
    ['Write', { file_path: `${f.copy}/scripts/new_helper.py` }],
    ['MultiEdit', { file_path: `${f.copy}/SKILL.md` }],
    ['NotebookEdit', { notebook_path: `${f.copy}/nb.ipynb` }],
  ] as const) {
    const out = gate(f, tool, input)
    expect(out).not.toBeNull()
    const text = reason(out)
    expect(text).toContain('installed copy of the foo skill')
    expect(text).toContain(f.src.replace(/\//g, '\\'))
    expect(text).toContain(`install-claude-skills.py --only foo`)
    expect(text).toContain('local/skill-edits')
  }
})

test('the source, a saved edit folder and an unrelated file stay writable', () => {
  const f = fixture()
  expect(gate(f, 'Edit', { file_path: `${f.src}/SKILL.md` })).toBeNull()
  expect(gate(f, 'Write', { file_path: `${f.repo}/local/skill-edits/foo-20261205-171759/SKILL.md` })).toBeNull()
  expect(gate(f, 'Write', { file_path: `${f.root}/notes.md` })).toBeNull()
  expect(gate(f, 'Write', { file_path: `${f.home}/.claude/skills/brand-new/SKILL.md` })).toBeNull() // unmanaged: --check reports it
})

test('shell writes into a copy are refused', () => {
  const f = fixture()
  const cmds = [
    `sed -i 's/a/b/' ${f.copy}/SKILL.md`,
    `echo hi > ${f.copy}/SKILL.md`,
    `echo hi >> "${f.copy}/scripts/x.py"`,
    `cat notes | tee -a ${f.copy}/SKILL.md`,
    `cp ${f.src}/SKILL.md ${f.copy}/SKILL.md`,
    `mv /tmp/x.py ${f.copy}/scripts/`,
    `rm -f ${f.copy}/SKILL.md`,
    `rm -rf ${f.home}/.claude/skills`,
    `touch ~/.claude/skills/foo/NEW.md`,
    `cd ${f.copy} && sed -i s/a/b/ SKILL.md`,
    `perl -pi -e 's/a/b/' $HOME/.claude/skills/foo/SKILL.md`,
    `python3 - <<'PY'\nfrom pathlib import Path\nPath(r'${f.copy}/SKILL.md').write_text('x')\nPY`,
  ]
  for (const command of cmds) {
    const out = gate(f, 'Bash', { command })
    expect(reason(out)).toContain('skill-copy guard')
  }
})

test('PowerShell writes into a copy are refused', () => {
  const f = fixture()
  for (const command of [
    `Set-Content -Path "$env:USERPROFILE\\.claude\\skills\\foo\\SKILL.md" -Value x`,
    `"x" | Out-File "$env:USERPROFILE\\.claude\\skills\\foo\\SKILL.md"`,
    `Copy-Item C:\\tmp\\a.py -Destination "$env:USERPROFILE\\.claude\\skills\\foo\\scripts\\a.py"`,
    `Remove-Item -Recurse "$env:USERPROFILE\\.claude\\skills\\foo"`,
  ]) {
    expect(reason(gate(f, 'PowerShell', { command }))).toContain('installed copy of the foo skill')
  }
})

test('reading, running, testing and copying out of a copy stay allowed, and so does the installer', () => {
  const f = fixture()
  for (const command of [
    `sed -n 1,20p ${f.copy}/SKILL.md`,
    `cat ${f.copy}/SKILL.md > /tmp/out.md`,
    `grep -rn HSA ${f.copy}/ | head`,
    `diff -u ${f.src}/SKILL.md ${f.copy}/SKILL.md`,
    `cp ${f.copy}/SKILL.md ${f.src}/SKILL.md`,
    `cd ${f.copy}/scripts && python -m unittest test_organize 2>&1 | tail -8`,
    `python "$env:USERPROFILE\\.claude\\skills\\foo\\scripts\\organize.py" --manifest-out plan.json`,
    `python3 ${f.repo}/system/scripts/install-claude-skills.py --only foo`,
    `cd ${f.repo} && python3 system/scripts/sync-skills.py --reason manual`,
    `python3 - <<'PY'\nimport sys; sys.path.insert(0, r'${f.copy}/scripts')\nopen('out.json', 'w').write('{}')\nPY`,
  ]) {
    expect(gate(f, 'Bash', { command })).toBeNull()
  }
})

// Code review: the fix a worker reaches for first is copying its edits back into the
// source, and an early version refused every form of it.
test('copying edits out of a copy into the source is allowed in every common form', () => {
  const f = fixture()
  const copyWin = `${f.copy}/SKILL.md`.replace(/\//g, '\\')
  for (const [tool, command] of [
    ['PowerShell', `Get-Content "${copyWin}" | Out-File C:\\out\\r.txt`],
    ['PowerShell', `(Get-Content "${copyWin}") -replace 'a','b' | Set-Content "${f.src}/SKILL.md"`],
    ['PowerShell', `Set-Content -Path out.txt -Value (Get-Content ${f.copy}/SKILL.md)`],
    ['Bash', `python3 - <<'PY'\nimport shutil\nshutil.copy(r'${f.copy}/SKILL.md', r'${f.src}/SKILL.md')\nPY`],
    ['Bash', `python3 - <<'PY'\nfrom pathlib import Path\nPath(r'${f.src}/SKILL.md').write_text(Path(r'${f.copy}/SKILL.md').read_text())\nPY`],
  ] as const) {
    expect(gate(f, tool, { command })).toBeNull()
  }
})

test('a marker carried into the source by a recursive copy never locks the source', () => {
  const f = fixture()
  writeFileSync(`${f.src}/.switchboard-source`, JSON.stringify({ source: f.src }))
  expect(gate(f, 'Edit', { file_path: `${f.src}/SKILL.md` })).toBeNull()
  expect(gate(f, 'Bash', { command: `sed -i s/a/b/ ${f.src}/SKILL.md` })).toBeNull()
})

test('python -c bodies, variables bound to a copy path, and shell variables are still caught', () => {
  const f = fixture()
  for (const command of [
    `python -c "from pathlib import Path; Path(r'${f.copy}/SKILL.md').write_text('x')"`,
    `python3 - <<'PY'\nfrom pathlib import Path\np = Path(r'${f.copy}/SKILL.md')\np.write_text('x')\nPY`,
    `F=${f.copy}/SKILL.md; sed -i s/a/b/ "$F"`,
    `$p = "${f.copy}/SKILL.md"; Set-Content -Path $p -Value x`,
  ]) {
    expect(reason(gate(f, 'Bash', { command }))).toContain('skill-copy guard')
  }
})

test('a session inside a copy is guarded for relative writes', () => {
  const f = fixture()
  expect(reason(gate(f, 'Bash', { command: 'echo x > SKILL.md' }, f.copy))).toContain('foo skill')
  expect(gate(f, 'Bash', { command: 'ls -la' }, f.copy)).toBeNull()
})

test('the kill switch turns the guard off', () => {
  const f = fixture()
  expect(gate(f, 'Edit', { file_path: `${f.copy}/SKILL.md` }, f.root, { [KILL_SWITCH]: true })).toBeNull()
})

test('a worker in a task worktree is pointed at its own copy of a tracked source', () => {
  const f = fixture()
  const tree = `${f.root}/worktrees/rt-x`
  mkdirSync(`${tree}/workstreams/switchboard-maintenance`, { recursive: true })
  writeFileSync(`${tree}/.git`, 'gitdir: elsewhere\n')
  const text = reason(gate(f, 'Edit', { file_path: `${f.home}/.claude/skills/bar/SKILL.md` }, `${tree}/workstreams/switchboard-maintenance`))
  expect(text).toContain(`${tree}/.agents/skills/bar`)
  // local/ is shared, so a local source keeps main's path
  const local = reason(gate(f, 'Edit', { file_path: `${f.copy}/SKILL.md` }, tree))
  expect(local).toContain('local/ is shared')
})

test('a crash on a call that names an installed skills path fails closed; anything else fails open', () => {
  const f = fixture()
  const boom = { toJSON: () => ({ file_path: `${f.copy}/SKILL.md` }), get file_path(): string { throw new Error('boom') } }
  expect(reason(skillCopyGate('pre-tool-use', { tool_name: 'Edit', tool_input: boom, cwd: f.root }, {}, f.repo, f.env))).toContain('guard failed')
  const other = { toJSON: () => ({ file_path: `${f.root}/x.md` }), get file_path(): string { throw new Error('boom') } }
  expect(skillCopyGate('pre-tool-use', { tool_name: 'Edit', tool_input: other, cwd: f.root }, {}, f.repo, f.env)).toBeNull()
})

test('the bridge stand-in refuses a file write under .claude/skills while the gate file is missing', () => {
  expect(skillCopyGateMissing({ tool_name: 'Edit', tool_input: { file_path: 'C:\\Users\\x\\.claude\\skills\\foo\\SKILL.md' } })).not.toBeNull()
  expect(skillCopyGateMissing({ tool_name: 'Edit', tool_input: { file_path: 'C:\\repo\\local\\skills\\foo\\SKILL.md' } })).toBeNull()
  expect(skillCopyGateMissing({ tool_name: 'Bash', tool_input: { command: 'ls ~/.claude/skills/' } })).toBeNull()
})

test('helpers: path forms and the copy lookup', () => {
  const f = fixture()
  expect(normPath('~/.claude/skills/foo', '/x', f.env)).toBe(`${f.home}/.claude/skills/foo`)
  expect(normPath('%USERPROFILE%\\.claude', '/x', f.env)).toBe(`${f.home}/.claude`)
  expect(managedCopyFor(`${f.copy}/scripts/deep/new.py`, f.env)?.name).toBe('foo')
  expect(managedCopyFor(`${f.src}/SKILL.md`, f.env)).toBeNull()
  expect(shellWriteHits(`ls ${f.copy}`, f.root, f.env)).toEqual([])
})

const BRIDGE = resolve(import.meta.dir, '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge.ts')

async function bridgeOut(f: ReturnType<typeof fixture>, tool: string, toolInput: Record<string, unknown>): Promise<string> {
  const base: Record<string, string> = {}
  for (const [k, v] of Object.entries(process.env)) {
    if (v === undefined || k.startsWith('SWITCHBOARD_') || k.startsWith('CMUX_') || k.startsWith('WMUX')) continue
    base[k] = v
  }
  const proc = Bun.spawn(['bun', BRIDGE, 'pre-tool-use'], {
    stdin: new TextEncoder().encode(JSON.stringify({ session_id: 's-1', cwd: f.root, hook_event_name: 'PreToolUse',
                                                     tool_name: tool, tool_input: toolInput })),
    stdout: 'pipe', stderr: 'pipe',
    env: { ...base, HOME: f.home, USERPROFILE: f.home, SWITCHBOARD_REPO: f.repo, SWITCHBOARD_AMP_PLUGINS_DIR: join(f.root, 'no-plugins'),
           SWITCHBOARD_PLUGIN_CONFIG: join(f.root, 'cfg.json'), SWITCHBOARD_STATE_HOME: f.root, SWITCHBOARD_TEST_SANDBOX: '1' },
  })
  const out = await new Response(proc.stdout).text()
  await proc.exited
  return out
}

test('the real bridge refuses an Edit into a copy, also for PowerShell, and lets other writes through', async () => {
  const f = fixture()
  expect(await bridgeOut(f, 'Edit', { file_path: `${f.copy}/SKILL.md`, old_string: 'a', new_string: 'b' })).toContain('skill-copy guard')
  expect(await bridgeOut(f, 'PowerShell', { command: `Set-Content -Path "${f.copy}/SKILL.md" -Value x` })).toContain('skill-copy guard')
  expect(await bridgeOut(f, 'Edit', { file_path: `${f.src}/SKILL.md`, old_string: 'a', new_string: 'b' })).not.toContain('skill-copy guard')
}, 30_000)

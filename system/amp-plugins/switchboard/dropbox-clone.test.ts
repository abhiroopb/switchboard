import { afterAll, expect, test } from 'bun:test'
import { execSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { dropboxCloneViolation, mentionsClone } from './dropbox-clone'

// Pins rule 9f, the Amp and Claude-plugin side of the hard-linked clone guard.
// The rule lives in .claude/hooks/switchboard-guardrails.py; this checks the pre-filter and the hand-off.
// Run: bun test system/amp-plugins/switchboard/dropbox-clone.test.ts

const repo = execSync('git rev-parse --show-toplevel', { encoding: 'utf8' }).trim()
const dir = mkdtempSync(join(tmpdir(), 'dropbox-clone-'))
const dropbox = join(dir, 'Dropbox')
const kit = join(dropbox, 'Development', 'kitrepo')
const scratch = join(dir, 'scratch')
mkdirSync(kit, { recursive: true })
mkdirSync(scratch, { recursive: true })
const saved = process.env.SWITCHBOARD_DROPBOX_ROOTS
process.env.SWITCHBOARD_DROPBOX_ROOTS = dropbox
afterAll(() => {
  if (saved === undefined) delete process.env.SWITCHBOARD_DROPBOX_ROOTS
  else process.env.SWITCHBOARD_DROPBOX_ROOTS = saved
  rmSync(dir, { recursive: true, force: true })
})

test('commands that never mention a clone start no program', () => {
  expect(mentionsClone('git status && ls', scratch)).toBe(false)
  expect(dropboxCloneViolation('git status', scratch, join(dir, 'no-repo'))).toBeNull()
})

test('a hard-linking clone from Dropbox is refused, in the command or in a script', () => {
  expect(dropboxCloneViolation(`git clone -q "${kit}" "${scratch}/src"`, scratch, repo)).toContain('Dropbox')
  const script = join(scratch, 'install-test.sh')
  writeFileSync(script, 'git clone -q "${SRC_CLONE:?}" "$S/src"\n')
  expect(mentionsClone(`SRC_CLONE=x bash "${script}"`, scratch)).toBe(true)
  expect(dropboxCloneViolation(`bash "${script}"`, scratch, repo)).toContain('Dropbox')
})

test('safe clones pass', () => {
  expect(dropboxCloneViolation(`git clone --no-hardlinks -q "${kit}" "${scratch}/src"`, scratch, repo)).toBeNull()
  expect(dropboxCloneViolation('git clone https://github.com/example/repo.git x', scratch, repo)).toBeNull()
})

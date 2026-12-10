import { expect, test } from 'bun:test'
import { execSync } from 'node:child_process'
import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { forcePushViolation, localForcePush } from './force-push'

// Pins rule 2 on the Amp and Claude-plugin side (rt-a798f62b6aa6): the plus-sign refspec gap.
// The rule and the owner's grant live in system/scripts/force_push_grant.py (test_force_push_guard.py); this checks
// the local fallback detection, the hand-off to the Python check, and that a failed hand-off fails closed.
// Run: bun test system/amp-plugins/switchboard/force-push.test.ts

const repo = execSync('git rev-parse --show-toplevel', { encoding: 'utf8' }).trim()

const DESTRUCTIVE = [
  'git push origin +main', 'git push origin +refs/heads/main:refs/heads/main', 'git push origin main +dev',
  'git push origin +v1.0', 'git push --force origin main', 'git push --forc origin main', 'git push -fu origin main',
  'git push --force-with-lease origin main', 'git push --mirror origin', 'git push --delete origin old',
  'git push -d origin old', 'git push origin :old', 'git push --prune origin', 'git push --no-verify origin main',
  'git -C ../x push origin +main', 'git.exe push origin +main', "& git push origin '+main'",
  "bash -c 'git push origin +main'", 'pwsh -Command "git push origin +main"', 'cmd /c git push origin +main',
  'echo "$(git push origin +main)"', 'git -c remote.origin.push=+refs/heads/*:refs/heads/* push',
  'git push origin main `\n --force',
  "g''it push origin +main", 'git push origin \\+main', 'git push origin `+main', 'git push origin {+main,}',
  "git push origin $'\\x2bmain'", 'git push origin @refs', 'env -u HOME git push origin +main',
]
const SAFE = [
  'git push origin main', 'git push -u origin feature/x', 'git push --tags origin', 'git push origin :',
  'git push --no-force-with-lease origin main', 'git push origin -o +x main', 'git status',
  "git commit -m 'never git push origin +main'", "echo 'git push --force origin main'",
]

test('the local detection finds every destructive form and passes the safe ones', () => {
  for (const cmd of DESTRUCTIVE) expect(localForcePush(cmd), cmd).not.toBeNull()
  for (const cmd of SAFE) expect(localForcePush(cmd), cmd).toBeNull()
})

test('the Python check decides when it runs', () => {
  const allowed = () => ({ status: 0, stdout: JSON.stringify({ destructive: true, allowed: true, reason: '' }) })
  const refused = () => ({ status: 0, stdout: JSON.stringify({ destructive: true, allowed: false, reason: 'no grant.' }) })
  const clean = () => ({ status: 0, stdout: JSON.stringify({ destructive: false, allowed: true, reason: '' }) })
  expect(forcePushViolation('git push origin +main', '.', repo, allowed)).toBeNull()
  expect(forcePushViolation('git push origin +main', '.', repo, refused)).toBe('Blocked by switchboard-guardrails: no grant.')
  expect(forcePushViolation('git push origin main', '.', repo, clean)).toBeNull()
})

test('a check that fails or is missing falls back to the local detection, closed', () => {
  const crashed = () => ({ status: 1, stdout: '' })
  const garbage = () => ({ status: 0, stdout: 'not json' })
  for (const runner of [crashed, garbage]) {
    expect(forcePushViolation('git push origin +main', '.', repo, runner)).toContain('could not run')
    expect(forcePushViolation('git push origin main', '.', repo, runner)).toBeNull()
  }
  const nowhere = join(mkdtempSync(join(tmpdir(), 'force-push-')), 'no-repo')
  expect(forcePushViolation('git push origin +main', '.', nowhere)).toContain('could not run')
})

test('commands that never mention a push start no program', () => {
  let ran = false
  const spy = () => { ran = true; return { status: 0, stdout: '{}' } }
  expect(forcePushViolation('git status && ls', '.', repo, spy)).toBeNull()
  expect(ran).toBe(false)
})

test('the real check refuses a plus-sign push with no grant', () => {
  const saved = { ...process.env }
  process.env.SWITCHBOARD_TEST_SANDBOX = '1'
  process.env.SWITCHBOARD_FORCE_PUSH_LOG = join(mkdtempSync(join(tmpdir(), 'force-push-log-')), 'log.jsonl')
  process.env.SWITCHBOARD_FORCE_PUSH_GRANT_FILE = join(mkdtempSync(join(tmpdir(), 'force-push-g-')), 'grants.json')
  try {
    const reason = forcePushViolation('git push origin +main', repo, repo)
    expect(reason).toContain('a +refspec')
    expect(reason).toContain('Force-push grant:')
    expect(forcePushViolation('git push origin main', repo, repo)).toBeNull()
    // Code review: quotes inside the words git and push once skipped the pre-filter.
    expect(forcePushViolation("g''it p''ush origin +main", repo, repo)).toContain('a +refspec')
    expect(forcePushViolation("git commit -m 'Refuse `git push -f` from workers'", repo, repo)).toBeNull()
  } finally {
    for (const k of ['SWITCHBOARD_TEST_SANDBOX', 'SWITCHBOARD_FORCE_PUSH_LOG', 'SWITCHBOARD_FORCE_PUSH_GRANT_FILE']) {
      if (saved[k] === undefined) delete process.env[k]
      else process.env[k] = saved[k]
    }
  }
}, 30_000)

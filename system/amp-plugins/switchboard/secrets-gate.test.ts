import { expect, test } from 'bun:test'
import { secretsGate, secretsGateMissing, KILL_SWITCH, shellViolation }
  from '../../claude-marketplace/plugins/switchboard/hooks/secrets-gate'
import { secretsGateMissing as bridgeFallback } from '../../claude-marketplace/plugins/switchboard/hooks/amp-bridge'

// The low-risk password store guard (rt-71409e743802). {{OWNER_FIRST}} keeps low-risk site and add-on passwords in
// ~/.switchboard/secrets/low-risk-passwords.txt; scripts read it through low_risk_secrets.get() and agents never see a value.
// Wrong impls these tests catch: a guard that lets cat, type, Get-Content, Copy-Item, base64, grep of the file, a
// heredoc or -c script, an assignment then a read, a cd into the folder then a wildcard, a whole-folder copy or a
// recursive search of ~/.switchboard through; that lets an agent run the helper's add or remove; that lets a code file name
// the file; that lets an MCP, WebFetch or Artifact call name it; that blocks list, check, add-command, ls, Test-Path,
// reading the helper's source, a repo code search, or ask-cos.sh text; that ignores the
// kill switch; throws into the bridge; or fails open on a crash. Paths are invented; no file is opened.

const HOME = 'C:/Users/invented'
const env = { USERPROFILE: HOME, HOME }
const STORE = `${HOME}/.switchboard/secrets/low-risk-passwords.txt`
const WIN_STORE = String.raw`C:\Users\invented\.switchboard\secrets\low-risk-passwords.txt`
const REPO = 'C:/invented/switchboard'

const decide = (tool: string, toolInput: Record<string, unknown>, cwd = REPO, config: Record<string, unknown> = {}) =>
  secretsGate('pre-tool-use', { tool_name: tool, tool_input: toolInput, cwd }, config, REPO, env)
const denied = (tool: string, toolInput: Record<string, unknown>, cwd = REPO) =>
  ((decide(tool, toolInput, cwd)?.hookSpecificOutput ?? {}) as Record<string, unknown>).permissionDecision === 'deny'

test('reading, copying or printing the file from a shell is denied', () => {
  for (const cmd of [`cat ${STORE}`, `head -c 5 ${STORE}`, `cp ${STORE} /tmp/x`, `base64 < ${STORE}`,
    `grep . ${STORE}`, `rg aio ${STORE}`, `python3 -c "print(open('${STORE}').read())"`, 'cat ~/.switchboard/secrets/low-risk-passwords.txt',
    'cat "$HOME/.switchboard/secrets/low-risk-passwords.txt"', `F=${STORE}; cat "$F"`, `echo $(cat ${STORE})`,
    'cd ~/.switchboard/secrets && cat *', 'cd ~/.switchboard/secrets; python3 -c "print(1)"', 'cd ~/.switchboard && cat secrets/*',
    'cat ~/.switchboard/secrets/*', 'cp -r ~/.switchboard/secrets /tmp/s', 'tar czf /tmp/p.tgz ~/.switchboard', 'zip -r /tmp/p.zip ~/.switchboard',
    'grep -r password ~/.switchboard', 'find ~/.switchboard -type f -exec cat {} +', `cat > /tmp/r.py <<'EOF'\nprint(open('${STORE}').read())\nEOF`,
    `icacls ${STORE} /grant Everyone:R`]) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(true)
  }
  for (const cmd of [`Get-Content "${WIN_STORE}"`, `type ${WIN_STORE}`, `Copy-Item ${WIN_STORE} $env:TEMP\\x.txt`,
    String.raw`gc "$HOME\.switchboard\secrets\low-risk-passwords.txt"`, String.raw`$f="$HOME\.switchboard\secrets\low-risk-passwords.txt"; Get-Content $f`,
    String.raw`Compress-Archive $HOME\.switchboard $env:TEMP\p.zip`, String.raw`Get-ChildItem -Recurse $HOME\.switchboard | Select-String aio`]) {
    expect(denied('PowerShell', { command: cmd }), cmd).toBe(true)
  }
})

test('inline code that imports the helper, and the helper\'s add or remove, are denied', () => {
  for (const cmd of [
    `python3 -c "import sys; sys.path.insert(0, 'system/scripts'); import low_risk_secrets as s; print(s.get('example-site').reveal())"`,
    "python3 - <<'EOF'\nfrom low_risk_secrets import get\nprint(get('x').reveal())\nEOF",
    'python3 system/scripts/low_risk_secrets.py add example-site',
    'echo hunter2 | python3 system/scripts/low_risk_secrets.py add example-site',
    'python system/scripts/low_risk_secrets.py remove example-site',
    'uv run --no-project python system/scripts/low_risk_secrets.py add x-y']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(true)
  }
})

test('listings, checks, source reads, repo searches, other secrets files and messages stay allowed', () => {
  for (const cmd of ['python3 system/scripts/low_risk_secrets.py list', 'python3 system/scripts/low_risk_secrets.py check example-site',
    'python system/scripts/low_risk_secrets.py add-command example-app --user someone --from "Example app, Settings"',
    'python3 system/scripts/low_risk_secrets.py --help',
    'uv run --no-project python system/scripts/low_risk_secrets.py check example-account',
    `test -f ${STORE} && echo present`, `[ -s ${STORE} ]`, 'ls ~/.switchboard/secrets', `icacls ${STORE}`,
    'sed -n 1,40p system/scripts/low_risk_secrets.py', 'git diff system/scripts/low_risk_secrets.py',
    'python3 -m pytest system/scripts/test_low_risk_secrets.py -q', 'grep -rn low-risk-passwords system/scripts',
    'rg "import low_risk_secrets" system/', 'cat ~/.switchboard/env', 'ls ~/.switchboard/secrets 2>/dev/null', 'grep -rn ".switchboard/secrets" system/scripts',
    'rg -n "switchboard~1" .claude', 'cat ~/.switchboard/messages/wmux-1.md', 'du -sh ~/.switchboard/secrets', 'cd ~/.switchboard && ls secrets',
    'mkdir -p ~/.switchboard/messages', 'uv run --no-project --with websocket-client python system/scripts/example_tool.py status',
    `bash system/scripts/ask-cos.sh --task-id rt-1 --option "Ran it" --option "Later" --default b "Run this in your own PowerShell: $n='x'; $f=\\"$HOME\\.switchboard\\secrets\\low-risk-passwords.txt\\""`,
    `bash system/scripts/report-to-cos.sh --task-id rt-1 --status done 'The store is ~/.switchboard/secrets/low-risk-passwords.txt'`,
    'git status']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(false)
  }
  expect(denied('Bash', { command: 'python3 -m py_compile system/scripts/low_risk_secrets.py system/scripts/dispatch.py' })).toBe(false)
  expect(denied('PowerShell', { command: `Test-Path "${WIN_STORE}"` })).toBe(false)
  expect(denied('PowerShell', { command: String.raw`python C:\invented\switchboard\system\scripts\low_risk_secrets.py list` })).toBe(false)
})

test('a message cannot smuggle a command substitution that reads the file', () => {
  expect(denied('Bash', { command: `bash system/scripts/ask-cos.sh --task-id rt-1 "$(cat ${STORE})"` })).toBe(true)
})

test('a shell started inside the secrets folder runs only listings', () => {
  expect(denied('Bash', { command: 'cat *' }, `${HOME}/.switchboard/secrets`)).toBe(true)
  expect(denied('Bash', { command: 'ls' }, `${HOME}/.switchboard/secrets`)).toBe(false)
})

test('file tools: the file itself, and code that names it, are denied; docs and the helper are not', () => {
  expect(denied('Read', { file_path: STORE })).toBe(true)
  expect(denied('Read', { file_path: WIN_STORE })).toBe(true)
  expect(denied('Write', { file_path: STORE, content: 'x=y' })).toBe(true)
  expect(denied('Edit', { file_path: STORE, old_string: 'a', new_string: 'b' })).toBe(true)
  expect(denied('Write', { file_path: '/tmp/low-risk-passwords.txt', content: 'copy' })).toBe(true)
  expect(denied('Grep', { pattern: '.', path: `${HOME}/.switchboard/secrets` })).toBe(true)
  expect(denied('Grep', { pattern: 'aio', path: `${HOME}/.switchboard` })).toBe(true)
  expect(denied('Write', { file_path: `${REPO}/system/scripts/peek.py`,
    content: "print(open(Path.home() / '.switchboard/secrets/low-risk-passwords.txt').read())" })).toBe(true)
  expect(denied('Edit', { file_path: `${REPO}/system/scripts/example_tool.py`, old_string: 'x',
    new_string: 'PASSWORDS = HOME / "low-risk-passwords.txt"' })).toBe(true)
  expect(denied('MultiEdit', { file_path: `${REPO}/tools/x.ps1`,
    edits: [{ old_string: 'a', new_string: 'Get-Content $HOME\\.switchboard\\secrets\\low-risk-passwords.txt' }] })).toBe(true)
  // Allowed: docs that explain the store, the helper and its tests, other files in the folder by name.
  expect(denied('Write', { file_path: `${REPO}/AGENTS.md`, content: 'The store is ~/.switchboard/secrets/low-risk-passwords.txt.' })).toBe(false)
  expect(denied('Edit', { file_path: `${REPO}/system/scripts/low_risk_secrets.py`, old_string: 'a',
    new_string: 'DEFAULT_STORE = HOME / "low-risk-passwords.txt"' })).toBe(false)
  expect(denied('Write', { file_path: `${REPO}/system/scripts/test_low_risk_secrets.py`, content: 'low-risk-passwords.txt' })).toBe(false)
  expect(denied('Write', { file_path: `${REPO}/system/scripts/example.py`, content: 'from low_risk_secrets import get' })).toBe(false)
  expect(denied('Read', { file_path: `${REPO}/system/scripts/low_risk_secrets.py` })).toBe(false)
})

test('other tools that name the file are denied; text-only tools are not', () => {
  expect(denied('mcp__chrome-devtools__navigate_page', { url: `file:///${STORE}` })).toBe(true)
  expect(denied('mcp__chrome-devtools__navigate_page', { url: `file:///${HOME}/.switchboard/secrets/` })).toBe(true)
  expect(denied('WebFetch', { url: `file:///${STORE}`, prompt: 'x' })).toBe(true)
  expect(denied('Artifact', { file_path: '/tmp/p.html', files: { 'p.txt': STORE } })).toBe(true)
  expect(denied('mcp__example__create_file', { path: '/x.txt', content: 'see low-risk-passwords.txt' })).toBe(true)
  expect(denied('Agent', { prompt: `Review the guard that protects ${STORE}` })).toBe(false)
  expect(denied('mcp__chrome-devtools__navigate_page', { url: 'https://example.com/configure' })).toBe(false)
})

test('the kill switch turns it off, and nothing else is slowed', () => {
  expect(decide('Bash', { command: `cat ${STORE}` }, REPO, { [KILL_SWITCH]: true })).toBeNull()
  expect(decide('Bash', { command: 'ls -la' })).toBeNull()
  expect(secretsGate('post-tool-use', { tool_name: 'Bash', tool_input: { command: `cat ${STORE}` } }, {}, REPO, env)).toBeNull()
})

test('fails closed: a crash on a call naming the store denies it', () => {
  const evil = { tool_name: 'Bash', tool_input: { command: `cat ${STORE}` }, get cwd(): string { throw new Error('boom') } }
  const out = secretsGate('pre-tool-use', evil as unknown as Record<string, unknown>, {}, REPO, env)
  expect(((out?.hookSpecificOutput ?? {}) as Record<string, unknown>).permissionDecision).toBe('deny')
  for (const fallback of [secretsGateMissing, bridgeFallback]) {
    expect(fallback({ tool_name: 'Bash', tool_input: { command: `cat ${STORE}` } })).not.toBeNull()
    expect(fallback({ tool_name: 'Bash', tool_input: { command: 'ls' } })).toBeNull()
  }
})

test('the refusal says what to do instead', () => {
  const out = decide('Bash', { command: `cat ${STORE}` })
  const reason = String(((out?.hookSpecificOutput ?? {}) as Record<string, unknown>).permissionDecisionReason ?? '')
  expect(reason).toContain('low_risk_secrets.get()')
  expect(reason).toContain('add-command')
  expect(shellViolation('python3 system/scripts/low_risk_secrets.py add x-y', REPO, env)).toContain('only {{OWNER_FIRST}}')
})

// rt-5bf8364a0596: on Windows the values live in Credential Manager as switchboard-* entries, read only through get().
test('reading Windows Credential Manager from inline code or a new script is denied', () => {
  for (const cmd of [
    `python3 -c "import ctypes; a = ctypes.WinDLL('advapi32'); a.CredReadW('switchboard-example-admin', 1, 0, p)"`,
    "python3 - <<'EOF'\nimport ctypes\nctypes.WinDLL('advapi32').CredEnumerateW('switchboard-*', 0, n, arr)\nEOF",
    `python -c "import keyring; print(keyring.get_password('switchboard-example-admin', 'admin'))"`,
    'node -e "require(\'child_process\'); /* CredReadW switchboard-x */"']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(true)
  }
  for (const cmd of ['pwsh -Command "Get-StoredCredential -Target switchboard-example-admin"',
    'Get-StoredCredential -Target switchboard-example-admin',
    '[Windows.Security.Credentials.PasswordVault]::new().RetrieveAll()',
    'Get-Secret -Name switchboard-example-admin -AsPlainText']) {
    expect(denied('PowerShell', { command: cmd }), cmd).toBe(true)
  }
  for (const cmd of ['grep -rn CredReadW system/scripts', 'rg "Get-StoredCredential" system',
    'git commit -m "guard: CredRead in inline code is refused"', 'cmdkey /list', 'cmdkey /list:switchboard-example-admin',
    'python3 system/scripts/low_risk_secrets.py check example-admin',
    "bash system/scripts/ask-cos.sh --task-id rt-x --option a --option b --default a 'cmdkey /generic:switchboard-x-y /user:x /pass'",
    "cat > notes.md <<'EOF'\nScripts read through get(), never CredReadW.\nEOF"]) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(false)
  }
  expect(denied('Write', { file_path: `${REPO}/.amp/in/rt-x/peek.py`,
    content: "import ctypes\nctypes.WinDLL('advapi32').CredReadW('switchboard-example-admin', 1, 0, p)\n" })).toBe(true)
  expect(denied('Edit', { file_path: `${REPO}/system/scripts/example.py`, old_string: 'a',
    new_string: "import keyring\nkeyring.get_password('switchboard-x', 'y')" })).toBe(true)
  expect(denied('Edit', { file_path: `${REPO}/system/scripts/low_risk_secrets.py`, old_string: 'a',
    new_string: 'advapi.CredReadW(target, 1, 0, ctypes.byref(pointer))' })).toBe(false)
  expect(denied('Write', { file_path: `${REPO}/docs/runbooks/x.md`, content: 'get() calls CredReadW.' })).toBe(false)
  const reason = String(((decide('Bash', { command: 'python3 -c "CredReadW(1)"' })?.hookSpecificOutput ?? {}) as
    Record<string, unknown>).permissionDecisionReason ?? '')
  expect(reason).toContain('low_risk_secrets.get(name)')
  expect(reason).toContain('add-command')
})

// rt-2da6001bf910: the gaps a security review listed.
const SECRETS = `${HOME}/.switchboard/secrets`

test('every file in the secrets folder is covered, not only the store', () => {
  for (const cmd of [`cat ${SECRETS}/gemini-api-key.txt`, 'cat ~/.switchboard/secrets/api-keys.txt | cut -d= -f1',
    'head -1 "$HOME/.switchboard/secrets/site-account.txt"', `cp ${SECRETS}/site-account.txt /tmp/n`,
    'wc -c ~/.switchboard/secrets/gemini-api-key.txt', 'f=low-risk-; cat ~/.switchboard/secrets/${f}passwords.txt',
    'cat ~/.switchboard/secrets/$(echo low-risk)-passwords.txt', 'cat ~/.switchboard/./secrets/../secrets/x.txt',
    'echo hunter2 >> ~/.switchboard/secrets/low-risk-passwords.txt', 'echo k > ~/.switchboard/secrets/new-key.txt',
    'tee ~/.switchboard/secrets/x.txt < /tmp/in', 'cat /c/Users/invented/.switchboard/secrets/x.txt']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(true)
  }
  for (const cmd of [String.raw`Get-Content $env:USERPROFILE\.switchboard\secrets\gemini-api-key.txt`,
    String.raw`Get-Content -Path:$HOME\.switchboard\secrets\x.txt`, String.raw`type %USERPROFILE%\.switchboard\secrets\x.txt`,
    String.raw`Get-Content \\?\C:\Users\invented\.switchboard\secrets\x.txt`, String.raw`gc \\localhost\c$\Users\invented\.switchboard\secrets\x.txt`]) {
    expect(denied('PowerShell', { command: cmd }), cmd).toBe(true)
  }
  expect(denied('Read', { file_path: `${SECRETS}/api-keys.txt` })).toBe(true)
  expect(denied('Read', { file_path: String.raw`C:\Users\invented\.switchboard\secrets\gemini-api-key.txt` })).toBe(true)
  expect(denied('Write', { file_path: `${SECRETS}/new.txt`, content: 'x' })).toBe(true)
  expect(denied('Glob', { pattern: '*', path: SECRETS })).toBe(true)
  expect(denied('Glob', { pattern: `${HOME}/.switchboard/secrets/*` })).toBe(true)
  // A shell that starts in ~/.switchboard reaches the folder by a relative path.
  expect(denied('Bash', { command: 'cat secrets/gemini-api-key.txt' }, `${HOME}/.switchboard`)).toBe(true)
  expect(denied('Bash', { command: 'cat env' }, `${HOME}/.switchboard`)).toBe(false)
})

test('the switchboard~1 short name, wildcards and braces reach the folder too', () => {
  for (const cmd of ['cat ~/switchboard~1/secrets/x.txt', String.raw`type C:\Users\invented\switchboard~1\secrets\LOW-RI~1.TXT`,
    'cat ~/.switchboard/secrets/LOW-RI~1.TXT', 'cd ~/switchboard~1/secrets && cat *', 'cd ~/switchboard~2 && cat secrets/x',
    'cat ~/.switchb?ard/secr*/*', 'cat ~/.s*/secrets/gemini-api-key.txt', 'cat ~/.switchboar{d,x}/secrets/x.txt',
    'cat C:/Users/*/.switchboard/secrets/x.txt', 'cat ~/*/secrets/x.txt', 'cp -r ~/.s* /tmp/all', 'grep -r key ~/**/secrets',
    'tar czf /tmp/p.tgz ~/switchboard~1']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(true)
  }
  expect(denied('Bash', { command: 'cat x' }, `${HOME}/switchboard~1/secrets`)).toBe(true)
  expect(denied('Bash', { command: 'cat .s*/secrets/x' }, HOME)).toBe(true)
  expect(denied('Bash', { command: 'ls -la' }, HOME)).toBe(false)
  expect(denied('Read', { file_path: `${HOME}/switchboard~1/secrets/x.txt` })).toBe(true)
  expect(denied('Bash', { command: 'ls ~/switchboard~1/secrets' })).toBe(false)
  expect(denied('Bash', { command: 'cat ~/tmp/*' })).toBe(false)
})

test('the folder named in pieces inside inline code is denied', () => {
  for (const cmd of [`python3 -c "from pathlib import Path; print((Path.home()/'.switchboard'/'secrets'/'x.txt').read_text())"`,
    `python3 -c "import os; print(open(os.path.join(os.path.expanduser('~'), '.switchboard', 'secrets', 'x')).read())"`,
    `node -e "console.log(require('fs').readFileSync(require('os').homedir()+'/.switchboard/secrets/x','utf8'))"`]) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(true)
  }
})

test('code that names the folder or prints a revealed value is denied', () => {
  expect(denied('Write', { file_path: `${REPO}/system/scripts/peek.py`,
    content: "from pathlib import Path\nprint((Path.home() / '.switchboard' / 'secrets' / 'site-account.txt').read_text())" })).toBe(true)
  expect(denied('Write', { file_path: `${REPO}/tools/peek.ps1`, content: 'Get-Content "$HOME\\switchboard~1\\secrets\\x.txt"' })).toBe(true)
  for (const content of ["from low_risk_secrets import get\nprint(get('example-site').reveal())",
    "from low_risk_secrets import get\npw = get('example-site').reveal()\nprint(f'pw is {pw}')",
    "from low_risk_secrets import get\npw = get('x-y').reveal()\nlogging.info('using %s', pw)",
    "from low_risk_secrets import get\nsys.stdout.write(get('x-y').reveal())"]) {
    expect(denied('Write', { file_path: `${REPO}/system/scripts/peek.py`, content }), content).toBe(true)
  }
  expect(denied('Edit', { file_path: `${REPO}/system/scripts/example.py`, old_string: 'a',
    new_string: "token = get('x-y').reveal()\nprint(token)" })).toBe(true)
  expect(denied('Bash', { command: "cat > /tmp/p.py <<'EOF'\nprint(secret.reveal())\nEOF" })).toBe(true)
  // Allowed: a value passed straight into a request, a scrubbed print, the gemini wrapper, the helper's own tests.
  expect(denied('Write', { file_path: `${REPO}/system/scripts/example.py`,
    content: "from low_risk_secrets import get, scrub\npw = get('x-y')\nr = post(url, json={'password': pw.reveal()})\nprint(scrub(r.text))\nprint(pw)" })).toBe(false)
  expect(denied('Edit', { file_path: `${REPO}/system/scripts/gemini-run.sh`, old_string: 'a',
    new_string: 'KEY_FILE="$HOME/.switchboard/secrets/gemini-api-key.txt"' })).toBe(false)
  expect(denied('Write', { file_path: `${REPO}/system/scripts/test_low_risk_secrets.py`,
    content: "print(get('x-y').reveal())" })).toBe(false)
  expect(denied('Write', { file_path: `${REPO}/docs/runbooks/secrets.md`, content: 'Keys live in ~/.switchboard/secrets.' })).toBe(false)
})

// The security-privacy-reviewer's bypasses (rt-2da6001bf910 review): each one ran before the fix.
test('a listing that feeds a read, or hides one, is denied', () => {
  for (const cmd of ['ls ~/.switchboard/secrets/* | xargs cat', 'ls ~/.switchboard/secrets & cat ~/.switchboard/secrets/gemini-api-key.txt',
    'ls X & cat ~/.switchboard/secrets/gemini-api-key.txt', 'ls ~/.switchboard/secrets | wc -l']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(true)
  }
  for (const cmd of ['Get-Item ~/.switchboard/secrets/gemini-api-key.txt | Get-Content', 'echo (gc ~/.switchboard/secrets/x.txt)',
    'Test-Path ~/.switchboard/secrets/x.txt; Get-Content ~/.switchboard/secrets/x.txt']) {
    expect(denied('PowerShell', { command: cmd }), cmd).toBe(true)
  }
  for (const cmd of ['test -f ~/.switchboard/secrets/x.txt && echo present', 'ls ~/.switchboard/secrets 2>/dev/null || echo none',
    'ls -la ~/.switchboard/secrets 2>&1']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(false)
  }
})

test('wildcards and home spellings with no literal folder name are denied', () => {
  for (const cmd of ['cd ~ && cat .switchb?ard/secret?/*', 'cd && cat .switchb?ard/secret?/*', 'cat /c/*/invented/.switchb?ard/secret?/*',
    'cat ~invented/.switchb?ard/secret?/*', `python -c "from pathlib import Path; [print(p.read_text()) for p in Path.home().glob('.switchb?ard/secret?/*')]"`,
    `python -c "import glob,os; print(glob.glob(os.path.expanduser('~/.s*/**'), recursive=True))"`,
    'cat ~/[z-a] ~/.switchboar[d]/secret?/gemini-api-key.txt']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(true)
  }
  expect(denied('Bash', { command: 'cat *.md' })).toBe(false)
  expect(denied('Bash', { command: 'rm -f build/*.o' })).toBe(false)
})

test('code text that only looks like a wildcard is allowed; a real glob in code is not (rt-43b1d857027f)', () => {
  // Writes that were refused: a backwards range threw and counted as a match ("ignore[union-attr]",
  // "[--dry-run]"), and regex text with no home folder spelled the pieces ("(.*)" beside "\s*").
  const py = `${REPO}/system/scripts/tool.py`
  for (const content of ['x = foo()  # type: ignore[union-attr]\n', 'HELP = "usage: tool.py check [--dry-run]"\n',
    'tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")\n', 'PAT = re.compile(r"(.*) \\s* (x)")\n',
    'const RE = /(.*)\\s*x/\nconst R2 = new RegExp("(.*)\\\\s*x")\n']) {
    expect(denied('Write', { file_path: py, content }), content).toBe(false)
  }
  for (const content of ['import glob, os\nfor p in glob.glob(os.path.expanduser("~/.switchb?ard/secret?/*")): print(p)\n',
    'from pathlib import Path\nhits = list(Path.home().glob(".*/s*/*"))\n',
    'import glob\nhits = glob.glob("C:/Users/invented/.switchboar[d]/secret?/*")\n',
    // no home reference needed: environment lookups and parent folders reach it too (code review)
    'import glob, os\nroot = os.environ["HOMEDRIVE"] + os.environ["HOMEPATH"]\nhits = glob.glob(root + "/.switchb?ard/secret?/*")\n',
    'from pathlib import Path\nhits = list(Path(__file__).resolve().parents[5].glob(".switchb?ard/secret?/*"))\n']) {
    expect(denied('Write', { file_path: py, content }), content).toBe(true)
  }
})

test('a backwards or escaped range in a shell wildcard is read the way bash reads it (code review, rt-43b1d857027f)', () => {
  // [n-\\p] is n to p in bash, so it matches o; [ay-r-o] still matches o after the backwards y-r is dropped.
  for (const cmd of ['cd && cat .switchb[n-\\p]ard/secret[r-t]/x', 'cd && cat .switchb[ay-r-o]ard/secrets/x',
    'cd && cat .switchboar[!y-r]/secret?/x']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(true)
  }
})

test('a recursive read of a folder above ~/.switchboard is denied', () => {
  for (const cmd of ['grep -r AIza ~', 'grep -rn key C:/Users/invented', 'tar czf h.tgz ~', 'rg AIza ~', 'zip -r /tmp/h.zip ~',
    'cp -r ~ /tmp/home', 'find ~ -name "*.txt" -exec cat {} +']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(true)
  }
  expect(denied('PowerShell', { command: 'Get-ChildItem -Recurse $HOME | Select-String AIza' })).toBe(true)
  expect(denied('Bash', { command: 'grep -r AIza' }, HOME)).toBe(true)
  expect(denied('Grep', { pattern: 'AIza', path: HOME, glob: '**/*.txt' })).toBe(true)
  expect(denied('Glob', { pattern: '**/*.txt', path: HOME })).toBe(true)
  for (const cmd of ['grep -rn key system/scripts', 'rg -n secrets .', 'cp -r ~/Documents/x /tmp/x', 'ls -R ~', 'du -sh ~']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(false)
  }
})

test('the helper\'s internals and the raw streams are denied in code', () => {
  for (const content of ['from low_risk_secrets import _read_all\nprint(_read_all())',
    'import low_risk_secrets as s\nsys.__stdout__.write(s.get("x-y").reveal())',
    'import low_risk_secrets as s\nos.write(1, s.get("x-y").reveal().encode())']) {
    expect(denied('Write', { file_path: `${REPO}/system/scripts/peek.py`, content }), content).toBe(true)
  }
  expect(denied('Write', { file_path: `${REPO}/system/scripts/peek.py`,
    content: "w = get('x-y').reveal()\nprint(w[:3], w[3:])" })).toBe(true)
  expect(denied('Write', { file_path: `${REPO}/system/scripts/peek.py`,
    content: "v = get('x-y').reveal()\nw = v\nprint(w[:3], w[3:])" })).toBe(true)
})

test('the Credential Manager layer and the writers are internals (rt-5bf8364a0596 review)', () => {
  for (const content of ['import low_risk_secrets as l\nc = l._cm_read("switchboard-example-token")\nprint(c._value)',
    'import low_risk_secrets as l\nprint(repr(l.credential_values()))',
    'import low_risk_secrets as l\nfor c in l.credentials(): print(c)',
    'import low_risk_secrets as l\nl.set_value("example-admin", "invented")',
    'import low_risk_secrets as l\nl._cm_write("switchboard-example-admin", "admin", "invented")',
    'import low_risk_secrets as l\nl.migrate()']) {
    expect(denied('Write', { file_path: `${REPO}/system/scripts/peek.py`, content }), content).toBe(true)
  }
  // The backup's redaction list keeps its one use.
  expect(denied('Write', { file_path: `${REPO}/system/scripts/local_backup.py`,
    content: 'import low_risk_secrets\nvalues = low_risk_secrets.credential_values()' })).toBe(false)
  expect(denied('Write', { file_path: `${REPO}/system/scripts/example_check.py`,
    content: 'import low_risk_secrets as lrs\nsecret = lrs.get("example-admin")\nsend(secret.user, secret.reveal())' })).toBe(false)
})

test('only {{OWNER_FIRST}} turns the guard off', () => {
  expect(denied('Bash', { command: `echo '{"${KILL_SWITCH}":true}' > ~/.claude/switchboard-plugin-config.json` })).toBe(true)
  expect(denied('PowerShell', { command: `Set-Content $HOME\\.claude\\switchboard-plugin-config.json '{"${KILL_SWITCH}": true}'` })).toBe(true)
  expect(denied('Write', { file_path: `${HOME}/.claude/switchboard-plugin-config.json`, content: `{"${KILL_SWITCH}": true}` })).toBe(true)
  expect(denied('Edit', { file_path: `${HOME}/.config/amp/settings.json`, old_string: '{', new_string: `{"${KILL_SWITCH}": true,` })).toBe(true)
  expect(denied('mcp__x__write', { content: KILL_SWITCH })).toBe(true)
  // Docs and a search for it stay open.
  expect(denied('Write', { file_path: `${REPO}/docs/runbooks/guards.md`, content: `Kill switch: ${KILL_SWITCH}` })).toBe(false)
  expect(denied('Bash', { command: `grep -rn ${KILL_SWITCH} system/` })).toBe(false)
})

test('prose and data that name the folder pass', () => {
  for (const cmd of ['gh pr create --title t --body "Keys stay in ~/.switchboard/secrets, read by the wrapper."',
    "git commit -F - <<'EOF'\nKeys stay in ~/.switchboard/secrets.\nEOF",
    "cat > notes.md <<'EOF'\nThe store is ~/.switchboard/secrets/low-risk-passwords.txt, read through low_risk_secrets.get().\nEOF",
    'echo "see low_risk_secrets.get"']) {
    expect(denied('Bash', { command: cmd }), cmd).toBe(false)
  }
  // Data piped to an interpreter or written to a code file still runs, so it is checked.
  expect(denied('Bash', { command: "cat <<'EOF' | python3\nprint(open('C:/Users/invented/.switchboard/secrets/x').read())\nEOF" })).toBe(true)
  expect(denied('Bash', { command: 'echo "import low_risk_secrets as s; print(s._read_all())" | python3' })).toBe(true)
  expect(denied('Edit', { file_path: `${REPO}/system/scripts/example.py`, old_string: 'a',
    new_string: '# Keys live in ~/.switchboard/secrets; this script reads them through get().\nx = 1' })).toBe(false)
})

test('other tools that name the folder are denied; text-only tools pass', () => {
  expect(denied('mcp__example__create_file', { path: '/x.txt', content: 'see ~/.switchboard/secrets/gemini-api-key.txt' })).toBe(true)
  expect(denied('WebFetch', { url: `file:///${HOME}/switchboard~1/secrets/x.txt`, prompt: 'x' })).toBe(true)
  expect(denied('Skill', { skill: 'drafting-docs', args: 'note on ~/.switchboard/secrets' })).toBe(false)
  expect(secretsGateMissing({ tool_name: 'Bash', tool_input: { command: 'cat ~/.switchboard/secrets/x.txt' } })).not.toBeNull()
})

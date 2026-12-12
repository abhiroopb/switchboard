# Browser sign-in

An optional module that lets an agent sign in to an ordinary website in your own browser, with a login from your
password manager. The password never shows up in a chat, a log, a command line or the terminal. Chrome is the main
target, and Brave and Edge work the same way. Nothing here runs until you install it.

## What it does

An agent that needs to be signed in somewhere (a store, a dashboard, a utility account) runs one command:

```
python3 system/browser-signin/browser_signin.py signin example.com
```

That command asks your password manager's CLI for the one login saved for that site. It hands the login to a small
extension in your browser, which opens the site's sign-in page in a background tab, fills the user name and
password, and presses the form's own Sign in button. The agent gets back one line, such as `signed-in`,
`needs-you` or `refused`, and never the login itself. Your browser now holds the session, so the agent carries on
in that site as you.

```
browser_signin.py ──> local channel (yours only) ──> signin_host.py ──> extension ──> the sign-in form
      ^                (named pipe / 0600 socket)    (the browser starts it)  (fills, presses Sign in)
      └── your password manager's CLI (Bitwarden, 1Password or Dashlane)
```

## Why it is safe

The checks below hold in the extension and in the command, so a mistake on one side is caught by the other.

- **Exact host only.** A login is filled only on the site's exact https sign-in host, on the standard port. A page
  that redirects to another host gets nothing, and the command reports `needs-you`. A sign-in URL with an explicit
  port (even `:443`) is refused.
- **One frame, on the right site all the way up.** A value goes to exactly one frame: the one that showed the field,
  addressed by its document ID, so a frame that navigated in between gets nothing. That frame must be on an exact
  host, and so must every frame above it (`location.ancestorOrigins`). A sign-in host's page framed inside some other
  site gets nothing, and so does another site's form framed inside the sign-in page. Looking for the form carries
  no value at all.
- **Password fields only.** The password goes only into a real `type=password` field. A text box labelled "Password"
  never gets it.
- **It reads nothing back.** The extension never reads a field's value, cookies, storage or page text. It reports
  booleans (a user field is here, a password field is here, a bot check is here) and nothing else.
- **Its own tabs only.** It acts only on background tabs it opened itself. It never touches the tabs you are using.
- **Nobody else can talk to it.** It has no content scripts, no web-accessible resources and no
  `externally_connectable`, so web pages cannot reach it. Only its native host can, and the browser starts that host
  only for this extension's exact ID. The host and the command talk over a local channel:
  - **Windows:** a named pipe with a random name, kept in your own app-data folder. Its access list admits only
    your account and SYSTEM, it rejects remote clients, and it is created as the first instance of that name, so a
    pipe somebody else made first is refused, never joined. The command opens it for identification only and checks
    that the process serving it runs as you before it sends anything.
  - **macOS and Linux:** a 0600 unix socket in a 0700 folder you own.

  Both ends prove a shared key (HMAC-SHA256) on every connection, and messages are plain JSON.
- **Sensitive sites are never filled.** `deny-default.json` is a blocklist of email, banks, credit unions and
  brokerages, payment, tax, password managers and account security. Those sites are refused whatever your vault
  holds or a request says. An entry blocks itself and every host under it, nothing more. `chase.com` blocks
  `secure.chase.com`, while `pay.amazon.com` blocks only that host, so `www.amazon.com` still works. Because it is a
  blocklist, a sensitive site it does not name is not blocked: add your own bank, credit union or anything else to
  `~/.switchboard/signin-deny.txt`, one domain per line. Shared hosting (`github.io`, `vercel.app` and the like) is
  refused too, because one domain there holds many strangers' sites.
- **No secrets anywhere.** The value is read from the CLI's output inside the process and sent once over the local
  channel. It is never printed, logged, put on a command line or written to disk. The log
  (`~/.switchboard/logs/site-signins.jsonl`) records the site, the status and the time. Provider errors name the exit
  code, never the CLI's output.
- **Agents sign in only where you asked.** A worker (with `SWITCHBOARD_WORKER_TASK_ID` set) may sign in only to a site
  its own brief names, and a scheduled job never signs in, because nobody is there to see what happens. This guards
  against mistakes and against instructions injected into an agent by a web page or an email. It is not a security
  boundary: anything running as you can set or clear those variables.
- **Only committed code runs in your browser.** Install and update copy the files exactly as committed at HEAD
  (`git show HEAD:<path>`), wherever the module sits in your checkout, never the files on disk. An edit nobody
  committed never reaches your browser, even one git is told to ignore. They refuse outright when the module is not
  in a git checkout, the checkout has no commit, or a file is not committed.
- **It stops where you should take over.** A bot check, a passkey or Windows Hello prompt, or a code step ends the
  run with `needs-you`. If the site shows the form again after a submit, the run stops with `rejected` and never
  retries.

What it does not protect against: a program already running as your own OS user can read the channel key and edit
the installed files. The command checks the installed copy against the repo before each run, but this design guards
against mistakes and injected instructions, not malware on your machine.

## Pick a password manager

| Provider | CLI | Cost of the CLI | How switchboard reads it |
|---|---|---|---|
| **Bitwarden (default)** | `bw` | Free, on every plan | `bw list items --url <site>` with a session key in `BW_SESSION` |
| 1Password | `op` | Needs a paid 1Password plan | `op item list` then `op item get --reveal`, signed in through the app or a service account |
| Dashlane | `dcli` | Some plans only, and the CLI can read but not add items | `dcli password url=<site> -o json` |

**Why Bitwarden is the default.** It is the most widely used password manager with an official CLI on its free plan,
and it is open source and runs on Windows, macOS and Linux. It also makes the safest setup easy. Create a separate
free Bitwarden account for your agent, or a free two-person organization collection, and put only the logins you
want it to use there. The rest of your vault is never in reach, even when the agent's vault is unlocked. 1Password
supports the same pattern with a service account scoped to one vault, but its CLI needs a paid plan. Dashlane's CLI
reads only, and some plans gate it.

Pick one with `SWITCHBOARD_SIGNIN_PROVIDER` (`bitwarden`, `1password` or `dashlane`), or `"provider"` in
`~/.switchboard/signin-sites.json`.

### Bitwarden

1. Install the CLI: <https://bitwarden.com/help/cli/> (for example `winget install Bitwarden.CLI`,
   `brew install bitwarden-cli` or `npm install -g @bitwarden/cli`).
2. `bw login` once, with the agent account.
3. Unlock it for each session. `bw unlock --raw` prints a session key, and you keep it in `BW_SESSION` for that shell:
   `export BW_SESSION="$(bw unlock --raw)"` (PowerShell: `$env:BW_SESSION = (bw unlock --raw)`). The session key is
   not your master password, and switchboard never stores the master password. To keep the key between shells, put
   it in your OS keychain (Windows Credential Manager, macOS Keychain, libsecret) and load it into `BW_SESSION` from
   your shell profile. Lock again any time with `bw lock`.
4. Share into the agent account only the logins you want it to use, each with the site's address saved in its URI.

### 1Password

1. Install the CLI: <https://developer.1password.com/docs/cli/get-started/>.
2. Sign in through the desktop app integration (`op signin`), or create a service account that can read one vault
   only and set `OP_SERVICE_ACCOUNT_TOKEN`. Set `OP_VAULT` to read that one vault.
3. `SWITCHBOARD_SIGNIN_PROVIDER=1password`.

### Dashlane

1. Install the CLI: <https://cli.dashlane.com/>, then run `dcli sync` once by hand to sign in.
2. For non-interactive runs, register a device and set `DASHLANE_SERVICE_DEVICE_KEYS` from your keychain.
3. `SWITCHBOARD_SIGNIN_PROVIDER=dashlane`.

Every provider needs **exactly one** saved login per site. None or several is refused, never guessed.

## Install

```
python3 system/browser-signin/browser_signin.py install
```

This copies the extension and its native host into a folder of your own, outside the repo
(`%LOCALAPPDATA%\switchboard` on Windows, `~/Library/Application Support/switchboard` on macOS,
`~/.local/share/switchboard` on Linux). Every file comes from HEAD. It registers the host for Chrome, Brave and Edge. On Windows that is under
`HKCU\Software\Google\Chrome\NativeMessagingHosts`, `HKCU\Software\Chromium\NativeMessagingHosts` (which Brave reads)
and `HKCU\Software\Microsoft\Edge\NativeMessagingHosts`. On macOS and Linux it is each browser's
`NativeMessagingHosts` folder. Use `--browsers chrome` to register one browser only.

Use one browser for sign-ins at a time. If the extension runs in two browsers at once, the first one whose
extension connects keeps the channel. The second browser's host steps aside: it exits and writes
`host-status.json`, which `status` shows. Load the extension in the browser you use, or register only that browser
with `--browsers`.

Then load the extension once. This is the only click the module ever needs.

1. Open `chrome://extensions` (`brave://extensions`, `edge://extensions`) and turn on **Developer mode** at the top
   right.

   ![Developer mode switch on the Extensions page](images/browser-signin/1-developer-mode.png)

2. Click **Load unpacked**. In the folder picker, choose the `signin-extension` folder that `install` printed (for
   example `%LOCALAPPDATA%\switchboard\signin-extension`).

   ![Load unpacked button](images/browser-signin/2-load-unpacked.png)

3. The **switchboard sign-in** card appears, with the ID `hocdgojaoecaglpldielpdbdkkdicpon`. Leave Developer mode on,
   because an unpacked extension runs only while it is on.

   ![The loaded extension card](images/browser-signin/3-extension-loaded.png)

4. Check it: `python3 system/browser-signin/browser_signin.py status` shows `"connected": true` and your provider as
   `"ready": true`.

## Your sites

A domain with exactly one saved login works with no setup: `signin example.com` opens the login's saved website and
fills it there. Add an entry to `~/.switchboard/signin-sites.json` when the sign-in page is on a different host from
the saved website, or needs a particular start page. `system/browser-signin/sites.example.json` is a sample.

```json
{"provider": "bitwarden",
 "sites": {"example": {"hosts": ["login.example.com"], "start_url": "https://login.example.com/signin"}}}
```

`hosts` lists the exact sign-in hosts, all on one domain. `start_url` must be https on one of them, with no port.
`browser_signin.py list` shows each entry and anything wrong with it.

## Updates

Updates need no clicks. When you pull or commit a new version, the next `signin` (or `browser_signin.py update`)
copies the files as committed at HEAD into your install folder. Uncommitted edits are never copied. It then asks the running extension to reload itself through its
native host, so the new code runs at once. If the browser is closed, it loads the new files when it next starts, and
the first sign-in after that reloads once more. You load the extension by hand only once.

## Troubleshooting

| You see | Do this |
|---|---|
| `the sign-in extension is not connected` | Open the browser. Check the card is on in `chrome://extensions` and Developer mode is on. Then run `install` again. |
| `Bitwarden is locked` | `bw unlock --raw`, and put the key it prints in `BW_SESSION` for this shell. |
| `no login saved for example.com` | Save one (or share it into the agent account) with the site's address in its URI. |
| `2 logins saved for example.com` | Keep exactly one for that domain in the vault switchboard reads. |
| `... is on the deny list` | That kind of site is never filled. Sign in yourself. |
| `the page went to <host>, which is not one of the site's exact sign-in hosts` | If that host belongs to the same site, add it to the site's `hosts` in `signin-sites.json`. |
| `needs-you` with a bot check, passkey or code | Finish that step yourself in the browser. The session then works for the agent too. |
| `rejected` | The site showed the form again: the saved password is probably out of date. Nothing was retried. |
| `... is not committed at HEAD` or `not in a git checkout` | Install only from a git checkout with the module committed. Edits on disk are never installed: commit them, then run `update`. |
| `status` shows `another browser's sign-in host already serves the channel` | The extension is running in two browsers. Close the other one, or remove the extension there. |
| `start_url has an explicit port` | Use the site's standard https address. Sign-in pages on other ports are never filled. |
| `the process serving the sign-in channel is not running as you` | Something else took the channel's name. Nothing was sent. Run `install` again, which keeps the random name, then restart the browser. |
| The card shows an error after an update | Run `browser_signin.py update`, then click the card's reload arrow once. |

## Uninstall

```
python3 system/browser-signin/browser_signin.py uninstall
```

This removes the installed folder and the host registrations. Then click **Remove** on the card in
`chrome://extensions`.

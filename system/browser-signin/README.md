# Browser sign-in (optional)

Signs an agent in to an ordinary website in your own browser, using one login from your password manager, without
the password ever appearing in a chat, a log, a command line or the terminal. Chrome first; Brave and Edge work the
same way. Off until you install it.

The full guide, with screenshots, is [docs/browser-signin.md](../../docs/browser-signin.md).

| File | What it is |
|---|---|
| `browser_signin.py` | The command: `install`, `status`, `list`, `check <site>`, `signin <site>`, `update`, `uninstall`. Prints one JSON line of status, never a value. |
| `providers.py` | Where a login comes from: Bitwarden (default), 1Password or Dashlane, each through its own CLI. |
| `signin_host.py` | The native messaging host the browser starts. Relays JSON requests between `browser_signin.py` and the extension over a channel only your user can open: a randomly named pipe with an owner-only access list on Windows, a 0600 socket elsewhere. |
| `extension/` | The fill-only MV3 extension you load once with Load unpacked. |
| `deny-default.json` | The blocklist of sites never filled: email, banks, credit unions and brokerages, payment, tax, password managers, account security. An entry blocks itself and its subdomains only. Add your own in `~/.switchboard/signin-deny.txt`. |
| `sites.example.json` | A sample `~/.switchboard/signin-sites.json`. |
| `test_browser_signin.py`, `test_background.js` | Unit tests: `python3 -m unittest system/browser-signin/test_browser_signin.py` and `node system/browser-signin/test_background.js`. |

Install and update copy the files committed at HEAD (`git show`), never the files on disk, and refuse outside a git
checkout. In a clone of the kit they are already committed; your own edits reach the browser once you commit them.

Quick start:

```
bw login                                    # once; then each session:
export BW_SESSION="$(bw unlock --raw)"      # PowerShell: $env:BW_SESSION = (bw unlock --raw)
python3 system/browser-signin/browser_signin.py install
#   then in Chrome: chrome://extensions, Developer mode on, Load unpacked, pick the folder install printed
python3 system/browser-signin/browser_signin.py status
python3 system/browser-signin/browser_signin.py signin example.com
```

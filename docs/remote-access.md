# Remote access (optional)

Reach the Windows computer that runs switchboard from your phone, wherever you are: answer the Inbox from the Switchboard Remote app, and see the whole screen with RustDesk when you need it. Everything travels over your own [Tailscale](https://tailscale.com) network, so nothing on the computer is open to the internet.

It is off until you run it. Each step can be picked on its own, shows what it will do first, is safe to run again, and has an undo.

## What you need

- **The computer:** Windows 10 or 11 (Home is fine) running switchboard, with an account that can approve one admin prompt.
- **A phone:** Android for the Switchboard Remote app. RustDesk and Tailscale also run on iPhone.
- **A Tailscale account:** the free plan is enough. You sign in yourself; nothing here signs in for you.

## Set it up

From the switchboard folder, in PowerShell:

```powershell
pwsh -NoProfile -File system\remote-access\remote-access.ps1            # the plan: shows every step, changes nothing
pwsh -NoProfile -File system\remote-access\remote-access.ps1 -Apply     # does it
```

Windows asks for admin once, for the five admin steps. The rest runs in your own window. To pick steps, add `-Only` (or `-Skip`) with step names, for example `-Only tailscale-install,tailscale-signin`.

| Step | Admin | What it does |
|---|---|---|
| `tailscale-install` | yes | Installs Tailscale from winget, or from Tailscale's own signed installer when winget is missing. Skipped when Tailscale is already installed. |
| `tailscale-service` | yes | Tailscale's service starts with Windows and restarts after any failure. |
| `rustdesk-install` | yes | Downloads the latest RustDesk MSI from its GitHub release and installs it only if its SHA-256 matches the one GitHub publishes and its code signature is valid. Its service stays stopped until `rustdesk-harden` finishes. |
| `firewall` | yes | Windows Firewall blocks RustDesk's port from any address outside Tailscale and on every network adapter except Tailscale's. It runs before RustDesk starts. Add `-PhoneIp <your phone's Tailscale IP>` to allow only your phone. |
| `rustdesk-harden` | yes | Writes RustDesk's settings into its service's own settings file and reads each one back: direct IP access on port 21118 for Tailscale addresses only, a permanent password you choose (typed twice, never shown or saved by the script), no public ID server or relay, no remote config changes, no LAN discovery, and unused features (tunnel, printer, camera, terminal, auto-update) off. Then RustDesk starts with Windows and restarts after failures. |
| `tailscale-signin` | no | Runs `tailscale up --unattended`: Tailscale's sign-in page opens in your browser and you sign in to your own tailnet. Unattended mode keeps it connected after you sign out of Windows. |
| `tailscale-policy` | no | Writes a phone-only access policy, with its own tests, to paste into the Tailscale admin console, and lists the console settings to check. It names only phones signed in as you (add `-PhoneName <its Tailscale name>` to name one). Until you paste it, your tailnet's own policy applies, which by default lets every device in it reach this computer. |
| `tailscale-watchdog` | no | A task every 5 minutes: if Tailscale has been down for 10 minutes, it starts the Tailscale app again. It never changes Tailscale's settings. |
| `inbox` | no | Keeps the switchboard Inbox server running and publishes it to your tailnet only with `tailscale serve` on port 8443. Funnel (the internet) stays off. The server listens on 127.0.0.1, so other programs on this computer can reach it too, like any local service. |
| `phone-app` | no | Shows where to download Switchboard Remote, and how to keep it updated with Obtainium. |
| `pair` | no | Shows a one-time QR code. Scan it in Switchboard Remote to pair the phone with this computer. |

### In the Tailscale admin console

The `tailscale-policy` step prints these, and writes the policy to `%LOCALAPPDATA%\switchboard\remote-access\tailscale-policy.hujson`:

1. **Access controls.** Paste the policy and save. Its tests run on save and fail if your phone loses access or gets more than it needs. If you already have a policy, merge its `hosts`, `grants` and `tests` entries instead.
2. **Key expiry.** On this computer, choose Disable key expiry, so it never drops off the tailnet while you are away. Leave expiry on for phones.
3. **A generic machine name.** With HTTPS certificates on, the machine name appears in public certificate logs.
4. **HTTPS certificates.** Turn them on under DNS. The Inbox uses `tailscale serve` over https.
5. **Device approval.** Turn it on under Settings, Device management, so a new device needs your OK.
6. **Your phone.** Install Tailscale, sign in to the same tailnet, then run the `tailscale-policy` step again so the policy names it.

### On the phone

1. **Tailscale.** Install it from your app store and sign in to the same tailnet.
2. **Switchboard Remote.** Download the APK from [its latest release](https://github.com/abhiroopb/switchboard-remote/releases/latest), or add `https://github.com/abhiroopb/switchboard-remote` in [Obtainium](https://github.com/ImranR98/Obtainium) so updates arrive on their own. Compare the signing fingerprint in the app's README before the first install.
3. **Pair.** Run the `pair` step at the computer and scan the code in the app.
4. **RustDesk (optional).** Install RustDesk, connect to the computer's Tailscale IP (`tailscale ip -4` on the computer) and enter your RustDesk password. RustDesk by its numeric ID does not work: that would go through RustDesk's public servers, which this setup turns off.

Turn Wi-Fi off on the phone and check all three over mobile data before you rely on them.

### Options

- **`-PhoneIp <ip>`:** RustDesk's port accepts only your phone's Tailscale address. Recommended once the phone is on the tailnet.
- **`-UpdateRustDesk`:** installs RustDesk's latest release (same hash and signature checks), then sets it up again. RustDesk's own auto-update stays off, so run `-Apply -UpdateRustDesk -Only rustdesk-install,rustdesk-harden` when `-Status` says it is behind.
- **`-AllowPublicRelay`:** not recommended. It turns RustDesk's public ID server and relay back on and drops the Tailscale-only address list, so RustDesk is reachable through RustDesk's public servers, guarded by its password alone.
- **`-PasswordEnv <name>`:** reads the RustDesk password from an environment variable (12 characters or more) instead of asking. It works only from an admin PowerShell, and the variable is cleared once read.

## Travel mode, light

For leaving the computer at home. Nothing is on by default, and each setting is a separate toggle:

```powershell
pwsh -NoProfile -File system\remote-access\travel-light.ps1                     # the plan: what each toggle does, which apps it found
pwsh -NoProfile -File system\remote-access\travel-light.ps1 on -KeepAwake -ScreenOffLock
pwsh -NoProfile -File system\remote-access\travel-light.ps1 on                  # asks about each toggle
pwsh -NoProfile -File system\remote-access\travel-light.ps1 status
pwsh -NoProfile -File system\remote-access\travel-light.ps1 off                 # undoes everything it changed
```

| Toggle | What changes | What "off" does |
|---|---|---|
| `-KeepAwake` | On mains power the computer never sleeps or hibernates. Battery settings are not touched. | Puts back the sleep and hibernate times it recorded. |
| `-ScreenOffLock` | On mains power the screen turns off after `-ScreenMinutes` (default 10) and the session locks at the same time. | Puts back the screen-off time and screen saver settings. |
| `-PauseUpdates` | Pauses Windows Update for 7 days and renews the pause daily, so no update restarts the computer while you are away. One admin prompt. Windows stops honoring pauses after 35 days in a row. | Removes the renewal and resumes updates, or keeps a pause you had set yourself before. |

App steps appear only for apps found on the computer (`-Apps tailscale,rustdesk,...`). Tailscale, RustDesk and switchboard get a check that they are ready, with no change. Dropbox and OneDrive can be closed while you are away and are opened again at `off`, only if they were running. Nothing touches BIOS, drivers or services beyond what you pick.

## Check it

```powershell
pwsh -NoProfile -File system\remote-access\remote-access.ps1 -Status
pwsh -NoProfile -File system\remote-access\tailscale-watchdog.ps1 -Once -NoAction
```

## Undo

```powershell
pwsh -NoProfile -File system\remote-access\remote-access.ps1 -Undo              # every step, newest first
pwsh -NoProfile -File system\remote-access\remote-access.ps1 -Undo -Uninstall   # and removes Tailscale and RustDesk if this script installed them
pwsh -NoProfile -File system\remote-access\remote-access.ps1 -Undo -Only firewall
```

Undoing only the firewall step also stops RustDesk, so it is never reachable without the rules. Undo removes the firewall rules, the watchdog task, `tailscale serve` on 8443, the pairing and the policy file, and puts back the service settings it recorded. RustDesk's options go back to their old values with its service stopped, so RustDesk is never left reachable with weaker settings than it had. Apps you installed yourself are never uninstalled. Your tailnet keeps whatever policy you saved in the admin console.

## Troubleshooting

- **"winget is missing".** The script falls back to Tailscale's signed installer. For RustDesk it needs internet access to GitHub.
- **RustDesk was left stopped and Disabled.** A RustDesk step failed, so the setup closed it rather than leave it half set up. Read the line above that message, fix it, and run `-Apply -Only rustdesk-harden` again.
- **The RustDesk password and command-line logging.** RustDesk takes its password only as a command-line argument, so a computer that records process command lines (Windows process auditing, Sysmon, some security tools) keeps it in that log. Change it in RustDesk after setup if that applies to you.
- **"RustDesk did not accept the password".** RustDesk refuses short or simple passwords. Use at least 12 characters and run the step again.
- **The phone cannot reach the Inbox.** Check Tailscale is on in the phone, `tailscale serve status` on the computer lists 8443, and the policy's tests passed when you saved it. `-Status` shows each step.
- **RustDesk connects at home but not away.** Connect by the computer's Tailscale IP, never by RustDesk ID. Check the firewall step ran after Tailscale was signed in (it adds the adapter block then).
- **The computer drops off the tailnet after a few months.** Key expiry is still on for it. Disable it in the admin console.
- **A new network adapter.** A USB Ethernet adapter or a phone tether added after setup is not covered until you run `-Apply -Only firewall` again. `-Status` names it.
- **Security updates while away.** Pausing updates also holds back Windows security fixes, for up to 35 days. Keep the pause for the trip only, and let updates install when you are back.
- **Updates installed anyway.** Windows allows 35 days of pause in a row. Turn travel mode off, let updates install, then turn it on again.
- **An agent says it cannot run this.** That is on purpose: these scripts change who can reach the computer, so a person runs them. Agents may show the plan and the status only.

## How it was tested

`.github/workflows/remote-access.yml` runs on every change: on a fresh Windows machine it installs Tailscale and RustDesk for real, checks each step, re-runs to show nothing changes, turns travel mode on and off, and undoes everything back to the starting state. On a fresh Android emulator it installs Switchboard Remote from its public release, then pairs a test build of the same version with this kit's Inbox server and answers a card. No Tailscale account is used there, so the sign-in step is the one part tested by hand.

<#
.SYNOPSIS
  Optional remote access for a Windows computer running switchboard: reach it from your phone over your own
  Tailscale network, with RustDesk for the screen and the Switchboard Remote app for the Inbox.

.DESCRIPTION
  Off until you run it. With no switch it only prints the plan (a dry run that needs no admin and changes nothing).
  Every step can be picked on its own, is safe to run again, and has an undo.

  Steps (admin steps share one UAC prompt):
    tailscale-install   admin  Install Tailscale from winget, unless it is installed.
    tailscale-service   admin  Tailscale's service starts with Windows and restarts on any failure.
    rustdesk-install    admin  Install RustDesk from its official GitHub release MSI, checked against GitHub's published
                               SHA-256 and a valid code signature. Its service stays stopped until rustdesk-harden ends.
    rustdesk-harden     admin  RustDesk options written into the service's own settings file, each read back: direct IP
                               access on port 21118 for Tailscale addresses only, a permanent password you choose, no
                               public ID or relay (unless -AllowPublicRelay), no remote config changes, no LAN discovery,
                               unused features off. Then the password, then the service on Automatic with restarts.
    firewall            admin  Windows Firewall blocks RustDesk's port from anything outside Tailscale, and from every
                               network adapter except Tailscale's. -PhoneIp narrows it to your phone's own address.
    tailscale-signin    you    `tailscale up --unattended`: Tailscale's sign-in page opens in your browser. You sign in
                               to your own tailnet; nothing signs in for you.
    tailscale-policy    you    Writes a phone-only access policy with its own tests for you to paste into the Tailscale
                               admin console, and lists the console settings to check (key expiry, device approval).
    tailscale-watchdog  you    A task every 5 minutes: if Tailscale is down for 10 minutes, it starts the Tailscale app
                               again. It never changes Tailscale's settings.
    inbox               you    The switchboard Inbox server task, and `tailscale serve` on port 8443 (tailnet only),
                               so the phone app can reach it.
    phone-app           you    Prints the Switchboard Remote download link and the Obtainium link for updates.
    pair                you    Pairs your phone with the Inbox server (a QR code on this screen).

.EXAMPLE
  pwsh -NoProfile -File system/remote-access/remote-access.ps1                 # the plan; changes nothing
  pwsh -NoProfile -File system/remote-access/remote-access.ps1 -Apply          # every step
  pwsh -NoProfile -File system/remote-access/remote-access.ps1 -Apply -Only tailscale-install,tailscale-signin
  pwsh -NoProfile -File system/remote-access/remote-access.ps1 -Status
  pwsh -NoProfile -File system/remote-access/remote-access.ps1 -Undo           # undoes what this script changed
  pwsh -NoProfile -File system/remote-access/remote-access.ps1 -Undo -Uninstall  # and removes the apps it installed
#>
param(
    [switch]$Apply,
    [switch]$Status,
    [switch]$Undo,
    [switch]$Uninstall,
    [string[]]$Only = @(),
    [string[]]$Skip = @(),
    [string[]]$PhoneIp = @(),
    [string]$PhoneName = 'Phone',
    [switch]$AllowPublicRelay,
    [switch]$UpdateRustDesk,
    [string]$PasswordEnv = '',
    [switch]$NonInteractive,
    [switch]$Json,
    [ValidateSet('All', 'Admin', 'User')][string]$Part = 'All',
    [string]$StateDir = '',
    [switch]$Relaunched
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2
$PhoneNameGiven = $PSBoundParameters.ContainsKey('PhoneName')

# ------------------------------------------------------------------------------------------------ settings
$AllSteps = @('tailscale-install', 'tailscale-service', 'rustdesk-install', 'firewall', 'rustdesk-harden',
              'tailscale-signin', 'tailscale-policy', 'tailscale-watchdog', 'inbox', 'phone-app', 'pair')
$AdminSteps = @('tailscale-install', 'tailscale-service', 'rustdesk-install', 'firewall', 'rustdesk-harden')
$AppRepo = 'https://github.com/abhiroopb/switchboard-remote'
$Tailscale = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
$TailscaleIpn = Join-Path $env:ProgramFiles 'Tailscale\tailscale-ipn.exe'
$RustDesk = Join-Path $env:ProgramFiles 'RustDesk\rustdesk.exe'
$RustDeskPort = 21118
$InboxPort = 9791
$InboxTsPort = 8443
$FwGroup = 'Switchboard remote access'
$TaskPath = '\switchboard\'
$WatchdogTask = 'switchboard-tailscale-watchdog'
$AdminRoot = Join-Path $env:ProgramData 'switchboard\remote-access'
$TailnetV4 = '100.64.0.0/10'
$TailnetV6 = 'fd7a:115c:a1e0::/48'
$NonTailnetV4 = @('0.0.0.0-100.63.255.255', '100.128.0.0-255.255.255.255')
$NonTailnetV6 = @('::-fd7a:115c:a1df:ffff:ffff:ffff:ffff:ffff', 'fd7a:115c:a1e1::-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff')

$Repo = (& git -C $PSScriptRoot rev-parse --show-toplevel 2>$null)
if (-not $Repo) { $Repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path }
$Repo = "$Repo" -replace '/', '\'
if (-not $StateDir) { $StateDir = Join-Path $env:LOCALAPPDATA 'switchboard\remote-access' }
$UserState = Join-Path $StateDir 'state.json'
$AdminState = Join-Path $AdminRoot 'state.json'
$PolicyFile = Join-Path $StateDir 'tailscale-policy.hujson'

function Get-RustDeskOptions {
    $o = [ordered]@{
        'direct-server'                    = 'Y'
        'direct-access-port'               = "$RustDeskPort"
        'approve-mode'                     = 'password'
        'verification-method'              = 'use-permanent-password'
        'allow-remote-config-modification' = 'N'
        'enable-lan-discovery'             = 'N'
        'enable-tunnel'                    = 'N'
        'enable-remote-printer'            = 'N'
        'enable-camera'                    = 'N'
        'enable-terminal'                  = 'N'
        'allow-auto-update'                = 'N'
    }
    if (-not $AllowPublicRelay) {
        # No public ID server and no relay: RustDesk answers only direct connections to this computer's Tailscale
        # address. The whitelist would block relayed connections, so it is set only in this mode.
        $o['whitelist'] = $TailnetV4
        $o['custom-rendezvous-server'] = '127.0.0.1'
        $o['relay-server'] = '127.0.0.1'
    }
    $o
}
# The options that keep RustDesk private. If RustDesk drops one of these after it starts, the setup stops it again.
$RustDeskHardKeys = @('direct-server', 'direct-access-port', 'approve-mode', 'verification-method',
                      'allow-remote-config-modification', 'whitelist', 'custom-rendezvous-server', 'relay-server')

. (Join-Path $PSScriptRoot 'RustDeskConfig.ps1')

# ------------------------------------------------------------------------------------------------ helpers
$script:Lines = New-Object System.Collections.Generic.List[object]
$script:Failed = $false
$script:DryRun = -not ($Apply -or $Undo)

function Say([string]$m) { if (-not $Json) { Write-Host $m }; $script:Lines.Add($m) }
function Test-Admin { ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) }
function Find-Python {
    foreach ($n in 'python3', 'python', 'py') {
        $c = Get-Command $n -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($c -and $c.Source -notmatch 'WindowsApps') { return $c.Source }
    }
    $null
}
function Find-Shell { $p = Get-Command pwsh -ErrorAction SilentlyContinue; if ($p) { $p.Source } else { (Get-Command powershell).Source } }

function Read-State([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) { return @{} }
    try {
        $o = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
        $h = @{}
        foreach ($p in $o.PSObject.Properties) { $h[$p.Name] = $p.Value }
        return $h
    } catch { return @{} }
}
function Save-State([string]$path, [hashtable]$state) {
    $dir = Split-Path -Parent $path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    ($state | ConvertTo-Json -Depth 6) | Set-Content -LiteralPath $path -Encoding UTF8
}
function Get-StatePath([string]$step) { if ($AdminSteps -contains $step) { $AdminState } else { $UserState } }
function Get-Record([string]$step) { $s = Read-State (Get-StatePath $step); if ($s.ContainsKey($step)) { $s[$step] } else { $null } }
function Set-Record([string]$step, $value) {
    $path = Get-StatePath $step
    $s = Read-State $path
    if ($null -eq $value) { $s.Remove($step) } else { $s[$step] = $value }
    Save-State $path $s
}
function Get-Prop($obj, [string]$name) {
    if ($null -eq $obj) { return $null }
    if ($obj -is [hashtable]) { return $obj[$name] }
    $p = $obj.PSObject.Properties[$name]
    if ($p) { $p.Value } else { $null }
}

function Get-TailscaleStatus {
    if (-not (Test-Path $Tailscale)) { return $null }
    try { return (& $Tailscale status --json 2>$null | Out-String | ConvertFrom-Json) } catch { return $null }
}
function Test-TailscaleUp { $st = Get-TailscaleStatus; return ($st -and $st.BackendState -eq 'Running') }

# Rights that let an account change a folder or what is in it (read and execute bits left out on purpose).
$SidAdmins = 'S-1-5-32-544'; $SidSystem = 'S-1-5-18'; $SidUsers = 'S-1-5-32-545'
$WriteBits = [int64](0x2 -bor 0x4 -bor 0x10 -bor 0x40 -bor 0x100 -bor 0x10000 -bor 0x40000 -bor 0x80000 -bor 0x10000000 -bor 0x40000000)
function Get-SidOf($identity) { try { $identity.Translate([Security.Principal.SecurityIdentifier]).Value } catch { [string]$identity } }
# Admin-only folders under ProgramData. Any account may create a folder there and then owns it, so the parent
# C:\ProgramData\switchboard is locked too, and anything made inside before the lock is taken over and made to
# inherit the locked permissions. A junction or link anywhere in the tree stops the step.
function Get-FolderProblems([string]$dir) {
    if ((Get-Item -LiteralPath $dir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { return @('is a junction or link') }
    $acl = Get-Acl -LiteralPath $dir
    $p = @()
    if ((Get-SidOf (New-Object Security.Principal.NTAccount($acl.Owner))) -notin @($SidAdmins, $SidSystem)) { $p += "owner is $($acl.Owner)" }
    if (-not $acl.AreAccessRulesProtected) { $p += 'inherits permissions' }
    foreach ($r in $acl.Access) {
        if ($r.AccessControlType -ne 'Allow' -or (Get-SidOf $r.IdentityReference) -in @($SidAdmins, $SidSystem)) { continue }
        if (([int64]$r.FileSystemRights) -band $WriteBits) { $p += "$($r.IdentityReference) can change it" }
    }
    $p
}
function Lock-OneFolder([string]$dir) {
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    if ((Get-Item -LiteralPath $dir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "$dir is a junction or link; not using it" }
    $acl = New-Object System.Security.AccessControl.DirectorySecurity
    $acl.SetOwner((New-Object Security.Principal.SecurityIdentifier($SidAdmins)))
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($rule in @(@($SidSystem, 'FullControl'), @($SidAdmins, 'FullControl'), @($SidUsers, 'ReadAndExecute'))) {
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(
            (New-Object Security.Principal.SecurityIdentifier($rule[0])), $rule[1], 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
    }
    Set-Acl -LiteralPath $dir -AclObject $acl
}
function Lock-AdminTree([string]$leaf) {
    $top = Join-Path $env:ProgramData 'switchboard'
    # A folder another account could change before now may hold files it planted (a state file whose recorded
    # values undo would write back), so its contents are dropped once it is locked.
    $untrusted = $false
    foreach ($dir in @($top, $leaf)) { if ((Test-Path -LiteralPath $dir) -and @(Get-FolderProblems $dir).Count) { $untrusted = $true } }
    if ((Test-Path -LiteralPath $leaf) -and -not $untrusted) {
        foreach ($k in @(Get-ChildItem -LiteralPath $leaf -Recurse -Force -ErrorAction SilentlyContinue)) {
            if ((Get-SidOf (New-Object Security.Principal.NTAccount((Get-Acl -LiteralPath $k.FullName).Owner))) -notin @($SidAdmins, $SidSystem)) { $untrusted = $true; break }
        }
    }
    foreach ($dir in @($top, $leaf)) { Lock-OneFolder $dir }
    $kids = @(Get-ChildItem -LiteralPath $leaf -Recurse -Force -ErrorAction Stop)
    if (@($kids | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint }).Count) { throw "$leaf holds a junction or link; not using it" }
    if ($kids.Count) {
        $icacls = Join-Path $env:windir 'System32\icacls.exe'
        & $icacls (Join-Path $leaf '*') /setowner '*S-1-5-32-544' /T /C /Q | Out-Null
        & $icacls (Join-Path $leaf '*') /reset /T /C /Q | Out-Null
        foreach ($k in @(Get-ChildItem -LiteralPath $leaf -Recurse -Force)) {
            $a = Get-Acl -LiteralPath $k.FullName
            if ((Get-SidOf (New-Object Security.Principal.NTAccount($a.Owner))) -notin @($SidAdmins, $SidSystem) -or $a.AreAccessRulesProtected) { throw "$($k.FullName) could not be made admin-only" }
        }
    }
    foreach ($dir in @($top, $leaf)) { $left = @(Get-FolderProblems $dir); if ($left.Count) { throw "$dir is still not admin-only: $($left -join '; ')" } }
    if ($untrusted -and @(Get-ChildItem -LiteralPath $leaf -Force).Count) {
        Get-ChildItem -LiteralPath $leaf -Force | Remove-Item -Recurse -Force
        Write-Host "  $leaf was not admin-only before, so what it held was dropped as untrusted."
    }
}

# Every address except the given ones, as firewall ranges ("a-b"), for one address family.
function Get-ComplementRanges([string[]]$ips, [int]$bytes) {
    $max = [Numerics.BigInteger]::Pow(2, 8 * $bytes) - 1
    $toInt = { param($ip) $b = ([Net.IPAddress]::Parse($ip)).GetAddressBytes(); [Array]::Reverse($b); New-Object Numerics.BigInteger (,[byte[]]($b + 0)) }
    $toIp = { param($n) $b = $n.ToByteArray(); $b = [byte[]]($b + (New-Object byte[] ($bytes + 1)))[0..($bytes - 1)]; [Array]::Reverse($b); (New-Object Net.IPAddress (,[byte[]]$b)).ToString() }
    $sorted = @($ips | ForEach-Object { & $toInt $_ } | Sort-Object -Unique)
    $out = @(); $next = [Numerics.BigInteger]::Zero
    foreach ($n in $sorted) {
        if ($n -gt $next) { $out += "$(& $toIp $next)-$(& $toIp ($n - 1))" }
        $next = $n + 1
    }
    if ($next -le $max) { $out += "$(& $toIp $next)-$(& $toIp $max)" }
    $out
}

# The Tailscale adapter exists from install on, signed in or not, so the adapter block never waits for sign-in.
function Get-TailscaleAdapter { @(Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceDescription -match '^Tailscale' }) }
function Get-OtherAdapters([int]$tsIndex) {
    @(Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue |
        Where-Object { $_.ifIndex -ne $tsIndex -and $_.InterfaceDescription -notmatch '^Tailscale' -and @(Get-NetIPInterface -InterfaceIndex $_.ifIndex -ErrorAction SilentlyContinue).Count } |
        ForEach-Object Name | Sort-Object -Unique)
}

function Get-ServiceFailureText([string]$name) { ((sc.exe qfailure $name | Out-String) + (sc.exe qfailureflag $name | Out-String)) }

# ------------------------------------------------------------------------------------------------ steps
# Each step has: a check (Test-<step>, true when nothing is left to do), Invoke-<step>, and Undo-<step>.

function Test-tailscale-install { Test-Path $Tailscale }
function Invoke-tailscale-install {
    if (Test-Path $Tailscale) { Say '  Tailscale is already installed; left as it is.'; return }
    $via = 'winget'
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install --id Tailscale.Tailscale --exact --source winget --scope machine --silent --disable-interactivity --accept-package-agreements --accept-source-agreements | Out-Host
    }
    if (-not (Test-Path $Tailscale)) {
        # No winget (or it failed): Tailscale's own signed installer, checked for a valid Tailscale signature first.
        $via = 'msi'
        Lock-AdminTree $AdminRoot
        $dl = Join-Path $AdminRoot 'downloads'
        if (Test-Path -LiteralPath $dl) { Remove-Item -LiteralPath $dl -Recurse -Force }
        New-Item -ItemType Directory -Path $dl | Out-Null   # inherits the locked permissions
        $msi = Join-Path $dl 'tailscale-setup-latest-amd64.msi'
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -Uri 'https://pkgs.tailscale.com/stable/tailscale-setup-latest-amd64.msi' -OutFile $msi -UseBasicParsing
        [void](Assert-Signer $msi 'Tailscale Inc.' 'Tailscale Inc.' 'Tailscale')
        $p = Start-Process msiexec.exe -ArgumentList @('/i', "`"$msi`"", '/qn', '/norestart') -Wait -PassThru
        if ($p.ExitCode -notin 0, 3010) { throw "msiexec exited $($p.ExitCode)" }
    }
    if (-not (Test-Path $Tailscale)) { throw "Tailscale did not install ($Tailscale missing)" }
    Set-Record 'tailscale-install' @{ installed_by_switchboard = $true; via = $via; at = (Get-Date).ToString('o') }
    Say "  Tailscale installed ($via)."
}
# Each installer must carry its maker's own code signature: the exact organization and name, not a look-alike.
function Assert-Signer([string]$file, [string]$cn, [string]$org, [string]$what) {
    $sig = Get-AuthenticodeSignature -LiteralPath $file
    $subj = if ($sig.SignerCertificate) { $sig.SignerCertificate.Subject } else { '' }
    $ok = $sig.Status -eq 'Valid' -and $subj -match ('(^|, )CN=' + [regex]::Escape($cn) + '(,|$)') -and $subj -match ('(^|, )O=' + [regex]::Escape($org) + '(,|$)')
    if (-not $ok) { throw "the $what installer signature is $($sig.Status), signed by '$subj', not $org; not installed" }
    $subj
}
function Uninstall-Msi([string]$displayName) {
    $app = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*', 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*' -ErrorAction SilentlyContinue |
        Where-Object { (Get-Prop $_ 'DisplayName') -eq $displayName -and $_.PSChildName -match '^\{' } | Select-Object -First 1
    if (-not $app) { return $false }
    $p = Start-Process msiexec.exe -ArgumentList @('/x', $app.PSChildName, '/qn', '/norestart') -Wait -PassThru
    if ($p.ExitCode -notin 0, 3010, 1605) { throw "msiexec /x for $displayName exited $($p.ExitCode)" }
    $true
}
function Undo-tailscale-install {
    $r = Get-Record 'tailscale-install'
    if (-not $r) { Say '  Tailscale was not installed by this script; left installed.'; return }
    if (-not $Uninstall) { Say '  Tailscale stays installed (add -Uninstall to remove it).'; return }
    if (-not (Uninstall-Msi 'Tailscale') -and (Get-Command winget -ErrorAction SilentlyContinue)) {
        winget uninstall --id Tailscale.Tailscale --exact --silent --disable-interactivity | Out-Host
    }
    if (Test-Path $Tailscale) { throw 'Tailscale is still installed; remove it in Settings, Apps' }
    Set-Record 'tailscale-install' $null
    Say '  Tailscale uninstalled.'
}

function Test-tailscale-service {
    $s = Get-Service Tailscale -ErrorAction SilentlyContinue
    if (-not $s) { return $false }
    "$($s.StartType)" -eq 'Automatic' -and (Get-ServiceFailureText 'Tailscale') -match 'RESTART' -and (Get-ServiceFailureText 'Tailscale') -match 'NON_?CRASH_FAILURES\s*:\s*TRUE'
}
function Invoke-tailscale-service {
    $s = Get-Service Tailscale -ErrorAction SilentlyContinue
    if (-not $s) { throw 'the Tailscale service is missing; run tailscale-install first' }
    if (-not (Get-Record 'tailscale-service')) {
        Set-Record 'tailscale-service' @{ start_type = "$($s.StartType)"; failure = (Get-ServiceFailureText 'Tailscale') }
    }
    Set-Service Tailscale -StartupType Automatic
    sc.exe failure Tailscale reset= 86400 actions= restart/5000/restart/10000/restart/30000 | Out-Null
    sc.exe failureflag Tailscale 1 | Out-Null
    if ((Get-Service Tailscale).Status -ne 'Running') { Start-Service Tailscale }
    if (-not (Test-tailscale-service)) { throw 'the Tailscale service settings did not read back' }
    Say '  Tailscale service: Automatic, restarts after any failure (5 s, 10 s, 30 s).'
}
function Undo-tailscale-service {
    $r = Get-Record 'tailscale-service'
    if (-not $r) { Say '  Tailscale service: nothing recorded; left as it is.'; return }
    if (Get-Service Tailscale -ErrorAction SilentlyContinue) {
        $was = Get-Prop $r 'start_type'
        if ($was -and $was -ne 'Automatic') { Set-Service Tailscale -StartupType $was }
        if ((Get-Prop $r 'failure') -notmatch 'RESTART') { cmd.exe /c 'sc.exe failure Tailscale reset= 0 actions= ""' | Out-Null }
        if ((Get-Prop $r 'failure') -notmatch 'NON_?CRASH_FAILURES\s*:\s*TRUE') { sc.exe failureflag Tailscale 0 | Out-Null }
    }
    Set-Record 'tailscale-service' $null
    Say '  Tailscale service settings restored.'
}

function Get-RustDeskVersion { if (Test-Path $RustDesk) { (Get-Item $RustDesk).VersionInfo.ProductVersion -replace '[^\d.].*$', '' } else { $null } }
function Get-RustDeskLatest {
    try { ((Invoke-RestMethod -Uri 'https://api.github.com/repos/rustdesk/rustdesk/releases/latest' -Headers @{ 'User-Agent' = 'switchboard-setup' } -TimeoutSec 20).tag_name) -replace '^v', '' } catch { $null }
}
function Test-RustDeskBehind {
    $have = Get-RustDeskVersion; $latest = Get-RustDeskLatest
    if (-not $have -or -not $latest) { return $false }
    try { [version]$have -lt [version]$latest } catch { $false }
}
function Test-rustdesk-install { (Test-Path $RustDesk) -and -not ($UpdateRustDesk -and (Test-RustDeskBehind)) }
function Stop-RustDesk {
    $s = Get-Service -Name RustDesk -ErrorAction SilentlyContinue
    if ($s) {
        if ($s.Status -ne 'Stopped') { Stop-Service RustDesk -Force -ErrorAction SilentlyContinue }
        Set-Service RustDesk -StartupType Disabled -ErrorAction SilentlyContinue
    }
    # RustDesk's service and its helper processes take a few seconds to go, so this waits up to 30 seconds.
    for ($i = 0; $i -lt 15; $i++) {
        Get-Process -Name rustdesk -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        $s = Get-Service -Name RustDesk -ErrorAction SilentlyContinue
        if ((-not $s -or $s.Status -eq 'Stopped') -and -not (Get-Process -Name rustdesk -ErrorAction SilentlyContinue)) { return }
        if ($s -and $s.Status -ne 'Stopped') { Stop-Service RustDesk -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 2
    }
}
function Invoke-rustdesk-install {
    if ((Test-Path $RustDesk) -and -not $UpdateRustDesk) { Say '  RustDesk is already installed; left as it is.'; return }
    if (Test-Path $RustDesk) { Say "  Updating RustDesk $(Get-RustDeskVersion); its service stays stopped until rustdesk-harden runs again (same password is fine)."; Stop-RustDesk }
    $rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/rustdesk/rustdesk/releases/latest' -Headers @{ 'User-Agent' = 'switchboard-setup' }
    $asset = $rel.assets | Where-Object { $_.name -match '^rustdesk-[\d.]+-x86_64\.msi$' } | Select-Object -First 1
    if (-not $asset -or -not (Get-Prop $asset 'digest')) { throw 'no RustDesk x86_64 MSI with a published SHA-256 in the latest GitHub release' }
    $want = ($asset.digest -replace '^sha256:', '').ToUpperInvariant()
    Lock-AdminTree $AdminRoot
    $dl = Join-Path $AdminRoot 'downloads'
    if (Test-Path -LiteralPath $dl) { Remove-Item -LiteralPath $dl -Recurse -Force }
    New-Item -ItemType Directory -Path $dl | Out-Null   # inherits the locked permissions
    $msi = Join-Path $dl $asset.name
    Say "  Downloading $($asset.name) (RustDesk $($rel.tag_name))."
    $ProgressPreference = 'SilentlyContinue'
    Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $msi -UseBasicParsing
    $got = (Get-FileHash -LiteralPath $msi -Algorithm SHA256).Hash
    if ($got -ne $want) { throw "RustDesk MSI hash $got does not match GitHub's $want; not installed" }
    $subj = Assert-Signer $msi 'Purslane' 'Purslane' 'RustDesk'
    Say "  SHA-256 matches GitHub; signed by $subj."
    $p = Start-Process msiexec.exe -ArgumentList @('/i', "`"$msi`"", '/qn', '/norestart') -Wait -PassThru
    if ($p.ExitCode -notin 0, 3010) { throw "msiexec exited $($p.ExitCode)" }
    if (-not (Test-Path $RustDesk)) { throw "RustDesk did not install ($RustDesk missing)" }
    Stop-RustDesk
    Set-Record 'rustdesk-install' @{ installed_by_switchboard = $true; version = "$($rel.tag_name)"; at = (Get-Date).ToString('o') }
    Say '  RustDesk installed; its service stays stopped until rustdesk-harden finishes.'
}
function Undo-rustdesk-install {
    $r = Get-Record 'rustdesk-install'
    if (-not $r) { Say '  RustDesk was not installed by this script; left installed.'; return }
    if (-not $Uninstall) { Say '  RustDesk stays installed (add -Uninstall to remove it).'; return }
    Stop-RustDesk
    if (-not (Uninstall-Msi 'RustDesk') -and (Test-Path $RustDesk)) { & $RustDesk --uninstall | Out-Null; Start-Sleep -Seconds 10 }
    if (Test-Path $RustDesk) { throw 'RustDesk is still installed; remove it in Settings, Apps' }
    Set-Record 'rustdesk-install' $null
    Say '  RustDesk uninstalled.'
}

function Test-rustdesk-harden {
    $svc = Get-Service -Name RustDesk -ErrorAction SilentlyContinue
    if (-not $svc -or $svc.Status -ne 'Running' -or "$($svc.StartType)" -ne 'Automatic') { return $false }
    $path = Get-RustDeskServiceSettingsPath
    if (-not (Test-Path -LiteralPath $path)) { return $false }
    -not @(Get-RustDeskOptionMisses ([IO.File]::ReadAllText($path)) (Get-RustDeskOptions)).Count
}
function Read-NewPassword {
    if ($PasswordEnv) {
        $v = [Environment]::GetEnvironmentVariable($PasswordEnv)
        [Environment]::SetEnvironmentVariable($PasswordEnv, $null)
        if (-not $v) { throw "-PasswordEnv names $PasswordEnv, which is empty (it works only from an admin PowerShell, since the admin window does not see it)" }
        if ($v.Length -lt 12) { throw 'the RustDesk password needs at least 12 characters' }
        return $v
    }
    if ($NonInteractive) { throw 'RustDesk needs a permanent password: run without -NonInteractive to type one, or pass -PasswordEnv' }
    for ($i = 0; $i -lt 3; $i++) {
        $a = Read-Host '  Choose a RustDesk password (at least 12 characters; it is not shown)' -AsSecureString
        $b = Read-Host '  Type it again' -AsSecureString
        $ba = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($a); $bb = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($b)
        try { $pa = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ba); $pb = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bb) }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ba); [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bb); $a.Dispose(); $b.Dispose() }
        if ($pa -ne $pb) { Say '  The two did not match; try again.'; continue }
        if ($pa.Length -lt 12) { Say '  Use at least 12 characters.'; continue }
        return $pa
    }
    throw 'no RustDesk password was set'
}
function Wait-RustDeskReady([int]$seconds = 90) { Wait-RustDeskPipe $seconds }
function Invoke-rustdesk-harden {
    if (-not (Test-Path $RustDesk)) { throw 'RustDesk is not installed; run rustdesk-install first' }
    $svc = Get-Service -Name RustDesk -ErrorAction SilentlyContinue
    if (-not $svc) { throw "RustDesk's service is missing; reinstall RustDesk (Settings, Apps) and run this again" }
    $path = Get-RustDeskServiceSettingsPath
    $opts = Get-RustDeskOptions
    if (-not (Get-Record 'rustdesk-harden')) {
        $before = @{}
        if (Test-Path -LiteralPath $path) { $have = Get-RustDeskTomlOptions ([IO.File]::ReadAllText($path)); foreach ($k in $opts.Keys) { if ($have.ContainsKey($k)) { $before[$k] = $have[$k] } } }
        Set-Record 'rustdesk-harden' @{ start_type = "$($svc.StartType)"; options_before = $before; failure = (Get-ServiceFailureText 'RustDesk') }
    }
    # The password is asked for before RustDesk starts, so it never listens while a prompt waits. RustDesk takes it
    # only as a command-line argument: Windows process auditing or an EDR tool that records command lines would see
    # it (docs/remote-access.md, Troubleshooting).
    $pw = Read-NewPassword
    $done = $false
    try {
        Stop-RustDesk
        if ((Get-Service RustDesk).Status -ne 'Stopped' -or (Get-Process -Name rustdesk -ErrorAction SilentlyContinue)) { throw 'RustDesk did not stop, so its settings were not written' }
        $miss = @(Write-RustDeskSettings $path $opts)
        if ($miss.Count) { throw "RustDesk's settings file did not read back: $($miss -join ', ')" }
        Say "  $($opts.Count) RustDesk options written and read back ($(if ($AllowPublicRelay) { 'public relay allowed' } else { 'Tailscale addresses only, no public ID or relay' }))."
        Set-Service RustDesk -StartupType Manual
        Start-Service RustDesk
        if (-not (Wait-RustDeskReady 90)) { throw "RustDesk's service started but its settings channel did not open within 90 seconds" }
        Start-Sleep -Seconds 3
        $out = (& $RustDesk --password $pw 2>&1 | Out-String)
        if ($out -notmatch 'Done') { throw 'RustDesk did not accept the password' }
        Say '  RustDesk permanent password set.'
        Set-Service RustDesk -StartupType Automatic
        sc.exe failure RustDesk reset= 86400 actions= restart/5000/restart/10000/restart/30000 | Out-Null
        sc.exe failureflag RustDesk 1 | Out-Null
        Start-Sleep -Seconds 3
        $miss = @(Get-RustDeskOptionMisses ([IO.File]::ReadAllText($path)) $opts)
        $hard = @($miss | Where-Object { $RustDeskHardKeys -contains $_ })
        if ($hard.Count) { throw "RustDesk changed $($hard -join ', ') after it started" }
        if ($miss.Count) { Say "  Note: RustDesk did not keep $($miss -join ', ') (a convenience option, not part of the lock)." }
        $done = $true
        Say '  RustDesk service: Automatic, restarts after any failure.'
    } finally {
        $pw = $null
        if (-not $done) { Stop-RustDesk; Say '  RustDesk is left stopped and Disabled, so nothing is exposed.' }
    }
}
function Undo-rustdesk-harden {
    $r = Get-Record 'rustdesk-harden'
    if (-not $r) { Say '  RustDesk options: nothing recorded; left as they are.'; return }
    $path = Get-RustDeskServiceSettingsPath
    if ((Get-Service RustDesk -ErrorAction SilentlyContinue) -and (Test-Path -LiteralPath $path)) {
        # RustDesk keeps listening only while its options allow it, so the service is stopped and Disabled first:
        # undo never leaves RustDesk reachable with weaker options than it had.
        Stop-RustDesk
        $before = Get-Prop $r 'options_before'
        $restore = [ordered]@{}
        foreach ($k in (Get-RustDeskOptions).Keys) { $v = Get-Prop $before $k; $restore[$k] = if ($null -ne $v) { "$v" } else { '' } }
        [void](Write-RustDeskSettings $path $restore)
        Say '  RustDesk options set back to what they were; its service is stopped and Disabled (start it from RustDesk itself if you still use it).'
    }
    Set-Record 'rustdesk-harden' $null
}

function Get-FirewallScope {
    $ips = @($PhoneIps | Where-Object { $_ })
    if ($ips.Count) {
        foreach ($ip in $ips) { [void][Net.IPAddress]::Parse($ip) }
        return @{
            v4 = @(Get-ComplementRanges @($ips | Where-Object { $_ -notmatch ':' }) 4)
            v6 = @(Get-ComplementRanges @($ips | Where-Object { $_ -match ':' }) 16)
            what = "only from $($ips -join ', ')"
        }
    }
    @{ v4 = $NonTailnetV4; v6 = $NonTailnetV6; what = "only from Tailscale addresses ($TailnetV4, $TailnetV6)" }
}
function Get-FirewallMisses {
    $miss = @()
    $rules = @(Get-NetFirewallRule -Group $FwGroup -ErrorAction SilentlyContinue)
    $want = (Get-FirewallScope); $wantAddr = @($want.v4 + $want.v6 | Sort-Object)
    foreach ($proto in 'TCP', 'UDP') {
        $addr = @($rules | Where-Object { $_.DisplayName -eq "Switchboard: RustDesk $proto $RustDeskPort tailnet only" })
        if ($addr.Count -ne 1) { $miss += "$proto address rule"; continue }
        $have = @(($addr[0] | Get-NetFirewallAddressFilter).RemoteAddress | Sort-Object)
        if (($have -join ',') -ne ($wantAddr -join ',')) { $miss += "$proto address rule scope" }
    }
    $ts = @(Get-TailscaleAdapter)
    if ($ts.Count -ne 1) { $miss += 'the Tailscale adapter (is Tailscale installed?)'; return $miss }
    $others = @(Get-OtherAdapters $ts[0].ifIndex)
    foreach ($proto in 'TCP', 'UDP') {
        $ad = @($rules | Where-Object { $_.DisplayName -eq "Switchboard: RustDesk $proto $RustDeskPort Tailscale adapter only" })
        if (-not $others.Count) { continue }
        if ($ad.Count -ne 1) { $miss += "$proto adapter rule"; continue }
        $covered = @(($ad[0] | Get-NetFirewallInterfaceFilter).InterfaceAlias)
        foreach ($o in $others) { if ($covered -notcontains $o) { $miss += "adapter $o" } }
    }
    $miss
}
# Done only when the rules match the scope asked for and cover every adapter there is now, so a new adapter
# (USB Ethernet, a phone tether) shows up in -Status and the next -Apply blocks it too.
function Test-firewall { -not @(Get-FirewallMisses).Count }
function Invoke-firewall {
    $scope = Get-FirewallScope
    Get-NetFirewallRule -Group $FwGroup -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    foreach ($proto in 'TCP', 'UDP') {
        New-NetFirewallRule -DisplayName "Switchboard: RustDesk $proto $RustDeskPort tailnet only" -Group $FwGroup -Direction Inbound `
            -Action Block -Protocol $proto -LocalPort $RustDeskPort -RemoteAddress ($scope.v4 + $scope.v6) -Profile Any | Out-Null
    }
    Say "  Firewall: TCP and UDP $RustDeskPort $($scope.what) (group '$FwGroup')."
    $ts = @(Get-TailscaleAdapter)
    if ($ts.Count -ne 1) { throw "found $($ts.Count) Tailscale adapters, so RustDesk's port could not be limited to Tailscale; install Tailscale first (tailscale-install)" }
    $others = @(Get-OtherAdapters $ts[0].ifIndex)
    if (-not $others.Count) { Say '  No other network adapter to block.'; return }
    foreach ($proto in 'TCP', 'UDP') {
        New-NetFirewallRule -DisplayName "Switchboard: RustDesk $proto $RustDeskPort Tailscale adapter only" -Group $FwGroup `
            -Direction Inbound -Action Block -Protocol $proto -LocalPort $RustDeskPort -InterfaceAlias $others -Profile Any | Out-Null
    }
    Say "  Blocked on every adapter but Tailscale's ($($others.Count): $($others -join ', ')). After adding a network adapter, run -Apply -Only firewall again; -Status shows when one is not covered."
}
function Undo-firewall {
    if ((Get-Record 'rustdesk-harden') -and (Get-Service RustDesk -ErrorAction SilentlyContinue)) {
        Stop-RustDesk
        Say '  RustDesk stopped and Disabled first, so it is never reachable without these rules (run -Apply to set both up again).'
    }
    $n = @(Get-NetFirewallRule -Group $FwGroup -ErrorAction SilentlyContinue).Count
    Get-NetFirewallRule -Group $FwGroup -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    Say "  Firewall group '$FwGroup' removed ($n rule(s))."
}

function Test-tailscale-signin { Test-TailscaleUp }
function Invoke-tailscale-signin {
    if (-not (Test-Path $Tailscale)) { throw 'Tailscale is not installed; run tailscale-install first' }
    if (Test-TailscaleUp) {
        Say '  Tailscale is already signed in; turning on unattended mode only (no browser).'
        & $Tailscale set --unattended=true | Out-Host
        return
    }
    if ($NonInteractive) { Say '  Waiting on you: Tailscale is not signed in. Run this step at the computer; its sign-in page opens in your browser.'; $script:Waiting = $true; return }
    Say '  Tailscale sign-in opens in your browser. Sign in to your own tailnet (a new free account is fine).'
    & $Tailscale up --unattended | Out-Host
    if (-not (Test-TailscaleUp)) { throw 'Tailscale is not signed in yet' }
    Say "  Signed in as $((Get-TailscaleStatus).Self.DNSName.TrimEnd('.'))."
}
function Undo-tailscale-signin { Say '  Tailscale stays signed in (sign out from the Tailscale app, or run: tailscale logout).' }

function Get-PolicyText {
    $st = Get-TailscaleStatus
    $self = '<this computer''s Tailscale IP>'
    $phones = @()
    if ($st -and $st.BackendState -eq 'Running') {
        $self = @($st.Self.TailscaleIPs | Where-Object { $_ -notmatch ':' })[0]
        if ($st.Peer) {
            foreach ($p in $st.Peer.PSObject.Properties.Value) {
                # Only phones signed in as you (not shared-in devices or other people's phones), and only the one
                # named with -PhoneName when you pass it.
                if ((Get-Prop $p 'OS') -notmatch '^(android|iOS)$') { continue }
                if ("$(Get-Prop $p 'UserID')" -ne "$(Get-Prop $st.Self 'UserID')" -or (Get-Prop $p 'ShareeNode')) { continue }
                if ($PhoneNameGiven -and (Get-Prop $p 'HostName') -ne $PhoneName) { continue }
                $ip = @($p.TailscaleIPs | Where-Object { $_ -notmatch ':' })[0]
                if (-not $ip -or -not ($ip -as [Net.IPAddress])) { continue }
                $phones += [pscustomobject]@{ name = ("$($p.HostName)" -replace '[^\w .-]', ''); ip = $ip }
            }
        }
    }
    if (-not $phones.Count) { $phones = @([pscustomobject]@{ name = $PhoneName; ip = '<your phone''s Tailscale IP>' }) }
    $hosts = @("    `"switchboard-computer`": `"$self`"")
    $i = 0
    foreach ($ph in $phones) { $i++; $hosts += "    `"switchboard-phone-$i`": `"$($ph.ip)`"" }
    $src = ($phones | ForEach-Object -Begin { $n = 0 } -Process { $n++; "`"switchboard-phone-$n`"" }) -join ', '
    $tests = ($phones | ForEach-Object -Begin { $n = 0 } -Process { $n++
        "    {`"src`": `"switchboard-phone-$n`", `"accept`": [`"switchboard-computer:$InboxTsPort`", `"switchboard-computer:$RustDeskPort`"], `"deny`": [`"switchboard-computer:22`", `"switchboard-computer:445`", `"switchboard-computer:3389`"]}" }) -join ",`n"
@"
// Switchboard remote access: a phone-only Tailscale access policy.
// Paste it into the Tailscale admin console (Access controls), replacing the default "allow everything" rule,
// or merge the "hosts", "grants" and "tests" entries into your policy if you already have one.
// Phones: $(($phones | ForEach-Object { $_.name }) -join ', '). Re-run the tailscale-policy step after adding a phone.
{
  "hosts": {
$($hosts -join ",`n")
  },
  "grants": [
    // Your phone may reach this computer's Inbox (8443, through tailscale serve) and RustDesk (21118), nothing else.
    {"src": [$src], "dst": ["switchboard-computer"], "ip": ["tcp:$InboxTsPort", "tcp:$RustDeskPort", "udp:$RustDeskPort"]}
  ],
  // Tailscale runs these when you save: the save fails if a phone loses access or gains more than it needs.
  "tests": [
$tests
  ]
}
"@
}
function Test-tailscale-policy { Test-Path -LiteralPath $PolicyFile }
function Invoke-tailscale-policy {
    if (-not (Test-Path -LiteralPath $StateDir)) { New-Item -ItemType Directory -Path $StateDir -Force | Out-Null }
    $text = Get-PolicyText
    [IO.File]::WriteAllText($PolicyFile, $text, (New-Object Text.UTF8Encoding($false)))
    Set-Record 'tailscale-policy' @{ file = $PolicyFile }
    Say "  Policy written to $PolicyFile. In the Tailscale admin console (login.tailscale.com/admin):"
    Say '    - Access controls: paste the policy and save. Its tests must pass.'
    Say '    - Machines, this computer: Disable key expiry, so it never drops off while you are away. Leave expiry on for phones.'
    Say '    - Machines: give this computer a generic name (with HTTPS certificates on, the name shows in public certificate logs).'
    Say '    - DNS: turn on HTTPS certificates (the Inbox uses tailscale serve over https).'
    Say '    - Settings, Device management: turn on device approval, so a new device needs your OK.'
    Say '    - Your phone: install Tailscale from its app store and sign in to the same tailnet.'
}
function Undo-tailscale-policy {
    if (Test-Path -LiteralPath $PolicyFile) { Remove-Item -LiteralPath $PolicyFile -Force }
    Set-Record 'tailscale-policy' $null
    Say '  Policy file removed. Your tailnet keeps whatever policy you saved; edit it in the admin console if you want the old one back.'
}

function Test-tailscale-watchdog { [bool](Get-ScheduledTask -TaskPath $TaskPath -TaskName $WatchdogTask -ErrorAction SilentlyContinue) }
function Invoke-tailscale-watchdog {
    $shell = Find-Shell
    $script = Join-Path $PSScriptRoot 'tailscale-watchdog.ps1'
    $action = New-ScheduledTaskAction -Execute $shell -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`" -Once -StateDir `"$StateDir`""
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
    $logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskPath $TaskPath -TaskName $WatchdogTask -Action $action -Trigger @($trigger, $logon) -Settings $settings `
        -Description 'Switchboard: if Tailscale is down for 10 minutes, start the Tailscale app again. Never changes its settings.' -Force | Out-Null
    Set-Record 'tailscale-watchdog' @{ task = "$TaskPath$WatchdogTask" }
    Say "  Task $TaskPath$WatchdogTask runs every 5 minutes and at sign-in."
}
function Undo-tailscale-watchdog {
    if (Test-tailscale-watchdog) { Unregister-ScheduledTask -TaskPath $TaskPath -TaskName $WatchdogTask -Confirm:$false }
    Set-Record 'tailscale-watchdog' $null
    Say "  Task $TaskPath$WatchdogTask removed."
}

function Get-ServeText { if (Test-Path $Tailscale) { (& $Tailscale serve status --json 2>$null | Out-String) } else { '' } }
function Test-inbox { (Get-ServeText) -match ":$InboxTsPort`"" }
function Invoke-inbox {
    $py = Find-Python
    $server = Join-Path $Repo 'system\scripts\inbox_server.py'
    if (-not (Test-Path $server)) { throw "the Inbox server is missing ($server); update switchboard first" }
    $register = Join-Path $Repo 'system\windows\register-scheduled-tasks.ps1'
    $rec = @{ serve = $false; task = $false }
    if (Test-Path $register) {
        $had = [bool](Get-ScheduledTask -TaskName 'com.switchboard.phone-inbox' -ErrorAction SilentlyContinue)
        & (Find-Shell) -NoProfile -ExecutionPolicy Bypass -File $register -Labels com.switchboard.phone-inbox | Out-Host
        $rec.task = -not $had
        Say '  The Inbox server task keeps the server running on 127.0.0.1 once a phone is paired.'
    } else { Say "  Start the Inbox server yourself: $py system\scripts\inbox_server.py serve" }
    if (-not (Test-TailscaleUp)) { Say '  Waiting on you: tailscale serve needs Tailscale signed in (tailscale-signin), then run this step again.'; $script:Waiting = $true; Set-Record 'inbox' $rec; return }
    if (-not (Test-inbox)) {
        & $Tailscale serve --bg "--https=$InboxTsPort" "http://127.0.0.1:$InboxPort" | Out-Host
        $rec.serve = $true
    }
    $f = (& $Tailscale funnel status --json 2>$null | Out-String)
    if ($f -match '"AllowFunnel"\s*:\s*\{\s*"') { Say '  WARNING: Tailscale Funnel is on, which publishes to the internet. Run: tailscale funnel reset' }
    Set-Record 'inbox' $rec
    $name = ((Get-TailscaleStatus).Self.DNSName).TrimEnd('.')
    Say "  Inbox reachable on your tailnet at https://${name}:$InboxTsPort (tailnet only, no Funnel)."
}
function Undo-inbox {
    $r = Get-Record 'inbox'
    if ((Test-Path $Tailscale) -and (Test-inbox)) { & $Tailscale serve "--https=$InboxTsPort" off | Out-Host; Say "  tailscale serve on $InboxTsPort turned off." }
    if ($r -and (Get-Prop $r 'task')) {
        Get-ScheduledTask -TaskName 'com.switchboard.phone-inbox' -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false
        Say '  Inbox server task removed.'
    }
    Set-Record 'inbox' $null
}

function Test-phone-app { [bool](Get-Record 'phone-app') }
function Invoke-phone-app {
    Say "  Switchboard Remote (Android): $AppRepo/releases/latest (download the .apk on the phone and open it)."
    Say '  Updates with Obtainium (recommended): install Obtainium from its GitHub releases or F-Droid, tap Add app, and paste:'
    Say "    $AppRepo"
    Say '  The app shows each release'' signing fingerprint in its README; compare it before the first install.'
    Set-Record 'phone-app' @{ shown = (Get-Date).ToString('o') }
}
function Undo-phone-app { Set-Record 'phone-app' $null; Say '  Uninstall Switchboard Remote on the phone if you no longer want it.' }

function Test-pair { [bool](Get-Record 'pair') }
function Invoke-pair {
    $py = Find-Python
    $server = Join-Path $Repo 'system\scripts\inbox_server.py'
    if (-not $py) { throw 'Python is missing' }
    if ($NonInteractive) { Say "  Waiting on you: pair at the computer with: $py system\scripts\inbox_server.py pair --label $PhoneName"; $script:Waiting = $true; return }
    Say '  In Switchboard Remote on the phone (Tailscale on), tap Scan and point it at the code below.'
    & $py $server pair --label $PhoneName
    if ($LASTEXITCODE -ne 0) { throw 'pairing did not finish' }
    Set-Record 'pair' @{ label = $PhoneName }
}
function Undo-pair {
    $r = Get-Record 'pair'
    if (-not $r) { Say '  No pairing recorded.'; return }
    $py = Find-Python
    & $py (Join-Path $Repo 'system\scripts\inbox_server.py') revoke (Get-Prop $r 'label') | Out-Host
    Set-Record 'pair' $null
    Say "  Pairing '$(Get-Prop $r 'label')' revoked."
}

$StepText = @{
    'tailscale-install'  = 'install Tailscale (winget), unless installed'
    'tailscale-service'  = 'Tailscale service: Automatic, restart after any failure'
    'rustdesk-install'   = 'install RustDesk from its GitHub MSI after a SHA-256 and signature check; service stopped until hardened'
    'rustdesk-harden'    = 'RustDesk: Tailscale-only direct access on 21118, your password, no public ID or relay, service Automatic'
    'firewall'           = "firewall: RustDesk's port only from Tailscale (or -PhoneIp), and only on the Tailscale adapter"
    'tailscale-signin'   = 'sign in to your own tailnet in the browser (tailscale up --unattended)'
    'tailscale-policy'   = 'write a phone-only access policy with tests, and list the admin console settings'
    'tailscale-watchdog' = 'task: restart the Tailscale app after 10 minutes down'
    'inbox'              = "Inbox server task and tailscale serve on $InboxTsPort (tailnet only)"
    'phone-app'          = 'show the Switchboard Remote download and Obtainium links'
    'pair'               = 'pair your phone with the Inbox (QR code)'
}

# ------------------------------------------------------------------------------------------------ main
# "-Only a,b" arrives as one string when Windows relaunches this file for admin, so lists are split on commas here.
function Split-List([string[]]$items) { @($items | ForEach-Object { "$_" -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ }) }
# Untyped copies: an empty list assigned back to a [string[]] parameter becomes `$null under strict mode.
$OnlyList = @(Split-List $Only); $SkipList = @(Split-List $Skip); $PhoneIps = @(Split-List $PhoneIp)
function Wait-Close { if ($Relaunched -and -not $NonInteractive) { [void](Read-Host 'Press Enter to close this window') } }
foreach ($s in @($OnlyList + $SkipList)) { if ($s -and $AllSteps -notcontains $s) { throw "unknown step '$s'; steps: $($AllSteps -join ', ')" } }
$Selected = @($AllSteps | Where-Object { (-not $OnlyList.Count -or $OnlyList -contains $_) -and $SkipList -notcontains $_ })
if ($Part -eq 'Admin') { $Selected = @($Selected | Where-Object { $AdminSteps -contains $_ }) }
if ($Part -eq 'User') { $Selected = @($Selected | Where-Object { $AdminSteps -notcontains $_ }) }
$script:Waiting = $false

# A person runs the real setup at the computer. An agent may print the plan or the status only.
$agentVars = @('CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'SWITCHBOARD_WORKER_ID', 'AMP_THREAD_ID', 'CODEX_SANDBOX') |
    Where-Object { [Environment]::GetEnvironmentVariable($_) }
if (($Apply -or $Undo) -and $agentVars) {
    throw "remote-access.ps1 changes this computer, so a person runs it; an agent may run it with no switch (the plan) or -Status only ($($agentVars -join ', ') set)."
}

function Show-Status {
    $rows = @()
    foreach ($s in $Selected) {
        $ok = $false
        try { $ok = [bool](& "Test-$s") } catch { $ok = $false }
        $rows += [pscustomobject]@{ step = $s; done = $ok; admin = ($AdminSteps -contains $s); recorded = [bool](Get-Record $s) }
    }
    if ($Json) { $rows | ConvertTo-Json -Depth 3; return }
    $fw = @(Get-FirewallMisses); if ($fw.Count -and (Get-Record 'firewall')) { Write-Host "  Firewall needs -Apply -Only firewall: not covered: $($fw -join ', ')." }
    if (Test-RustDeskBehind) { Write-Host "  RustDesk $(Get-RustDeskVersion) is behind its latest release: run -Apply -UpdateRustDesk -Only rustdesk-install,rustdesk-harden." }
    foreach ($r in $rows) { Write-Host ("  {0,-19} {1,-5} {2}" -f $r.step, $(if ($r.done) { 'done' } else { '-' }), $(if ($r.recorded) { '(set up by this script)' } else { '' })) }
}

if ($Status) { Show-Status; return }

if ($script:DryRun) {
    Say '[Remote access: the plan. Nothing changes; run again with -Apply to do it.]'
    foreach ($s in $Selected) {
        $done = $false
        try { $done = [bool](& "Test-$s") } catch { }
        $who = if ($AdminSteps -contains $s) { 'admin' } else { 'you  ' }
        Say ("  {0,-19} {1}  {2}{3}" -f $s, $who, $StepText[$s], $(if ($done) { '  [already done]' } else { '' }))
    }
    if (@($Selected | Where-Object { $AdminSteps -contains $_ }).Count) { Say '  Admin steps share one Windows admin (UAC) prompt.' }
    Say '  Undo any time: -Undo (add -Uninstall to remove the apps this script installed).'
    return
}

if ($Undo) {
    $adminUndo = @($Selected | Where-Object { $AdminSteps -contains $_ })
    $userUndo = @($Selected | Where-Object { $AdminSteps -notcontains $_ })
    if ($Part -ne 'Admin') {
        [array]::Reverse($userUndo)
        foreach ($s in $userUndo) { Say "[undo $s]"; try { & "Undo-$s" } catch { Say "  FAILED: $($_.Exception.Message)"; $script:Failed = $true } }
    }
    if ($adminUndo.Count -and $Part -ne 'User') {
        if (-not (Test-Admin)) {
            Say '[undo, admin part] Asking Windows for admin once (UAC).'
            $argsList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"", '-Undo', '-Part', 'Admin', '-Relaunched', '-Only', ($adminUndo -join ','))
            if ($Uninstall) { $argsList += '-Uninstall' }
            $p = Start-Process (Find-Shell) -Verb RunAs -Wait -PassThru -ArgumentList $argsList
            if ($p.ExitCode -ne 0) { $script:Failed = $true; Say '  The admin undo reported a problem; run -Undo again.' }
        } else {
            Lock-AdminTree $AdminRoot
            [array]::Reverse($adminUndo)
            foreach ($s in $adminUndo) { Say "[undo $s]"; try { & "Undo-$s" } catch { Say "  FAILED: $($_.Exception.Message)"; $script:Failed = $true } }
        }
    }
    Wait-Close
    if ($script:Failed) { exit 1 }
    return
}

# -Apply
$adminSel = @($Selected | Where-Object { $AdminSteps -contains $_ })
$userSel = @($Selected | Where-Object { $AdminSteps -notcontains $_ })
if ($adminSel.Count -and $Part -ne 'User') {
    if (Test-Admin) {
        Lock-AdminTree $AdminRoot
        foreach ($s in $adminSel) {
            Say "[$s] $($StepText[$s])"
            if (& "Test-$s") { Say '  already done.'; continue }
            try { & "Invoke-$s" } catch { Say "  FAILED: $($_.Exception.Message)"; $script:Failed = $true
                # A RustDesk step that fails leaves the later RustDesk steps out, so it never runs half set up.
                if ($s -like 'rustdesk-*') { $adminSel = @($adminSel | Where-Object { $_ -notlike 'rustdesk-*' }) } }
        }
    } else {
        Say '[admin steps] Asking Windows for admin once (one UAC prompt); the steps run in that window.'
        $argsList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"", '-Apply', '-Part', 'Admin', '-Relaunched', '-Only', ($adminSel -join ','))
        if ($AllowPublicRelay) { $argsList += '-AllowPublicRelay' }
        if ($PhoneIps.Count) { $argsList += @('-PhoneIp', ($PhoneIps -join ',')) }   # one value: -File refuses a repeated parameter
        if ($UpdateRustDesk) { $argsList += '-UpdateRustDesk' }
        if ($PasswordEnv) { Say '  Note: the admin window does not see -PasswordEnv, so it asks for the RustDesk password there.' }
        try { $p = Start-Process (Find-Shell) -Verb RunAs -Wait -PassThru -ArgumentList $argsList }
        catch { Say '  The admin prompt was declined, so no admin step ran. Run this again when ready.'; exit 1 }
        if ($p.ExitCode -ne 0) { Say "  The admin window reported a problem (exit $($p.ExitCode)); read it, fix it, and run this again."; $script:Failed = $true }
    }
}
if ($Part -ne 'Admin') {
    foreach ($s in $userSel) {
        Say "[$s] $($StepText[$s])"
        if ($s -notin @('phone-app', 'tailscale-policy') -and (& "Test-$s")) { Say '  already done.'; continue }
        try { & "Invoke-$s" } catch { Say "  FAILED: $($_.Exception.Message)"; $script:Failed = $true }
    }
}
if ($script:Failed) { Say 'Finished with problems (above). Each step is safe to run again.'; Wait-Close; exit 1 }
Wait-Close
if ($script:Waiting) { Say 'Finished; the steps marked "Waiting on you" need you at the computer.'; exit 0 }
Say 'Finished. Check with -Status; undo with -Undo.'

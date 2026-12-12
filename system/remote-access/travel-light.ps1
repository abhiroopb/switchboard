<#
.SYNOPSIS
  Travel mode, light: a few opt-in settings for leaving a Windows computer at home while you reach it remotely,
  each a separate toggle, all undone by one "off".

.DESCRIPTION
  Nothing is on by default, and nothing changes unless you pick it. Verbs:
    plan    (default) shows what each toggle would change and which apps it found. Changes nothing.
    on      turns on the toggles you name, or asks about each one when you name none.
    off     undoes everything travel mode changed, in reverse order, back to the values it recorded.
    status  shows what is on now.

  Toggles:
    -KeepAwake      On mains power the computer never sleeps or hibernates (powercfg, this power plan's AC values).
                    Battery values are not touched.
    -ScreenOffLock  On mains power the screen turns off after -ScreenMinutes (default 10), and the session locks at
                    the same time (a blank screen saver that asks for your password).
    -PauseUpdates   Pauses Windows Update for 7 days and renews the pause once a day while travel mode is on, so no
                    update restarts the computer while you are away. One admin (UAC) prompt; "off" resumes updates.

  App steps, offered only for apps found on this computer (-Apps <names>):
    tailscale    checks it is signed in and running (no change).
    rustdesk     checks its service is running and starts with Windows (no change).
    switchboard  checks the switchboard Inbox server answers (no change).
    dropbox      closes the Dropbox app while away and opens it again at "off" (only if it was running).
    onedrive     the same for OneDrive.

.EXAMPLE
  pwsh -NoProfile -File system/remote-access/travel-light.ps1                       # plan
  pwsh -NoProfile -File system/remote-access/travel-light.ps1 on -KeepAwake -ScreenOffLock
  pwsh -NoProfile -File system/remote-access/travel-light.ps1 on                    # asks about each toggle
  pwsh -NoProfile -File system/remote-access/travel-light.ps1 off
#>
param(
    [Parameter(Position = 0)][ValidateSet('plan', 'on', 'off', 'status', 'renew-pause')][string]$Verb = 'plan',
    [switch]$KeepAwake,
    [switch]$ScreenOffLock,
    [int]$ScreenMinutes = 10,
    [switch]$PauseUpdates,
    [string[]]$Apps = @(),
    [switch]$NonInteractive,
    [switch]$Json,
    [string]$StateDir = '',
    [ValidateSet('', 'PauseOn', 'PauseOff')][string]$AdminPart = ''
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2

if (-not $StateDir) { $StateDir = Join-Path $env:LOCALAPPDATA 'switchboard\travel' }
$StateFile = Join-Path $StateDir 'state.json'
$AdminDir = Join-Path $env:ProgramData 'switchboard\travel'
$PauseTask = 'switchboard-travel-update-pause'
$TaskPath = '\switchboard\'
$WuKey = 'HKLM:\SOFTWARE\Microsoft\WindowsUpdate\UX\Settings'
$WuNames = @('PauseFeatureUpdatesStartTime', 'PauseFeatureUpdatesEndTime', 'PauseQualityUpdatesStartTime',
             'PauseQualityUpdatesEndTime', 'PauseUpdatesStartTime', 'PauseUpdatesExpiryTime')
$DesktopKey = 'HKCU:\Control Panel\Desktop'
$KnownApps = @('tailscale', 'rustdesk', 'switchboard', 'dropbox', 'onedrive')

function Say([string]$m) { if (-not $Json) { Write-Host $m } }
function Test-Admin { ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) }
function Find-Shell { $p = Get-Command pwsh -ErrorAction SilentlyContinue; if ($p) { $p.Source } else { (Get-Command powershell).Source } }
function Get-Prop($obj, [string]$name) { if ($null -eq $obj) { return $null }; if ($obj -is [hashtable]) { return $obj[$name] }; $p = $obj.PSObject.Properties[$name]; if ($p) { $p.Value } else { $null } }

function Read-State {
    if (-not (Test-Path -LiteralPath $StateFile)) { return @{} }
    try { $o = Get-Content -LiteralPath $StateFile -Raw | ConvertFrom-Json; $h = @{}; foreach ($p in $o.PSObject.Properties) { $h[$p.Name] = $p.Value }; return $h } catch { return @{} }
}
function Save-State([hashtable]$s) {
    if (-not (Test-Path -LiteralPath $StateDir)) { New-Item -ItemType Directory -Path $StateDir -Force | Out-Null }
    ($s | ConvertTo-Json -Depth 6) | Set-Content -LiteralPath $StateFile -Encoding UTF8
}

# ------------------------------------------------------------------------------------------------ power
# The AC value (seconds) of one power setting in the active plan, from `powercfg /query`.
$Sleep = @{ standby = @('SUB_SLEEP', 'STANDBYIDLE'); hibernate = @('SUB_SLEEP', 'HIBERNATEIDLE'); monitor = @('SUB_VIDEO', 'VIDEOIDLE') }
function Get-AcSeconds([string]$which) {
    $sub = $Sleep[$which][0]; $setting = $Sleep[$which][1]
    $out = (powercfg /query SCHEME_CURRENT $sub $setting | Out-String)
    if ($out -match 'Current AC Power Setting Index:\s*0x([0-9a-fA-F]+)') { return [Convert]::ToInt64($Matches[1], 16) }
    throw "powercfg did not report the AC value of $sub $setting"
}
function Set-AcSeconds([string]$which, [int64]$seconds) {
    powercfg /setacvalueindex SCHEME_CURRENT $Sleep[$which][0] $Sleep[$which][1] $seconds | Out-Null
    powercfg /setactive SCHEME_CURRENT | Out-Null
}

function On-KeepAwake([hashtable]$st) {
    if (-not (Get-Prop $st 'keep_awake')) {
        $st.keep_awake = @{ standby = (Get-AcSeconds 'standby'); hibernate = (Get-AcSeconds 'hibernate') }
        Save-State $st
    }
    Set-AcSeconds 'standby' 0
    Set-AcSeconds 'hibernate' 0
    if ((Get-AcSeconds 'standby') -ne 0 -or (Get-AcSeconds 'hibernate') -ne 0) { throw 'the sleep settings did not read back as Never' }
    Say '  On mains power: never sleep, never hibernate (battery settings unchanged).'
}
function Off-KeepAwake($rec) {
    Set-AcSeconds 'standby' ([int64](Get-Prop $rec 'standby'))
    Set-AcSeconds 'hibernate' ([int64](Get-Prop $rec 'hibernate'))
    Say "  Sleep on mains power back to $([int64](Get-Prop $rec 'standby')) s, hibernate $([int64](Get-Prop $rec 'hibernate')) s (0 = never)."
}

# ------------------------------------------------------------------------------------------------ screen lock
Add-Type -Namespace Switchboard -Name Spi -MemberDefinition '[DllImport("user32.dll")] public static extern bool SystemParametersInfo(uint a, uint b, System.IntPtr c, uint d);' -ErrorAction SilentlyContinue
function Update-ScreenSaver([bool]$active, [int]$seconds, [bool]$secure) {
    # SPI_SETSCREENSAVEACTIVE 0x11, SPI_SETSCREENSAVETIMEOUT 0x0F, SPI_SETSCREENSAVESECURE 0x77; update the profile and tell Windows.
    [void][Switchboard.Spi]::SystemParametersInfo(0x11, [uint32]([int]$active), [IntPtr]::Zero, 3)
    if ($seconds -gt 0) { [void][Switchboard.Spi]::SystemParametersInfo(0x0F, [uint32]$seconds, [IntPtr]::Zero, 3) }
    [void][Switchboard.Spi]::SystemParametersInfo(0x77, [uint32]([int]$secure), [IntPtr]::Zero, 3)
}
function Get-DesktopValue([string]$name) { $v = Get-ItemProperty -Path $DesktopKey -Name $name -ErrorAction SilentlyContinue; if ($v) { [string]$v.$name } else { $null } }
function On-ScreenOffLock([hashtable]$st) {
    if ($ScreenMinutes -lt 1 -or $ScreenMinutes -gt 240) { throw '-ScreenMinutes must be 1 to 240' }
    if (-not (Get-Prop $st 'screen_lock')) {
        $st.screen_lock = @{
            monitor = (Get-AcSeconds 'monitor')
            active = (Get-DesktopValue 'ScreenSaveActive'); timeout = (Get-DesktopValue 'ScreenSaveTimeOut')
            secure = (Get-DesktopValue 'ScreenSaverIsSecure'); exe = (Get-DesktopValue 'SCRNSAVE.EXE')
        }
        Save-State $st
    }
    $secs = $ScreenMinutes * 60
    Set-AcSeconds 'monitor' $secs
    $blank = Join-Path $env:windir 'System32\scrnsave.scr'
    if (-not (Get-DesktopValue 'SCRNSAVE.EXE') -and (Test-Path $blank)) { Set-ItemProperty -Path $DesktopKey -Name 'SCRNSAVE.EXE' -Value $blank }
    Set-ItemProperty -Path $DesktopKey -Name 'ScreenSaveActive' -Value '1'
    Set-ItemProperty -Path $DesktopKey -Name 'ScreenSaveTimeOut' -Value "$secs"
    Set-ItemProperty -Path $DesktopKey -Name 'ScreenSaverIsSecure' -Value '1'
    Update-ScreenSaver $true $secs $true
    Say "  On mains power the screen turns off after $ScreenMinutes min and the session locks then."
}
function Off-ScreenOffLock($rec) {
    Set-AcSeconds 'monitor' ([int64](Get-Prop $rec 'monitor'))
    # The live session first: SystemParametersInfo also writes the registry, so the recorded values go back last.
    $t = 0; if (Get-Prop $rec 'timeout') { $t = [int](Get-Prop $rec 'timeout') }
    Update-ScreenSaver ((Get-Prop $rec 'active') -eq '1') $t ((Get-Prop $rec 'secure') -eq '1')
    foreach ($pair in @(@('ScreenSaveActive', 'active'), @('ScreenSaveTimeOut', 'timeout'), @('ScreenSaverIsSecure', 'secure'), @('SCRNSAVE.EXE', 'exe'))) {
        $was = Get-Prop $rec $pair[1]
        if ($null -eq $was) { Remove-ItemProperty -Path $DesktopKey -Name $pair[0] -ErrorAction SilentlyContinue }
        else { Set-ItemProperty -Path $DesktopKey -Name $pair[0] -Value ([string]$was) }
    }
    Say '  Screen-off time and screen saver lock set back to what they were.'
}

# ------------------------------------------------------------------------------------------------ updates (admin)
# The pause script is fixed text carried inside a daily SYSTEM task (-EncodedCommand), so no file a normal account
# could write decides what runs with admin rights. It writes the same values Settings writes for "Pause for 1 week",
# and never shortens a longer pause. Windows allows at most 35 days of pause from the first one, after which it
# installs updates whatever this does; turn travel mode off and on again when you are back for a day.
$PauseBody = @'
$ErrorActionPreference = 'Stop'
$key = 'HKLM:\SOFTWARE\Microsoft\WindowsUpdate\UX\Settings'
$inv = [cultureinfo]::InvariantCulture
$now = (Get-Date).ToUniversalTime()
$end = $now.AddDays(7)
$cur = Get-ItemProperty -Path $key -ErrorAction SilentlyContinue
if ($cur -and $cur.PSObject.Properties['PauseUpdatesExpiryTime'] -and $cur.PauseUpdatesExpiryTime) {
    $curEnd = ([datetime]::Parse($cur.PauseUpdatesExpiryTime, $inv)).ToUniversalTime()
    if ($curEnd -gt $end) { exit 0 }
}
if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }
$s = $now.ToString('yyyy-MM-ddTHH:mm:ssZ'); $e = $end.ToString('yyyy-MM-ddTHH:mm:ssZ')
foreach ($p in @(@('PauseFeatureUpdatesStartTime', $s), @('PauseFeatureUpdatesEndTime', $e), @('PauseQualityUpdatesStartTime', $s),
                 @('PauseQualityUpdatesEndTime', $e), @('PauseUpdatesStartTime', $s), @('PauseUpdatesExpiryTime', $e))) {
    Set-ItemProperty -Path $key -Name $p[0] -Value $p[1]
}
'@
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
function Get-WuValues { $h = @{}; $v = Get-ItemProperty -Path $WuKey -ErrorAction SilentlyContinue; foreach ($n in $WuNames) { if ($v -and $v.PSObject.Properties[$n]) { $h[$n] = [string]$v.$n } }; $h }
function Get-PauseEnd { $v = Get-WuValues; if ($v.ContainsKey('PauseUpdatesExpiryTime')) { $v['PauseUpdatesExpiryTime'] } else { $null } }

function Invoke-PauseOn {
    if (-not (Test-Admin)) { throw 'the update pause needs admin' }
    Lock-AdminTree $AdminDir
    $rec = Join-Path $AdminDir 'before.json'
    if (-not (Test-Path -LiteralPath $rec)) { (Get-WuValues | ConvertTo-Json) | Set-Content -LiteralPath $rec -Encoding UTF8 }
    # The task carries its script inline, so no file on disk decides what SYSTEM runs.
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($PauseBody))
    $action = New-ScheduledTaskAction -Execute (Join-Path $env:windir 'System32\WindowsPowerShell\v1.0\powershell.exe') -Argument "-NoProfile -NonInteractive -EncodedCommand $encoded"
    $trigger = New-ScheduledTaskTrigger -Daily -At '3:00'
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
    $principal = New-ScheduledTaskPrincipal -UserId 'S-1-5-18' -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskPath $TaskPath -TaskName $PauseTask -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
        -Description 'Switchboard travel mode: renews a 7-day Windows Update pause each day. Removed by travel mode off.' -Force | Out-Null
    & (Join-Path $env:windir 'System32\WindowsPowerShell\v1.0\powershell.exe') -NoProfile -NonInteractive -EncodedCommand $encoded
    $end = Get-PauseEnd
    if (-not $end) { throw 'the pause did not read back' }
    Say "  Windows Update paused until $end (UTC), renewed daily while travel mode is on."
}
function Invoke-PauseOff {
    if (-not (Test-Admin)) { throw 'resuming updates needs admin' }
    Get-ScheduledTask -TaskPath $TaskPath -TaskName $PauseTask -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false
    $rec = Join-Path $AdminDir 'before.json'
    $before = @{}
    if (Test-Path -LiteralPath $rec) { try { $o = Get-Content -LiteralPath $rec -Raw | ConvertFrom-Json; foreach ($p in $o.PSObject.Properties) { $before[$p.Name] = [string]$p.Value } } catch { } }
    foreach ($n in $WuNames) {
        if ($before.ContainsKey($n)) { Set-ItemProperty -Path $WuKey -Name $n -Value $before[$n] }
        else { Remove-ItemProperty -Path $WuKey -Name $n -ErrorAction SilentlyContinue }
    }
    if (Test-Path -LiteralPath $AdminDir) { Remove-Item -LiteralPath $AdminDir -Recurse -Force }
    $end = Get-PauseEnd
    if ($end) { Say "  Windows Update: the pause you had before travel mode stays, until $end (UTC)." } else { Say '  Windows Update resumed.' }
}
function Invoke-AdminRelaunch([string]$part) {
    if (Test-Admin) { if ($part -eq 'PauseOn') { Invoke-PauseOn } else { Invoke-PauseOff }; return $true }
    Say '  Asking Windows for admin (one UAC prompt) for the update pause.'
    $a = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"", 'status', '-AdminPart', $part, '-StateDir', "`"$StateDir`"")
    try { $p = Start-Process (Find-Shell) -Verb RunAs -Wait -PassThru -ArgumentList $a } catch { Say '  The admin prompt was declined; nothing changed for updates.'; return $false }
    return ($p.ExitCode -eq 0)
}

# ------------------------------------------------------------------------------------------------ apps
function Get-AppPath([string]$app) {
    switch ($app) {
        'tailscale' { $p = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'; if (Test-Path $p) { return $p } }
        'rustdesk' { $p = Join-Path $env:ProgramFiles 'RustDesk\rustdesk.exe'; if (Test-Path $p) { return $p } }
        'switchboard' { $r = (& git -C $PSScriptRoot rev-parse --show-toplevel 2>$null); if ($r -and (Test-Path (Join-Path $r 'system/scripts/inbox_server.py'))) { return (Join-Path $r 'system/scripts/inbox_server.py') } }
        'dropbox' {
            foreach ($p in @((Join-Path $env:ProgramFiles 'Dropbox\Client\Dropbox.exe'), (Join-Path ${env:ProgramFiles(x86)} 'Dropbox\Client\Dropbox.exe'), (Join-Path $env:APPDATA 'Dropbox\bin\Dropbox.exe'))) { if ($p -and (Test-Path $p)) { return $p } }
        }
        'onedrive' {
            foreach ($p in @((Join-Path $env:LOCALAPPDATA 'Microsoft\OneDrive\OneDrive.exe'), (Join-Path $env:ProgramFiles 'Microsoft OneDrive\OneDrive.exe'))) { if (Test-Path $p) { return $p } }
        }
    }
    $null
}
function Get-FoundApps { @($KnownApps | Where-Object { Get-AppPath $_ }) }
$AppText = @{
    tailscale = 'check Tailscale is signed in and running (no change)'
    rustdesk = 'check the RustDesk service runs and starts with Windows (no change)'
    switchboard = 'check the switchboard Inbox server answers (no change)'
    dropbox = 'close the Dropbox app while away; open it again at "off" if it was running'
    onedrive = 'close OneDrive while away; open it again at "off" if it was running'
}
function Invoke-AppCheck([string]$app) {
    switch ($app) {
        'tailscale' {
            try { $s = (& (Get-AppPath 'tailscale') status --json | Out-String | ConvertFrom-Json).BackendState } catch { $s = 'unreadable' }
            if ($s -eq 'Running') { Say '  Tailscale: signed in and running.' } else { Say "  Tailscale: $s. Sign in before you leave, or you cannot reach this computer." }
        }
        'rustdesk' {
            $svc = Get-Service RustDesk -ErrorAction SilentlyContinue
            if ($svc -and $svc.Status -eq 'Running' -and "$($svc.StartType)" -eq 'Automatic') { Say '  RustDesk: service running, starts with Windows.' }
            else { Say '  RustDesk: its service is not running on Automatic; run the remote-access rustdesk-harden step before you leave.' }
        }
        'switchboard' {
            $ok = $false
            try { $c = New-Object Net.Sockets.TcpClient; $ok = $c.ConnectAsync('127.0.0.1', 9791).Wait(2000) -and $c.Connected; $c.Close() } catch { }
            if ($ok) { Say '  switchboard Inbox server: answering on 127.0.0.1:9791.' } else { Say '  switchboard Inbox server: not answering; it starts once a phone is paired (remote-access inbox and pair steps).' }
        }
    }
}
function On-App([hashtable]$st, [string]$app) {
    if ($app -in @('tailscale', 'rustdesk', 'switchboard')) { Invoke-AppCheck $app; return }
    $name = if ($app -eq 'dropbox') { 'Dropbox' } else { 'OneDrive' }
    $procs = @(Get-Process -Name $name -ErrorAction SilentlyContinue)
    $apps = Get-Prop $st 'apps'; if ($null -eq $apps) { $apps = @{} } elseif (-not ($apps -is [hashtable])) { $h = @{}; foreach ($p in $apps.PSObject.Properties) { $h[$p.Name] = $p.Value }; $apps = $h }
    if (-not $apps.ContainsKey($app)) { $apps[$app] = @{ was_running = [bool]$procs.Count; path = (Get-AppPath $app) } }
    $st.apps = $apps; Save-State $st
    if ($procs.Count) {
        $procs | ForEach-Object { try { [void]$_.CloseMainWindow() } catch { } }
        Start-Sleep -Seconds 5
        Get-Process -Name $name -ErrorAction SilentlyContinue | Stop-Process -ErrorAction SilentlyContinue
        Say "  $name closed for the trip."
    } else { Say "  $name was not running; left closed." }
}
function Off-App([string]$app, $rec) {
    if ((Get-Prop $rec 'was_running') -and (Get-Prop $rec 'path') -and (Test-Path (Get-Prop $rec 'path'))) {
        Start-Process -FilePath (Get-Prop $rec 'path') -WindowStyle Minimized
        Say "  $app opened again."
    } else { Say "  $app was not running before; left closed." }
}

# ------------------------------------------------------------------------------------------------ verbs
$agentVars = @('CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'SWITCHBOARD_WORKER_ID', 'AMP_THREAD_ID', 'CODEX_SANDBOX') | Where-Object { [Environment]::GetEnvironmentVariable($_) }
if (($Verb -in @('on', 'off') -or $AdminPart) -and $agentVars) { throw "travel mode changes this computer's settings, so a person turns it on or off; an agent may run plan or status only." }
if ($AdminPart) {
    if ($AdminPart -eq 'PauseOn') { Invoke-PauseOn } else { Invoke-PauseOff }
    return
}

$Apps = @($Apps | ForEach-Object { "$_" -split ',' } | ForEach-Object { $_.Trim().ToLowerInvariant() } | Where-Object { $_ })
foreach ($a in $Apps) { if ($KnownApps -notcontains $a) { throw "unknown app '$a'; known: $($KnownApps -join ', ')" } }
$found = @(Get-FoundApps)

if ($Verb -eq 'plan') {
    Say '[Travel mode, light: the plan. Nothing changes.]'
    Say '  Toggles (each off unless you pick it):'
    Say '    -KeepAwake      on mains power, never sleep or hibernate'
    Say "    -ScreenOffLock  on mains power, screen off after $ScreenMinutes min and the session locks"
    Say '    -PauseUpdates   pause Windows Update 7 days, renewed daily while on (one UAC prompt)'
    if ($found.Count) { Say '  Apps found here (-Apps <names>):'; foreach ($a in $found) { Say ("    {0,-12} {1}" -f $a, $AppText[$a]) } }
    else { Say '  No supported apps found (tailscale, rustdesk, switchboard, dropbox, onedrive).' }
    Say '  Turn on: travel-light.ps1 on -KeepAwake ...   Undo all: travel-light.ps1 off'
    return
}

if ($Verb -eq 'status') {
    $st = Read-State
    $row = [ordered]@{
        on = [bool](Get-Prop $st 'on')
        keep_awake = [bool](Get-Prop $st 'keep_awake')
        screen_off_lock = [bool](Get-Prop $st 'screen_lock')
        pause_updates = [bool](Get-Prop $st 'pause_updates')
        update_pause_until = (Get-PauseEnd)
        apps = @(if (Get-Prop $st 'apps') { (Get-Prop $st 'apps').PSObject.Properties.Name } else { @() })
        apps_found = $found
    }
    if ($Json) { $row | ConvertTo-Json -Compress } else { $row.GetEnumerator() | ForEach-Object { Say ("  {0,-18} {1}" -f $_.Key, ($_.Value -join ', ')) } }
    return
}

if ($Verb -eq 'on') {
    $picked = @{ keep = [bool]$KeepAwake; lock = [bool]$ScreenOffLock; pause = [bool]$PauseUpdates; apps = $Apps }
    if (-not ($KeepAwake -or $ScreenOffLock -or $PauseUpdates -or $Apps.Count)) {
        if ($NonInteractive) { throw 'name at least one toggle (-KeepAwake, -ScreenOffLock, -PauseUpdates, -Apps)' }
        $ask = { param($q) (Read-Host "  $q [y/N]") -match '^(y|yes)$' }
        $picked.keep = & $ask 'Keep awake on mains power (never sleep or hibernate)?'
        $picked.lock = & $ask "Screen off after $ScreenMinutes min on mains power, and lock then?"
        $picked.pause = & $ask 'Pause Windows Update while away (one admin prompt)?'
        $picked.apps = @($found | Where-Object { & $ask "$($_): $($AppText[$_])?" })
    }
    foreach ($a in $picked.apps) { if ($found -notcontains $a) { throw "$a is not installed here" } }
    $st = Read-State
    $st.on = $true; $st.since = (Get-Date).ToString('o'); Save-State $st
    $failed = $false
    if ($picked.keep) { Say '[keep awake]'; try { On-KeepAwake $st } catch { Say "  FAILED: $($_.Exception.Message)"; $failed = $true } }
    if ($picked.lock) { Say '[screen-off lock]'; try { On-ScreenOffLock $st } catch { Say "  FAILED: $($_.Exception.Message)"; $failed = $true } }
    if ($picked.pause) {
        Say '[pause updates]'
        $st.pause_updates = $true; Save-State $st
        if (-not (Invoke-AdminRelaunch 'PauseOn')) { $st.Remove('pause_updates'); Save-State $st; Say '  FAILED: the update pause did not finish.'; $failed = $true }
    }
    foreach ($a in $picked.apps) { Say "[$a]"; try { On-App $st $a } catch { Say "  FAILED: $($_.Exception.Message)"; $failed = $true } }
    Say 'Travel mode is on. Turn everything back with: travel-light.ps1 off'
    if ($failed) { exit 1 }
    return
}

if ($Verb -eq 'off') {
    $st = Read-State
    if (-not $st.Count) { Say 'Travel mode was not on; nothing to undo.'; return }
    $failed = $false
    $apps = Get-Prop $st 'apps'
    if ($apps) { foreach ($p in @($apps.PSObject.Properties)) { Say "[$($p.Name)]"; try { Off-App $p.Name $p.Value } catch { Say "  FAILED: $($_.Exception.Message)"; $failed = $true } } }
    if (Get-Prop $st 'pause_updates') { Say '[resume updates]'; if (-not (Invoke-AdminRelaunch 'PauseOff')) { $failed = $true; Say '  FAILED: run off again to resume updates (the pause also ends by itself within 7 days).' } }
    if (Get-Prop $st 'screen_lock') { Say '[screen-off lock]'; try { Off-ScreenOffLock (Get-Prop $st 'screen_lock') } catch { Say "  FAILED: $($_.Exception.Message)"; $failed = $true } }
    if (Get-Prop $st 'keep_awake') { Say '[keep awake]'; try { Off-KeepAwake (Get-Prop $st 'keep_awake') } catch { Say "  FAILED: $($_.Exception.Message)"; $failed = $true } }
    if ($failed) { Say 'Some steps did not undo (above); run off again. The record is kept until everything is back.'; exit 1 }
    Remove-Item -LiteralPath $StateFile -Force
    Say 'Travel mode is off; everything it changed is back as it was.'
    return
}

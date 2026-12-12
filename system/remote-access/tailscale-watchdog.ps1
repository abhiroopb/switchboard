<#
.SYNOPSIS
  Tailscale watchdog for switchboard's remote access: one check, one state file, one log line per change.

.DESCRIPTION
  Runs from the task the remote-access tailscale-watchdog step registers (every 5 minutes and at sign-in).
  One check reads BackendState from `tailscale status --json`. Running clears an outage. Anything else starts or
  continues one, and after 10 minutes down the watchdog starts the Tailscale app (tailscale-ipn.exe) once per
  outage, which reconnects it after most stalls. The Tailscale service itself restarts on failure through the
  service recovery settings of the tailscale-service step. The watchdog never changes Tailscale's settings and
  never signs in.

.EXAMPLE
  pwsh -NoProfile -File system/remote-access/tailscale-watchdog.ps1 -Once
  pwsh -NoProfile -File system/remote-access/tailscale-watchdog.ps1 -Once -NoAction   # read only
#>
param([switch]$Once, [switch]$NoAction, [string]$StateDir = '', [string]$TailscaleExe = '')
$ErrorActionPreference = 'Stop'

if (-not $StateDir) { $StateDir = Join-Path $env:LOCALAPPDATA 'switchboard\remote-access' }
if (-not $TailscaleExe) { $TailscaleExe = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe' }
$Ipn = Join-Path (Split-Path -Parent $TailscaleExe) 'tailscale-ipn.exe'
$StateFile = Join-Path $StateDir 'tailscale-watchdog.json'
$LogFile = Join-Path $StateDir 'tailscale-watchdog.log'
$Known = 'Running', 'Stopped', 'NeedsLogin', 'NeedsMachineAuth', 'Starting', 'NoState'
$StartAfterMinutes = 10

function Get-BackendState {
    if (-not (Test-Path -LiteralPath $TailscaleExe)) { return 'absent' }
    $job = Start-Job -ScriptBlock { param($exe) & $exe status --json 2>$null | Out-String } -ArgumentList $TailscaleExe
    if (-not (Wait-Job $job -Timeout 20)) { Stop-Job $job; Remove-Job $job -Force; return 'unreadable' }
    $text = Receive-Job $job; Remove-Job $job -Force
    try { $s = ($text | ConvertFrom-Json).BackendState } catch { return 'unreadable' }
    if ($Known -contains $s) { return $s }
    'unreadable'
}

function Write-Log([string]$line) {
    if (-not (Test-Path -LiteralPath $StateDir)) { New-Item -ItemType Directory -Path $StateDir -Force | Out-Null }
    Add-Content -LiteralPath $LogFile -Value ('{0:yyyy-MM-dd HH:mm:ss zzz} {1}' -f (Get-Date), $line)
}

function Invoke-Check {
    $now = Get-Date
    $state = @{ down_since = $null; started_app = $false; last = $null }
    if (Test-Path -LiteralPath $StateFile) {
        try { $o = Get-Content -LiteralPath $StateFile -Raw | ConvertFrom-Json; foreach ($p in $o.PSObject.Properties) { $state[$p.Name] = $p.Value } } catch { }
    }
    $backend = Get-BackendState
    $action = 'none'
    if ($backend -eq 'Running' -or $backend -eq 'absent') {
        if ($state.down_since) { Write-Log "Tailscale is $backend again (down since $($state.down_since))" }
        $state.down_since = $null; $state.started_app = $false
    } else {
        if (-not $state.down_since) { $state.down_since = $now.ToString('o'); Write-Log "Tailscale is $backend" }
        $mins = ($now - [datetime]::Parse($state.down_since)).TotalMinutes
        if ($mins -ge $StartAfterMinutes -and -not $state.started_app) {
            $action = 'start-app'
            if (-not $NoAction -and (Test-Path -LiteralPath $Ipn)) {
                if (-not (Get-Process -Name tailscale-ipn -ErrorAction SilentlyContinue)) { Start-Process -FilePath $Ipn }
                $state.started_app = $true
                Write-Log "Tailscale down $([int]$mins) minutes: started the Tailscale app"
            }
        }
    }
    $state.last = $now.ToString('o')
    if (-not $NoAction) {
        if (-not (Test-Path -LiteralPath $StateDir)) { New-Item -ItemType Directory -Path $StateDir -Force | Out-Null }
        ($state | ConvertTo-Json) | Set-Content -LiteralPath $StateFile -Encoding UTF8
    }
    [pscustomobject]@{ state = $backend; down_since = $state.down_since; action = $action } | ConvertTo-Json -Compress
}

if ($Once) { Invoke-Check; return }
Write-Host 'Use -Once (the scheduled task runs it every 5 minutes).'

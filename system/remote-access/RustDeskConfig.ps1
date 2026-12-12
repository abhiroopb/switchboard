# RustDesk settings-file helpers for remote-access.ps1. Dot-sourced; pure text functions plus one file write, so
# test_remote_access.py can test them on temp files.
#
# Why a file and not `rustdesk.exe --option`: `--option` goes through the running RustDesk service (its named pipe).
# With the service stopped, as the setup keeps it until it is configured, the CLI falls back to the settings of the
# account running it, not the service's, and it refuses security options. The service reads its settings from the
# LocalService profile, so the setup writes them there with the service stopped, and reads that file back.

# The service's own settings file. RustDesk runs as LocalSystem and maps systemprofile to ServiceProfiles\LocalService.
function Get-RustDeskServiceSettingsPath {
    Join-Path $env:windir 'ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config\RustDesk2.toml'
}

# The [options] table of a RustDesk settings file, as a hashtable. Reads 'literal' and "basic" strings.
function Get-RustDeskTomlOptions([string]$text) {
    $out = @{}
    $inOptions = $false
    foreach ($line in ($text -split "`r?`n")) {
        $t = $line.Trim()
        if ($t -match '^\[') { $inOptions = ($t -match '^\[\s*options\s*\]$'); continue }
        if (-not $inOptions -or -not $t -or $t.StartsWith('#')) { continue }
        if ($t -match "^[""']?([\w-]+)[""']?\s*=\s*'([^']*)'$") { $out[$Matches[1]] = $Matches[2]; continue }
        if ($t -match '^["'']?([\w-]+)["'']?\s*=\s*"((?:[^"\\]|\\[\s\S])*)"$') {
            $out[$Matches[1]] = ($Matches[2] -replace '\\"', '"' -replace '\\\\', '\')
        }
    }
    $out
}

# The text with each option set in its [options] table; every other line is kept as it was.
function Set-RustDeskTomlOptions([string]$text, [System.Collections.IDictionary]$options) {
    foreach ($k in $options.Keys) {
        if ($k -notmatch '^[\w-]+$') { throw "RustDesk option name '$k' is not a plain key" }
        if ("$($options[$k])" -match "['`r`n]") { throw "RustDesk option $k has a quote or line break in its value" }
    }
    $lines = [System.Collections.Generic.List[string]]::new()
    if ($text) { $lines.AddRange([string[]]($text -split "`r?`n")) }
    while ($lines.Count -and -not $lines[$lines.Count - 1].Trim()) { $lines.RemoveAt($lines.Count - 1) }
    $start = -1
    for ($i = 0; $i -lt $lines.Count; $i++) { if ($lines[$i].Trim() -match '^\[\s*options\s*\]$') { $start = $i; break } }
    if ($start -lt 0) {
        if ($lines.Count) { $lines.Add('') }
        $lines.Add('[options]')
        $start = $lines.Count - 1
    }
    $end = $lines.Count
    for ($i = $start + 1; $i -lt $lines.Count; $i++) { if ($lines[$i].Trim() -match '^\[') { $end = $i; break } }
    $done = @{}
    for ($i = $start + 1; $i -lt $end; $i++) {
        if ($lines[$i].Trim() -match "^[""']?([\w-]+)[""']?\s*=") {
            $k = $Matches[1]
            if ($options.Contains($k)) { $lines[$i] = "$k = '$($options[$k])'"; $done[$k] = $true }
        }
    }
    $insert = $end
    while ($insert -gt $start + 1 -and -not $lines[$insert - 1].Trim()) { $insert-- }
    foreach ($k in $options.Keys) {
        if (-not $done[$k]) { $lines.Insert($insert, "$k = '$($options[$k])'"); $insert++ }
    }
    ($lines -join "`n") + "`n"
}

# The option names whose value in the text is not exactly the wanted one.
function Get-RustDeskOptionMisses([string]$text, [System.Collections.IDictionary]$options) {
    $have = Get-RustDeskTomlOptions $text
    @($options.Keys | Where-Object { -not $have.ContainsKey($_) -or $have[$_] -cne "$($options[$_])" })
}

# Merge the options into the settings file at $path (created when missing, UTF-8 without a BOM), then read it back.
# Returns the names that did not read back exactly; empty means every option is in the file.
function Write-RustDeskSettings([string]$path, [System.Collections.IDictionary]$options) {
    $dir = Split-Path -Parent $path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    $text = if (Test-Path -LiteralPath $path) { [IO.File]::ReadAllText($path) } else { '' }
    $new = Set-RustDeskTomlOptions $text $options
    [IO.File]::WriteAllText($path, $new, [Text.UTF8Encoding]::new($false))
    Get-RustDeskOptionMisses ([IO.File]::ReadAllText($path)) $options
}

# True once the running RustDesk service has opened its settings pipe (the "RustDesk\query" pipe), which the
# password step needs. RustDesk's own deploy script waits 20 seconds after starting the service; this polls instead.
function Wait-RustDeskPipe([int]$seconds = 90) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            if ([IO.Directory]::GetFiles('\\.\pipe\') | Where-Object { $_ -like '*\pipe\RustDesk\query' }) { return $true }
        } catch { }
        Start-Sleep -Seconds 2
    }
    $false
}

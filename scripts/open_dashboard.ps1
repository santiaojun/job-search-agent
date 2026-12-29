# Open the local dashboard in Chrome without copying the login link by hand.
# Starts the dashboard first if it is not running (reuses start_background.ps1), then reads the one-time login
# URL the running server printed to its own log on F: and opens it in Chrome. Authentication is unchanged: the
# per-launch token sets the HttpOnly/SameSite=Strict cookie and every POST still needs the CSRF token.
# The token is never printed here.
$root = Split-Path -Parent $PSScriptRoot

function Get-DashboardProc {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match "job_agent dashboard" } | Sort-Object CreationDate | Select-Object -First 1
}

$proc = Get-DashboardProc
if (-not $proc) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "start_background.ps1") -Only dashboard | Out-Null
    Start-Sleep -Seconds 2
    $proc = Get-DashboardProc
}
$started = if ($proc) { $proc.CreationDate.AddSeconds(-5) } else { (Get-Date).AddMinutes(-1) }

$url = $null
for ($i = 0; $i -lt 40 -and -not $url; $i++) {
    # the log of the RUNNING server: written at or after its start time
    $logs = Get-ChildItem (Join-Path $root "runs") -Filter "dashboard-*.log" |
        Where-Object { $_.LastWriteTime -ge $started -or $_.CreationTime -ge $started } | Sort-Object CreationTime -Descending
    foreach ($l in $logs) {
        $m = Select-String -Path $l.FullName -Pattern "http://127\.0\.0\.1:\d+/login\?token=[A-Za-z0-9_\-]+" |
            Select-Object -Last 1
        if ($m) { $url = $m.Matches[0].Value; break }
    }
    if (-not $url) { Start-Sleep -Milliseconds 500 }
}
if (-not $url) { Write-Output "Dashboard login link not found; see runs\dashboard-*.log"; exit 1 }

$chrome = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
            "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
            "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if ($chrome) { Start-Process -FilePath $chrome -ArgumentList $url } else { Start-Process $url }
Write-Output "Dashboard opened in Chrome (login link read from the running server's log)."

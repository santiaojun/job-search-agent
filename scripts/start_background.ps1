# Start the dashboard and/or one discovery + preparation pass as detached processes, so they keep running
# without a Claude Code (or any terminal) session. Runs ONCE when you start it: it creates no scheduled task,
# submits nothing and sends no email. Logs go to runs\ on the project drive.
#
#   powershell -ExecutionPolicy Bypass -File scripts\start_background.ps1              # dashboard + run-day
#   powershell -ExecutionPolicy Bypass -File scripts\start_background.ps1 -Only dashboard
#   powershell -ExecutionPolicy Bypass -File scripts\start_background.ps1 -Only runday
param([ValidateSet("all", "dashboard", "runday")] [string]$Only = "all")

$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root ".venv\Scripts\python.exe"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$tmp = (Join-Path $env:TEMP "job-agent")
New-Item -ItemType Directory -Force $tmp | Out-Null
$env:TEMP = $tmp; $env:TMP = $tmp

function Test-Running([string]$sub) {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match "job_agent $sub" } | Select-Object -First 1
}

function Start-Detached([string]$name, [string[]]$argv) {
    $log = Join-Path $root "runs\$name-$stamp.log"
    $p = Start-Process -FilePath $py -ArgumentList $argv -WorkingDirectory $root -WindowStyle Minimized `
        -RedirectStandardOutput $log -RedirectStandardError "$log.err" -PassThru
    Write-Output "$name started (pid $($p.Id)); log $log"
}

if ($Only -in "all", "dashboard") {
    if (Test-Running "dashboard") { Write-Output "dashboard already running: not started twice" }
    else { Start-Detached "dashboard" @("-u", "-m", "job_agent", "dashboard", "--no-browser") }
}
if ($Only -in "all", "runday") {
    if (Test-Running "run-day") { Write-Output "run-day already running: not started twice" }
    else { Start-Detached "run-day" @("-m", "job_agent", "run-day", "--fresh-slot") }
}
Write-Output "Memory and process check: .venv\Scripts\python -m job_agent proc-audit"

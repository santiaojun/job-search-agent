# Entry point for the Windows Task Scheduler tasks (installed by scripts\automation.ps1 -Action install).
# Runs ONE pass and exits. Never opens an application browser, never submits, never sends email.
#   -Mode discovery : run-day --fresh-slot --no-prefill (fetch due boards, classify, replenish to 30 with the
#                     strict 24 h rule, cache resume content + answers; PDFs are built only on Review;
#                     routine protected cleanup runs at the end when storage.auto_cleanup is on)
#   -Mode outreach  : read-only Gmail check (match application confirmations), record sent/replied outreach, collect startup leads (HN, YC, Product Hunt, alert emails, manual import), pick up to 10 with a contact (+ apply-link records), create Gmail DRAFTS only
# Safe to run by hand. Skips (exit 0) when paused by the user, when another pass is running, or when memory is low;
# the job agent's own resource manager pauses safely under pressure (exit 3) and resumes from its checkpoint.
#   -Trigger manual : started from the dashboard's "Refresh ... Now" button (src\job_agent\refresh.py). Same guards,
#                     except that it also runs while scheduled passes are paused and after today's outreach pass
#                     (the daily outreach limit still applies inside outreach-recommend).
# Status for the dashboard: data\automation\status-<mode>.json (state, trigger, times, log/output paths, reason).
param([ValidateSet("discovery", "outreach")] [string]$Mode = "discovery",
      [ValidateSet("scheduled", "manual")] [string]$Trigger = "scheduled")

$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "runs\scheduled"
New-Item -ItemType Directory -Force $logDir | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$log = Join-Path $logDir "$Mode-$stamp.log"
$tmp = (Join-Path $env:TEMP "job-agent")
New-Item -ItemType Directory -Force $tmp | Out-Null
$env:TEMP = $tmp; $env:TMP = $tmp; $env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"

function Write-Log([string]$m) { Add-Content -Path $log -Value "$(Get-Date -Format s) $m" -Encoding UTF8 }
function Get-Utc { (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ss'Z'") }

# status file read by the dashboard; fields are merged so last_success_at survives failed or skipped passes
$statusFile = Join-Path $root "data\automation\status-$Mode.json"
function Save-Status([hashtable]$fields) {
    $cur = @{}
    if (Test-Path $statusFile) {
        try { (Get-Content $statusFile -Raw -Encoding UTF8 | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $cur[$_.Name] = $_.Value } } catch { }
    }
    foreach ($k in $fields.Keys) { $cur[$k] = $fields[$k] }
    $tmpFile = "$statusFile.tmp"
    [IO.File]::WriteAllText($tmpFile, ($cur | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding($false)))
    Move-Item -Force $tmpFile $statusFile
}
function Skip-Pass([string]$why) {
    Write-Log $why
    Save-Status @{ state = "skipped"; trigger = $Trigger; reason = $why; finished_at = (Get-Utc); pid = $null; log = $log }
    exit 0
}

function Invoke-Agent([string]$name, [string[]]$argv) {
    $out = Join-Path $logDir "$Mode-$stamp-$name.out.log"
    Write-Log "start: $name"
    $p = Start-Process -FilePath $py -ArgumentList $argv -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardOutput $out -RedirectStandardError "$out.err" -Wait -PassThru
    Write-Log "end: $name exit $($p.ExitCode) (output $out)"
    return $p.ExitCode
}

# The workflow follows the California day (America/Los_Angeles, DST included, from Windows' own zone rules),
# whatever the PC's timezone is. Outreach is triggered hourly but runs once per California day: a completed pass
# leaves data\automation\outreach-done-<LA date>; later triggers that day exit silently (no log file).
$laZone = [TimeZoneInfo]::FindSystemTimeZoneById("Pacific Standard Time")
$laNow = [TimeZoneInfo]::ConvertTime([DateTimeOffset]::Now, $laZone)
$laDay = $laNow.ToString("yyyy-MM-dd")
$stateDir = Join-Path $root "data\automation"
New-Item -ItemType Directory -Force $stateDir | Out-Null
$doneMarker = Join-Path $stateDir "outreach-done-$laDay"
if ($Mode -eq "outreach" -and $Trigger -eq "scheduled" -and (Test-Path $doneMarker)) { exit 0 }

if ($Trigger -eq "scheduled" -and (Test-Path (Join-Path $root "data\automation.paused"))) { Skip-Pass "scheduled passes are paused by the user (automation.ps1 -Action resume)" }

$mutex = New-Object System.Threading.Mutex($false, "Local\JobAgentScheduled-$Mode")
if (-not $mutex.WaitOne(0)) {
    Write-Log "another $Mode pass is running: skipped"
    # the running pass owns the status file; a manual click that raced it is told so without touching that status
    exit 0
}
try {
    $pattern = if ($Mode -eq "discovery") { "job_agent (run-day|daily)" } else { "job_agent (outreach-|mail-check)" }
    $busy = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match $pattern } | Select-Object -First 1
    if ($busy) { Skip-Pass "a job_agent $Mode process is already running (pid $($busy.ProcessId)): not started twice" }
    $freeMb = [int]((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1024)
    if ($freeMb -lt 1024) { Skip-Pass "only $freeMb MB RAM free (needs 1024 MB): skipped, the next run retries" }
    Write-Log "$Mode pass ($Trigger); $freeMb MB RAM free; California $($laNow.ToString('yyyy-MM-dd HH:mm zzz'))"
    $outFile = if ($Mode -eq "discovery") { Join-Path $logDir "$Mode-$stamp-run-day.out.log" } else { "" }
    Save-Status @{ state = "running"; trigger = $Trigger; pid = $PID; started_at = (Get-Utc); finished_at = $null;
                   reason = ""; log = $log; output = $outFile; california_day = $laDay }
    if ($Mode -eq "discovery") {
        $rc = Invoke-Agent "run-day" @("-m", "job_agent", "run-day", "--fresh-slot", "--no-prefill")
        if ($rc -eq 3) {
            Write-Log "paused by the memory guard / busy phase; the next run resumes from the checkpoint"
            Save-Status @{ state = "paused"; finished_at = (Get-Utc); pid = $null; exit_code = $rc;
                           reason = "paused by the memory guard or another heavy phase; the next run resumes" }
        } elseif ($rc -eq 0) {
            $t = Get-Utc
            Save-Status @{ state = "done"; finished_at = $t; last_success_at = $t; last_success_started_at = $(
                           (Get-Content $statusFile -Raw -Encoding UTF8 | ConvertFrom-Json).started_at); pid = $null;
                           exit_code = $rc; last_output = $outFile }
        } else {
            Save-Status @{ state = "failed"; finished_at = (Get-Utc); pid = $null; exit_code = $rc;
                           reason = "run-day exited with code $rc (see $outFile.err)" }
        }
    } else {
        Invoke-Agent "mail-check" @("-m", "job_agent", "mail-check") | Out-Null      # read-only: match confirmations
        Invoke-Agent "outreach-reconcile" @("-m", "job_agent", "outreach-reconcile") | Out-Null
        # research: a NEW monthly HN "Who is hiring?" thread is added once (read-only public API); otherwise the
        # unfinished research checkpoint resumes. Paused research (memory) continues on the next daily pass.
        $research = @("-m", "job_agent", "outreach-research", "--limit", "40")
        $seenFile = Join-Path $root "data\outreach_research\hn_threads_added.txt"
        try {
            $hits = (Invoke-RestMethod -TimeoutSec 20 -Uri "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=6").hits
            $thread = $hits | Where-Object { $_.title -like "Ask HN: Who is hiring?*" } | Select-Object -First 1
            $seen = if (Test-Path $seenFile) { Get-Content $seenFile } else { @("50716606", "50338728") }
            if ($thread -and ($seen -notcontains [string]$thread.objectID)) {
                $research += @("--thread-id", [string]$thread.objectID)
                Add-Content -Path $seenFile -Value ([string]$thread.objectID) -Encoding UTF8
                Write-Log "new HN hiring thread: $($thread.title)"
            }
        } catch { Write-Log "HN thread lookup failed: $($_.Exception.Message) (research resumes the checkpoint only)" }
        $rcResearch = Invoke-Agent "outreach-research" $research
        # startup sources beyond HN: public YC pages, Product Hunt feed (exploratory), startup alert emails
        # (read-only Gmail), manual import inbox. Leads only; a failure here never blocks the HN picks.
        $rcDiscover = Invoke-Agent "outreach-discover" @("-m", "job_agent", "outreach-discover")
        if ($rcDiscover -ne 0) { Write-Log "outreach-discover exited $rcDiscover (recommend continues with what is stored)" }
        $rcRecommend = Invoke-Agent "outreach-recommend" @("-m", "job_agent", "outreach-recommend", "--max", "10")
        $rcDrafts = Invoke-Agent "outreach-drafts" @((Join-Path $root "scripts\outreach_drafts.py"))
        if ($rcResearch -ne 3 -and $rcRecommend -eq 0 -and $rcDrafts -eq 0) {
            Set-Content -Path $doneMarker -Value "completed $(Get-Date -Format s) local ($Trigger)" -Encoding UTF8
            Write-Log "outreach complete for California day $laDay"
            $t = Get-Utc
            Save-Status @{ state = "done"; finished_at = $t; last_success_at = $t; pid = $null; reason = "" }
        } else {
            Write-Log "outreach not complete (research $rcResearch, recommend $rcRecommend, drafts $rcDrafts): the next hourly trigger retries today"
            Save-Status @{ state = $(if ($rcResearch -eq 3 -or $rcRecommend -eq 3) { "paused" } else { "failed" }); finished_at = (Get-Utc); pid = $null;
                           reason = "not complete (research $rcResearch, recommend $rcRecommend, drafts $rcDrafts); the next hourly trigger retries today" }
        }
    }
} catch {
    Write-Log "error: $($_.Exception.Message)"
    Save-Status @{ state = "failed"; finished_at = (Get-Utc); pid = $null; reason = "script error: $($_.Exception.Message)" }
} finally {
    $mutex.ReleaseMutex()
}


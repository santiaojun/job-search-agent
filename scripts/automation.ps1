# Control the Job Agent's Windows Task Scheduler automation (installed with the user's approval, 2026-12-16).
#   powershell -ExecutionPolicy Bypass -File scripts\automation.ps1 -Action install   # create/update the 3 tasks
#   ... -Action status     # tasks, last/next run, last result, RAM, latest logs
#   ... -Action pause      # tasks stay scheduled but every pass exits at once (data\automation.paused)
#   ... -Action resume     # remove the pause flag
#   ... -Action run-now    # start one discovery pass now (scheduled task, not tied to this window)
#   ... -Action disable    # disable the 3 tasks (enable turns them back on)
#   ... -Action uninstall  # delete the 3 tasks (nothing else is touched)
# Tasks run only while you are logged on, as you, without stored passwords; missed runs start when the PC is
# available again. Nothing here submits an application or sends email.
param([ValidateSet("install", "status", "pause", "resume", "run-now", "disable", "enable", "uninstall")]
      [string]$Action = "status")

$root = Split-Path -Parent $PSScriptRoot
$folder = "\JobAgent\"
$names = @("JobAgent-Discovery", "JobAgent-Outreach", "JobAgent-Dashboard")
$pauseFlag = Join-Path $root "data\automation.paused"
$ps = "$env:WINDIR\System32\WindowsPowerShell\v1.0\powershell.exe"

function New-PsAction([string]$script, [string]$arguments) {
    New-ScheduledTaskAction -Execute $ps -WorkingDirectory $root `
        -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$root\scripts\$script`" $arguments"
}

switch ($Action) {
    "install" {
        $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
        $common = @{ StartWhenAvailable = $true; AllowStartIfOnBatteries = $true; DontStopIfGoingOnBatteries = $true;
                     MultipleInstances = "IgnoreNew"; Priority = 7 }

        # discovery + preparation every hour (timezone-independent; the agent itself uses the California day),
        # plus 5 minutes after logon (covers restarts)
        $every2h = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(5) `
            -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration (New-TimeSpan -Days 3650)
        $logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
        $logon.Delay = "PT5M"
        $s = New-ScheduledTaskSettingsSet @common -RunOnlyIfNetworkAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 3)
        Register-ScheduledTask -TaskPath $folder -TaskName "JobAgent-Discovery" -Force -Principal $principal -Settings $s `
            -Trigger @($every2h, $logon) -Action (New-PsAction "scheduled_task.ps1" "-Mode discovery") `
            -Description "Job Agent: discovery (strict 24 h) + preparation. No browser, never submits." | Out-Null

        # startup outreach once per CALIFORNIA day (Gmail drafts only): triggered hourly at :35; scheduled_task.ps1
        # runs it only if today's California pass (DST-aware) has not completed yet
        $daily = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(35) `
            -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration (New-TimeSpan -Days 3650)
        $s2 = New-ScheduledTaskSettingsSet @common -RunOnlyIfNetworkAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 90)
        Register-ScheduledTask -TaskPath $folder -TaskName "JobAgent-Outreach" -Force -Principal $principal -Settings $s2 `
            -Trigger $daily -Action (New-PsAction "scheduled_task.ps1" "-Mode outreach") `
            -Description "Job Agent: up to 5 startup outreach Gmail DRAFTS a day. Never sends." | Out-Null

        # dashboard at logon (start_background.ps1 never starts it twice)
        $logon2 = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
        $logon2.Delay = "PT1M"
        $s3 = New-ScheduledTaskSettingsSet @common -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
        Register-ScheduledTask -TaskPath $folder -TaskName "JobAgent-Dashboard" -Force -Principal $principal -Settings $s3 `
            -Trigger $logon2 -Action (New-PsAction "start_background.ps1" "-Only dashboard") `
            -Description "Job Agent: local dashboard (127.0.0.1 only) at logon." | Out-Null
        Write-Output "installed: $($names -join ', ') in Task Scheduler folder $folder"
    }
    "pause"   { New-Item -ItemType File -Force $pauseFlag | Out-Null; Write-Output "paused (scheduled passes exit at once; a running pass finishes its current step)" }
    "resume"  { Remove-Item -Force -ErrorAction SilentlyContinue $pauseFlag; Write-Output "resumed" }
    "run-now" { Start-ScheduledTask -TaskPath $folder -TaskName "JobAgent-Discovery"; Write-Output "discovery pass started" }
    "disable" { foreach ($n in $names) { Disable-ScheduledTask -TaskPath $folder -TaskName $n | Out-Null }; Write-Output "disabled" }
    "enable"  { foreach ($n in $names) { Enable-ScheduledTask -TaskPath $folder -TaskName $n | Out-Null }; Write-Output "enabled" }
    "uninstall" { foreach ($n in $names) { Unregister-ScheduledTask -TaskPath $folder -TaskName $n -Confirm:$false }; Write-Output "removed" }
    "status" {
        $la = [TimeZoneInfo]::FindSystemTimeZoneById("Pacific Standard Time")
        $done = Get-ChildItem (Join-Path $root "data\automation") -Filter "outreach-done-*" -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
        Write-Output ("California now: " + [TimeZoneInfo]::ConvertTime([DateTimeOffset]::Now, $la).ToString("yyyy-MM-dd HH:mm zzz") + "; last completed outreach day: " + $(if ($done) { $done.Name -replace "outreach-done-", "" } else { "none" }))
        foreach ($n in $names) {
            $t = Get-ScheduledTask -TaskPath $folder -TaskName $n -ErrorAction SilentlyContinue
            if (-not $t) { Write-Output "$n : not installed"; continue }
            $i = $t | Get-ScheduledTaskInfo
            Write-Output ("{0,-20} {1,-9} result {2}" -f $n, $t.State, $i.LastTaskResult)
            foreach ($k in @(@("last", $i.LastRunTime), @("next", $i.NextRunTime))) {
                if ($k[1] -and $k[1].Year -gt 2000) {
                    $ca = [TimeZoneInfo]::ConvertTime([DateTimeOffset]$k[1], $la)
                    Write-Output ("    {0}: California {1}   Windows local {2}" -f $k[0], $ca.ToString("yyyy-MM-dd HH:mm zzz"), $k[1].ToString("yyyy-MM-dd HH:mm"))
                } else { Write-Output ("    {0}: -" -f $k[0]) }
            }
        }
        Write-Output ("paused: " + (Test-Path $pauseFlag))
        Write-Output ("RAM free: {0} MB" -f [int]((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1024))
        Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match "job_agent" } |
            ForEach-Object { "  pid {0,-6} {1,6} MB  {2}" -f $_.ProcessId, [int]($_.WorkingSetSize / 1MB), ($_.CommandLine -replace '^.*-m job_agent', 'job_agent') }
        Get-ChildItem (Join-Path $root "runs\scheduled") -Filter "*.log" -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -notmatch "\.out\.log" } | Sort-Object LastWriteTime -Descending | Select-Object -First 3 |
            ForEach-Object { "--- $($_.FullName)"; Get-Content $_.FullName -Tail 4 }
    }
}


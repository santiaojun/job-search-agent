"""Dashboard refresh controls: status of the job-discovery and startup-outreach passes, and manual triggers.

Both passes are run by ONE entry point, ``scripts/scheduled_task.ps1`` (Windows Task Scheduler every hour, or a
"Refresh ... Now" click). The script writes ``data/automation/status-<mode>.json`` at start / skip / end; this
module reads it and adds what only the database knows while a pass runs (boards read, new jobs, prepared jobs).

A manual refresh goes through the same script and the same guards (one pass per workflow: a named mutex plus a
process check; at least 1 GB RAM free; run-day's own heavy-phase lock, memory guard, strict 24 h eligibility and
lazy PDFs). It differs from a scheduled pass only in that it runs even when scheduled automation is paused and
even when today's outreach pass already ran; the daily outreach limit still applies. Never submits, never sends.

Times: the workflow day is the California day (America/Los_Angeles, DST-aware); times are shown in California
time and Windows local time.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

MODES = ("discovery", "outreach")
TASKS = {"discovery": "JobAgent-Discovery", "outreach": "JobAgent-Outreach"}
TASK_FOLDER = "\\JobAgent\\"
MINUTE = {"discovery": 5, "outreach": 35}          # hourly trigger minute (scripts/automation.ps1 install)
STARTING_GRACE_S = 120                              # a click is "starting" until the script reports in
MIN_FREE_MB = 1024                                  # same floor as scheduled_task.ps1
LA = "America/Los_Angeles"


def state_dir(cfg) -> Path:
    return cfg.path("data/automation")


def status_path(cfg, mode: str) -> Path:
    return state_dir(cfg) / f"status-{mode}.json"


def _utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def show(ts: str | datetime | None) -> str:
    """'2026-12-16 19:05 PST (local 12-17 11:05)' or ''."""
    t = ts if isinstance(ts, datetime) else _utc(ts)
    if t is None:
        return ""
    ca = t.astimezone(ZoneInfo(LA))
    loc = t.astimezone()
    return f"{ca:%Y-%m-%d %H:%M} {ca.tzname()} (local {loc:%m-%d %H:%M})"


def read_status(cfg, mode: str) -> dict:
    try:
        return json.loads(status_path(cfg, mode).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def write_status(cfg, mode: str, data: dict) -> None:
    p = status_path(cfg, mode)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _alive(pid) -> bool:
    from job_agent.resources import pid_alive
    try:
        return bool(pid) and pid_alive(int(pid))
    except (TypeError, ValueError):
        return False


def is_running(cfg, mode: str, st: dict | None = None, now: datetime | None = None) -> bool:
    st = read_status(cfg, mode) if st is None else st
    now = now or datetime.now(timezone.utc)
    if st.get("state") == "running":
        return _alive(st.get("pid"))
    if st.get("state") == "starting":
        t = _utc(st.get("requested_at"))
        return t is not None and (now - t).total_seconds() < STARTING_GRACE_S
    return False


# ------------------------------------------------------------------ schedule
_TASK_CACHE: dict = {"at": 0.0, "data": None}


def task_info(ttl_s: float = 120.0, runner=None) -> dict | None:
    """{task name: {state, next_utc, last_utc, result}} from Task Scheduler, cached; None if unavailable."""
    if time.monotonic() - _TASK_CACHE["at"] < ttl_s and _TASK_CACHE["data"] is not None:
        return _TASK_CACHE["data"]
    script = ("Get-ScheduledTask -TaskPath '\\JobAgent\\' -ErrorAction SilentlyContinue | ForEach-Object { "
              "$i = $_ | Get-ScheduledTaskInfo; [pscustomobject]@{ name = $_.TaskName; state = [string]$_.State; "
              "next = $(if ($i.NextRunTime) { $i.NextRunTime.ToUniversalTime().ToString('o') } else { '' }); "
              "last = $(if ($i.LastRunTime) { $i.LastRunTime.ToUniversalTime().ToString('o') } else { '' }); "
              "result = $i.LastTaskResult } } | ConvertTo-Json -Compress")
    data: dict | None = None
    try:
        run = runner or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=20, shell=False,
                                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
        r = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script])
        raw = json.loads(r.stdout or "[]") if r.returncode == 0 else None
        if raw is not None:
            raw = raw if isinstance(raw, list) else [raw]
            data = {x["name"]: {"state": x.get("state"), "next_utc": x.get("next") or None,
                                "last_utc": x.get("last") or None, "result": x.get("result")} for x in raw}
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError):
        data = None
    _TASK_CACHE.update(at=time.monotonic(), data=data)
    return data


def _next_hourly(now: datetime, minute: int) -> datetime:
    n = now.astimezone().replace(minute=minute, second=0, microsecond=0)
    return n if n > now else n + timedelta(hours=1)


def outreach_done_today(cfg, now: datetime | None = None) -> bool:
    day = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(LA)).strftime("%Y-%m-%d")
    return (state_dir(cfg) / f"outreach-done-{day}").is_file()


def next_run(cfg, mode: str, now: datetime | None = None, tasks: dict | None = None) -> tuple[datetime | None, str]:
    """When the next scheduled pass that will actually work starts, and a note."""
    now = now or datetime.now(timezone.utc)
    t = (tasks or {}).get(TASKS[mode]) if tasks is not None else None
    if tasks is not None and t is None:
        return None, "scheduled task not installed (scripts\\automation.ps1 -Action install)"
    if t is not None and str(t.get("state")).lower() == "disabled":
        return None, "scheduled task disabled (scripts\\automation.ps1 -Action enable)"
    nxt = _utc(t.get("next_utc")) if t else None
    nxt = nxt or _next_hourly(now, MINUTE[mode])
    note = ""
    if mode == "outreach" and outreach_done_today(cfg, now):
        # hourly trigger, but one pass per California day: the next one that runs is after California midnight
        la = ZoneInfo(LA)
        midnight = (now.astimezone(la) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        nxt = _next_hourly(midnight.astimezone(timezone.utc) - timedelta(seconds=1), MINUTE[mode])
        note = "today's California pass is done; the next one runs after California midnight"
    if (cfg.path("data/automation.paused")).is_file():
        note = "scheduled passes are paused (manual refresh still works)"
    return nxt, note


# ------------------------------------------------------------------ progress
def _one(repo, q: str, args=()) -> int:
    try:
        return int(repo.conn.execute(q, args).fetchone()[0] or 0)
    except Exception:                                   # noqa: BLE001 - a missing table never breaks the panel
        return 0


def counts_between(repo, start: str, end: str | None = None) -> dict:
    """What a discovery pass did between start and end (UTC ISO): boards read, new jobs, selected, prepared."""
    end = end or "9999"
    w = (start, end)
    return {
        "boards_read": _one(repo, "SELECT COUNT(DISTINCT substr(redacted_message, 1, instr(redacted_message, ' ')))"
                                  " FROM events WHERE stage='replenish_fetch' AND ts>=? AND ts<=?", w),
        "new_jobs": _one(repo, "SELECT COUNT(*) FROM jobs WHERE first_seen_at>=? AND first_seen_at<=?", w),
        "selected": _one(repo, "SELECT COUNT(*) FROM events WHERE stage='select' AND ts>=? AND ts<=?", w),
        "prepared": _one(repo, "SELECT COUNT(DISTINCT job_id) FROM events WHERE stage='application' AND "
                               "outcome='RESUME_READY' AND ts>=? AND ts<=?", w),
    }


def outreach_counts(repo, start: str, end: str | None = None) -> dict:
    w = (start, end or "9999")
    return {"records": _one(repo, "SELECT COUNT(*) FROM outreach WHERE created_at>=? AND created_at<=?", w),
            "drafts": _one(repo, "SELECT COUNT(*) FROM outreach WHERE draft_id IS NOT NULL AND updated_at>=? AND "
                                 "updated_at<=? AND review_status='DRAFTED_GMAIL'", w)}


def board_total(cfg) -> int:
    try:
        from job_agent.sources.registry import list_source_cfgs, load_boards
        return len(load_boards(cfg)) + len(list_source_cfgs(cfg))
    except Exception:                                   # noqa: BLE001
        return 0


def current_step(st: dict) -> str:
    """The step the pass is in, from its own log ('start: run-day' without a matching 'end:')."""
    try:
        lines = Path(st.get("log") or "").read_text(encoding="utf-8-sig").splitlines()
    except (OSError, ValueError):
        return ""
    step = ""
    for ln in lines:
        m = re.search(r" (start|end): ([\w-]+)", ln)
        if m:
            step = m.group(2) if m.group(1) == "start" else ""
    return step


def run_day_summary(st: dict) -> dict:
    """The JSON run-day prints at the end (selected, gap, blockers ...), from the pass's output file."""
    try:
        txt = Path(st.get("output") or "").read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return {}
    i = txt.find("\n{")
    i = 0 if txt.startswith("{") else (i + 1 if i >= 0 else -1)
    if i < 0:
        return {}
    try:
        return json.loads(txt[i:])
    except ValueError:
        return {}


# ------------------------------------------------------------------ blockers
def blockers(cfg, repo, mode: str, st: dict, running: bool) -> list[str]:
    out: list[str] = []
    if (cfg.path("data/automation.paused")).is_file():
        out.append("Scheduled refresh is paused (data\\automation.paused). Manual refresh still runs; resume the "
                   "schedule with scripts\\automation.ps1 -Action resume.")
    if not running and st.get("state") == "skipped" and st.get("reason"):
        out.append(f"Last {st.get('trigger') or 'scheduled'} pass skipped: {st['reason']}")
    if not running and st.get("state") == "failed":
        out.append(f"Last pass failed: {st.get('reason') or 'see ' + str(st.get('log') or 'the log')}")
    try:
        from job_agent.resources import ResourceManager, available_mb
        rm = ResourceManager(cfg)
        if mode == "discovery":
            others = [p for p in rm.phases() if p.get("phase") == "application_review"]
            free = available_mb()
            if others and free is not None and free / 1024 < cfg.resources.concurrent_heavy_min_gb:
                out.append(f"A review window is open and only {free / 1024:.1f} GB RAM is free (needs "
                           f"{cfg.resources.concurrent_heavy_min_gb:g} GB to prepare alongside it): preparation waits "
                           "until the review window is closed.")
        free = available_mb()
        if free is not None and free < MIN_FREE_MB:
            out.append(f"Only {free:.0f} MB RAM free: passes are skipped until at least {MIN_FREE_MB} MB is free.")
    except Exception:                                   # noqa: BLE001
        pass
    if mode == "discovery" and not running:
        s = run_day_summary(st)
        for b in (s.get("blockers") or [])[:4]:
            out.append(f"Source/step: {b}")
        gap = s.get("gap") or {}
        if any(gap.values()) and not s.get("budget_blocked"):
            out.append("Gap after the last pass: " + ", ".join(f"{k} {v}" for k, v in gap.items() if v) +
                       " (no further eligible postings published within 24 h were found; never padded with older or "
                       "ineligible jobs)")
    if mode == "outreach":
        from job_agent.dashboard.app import _gmail_alerts
        try:
            for a in _gmail_alerts(cfg):
                if a.get("purpose") == "drafts":
                    out.append(f"Gmail drafts: {a.get('message')}; re-authorize with {a.get('command')}")
        except Exception:                               # noqa: BLE001
            pass
    return out


# ------------------------------------------------------------------ the panel
def panel(cfg, repo, mode: str, now: datetime | None = None, tasks: dict | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    st = read_status(cfg, mode)
    running = is_running(cfg, mode, st, now)
    nxt, note = next_run(cfg, mode, now, tasks)
    d = {"mode": mode, "state": ("running" if st.get("state") == "running" else "starting") if running
         else (st.get("state") or "never run"),
         "trigger": st.get("trigger") or "", "running": running,
         "last_success": show(st.get("last_success_at")), "last_finished": show(st.get("finished_at")),
         "started": show(st.get("started_at") or st.get("requested_at")),
         "next": show(nxt) if nxt else "", "next_note": note, "progress": "", "found": "",
         "blockers": blockers(cfg, repo, mode, st, running)}
    start = st.get("started_at") or st.get("requested_at")
    if mode == "discovery":
        if running and start:
            c = counts_between(repo, start)
            total = board_total(cfg)
            step = current_step(st) or "starting"
            d["progress"] = (f"{step}: {c['boards_read']} of ~{total} sources read; {c['new_jobs']} new postings, "
                             f"{c['selected']} selected, {c['prepared']} prepared so far")
            d["found"] = f"{c['new_jobs']} new postings, {c['prepared']} jobs prepared (so far)"
        elif st.get("last_success_at") or st.get("finished_at"):
            a = st.get("started_at") or ""
            c = counts_between(repo, a, st.get("finished_at")) if a else {}
            s = run_day_summary(st)
            sel = s.get("selected_this_run") or {}
            d["found"] = (f"{c.get('new_jobs', 0)} new postings, {sum(sel.values()) if sel else c.get('selected', 0)} "
                          f"selected, {c.get('prepared', 0)} prepared in the last pass") if a else ""
            if s:
                d["progress"] = (f"last pass: confirmed {s.get('confirmed', '?')} of {s.get('target', '?')} for "
                                 f"{s.get('day', '?')}, {s.get('remaining', '?')} still to submit")
    else:
        if running and start:
            c = outreach_counts(repo, start)
            d["progress"] = (f"{current_step(st) or 'starting'}: {c['records']} new record(s), "
                             f"{c['drafts']} Gmail draft(s) so far")
        elif st.get("started_at"):
            c = outreach_counts(repo, st["started_at"], st.get("finished_at"))
            d["found"] = f"{c['records']} new startup record(s), {c['drafts']} new Gmail draft(s) in the last pass"
    return d


def panels(cfg, repo, now: datetime | None = None, task_runner=None) -> dict:
    tasks = task_info(runner=task_runner)
    return {m: panel(cfg, repo, m, now, tasks) for m in MODES}


# ------------------------------------------------------------------ manual trigger
def _spawn(argv: list[str], cwd: Path) -> int:
    """Start the pass on its own: it outlives the dashboard and any terminal (also Claude Code). A hidden console
    (CREATE_NO_WINDOW), not DETACHED_PROCESS: Windows PowerShell 5.1 started without any console exits at once
    without running the script."""
    flags = 0
    for name in ("CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
        flags |= getattr(subprocess, name, 0)
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
    kw = dict(cwd=str(cwd), shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, close_fds=True)
    try:
        return subprocess.Popen(argv, creationflags=flags | breakaway, **kw).pid   # noqa: S603
    except OSError:                                     # the parent job forbids breakaway: still detached
        return subprocess.Popen(argv, creationflags=flags, **kw).pid              # noqa: S603


def start(cfg, mode: str, spawner=None, now: datetime | None = None) -> tuple[bool, str]:
    """Start one manual pass. Refuses a duplicate and refuses when memory is short; never waits for the pass."""
    if mode not in MODES:
        return False, "unknown refresh"
    now = now or datetime.now(timezone.utc)
    st = read_status(cfg, mode)
    if is_running(cfg, mode, st, now):
        return False, (f"A {mode} pass is already running (started {show(st.get('started_at') or st.get('requested_at'))})"
                       ": not started twice.")
    try:
        from job_agent.resources import available_mb
        free = available_mb()
    except Exception:                                   # noqa: BLE001
        free = None
    if free is not None and free < MIN_FREE_MB:
        return False, f"Only {free:.0f} MB RAM free: refresh not started (needs {MIN_FREE_MB} MB)."
    script = cfg.path("scripts/scheduled_task.ps1")
    ps = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    argv = [str(ps), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass",
            "-File", str(script), "-Mode", mode, "-Trigger", "manual"]
    write_status(cfg, mode, {**st, "state": "starting", "trigger": "manual", "requested_at": _iso(now),
                             "reason": "", "pid": None})
    try:
        pid = (spawner or _spawn)(argv, cfg.root)
    except OSError as exc:
        write_status(cfg, mode, {**st, "state": "failed", "trigger": "manual", "reason": f"could not start: {exc}",
                                 "finished_at": _iso(now)})
        return False, f"Could not start the {mode} pass: {exc}"
    return True, (f"{'Job discovery' if mode == 'discovery' else 'Startup outreach'} refresh started "
                  f"(process {pid}). Progress appears below; this page updates itself.")


if __name__ == "__main__":                              # pragma: no cover - manual check
    from job_agent.config import load_config
    from job_agent.db import Repo
    c = load_config()
    print(json.dumps(panels(c, Repo(c.path(c.paths.db))), indent=1))
    sys.exit(0)

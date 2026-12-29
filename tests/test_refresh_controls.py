"""Dashboard refresh controls: status panel (last/next refresh, progress, new jobs, blockers) and manual
triggers that reuse the scheduled pass with its guards. No process is really started."""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from job_agent import refresh as RF
from job_agent.dashboard.app import create_app
from job_agent.db import Repo

NOW = datetime(2026, 12, 17, 4, 0, tzinfo=timezone.utc)          # 2026-12-16 20:00 PST


@pytest.fixture(autouse=True)
def _plenty_of_memory(monkeypatch):
    import job_agent.resources as R
    monkeypatch.setattr(R, "available_mb", lambda: 6000.0)
    RF._TASK_CACHE.update(at=0.0, data=None)


def _tasks(state="Ready", nxt="2026-12-17T04:05:00Z"):
    return {"JobAgent-Discovery": {"state": state, "next_utc": nxt}, "JobAgent-Outreach": {"state": state,
                                                                                           "next_utc": None}}


def test_never_run_panel_shows_next_scheduled_time(synthetic_cfg):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    p = RF.panel(synthetic_cfg, repo, "discovery", NOW, _tasks())
    assert p["state"] == "never run" and not p["running"]
    assert p["next"].startswith("2026-12-16 20:05 PST") and p["last_success"] == ""


def test_next_outreach_after_california_midnight_when_today_is_done(synthetic_cfg):
    RF.state_dir(synthetic_cfg).mkdir(parents=True, exist_ok=True)
    (RF.state_dir(synthetic_cfg) / "outreach-done-2026-12-16").write_text("x")
    nxt, note = RF.next_run(synthetic_cfg, "outreach", NOW, _tasks())
    la = nxt.astimezone(RF.ZoneInfo(RF.LA))
    assert la.strftime("%Y-%m-%d") == "2026-12-17" and la.minute == 35 and "California midnight" in note


def test_disabled_missing_and_paused_schedules_are_explained(synthetic_cfg):
    assert RF.next_run(synthetic_cfg, "discovery", NOW, _tasks("Disabled"))[0] is None
    assert "not installed" in RF.next_run(synthetic_cfg, "discovery", NOW, {})[1]
    synthetic_cfg.path("data").mkdir(parents=True, exist_ok=True)
    synthetic_cfg.path("data/automation.paused").write_text("")
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    p = RF.panel(synthetic_cfg, repo, "discovery", NOW, _tasks())
    assert "paused" in p["next_note"] and any("paused" in b for b in p["blockers"])


def test_manual_start_uses_the_scheduled_script_and_refuses_duplicates(synthetic_cfg):
    calls = []
    ok, msg = RF.start(synthetic_cfg, "discovery", spawner=lambda argv, cwd: calls.append(argv) or 4242, now=NOW)
    assert ok and "4242" in msg
    argv = calls[0]
    assert argv[argv.index("-File") + 1].endswith("scheduled_task.ps1")
    assert argv[-4:] == ["-Mode", "discovery", "-Trigger", "manual"]
    assert RF.read_status(synthetic_cfg, "discovery")["state"] == "starting"
    ok2, msg2 = RF.start(synthetic_cfg, "discovery", spawner=lambda a, c: calls.append(a) or 1, now=NOW)
    assert not ok2 and "already running" in msg2 and len(calls) == 1          # double click: one pass
    ok3, _ = RF.start(synthetic_cfg, "outreach", spawner=lambda a, c: calls.append(a) or 2, now=NOW)
    assert ok3 and len(calls) == 2                                             # the other workflow is separate


def test_manual_start_refused_when_memory_is_short(synthetic_cfg, monkeypatch):
    import job_agent.resources as R
    monkeypatch.setattr(R, "available_mb", lambda: 600.0)
    ok, msg = RF.start(synthetic_cfg, "discovery", spawner=lambda a, c: pytest.fail("must not start"), now=NOW)
    assert not ok and "RAM" in msg


def test_running_pass_reports_progress_from_the_database(synthetic_cfg, tmp_path):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    log = tmp_path / "discovery.log"
    log.write_text("2026-12-17T11:50:00 start: run-day\n", encoding="utf-8")
    RF.write_status(synthetic_cfg, "discovery", {"state": "running", "pid": os.getpid(), "trigger": "manual",
                                                 "started_at": "2026-12-17T03:50:00Z", "log": str(log)})
    for i, (stage, outcome, msg) in enumerate([("replenish_fetch", "ok", "greenhouse:a w=24h new=2"),
                                               ("replenish_fetch", "ok", "greenhouse:a w=24h new=0"),
                                               ("replenish_fetch", "ok", "ashby:b w=24h new=1"),
                                               ("select", "SELECTED", "x"), ("application", "RESUME_READY", "")]):
        repo.conn.execute("INSERT INTO events(ts, run_id, job_id, stage, outcome, attempt, redacted_message) "
                          "VALUES (?,?,?,?,?,?,?)", ("2026-12-17T03:5%dZ" % (i + 1), "", "j1", stage, outcome, 0, msg))
    repo.conn.commit()
    p = RF.panel(synthetic_cfg, repo, "discovery", NOW, _tasks())
    assert p["running"] and p["state"] == "running"
    assert "run-day: 2 of" in p["progress"] and "1 selected, 1 prepared" in p["progress"]


def test_finished_pass_shows_summary_and_blockers(synthetic_cfg, tmp_path):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    out = tmp_path / "run-day.out.log"
    out.write_text('skipped source x\n{\n "day": "2026-12-16", "target": 30, "confirmed": 23, "remaining": 7,\n'
                   ' "selected_this_run": {"US": 2, "INTL": 1}, "gap": {"US": 0, "INTL": 4},\n'
                   ' "blockers": ["greenhouse:big: response exceeds size cap (stopped; not bypassed)"]\n}\n',
                   encoding="utf-8")
    RF.write_status(synthetic_cfg, "discovery", {"state": "done", "trigger": "scheduled", "output": str(out),
                                                 "started_at": "2026-12-17T03:00:00Z",
                                                 "finished_at": "2026-12-17T03:30:00Z",
                                                 "last_success_at": "2026-12-17T03:30:00Z"})
    p = RF.panel(synthetic_cfg, repo, "discovery", NOW, _tasks())
    assert p["last_success"].startswith("2026-12-16 19:30 PST")
    assert "3 selected" in p["found"] and "confirmed 23 of 30" in p["progress"]
    assert any("size cap" in b for b in p["blockers"]) and any("INTL 4" in b for b in p["blockers"])


def test_dead_running_status_is_not_running(synthetic_cfg):
    RF.write_status(synthetic_cfg, "discovery", {"state": "running", "pid": 999999, "started_at": "x"})
    assert not RF.is_running(synthetic_cfg, "discovery")


# ------------------------------------------------------------------ dashboard
@pytest.fixture
def client(synthetic_cfg, monkeypatch):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    monkeypatch.setattr(RF, "task_info", lambda **kw: _tasks())
    started = []
    monkeypatch.setattr(RF, "start", lambda cfg, mode: (started.append(mode) or True, f"{mode} started"))
    c = TestClient(create_app(synthetic_cfg, repo, "tok", lambda *a: None), base_url="http://127.0.0.1")
    c.get("/login?token=tok")
    return c, started


def test_pages_show_both_refresh_buttons_and_status(client):
    c, _ = client
    for path in ("/", "/applications", "/outreach"):
        t = c.get(path).text
        assert "Refresh Jobs Now" in t and "Refresh Startup Outreach" in t, path
        assert "Last successful refresh" in t and "Next scheduled refresh" in t and "Blocking reason" in t
        assert 'id="refresh-panel"' in t and "/static/autorefresh.js" in t
    part = c.get("/partials/refresh?back=/outreach").text
    assert "<html" not in part and 'name="back" value="/outreach"' in part


def test_refresh_button_posts_with_csrf_and_returns_to_its_page(client):
    c, started = client
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/applications").text).group(1)
    r = c.post("/refresh/discovery", data={"csrf": csrf, "back": "/applications"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/applications?msg=") and started == ["discovery"]
    r = c.post("/refresh/outreach", data={"csrf": csrf, "back": "https://evil.example/"}, follow_redirects=False)
    assert r.headers["location"].startswith("/?msg=") and started[-1] == "outreach"   # never an outside page
    assert c.post("/refresh/discovery", data={"csrf": "bad"}).status_code == 403
    assert c.post("/refresh/other", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    assert started == ["discovery", "outreach"]


def test_autorefresh_script_is_60s_and_never_reloads_over_input(client):
    c, _ = client
    js = c.get("/static/autorefresh.js").text
    assert "POLL_MS = 60000" in js and "busy()" in js and "refresh-panel" in js
    assert "submit()" not in js and ".click()" not in js                    # never submits anything


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell")
def test_real_spawn_runs_a_powershell_script(tmp_path):
    """Regression: DETACHED_PROCESS made powershell.exe exit without running the script."""
    import subprocess
    import time as _t
    marker = tmp_path / "ran.txt"
    ps = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                      "powershell.exe")
    RF._spawn([ps, "-NoProfile", "-NonInteractive", "-Command", f"Set-Content -Path '{marker}' -Value ok"], tmp_path)
    for _ in range(100):
        if marker.is_file():
            break
        _t.sleep(0.2)
    assert marker.is_file()

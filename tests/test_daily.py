"""Unified daily command, shortlist and START.bat (offline: the synthetic root has no network sources)."""
from __future__ import annotations

import json

from typer.testing import CliRunner

from job_agent.cli import app
from job_agent.db import Repo
from job_agent.pipeline import process_batch
from job_agent.shortlist import build_shortlist, shortlist_markdown
from job_agent.util import PROJECT_ROOT
from p2util import JD, NOW, make_job


def _cfgfile(cfg) -> str:
    return str(cfg.path("config/preferences.yaml"))


def test_shortlist_filters_and_orders(synthetic_cfg):
    synthetic_cfg.candidate.available_from = "2027-06"               # confirmed availability (June 2027)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    jobs = [
        make_job(1, prefix="ng", title="Software Engineer, New Grad 2027", kind="P2", hours=3),
        make_job(2, prefix="jr", title="Software Engineer", kind="P2", hours=0.5),
        make_job(3, prefix="mid", title="Software Engineer", kind="P2", hours=1,             # 3+ years required:
                 jd_text="English is our working language. 3+ years of experience with Python."),  # rejected
        make_job(4, prefix="early", title="Software Engineer, New Grad", kind="P2", hours=2,
                 jd_text=JD["P2"] + " Start date: January 2027."),                       # before June 2027
        make_job(6, prefix="sdr", title="Sales Development Representative - 2027 Graduates", kind="P2", hours=1),
        make_job(5, prefix="lead", title="New Grad Software Engineer 2027", kind="P2", posted_at=None,
                 source="newgrad_list:newgrad_2027", source_url="https://go.vansh.nyc/abc", jd_text="New Grad SWE"),
    ]
    process_batch(jobs, synthetic_cfg, repo, None, NOW)
    s = build_shortlist(synthetic_cfg, repo, now=NOW, grad_year=2027)
    names = [x["employer"] for x in s["official"]]
    assert "Example ng 1 Inc" in names and "Example jr 2 Inc" in names
    assert "Example sdr 6 Inc" not in names                                # family only inferred from the JD
    assert "Example mid 3 Inc" not in names and "Example early 4 Inc" not in names
    assert [x["employer"] for x in s["leads"]] == ["Example lead 5 Inc"]
    assert s["official"][0]["freshness_basis"] == "published"
    by = {x["employer"]: x for x in s["official"]}
    assert by["Example ng 1 Inc"]["signal"] == "grad_year" and by["Example jr 2 Inc"]["signal"] == "junior"
    assert names.index("Example ng 1 Inc") < names.index("Example jr 2 Inc")   # 2027 label beats a fresher junior
    md = shortlist_markdown(s)
    assert "Official postings" in md and "go.vansh.nyc" in md


def test_daily_without_resumes_runs_every_step_offline(synthetic_cfg):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    process_batch([make_job(i, prefix="d") for i in range(3)], synthetic_cfg, repo, None, NOW)
    r = CliRunner().invoke(app, ["daily", "--no-resumes", "--config", _cfgfile(synthetic_cfg)])
    assert r.exit_code == 0, r.output
    for step in ("1/6 recover", "2/6 discover", "3/6 mail", "4/6 replenish", "5/6 daily report", "6/6"):
        assert step in r.output
    assert "disabled (not authorized yet)" in r.output and "skipped (--no-resumes)" in r.output
    assert repo.conn.execute("SELECT COUNT(*) FROM events WHERE stage='engine_call'").fetchone()[0] == 0
    assert list(synthetic_cfg.path("reports").glob("*/daily_email.md"))
    assert repo.conn.execute("SELECT status FROM outbox WHERE kind='daily_report'").fetchone()[0] == "DRAFTED"
    assert repo.conn.execute("SELECT COUNT(*) FROM applications WHERE status IN ('SUBMITTED','CONFIRMED')"
                             ).fetchone()[0] == 0                       # nothing is ever submitted


def test_shortlist_cli_writes_report(synthetic_cfg):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    process_batch([make_job(1, prefix="ng", title="Software Engineer, New Grad 2027", kind="P2")], synthetic_cfg,
                  repo, None, NOW)
    r = CliRunner().invoke(app, ["shortlist", "--config", _cfgfile(synthetic_cfg)])
    assert r.exit_code == 0, r.output
    assert list(synthetic_cfg.path("reports").glob("*/shortlist.json"))


def test_start_bat_never_submits_and_uses_project_venv():
    bat = (PROJECT_ROOT / "START.bat").read_bytes()
    assert b"\r\n" in bat and b".venv\\Scripts\\python.exe" in bat and b'cd /d "%~dp0"' in bat
    text = bat.decode("ascii").lower()
    for forbidden in ("submit-assist", "approve", "mail-auth", "schtasks", "--send"):
        assert forbidden not in text
    assert "-m job_agent daily" in text and "-m job_agent scan" in text

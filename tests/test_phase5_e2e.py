"""Phase 5-6: complete local dry-run, end to end, offline.

manual source -> verification -> replenishment (pools) -> real MiKTeX resumes (synthetic template) -> packages ->
browser prefill on synthetic ATS pages -> queue + report -> human approval -> human submit (simulated by the
test) -> confirmation -> re-run is idempotent -> recovery of a stale submission.
"""
from __future__ import annotations

import json
import os
from datetime import timedelta

import pytest

from job_agent.package import PackageError

from ats_server import FixtureServer
from job_agent.answers import Answers
from job_agent.ats.engine import ApplicationEngine, BrowserSession, JobContext
from job_agent.db import Repo
from job_agent.engines.deterministic import DeterministicEngine
from job_agent.facts import seed_registry
from job_agent.orchestrate import DailyOrchestrator
from job_agent.package import approve, check_approval, load_manifest, load_review, package_dir, record_assist
from job_agent.pdf.backends import LocalPdflatex
from job_agent.recovery import backup_db, recover, restore_db
from job_agent.replenish import StaticSource
from job_agent.resume import ResumePipeline
from job_agent.tracker import Tracker
from job_agent.util import PROJECT_ROOT
from job_agent.validate.pdf import fingerprint
from p2util import DAY, NOW, make_job
from test_phase3_ats import ANS

pytestmark = [pytest.mark.browser, pytest.mark.latex]
BIN = os.environ.get("JOB_AGENT_LATEX_BIN_DIR", "")
SYN = (PROJECT_ROOT / "templates" / "synthetic_master.tex").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def server():
    with FixtureServer() as s:
        yield s


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    s = BrowserSession(tmp_path_factory.mktemp("profiles"), channel="chrome", headless=True)
    try:
        s.__enter__()
        s.context("probe").close()
    except Exception as exc:                                              # noqa: BLE001
        pytest.skip(f"Chrome via Playwright not available: {exc}")
    yield s
    s.__exit__(None, None, None)


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    be = LocalPdflatex(BIN)
    if not be.available:
        pytest.skip("pdflatex not available")
    res = be.compile(SYN, tmp_path_factory.mktemp("base"))
    assert res.ok
    return fingerprint(res.pdf_path)


GH_JD = ("We sponsor work visas. English is our working language. 0-2 years of experience with Python and AWS. "
         "Build robot fleet software.")


def _jobs(server):
    jobs = []
    for i in range(4):          # US, Greenhouse-shaped page, all FORM_READY candidates
        jobs.append(make_job(i, title="Software Engineer, New Grad", employer="Example Robotics",
                             requisition_id=f"GH-{i}", source_url=server.url(f"greenhouse/example/jobs/{i}"),
                             jd_text=GH_JD + f" Team {i}.", hours=1 + i,
                             location=("San Francisco, CA", "New York, NY", "Seattle, WA", "Austin, TX")[i]))
    jobs.append(make_job(10, country="DE", title="Junior Cloud Engineer", employer="Example Robotics",
                         requisition_id="LV-1", source_url=server.url("lever/example/abc"), location="Berlin",
                         jd_text=GH_JD, hours=2))
    jobs.append(make_job(11, country="JP", title="Software Engineer, New Grad", employer="Example Robotics",
                         requisition_id="CAP-1", source_url=server.url("captcha/1"), location="Tokyo",
                         jd_text=GH_JD, hours=1))
    jobs.append(make_job(12, country="NL", title="Backend Engineer", employer="Example Robotics",
                         requisition_id="GEN-1", source_url=server.url("generic/1"), location="Amsterdam",
                         jd_text=GH_JD, hours=3))
    return jobs


def _orch(cfg, repo, server, session, baseline, answers):
    reg = seed_registry(SYN)
    pipe = ResumePipeline(cfg, repo, DeterministicEngine(), LocalPdflatex(BIN), reg, baseline)
    factory = (lambda d: ApplicationEngine(session, answers, d)) if session else None
    return DailyOrchestrator(cfg, repo, reg, [StaticSource("manual", _jobs(server), 3)], lambda row: "OPEN",
                             pipe, answers, prefill_engine_factory=factory, extra_hosts=["127.0.0.1"])


def test_complete_local_dry_run(synthetic_cfg, server, session, baseline):
    cfg = synthetic_cfg
    cfg.search.target_daily_applications = 5                  # 3 US / 2 international
    repo = Repo(cfg.path(cfg.paths.db))
    answers = Answers(ANS)

    # ---------------- run 1: discovery -> resumes -> packages -> prefill -> queue
    run = _orch(cfg, repo, server, session, baseline, answers).run(NOW)
    assert run.recovery.integrity == "ok" and run.recovery.backup
    assert run.resumes.get("PDF_VALIDATED", 0) >= 5 and not run.resume_blocked
    assert run.prefill.get("BLOCKED") == 1                    # captcha page: freed and replaced
    assert run.cycles == 2
    apps = {r["job_id"]: r for r in repo.conn.execute("SELECT * FROM applications WHERE day=?", (DAY,))}
    statuses = sorted(r["status"] for r in apps.values())
    assert statuses.count("BLOCKED") == 1 and len(apps) == 6
    # 3 US Greenhouse + Lever (DE) + generic (NL): eligibility/salary are left for the human at submit
    assert statuses.count("FORM_READY") == 5
    pools = {r["pool"] for r in apps.values() if r["status"] != "BLOCKED"}
    assert pools == {"US", "INTL"}
    queue = json.loads(run.queue_path.read_text(encoding="utf-8"))
    assert {q["status"] for q in queue} >= {"FORM_READY", "BLOCKED"}
    lever = next(q for q in queue if q["country"] == "DE")
    assert lever["prefill"] == "FORM_READY"
    assert any(p.startswith("YOU_MUST_AT_SUBMIT") and "Germany" in p for p in lever["pending"])
    assert all(q["resume_engine"] == "deterministic" and q["tailored"] is False for q in queue
               if q["status"] != "BLOCKED")
    md = run.report_path.read_text(encoding="utf-8")
    assert "nothing has been submitted" in md and "**target**: 5" in md
    assert "NOT tailored" in md                                # deterministic resumes are flagged loudly
    assert server.posts == []                                  # nothing was ever submitted

    # ---------------- run 2 (same day): idempotent
    run2 = _orch(cfg, repo, server, session, baseline, answers).run(NOW + timedelta(minutes=5), backup=False)
    assert sum(len(v) for v in run2.plan.selected_now.values()) == 0
    assert repo.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 6
    assert run2.resumes.get("PDF_VALIDATED", 0) == 0          # packages exist: no recompiles

    # ---------------- human approves one package and submits it in the browser
    jid = next(j for j, r in apps.items() if r["status"] == "FORM_READY")
    with pytest.raises(PackageError, match="NOT tailored"):
        approve(cfg, repo, jid, answers)                       # deterministic resume: never approved silently
    approve(cfg, repo, jid, answers, allow_untailored=True)
    assert check_approval(cfg, repo, jid, answers).ok
    man, rv = load_manifest(cfg, jid), load_review(cfg, jid)
    from pathlib import Path
    ctx = JobContext(jid, man["official_url"], man["employer"], man["title"], man["country"],
                     Path(man["pdf_path"]), ["127.0.0.1"])
    out = ApplicationEngine(session, answers, package_dir(cfg, jid)).assist_submit(
        ctx, rv["plan_hash"], timeout_s=15, poll_s=0.2, human=lambda p: p.locator("button[type=submit]").click())
    assert record_assist(repo, jid, out.outcome, out.evidence, out.url) == "CONFIRMED"
    assert len(server.posts) == 1                              # exactly the one the human submitted

    # ---------------- run 3: confirmed counts, nothing re-selected beyond the target
    run3 = _orch(cfg, repo, server, None, baseline, answers).run(NOW + timedelta(minutes=10), backup=False)
    assert run3.plan.confirmed_total == 1 and run3.plan.remaining == 4
    assert repo.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 6

    # ---------------- crash recovery: a submission with no confirmation becomes UNKNOWN, never retried
    other = next(j for j, r in apps.items() if r["status"] == "FORM_READY" and j != jid)
    approve(cfg, repo, other, answers, allow_untailored=True)
    Tracker(repo).move(other, "SUBMITTED")
    repo.conn.execute("UPDATE applications SET submitted_at='2026-12-08T10:00:00Z' WHERE job_id=?", (other,))
    repo.conn.commit()
    rec = recover(repo, cfg.path(cfg.paths.db), cfg.path("data/backups"), DAY, NOW, do_backup=False)
    assert rec.stale_submitted == [other] and Tracker(repo).status(other) == "SUBMISSION_UNKNOWN"


def test_budget_exhaustion_pauses_without_freeing(synthetic_cfg, server, baseline):
    from job_agent.engines.base import EngineError
    cfg = synthetic_cfg
    cfg.search.target_daily_applications = 2
    repo = Repo(cfg.path(cfg.paths.db))

    class Broke(DeterministicEngine):
        name = "codex"

        def generate(self, req):
            raise EngineError("BUDGET_EXHAUSTED", "codex call budget of 0 reached")
    reg = seed_registry(SYN)
    pipe = ResumePipeline(cfg, repo, Broke(), LocalPdflatex(BIN), reg, baseline)
    run = DailyOrchestrator(cfg, repo, reg, [StaticSource("manual", _jobs(server), 3)], lambda r: "OPEN", pipe,
                            Answers(ANS)).run(NOW, backup=False)
    assert run.budget_blocked and run.cycles == 1
    assert {r[0] for r in repo.conn.execute("SELECT status FROM applications")} == {"SELECTED"}


def test_backup_and_restore_roundtrip(synthetic_cfg, tmp_path):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    repo.event("t", "before")
    db = synthetic_cfg.path(synthetic_cfg.paths.db)
    b = backup_db(db, tmp_path / "bk", DAY)
    repo.conn.execute("DELETE FROM events")
    repo.conn.commit()
    repo.close()
    restore_db(b, db)
    repo2 = Repo(db)
    assert repo2.conn.execute("SELECT COUNT(*) FROM events WHERE stage='t'").fetchone()[0] == 1
    assert list((db.parent / "backups").glob("jobs-before-restore-*.sqlite3"))

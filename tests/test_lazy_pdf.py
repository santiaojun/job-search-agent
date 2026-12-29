"""On-demand resume PDFs (execution.lazy_pdf): content cached at preparation, PDF compiled on Review, no engine
rerun, temporary build files gone, expired content cleaned up, pending/submitted work protected."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from job_agent import lazy_pdf
from job_agent.answers import Answers
from job_agent.db import Repo
from job_agent.engines.deterministic import DeterministicEngine
from job_agent.facts import seed_registry
from job_agent.orchestrate import DailyOrchestrator
from job_agent.package import load_manifest
from job_agent.pdf.backends import LocalPdflatex
from job_agent.replenish import StaticSource
from job_agent.resume import ResumePipeline
from job_agent.tracker import Tracker
from job_agent.util import PROJECT_ROOT, sha256_file
from job_agent.validate.pdf import fingerprint
from p2util import NOW, make_job
from test_phase3_ats import ANS

pytestmark = [pytest.mark.latex]
BIN = os.environ.get("JOB_AGENT_LATEX_BIN_DIR", "")
SYN = (PROJECT_ROOT / "templates" / "synthetic_master.tex").read_text(encoding="utf-8")
JD = "We sponsor work visas. English is our working language. 0-2 years of experience with Python and AWS."


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    be = LocalPdflatex(BIN)
    if not be.available:
        pytest.skip("pdflatex not available")
    res = be.compile(SYN, tmp_path_factory.mktemp("base"))
    assert res.ok
    return fingerprint(res.pdf_path)


class Counting(DeterministicEngine):
    calls = 0

    def generate(self, req):
        Counting.calls += 1
        return super().generate(req)


def _setup(cfg, baseline):
    cfg.execution.lazy_pdf = True
    cfg.search.target_daily_applications = 2
    repo = Repo(cfg.path(cfg.paths.db))
    reg = seed_registry(SYN)
    Counting.calls = 0
    pipe = ResumePipeline(cfg, repo, Counting(), LocalPdflatex(BIN), reg, baseline)
    jobs = [make_job(i, title="Software Engineer, New Grad", employer="Example Robotics", requisition_id=f"GH-{i}",
                     source_url=f"https://boards.greenhouse.io/example/jobs/{i}", jd_text=JD + f" Team {i}.",
                     hours=1 + i, location=("San Francisco, CA", "New York, NY")[i]) for i in range(2)]

    def orch():
        return DailyOrchestrator(cfg, repo, reg, [StaticSource("manual", jobs, 3)], lambda row: "OPEN", pipe,
                                 Answers(ANS))

    def factory(c, r, art):
        return ResumePipeline(c, r, lazy_pdf._CachedOnly(art["engine"], art["engine_version"]), LocalPdflatex(BIN),
                              reg, baseline)
    return repo, orch, factory


def _ready(repo):
    return [r[0] for r in repo.conn.execute("SELECT job_id FROM applications WHERE status='RESUME_READY'")]


def test_preparation_caches_content_and_package_without_compiling(synthetic_cfg, baseline):
    cfg = synthetic_cfg
    repo, orch, _ = _setup(cfg, baseline)
    orch().run(NOW, backup=False)
    ready = _ready(repo)
    assert ready and Counting.calls == len(ready)
    for jid in ready:
        man = load_manifest(cfg, jid)
        assert man["pdf_pending"] is True and man["pdf_path"] is None
        st = {r[0] for r in repo.conn.execute("SELECT validation_status FROM artifacts WHERE job_id=?", (jid,))}
        assert st == {"CONTENT_READY"}
    assert not list(cfg.path(cfg.paths.runs).rglob("*.pdf"))        # no PDF compiled for any prepared job
    assert not list(cfg.path(cfg.paths.runs).rglob("*.tex"))
    # a second run neither calls the engine again nor rebuilds anything
    orch().run(NOW, backup=False)
    assert Counting.calls == len(ready)


def test_review_compiles_the_cached_content_once_without_an_engine_call(synthetic_cfg, baseline):
    cfg = synthetic_cfg
    repo, orch, factory = _setup(cfg, baseline)
    orch().run(NOW, backup=False)
    jid = _ready(repo)[0]
    calls = Counting.calls
    assert lazy_pdf.ensure_pdf(cfg, repo, jid, Answers(ANS), pipeline_factory=factory) is None
    assert Counting.calls == calls                                  # no engine call at Review
    man = load_manifest(cfg, jid)
    assert man["pdf_pending"] is False and Path(man["pdf_path"]).is_file()
    row = repo.conn.execute("SELECT * FROM artifacts WHERE job_id=?", (jid,)).fetchall()
    assert len(row) == 1 and row[0]["validation_status"] == "PDF_VALIDATED"     # same row, same version folder
    assert sha256_file(Path(man["pdf_path"])) == man["pdf_hash"] == row[0]["pdf_hash"]
    d = Path(man["pdf_path"]).parent
    assert not [p for p in d.iterdir() if p.suffix in (".aux", ".log", ".out", ".fls")]   # temp build files gone
    assert Tracker(repo).status(jid) == "RESUME_READY"
    # idempotent: a second Review does not compile again
    assert lazy_pdf.ensure_pdf(cfg, repo, jid, Answers(ANS), pipeline_factory=factory) is None
    assert len(list(cfg.path(cfg.paths.runs).rglob("resume.pdf"))) == 1
    # and the next run keeps the package (no regeneration)
    orch().run(NOW, backup=False)
    assert Counting.calls == calls and load_manifest(cfg, jid)["pdf_hash"] == man["pdf_hash"]


def test_cached_content_is_reused_if_the_package_is_lost(synthetic_cfg, baseline):
    cfg = synthetic_cfg
    repo, orch, _ = _setup(cfg, baseline)
    orch().run(NOW, backup=False)
    jid = _ready(repo)[0]
    calls = Counting.calls
    (cfg.path(cfg.paths.runs) / "packages" / jid / "manifest.json").unlink()
    orch().run(NOW, backup=False)
    assert Counting.calls == calls and load_manifest(cfg, jid)["pdf_pending"] is True


def test_cached_engine_stand_in_never_generates():
    from job_agent.engines.base import EngineError
    with pytest.raises(EngineError):
        lazy_pdf._CachedOnly("codex", "1").generate(None)


def test_expired_content_is_cleaned_but_pending_and_submitted_are_kept(synthetic_cfg, baseline):
    from job_agent.storage import cleanup_plan
    cfg = synthetic_cfg
    repo, orch, _ = _setup(cfg, baseline)
    orch().run(NOW, backup=False)
    a, b = _ready(repo)[:2]
    old = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo.conn.execute("UPDATE applications SET status='WITHDRAWN', updated_at=? WHERE job_id=?", (old, a))
    repo.conn.commit()
    plan = cleanup_plan(cfg, repo)
    gone = [i.path for i in plan.delete if i.kind == "resume-content"]
    assert gone and all(f"{a}" in p for p in gone)
    assert not any(b in i.path for i in plan.delete)                 # still pending: untouched
    repo.conn.execute("UPDATE applications SET status='SUBMISSION_UNKNOWN' WHERE job_id=?", (a,))
    repo.conn.commit()
    assert not [i for i in cleanup_plan(cfg, repo).delete if i.kind == "resume-content"]

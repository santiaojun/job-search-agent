"""Phase 3: packages, hash-bound approval gates and confirmation tracking (synthetic pages, local browser)."""
from __future__ import annotations

import json

import pytest

from ats_server import FixtureServer
from job_agent.answers import Answers
from job_agent.ats.engine import ApplicationEngine, BrowserSession, JobContext
from job_agent.db import Repo
from job_agent.package import (PackageError, approve, begin_assist, build_package, check_approval, load_manifest,
                               package_dir, package_rev, record_assist, record_manual, record_prefill, resolved_pdf)
from job_agent.recovery import recover
from job_agent.pipeline import process_batch
from job_agent.resume import job_id_for
from job_agent.tracker import TransitionError, Tracker
from job_agent.util import sha256_file
from p2util import DAY, NOW, make_job
from test_phase3_ats import ANS

pytestmark = pytest.mark.browser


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
    except Exception as exc:                                      # noqa: BLE001
        pytest.skip(f"Chrome via Playwright not available: {exc}")
    yield s
    s.__exit__(None, None, None)


def _setup(cfg, server, path="greenhouse/example/jobs/1"):
    repo = Repo(cfg.path(cfg.paths.db))
    job = make_job(1, title="Software Engineer, New Grad", employer="Example Robotics",
                   source_url=server.url(path), requisition_id="GH-1")
    process_batch([job], cfg, repo, None, NOW)
    jid = job_id_for(job)
    Tracker(repo).select(jid, DAY, "US", "P0")
    pdf = cfg.path("runs/fake/resume.pdf")
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"%PDF-1.4\n% synthetic\n%%EOF\n")
    repo.add_artifact(job_id=jid, version=1, cache_key="k", validation_status="PDF_VALIDATED", engine="codex", pdf_path=str(pdf),
                      pdf_hash=sha256_file(pdf), page_count=1)
    return repo, jid, pdf


def _ctx(man, adapter="greenhouse"):
    from pathlib import Path
    return JobContext(man["job_id"], man["official_url"], man["employer"], man["title"], man["country"],
                      Path(man["pdf_path"]), ["127.0.0.1"], adapter, resume_sha256=man["pdf_hash"],
                      package_rev=package_rev(man))


def _prefill(cfg, repo, jid, session, answers, adapter="greenhouse"):
    man = load_manifest(cfg, jid)
    eng = ApplicationEngine(session, answers, package_dir(cfg, jid))
    res = eng.prefill(_ctx(man, adapter))
    return eng, man, res, record_prefill(repo, jid, res.status, res.reasons)


def test_package_requires_validated_pdf(synthetic_cfg, server):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    job = make_job(2, source_url=server.url("greenhouse"))
    process_batch([job], synthetic_cfg, repo, None, NOW)
    with pytest.raises(PackageError):
        build_package(synthetic_cfg, repo, job_id_for(job), Answers(ANS))


def test_full_gate_flow_confirmed(synthetic_cfg, server, session):
    repo, jid, pdf = _setup(synthetic_cfg, server)
    ans = Answers(ANS)
    man = build_package(synthetic_cfg, repo, jid, ans, allowed_hosts=["127.0.0.1"])
    assert man["official_url"].startswith("http://127.0.0.1") and Tracker(repo).status(jid) == "RESUME_READY"
    assert "click Submit/Apply/Next on the user's behalf" in man["forbidden_actions"]
    with pytest.raises(PackageError):
        approve(synthetic_cfg, repo, jid, ans)                    # no prefill yet
    eng, man, res, st = _prefill(synthetic_cfg, repo, jid, session, ans)
    assert res.status == "FORM_READY" and st == "FORM_READY"
    h = approve(synthetic_cfg, repo, jid, ans)
    assert Tracker(repo).status(jid) == "APPROVED" and len(h) == 64
    assert check_approval(synthetic_cfg, repo, jid, ans).ok
    out = eng.assist_submit(_ctx(man), res.plan_hash, timeout_s=15, poll_s=0.2,
                            human=lambda p: p.locator("button[type=submit]").click())
    assert record_assist(repo, jid, out.outcome, out.evidence, out.url, out.screenshot) == "CONFIRMED"
    row = repo.conn.execute("SELECT * FROM applications WHERE job_id=?", (jid,)).fetchone()
    assert row["confirmation_ref"].startswith("confirmation-page:") and row["submitted_at"]
    assert Tracker(repo).counts(DAY)["US"] == {"CONFIRMED": 1}


def test_approval_invalidated_by_changed_pdf_or_answers(synthetic_cfg, server, session):
    repo, jid, pdf = _setup(synthetic_cfg, server)
    ans = Answers(ANS)
    build_package(synthetic_cfg, repo, jid, ans, allowed_hosts=["127.0.0.1"])
    _prefill(synthetic_cfg, repo, jid, session, ans)
    approve(synthetic_cfg, repo, jid, ans)
    changed = Answers({**ANS, "known": {**ANS["known"], "how_heard": {"value": "Friend", "status": "user_confirmed"}}})
    chk = check_approval(synthetic_cfg, repo, jid, changed)
    assert not chk.ok and "invalidated" in chk.reason and Tracker(repo).status(jid) == "FORM_READY"
    assert repo.conn.execute("SELECT approved_hash FROM applications").fetchone()[0] is None
    approve(synthetic_cfg, repo, jid, ans)
    pdf.write_bytes(b"%PDF-1.4\n% tampered\n%%EOF\n")
    assert not check_approval(synthetic_cfg, repo, jid, ans).ok


def test_needs_human_blocks_approval(synthetic_cfg, server, session):
    repo, jid, _ = _setup(synthetic_cfg, server, "ashby/example/uuid")
    repo.conn.execute("UPDATE jobs SET title='AI Application Engineer (New Grad)', country='JP' WHERE id=?", (jid,))
    repo.conn.commit()
    ans = Answers(ANS)
    build_package(synthetic_cfg, repo, jid, ans, allowed_hosts=["127.0.0.1"])
    _, _, res, st = _prefill(synthetic_cfg, repo, jid, session, ans, adapter="ashby")     # free text unanswered
    assert res.status == "NEEDS_HUMAN" and st == "RESUME_READY"
    with pytest.raises(PackageError):
        approve(synthetic_cfg, repo, jid, ans)


def test_unknown_submission_reserved_and_never_retried(synthetic_cfg, server, session):
    repo, jid, _ = _setup(synthetic_cfg, server, "greenhouse/x?mode=unknown")
    ans = Answers(ANS)
    build_package(synthetic_cfg, repo, jid, ans, allowed_hosts=["127.0.0.1"])
    eng, man, res, _ = _prefill(synthetic_cfg, repo, jid, session, ans)
    approve(synthetic_cfg, repo, jid, ans)
    out = eng.assist_submit(_ctx(man), res.plan_hash, timeout_s=10, poll_s=0.2, confirm_grace_s=1.0,
                            human=lambda p: p.locator("button[type=submit]").click())
    assert record_assist(repo, jid, out.outcome, out.evidence) == "SUBMISSION_UNKNOWN"
    assert not check_approval(synthetic_cfg, repo, jid, ans).ok             # no second assist possible
    with pytest.raises(TransitionError):
        Tracker(repo).move(jid, "SUBMITTED")
    with pytest.raises(TransitionError):
        record_manual(repo, jid, "confirmed")                                # needs a reference
    assert record_manual(repo, jid, "confirmed", ref="email:synthetic-123") == "CONFIRMED"
    ref = repo.conn.execute("SELECT confirmation_ref FROM applications WHERE job_id=?", (jid,)).fetchone()[0]
    assert ref == "user-attested:email:synthetic-123"               # distinguishable from a browser observation


def test_approval_bound_to_live_job_and_package_revision(synthetic_cfg, server, session):
    """CR-07: a JD/URL change in the store, or a review from another package revision, voids the approval."""
    repo, jid, pdf = _setup(synthetic_cfg, server)
    ans = Answers(ANS)
    build_package(synthetic_cfg, repo, jid, ans, allowed_hosts=["127.0.0.1"])
    _prefill(synthetic_cfg, repo, jid, session, ans)
    approve(synthetic_cfg, repo, jid, ans)
    repo.conn.execute("UPDATE jobs SET jd_text=jd_text || ' Updated: 7+ years required.' WHERE id=?", (jid,))
    repo.conn.commit()
    chk = check_approval(synthetic_cfg, repo, jid, ans)
    assert not chk.ok and "job description changed" in chk.reason and Tracker(repo).status(jid) == "FORM_READY"
    with pytest.raises(PackageError, match="job description changed"):
        approve(synthetic_cfg, repo, jid, ans)
    # rebuilding the package (new revision) does not make the old review approvable
    build_package(synthetic_cfg, repo, jid, ans, allowed_hosts=["127.0.0.1", "example.org"])
    with pytest.raises(PackageError, match="different package revision"):
        approve(synthetic_cfg, repo, jid, ans)


def test_pdf_reverified_at_point_of_use(synthetic_cfg, server, session):
    """CR-03: the exact validated bytes are re-checked before upload, both by the CLI path and the engine."""
    repo, jid, pdf = _setup(synthetic_cfg, server)
    ans = Answers(ANS)
    man = build_package(synthetic_cfg, repo, jid, ans, allowed_hosts=["127.0.0.1"])
    assert resolved_pdf(repo, man) == pdf
    pdf.write_bytes(b"%PDF-1.4\n% swapped after packaging\n%%EOF\n")
    with pytest.raises(PackageError):
        resolved_pdf(repo, man)
    res = ApplicationEngine(session, ans, package_dir(synthetic_cfg, jid)).prefill(_ctx(man))
    assert res.status == "BLOCKED" and res.reasons[0].startswith("PDF_CHANGED") and not res.fields
    assert server.posts == [] or all("applications" not in p for p in server.posts[-1:])


def test_interrupted_assist_becomes_submission_unknown(synthetic_cfg, server, session):
    """CR-01: a crash after the browser was handed over must not leave a reusable approval."""
    import os
    repo, jid, _ = _setup(synthetic_cfg, server)
    ans = Answers(ANS)
    build_package(synthetic_cfg, repo, jid, ans, allowed_hosts=["127.0.0.1"])
    _prefill(synthetic_cfg, repo, jid, session, ans)
    approve(synthetic_cfg, repo, jid, ans)
    att = begin_assist(synthetic_cfg, jid)                        # ... and the process dies here
    old = NOW.timestamp() - 3 * 3600
    os.utime(att, (old, old))
    db = synthetic_cfg.path(synthetic_cfg.paths.db)
    rep = recover(repo, db, db.parent / "backups", DAY, NOW, do_backup=False,
                  packages_root=synthetic_cfg.path(synthetic_cfg.paths.runs) / "packages",
                  alive=lambda pid: False)                  # the watcher process is gone
    assert jid in rep.stale_submitted and Tracker(repo).status(jid) == "SUBMISSION_UNKNOWN"
    assert not att.exists() and not check_approval(synthetic_cfg, repo, jid, ans).ok


def test_blocked_prefill_frees_slot(synthetic_cfg, server, session):
    repo, jid, _ = _setup(synthetic_cfg, server, "captcha")
    ans = Answers(ANS)
    build_package(synthetic_cfg, repo, jid, ans, allowed_hosts=["127.0.0.1"])
    _, _, res, st = _prefill(synthetic_cfg, repo, jid, session, ans, adapter="generic")
    assert res.status == "BLOCKED" and st == "BLOCKED"
    review = json.loads((package_dir(synthetic_cfg, jid) / "review.json").read_text(encoding="utf-8"))
    assert review["status"] == "BLOCKED" and review["screenshots"]

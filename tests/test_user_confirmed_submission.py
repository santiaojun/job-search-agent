"""User-confirmed manual submissions: recorded once, distinguishable from Gmail / employer evidence, never lost
when the review window reports afterwards."""
from __future__ import annotations

import pytest

from job_agent.db import Repo
from job_agent.package import record_assist, record_manual
from job_agent.pipeline import process_batch
from job_agent.resume import job_id_for
from job_agent.tracker import TransitionError, Tracker
from p2util import DAY, NOW, make_job


def _job(cfg, n=1):
    repo = Repo(cfg.path(cfg.paths.db))
    job = make_job(n, title="Software Engineer, New Grad", employer=f"Example {n}", requisition_id=f"R-{n}")
    process_batch([job], cfg, repo, None, NOW)
    jid = job_id_for(job)
    Tracker(repo).select(jid, DAY, "US", "P0")
    Tracker(repo).move(jid, "RESUME_READY")
    return repo, jid


def _app(repo, jid):
    return repo.conn.execute("SELECT * FROM applications WHERE job_id=?", (jid,)).fetchone()


def test_manual_submission_from_review_queue_is_recorded_as_user_confirmed(synthetic_cfg):
    repo, jid = _job(synthetic_cfg)
    assert record_manual(repo, jid, "confirmed", ref="manual submission stated by the user") == "CONFIRMED"
    a = _app(repo, jid)
    assert a["confirmation_ref"].startswith("user-attested:") and a["submitted_at"] and a["confirmed_at"]
    states = [r[0] for r in repo.conn.execute(
        "SELECT outcome FROM events WHERE job_id=? AND stage='application' ORDER BY id", (jid,))]
    assert states[-2:] == ["SUBMITTED", "CONFIRMED"]                       # history kept, one application


def test_user_reported_unknown_can_be_overridden_to_confirmed(synthetic_cfg):
    repo, jid = _job(synthetic_cfg, 2)
    record_manual(repo, jid, "SUBMISSION_UNKNOWN")
    first_submit = _app(repo, jid)["submitted_at"]
    assert record_manual(repo, jid, "confirmed", ref="user confirmed") == "CONFIRMED"
    a = _app(repo, jid)
    assert a["submitted_at"] == first_submit                              # original submission time preserved
    assert repo.conn.execute("SELECT COUNT(*) FROM events WHERE job_id=? AND outcome='SUBMISSION_UNKNOWN'",
                             (jid,)).fetchone()[0] >= 1                     # earlier unknown still in history
    with pytest.raises(TransitionError):
        Tracker(repo).move(jid, "SUBMITTED")                                # never submitted twice


def test_review_window_reporting_after_user_confirmation_keeps_the_record(synthetic_cfg):
    repo, jid = _job(synthetic_cfg, 3)
    record_manual(repo, jid, "confirmed", ref="user confirmed")
    assert record_assist(repo, jid, "SUBMISSION_UNKNOWN", "no confirmation recognized") == "CONFIRMED"
    assert record_assist(repo, jid, "CONFIRMED", "Thank you for applying", "https://x.example/ok") == "CONFIRMED"
    assert _app(repo, jid)["confirmation_ref"].startswith("user-attested:")
    extra = [r[0] for r in repo.conn.execute("SELECT outcome FROM events WHERE job_id=? AND stage='submit_assist'",
                                             (jid,))]
    assert extra == ["SUBMISSION_UNKNOWN_AFTER_CONFIRMED", "CONFIRMED_AFTER_CONFIRMED"]


def test_evidence_kinds_are_distinct(synthetic_cfg):
    from job_agent.dashboard.app_status import evidence
    kinds = {evidence(synthetic_cfg, "0" * 16, r)["kind"] for r in
             ("user-attested:x", "email:abc", "confirmation-page:123")}
    assert len(kinds) == 3 and any("Confirmed by you" in k for k in kinds) and any("Gmail" in k for k in kinds)

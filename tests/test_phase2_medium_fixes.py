"""CODEX_REVIEW_2 mediums fixed before the pilot-2 resumes: R2-11 (a number keeps its metric) and R2-12 (capacity
re-counted in the reserving transaction; email confirmations credited to the submission day atomically)."""
from __future__ import annotations

import pytest

from job_agent.db import Repo
from job_agent.tracker import Tracker
from job_agent.validate.content import metric_mismatches
from test_mail import _app, env  # noqa: F401  (fixture)

SRC = "Reduced latency by 20% and memory usage by 5% across 3 services."


@pytest.mark.parametrize("bullet,bad", [
    ("Reduced memory usage by 20%", ["20"]),                     # 20% belonged to latency
    ("Cut latency by 5%", ["5"]),                                # 5% belonged to memory usage
    ("Cut p95 latency by 20%", []),                              # same metric, reworded
    ("Reduced latency by 20% and memory usage by 5%", []),
    ("Lowered memory usage 5% across 3 services", []),
    ("Shipped 3 services", []),                                  # count stated with its noun in the source
])
def test_numbers_stay_with_their_metric(bullet, bad):
    assert metric_mismatches(bullet, SRC, {"20", "5", "3"}) == bad


def test_validator_reports_metric_mismatch(tmp_path):
    from job_agent.facts import FactRegistry
    from job_agent.models import Fact, ResumeContent
    from job_agent.validate.content import validate_content
    reg = FactRegistry([Fact(id="p", kind="project", status="approved_master", source="t", text="Proj",
                             items=["Python"]),
                        Fact(id="p.b1", kind="bullet", status="approved_master", source="t", parent="p", text=SRC)])
    content = ResumeContent.model_validate({"skills": [{"category": "Languages", "items": ["Python"]}],
                                            "experience": [], "projects": [
        {"project_id": "p", "stack": ["Python"],
         "bullets": [{"text": "Reduced memory usage by 20% in a backend system", "fact_ids": ["p.b1"]}]}]})
    rep = validate_content(content, reg, [])
    assert any(i.code == "METRIC_MISMATCH" for i in rep.issues)


def test_two_planners_never_exceed_the_daily_target(env):  # noqa: F811
    cfg, repo = env
    jids = [_app(cfg, repo, i, f"Example {i}", "Software Engineer, New Grad", status="RESUME_READY")
            for i in range(1, 3)]
    other = Repo(cfg.path(cfg.paths.db))                          # a second process on the same database
    from p2util import DAY, NOW, make_job
    from job_agent.pipeline import process_batch
    extra = process_batch([make_job(9, prefix="x9", employer="Late Co", title="Software Engineer")], cfg, repo,
                          None, NOW).new[0]
    extra2 = process_batch([make_job(10, prefix="x10", employer="Later Co", title="Software Engineer")], cfg, repo,
                           None, NOW).new[0]
    occupied = Tracker(repo).occupied(DAY)
    cap = occupied + 1                                             # exactly one free slot left
    a = Tracker(repo).select(extra, DAY, "US", "P2", cap=cap)
    b = Tracker(other).select(extra2, DAY, "US", "P2", cap=cap)
    assert (a, b) == (True, False) and Tracker(repo).occupied(DAY) == cap
    assert len(jids) == 2


def test_email_confirmation_and_its_day_are_one_write(env):  # noqa: F811
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")    # submitted at NOW
    Tracker(repo).move(jid, "CONFIRMED", confirmation_ref="email:1", count_on_submission_day=True)
    a = repo.conn.execute("SELECT submitted_at, confirmed_at FROM applications WHERE job_id=?", (jid,)).fetchone()
    assert a["confirmed_at"] == a["submitted_at"]

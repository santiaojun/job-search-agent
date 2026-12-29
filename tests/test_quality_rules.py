"""Quality rules of 2026-12-17: non-technical exclusion, senior level titles, duplicate guard, labelled freshness
fallback, per-country international targets and the discovery funnel (synthetic data only)."""
from __future__ import annotations

import pytest

from job_agent.classify import SENIOR_LEVEL_RX, classify, non_technical
from job_agent.db import Repo
from job_agent.models import JobInput
from job_agent.replenish import ReplenishmentController, StaticSource
from p2util import DAY, NOW, batch, make_job


@pytest.fixture
def repo(synthetic_cfg):
    return Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


def _run(cfg, repo, jobs, page_size=50):
    ctl = ReplenishmentController(cfg, repo, None, [StaticSource("syn", jobs, page_size)], sleep=lambda s: None)
    return ctl.run(NOW)


def _apps(repo):
    return [dict(r) for r in repo.conn.execute(
        "SELECT a.*, j.country, j.title FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.day=?", (DAY,))]


def _classify(cfg, jd, title, country="US"):
    job = JobInput(source="t", source_id="1", employer="Example", title=title, country=country, location="X",
                   jd_text=jd)
    return classify(job, cfg, cfg.candidate.work_authorized_countries)


# ------------------------------------------------------------------ role scope
@pytest.mark.parametrize("title", ["Sales Development Representative | New Grad", "Account Executive, Early Career",
                                   "BDR - Graduate Programme", "Recruiting Coordinator", "Growth Marketing Associate"])
def test_non_technical_titles_are_excluded(title):
    assert non_technical(title)


@pytest.mark.parametrize("title", ["Solutions Engineer", "Sales Engineer, New Grad", "Forward Deployed Engineer",
                                   "Software Engineer, Partnerships Platform", "Applied AI Engineer",
                                   "Customer Engineer (Cloud Infrastructure)", "Graduate Programme 2027"])
def test_technical_titles_are_kept(title):
    assert not non_technical(title)


def test_sdr_new_grad_is_rejected_even_when_jd_mentions_engineering(synthetic_cfg):
    c = _classify(synthetic_cfg, "Work with our software engineers. 0-2 years of experience. We sponsor work visas.",
                  "Sales Development Representative | New Grad")
    assert c.status == "REJECTED" and "non_technical_role" in c.hard_blockers


@pytest.mark.parametrize("title,hit", [("Software Engineer III", True), ("Software Engineer lll", True),
                                       ("SWE 3", True), ("Software Engineer, Level 4", True), ("Engineer L5", True),
                                       ("Software Engineer II", False), ("Software Engineer I", False),
                                       ("Backend Engineer", False)])
def test_senior_level_titles(title, hit):
    assert bool(SENIOR_LEVEL_RX.search(title)) is hit


def test_senior_level_title_demotes_junior_jd_to_stretch(synthetic_cfg):
    c = _classify(synthetic_cfg, "We sponsor work visas. English is our working language. 0-2 years of experience.",
                  "Software Engineer lll")
    assert c.experience == "stretch" and "senior_level_title" in " ".join(c.review_reasons)


# ------------------------------------------------------------------ duplicates
def test_identical_posting_under_two_requisitions_is_selected_once(synthetic_cfg, repo):
    a = make_job(1, prefix="dup", employer="Example Dup Inc", location="Remote - US", requisition_id="REQ-A")
    b = make_job(2, prefix="dup", employer="Example Dup Inc", location="Remote - US", requisition_id="REQ-B",
                 jd_text=a.jd_text + " Apply now.")
    other_city = make_job(3, prefix="dup", employer="Example Dup Inc", location="Denver, CO",
                          requisition_id="REQ-C", jd_text=a.jd_text)
    _run(synthetic_cfg, repo, [a, b, other_city])
    picked = [r for r in _apps(repo) if r["status"] == "SELECTED"]
    assert len(picked) == 2                                  # one of the identical pair + the distinct city
    assert sum(1 for r in repo.conn.execute("SELECT id FROM jobs")) == 3     # nothing merged or deleted


# ------------------------------------------------------------------ freshness fallback
def test_fallback_windows_off_selects_nothing_older_than_24h(synthetic_cfg, repo):
    synthetic_cfg.search.fallback_windows = []
    plan = _run(synthetic_cfg, repo, batch(5, "US", hours=48))
    assert not plan.fallback and not [r for r in _apps(repo) if r["status"] == "SELECTED"]


def test_fallback_72h_selection_is_labelled_and_persisted(synthetic_cfg, repo):
    from job_agent.freshness import verdict_for
    synthetic_cfg.search.fallback_windows = [72, 168]
    plan = _run(synthetic_cfg, repo, batch(3, "US", hours=48))
    rows = [r for r in _apps(repo) if r["status"] == "SELECTED"]
    assert len(rows) == 3 and len(plan.fallback) == 3
    assert {r["fresh_window"] for r in rows} == {72}
    jrow = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (rows[0]["job_id"],)).fetchone()
    v = verdict_for(repo, jrow, NOW)
    assert v.eligible and v.status == "FALLBACK_72H"


def test_fresh_jobs_fill_before_fallback(synthetic_cfg, repo):
    synthetic_cfg.search.fallback_windows = [72, 168]
    synthetic_cfg.search.target_daily_applications = 5
    plan = _run(synthetic_cfg, repo, batch(5, "US", hours=2, prefix="fresh") + batch(5, "US", hours=48, prefix="old")
                + batch(5, "DE", hours=2, prefix="defresh"))
    sel = [r for r in _apps(repo) if r["status"] == "SELECTED"]
    assert sel and all(r["fresh_window"] is None for r in sel) and not plan.fallback


# ------------------------------------------------------------------ per-country international targets
def test_country_targets_first_then_reallocated(synthetic_cfg, repo):
    synthetic_cfg.search.international_country_quotas = {"NL": 2, "DE": 2, "JP": 2}
    jobs = batch(18, "US") + batch(12, "DE") + batch(12, "NL")         # no JP jobs at all
    plan = _run(synthetic_cfg, repo, jobs)
    dist = plan.intl_distribution
    assert sum(dist.values()) == 12 and dist.get("NL", 0) >= 2 and dist.get("DE", 0) >= 2   # JP's share reallocated


# ------------------------------------------------------------------ discovery funnel
def test_funnel_counts_by_country(synthetic_cfg, repo):
    from job_agent.discovery_audit import funnel
    _run(synthetic_cfg, repo, batch(3, "US") + batch(2, "DE") + [make_job(9, "NL", kind="REJ", prefix="nlrej")])
    f = funnel(synthetic_cfg, repo, NOW)
    by = {c["country"]: c for c in f["countries"]}
    assert by["US"]["discovered"] == 3 and by["DE"]["discovered"] == 2 and by["NL"]["discovered"] == 1
    assert by["US"]["selected_or_prepared"] == 3


def test_leads_listed_days_ago_reach_the_verifier_only_in_fallback_windows():
    from datetime import timedelta
    from job_agent.freshness import input_candidate
    lead = JobInput(source="evj:x", source_id="1", employer="E", title="Software Engineer", country="UK",
                    location="London", jd_text="x", aggregator_listed_at=(NOW - timedelta(hours=50)).isoformat())
    assert not input_candidate(lead, 24, NOW)
    assert input_candidate(lead, 72, NOW) and input_candidate(lead, 168, NOW)
    old = lead.model_copy(update={"aggregator_listed_at": (NOW - timedelta(days=9)).isoformat()})
    assert not input_candidate(old, 168, NOW)


def test_management_trainee_programmes_are_not_technical():
    from job_agent.classify import non_technical
    for t in ("Junior Managers Program (Trainee) - Start your Leadership Journey in Sales Industrial Technology",
              "Junior Managers Program (Trainee) - Start your Leadership Journey in R&D",
              "Management Trainee Programme 2027", "Technology Leadership Development Program"):
        assert non_technical(t), t
    for t in ("Software Engineer, Graduate Programme 2027", "Engineering Manager", "Technology Graduate Program"):
        assert not non_technical(t), t

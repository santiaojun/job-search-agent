"""Tiering rules: 3+ REQUIRED years and Senior/Sr./Staff/Lead/Principal titles are hard rejects; preferred years,
"senior" outside the title, and unstated sponsorship are not. Synthetic data only."""
from __future__ import annotations

import pytest

from job_agent.classify import LEADERSHIP_TITLE_RX, SENIOR_TITLE_RX, classify
from job_agent.models import JobInput

SPONSOR = "We sponsor work visas.\n"


def _c(cfg, jd, title="Software Engineer", employer="Example", country="US"):
    job = JobInput(source="t", source_id="1", employer=employer, title=title, country=country, location="X",
                   jd_text=jd)
    return classify(job, cfg, cfg.candidate.work_authorized_countries)


def _exp_blocked(c) -> bool:
    return any(b.startswith("experience:") for b in c.hard_blockers)


# ------------------------------------------------------------------ 1. experience: 3+ REQUIRED years
@pytest.mark.parametrize("jd,n", [
    ("3+ years of experience required.", 3),
    ("Minimum of 3 years of professional software experience.", 3),
    ("At least 4 years of experience building backend services.", 4),
    ("You have 3-5 years of experience with Python.", 3),
    ("Requirements:\n- 3 years of experience with Go", 3),
    ("Experience: 5+ years", 5),
])
def test_three_or_more_required_years_rejected(synthetic_cfg, jd, n):
    c = _c(synthetic_cfg, SPONSOR + jd)
    assert c.verdict == "reject" and c.tier is None and c.status == "REJECTED"
    assert f"experience: min {n} years" in c.hard_blockers


@pytest.mark.parametrize("jd", ["0-2 years of experience with Python.", "2+ years of experience required.",
                                "1 year of experience with React.", "2-4 years of experience with Java."])
def test_up_to_two_required_years_not_rejected(synthetic_cfg, jd):
    c = _c(synthetic_cfg, SPONSOR + jd)
    assert not _exp_blocked(c) and c.experience == "junior" and c.verdict == "apply"


@pytest.mark.parametrize("jd", [
    "3+ years of experience preferred.",
    "Nice to have: 5 years of experience with Kubernetes.",
    "Ideally 3+ years of experience in fintech.",
    "4 years of industry experience is a plus.",
    "Preferred qualifications:\n- 5+ years of experience with distributed systems",
    "Bonus: 3 years of experience with Rust.",
])
def test_preferred_years_never_reject(synthetic_cfg, jd):
    c = _c(synthetic_cfg, SPONSOR + jd)
    assert not _exp_blocked(c) and c.experience != "too_senior" and c.verdict != "reject"


def test_preferred_years_do_not_mask_required_years(synthetic_cfg):
    c = _c(synthetic_cfg, SPONSOR + "1+ years of experience required. 5+ years preferred.")
    assert not _exp_blocked(c) and c.exp_min_required == 1
    c = _c(synthetic_cfg, SPONSOR + "3+ years of experience required. 5+ years preferred.")
    assert "experience: min 3 years" in c.hard_blockers


# ------------------------------------------------------------------ 2. seniority in the title
@pytest.mark.parametrize("title,word", [
    ("Senior Software Engineer", "Senior"), ("Sr. Backend Engineer", "Sr"), ("Snr Software Developer", "Snr"),
    ("Staff Software Engineer", "Staff"), ("Lead Software Engineer", "Lead"),
    ("Software Engineer, Tech Lead", "Lead"), ("Principal Machine Learning Engineer", "Principal"),
    ("senior full stack engineer", "senior"),
])
def test_senior_titles_rejected(synthetic_cfg, title, word):
    c = _c(synthetic_cfg, SPONSOR + "0-2 years of experience with Python.", title=title)
    assert c.verdict == "reject" and c.tier is None and f"senior_title: {word!r}" in c.hard_blockers


def test_senior_title_rejected_even_without_years(synthetic_cfg):
    c = _c(synthetic_cfg, SPONSOR + "Build services with Python.", title="Senior Software Engineer")
    assert c.verdict == "reject" and "senior_title: 'Senior'" in c.hard_blockers


@pytest.mark.parametrize("jd,employer", [
    ("Senior Health Co builds software for senior living communities. 0-2 years of experience.", "Senior Health Co"),
    ("You will work alongside senior engineers and staff scientists. 0-2 years of experience.", "Example"),
    ("Our principal investors and team leads mentor every new hire. 0-2 years of experience.", "Example"),
])
def test_senior_outside_the_title_not_rejected(synthetic_cfg, jd, employer):
    c = _c(synthetic_cfg, SPONSOR + jd, title="Software Engineer", employer=employer)
    assert not any(b.startswith("senior_title") for b in c.hard_blockers)
    assert c.verdict == "apply"


@pytest.mark.parametrize("title", ["Software Engineer, Leadership Platform", "Backend Engineer, Staffing Tools",
                                   "Software Engineer I"])
def test_words_containing_senior_terms_not_rejected(synthetic_cfg, title):
    c = _c(synthetic_cfg, SPONSOR + "0-2 years of experience with Python.", title=title)
    assert not any(b.startswith("senior_title") for b in c.hard_blockers)


def test_leadership_titles_demote_not_reject(synthetic_cfg):
    assert LEADERSHIP_TITLE_RX.search("Backend Architect") and not SENIOR_TITLE_RX.search("Backend Architect")
    c = _c(synthetic_cfg, SPONSOR + "0-2 years of experience with Python.", title="Backend Architect")
    assert c.verdict == "stretch" and c.tier == "P3" and not c.hard_blockers


# ------------------------------------------------------------------ 3. sponsorship: unchanged
def test_unstated_sponsorship_stays_review(synthetic_cfg):
    c = _c(synthetic_cfg, "English is our working language. 0-2 years of experience with Python.")
    assert c.visa.status == "unknown" and "sponsorship_unspecified" in c.review_reasons
    assert c.verdict == "apply" and c.status == "REVIEW" and not c.hard_blockers


@pytest.mark.parametrize("jd", ["We do not sponsor visas.", "No visa sponsorship is available for this role.",
                                "Candidates must be authorized to work without sponsorship."])
def test_explicit_no_sponsorship_rejected(synthetic_cfg, jd):
    c = _c(synthetic_cfg, jd + " 0-2 years of experience with Python.")
    assert c.verdict == "reject" and any(b.startswith("no_sponsorship") for b in c.hard_blockers)

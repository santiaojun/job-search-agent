"""Start-date compatibility: JD rules, classifier gate, ranking boost and form-question conflicts (synthetic)."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from job_agent.answers import Answers, FormField, resolve, start_conflicts
from job_agent.classify import classify
from job_agent.models import JobInput
from job_agent.rank import fit_score
from job_agent.startdate import assess, parse_month

REF = date(2026, 12, 8)
NOW = datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("text,status", [
    ("Must be able to start immediately.", "incompatible"),
    ("Anticipated start within the next two months.", "incompatible"),
    ("Join us in the next 3 months.", "incompatible"),
    ("Start date: January 15, 2027.", "incompatible"),
    ("Start date: January 2027 (flexible).", "review"),
    ("Start dates in 2027.", "review"),
    ("We are hiring for Summer 2027 start dates.", "compatible"),
    ("The New Grad 2027 cohort starts in July 2027.", "compatible"),
    ("Start date: July 1st, 2027.", "compatible"),
    ("Founded in 2019, we started small.", "unspecified"),
    ("You will start shipping code within two weeks.", "unspecified"),
    ("Class of 2027 graduates welcome.", "unspecified"),
    ("Backend role in Berlin.", "unspecified"),
])
def test_assess(text, status):
    assert assess(text, "2027-06", REF).status == status


def test_unconfirmed_availability_never_rejects():
    f = assess("Must be able to start immediately.", None, REF)
    assert f.status == "review" and "not confirmed" in f.reason


def test_parse_month_never_guesses():
    assert parse_month("June 2027") == (2027, 6) and parse_month("2027-06") == (2027, 6)
    assert parse_month("soon") is None and parse_month("summer 2027") is None and parse_month(None) is None


def _job(jd, title="Software Engineer, New Grad 2027"):
    return JobInput(source="t", source_id="1", employer="Example", title=title, country="US", location="X",
                    jd_text=jd + " 0-2 years of experience.", posted_at="2026-12-08T10:00:00Z")


def test_classifier_rejects_incompatible_start(synthetic_cfg):
    synthetic_cfg.candidate.available_from = "2027-06"
    c = classify(_job("Full-time role with an immediate start."), synthetic_cfg, [], now=NOW)
    assert c.status == "REJECTED" and any(b.startswith("start_date_incompatible") for b in c.hard_blockers)


def test_classifier_keeps_unspecified_start_as_notice(synthetic_cfg):
    synthetic_cfg.candidate.available_from = "2027-06"
    c = classify(_job("We build services in Python."), synthetic_cfg, [], now=NOW)
    assert c.start_date == "unspecified" and not c.hard_blockers
    assert any(n.startswith("start_date_unspecified") for n in c.notices)


def test_overlapping_start_goes_to_review(synthetic_cfg):
    synthetic_cfg.candidate.available_from = "2027-06"
    c = classify(_job("Start dates throughout 2027."), synthetic_cfg, [], now=NOW)
    assert c.status == "REVIEW" and any(r.startswith("start_date_needs_review") for r in c.review_reasons)


def test_cohort_boost_within_tier(synthetic_cfg):
    synthetic_cfg.candidate.available_from = "2027-06"
    a = classify(_job("Summer 2027 start date."), synthetic_cfg, [], now=NOW)
    b = classify(_job("We build services.", title="Software Engineer"), synthetic_cfg, [], now=NOW)
    fa = fit_score(_job("Summer 2027 start date."), a, None, NOW, grad_year=2027)
    fb = fit_score(_job("We build services.", title="Software Engineer"), b, None, NOW, grad_year=2027)
    assert fa.components["cohort"]["points"] == 6.0 and fb.components["cohort"]["points"] == 0.0


def _answers(start="June 2027", human=None):
    return Answers({"known": {"start_date": {"value": start, "status": "user_confirmed"}}}, human_fields=human)


BUILT_LIKE = ("This is a full-time position with an anticipated start in Nashville within the next two months. "
              "Will you be available to work full-time by then?*")


def test_form_start_conflict_is_reported_and_never_answered():
    f = FormField("a", "select", "select-one", BUILT_LIKE, required=True,
                  options=[{"label": "Yes", "idx": "1"}, {"label": "No", "idx": "2"}])
    res = resolve([f], _answers(), "US", None, today=REF)
    assert res[0].action == "human_at_submit" and res[0].value is None
    assert start_conflicts(res) == [BUILT_LIKE]


def test_form_start_conflict_acknowledged_by_human_field():
    f = FormField("a", "select", "select-one", BUILT_LIKE, required=True)
    res = resolve([f], _answers(human=[BUILT_LIKE]), "US", None, today=REF)
    assert res[0].action == "human_at_submit" and start_conflicts(res) == []
    assert "ACKNOWLEDGED" in res[0].reason


def test_form_start_question_without_conflict_is_still_human():
    f = FormField("a", "input", "text", "Will you be available to start within 9 months?", required=True)
    res = resolve([f], _answers(), "US", None, today=REF)
    assert res[0].action == "human_at_submit" and start_conflicts(res) == []


def test_unconfirmed_start_date_never_creates_a_conflict():
    a = Answers({"known": {"start_date": {"value": "June 2027", "status": "unconfirmed"}}})
    f = FormField("a", "input", "text", BUILT_LIKE, required=True)
    assert start_conflicts(resolve([f], a, "US", None, today=REF)) == []

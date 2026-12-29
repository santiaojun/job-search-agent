"""Hard eligibility exclusions (2026-12-16, after an Accenture Federal Services role passed screening): US citizenship /
permanent residency, mandatory clearance and explicit "no current or future sponsorship" always reject; federal /
defense / government work gets stricter clearance checks; commercial roles of the same company stay eligible and
unknown sponsorship stays acceptable."""
from __future__ import annotations

import pytest

from test_phase2_classify import _c

BASE = "Build cloud services in Python and AWS. 0-2 years of experience. "
AFS = ("At Accenture Federal Services, nothing matters more than helping the US federal government. "
       "We are seeking a Junior Cloud Administrator supporting government customers within Gov Cloud Environments. ")


@pytest.mark.parametrize("text", [
    "Clearance Requirements. Must have an active Top Secret level clearance.",
    "Applicants for employment in the US must have work authorization that does not now or in the future require "
    "sponsorship of a visa for employment authorization in the United States.",
    "To conform to U.S. Government export regulations, applicant must be a (i) U.S. citizen or national, (ii) U.S. "
    "lawful, permanent resident (aka green card holder).",
    "This position requires U.S. citizenship.",
    "US citizens only.",
    "Permanent residency is required.",
    "Candidates must be authorized to work without requiring visa sponsorship.",
    "We are not sponsoring visas for this role.",
])
def test_explicit_ineligibility_is_a_hard_exclusion(synthetic_cfg, text):
    c = _c(synthetic_cfg, BASE + text)
    assert c.status == "REJECTED" and c.hard_blockers


def test_the_accenture_federal_posting_is_rejected(synthetic_cfg):
    c = _c(synthetic_cfg, AFS + BASE + "Clearance Requirements. Must have an active Top Secret level clearance. "
           "Applicants for employment in the US must have work authorization that does not now or in the future "
           "require sponsorship of a visa for employment authorization in the United States.",
           title="Junior Cloud Administrator")
    assert c.status == "REJECTED" and len(c.hard_blockers) >= 2


def test_federal_work_with_obtainable_clearance_is_rejected_but_commercial_is_only_reviewed(synthetic_cfg):
    obtain = "Ability to obtain a Secret clearance."
    assert _c(synthetic_cfg, AFS + BASE + obtain).status == "REJECTED"
    c = _c(synthetic_cfg, BASE + obtain)                         # commercial employer: a human decides
    assert c.status == "REVIEW" and not c.hard_blockers


def test_same_company_commercial_role_and_unknown_sponsorship_stay_eligible(synthetic_cfg):
    # Accenture commercial role without any restriction: never rejected because of the company name
    c = _c(synthetic_cfg, "Accenture is hiring a backend engineer for retail clients. " + BASE)
    assert not c.hard_blockers
    assert "sponsorship_unspecified" in c.review_reasons     # unknown sponsorship is acceptable
    # federal context alone only asks for a check; it is not an exclusion
    c = _c(synthetic_cfg, AFS + BASE)
    assert not c.hard_blockers and "federal_or_defense_context_verify_eligibility" in c.review_reasons


@pytest.mark.parametrize("text", [
    "A security clearance is a plus but not required.",
    "We do sponsor visas, now or in the future.",
    "Clearance Requirements: none.",
])
def test_non_requirements_are_not_exclusions(synthetic_cfg, text):
    assert not _c(synthetic_cfg, AFS + BASE + text).hard_blockers

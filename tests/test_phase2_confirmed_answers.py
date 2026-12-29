"""Phase 2: answers the user confirmed on 2026-12-14, reused only where the question means the same thing.

- company-specific previous employment: default "No" unless the employer is in the employment history; general
  employment / internship questions are never answered with it;
- competing offers / offer deadlines: "No", with a last-confirmed date and a maximum age;
- export-control / sanctions declarations: a suggested option from confirmed citizenship and residence, shown
  beside the field; the human still answers (legal declaration);
- conditional follow-ups ("If you said yes above, ...") are never answered from a saved answer.
Synthetic data only.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from job_agent.answers import Answers, FormField, classify_field, resolve

TODAY = date.today().isoformat()


def _ans(**over):
    d = {
        "known": {"previously_employed": {"value": "no", "status": "user_confirmed",
                                          "history_employers": ["Example Analytics", "City Planning Institute"]},
                  "competing_offers": {"value": "no", "status": "user_confirmed", "last_verified": TODAY,
                                       "max_age_days": 14},
                  "offer_deadlines": {"value": "no", "status": "user_confirmed", "last_verified": TODAY,
                                      "max_age_days": 14}},
        "citizenship": {"CN": {"value": "yes", "status": "user_confirmed"},
                        "US": {"value": "no", "status": "user_confirmed"}},
        "residency": {"US": {"value": "yes", "status": "user_confirmed"}},
        "legal": {"export_control_restricted": {"value": "no", "status": "user_confirmed"}},
    }
    for k, v in over.items():
        d[k] = v
    return Answers(d)


def _sel(label, opts, required=True, tag="select"):
    return FormField("s", tag, "select-one" if tag == "select" else "checkbox", label, required=required,
                     options=[{"label": o, "idx": str(i)} for i, o in enumerate(opts)])


PREV = ["No", "Yes - I currently work at Globex", "Yes - Previous Full-Time Employee", "Yes - Previous Intern"]


def test_company_specific_previous_employment_defaults_to_no():
    f = _sel("Do you currently or have you previously worked for Globex in the past?", PREV)
    (r,) = resolve([f], _ans(), "UK", None, employer="Globex")
    assert (r.action, r.option) == ("fill", "No")


def test_generic_reference_to_the_employer_counts():
    f = _sel("Have you ever worked for us before?", ["Yes", "No"])
    (r,) = resolve([f], _ans(), "US", None, employer="Examplecorp Inc.")
    assert (r.action, r.option) == ("fill", "No")


@pytest.mark.parametrize("label", ["Have you ever worked as an intern?",
                                   "Have you previously been employed full-time?",
                                   "Have you ever worked for a government agency?"])
def test_general_employment_questions_are_not_answered(label):
    (r,) = resolve([_sel(label, ["Yes", "No"])], _ans(), "US", None, employer="Globex")
    assert r.action == "needs_human" and "general employment" in r.reason


def test_employer_in_history_is_never_answered_no():
    f = _sel("Have you previously worked for Example Analytics?", ["Yes", "No"])
    (r,) = resolve([f], _ans(), "US", None, employer="Example Analytics LLC")
    assert r.action == "needs_human" and "employment history" in r.reason


def test_offers_and_deadlines_combined_question():
    f = _sel("Do you currently have any offers from other firms or deadlines we should be aware of?",
             ["Yes", "No"])
    assert classify_field(f) == ("known", "offers_deadlines")
    (r,) = resolve([f], _ans(), "US", None, employer="Example Trading")
    assert (r.action, r.option) == ("fill", "No")


def test_stale_offer_answer_must_be_reconfirmed():
    old = (date.today() - timedelta(days=30)).isoformat()
    a = _ans()
    a.data["known"]["competing_offers"]["last_verified"] = old
    f = _sel("Do you have any competing offers?", ["Yes", "No"])
    (r,) = resolve([f], a, "US", None, employer="Example Trading")
    assert r.action == "needs_human" and "re-confirm" in r.reason


def test_any_yes_leaves_offers_to_the_human():
    a = _ans()
    a.data["known"]["offer_deadlines"]["value"] = "yes"
    f = _sel("Do you have any offer deadlines we should know about?", ["Yes", "No"])
    (r,) = resolve([f], a, "US", None, employer="Example Trading")
    assert r.action == "needs_human"


def test_conditional_follow_up_is_never_answered_from_a_saved_answer():
    f = FormField("t", "input", "text", "If you said yes above, please tell us about your offers and deadlines.")
    assert classify_field(f)[1] is None
    (r,) = resolve([f], _ans(), "US", None, employer="Example Trading")
    assert r.action == "skip"


SANCTIONS = ("Please confirm whether any of the below applies to you. Select all that apply. Note: This information "
             "will only be used to ensure compliance with U.S. sanctions and export controls.")
S_OPTS = ["Citizen or permanent resident of Cuba, Iran, North Korea, or Syria",
          "Ordinarily a resident of Russia or Belarus and not willing to relocate", "None of the above"]
FOLLOW = ("If you selected a response to the prior question other than “none of the above,” please confirm "
          "whether any of the following also applies to you.")
F_OPTS = ["U.S. citizen", "U.S. permanent resident (Green Card holder)", "Individual granted asylum in the U.S.",
          "None of these apply to me", "Not applicable (i.e., I selected “none of the above” for the prior question)"]


def test_export_control_gets_a_suggestion_but_stays_with_the_human():
    f = _sel(SANCTIONS, S_OPTS, tag="checkbox_group")
    (r,) = resolve([f], _ans(), "UK", None, employer="Globex")
    assert r.action == "human_at_submit" and r.suggested == "None of the above"
    assert r.value is None or r.action != "fill"


def test_export_control_follow_up_suggests_not_applicable():
    f = _sel(FOLLOW, F_OPTS, tag="checkbox_group")
    (r,) = resolve([f], _ans(), "UK", None, employer="Globex")
    assert r.action == "human_at_submit" and r.suggested.startswith("Not applicable")


def test_no_suggestion_when_an_option_names_the_users_country():
    opts = ["Citizen of China, Cuba, Iran, North Korea, or Syria", "None of the above"]
    (r,) = resolve([_sel(SANCTIONS, opts, tag="checkbox_group")], _ans(), "UK", None, employer="X")
    assert r.action == "human_at_submit" and r.suggested is None


def test_no_suggestion_without_the_confirmed_declaration():
    a = _ans(legal={})
    (r,) = resolve([_sel(SANCTIONS, S_OPTS, tag="checkbox_group")], a, "UK", None, employer="X")
    assert r.suggested is None


def test_security_clearance_never_gets_the_export_suggestion():
    f = _sel("Do you hold an active security clearance? (export controls apply)", ["Yes", "No", "None of the above"])
    (r,) = resolve([f], _ans(), "US", None, employer="X")
    assert r.action == "human_at_submit" and r.suggested is None


def test_saved_suggestion_is_shown_beside_the_field_in_the_window():
    """The page gets a visible note next to a human-only field; it is text, never a form value."""
    from job_agent.ats.engine import ApplicationEngine
    calls = []

    class Page:
        def evaluate(self, js, arg):
            calls.append((js, arg))
    rows = [{"label": SANCTIONS, "name": "q", "action": "human_at_submit", "required": True, "kind": "sensitive",
             "saved_answer_hint": "None of the above"}]
    fields = [FormField("7", "checkbox_group", "checkbox", SANCTIONS, name="q",
                        options=[{"label": "None of the above", "idx": "8"}])]
    ApplicationEngine._highlight(Page(), rows, fields)
    js, marks = calls[0]
    assert marks == [["8", "#d93025", "None of the above"]]
    assert "textContent" in js and "innerHTML" not in js and "data-ja-hint" in js
    assert json.dumps(marks)                                     # plain data passed to the page


def test_profile_form_round_trip_keeps_settings_and_refreshes_offer_date():
    from job_agent.profile_form import build, import_profile
    a = _ans()
    a.data["known"]["competing_offers"]["last_verified"] = "2026-11-01"
    md = build(a.data, None, today=date.today())
    assert "## 4b. Legal declarations" in md and "## 4c. Registered documents" in md
    new, ch = import_profile(a.data, md)
    assert new["known"]["competing_offers"]["last_verified"] == date.today().isoformat()
    assert new["known"]["previously_employed"]["history_employers"] == ["Example Analytics", "City Planning Institute"]
    assert new["legal"]["export_control_restricted"]["value"] == "no"
    md2 = md.replace("competing_offers: {value: 'no', confirm: true}", "competing_offers: {value: 'yes', confirm: true}")
    new2, _ = import_profile(a.data, md2)
    assert new2["known"]["competing_offers"]["value"] == "yes"
    assert new2["known"]["competing_offers"]["max_age_days"] == 14


def test_sentence_style_no_option_for_previous_employment():
    opts = ["I have not previously been employed at Affirm", "I have been employed at Affirm as a full-time employee",
            "I have been employed at Affirm as an intern"]
    f = _sel("Have you previously been employed at Affirm for any length of time?", opts)
    (r,) = resolve([f], _ans(), "CA", None, employer="Affirm")
    assert (r.action, r.option) == ("fill", "I have not previously been employed at Affirm")

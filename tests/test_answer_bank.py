"""Answer bank: semantic reuse, eligibility context, dropdowns/custom widgets, unknown handling (synthetic)."""
from __future__ import annotations

from datetime import date

import pytest

from job_agent.answer_bank import (BankEntry, accept_pending, countries_in, eligibility_context, eligibility_hint,
                                   is_company_specific, language_option, language_question, match_bank,
                                   pending_from_review)
from job_agent.answers import Answers, FormField, classify_field, resolve

ELIG = {
    "work_authorization": {"US": {"value": None, "status": "unconfirmed",
                                  "detail": {"current": "depends", "at_start": "depends"}},
                           "CN": {"value": "yes", "status": "user_confirmed"},
                           "DE": {"value": None, "status": "unconfirmed"}},
    "sponsorship": {"US": {"value": "yes", "status": "user_confirmed",
                           "detail": {"immediate": "unknown", "future": "yes"}},
                    "CN": {"value": "no", "status": "user_confirmed"}},
    "citizenship": {"CN": {"value": "yes", "status": "user_confirmed"}},
}

BANK = [
    {"id": "next-role", "questions": ["What do you want in your next role?"], "value": "Synthetic next-role answer.",
     "status": "user_confirmed", "countries": ["ALL"], "context": "general", "provenance": "test",
     "last_verified": "2026-12-09"},
    {"id": "proud-project", "questions": ["Tell us about a project you are proud of"],
     "value": "Synthetic project answer.", "status": "user_confirmed", "last_verified": "2026-12-09"},
    {"id": "jp-only", "questions": ["Why do you want to work in Japan?"], "value": "Synthetic Japan answer.",
     "status": "user_confirmed", "countries": ["JP"]},
    {"id": "draft", "questions": ["Describe your ideal team"], "value": "Not approved yet.", "status": "unconfirmed"},
    {"id": "acme-why", "questions": ["Why do you want to join Acme?"], "value": "Synthetic Acme answer.",
     "status": "user_confirmed", "context": "company:acme"},
]


def _bank():
    return [BankEntry.from_dict(d) for d in BANK]


# ------------------------------------------------------------------ eligibility context
@pytest.mark.parametrize("label,intent,country", [
    ("Are you legally authorized to work in the United States?", "work_auth_current", "US"),
    ("Will you be authorized to work in the U.S. at the start of employment?", "work_auth_at_start", "US"),
    ("Will you now or in the future require sponsorship for employment visa status?", "sponsorship_now_or_future",
     "US"),
    ("Will you in the future require visa sponsorship?", "sponsorship_future", "US"),
    ("Do you currently require visa sponsorship to work in Germany?", "sponsorship_immediate", "DE"),
    ("Are you a citizen of the country where this job is located?", "citizenship", "US"),
    ("Are you a U.S. permanent resident (green card holder)?", "permanent_residency", "US"),
])
def test_eligibility_intents_are_distinct(label, intent, country):
    ctx = eligibility_context(label, "US")
    assert (ctx.intent, ctx.country, ctx.ambiguous) == (intent, country, False)


@pytest.mark.parametrize("label", [
    "Are you authorized to work in the US and will you require sponsorship?",          # compound
    "Do you require sponsorship?",                                                     # no time frame
    "Will you not require sponsorship now or in the future?",                          # negated
    "Do you have the right to work in the EU?",                                        # a region, not a country
    "Are you authorized to work in the US or Canada?",                                 # two countries
])
def test_ambiguous_eligibility_wording_gets_no_hint(label):
    ctx = eligibility_context(label, "US")
    assert ctx.ambiguous and eligibility_hint(ELIG, ctx) is None


def test_hints_never_cross_countries_or_timings():
    h = lambda label, c="US": eligibility_hint(ELIG, eligibility_context(label, c))
    assert h("Will you now or in the future require sponsorship?") == "yes"       # future yes => yes
    assert h("Will you in the future require sponsorship?") == "yes"
    assert h("Do you currently require sponsorship?") == "unknown"                # stays unknown, never "no"
    assert h("Are you legally authorized to work in the United States?") == "depends"
    assert h("Are you legally authorized to work in China?") == "yes"             # named country wins
    assert h("Are you legally authorized to work in Germany?") is None            # unknown stays unknown
    assert h("Are you legally authorized to work in this country?", "DE") is None  # CN answer not reused
    assert h("Are you a citizen of Japan?") is None


def test_eligibility_always_human_with_context_hint():
    a = Answers(ELIG)
    f = FormField("a", "select", "select-one", "Will you now or in the future require visa sponsorship? *",
                  required=True, options=[{"label": "Yes", "idx": "1"}, {"label": "No", "idx": "2"}])
    r = resolve([f], a, "US", None)[0]
    assert r.action == "human_at_submit" and r.value is None and r.option is None and r.suggested == "yes"
    assert "sponsorship_now_or_future, US" in r.reason
    c = FormField("b", "input", "text", "Are you a citizen of China?", required=True)
    rc = resolve([c], a, "US", None)[0]
    assert rc.action == "human_at_submit" and rc.key == "citizenship" and rc.suggested == "yes"


def test_country_words_are_not_confused_with_languages_or_pronouns():
    assert countries_in("Join us in the United States") == {"US"}
    assert countries_in("German language skills required") == set()
    assert countries_in("Can you work in the US?") == {"US"}


# ------------------------------------------------------------------ semantic reuse
@pytest.mark.parametrize("label,expected", [
    ("What are you looking for in your next position?", "next-role"),
    ("What do you want from your next job? *", "next-role"),
    ("Describe a project you're proud of.", "proud-project"),
    ("Tell us about the projects you are most proud of", "proud-project"),
    ("What is your favorite programming language?", None),
    ("Describe your ideal team", None),                                    # unconfirmed entry is never used
])
def test_semantic_match(label, expected):
    m = match_bank(label, _bank(), "US", "Example Robotics")
    assert (m.entry.id if m else None) == expected


def test_country_scope_and_company_context():
    assert match_bank("Why do you want to work in Japan?", _bank(), "US") is None
    assert match_bank("Why do you want to work in Japan?", _bank(), "JP").entry.id == "jp-only"
    # a company-specific answer is reused only for that employer, never for another one
    assert match_bank("Why do you want to join Acme?", _bank(), "US", "Acme").entry.id == "acme-why"
    assert match_bank("Why do you want to join Globex?", _bank(), "US", "Globex") is None
    assert is_company_specific("Why do you want to join Globex?", "Globex")
    assert is_company_specific("What interests you about working at Globex Inc?", "Globex Inc")
    assert not is_company_specific("What do you want in your next role?", "Globex")


def test_near_tie_is_not_guessed():
    entries = [BankEntry.from_dict({"id": "a", "questions": ["Describe a challenge you faced"], "value": "A",
                                    "status": "user_confirmed"}),
               BankEntry.from_dict({"id": "b", "questions": ["Describe a challenge you overcame"], "value": "B",
                                    "status": "user_confirmed"})]
    assert match_bank("Describe a challenge", entries, "US") is None


def test_resolve_reuses_bank_and_routes_company_questions_to_drafts():
    a = Answers({"bank": BANK})
    fields = [FormField("a", "textarea", "textarea", "What are you looking for in your next position? *",
                        required=True),
              FormField("b", "textarea", "textarea", "Why do you want to join Globex? *", required=True)]
    r1, r2 = resolve(fields, a, "US", None, employer="Globex")
    assert r1.action == "fill" and r1.value == "Synthetic next-role answer." and r1.key == "bank:next-role"
    assert "verified 2026-12-09" in r1.source
    assert r2.action == "needs_human" and r2.key == "motivation_company" and "draft-answers" in r2.reason


# ------------------------------------------------------------------ ordinary fields, dropdowns, unknowns
PROFILE = {
    "identity": {"city": {"value": "San Jose, California", "status": "user_confirmed"},
                 "graduation_date": {"value": "May 2027", "status": "user_confirmed"},
                 "country_of_residence": {"value": "United States", "status": "user_confirmed"},
                 "state": {"value": None, "status": "unconfirmed"}},
    "known": {"remote": {"value": "yes", "status": "user_confirmed"},
              "hybrid": {"value": "yes", "status": "user_confirmed"}},
    "languages": {"japanese": {"value": "conversational", "status": "user_confirmed"},
                  "german": {"value": None, "status": "unconfirmed"}},
}


def test_field_keys_are_specific():
    f = lambda label, **k: classify_field(FormField("x", k.get("tag", "input"), k.get("type", "text"), label))
    assert f("Country *") == ("standard", "country_of_residence")
    assert f("Phone country code") == ("standard", "phone_country_code")
    assert f("Field of study") == ("standard", "major")
    assert f("Graduation year") == ("standard", "graduation_year")
    assert f("State") == ("standard", "state")
    assert f("State why you are interested", tag="textarea", type="textarea") == ("free_text", None)
    assert f("Describe a major challenge", tag="textarea", type="textarea") == ("free_text", None)
    assert f("Are you open to hybrid work?") == ("known", "hybrid")
    assert f("Are you open to remote work?") == ("known", "remote")


def test_derived_graduation_parts_and_unknown_state():
    a = Answers(PROFILE)
    fy = FormField("a", "select", "select-one", "Graduation year *", required=True,
                   options=[{"label": "2026", "idx": "1"}, {"label": "2027", "idx": "2"}])
    fm = FormField("b", "input", "text", "Graduation month", required=True)
    st = FormField("c", "input", "text", "State *", required=True)
    ry, rm, rs = resolve([fy, fm, st], a, "US", None)
    assert ry.action == "fill" and ry.option == "2027" and "derived" in ry.source
    assert rm.action == "fill" and rm.value == "May"
    assert rs.action == "needs_human"                         # unknown answers are never guessed


def test_language_levels_map_to_one_option_or_stop():
    assert language_question("What is your Japanese language proficiency?") == "japanese"
    assert language_question("Do you speak German or Dutch?") is None              # two languages: human
    opts = [{"label": x} for x in ("Native", "Fluent", "Conversational", "Basic")]
    assert language_option("conversational", opts) == "Conversational"
    assert language_option("conversational", [{"label": "Intermediate"}, {"label": "Conversational"}]) is None
    a = Answers(PROFILE)
    ja = FormField("a", "select", "select-one", "What is your Japanese proficiency? *", required=True,
                   options=[{"label": x, "idx": x} for x in ("Native", "Fluent", "Conversational", "None")])
    de = FormField("b", "select", "select-one", "What is your German proficiency? *", required=True,
                   options=[{"label": x, "idx": x} for x in ("Native", "B2", "None")])
    rj, rd = resolve([ja, de], a, "JP", None)
    assert rj.action == "fill" and rj.option == "Conversational"
    assert rd.action == "needs_human"


def test_custom_widget_with_confirmed_value_is_planned_for_fill_and_sensitive_custom_stays_human():
    a = Answers({**PROFILE, **ELIG})
    city = FormField("a", "custom", "combobox", "Location (City) *", required=True, widget="custom")
    spon = FormField("b", "custom", "combobox", "Will you now or in the future require sponsorship? *",
                     required=True, widget="custom")
    rc, rs = resolve([city, spon], a, "US", None)
    assert rc.action == "fill" and rc.option is None and rc.value == "San Jose, California"
    assert rs.action == "human_at_submit"


# ------------------------------------------------------------------ learning
def test_new_recurring_question_is_proposed_empty_and_saved_only_after_confirmation():
    review = {"job_id": "j1", "fields": [
        {"label": "How do you approach code reviews? *", "type": "textarea", "action": "needs_human"},
        {"label": "Why do you want to join Globex? *", "type": "textarea", "action": "needs_human"},
        {"label": "Will you require sponsorship? *", "type": "select-one", "action": "human_at_submit"},
        {"label": "What are you looking for in your next position?", "type": "textarea", "action": "needs_human"},
    ]}
    pend = pending_from_review(review, "Globex", _bank())
    assert [p["questions"][0] for p in pend] == ["How do you approach code reviews?"]
    assert pend[0]["value"] is None and pend[0]["status"] == "unconfirmed"
    data = {"bank": list(BANK)}
    assert accept_pending(data, pend, date(2026, 12, 9)) == (0, 1)           # not filled in: nothing saved
    pend[0].update(value="Synthetic review answer.", confirm=True)
    assert accept_pending(data, pend, date(2026, 12, 9)) == (1, 0)
    saved = data["bank"][-1]
    assert saved["status"] == "user_confirmed" and saved["last_verified"] == "2026-12-09" and "confirm" not in saved
    m = match_bank("How do you approach a code review?", [BankEntry.from_dict(d) for d in data["bank"]], "US")
    assert m and m.entry.value == "Synthetic review answer."

"""Regression tests for the 2026-12-08 user-confirmation update: local preference overrides, confirmed language
levels, "how did you hear about us" from the recorded discovery source, eligibility detail validation and the
within-tier international country preference. All synthetic; no personal data."""
from __future__ import annotations

from pathlib import Path

import yaml

from job_agent.answers import FormField, check_answers, discovery_answer, resolve, Answers
from job_agent.classify import classify
from job_agent.config import load_config
from job_agent.rank import sort_key
from p2util import make_job


# ------------------------------------------------------------------ local preference overrides
def test_local_overrides_merge_over_committed_defaults(synthetic_root: Path):
    (synthetic_root / "profile").mkdir()
    (synthetic_root / "profile" / "preferences.local.yaml").write_text(yaml.safe_dump({
        "_comment": "ignored", "candidate": {"languages": {"japanese": "conversational"},
                                             "work_authorized_countries": ["CN"]}}), encoding="utf-8")
    cfg = load_config(root=synthetic_root)
    assert cfg.candidate.languages["japanese"] == "conversational"
    assert cfg.candidate.languages["english"] == "unconfirmed"          # deep merge keeps other keys
    assert cfg.candidate.work_authorized_countries == ["CN"]
    assert cfg.search.target_daily_applications == 30                 # untouched defaults survive the merge
    explicit = load_config(synthetic_root / "config" / "preferences.yaml", root=synthetic_root)
    assert explicit.candidate.languages["japanese"] == "conversational"  # same file => same merge


def test_explicit_other_config_file_is_not_overridden(synthetic_root: Path, tmp_path: Path):
    (synthetic_root / "profile").mkdir()
    (synthetic_root / "profile" / "preferences.local.yaml").write_text(
        yaml.safe_dump({"candidate": {"work_authorized_countries": ["CN"]}}), encoding="utf-8")
    other = tmp_path / "other.yaml"
    other.write_text((synthetic_root / "config" / "preferences.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    assert load_config(other, root=synthetic_root).candidate.work_authorized_countries == []


def test_committed_config_has_no_personal_language_levels():
    data = yaml.safe_load((Path(__file__).parents[1] / "config" / "preferences.yaml").read_text(encoding="utf-8"))
    assert set(data["candidate"]["languages"].values()) == {"unconfirmed"}
    assert data["candidate"]["work_authorized_countries"] == []
    assert "CN" not in data["search"]["countries"] and "SG" not in data["search"]["countries"]
    assert data["search"]["target_daily_applications"] == 30


# ------------------------------------------------------------------ language levels
def _jp(cfg, jd):
    return classify(make_job(1, country="JP", jd_text=jd), cfg, cfg.candidate.work_authorized_countries)


def test_conversational_japanese_meets_only_conversational_requirements(synthetic_cfg):
    synthetic_cfg.candidate.languages = {"japanese": "conversational", "english": "professional"}
    conv = _jp(synthetic_cfg, "We sponsor visas. Conversational Japanese is required. 0-2 years of experience.")
    assert conv.status == "REVIEW" and any(r.startswith("local_language_conversational_check") for r in
                                           conv.review_reasons), (conv.hard_blockers, conv.review_reasons)
    biz = _jp(synthetic_cfg, "We sponsor visas. Business-level Japanese is required. 0-2 years of experience.")
    assert biz.status == "REJECTED"
    n2 = _jp(synthetic_cfg, "We sponsor visas. Japanese (N2) required. 0-2 years of experience.")
    assert n2.status == "REJECTED"
    none = _jp(synthetic_cfg, "We sponsor visas. Japanese is not required. 0-2 years of experience.")
    assert none.status == "ELIGIBLE" and none.tier == "P0"


def test_native_chinese_satisfies_a_chinese_requirement(synthetic_cfg):
    synthetic_cfg.candidate.languages = {"chinese": "native"}
    synthetic_cfg.search.countries = list(synthetic_cfg.search.countries) + ["CN"]
    c = classify(make_job(2, country="CN", jd_text="Fluent Mandarin required. 0-2 years of experience."),
                 synthetic_cfg, ["CN"])
    assert not any(b.startswith("local_language_required") for b in c.hard_blockers), c.hard_blockers


# ------------------------------------------------------------------ how did you hear about us
def _answers(how="discovery_source"):
    return Answers({"known": {"how_heard": {"value": how, "status": "user_confirmed"}}})


def test_discovery_source_text_and_categories():
    assert discovery_answer("newgrad_list:simplify_newgrad")[1] == "job_board"
    assert discovery_answer("greenhouse:examplecorp") == ("Company careers page", "company_site")
    assert discovery_answer("something:unknown") is None and discovery_answer(None) is None


def test_how_heard_uses_the_recorded_source():
    text = FormField("a", "input", "text", "How did you hear about us? *", required=True)
    r = resolve([text], _answers(), "US", None, "newgrad_list:simplify_newgrad")[0]
    assert r.action == "fill" and "Simplify" in r.value
    sel = FormField("b", "select", "select-one", "How did you hear about this job?", required=True,
                    options=[{"label": "LinkedIn", "idx": "1"}, {"label": "Job Board", "idx": "2"},
                             {"label": "Company Website", "idx": "3"}, {"label": "Referral", "idx": "4"}])
    assert resolve([sel], _answers(), "US", None, "newgrad_list:simplify_newgrad")[0].option == "Job Board"
    assert resolve([sel], _answers(), "US", None, "greenhouse:examplecorp")[0].option == "Company Website"
    vague = FormField("c", "select", "select-one", "How did you hear about us?", required=True,
                      options=[{"label": "Internet", "idx": "1"}, {"label": "Friend", "idx": "2"}])
    r = resolve([vague], _answers(), "US", None, "newgrad_list:simplify_newgrad")[0]
    assert r.action == "needs_human" and r.suggested                    # never forces a wrong option
    unknown = resolve([text], _answers(), "US", None, None)[0]
    assert unknown.action == "needs_human"                              # no recorded source => ask


def test_literal_how_heard_answer_still_works():
    text = FormField("a", "input", "text", "How did you hear about us?", required=True)
    assert resolve([text], _answers("A friend"), "US", None, "greenhouse:x")[0].value == "A friend"


# ------------------------------------------------------------------ eligibility detail + sensitive fields
def _write(tmp_path, data):
    p = tmp_path / "answers.yaml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


def test_eligibility_detail_is_validated_and_unknown_is_not_no(tmp_path):
    ok = _write(tmp_path, {"sponsorship": {"US": {"value": "yes", "status": "user_confirmed",
                                                  "detail": {"immediate": "unknown", "future": "yes"}}},
                           "work_authorization": {"US": {"value": None, "status": "unconfirmed",
                                                         "detail": {"current": "depends", "at_start": "depends"}}}})
    rep = check_answers(ok)
    assert not rep.problems and "sponsorship.US" in rep.confirmed
    assert "work_authorization.US" in rep.eligibility_missing             # stays a human question
    bad = _write(tmp_path, {"sponsorship": {"US": {"value": "yes", "status": "user_confirmed",
                                                   "detail": {"someday": "maybe"}}}})
    assert check_answers(bad).problems


def test_saved_sponsorship_and_demographic_answers_are_never_typed():
    a = Answers({"sponsorship": {"US": {"value": "yes", "status": "user_confirmed"}},
                 "demographics": {"policy": {"value": "decline", "status": "user_confirmed"}}})
    sp = FormField("a", "select", "select-one", "Will you now or in the future require visa sponsorship?",
                   required=True, options=[{"label": "Yes", "idx": "1"}, {"label": "No", "idx": "2"}])
    eeo = FormField("b", "select", "select-one", "Gender", required=False,
                    options=[{"label": "Female", "idx": "1"}, {"label": "Decline to self-identify", "idx": "2"}])
    rs = resolve([sp, eeo], a, "US", None)
    assert [r.action for r in rs] == ["human_at_submit", "skip"]


# ------------------------------------------------------------------ international country preference
def test_priority_country_orders_within_a_tier_only():
    prio = ("NL", "DE", "JP")
    uk_p2 = sort_key("P2", 90.0, 1.0, "a", "UK", prio)
    nl_p2 = sort_key("P2", 60.0, 1.0, "b", "NL", prio)
    nl_p3 = sort_key("P3", 99.0, 1.0, "c", "NL", prio)
    uk_p0 = sort_key("P0", 10.0, 1.0, "d", "UK", prio)
    assert sorted([nl_p3, uk_p2, nl_p2, uk_p0]) == [uk_p0, nl_p2, uk_p2, nl_p3]
    assert sort_key("P2", 90.0, 1.0, "a") < sort_key("P2", 60.0, 1.0, "b")   # no preference => fit order


# ------------------------------------------------------------------ first live pilot findings (2026-12-08)
def test_referrer_name_field_never_gets_the_candidates_name():
    a = Answers({"identity": {"last_name": {"value": "Doe", "status": "user_confirmed"},
                              "first_name": {"value": "Jane", "status": "user_confirmed"}}})
    ref = FormField("r", "input", "text", "If you were referred by a current Example employee please list their "
                                          "first and last name.", required=False)
    real = FormField("l", "input", "text", "Last Name*", required=True)
    rs = resolve([ref, real], a, "US", None)
    assert rs[0].action == "skip" and rs[0].value is None
    assert rs[1].action == "fill" and rs[1].value == "Doe"


def test_per_job_human_fields_are_left_for_the_user_and_bound_to_the_digest(tmp_path):
    ov = tmp_path / "answers.override.yaml"
    ov.write_text(yaml.safe_dump({"human_fields": ["Tell us about an application you built yourself.*", "Country*"]}),
                  encoding="utf-8")
    base = tmp_path / "answers.yaml"
    base.write_text(yaml.safe_dump({"identity": {"first_name": {"value": "Jane", "status": "user_confirmed"}}}),
                    encoding="utf-8")
    a = Answers.load(base, ov)
    essay = FormField("e", "textarea", "textarea", "Tell us about an application you built yourself. *", required=True)
    country = FormField("c", "input", "text", "Country*", required=True, widget="custom")
    other = FormField("o", "textarea", "textarea", "Anything else?*", required=True)
    first = FormField("f", "input", "text", "First Name*", required=True)
    rs = resolve([essay, country, other, first], a, "US", None)
    assert [r.action for r in rs] == ["human_at_submit", "human_at_submit", "needs_human", "fill"]
    assert a.digest() != Answers.load(base).digest()                 # changing the list revokes approvals

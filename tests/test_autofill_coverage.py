"""Autofill coverage: graduation season, office preference, travel, consent/affinity policy, field report categories.

Live finding 2026-12-14 (Acme / Ashby): graduation season ("May 2027" vs "Spring 2027") and the office question
were left for the human although the profile had the answer; a consent question and an affinity-group checklist
looked like ordinary questions. Synthetic data only.
"""
from __future__ import annotations

import pytest

from job_agent.answers import (Answers, FormField, classify_field, office_option, resolve, season_of,
                               season_option)
from job_agent.ats.report import category, summarize

ANS = {
    "identity": {"first_name": {"value": "Alex", "status": "user_confirmed"},
                 "last_name": {"value": "Example", "status": "user_confirmed"},
                 "graduation_date": {"value": "May 2027", "status": "user_confirmed"}},
    "known": {"relocation": {"value": "yes", "status": "user_confirmed"},
              "travel": {"value": "yes", "status": "user_confirmed"},
              "start_date": {"value": "June 2027", "status": "user_confirmed"},
              "preferred_locations": {"value": "California, Boston, Seattle", "status": "user_confirmed"}},
    "sponsorship": {"US": {"value": "yes", "status": "user_confirmed"}},
}


def _radio(label, opts, required=True):
    return FormField("g1", "radio", "radio", label, required=required,
                     options=[{"label": o, "idx": f"o{i}"} for i, o in enumerate(opts)])


@pytest.mark.parametrize("label,expected", [
    ("What is your ancitipated graduation season?", ("standard", "graduation_season")),
    ("Which semester do you graduate? Term of graduation", ("standard", "graduation_season")),
    ("Expected graduation date", ("standard", "graduation_date")),
    ("Which Acme office would you prefer to work from?", ("known", "office_preference")),
    ("Preferred office location", ("known", "office_preference")),
    ("Are you willing to travel?", ("known", "travel")),
    ("Are you willing to relocate?", ("known", "relocation")),
    ("We use Metaview, an AI notetaking tool, to streamline interviews by recording and summarizing",
     ("sensitive", "legal_attestation")),
])
def test_classification(label, expected):
    assert classify_field(_radio(label, ["Yes", "No"])) == expected


def test_options_turn_a_question_into_policy():
    consent = _radio("May we use this tool during your interviews?", ["I consent", "I do not consent"])
    groups = FormField("g2", "checkbox_group", "checkbox", "Are you involved with any of these communities?",
                       options=[{"label": x, "idx": x} for x in ("Women in Tech", "ColorStack", "None of these")])
    assert classify_field(consent) == ("sensitive", "legal_attestation")
    assert classify_field(groups) == ("sensitive", "demographic")


def test_graduation_season():
    assert [season_of(m) for m in (1, 5, 6, 8, 9, 11, 12)] == ["Spring", "Spring", "Summer", "Summer", "Fall",
                                                               "Fall", None]   # December stays unknown
    opts = lambda *xs: [{"label": x} for x in xs]                                      # noqa: E731
    assert season_option("Spring 2027", opts("Fall 2026", "Winter 2026", "Spring 2027", "Summer 2027")) == \
        "Spring 2027"
    assert season_option("Spring 2027", opts("Spring 2027 (January - May)", "Fall 2027")) == \
        "Spring 2027 (January - May)"
    assert season_option("Spring 2027", opts("Spring", "Summer", "Fall")) == "Spring"
    assert season_option("Spring 2027", opts("Spring 2026", "Spring 2028")) is None   # wrong year: never
    assert season_option("Spring 2027", opts("Spring 2027", "Spring 2027 (accelerated)")) is None


def test_office_preference_only_when_unambiguous():
    opts = lambda *xs: [{"label": x} for x in xs]                                      # noqa: E731
    pref = "California, Boston, Seattle"
    assert office_option(pref, opts("San Francisco", "New York")) == "San Francisco"
    assert office_option(pref, opts("San Francisco, CA", "New York, NY", "No preference")) == "San Francisco, CA"
    assert office_option(pref, opts("San Francisco", "Seattle")) is None             # two preferred offices
    assert office_option(pref, opts("New York", "London")) is None                   # none preferred
    assert office_option(None, opts("San Francisco")) is None


def test_resolution_fills_season_office_travel_relocation():
    fields = [_radio("What is your ancitipated graduation season?", ["Fall 2026", "Spring 2027", "Summer 2027"]),
              _radio("Which Acme office would you prefer to work from?", ["San Francisco", "New York"]),
              _radio("Are you willing to travel?", ["Yes", "No"]),
              _radio("Are you willing to relocate?", ["Yes", "No"]),
              FormField("f9", "input", "text", "When can you start?")]
    got = {r.field.label: (r.action, r.option or r.value) for r in resolve(fields, Answers(ANS), "US", None)}
    assert got["What is your ancitipated graduation season?"] == ("fill", "Spring 2027")
    assert got["Which Acme office would you prefer to work from?"] == ("fill", "San Francisco")
    assert got["Are you willing to travel?"] == ("fill", "Yes")
    assert got["Are you willing to relocate?"] == ("fill", "Yes")
    assert got["When can you start?"] == ("fill", "June 2027")


def test_unconfirmed_preferences_are_never_used():
    data = {"known": {"travel": {"value": "yes", "status": "unconfirmed"},
                      "preferred_locations": {"value": "California", "status": "unconfirmed"}}}
    fields = [_radio("Are you willing to travel?", ["Yes", "No"]),
              _radio("Which office would you prefer?", ["San Francisco", "New York"])]
    assert [r.action for r in resolve(fields, Answers(data), "US", None)] == ["needs_human", "needs_human"]


def test_sensitive_questions_stay_with_the_human_even_with_saved_answers():
    f = _radio("Will you now or in the future require visa sponsorship?", ["Yes", "No"])
    (r,) = resolve([f], Answers(ANS), "US", None)
    assert r.action == "human_at_submit" and r.option is None


@pytest.mark.parametrize("row,expected", [
    ({"result": "filled", "verified": True, "action": "fill"}, "AUTO_FILLED_VERIFIED"),
    ({"result": "already_correct_by_tool", "verified": True}, "AUTO_FILLED_VERIFIED"),
    ({"result": "kept_existing_value", "action": "fill"}, "MANUAL_FILLED"),
    ({"result": "already_correct", "action": "fill", "verified": True}, "MANUAL_FILLED"),
    ({"result": "manual"}, "MANUAL_FILLED"),
    ({"result": "manual_review", "action": "human_at_submit", "kind": "sensitive", "required": True},
     "POLICY_REVIEW"),
    ({"result": "manual_review", "action": "needs_human", "kind": "free_text", "key": "motivation_company",
      "required": True}, "POLICY_REVIEW"),
    ({"result": "unsupported", "action": "needs_human", "required": True}, "UNSUPPORTED_CONTROL"),
    ({"result": "not_answered", "action": "skip", "kind": "unknown", "required": False}, "OPTIONAL_SKIPPED"),
    ({"result": "manual_review", "action": "needs_human", "kind": "standard", "key": "graduation_date",
      "required": True, "reason": "saved answer matches no single option"}, "MATCH_FAILED"),
    ({"result": "manual_review", "action": "needs_human", "kind": "known", "key": "travel", "required": True,
      "reason": "no confirmed answer for travel"}, "MISSING_PROFILE"),
    ({"result": "manual_review", "action": "needs_human", "kind": "unknown", "key": None, "required": True,
      "reason": "no confirmed answer for this question"}, "MATCH_FAILED"),
])
def test_report_categories(row, expected):
    assert category(row) == expected


def test_coverage_excludes_manual_values():
    rows = [{"result": "filled", "verified": True}, {"result": "manual"},
            {"result": "manual_review", "action": "human_at_submit", "kind": "sensitive", "required": True},
            {"result": "not_answered", "action": "skip", "required": False}]
    s = summarize(rows)
    assert s["auto_filled_verified"] == 1 and s["counts"]["MANUAL_FILLED"] == 1
    assert s["coverage_all_fields"] == 0.25 and s["coverage_fillable_fields"] == 0.5


def test_profile_form_imports_travel_and_locations():
    from job_agent.profile_form import import_profile
    md = ("```yaml\navailability:\n  travel: {value: 'yes', confirm: true}\n"
          "  preferred_locations: {value: 'California, Boston, Seattle', confirm: true}\n"
          "  open_to_other_locations: {value: 'yes', confirm: false}\n```\n"
          "```yaml\nidentity:\n  graduation_season: {value: 'Spring 2027', confirm: true}\n```\n")
    d, changes = import_profile({}, md)
    assert d["known"]["travel"]["status"] == "user_confirmed"
    assert d["known"]["preferred_locations"]["value"] == "California, Boston, Seattle"
    assert d["identity"]["graduation_season"]["value"] == "Spring 2027"
    assert "open_to_other_locations" not in d["known"]                 # unconfirmed and new: not stored
    a = Answers(d)
    assert a.get("office_preference", "US")[0] == "California, Boston, Seattle"


def test_current_age_is_a_policy_question():
    # live finding 2026-12-14: Acme's diversity survey asks "What is your current age?"
    assert classify_field(_radio("What is your current age?", ["18-24", "25-34"])) == ("sensitive", "age")


def test_audit_remembers_what_was_actually_typed():
    from job_agent.answers import Resolution
    from job_agent.ats.engine import _same_value, _typed_value
    gpa = Resolution(FormField("f1", "input", "number", "What is your GPA?"), "known", "gpa", "fill", "3.95/4.0")
    assert _typed_value(gpa) == "3.95" and _same_value("3.95", _typed_value(gpa))   # not "manual"
    opt = Resolution(_radio("Office?", ["San Francisco office"]), "known", "office_preference", "fill",
                     "California", option="San Francisco office")
    assert _typed_value(opt) == "San Francisco office"


def test_minimized_review_window_is_restored_and_maximized():
    from job_agent.ats.engine import ApplicationEngine
    calls = []

    class _CDP:
        def send(self, method, params=None):
            calls.append((method, (params or {}).get("bounds", {}).get("windowState")))
            if method == "Browser.getWindowForTarget":
                return {"windowId": 1}
            if method == "Browser.getWindowBounds":
                return {"bounds": {"windowState": "minimized"}}
            return {}

        def detach(self):
            calls.append(("detach", None))

    class _Page:
        context = type("C", (), {"new_cdp_session": lambda self, p: _CDP()})()

        def bring_to_front(self):
            calls.append(("front", None))
    ApplicationEngine._front(_Page())
    assert ("Browser.setWindowBounds", "normal") in calls and ("Browser.setWindowBounds", "maximized") in calls
    assert not any(m.startswith("Input.") or m.startswith("Runtime.") for m, _ in calls)   # window only, page untouched


# ------------------------------------------------------------------ AI drafts for open questions (DraftProvider)
def _draft_reg(held=()):
    from job_agent.facts import FactRegistry
    from job_agent.models import Fact
    facts = [Fact(id="exp.a", kind="experience", status="approved_master", source="t", text="Acme"),
             Fact(id="exp.a.b1", kind="bullet", status="approved_master", source="t", parent="exp.a",
                  text="Built reporting APIs for 50 users."),
             Fact(id="exp.a.b2", kind="bullet", status="approved_master", source="t", parent="exp.a",
                  text="Load-tested 50,000 requests.")]
    return FactRegistry(facts, "", {h: "on hold" for h in held})


class _FakeDrafter:
    def __init__(self, answer="I like building reporting APIs.", fids=("exp.a.b1",), fail=None):
        self.calls, self.answer, self.fids, self.fail = [], answer, list(fids), fail

    def draft(self, question, employer, title, jd_text, reg, stories):
        from job_agent.drafts import Draft
        self.calls.append(question)
        if self.fail:
            from job_agent.engines.base import EngineError
            raise EngineError(self.fail, "no")
        return Draft(question, self.answer, self.fids, [], "draft")


def test_saved_draft_is_reused_without_a_model_call(tmp_path):
    import json
    from job_agent.drafts import DraftProvider
    (tmp_path / "drafts.json").write_text(json.dumps([
        {"question": "Why Acme?", "answer": "Saved draft.", "fact_ids": ["exp.a.b1"], "story_ids": [],
         "status": "draft"},
        {"question": "Approved one", "answer": "Mine.", "fact_ids": ["exp.a.b1"], "story_ids": [],
         "status": "approved"}]), encoding="utf-8")
    fake = _FakeDrafter()
    prov = DraftProvider(tmp_path, _draft_reg(), "Acme", "SWE", "jd", [], make_drafter=lambda: fake)
    assert prov(["Why Acme?", "Approved one"]) == {"Why Acme?": "Saved draft."}
    assert fake.calls == []                        # approved answers are filled by the normal path, not as drafts


def test_draft_citing_a_held_fact_is_regenerated(tmp_path):
    import json
    from job_agent.drafts import DraftProvider
    (tmp_path / "drafts.json").write_text(json.dumps([
        {"question": "Why Acme?", "answer": "I load-tested 50,000 requests.", "fact_ids": ["exp.a.b2"],
         "story_ids": [], "status": "draft"}]), encoding="utf-8")
    fake, events = _FakeDrafter(), []
    prov = DraftProvider(tmp_path, _draft_reg(held=["exp.a.b2"]), "Acme", "SWE", "jd", [],
                         make_drafter=lambda: fake, on_call=events.append)
    assert prov(["Why Acme?"]) == {"Why Acme?": "I like building reporting APIs."}
    assert fake.calls == ["Why Acme?"] and events == ["codex:ok"]
    saved = json.loads((tmp_path / "drafts.json").read_text(encoding="utf-8"))
    assert [d["answer"] for d in saved] == ["I like building reporting APIs."]


def test_no_budget_means_saved_drafts_only_and_engine_errors_stop_asking(tmp_path):
    from job_agent.drafts import DraftProvider
    assert DraftProvider(tmp_path, _draft_reg(), "Acme", "SWE", "jd", [], make_drafter=lambda: None)(["Q1"]) == {}
    fake, events = _FakeDrafter(fail="BUDGET_EXHAUSTED"), []
    prov = DraftProvider(tmp_path, _draft_reg(), "Acme", "SWE", "jd", [], make_drafter=lambda: fake,
                         on_call=events.append)
    assert prov(["Q1", "Q2"]) == {} and fake.calls == ["Q1"] and events == ["codex:BUDGET_EXHAUSTED"]


def test_rejected_draft_is_never_offered(tmp_path):
    from job_agent.drafts import DraftProvider
    from job_agent.drafts import Draft

    class Rej(_FakeDrafter):
        def draft(self, question, *a):
            return Draft(question, "bad", [], [], "rejected", ["no evidence cited"])
    assert DraftProvider(tmp_path, _draft_reg(), "Acme", "SWE", "jd", [], make_drafter=lambda: Rej())(["Q"]) == {}

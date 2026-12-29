"""Phase 2: browser-free form preview from the official Greenhouse API, plus the classifier gaps it exposed.

Live finding 2026-12-14 (a Greenhouse board, read-only API): a 2,466-option school list was treated as a
demographic question (one school name matched the affinity-group option pattern), the degree select ("Master's")
and the season-style graduation select ("Spring/Summer 2027") were left open although the confirmed profile answers
them, and a "Notice at Collection" acknowledgement was not recognized as a legal item. Synthetic data only.
"""
from __future__ import annotations

import json

import pytest

import job_agent.cli  # noqa: F401  (import order: cli before cli_apply)
from job_agent.answers import Answers, FormField, classify_field, degree_option, resolve
from job_agent.form_preview import (PREVIEW_FILE, build_preview, greenhouse_api_url, greenhouse_fields,
                                    open_questions, save_preview, summarize)

ANS = {
    "identity": {"first_name": {"value": "Alex", "status": "user_confirmed"},
                 "email": {"value": "alex@example.com", "status": "user_confirmed"},
                 "school": {"value": "Example State University", "status": "user_confirmed"},
                 "degree": {"value": "M.S. Computer Science", "status": "user_confirmed"},
                 "graduation_date": {"value": "May 2027", "status": "user_confirmed"}},
    "sponsorship": {"US": {"value": "yes", "status": "user_confirmed"}},
}


def _sel(label, opts, required=True):
    return FormField("s", "select", "select-one", label, required=required,
                     options=[{"label": o, "idx": str(i)} for i, o in enumerate(opts)])


GH = {
    "questions": [
        {"required": True, "label": "First Name", "fields": [{"name": "first_name", "type": "input_text"}]},
        {"required": True, "label": "Email", "fields": [{"name": "email", "type": "input_text"}]},
        {"required": True, "label": "Resume/CV", "fields": [{"name": "resume", "type": "input_file"},
                                                            {"name": "resume_text", "type": "textarea"}]},
        {"required": True, "label": "Please provide a recent transcript",
         "fields": [{"name": "q1", "type": "input_file"}]},
        {"required": True, "label": "Why do you want to work at Examplecorp?",
         "fields": [{"name": "q2", "type": "textarea"}]},
        {"required": True, "label": "Will you require sponsorship for work authorization in the future?",
         "fields": [{"name": "q3", "type": "multi_value_single_select",
                     "values": [{"label": "Yes", "value": 1}, {"label": "No", "value": 0}]}]},
        {"required": False, "label": "hidden", "fields": [{"name": "h", "type": "input_hidden"}]},
    ],
    "location_questions": [{"required": True, "label": "Location", "fields": [{"name": "loc", "type": "input_text"}]}],
    "demographic_questions": {"questions": [{"label": "Gender", "required": False,
                                             "answer_options": [{"id": 1, "label": "Decline"}]}]},
}


def test_greenhouse_api_url():
    assert greenhouse_api_url("https://job-boards.greenhouse.io/acme/jobs/123") == \
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs/123?questions=true"
    assert greenhouse_api_url("https://jobs.lever.co/acme/1234") is None
    assert greenhouse_api_url("https://evil.example/acme/jobs/123") is None


def test_fields_one_per_question_file_first_hidden_dropped_demographic_last():
    pairs = greenhouse_fields(GH)
    labels = [f.label for f, _ in pairs]
    assert "hidden" not in labels
    resume = next(f for f, _ in pairs if f.label == "Resume/CV")
    assert resume.type == "file"
    assert pairs[-1][1] == "demographic" and [g for _, g in pairs].count("location") == 1


def test_preview_actions_and_no_values(tmp_path):
    rows = build_preview(GH, Answers(ANS), "US", tmp_path / "r.pdf", "Examplecorp")
    act = {r.label: r.action for r in rows}
    assert act["First Name"] == "fill" and act["Resume/CV"] == "upload"
    assert act["Please provide a recent transcript"] == "needs_human"
    assert act["Will you require sponsorship for work authorization in the future?"] == "human_at_submit"
    s = summarize(rows)
    assert "Please provide a recent transcript" in s["required_open"]
    assert s["draftable"] == ["Why do you want to work at Examplecorp?"]
    p = save_preview(tmp_path, "https://boards-api.greenhouse.io/x", rows, "2026-12-14T00:00:00Z")
    text = p.read_text(encoding="utf-8")
    assert "alex@example.com" not in text and "Alex" not in text      # labels and actions only, never values


def test_open_questions_prefers_review_then_preview(tmp_path):
    assert open_questions(tmp_path) == ([], "")
    (tmp_path / PREVIEW_FILE).write_text(json.dumps({"fields": [
        {"label": "Why us?", "action": "needs_human", "key": "motivation_company", "type": "text"},
        {"label": "Phone", "action": "fill", "key": "phone", "type": "text"}]}), encoding="utf-8")
    assert open_questions(tmp_path) == (["Why us?"], PREVIEW_FILE)
    (tmp_path / "review.json").write_text(json.dumps({"fields": [
        {"label": "Tell us more", "action": "needs_human", "key": None, "type": "textarea"}]}), encoding="utf-8")
    assert open_questions(tmp_path) == (["Tell us more"], "review.json")


def test_long_school_list_is_not_demographic():
    schools = [f"School {i}" for i in range(500)] + ["Example Hispanic-Serving College", "Women's College X",
                                                     "Example State University"]
    f = _sel("Please select your current school from the list below:", schools)
    assert classify_field(f) == ("standard", "school")
    (r,) = resolve([f], Answers(ANS), "US", None)
    assert (r.action, r.option) == ("fill", "Example State University")


def test_short_affinity_list_is_still_demographic():
    f = _sel("Are you a member of any of these organizations?", ["SHPE", "NSBE", "Women in Tech", "None"])
    assert classify_field(f) == ("sensitive", "demographic")


@pytest.mark.parametrize("value,opts,expected", [
    ("M.S. Computer Science", ["Bachelor’s", "Master’s", "PhD", "Postdoc"], "Master’s"),
    ("Master of Science in Computer Science", ["BS", "MS", "PhD"], "MS"),
    ("B.S. Mathematics", ["Bachelor’s", "Master’s", "PhD"], "Bachelor’s"),
    ("Ph.D. Physics", ["Bachelor’s", "Master’s", "PhD"], "PhD"),
    ("M.S. Computer Science", ["Bachelor’s", "Master’s (MS)", "Master’s (MEng)"], None),   # ambiguous: no guess
    ("Certificate", ["Bachelor’s", "Master’s"], None),
])
def test_degree_option(value, opts, expected):
    assert degree_option(value, [{"label": o, "idx": str(i)} for i, o in enumerate(opts)]) == expected


def test_degree_select_resolves_to_the_level():
    f = _sel("What degree are you currently pursuing?", ["Bachelor’s", "Master’s", "PhD", "Postdoc"])
    (r,) = resolve([f], Answers(ANS), "US", None)
    assert (r.action, r.option) == ("fill", "Master’s")


def test_season_style_graduation_date_select():
    opts = ["Fall 2026", "Winter 2027", "Spring/Summer 2027", "Fall 2027"]
    f = _sel("What is your expected graduation date?", opts)
    (r,) = resolve([f], Answers(ANS), "US", None)
    assert (r.action, r.option) == ("fill", "Spring/Summer 2027")
    d = json.loads(json.dumps(ANS))
    d["identity"]["graduation_season"] = {"value": "Fall 2027", "status": "user_confirmed"}
    (r,) = resolve([f], Answers(d), "US", None)                      # a confirmed season wins over the month
    assert r.option == "Fall 2027"


def test_december_graduation_is_not_guessed():
    d = json.loads(json.dumps(ANS))
    d["identity"]["graduation_date"] = {"value": "December 2027", "status": "user_confirmed"}
    f = _sel("What is your expected graduation date?", ["Fall 2027", "Winter 2027", "Spring/Summer 2028"])
    (r,) = resolve([f], Answers(d), "US", None)
    assert r.action == "needs_human"


def test_notice_at_collection_is_a_legal_acknowledgement():
    f = FormField("c", "checkbox_group", "checkbox",
                  "Review our Notice at Collection to learn how we will process your personal data.",
                  required=True, options=[{"label": "Acknowledge/Confirm", "idx": "1"}])
    assert classify_field(f) == ("sensitive", "legal_attestation")
    (r,) = resolve([f], Answers(ANS), "US", None)
    assert r.action == "human_at_submit"


def test_cli_form_preview_and_draft_answers_fallback(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from job_agent import cli_profile
    from job_agent.cli import app
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "manifest.json").write_text(json.dumps({
        "employer": "Examplecorp", "title": "Engineer", "country": "US",
        "official_url": "https://job-boards.greenhouse.io/acme/jobs/123", "pdf_path": str(tmp_path / "r.pdf")}),
        encoding="utf-8")

    class Http:
        urls = []

        def get_json(self, url, day=None):
            self.urls.append(url)
            return GH

    monkeypatch.setattr(cli_profile, "package_dir", lambda cfg, jid: pkg)
    monkeypatch.setattr(cli_profile, "answers_for", lambda cfg, jid=None: Answers(ANS))
    monkeypatch.setattr("job_agent.sources.registry.make_http", lambda cfg: Http())
    r = CliRunner().invoke(app, ["form-preview", "--job-id", "j1"])
    assert r.exit_code == 0, r.output
    assert Http.urls == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/123?questions=true"]
    assert "REQUIRED, needs you: Please provide a recent transcript" in r.output
    assert "draft-answers --job-id j1" in r.output
    assert "alex@example.com" not in r.output
    assert (pkg / PREVIEW_FILE).is_file()


def test_draft_answers_without_any_form_source_exits(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from job_agent import cli_profile
    from job_agent.cli import app
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli_profile, "package_dir", lambda cfg, jid: tmp_path)
    r = CliRunner().invoke(app, ["draft-answers", "--job-id", "j1"])
    assert r.exit_code == 2 and "form-preview" in r.output


def test_citizenship_options_make_a_neutral_label_sensitive():
    f = FormField("x", "checkbox_group", "checkbox",
                  "If you selected a response to the prior question other than none of the above, please confirm "
                  "whether any of the following also applies to you.", required=True,
                  options=[{"label": o, "idx": str(i)} for i, o in enumerate(
                      ["U.S. citizen", "U.S. permanent resident (Green Card holder)",
                       "Individual granted asylum in the U.S.", "None of these apply to me"])])
    assert classify_field(f) == ("sensitive", "citizenship")
    (r,) = resolve([f], Answers(ANS), "US", None)
    assert r.action == "human_at_submit"

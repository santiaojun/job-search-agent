"""Phase 3: Playwright application engine against synthetic local ATS pages (no internet).

Requires an installed Chrome (Playwright channel). Skipped automatically if it cannot launch.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ats_server import FixtureServer
from job_agent.answers import Answers, FormField, classify_field, match_option, resolve, write_template
from job_agent.ats.adapters import adapter_for
from job_agent.ats.engine import ApplicationEngine, BrowserSession, JobContext, host_allowed

pytestmark = pytest.mark.browser

ANS = {
    "identity": {"first_name": {"value": "Alex", "status": "user_confirmed"},
                 "last_name": {"value": "Example", "status": "user_confirmed"},
                 "email": {"value": "alex@example.com", "status": "from_master"},
                 "phone": {"value": "+1 555 0100", "status": "user_confirmed"},
                 "linkedin": {"value": "https://www.linkedin.com/in/example", "status": "from_master"},
                 "github": {"value": "https://github.com/example", "status": "from_master"},
                 "current_company": {"value": "Example University", "status": "unconfirmed"}},
    "work_authorization": {"US": {"value": "Yes", "status": "user_confirmed"},
                           "DE": {"value": None, "status": "unconfirmed"}},
    "sponsorship": {"US": {"value": "Yes", "status": "user_confirmed"}},
    "known": {"start_date": {"value": "2027-06-01", "status": "user_confirmed"},
              "relocation": {"value": "Yes", "status": "user_confirmed"},
              "how_heard": {"value": "Company job board", "status": "user_confirmed"}},
    "demographics": {"policy": {"value": "decline", "status": "user_confirmed"}},
}


@pytest.fixture(scope="module")
def server():
    with FixtureServer() as s:
        yield s


@pytest.fixture(scope="module")
def pdf(tmp_path_factory) -> Path:
    p = tmp_path_factory.mktemp("pdf") / "resume.pdf"
    p.write_bytes(b"%PDF-1.4\n% synthetic test file\n%%EOF\n")
    return p


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    s = BrowserSession(tmp_path_factory.mktemp("profiles"), channel="chrome", headless=True)
    try:
        s.__enter__()
        ctx = s.context("probe")
        ctx.close()
    except Exception as exc:                                       # noqa: BLE001
        pytest.skip(f"Chrome via Playwright not available: {exc}")
    yield s
    s.__exit__(None, None, None)


def _job(server, path, pdf, title, country="US", adapter=None, hosts=("127.0.0.1",)):
    return JobContext(job_id="jtest", url=server.url(path), employer="Example Robotics", title=title, country=country,
                      resume_pdf=pdf, allowed_hosts=list(hosts), adapter=adapter)


def _engine(session, tmp_path, answers=None):
    return ApplicationEngine(session, answers or Answers(ANS), tmp_path / "pkg")


# ------------------------------------------------------------------ pure logic (no browser)
def test_field_classification():
    f = lambda label, **k: FormField(idx="x", tag=k.get("tag", "input"), type=k.get("type", "text"), label=label,
                                     name=k.get("name", ""))
    assert classify_field(f("Are you legally authorized to work in the United States?")) == \
        ("sensitive", "work_authorization")
    assert classify_field(f("Will you now or in the future require sponsorship?")) == ("sensitive", "sponsorship")
    assert classify_field(f("Gender")) == ("sensitive", "demographic")
    assert classify_field(f("Salary expectations")) == ("sensitive", "salary")
    assert classify_field(f("First Name *")) == ("standard", "first_name")
    assert classify_field(f("Resume/CV", type="file")) == ("file", "resume")
    assert classify_field(f("Cover Letter", type="file")) == ("file", "cover_letter")
    assert classify_field(f("Why us?", tag="textarea", type="textarea")) == ("free_text", None)
    assert classify_field(f("I agree to the privacy policy", type="checkbox")) == ("sensitive", "legal_attestation")


def test_option_matching_is_unambiguous_or_none():
    opts = [{"label": "Select..."}, {"label": "Yes"}, {"label": "No"}]
    assert match_option("Yes", opts) == "Yes" and match_option("no", opts) == "No"
    eeo = [{"label": "Male"}, {"label": "Female"}, {"label": "Decline To Self Identify"}]
    assert match_option("decline", eeo) == "Decline To Self Identify"
    assert match_option("maybe", opts) is None


def test_unconfirmed_answers_never_used():
    fields = [FormField("a", "select", "select-one", "Are you authorized to work in Germany? *", required=True,
                        options=[{"label": "Yes", "idx": "1"}, {"label": "No", "idx": "0"}])]
    r = resolve(fields, Answers(ANS), "DE", None)[0]
    assert r.action == "human_at_submit" and r.value is None and r.suggested is None
    # AGENTS.md hard rule: even a confirmed eligibility answer is never typed in by the tool; the human answers
    # it in the visible window, and the saved answer is only shown to them as a hint
    # a question naming Germany never shows the US answer, even on a US job
    r = resolve(fields, Answers(ANS), "US", None)[0]
    assert r.action == "human_at_submit" and r.suggested is None
    us = [FormField("a", "select", "select-one", "Are you legally authorized to work in the United States? *",
                    required=True, options=[{"label": "Yes", "idx": "1"}, {"label": "No", "idx": "0"}])]
    r = resolve(us, Answers(ANS), "US", None)[0]
    assert r.action == "human_at_submit" and r.option is None and r.value is None and str(r.suggested).lower() == "yes"


def test_answers_template_prefills_only_master_links(tmp_path):
    p = tmp_path / "answers.yaml"
    assert write_template(p, ["mailto:a@example.com", "https://github.com/x", "tel:+1"])
    a = Answers.load(p)
    assert a.get("email", "US")[0] == "a@example.com" and a.get("phone", "US")[0] is None
    assert a.get("work_authorization", "US")[0] is None
    assert not write_template(p, [])                       # never overwrites user edits


def test_host_allowlist():
    gh = adapter_for("https://job-boards.greenhouse.io/x/jobs/1")
    assert gh.name == "greenhouse" and host_allowed("https://job-boards.greenhouse.io/x/jobs/1", gh, [])
    gen = adapter_for("https://careers.example.org/jobs/1")
    assert gen.name == "generic"
    assert not host_allowed("https://careers.example.org/jobs/1", gen, [])
    assert host_allowed("https://careers.example.org/jobs/1", gen, ["example.org"])
    assert not host_allowed("http://careers.example.org/jobs/1", gen, ["example.org"])     # plain http off-localhost
    assert adapter_for("https://acme.wd5.myworkdayjobs.com/en-US/x/job/1").name == "workday"
    assert adapter_for("https://jobs.lever.co/x/1").application_url("https://jobs.lever.co/x/1") == \
        "https://jobs.lever.co/x/1/apply"


# ------------------------------------------------------------------ browser tests
def test_greenhouse_prefill_form_ready(server, session, pdf, tmp_path):
    res = _engine(session, tmp_path).prefill(_job(server, "greenhouse/example/jobs/1", pdf,
                                                  "Software Engineer, New Grad", adapter="greenhouse"))
    assert res.status == "FORM_READY", res.reasons
    by = {f["label"]: f for f in res.fields}
    assert by["First Name *"]["value"] == "Alex" and by["First Name *"]["verified"]
    assert by["Resume/CV *"]["action"] == "upload" and by["Resume/CV *"]["verified"]
    auth = next(f for f in res.fields if f["key"] == "work_authorization")
    assert auth["action"] == "human_at_submit" and auth["option"] is None and auth["verified"] is None
    assert str(auth["saved_answer_hint"]).lower() == "yes"
    assert any(r.startswith("YOU_MUST_AT_SUBMIT") and "authorized" in r.lower() for r in res.reasons)
    gender = next(f for f in res.fields if f["label"] == "Gender")
    assert gender["action"] == "skip" and gender["option"] is None              # demographics never answered
    review = json.loads(res.review_path.read_text(encoding="utf-8"))
    assert review["submit_buttons_seen_not_clicked"] == ["Submit Application"]
    assert any("invisible CAPTCHA" in r for r in res.reasons)
    assert len(res.screenshots) == 2 and all(Path(s).is_file() for s in res.screenshots)
    assert server.posts == []                                   # nothing was submitted


def test_lever_unconfirmed_country_auth_needs_human(server, session, pdf, tmp_path):
    res = _engine(session, tmp_path).prefill(_job(server, "lever/example/abc", pdf, "Junior Cloud Engineer", "DE",
                                                  adapter="lever"))
    # the eligibility question is the human's at submit time (no saved answer is needed for that)
    assert res.status == "FORM_READY", res.reasons
    assert any(r.startswith("YOU_MUST_AT_SUBMIT") and "Germany" in r for r in res.reasons)
    assert any(r.startswith("YOU_MUST_AT_SUBMIT") for r in res.reasons)        # consent box is the human's
    by = {f["name"]: f for f in res.fields}
    assert by["name"]["value"] == "Alex Example" and by["resume"]["verified"]
    assert by["org"]["action"] == "skip"                                       # unconfirmed optional answer
    assert server.posts == []


def test_ashby_free_text_and_custom_widget(server, session, pdf, tmp_path):
    res = _engine(session, tmp_path).prefill(_job(server, "ashby/example/uuid", pdf,
                                                  "AI Application Engineer (New Grad)", "JP", adapter="ashby"))
    assert res.status == "NEEDS_HUMAN"
    assert any("Why do you want to join" in r for r in res.reasons)
    # confirmed answers are filled even while a required question is open; the open ones are left to the human
    by = {f["label"]: f for f in res.fields}
    assert by["Email*"]["verified"] and by["Resume*"]["verified"]
    assert not any("submit" in p for p in server.posts)                    # form-state saves only, no submission
    assert "autofill" not in {f["name"] for f in res.fields}          # largest form container, not the autofill pane
    assert by["Preferred First & Last Name"]["key"] == "preferred_full_name"  # not the surname
    assert by["Preferred First & Last Name"]["required"]                      # required marked on the label only
    assert by["Name pronounciation"]["kind"] != "sensitive"                   # pronunciation is not pronouns
    assert by["Name pronounciation"]["action"] == "needs_human"               # and not the full name
    assert by["Which office do you prefer?"]["required"]
    groups = [f for f in res.fields if f["label"].startswith("Are you a member")]
    assert len(groups) == 1                                                    # one question, two checkboxes
    assert next(f for f in res.fields if f["key"] == "relocation")["verified"]
    assert next(f for f in res.fields if f["type"] == "combobox")["action"] == "skip"
    # the Diversity Survey is a second form container: detected, always the human's, nothing selected
    survey = [f for f in res.fields if f["label"] in ("What is your gender identity?",
                                                      "Which ethnicity(ies) do you identify with?")]
    assert len(survey) == 2, [f["label"] for f in res.fields]
    assert all(f["kind"] == "sensitive" and f["category"] == "POLICY_REVIEW" and f["action"] == "skip" for f in survey)
    # the user answers the free-text question per job; the rerun becomes FORM_READY
    ov = Answers(ANS, {"Why do you want to join Example Robotics?*": "Synthetic answer written by the user.",
                       "Preferred First & Last Name": "Alex Example", "Name pronounciation": "AL-ex",
                       "Which office do you prefer?": "No preference"})
    res2 = _engine(session, tmp_path, ov).prefill(_job(server, "ashby/example/uuid", pdf,
                                                       "AI Application Engineer (New Grad)", "JP", adapter="ashby"))
    assert res2.status == "FORM_READY", res2.reasons
    assert next(f for f in res2.fields if f["name"] == "_systemfield_resume")["verified"]      # hidden file input


def test_ashby_form_rendered_after_load_is_filled_and_read_back(server, session, pdf, tmp_path):
    # live finding 2026-12-14: React renders Ashby's questions after load; detection must wait for them
    res = _engine(session, tmp_path).prefill(_job(server, "ashby_dynamic/x", pdf, "AI Application Engineer (New Grad)",
                                                  "JP", adapter="ashby"))
    by = {f["name"]: f for f in res.fields}
    assert by["_systemfield_name"]["result"] == "filled" and by["_systemfield_name"]["verified"]
    assert by["_systemfield_email"]["result"] == "filled"
    assert by["_systemfield_resume"]["result"] == "filled" and by["_systemfield_resume"]["value"] == pdf.name
    assert res.status == "FORM_READY", res.reasons


def test_reopened_form_keeps_values_already_present(server, session, pdf, tmp_path):
    # browser reopened on a form that already holds values (typed by the human or restored by the site)
    res = _engine(session, tmp_path).prefill(_job(server, "ashby_dynamic/x?prefill=1", pdf,
                                                  "AI Application Engineer (New Grad)", "JP", adapter="ashby"))
    by = {f["name"]: f for f in res.fields}
    assert by["_systemfield_name"]["result"] == "already_correct" and by["_systemfield_name"]["verified"]
    assert by["_systemfield_email"]["result"] == "kept_existing_value"          # never overwritten
    assert any(r.startswith("KEPT_EXISTING_VALUE") and "Email" in r for r in res.reasons)


def test_number_input_gets_only_the_number(session, tmp_path):
    from job_agent.answers import Resolution
    with session.context("number-test") as ctx:
        page = ctx.new_page()
        page.set_content('<input id="g" type="number" data-ja="f1">')
        f = FormField(idx="f1", tag="input", type="number", label="What is your GPA?")
        eng = _engine(session, tmp_path)
        assert eng._fill(page, Resolution(f, "known", "gpa", "fill", "3.95/4.0")) is True
        assert page.locator("#g").input_value() == "3.95"


SCHOOL_TYPEAHEAD = """<div class="_fieldEntry"><label for="u">What University do you currently attend?</label>
<input id="u" data-ja="f1" role="combobox" aria-controls="lb" aria-autocomplete="list" placeholder="Start typing...">
<div id="lb" role="listbox"></div></div>
<script>
  const names = ["Riverside", "Northwestern", "Stanford", "University of British Columbia"];
  const u = document.getElementById("u"), lb = document.getElementById("lb");
  u.addEventListener("input", () => {
    const q = u.value.toLowerCase();
    lb.innerHTML = q ? names.filter(n => n.toLowerCase().includes(q))
      .map(n => '<div role="option">' + n + '</div>').join("") : "";
    lb.querySelectorAll('[role=option]').forEach(o => o.addEventListener("click", () => { u.value = o.innerText; lb.innerHTML = ""; }));
  });
</script>"""


@pytest.mark.parametrize("value,expected", [("Riverside University", "Riverside"),
                                            ("Riverside Illinois University", None)])
def test_school_typeahead_with_short_names(session, tmp_path, value, expected):
    # live finding 2026-12-14: Acme's school list says "Riverside"; "Riverside University" finds nothing
    from job_agent.answers import Resolution
    with session.context("school-test") as ctx:
        page = ctx.new_page()
        page.set_content(SCHOOL_TYPEAHEAD)
        f = FormField(idx="f1", tag="custom", type="combobox", label="What University do you currently attend?",
                      widget="custom")
        r = Resolution(f, "standard", "school", "fill", value)
        ok = _engine(session, tmp_path)._fill_custom(page, page.locator('[data-ja="f1"]'), r)
        assert ok is (expected is not None)
        assert page.locator("#u").input_value() == (expected or "")      # never a near-miss like Northwestern


def test_chrome_is_launched_with_its_sandbox(tmp_path):
    from job_agent.ats.engine import BrowserSession
    seen = {}

    class _Chromium:
        def launch_persistent_context(self, path, **kw):
            seen.update(kw)
            return "ctx"
    s = BrowserSession(tmp_path, "chrome", headless=True)
    s._pw = type("PW", (), {"chromium": _Chromium()})()
    assert s.context("site") == "ctx"
    assert seen["chromium_sandbox"] is True                  # no --no-sandbox flag from Playwright
    assert "--no-sandbox" not in seen.get("args", [])
    assert "--hide-crash-restore-bubble" in seen["args"]


def test_headed_window_follows_the_real_window_size(tmp_path):
    # live finding 2026-12-14: a fixed 1280x1000 viewport on a 1536x864 screen hid Ashby's Submit button below
    # the bottom of the monitor; headed windows must not emulate a viewport
    from job_agent.ats.engine import BrowserSession
    seen = {}

    class _Chromium:
        def launch_persistent_context(self, path, **kw):
            seen.update(kw)
            return "ctx"
    s = BrowserSession(tmp_path, "chrome", headless=False)
    s._pw = type("PW", (), {"chromium": _Chromium()})()
    s.context("site")
    assert seen.get("no_viewport") is True and "viewport" not in seen
    assert "--start-maximized" in seen["args"]


@pytest.mark.parametrize("inner,outer,avail,expected", [
    (1000, 775, 824, True),    # emulated 1280x1000 viewport on a 1536x864 screen: Submit unreachable (2026-12-14)
    (726, 600, 824, False),    # real window while being maximized: outerHeight lags for a moment (false alarm)
    (726, 822, 824, False),    # real maximized window
    (1000, 100, 824, False),   # minimized window
])
def test_viewport_warning_only_for_a_page_taller_than_the_screen(session, inner, outer, avail, expected):
    with session.context("viewport-probe") as ctx:
        page = ctx.new_page()
        page.set_content("<title>t</title><p>x</p>")
        page.evaluate("""([i, o, a]) => {
            Object.defineProperty(window, 'innerHeight', {get: () => i});
            Object.defineProperty(window, 'outerHeight', {get: () => o});
            Object.defineProperty(screen, 'availHeight', {get: () => a});
        }""", [inner, outer, avail])
        assert adapter_for("https://careers.example.org/jobs/1").probe(page).viewport_exceeds_window is expected


def test_open_questions_are_outlined_on_the_page(session):
    with session.context("highlight-test") as ctx:
        page = ctx.new_page()
        page.set_content('<div class="_fieldEntry"><label for="a">Why us?</label><textarea id="a" data-ja="f1">'
                         '</textarea></div><div class="_fieldEntry"><input id="b" data-ja="f2"></div>')
        fields = [FormField(idx="f1", tag="textarea", type="textarea", label="Why us?", required=True),
                  FormField(idx="f2", tag="input", type="text", label="Email")]
        rows = [{"label": "Why us?", "name": "", "action": "needs_human", "required": True, "kind": "free_text"},
                {"label": "Email", "name": "", "action": "fill", "required": True, "kind": "standard"}]
        ApplicationEngine._highlight(page, rows, fields)
        assert page.locator("[data-ja-todo]").count() == 1
        assert "solid" in page.evaluate("() => document.querySelector('[data-ja-todo]').style.outline")
        assert page.locator("#b").input_value() == "" and page.locator("#a").input_value() == ""   # visual only


def test_generic_salary_always_human(server, session, pdf, tmp_path):
    res = _engine(session, tmp_path).prefill(_job(server, "generic", pdf, "Backend Engineer", "NL"))
    assert res.adapter == "generic" and res.status == "FORM_READY", res.reasons
    assert any(r.startswith("YOU_MUST_AT_SUBMIT") and "Salary" in r for r in res.reasons)
    sal = next(f for f in res.fields if f["key"] == "salary")
    assert sal["action"] == "human_at_submit" and sal["value"] is None
    by = {f["label"]: f for f in res.fields}
    assert by["Given name (required)"]["value"] == "Alex" and by["Upload your CV (required)"]["verified"]


def test_workday_step_filled_navigation_never_clicked(server, session, pdf, tmp_path):
    res = _engine(session, tmp_path).prefill(_job(server, "workday", pdf, "Software Engineer", adapter="workday"))
    assert res.status == "NEEDS_HUMAN" and "RESUME_NOT_UPLOADED" in res.reasons     # resume is on a later step
    assert {f["label"]: f["value"] for f in res.fields}["First Name*"] == "Alex"


def test_workday_login_wall_stops(server, session, pdf, tmp_path):
    res = _engine(session, tmp_path).prefill(_job(server, "workday_login", pdf, "Software Engineer",
                                                  adapter="workday"))
    assert res.status == "NEEDS_HUMAN" and res.reasons[0].startswith("LOGIN_REQUIRED") and not res.fields


def test_visible_captcha_blocks(server, session, pdf, tmp_path):
    res = _engine(session, tmp_path).prefill(_job(server, "captcha", pdf, "Software Engineer, New Grad"))
    assert res.status == "BLOCKED" and res.reasons[0].startswith("CAPTCHA") and not res.fields


def test_closed_listing(server, session, pdf, tmp_path):
    res = _engine(session, tmp_path).prefill(_job(server, "closed", pdf, "Software Engineer, New Grad"))
    assert res.status == "CLOSED"


def test_page_mismatch_blocks(server, session, pdf, tmp_path):
    res = _engine(session, tmp_path).prefill(_job(server, "greenhouse", pdf, "Staff Data Scientist"))
    assert res.status == "BLOCKED" and res.reasons[0].startswith("PAGE_MISMATCH")


def test_host_not_allowed_and_redirect_off_allowlist(server, session, pdf, tmp_path):
    res = _engine(session, tmp_path).prefill(_job(server, "greenhouse", pdf, "Software Engineer, New Grad",
                                                  hosts=()))
    assert res.status == "BLOCKED" and res.reasons[0].startswith("HOST_NOT_ALLOWED")
    res = _engine(session, tmp_path).prefill(_job(server, "redirect-away", pdf, "Software Engineer, New Grad"))
    assert res.status == "BLOCKED" and res.reasons[0].startswith("REDIRECTED_OFF_ALLOWLIST")


def test_persistent_session_survives_restart(server, session):
    ctx = session.context("persist-test")
    page = ctx.new_page()
    page.goto(server.url("closed"))
    page.evaluate("() => localStorage.setItem('session_marker', 'kept')")
    ctx.close()
    ctx = session.context("persist-test")
    page = ctx.new_page()
    page.goto(server.url("closed"))
    assert page.evaluate("() => localStorage.getItem('session_marker')") == "kept"
    ctx.close()
    assert (session.profiles_dir / "persist-test").is_dir()


# ------------------------------------------------------------------ submit assist (test plays the human)
def _human_submits(page):
    page.locator("button[type=submit]").first.click()


def test_assist_confirmation_detected(server, session, pdf, tmp_path):
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse", pdf, "Software Engineer, New Grad", adapter="greenhouse")
    pre = eng.prefill(job)
    out = eng.assist_submit(job, pre.plan_hash, timeout_s=15, poll_s=0.2, human=_human_submits)
    assert out.outcome == "CONFIRMED" and "Thank you for applying" in out.evidence
    assert out.screenshot and Path(out.screenshot).is_file() and out.posts_seen >= 1


def test_assist_unknown_outcome(server, session, pdf, tmp_path):
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse/x?mode=unknown", pdf, "Software Engineer, New Grad", adapter="greenhouse")
    pre = eng.prefill(job)
    out = eng.assist_submit(job, pre.plan_hash, timeout_s=10, poll_s=0.2, human=_human_submits,
                            confirm_grace_s=1.0)
    assert out.outcome == "SUBMISSION_UNKNOWN"


def test_assist_validation_error_is_not_submitted(server, session, pdf, tmp_path):
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse/x?mode=error", pdf, "Software Engineer, New Grad", adapter="greenhouse")
    pre = eng.prefill(job)
    out = eng.assist_submit(job, pre.plan_hash, timeout_s=3, poll_s=0.2, human=_human_submits)
    # a submission request went out but the outcome is not confirmed: reserve, never retry blindly
    assert out.outcome == "SUBMISSION_UNKNOWN" and "still on screen" in out.evidence


def test_assist_no_human_action_times_out_not_submitted(server, session, pdf, tmp_path):
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse", pdf, "Software Engineer, New Grad", adapter="greenhouse")
    pre = eng.prefill(job)
    before = len(server.posts)
    out = eng.assist_submit(job, pre.plan_hash, timeout_s=1.5, poll_s=0.2)
    assert out.outcome == "NOT_SUBMITTED" and len(server.posts) == before       # engine never submits


def test_assist_refuses_changed_plan(server, session, pdf, tmp_path):
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse", pdf, "Software Engineer, New Grad", adapter="greenhouse")
    out = eng.assist_submit(job, "0" * 64, timeout_s=2, poll_s=0.2, human=_human_submits)
    assert out.outcome == "BLOCKED" and "APPROVAL_INVALID" in out.evidence


WIDGET_ANS = {**ANS,
              "identity": {**ANS["identity"],
                           "city": {"value": "San Jose, California", "status": "user_confirmed"},
                           "country_of_residence": {"value": "United States", "status": "user_confirmed"},
                           "state": {"value": "California", "status": "user_confirmed"}},
              "known": {**ANS["known"], "hybrid": {"value": "yes", "status": "user_confirmed"},
                        "remote": {"value": "yes", "status": "user_confirmed"}},
              "languages": {"japanese": {"value": "conversational", "status": "user_confirmed"}},
              "bank": [{"id": "next-role", "questions": ["What do you want in your next role?"],
                        "value": "Synthetic next-role answer.", "status": "user_confirmed",
                        "last_verified": "2026-12-09"}]}


def test_native_custom_radio_checkbox_widgets(server, session, pdf, tmp_path):
    posts_before = len(server.posts)
    res = _engine(session, tmp_path, Answers(WIDGET_ANS)).prefill(
        _job(server, "widgets/example", pdf, "Platform Engineer", "US", adapter="generic"))
    by = {f["label"].rstrip(" *"): f for f in res.fields}
    assert by["Country"]["option"] == "United States" and by["Country"]["verified"]
    assert by["Location (City)"]["option"] == "San Jose, California, United States" and by["Location (City)"]["verified"]
    assert by["Are you willing to relocate?"]["option"] == "Yes" and by["Are you willing to relocate?"]["verified"]
    assert by["Are you open to hybrid work?"]["option"] == "Yes" and by["Are you open to hybrid work?"]["verified"]
    assert by["I am open to remote work"]["verified"]
    assert by["What is your Japanese language proficiency?"]["option"] == "Conversational"
    assert by["What are you looking for in your next position?"]["verified"]
    # two plausible options for the saved state: nothing is guessed, the field is left for the human
    assert by["State"]["verified"] is False
    spon = by["Will you now or in the future require visa sponsorship to work in the United States?"]
    assert spon["action"] == "human_at_submit" and spon["verified"] is None
    assert res.status == "FORM_READY", res.reasons
    assert len(server.posts) == posts_before       # nothing submitted


# ------------------------------------------------------------------ several review tabs in ONE browser
def test_two_tabs_in_one_context_are_isolated_and_one_closing_leaves_the_other(server, session, pdf, tmp_path):
    from job_agent.cli_tabs import Tab, run_groups
    ctx = session.context("review_tabs_test")
    try:
        engs, tabs = {}, {}
        for jid in ("ja", "jb"):
            e = ApplicationEngine(session, Answers(ANS), tmp_path / jid, page_factory=ctx.new_page)
            job = _job(server, "greenhouse/example/jobs/1", pdf, "Software Engineer, New Grad", adapter="greenhouse")
            page, res, adapter, early = e.open_for_review(job)
            assert res.status == "FORM_READY", res.reasons
            assert e.resume_identity["disk_matches_package"] in (True, False)
            tabs[jid] = Tab(jid, {}, e, page, res, e.watcher(page, job, adapter, early, 20, 0.2), None)
            engs[jid] = e
        assert len([p for p in ctx.pages if not p.is_closed()]) >= 2
        assert (tmp_path / "ja" / "review.json").is_file() and (tmp_path / "jb" / "review.json").is_file()
        _human_submits(tabs["jb"].page)                          # the human submits tab B only
        tabs["ja"].page.close()                                   # ... and closes tab A
        finished = {}
        out = run_groups(["ja", "jb"], lambda j: tabs[j], lambda t: finished.update({t.job_id: t.outcome.outcome}),
                         lambda: 5, lambda a: a[0].page.wait_for_timeout(200), lambda t: None, lambda s: None)
        assert finished == {"ja": "NOT_SUBMITTED", "jb": "CONFIRMED"}
        assert not tabs["jb"].page.is_closed()                    # closing A never closed B
        assert not out["stopped"]
    finally:
        ctx.close()

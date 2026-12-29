"""Phase 2 task 3, browser part: CODEX_REVIEW_2 findings about the review window (R2-03, R2-04, R2-06, R2-07,
R2-09, R2-15). Synthetic pages on 127.0.0.1; nothing is ever submitted by the tool."""
from __future__ import annotations

import json

import pytest

from job_agent.answers import Answers, FormField, Resolution
from job_agent.ats.adapters import ASHBY, GREENHOUSE
from job_agent.ats.engine import RESUME_FILE, RESUME_RESULT, ApplicationEngine
from job_agent.util import sha256_file
from test_phase2_resume_replace import _drive, _new_pdf
from test_phase3_ats import ANS, _engine, _job, pdf, server, session  # noqa: F401  (fixtures)

pytestmark = pytest.mark.browser


def _page(session, server, path):  # noqa: F811
    ctx = session.context(f"r2-{path.split('/')[0]}")
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(server.url(path))
    return ctx, page


# R2-03: submit requests seen while the form was still being prefilled are not lost
def test_submit_request_during_prefill_is_kept_as_evidence(server, session, pdf, tmp_path):  # noqa: F811
    eng = _engine(session, tmp_path)
    job = _job(server, "ashby/example/uuid", pdf, "AI Application Engineer (New Grad)", "JP", adapter="ashby")
    ctx, page = _page(session, server, "ashby/example/uuid")
    try:
        out = eng._watch(page, job, ASHBY, 1.5, None, poll_s=0.2, early=[server.url("ashby/api/submit")])
    finally:
        ctx.close()
    assert out.outcome == "SUBMISSION_UNKNOWN" and out.posts_seen == 1          # never NOT_SUBMITTED


def test_tool_requests_during_prefill_are_not_evidence_while_the_form_is_there(server, session, pdf, tmp_path):  # noqa: F811
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse", pdf, "Software Engineer, New Grad", adapter="greenhouse")
    ctx, page = _page(session, server, "greenhouse")
    try:
        assert GREENHOUSE.detect_fields(page)                  # as after a prefill: the form is detected
        out = eng._watch(page, job, GREENHOUSE, 1.5, None, poll_s=0.2, early=[server.url("greenhouse/upload")])
    finally:
        ctx.close()
    assert out.outcome == "NOT_SUBMITTED"


# R2-04 + R2-15: confirmation text that appeared before any submit request never confirms while the form is open,
# and the evidence never carries URL query data
def test_confirmation_text_before_the_request_does_not_confirm(server, session, pdf, tmp_path):  # noqa: F811
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse", pdf, "Software Engineer, New Grad", adapter="greenhouse")

    def human(page):
        page.evaluate("""() => {
            const d = document.createElement('div'); d.textContent = 'Thank you for applying!';
            document.body.prepend(d);
            setTimeout(() => fetch('/greenhouse/save?applicant=12345&token=abc', {method: 'POST', body: 'x'}), 1200);
        }""")
    res = eng.prefill(job, hold=True, hold_timeout_s=4, poll_s=0.2, human=human)
    assert res.hold.outcome == "SUBMISSION_UNKNOWN", res.hold
    assert "applicant" not in res.hold.evidence and "token" not in res.hold.evidence
    assert "applicant" not in (res.hold.url or "")


# R2-06: in-window actions refuse a tab that left the job's form
def test_resume_replacement_refuses_after_navigation(server, session, pdf, tmp_path):  # noqa: F811
    new = _new_pdf(tmp_path)
    eng = ApplicationEngine(session, Answers(ANS), tmp_path / "pkg", answers_loader=lambda: Answers(ANS),
                            resume_loader=lambda: (new, sha256_file(new), "rev2"))
    job = _job(server, "ashby/example/uuid", pdf, "AI Application Engineer (New Grad)", "JP", adapter="ashby")
    t = _drive(eng, [(RESUME_FILE, RESUME_RESULT)], sha256_file(new))
    res = eng.prefill(job, hold=True, hold_timeout_s=30, poll_s=0.2,
                      human=lambda page: page.goto(server.url("greenhouse")))     # another job's form
    t.join()
    out = json.loads((eng.out_dir / RESUME_RESULT).read_text(encoding="utf-8"))
    assert not out["replaced"] and "navigated away" in out["reason"]
    assert res.hold.outcome == "NOT_SUBMITTED"


# R2-07: a replacement is pinned to the PDF that was prepared when it was requested
def test_resume_replacement_is_pinned_to_the_requested_pdf(server, session, pdf, tmp_path):  # noqa: F811
    import threading
    import time
    from job_agent.ats.engine import CANCEL_FILE
    new = _new_pdf(tmp_path)
    eng = ApplicationEngine(session, Answers(ANS), tmp_path / "pkg", answers_loader=lambda: Answers(ANS),
                            resume_loader=lambda: (new, sha256_file(new), "rev2"))
    job = _job(server, "ashby/example/uuid", pdf, "AI Application Engineer (New Grad)", "JP", adapter="ashby")

    def cli():
        time.sleep(1.0)
        (eng.out_dir / RESUME_FILE).write_text(json.dumps({"pdf_sha256": "f" * 64}), encoding="utf-8")
        for _ in range(200):
            if (eng.out_dir / RESUME_RESULT).is_file():
                break
            time.sleep(0.1)
        (eng.out_dir / CANCEL_FILE).write_text("x", encoding="utf-8")
    t = threading.Thread(target=cli)
    t.start()
    eng.prefill(job, hold=True, hold_timeout_s=30, poll_s=0.2)
    t.join()
    out = json.loads((eng.out_dir / RESUME_RESULT).read_text(encoding="utf-8"))
    assert not out["replaced"] and "package changed" in out["reason"]


# R2-09: a real first option chosen by the user is a value, a placeholder is not
@pytest.mark.parametrize("html,expected", [
    ('<select data-ja="5"><option value="yes" selected>Yes</option><option value="no">No</option></select>', "Yes"),
    ('<select data-ja="5"><option value="" selected>Select...</option><option value="no">No</option></select>', ""),
])
def test_select_placeholder_versus_real_first_option(session, html, expected):  # noqa: F811
    ctx = session.context("r2-select")
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    try:
        page.set_content(html)
        r = Resolution(FormField(idx="5", tag="select", type="select-one", label="Pick"), "known", None, "fill")
        assert ApplicationEngine._current_value(page, r) == expected
    finally:
        ctx.close()


# R3-02: a request from a site without a submit pattern, seen during prefill, can reserve but never confirm
def test_weak_early_request_never_confirms(server, session, pdf, tmp_path):  # noqa: F811
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse", pdf, "Software Engineer, New Grad", adapter="greenhouse")
    ctx, page = _page(session, server, "greenhouse")
    try:
        page.evaluate("() => { document.body.innerHTML = '<p>Thank you for applying!</p>'; }")   # form gone
        out = eng._watch(page, job, GREENHOUSE, 1.5, False, poll_s=0.2, early=[server.url("greenhouse/upload")])
    finally:
        ctx.close()
    assert out.outcome == "SUBMISSION_UNKNOWN"


# R3-09: a cancel sent while the form is still being prefilled ends the window instead of being dropped
def test_cancel_during_prefill_is_honoured(server, session, pdf, tmp_path):  # noqa: F811
    import time
    from job_agent.ats.engine import CANCEL_FILE
    out = tmp_path / "pkg"

    def drafts(labels):                                   # runs during prefill: the user cancels right now
        (out / CANCEL_FILE).write_text("x", encoding="utf-8")
        return {}
    eng = ApplicationEngine(session, Answers(ANS), out, draft_provider=drafts)
    job = _job(server, "ashby/example/uuid", pdf, "AI Application Engineer (New Grad)", "JP", adapter="ashby")
    t0 = time.monotonic()
    res = eng.prefill(job, hold=True, hold_timeout_s=30, poll_s=0.2)
    assert res.hold.outcome == "NOT_SUBMITTED" and "assist-cancel" in res.hold.evidence
    assert time.monotonic() - t0 < 25

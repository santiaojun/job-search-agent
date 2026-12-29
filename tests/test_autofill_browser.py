"""Synthetic Acme-like form: every control type, field report categories, and a read-only audit.

Requires Chrome via Playwright (skipped otherwise). No network: 127.0.0.1 fixture server only.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ats_server import FixtureServer
from job_agent.answers import Answers
from job_agent.ats.adapters import adapter_for
from job_agent.ats.engine import ApplicationEngine, BrowserSession, JobContext

pytestmark = pytest.mark.browser

ANS = {
    "identity": {"first_name": {"value": "Alex", "status": "user_confirmed"},
                 "last_name": {"value": "Example", "status": "user_confirmed"},
                 "preferred_name": {"value": "Al", "status": "user_confirmed"},
                 "graduation_date": {"value": "May 2027", "status": "user_confirmed"}},
    "known": {"relocation": {"value": "yes", "status": "user_confirmed"},
              "travel": {"value": "yes", "status": "user_confirmed"},
              "start_date": {"value": "June 2027", "status": "user_confirmed"},
              "preferred_locations": {"value": "California, Boston, Seattle", "status": "user_confirmed"}},
    "sponsorship": {"US": {"value": "yes", "status": "user_confirmed"}},
    "demographics": {"policy": {"value": "decline", "status": "user_confirmed"}},
}


@pytest.fixture(scope="module")
def server():
    with FixtureServer() as s:
        yield s


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    s = BrowserSession(tmp_path_factory.mktemp("profiles"), channel="chrome", headless=True)
    try:
        s.__enter__()
        s.context("probe").close()
    except Exception as exc:                                       # noqa: BLE001
        pytest.skip(f"Chrome via Playwright not available: {exc}")
    yield s
    s.__exit__(None, None, None)


@pytest.fixture()
def pdf(tmp_path) -> Path:
    p = tmp_path / "resume.pdf"
    p.write_bytes(b"%PDF-1.4\n% synthetic test file\n%%EOF\n")
    return p


def _job(server, pdf):
    return JobContext(job_id="jcov", url=server.url("coverage"), employer="Example Robotics",
                      title="Software Engineer, Platform (New Grad 2027)", country="US", resume_pdf=pdf,
                      allowed_hosts=["127.0.0.1"], discovery_source="ashby:example")


EXPECTED = {
    "Legal First Name": "AUTO_FILLED_VERIFIED",
    "Preferred First & Last Name": "MANUAL_FILLED",                    # typed before the tool ran: kept
    "Resume": "AUTO_FILLED_VERIFIED",
    "What is your ancitipated graduation season?": "AUTO_FILLED_VERIFIED",
    "Which Example office would you prefer to work from?": "AUTO_FILLED_VERIFIED",
    "Are you willing to relocate?": "AUTO_FILLED_VERIFIED",
    "Are you willing to travel?": "AUTO_FILLED_VERIFIED",
    "When can you start?": "AUTO_FILLED_VERIFIED",
    "Will you now or in the future require visa sponsorship?": "POLICY_REVIEW",
    "We use Metaview, an AI notetaking tool": "POLICY_REVIEW",
    "Are you a member of, or involved with, any of the following communities?": "POLICY_REVIEW",
    "What's your favorite junk food?": "OPTIONAL_SKIPPED",
    "Why are you excited to join us at Example Robotics?": "POLICY_REVIEW",
}


def _cat(rows, start):
    hits = [r["category"] for r in rows if str(r["label"]).replace(" *", "").startswith(start)]
    assert len(hits) == 1, (start, [r["label"] for r in rows])
    return hits[0]


def test_every_control_type_filled_read_back_and_reported(server, session, pdf, tmp_path):
    audit = {}

    def human(page):
        # what the page really shows after the tool ran
        audit["grad"] = page.locator("#g2").is_checked()
        audit["office"] = page.locator("[role=radio][aria-checked=true]").inner_text()
        audit["reloc"] = page.locator("._yesno ._active_x1").inner_text()
        audit["travel"] = page.locator("#tr").input_value()
        audit["start"] = page.locator("#sd").input_value()
        audit["pn"] = page.locator("#pn").input_value()
        audit["sponsor_checked"] = page.locator("input[name=sp]:checked").count()
        audit["consent_checked"] = page.locator("input[name=mv]:checked").count()
        audit["groups_checked"] = page.locator("input[type=checkbox]:checked").count()
        audit["submitted"] = page.evaluate("() => window.submitted")
        # the human now types an optional answer; the read-only audit must call it MANUAL_FILLED
        page.locator("#jf").fill("Synthetic chips")
        eng._audit_in_window(page, job, adapter_for(job.url, None))

    job = _job(server, pdf)
    eng = ApplicationEngine(session, Answers(ANS), tmp_path / "pkg")
    before = len(server.posts)
    res = eng.prefill(job, hold=True, hold_timeout_s=2, poll_s=0.2, human=human)
    assert audit == {"grad": True, "office": "San Francisco", "reloc": "Yes", "travel": "Yes",
                     "start": "June 2027", "pn": "Typed By Human", "sponsor_checked": 0, "consent_checked": 0,
                     "groups_checked": 0, "submitted": False}
    assert server.posts[before:] == []                                 # nothing submitted, no untyped button clicked
    labels = [r["label"] for r in res.fields]
    assert not any(str(x).startswith("Have you worked here before") for x in labels)   # submit-type buttons ignored
    for start, cat in EXPECTED.items():
        assert _cat(res.fields, start) == cat, start
    import json
    review = json.loads((tmp_path / "pkg" / "review.json").read_text(encoding="utf-8"))
    assert review["summary"]["counts"]["AUTO_FILLED_VERIFIED"] == 7
    assert review["summary"]["counts"]["MANUAL_FILLED"] == 1           # manual values never count as autofill

    a = json.loads((tmp_path / "pkg" / "review.audit.json").read_text(encoding="utf-8"))
    assert _cat(a["fields"], "What's your favorite junk food?") == "MANUAL_FILLED"
    assert _cat(a["fields"], "Preferred First & Last Name") == "MANUAL_FILLED"
    assert _cat(a["fields"], "Which Example office would you prefer to work from?") == "AUTO_FILLED_VERIFIED"
    assert _cat(a["fields"], "Are you willing to relocate?") == "AUTO_FILLED_VERIFIED"
    assert all("value" not in r for r in a["fields"])                 # typed text is never stored by the audit


def test_ai_drafts_fill_only_empty_essays_and_are_reported_apart(server, session, pdf, tmp_path):
    asked, seen = [], {}

    def provider(labels):
        asked.extend(labels)
        return {lab: "Draft answer for your review." for lab in labels}

    def human(page):
        seen["essay"] = page.locator("#wy").input_value()
        seen["junk"] = page.locator("#jf").input_value()
        seen["submitted"] = page.evaluate("() => window.submitted")

    job = _job(server, pdf)
    eng = ApplicationEngine(session, Answers(ANS), tmp_path / "pkg", draft_provider=provider)
    before = len(server.posts)
    res = eng.prefill(job, hold=True, hold_timeout_s=2, poll_s=0.2, human=human)
    assert seen == {"essay": "Draft answer for your review.", "junk": "", "submitted": False}
    assert server.posts[before:] == []
    assert any(str(x).startswith("Why are you excited") for x in asked)
    assert not any("junk food" in str(x) for x in asked)               # short questions are never AI-drafted
    assert _cat(res.fields, "Why are you excited to join us at Example Robotics?") == "AI_DRAFT_FILLED"
    import json
    review = json.loads((tmp_path / "pkg" / "review.json").read_text(encoding="utf-8"))
    assert review["summary"]["counts"]["AUTO_FILLED_VERIFIED"] == 7     # drafts never count as autofill
    assert review["summary"]["ai_drafts_filled"] == 1
    assert any(r.startswith("AI_DRAFT_TO_REVIEW") for r in res.reasons)

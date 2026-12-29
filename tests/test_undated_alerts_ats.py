"""2026-12-17 round 2: separate timestamps, undated-but-officially-open stage, graduate programmes of any age,
SmartRecruiters / Recruitee / employer-page verification, Japan Dev lead re-evaluation and job-alert emails.
Synthetic data only; every network call is a mocked transport."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from job_agent.db import Repo
from job_agent.freshness import OPEN_ANY_AGE, open_any_age_verdict, verdict_for
from job_agent.models import JobInput
from job_agent.replenish import ReplenishmentController, StaticSource
from job_agent.sources.http import HttpClient, Response
from p2util import DAY, NOW, make_job


@pytest.fixture
def repo(synthetic_cfg):
    return Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


def _ev(status="OPEN", method="official_api", hours=1.0):
    at = (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps({"official_verification": {"status": status, "method": method, "checked_at": at}})


def _row(**kw):
    r = {"id": "x", "title": "Software Engineer", "posted_at": None, "posted_at_is_first_seen": 1,
         "posted_source": "first_seen", "jd_text": "Build things.", "evidence_json": _ev()}
    r.update(kw)
    return r


# ------------------------------------------------------------------ timestamps
def test_discovery_time_is_never_stored_as_publication_time(synthetic_cfg, repo):
    from job_agent.jobstore import JobStore
    store = JobStore(repo)
    lead = make_job(1, posted_at=None, posted_source=None, posted_confidence=None, source="sitemap:x")
    up = store.upsert(lead, first_seen="2026-12-08T10:00:00Z")
    row = store.get(up.job_id)
    assert row["posted_at"] is None and row["posted_at_is_first_seen"] == 1
    assert row["first_seen_at"] == "2026-12-08T10:00:00Z" and row["last_seen_at"] == "2026-12-08T10:00:00Z"
    store.upsert(lead, first_seen="2026-12-08T15:00:00Z")
    row = store.get(up.job_id)
    assert row["first_seen_at"] == "2026-12-08T10:00:00Z" and row["last_seen_at"] == "2026-12-08T15:00:00Z"
    assert row["posted_at"] is None


# ------------------------------------------------------------------ undated / graduate verdicts
def test_undated_job_is_eligible_only_with_a_recent_official_open_check():
    assert open_any_age_verdict(_row(), NOW).status == "UNDATED_OPEN"
    assert open_any_age_verdict(_row(), NOW).eligible
    assert not open_any_age_verdict(_row(evidence_json="{}"), NOW).eligible
    assert not open_any_age_verdict(_row(evidence_json=_ev(hours=100)), NOW).eligible          # too old
    assert not open_any_age_verdict(_row(evidence_json=_ev(method="official_ats_host_identity_only")), NOW).eligible
    assert not open_any_age_verdict(_row(evidence_json=_ev(method="aggregator", status="UNVERIFIED")), NOW).eligible


def test_stale_graduate_programme_with_open_page_and_future_deadline():
    old = (NOW - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
    grad = _row(title="Graduate Software Engineer Programme 2027", posted_at=old, posted_at_is_first_seen=0,
                posted_source="greenhouse:first_published", jd_text="Application deadline: 31 January 2027.")
    v = open_any_age_verdict(grad, NOW)
    assert v.eligible and v.status == "GRAD_PROGRAM_OPEN" and "2027-01-31" in v.reason
    passed = dict(grad, jd_text="Applications close on 1 December 2026.")
    assert open_any_age_verdict(passed, NOW).status == "DEADLINE_PASSED"
    stale_regular = dict(grad, title="Software Engineer")
    assert not open_any_age_verdict(stale_regular, NOW).eligible                 # only graduate programmes


def test_undated_stage_selects_officially_open_jobs_last_and_labels_them(synthetic_cfg, repo):
    from job_agent.verify import Verification, store_verification
    synthetic_cfg.search.target_daily_applications = 3
    synthetic_cfg.search.fallback_windows = [72, 168]
    synthetic_cfg.search.undated_open_stage = True
    synthetic_cfg.search.fallback_7d_min_fit = 0
    undated = [make_job(i, prefix="und", posted_at=None, posted_source=None, posted_confidence=None)
               for i in range(5)]
    fresh = [make_job(9, prefix="fresh", hours=2)]

    def is_open(row):
        store_verification(repo, row["id"], Verification("OPEN", "employer_page", "ok",
                                                         checked_at=NOW.strftime("%Y-%m-%dT%H:%M:%SZ")))
        return "OPEN"
    ctl = ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("syn", undated + fresh, 50)],
                                  is_open=is_open, sleep=lambda s: None)
    ctl.run(NOW)
    rows = [dict(r) for r in repo.conn.execute("SELECT a.job_id, a.fresh_window, j.source_id FROM applications a "
                                               "JOIN jobs j ON j.id=a.job_id WHERE a.day=?", (DAY,))]
    assert any(r["source_id"].startswith("fresh") and r["fresh_window"] is None for r in rows)
    und = [r for r in rows if r["source_id"].startswith("und")]
    assert und and all(r["fresh_window"] == OPEN_ANY_AGE for r in und)


def test_undated_stage_off_by_default(synthetic_cfg, repo):
    synthetic_cfg.search.fallback_windows = [72, 168]
    jobs = [make_job(i, prefix="und", posted_at=None, posted_source=None, posted_confidence=None) for i in range(3)]
    ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("syn", jobs, 50)], sleep=lambda s: None).run(NOW)
    assert repo.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 0


def test_deadline_parser():
    from job_agent.discovery_audit import application_deadline as d
    assert d("Application deadline: 31 January 2027") == "2027-01-31"
    assert d("Applications close on March 3rd, 2027.") == "2027-03-03"
    assert d("Please apply by 2027-02-01") == "2027-02-01"
    assert d("We review applications on a rolling basis") is None


# ------------------------------------------------------------------ more ATS platforms + employer pages
def _client(pages: dict, hosts):
    def transport(url, headers, timeout):
        if url not in pages:
            return Response(404, url, b"", {})
        body = pages[url]
        return Response(200, url, (body if isinstance(body, str) else json.dumps(body)).encode(), {})
    return HttpClient(hosts, transport=transport, sleep=lambda s: None)


def test_smartrecruiters_feed_reads_list_then_details_for_in_scope_rows():
    from job_agent.sources.ats_feeds import SmartRecruitersFeed
    base = "https://api.smartrecruiters.com/v1/companies/Acme/postings"
    pages = {f"{base}?limit=100&offset=0": {"totalFound": 2, "content": [
        {"id": "1", "name": "Junior Software Engineer", "refNumber": "R1", "releasedDate": "2026-12-08T10:00:00Z",
         "company": {"name": "Acme"}, "location": {"fullLocation": "Amsterdam, Netherlands", "country": "nl"}},
        {"id": "2", "name": "Warehouse Associate", "releasedDate": "2026-12-08T10:00:00Z",
         "location": {"fullLocation": "Amsterdam, Netherlands", "country": "nl"}}]},
        f"{base}/1": {"postingUrl": "https://jobs.smartrecruiters.com/Acme/1-junior-software-engineer",
                      "jobAd": {"sections": {"jobDescription": {"text": "<p>Python services</p>"}}}}}
    f = SmartRecruitersFeed("Acme", "Acme", _client(pages, ["api.smartrecruiters.com"]), countries=["NL", "US"])
    jobs = f.all_jobs(NOW)
    assert [j.title for j in jobs] == ["Junior Software Engineer"]
    j = jobs[0]
    assert j.country == "NL" and "Python services" in j.jd_text and j.posted_source == "smartrecruiters:releasedDate"
    assert j.apply_url.startswith("https://jobs.smartrecruiters.com/Acme/1")


def test_recruitee_feed_parses_offers():
    from job_agent.sources.ats_feeds import RecruiteeFeed
    pages = {"https://acme.recruitee.com/api/offers/": {"offers": [
        {"id": 7, "title": "Backend Developer", "status": "published", "company_name": "Acme BV",
         "location": "Utrecht, Netherlands", "country_code": "NL", "published_at": "2026-12-08 09:00:00 UTC",
         "careers_url": "https://acme.recruitee.com/o/backend-developer", "description": "<p>Go</p>",
         "requirements": "<p>0-2 years</p>"}]}}
    jobs = RecruiteeFeed("acme", "Acme", _client(pages, ["*.recruitee.com"]), countries=["NL"]).all_jobs(NOW)
    assert len(jobs) == 1 and jobs[0].posted_at == "2026-12-08T09:00:00Z" and jobs[0].employer == "Acme BV"
    assert jobs[0].posted_source == "recruitee:published_at"


def test_verifier_smartrecruiters_and_named_employer_page_with_jsonld():
    from job_agent.verify import OfficialVerifier
    ld = {"@type": "JobPosting", "title": "Software Engineer", "datePosted": "2026-12-08T01:00:00Z",
          "validThrough": "2027-03-01", "hiringOrganization": {"name": "Mercari"},
          "description": "<p>Software Engineer at Mercari building marketplace services.</p>"}
    pages = {
        "https://api.smartrecruiters.com/v1/companies/Acme/postings/55": {
            "name": "Software Engineer", "active": True, "postingUrl": "https://jobs.smartrecruiters.com/Acme/55-x",
            "releasedDate": "2026-12-08T10:00:00Z",
            "jobAd": {"sections": {"jobDescription": {"text": "Software Engineer at Acme"}}}},
        "https://careers.mercari.com/robots.txt": "User-agent: *\nAllow: /\n",
        "https://careers.mercari.com/jobs/123": f'<html><script type="application/ld+json">{json.dumps(ld)}'
                                                 f'</script><h1>Software Engineer</h1> Mercari</html>',
    }
    v = OfficialVerifier(_client(pages, ["api.smartrecruiters.com"]), [], {}, now=NOW)
    sr = v.verify({"canonical_apply_url": "https://jobs.smartrecruiters.com/Acme/55-x", "title": "Software Engineer",
                   "employer": "Acme"})
    assert sr.status == "OPEN" and sr.published_source == "smartrecruiters:releasedDate"
    page = v.verify({"canonical_apply_url": "https://careers.mercari.com/jobs/123", "title": "Software Engineer",
                     "employer": "Mercari"})
    assert page.status == "OPEN" and page.method == "employer_page"
    assert page.published_source == "employer_page:datePosted" and page.published_at.startswith("2026-12-08")
    other = v.verify({"canonical_apply_url": "https://careers.mercari.com/jobs/123", "title": "Software Engineer",
                      "employer": "Rakuten"})
    assert other.status == "UNVERIFIED"                     # host does not carry Rakuten's name


# ------------------------------------------------------------------ Japan Dev leads
def test_japan_dev_page_parse_and_language_sentence():
    from job_agent.lead_enrich import language_sentence, parse_japan_dev
    ld = {"@type": "JobPosting", "title": "Backend Engineer", "datePosted": "2026-11-09",
          "validThrough": "2027-05-09", "hiringOrganization": {"name": "Example KK", "sameAs": "https://example.jp"},
          "description": "<p>Go and AWS.</p>"}
    page = (f'<script type="application/ld+json">{json.dumps(ld)}</script>'
            '<div class="requirement">Japanese: <span>Conversational</span></div>'
            '<div class="requirement english-requirement">English: Business Level</div>')
    d = parse_japan_dev(page)
    assert d["japanese"] == "Conversational" and d["english"] == "Business Level"
    assert d["employer_site"] == "https://example.jp" and d["listed_at"] == "2026-11-09T00:00:00Z"
    assert language_sentence("None") == "No Japanese required."
    assert language_sentence("Conversational") == "Conversational Japanese required."
    assert "Business-level" in language_sentence("Business Level")


def test_business_japanese_is_excluded_and_conversational_goes_to_review(synthetic_cfg):
    from job_agent.classify import classify
    synthetic_cfg.candidate.languages = {"english": "professional", "japanese": "conversational"}

    def c(lang):
        job = JobInput(source="sitemap:japan_dev", source_id="1", employer="Example KK", title="Backend Engineer",
                       country="JP", location="Tokyo", jd_text=f"Backend Engineer\n0-2 years of experience. {lang}")
        return classify(job, synthetic_cfg, synthetic_cfg.candidate.work_authorized_countries)
    assert c("Business-level Japanese required (fluent).").status == "REJECTED"
    conv = c("Conversational Japanese required.")
    assert conv.status != "REJECTED"


# ------------------------------------------------------------------ job-alert emails
def test_job_alert_email_becomes_leads_with_listing_date_only():
    from job_agent.mail.job_alerts import parse_alert
    from job_agent.mail.message import from_fixture
    html = ('<a href="https://www.linkedin.com/comm/jobs/view/4100000001/?trk=eml">Software Engineer, New Grad</a>'
            '<p>Example Corp · Toronto, Ontario, Canada</p>'
            '<a href="https://www.seek.co.nz/job/81234567?ref=alert">Junior Developer</a><p>Kiwi Ltd - Auckland</p>'
            '<a href="https://job-boards.greenhouse.io/acme/jobs/123">Backend Engineer</a><p>Acme · Dublin, Ireland</p>'
            '<a href="https://www.linkedin.com/comm/jobs/view/4100000002/">Account Executive</a><p>Sales Co · Berlin</p>'
            '<a href="https://www.linkedin.com/comm/jobs/search">View all jobs</a>')
    msg = from_fixture({"id": "m1", "from": "LinkedIn <jobalerts-noreply@linkedin.com>", "to": "me@example.com",
                        "subject": "Job alert", "date": "2026-12-08T09:00:00Z", "html": html})
    leads = parse_alert(msg, ["US", "CA", "NZ", "IE", "DE"])
    got = {(j.source, j.employer, j.country) for j in leads}
    assert got == {("alert:linkedin", "Example Corp", "CA"), ("alert:seek", "Kiwi Ltd", "NZ"),
                   ("alert:direct", "Acme", "IE")}
    for j in leads:
        assert j.posted_at is None and j.aggregator_listed_at == "2026-12-08T09:00:00Z"
        assert "trk=" not in j.apply_url and "ref=" not in j.apply_url


def test_job_alert_ingest_dedupes_and_never_selects_unverified(synthetic_cfg, repo):
    from job_agent.jobstore import is_lead
    from job_agent.mail.job_alerts import ingest_alerts
    from job_agent.mail.message import from_fixture
    html = ('<a href="https://www.linkedin.com/comm/jobs/view/4100000001/">Software Engineer</a>'
            '<p>Example Corp · Austin, TX, United States</p>')
    msg = from_fixture({"id": "m1", "from": "jobalerts-noreply@linkedin.com", "to": "me@example.com",
                        "subject": "Job alert", "date": "2026-12-08T09:00:00Z", "html": html})
    first = ingest_alerts(synthetic_cfg, repo, messages=[msg], now=NOW)
    again = ingest_alerts(synthetic_cfg, repo, messages=[msg], now=NOW)
    assert first["leads"] == 1 and first["new"] == 1 and again["new"] == 0
    src = repo.conn.execute("SELECT source FROM jobs").fetchone()[0]
    assert is_lead(src)


def test_localized_linkedin_company_names_are_mapped():
    from job_agent.mail.job_alerts import parse_alert
    from job_agent.mail.message import from_fixture
    html = ('<a href="https://www.linkedin.com/comm/jobs/view/4100000009/">Software Engineer</a>'
            '<p>英伟达 · Santa Clara, CA, United States</p>')
    msg = from_fixture({"id": "m2", "from": "jobalerts-noreply@linkedin.com", "to": "me@example.com",
                        "subject": "Job alert", "date": "2026-12-08T09:00:00Z", "html": html})
    assert [j.employer for j in parse_alert(msg, ["US"])] == ["NVIDIA"]

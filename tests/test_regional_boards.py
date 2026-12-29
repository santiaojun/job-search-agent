"""Regional/graduate boards (sources/regional_boards.py): board-native dates, leads, crawl delays, wiring."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from job_agent.db import is_official_feed
from job_agent.freshness import stated_source
from job_agent.jobstore import is_lead
from job_agent.sources.http import HttpClient, Response
from job_agent.sources.regional_boards import (ArbeitnowFeed, EuropeVisaJobsFeed, JobBankAtomFeed, JobThingFeed,
                                               MagnetMeFeed)

C = ["US", "NL", "DE", "JP", "IE", "UK", "CA", "AU", "NZ", "CN"]
NOW = datetime(2026, 12, 17, 20, tzinfo=timezone.utc)


def _http():
    return HttpClient([])


def test_arbeitnow_rows_are_board_native_with_stated_date():
    data = {"data": [
        {"slug": "a1", "title": "Junior Backend Developer", "company_name": "Acme GmbH", "location": "Berlin",
         "remote": False, "url": "https://www.arbeitnow.com/jobs/acme/a1", "description": "<p>Python</p>",
         "created_at": 1797451200},
        {"slug": "a2", "title": "Office Assistant", "company_name": "B", "location": "Berlin", "remote": False,
         "url": "https://www.arbeitnow.com/jobs/b/a2", "description": "", "created_at": 1797451200}]}
    jobs = ArbeitnowFeed("arbeitnow", "https://www.arbeitnow.com/api/job-board-api", _http(), countries=C)._parse(data)
    assert [j.title for j in jobs] == ["Junior Backend Developer"]
    j = jobs[0]
    assert j.source == "board:arbeitnow" and j.country == "DE"
    assert j.posted_source == "board:arbeitnow:created_at" and j.posted_confidence == "medium"
    assert j.posted_at.startswith("2026-12-")
    assert stated_source(j.posted_source) and is_official_feed(j.source) and not is_lead(j.source)


ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>x</title>
<entry><title type="html"><![CDATA[software developer]]></title>
<link rel="alternate" type="text/html" href="https://www.jobbank.gc.ca/jobsearch/jobposting/111"/>
<updated>2026-12-16T10:12:00Z</updated>
<summary type="html"><![CDATA[<strong>Job number:</strong> 1<br /><strong>Location:</strong> Vancouver (BC) <br />
<strong>Employer:</strong> Example Co<br /><strong>Salary:</strong> $80,000 annually]]></summary></entry>
</feed>"""


def test_jobbank_atom_parses_employer_location_and_date():
    jobs = JobBankAtomFeed("jobbank", "https://www.jobbank.gc.ca/jobsearch/feed/jobSearchRSSfeed", _http(),
                           countries=C).parse_atom(ATOM)
    assert len(jobs) == 1
    j = jobs[0]
    assert (j.employer, j.country, j.source_id) == ("Example Co", "CA", "111")
    assert j.posted_at == "2026-12-16T10:12:00Z" and j.posted_source == "board:jobbank:updated"


def test_jobbank_refuses_dtd():
    import pytest
    from job_agent.replenish import SourceTransient
    with pytest.raises(SourceTransient):
        JobBankAtomFeed("jobbank", "https://www.jobbank.gc.ca/x", _http(), countries=C).parse_atom(
            '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><feed/>')


def _ld(title, months=None, valid=None, country="NL"):
    d = {"@context": "https://schema.org/", "@type": "JobPosting", "title": title,
         "datePosted": "2026-12-15T08:00:00Z", "hiringOrganization": {"@type": "Organization", "name": "Org BV"},
         "jobLocation": {"@type": "Place", "address": {"addressLocality": "Utrecht", "addressCountry": country}},
         "description": "<p>Build services.</p>"}
    if months:
        d["experienceRequirements"] = {"monthsOfExperience": str(months)}
    if valid:
        d["validThrough"] = valid
    return f'<html><script type="application/ld+json">{json.dumps(d)}</script></html>'


def test_magnet_jsonld_keeps_experience_and_board_date():
    f = MagnetMeFeed("magnet_me", "https://magnet.me/sitemaps/en-opportunities.xml", _http(), countries=C)
    j = f.parse_page(_ld("Junior Software Engineer", months=24), "https://magnet.me/en/opportunity/5/junior-swe")
    assert j.source == "board:magnet_me" and j.country == "NL" and j.employer == "Org BV"
    assert j.posted_source == "board:magnet_me:datePosted" and "Required experience: 2 years" in j.jd_text
    assert f.parse_page(_ld("Junior Software Engineer", valid="2020-01-01"), "https://magnet.me/en/opportunity/6/x") \
        is None                                                   # expired per the board
    assert f.parse_page(_ld("Accountant"), "https://magnet.me/en/opportunity/7/accountant") is None


def test_jobthing_rows_are_leads_with_listing_date_only():
    f = JobThingFeed("jobthing", "https://jobthing.nl/sitemap/jobs.xml", _http(), countries=C)
    j = f.parse_page(_ld("Backend Developer"), "https://jobthing.nl/jobs/123-backend-developer")
    assert j.source == "boardlead:jobthing" and is_lead(j.source) and not is_official_feed(j.source)
    assert j.posted_at is None and j.aggregator_listed_at == "2026-12-15T08:00:00Z"


def test_sitemap_filters_recent_technical_non_senior_urls():
    sm = """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://magnet.me/en/opportunity/1/junior-software-engineer</loc><lastmod>2026-12-16T00:00:00Z</lastmod></url>
<url><loc>https://magnet.me/en/opportunity/2/senior-software-engineer</loc><lastmod>2026-12-16T00:00:00Z</lastmod></url>
<url><loc>https://magnet.me/en/opportunity/3/sales-manager</loc><lastmod>2026-12-16T00:00:00Z</lastmod></url>
<url><loc>https://magnet.me/en/opportunity/4/backend-developer</loc><lastmod>2026-11-01T00:00:00Z</lastmod></url>
</urlset>"""
    f = MagnetMeFeed("magnet_me", "https://magnet.me/x.xml", _http(), countries=C)
    assert [u for u, _ in f._sitemap_urls(sm, NOW)] == ["https://magnet.me/en/opportunity/1/junior-software-engineer"]


def test_sitemap_detail_pages_respect_robots():
    pages = {"https://magnet.me/x.xml": """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://magnet.me/en/opportunity/1/junior-software-engineer</loc><lastmod>2026-12-16T00:00:00Z</lastmod></url>
</urlset>""", "https://magnet.me/robots.txt": "User-agent: *\nDisallow: /en/opportunity/\n"}
    seen = []

    def transport(url, headers, timeout):
        seen.append(url)
        return Response(200, url, pages[url].encode(), {})
    f = MagnetMeFeed("magnet_me", "https://magnet.me/x.xml", HttpClient(["magnet.me"], transport=transport,
                                                                         sleep=lambda s: None), countries=C)
    assert f.all_jobs(NOW) == []
    assert "https://magnet.me/en/opportunity/1/junior-software-engineer" not in seen


def test_evj_rows_are_leads_and_register_note_is_not_sponsorship_evidence():
    from job_agent.classify import classify
    data = {"jobs": [{"id": "e1", "title": "Graduate Software Engineer", "company": "Org Ltd", "city": "London",
                      "country": "United Kingdom", "country_code": "GB",
                      "apply_url": "https://job-boards.greenhouse.io/org/jobs/1", "posted_date": "2026-12-15",
                      "sponsorship_evidence_type": "uk_register"}]}
    jobs = EuropeVisaJobsFeed("europevisajobs", "https://europevisajobs.com/feed.json", _http(), countries=C)._parse(data)
    assert len(jobs) == 1 and jobs[0].country == "UK" and is_lead(jobs[0].source)
    assert jobs[0].posted_at is None and jobs[0].aggregator_listed_at == "2026-12-15T00:00:00Z"
    assert "sponsor" not in jobs[0].jd_text.lower()


def test_host_crawl_delay_applies_per_host():
    sleeps, t = [], [0.0]

    def transport(url, headers, timeout):
        return Response(200, url, b"{}", {})
    h = HttpClient(["www.jobbank.gc.ca", "a.example"], transport=transport, min_interval_s=1.0,
                   host_intervals={"www.jobbank.gc.ca": 5.0}, sleep=sleeps.append, clock=lambda: t[0])
    h.get("https://www.jobbank.gc.ca/a")
    h.get("https://www.jobbank.gc.ca/b")
    h.get("https://a.example/a")
    h.get("https://a.example/b")
    assert sleeps == [5.0, 1.0]


def test_registry_builds_regional_sources(tmp_path):
    import shutil
    from pathlib import Path
    from job_agent.config import load_config
    from job_agent.sources.registry import build_feed_sources, make_http
    repo = Path(__file__).resolve().parent.parent
    (tmp_path / "config").mkdir()
    for f in ("preferences.yaml", "sources.yaml"):
        shutil.copy(repo / "config" / f, tmp_path / "config" / f)
    (tmp_path / "config" / "boards.yaml").write_text("boards: []\n", encoding="utf-8")
    cfg = load_config(tmp_path / "config" / "preferences.yaml", root=tmp_path)
    http = make_http(cfg)
    srcs, _ = build_feed_sources(cfg, http)
    ids = {s.id for s in srcs}
    assert {"board:arbeitnow", "board:jobbank", "board:magnet_me", "boardlead:jobthing",
            "evj:europevisajobs"} <= ids
    assert http.host_ok("https://www.jobbank.gc.ca/jobsearch/feed/jobSearchRSSfeed")
    assert http.host_intervals["www.jobbank.gc.ca"] == 5.0


def test_board_of_recognises_public_ats_urls():
    from job_agent.board_discovery import board_of
    assert board_of("https://job-boards.eu.greenhouse.io/acme/jobs/123") == ("greenhouse", "acme", False)
    assert board_of("https://boards.greenhouse.io/embed/job_app?for=acme&token=1") == ("greenhouse", "acme", False)
    assert board_of("https://jobs.eu.lever.co/acme/abc") == ("lever", "acme", True)
    assert board_of("https://jobs.ashbyhq.com/acme/uuid") == ("ashby", "acme", False)
    assert board_of("https://www.arbeitnow.co.uk/jobs/x") is None


def test_candidates_skip_known_boards_and_need_a_technical_lead(synthetic_cfg):
    from types import SimpleNamespace as NS
    from job_agent.board_discovery import candidates_from_leads
    (synthetic_cfg.root / "profile").mkdir(exist_ok=True)
    (synthetic_cfg.root / "profile" / "boards.yaml").write_text(
        "boards:\n  - {ats: greenhouse, board: known, employer: Known}\n", encoding="utf-8")
    leads = [NS(title="Software Engineer", employer="Known", country="UK",
                apply_url="https://job-boards.greenhouse.io/known/jobs/1"),
             NS(title="Backend Engineer", employer="New Co", country="NL", apply_url="https://jobs.ashbyhq.com/newco/1"),
             NS(title="Office Manager", employer="Ops Co", country="DE", apply_url="https://jobs.lever.co/opsco/1")]
    cands = candidates_from_leads(synthetic_cfg, leads)
    assert [(c.ats, c.board, len(c.lead_titles)) for c in cands] == [("ashby", "newco", 1), ("lever", "opsco", 0)]


def test_arbeitnow_linkedin_copy_gets_the_real_employer_name():
    row = {"slug": "x", "title": "Junior Applied AI Engineer", "company_name": "Artefactlinkedin", "location": "Berlin",
           "remote": False, "url": "https://www.arbeitnow.com/jobs/x", "description": "", "created_at": 1797451200}
    jobs = ArbeitnowFeed("arbeitnow", "https://www.arbeitnow.com/api/job-board-api", _http(), countries=C)._parse(
        {"data": [row, {**row, "company_name": "LinkedIn"}]})
    assert [j.employer for j in jobs] == ["Artefact", "LinkedIn"]

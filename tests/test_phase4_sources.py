"""Phase 4: permitted live sources (mocked transport), official verification, newgrad export import, geo."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from job_agent.db import Repo
from job_agent.geo import country_of
from job_agent.pipeline import process_batch, reclassify_with_jd
from job_agent.replenish import ReplenishmentController, SourceBlocked, SourceTransient
from job_agent.sources.ats_feeds import AshbyFeed, GreenhouseFeed, LeverFeed, html_to_text
from job_agent.sources.http import HttpClient, NotFound, Response
from job_agent.sources.newgrad_csv import load_newgrad_csv, parse_date
from job_agent.sources.registry import build_feed_sources, load_boards
from job_agent.verify import OfficialVerifier, make_is_open
from p2util import NOW

ISO = lambda h: (NOW - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
JUNIOR = "&lt;p&gt;We sponsor work visas. English is our working language. 0-2 years of experience with Python.&lt;/p&gt;"


class FakeNet:
    """Maps URL -> (status, body). Records every request; anything unknown is a 404."""

    def __init__(self, routes: dict):
        self.routes, self.calls = routes, []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, headers))
        st, body = self.routes.get(url, (404, ""))
        if isinstance(st, Exception):
            raise st
        b = body if isinstance(body, (bytes, str)) else json.dumps(body)
        return Response(st, url, b.encode() if isinstance(b, str) else b, {})


def _http(routes, **kw):
    net = FakeNet(routes)
    hosts = ["boards-api.greenhouse.io", "api.lever.co", "api.eu.lever.co", "api.ashbyhq.com", "careers.example.org"]
    return HttpClient(hosts, transport=net, min_interval_s=0, sleep=lambda s: None, **kw), net


GH = {"jobs": [
    {"id": 101, "title": "Software Engineer, New Grad", "location": {"name": "San Francisco, CA"},
     "absolute_url": "https://www.example.org/careers?gh_jid=101", "first_published": ISO(5),
     "updated_at": ISO(1), "content": JUNIOR},
    {"id": 102, "title": "Backend Engineer", "location": {"name": "Hybrid"},
     "offices": [{"name": "Amsterdam", "location": "Amsterdam, Netherlands"}], "absolute_url":
     "https://job-boards.greenhouse.io/exampleco/jobs/102", "first_published": ISO(10), "content": JUNIOR},
    {"id": 103, "title": "Staff Software Engineer", "location": {"name": "Berlin, Germany"}, "content": JUNIOR},
    {"id": 104, "title": "Account Executive", "location": {"name": "Tokyo"}, "content": JUNIOR},
    {"id": 105, "title": "Software Engineering Intern", "location": {"name": "Tokyo"}, "content": JUNIOR},
    {"id": 106, "title": "Platform Engineer", "location": {"name": "Home based - EMEA"}, "content": JUNIOR},
]}
LEVER = [
    {"id": "aaaaaaaa-1111-2222-3333-444444444444", "text": "Junior Cloud Engineer",
     "categories": {"location": "Berlin", "commitment": "Full-time"}, "country": "DE", "createdAt": int((NOW - timedelta(hours=3)).timestamp() * 1000),
     "hostedUrl": "https://jobs.lever.co/exampleco/aaaaaaaa-1111-2222-3333-444444444444",
     "applyUrl": "https://jobs.lever.co/exampleco/aaaaaaaa-1111-2222-3333-444444444444/apply",
     "descriptionPlain": "We sponsor work visas. English is our working language.",
     "lists": [{"text": "Requirements", "content": "<li>0-2 years of experience with Go</li>"}]},
    {"id": "bbbbbbbb-1111-2222-3333-444444444444", "text": "Software Engineer Intern",
     "categories": {"location": "Tokyo", "commitment": "Internship"}, "country": "JP"},
]
ASHBY = {"jobs": [
    {"id": "cccccccc-1111-2222-3333-444444444444", "title": "AI Application Engineer", "location": "Tokyo",
     "address": {"postalAddress": {"addressCountry": "Japan"}}, "isListed": True, "publishedAt": ISO(20),
     "jobUrl": "https://jobs.ashbyhq.com/exampleco/cccccccc-1111-2222-3333-444444444444",
     "applyUrl": "https://jobs.ashbyhq.com/exampleco/cccccccc-1111-2222-3333-444444444444/application",
     "descriptionPlain": "Japanese is not required. We sponsor visas. New grad role, 0-2 years of experience."},
    {"id": "dddddddd-1111-2222-3333-444444444444", "title": "Software Engineer", "location": "Remote",
     "isListed": False},
]}
GH_URL = "https://boards-api.greenhouse.io/v1/boards/exampleco/jobs?content=true"
LV_URL = "https://api.lever.co/v0/postings/exampleco?mode=json"
AB_URL = "https://api.ashbyhq.com/posting-api/job-board/exampleco?includeCompensation=false"


# ------------------------------------------------------------------ http client
def test_http_get_only_allowlist_and_status_mapping(tmp_path):
    http, net = _http({"https://api.lever.co/ok": (200, {"a": 1}), "https://api.lever.co/403": (403, ""),
                       "https://api.lever.co/429": (429, ""), "https://api.lever.co/500": (503, "")})
    assert http.get_json("https://api.lever.co/ok") == {"a": 1}
    with pytest.raises(SourceBlocked):
        http.get("https://api.lever.co/403")
    with pytest.raises(SourceTransient):
        http.get("https://api.lever.co/429")
    with pytest.raises(SourceTransient):
        http.get("https://api.lever.co/500")
    with pytest.raises(NotFound):
        http.get("https://api.lever.co/missing")
    with pytest.raises(SourceBlocked):
        http.get("https://evil.example.com/x")                          # not allowlisted: no request made
    with pytest.raises(SourceBlocked):
        http.get("http://api.lever.co/ok")                               # plain http refused
    assert all("evil" not in u for u, _ in net.calls)
    ua = net.calls[0][1]["User-Agent"]
    assert "@" not in ua and "job-agent" in ua                           # no personal contact data


def test_http_day_cache_and_politeness(tmp_path):
    sleeps = []
    net = FakeNet({"https://api.lever.co/x": (200, {"v": 1})})
    clock = iter([0.0, 0.0, 0.1, 0.1, 0.2, 0.2])
    http = HttpClient(["api.lever.co"], transport=net, cache_dir=tmp_path, min_interval_s=1.0, sleep=sleeps.append,
                      clock=lambda: next(clock))
    http.get_json("https://api.lever.co/x", day="2026-12-08")
    http.get_json("https://api.lever.co/x", day="2026-12-08")            # served from today's cache
    assert len(net.calls) == 1
    http.get_json("https://api.lever.co/x")                              # uncached: polite delay applies
    assert len(net.calls) == 2 and sleeps and sleeps[0] > 0


def test_http_challenge_page_is_blocked():
    http, _ = _http({"https://careers.example.org/j": (200, "<html><title>Attention Required</title>"
                                                            "<form id='challenge-form'>captcha</form></html>")})
    with pytest.raises(SourceBlocked):
        http.get("https://careers.example.org/j", accept="text/html")


# ------------------------------------------------------------------ geo + html
@pytest.mark.parametrize("loc,hint,exp", [
    ("San Francisco, CA", None, "US"), ("Remote - US", None, "US"), ("US-Remote", None, "US"),
    ("Berlin, Germany", None, "DE"), ("Wilmington, DE", None, "US"), ("Amsterdam", None, "NL"),
    ("Toronto, ON", None, "CA"), ("Tokyo", None, "JP"), ("Remote - CA", None, None), ("Home based - EMEA", None, None),
    ("Hybrid", None, None), ("Remote", "GB", "UK"), ("anything", "Japan", "JP"), ("London, United Kingdom", None, "UK")])
def test_country_of(loc, hint, exp):
    assert country_of(loc, hint) == exp


def test_html_to_text_unescapes_and_strips_scripts():
    t = html_to_text("&lt;p&gt;Hi&lt;/p&gt;&lt;script&gt;alert(1)&lt;/script&gt;&lt;li&gt;Go&lt;/li&gt;")
    assert "alert" not in t and "Hi" in t and "Go" in t and "<" not in t


# ------------------------------------------------------------------ feeds
def test_greenhouse_feed_parsing_and_scope():
    http, _ = _http({GH_URL: (200, GH)})
    src = GreenhouseFeed("exampleco", "Example Co", http, countries=["US", "NL", "DE", "JP"])
    jobs = src.all_jobs(NOW)
    assert [j.source_id for j in jobs] == ["101", "102"]
    us, nl = jobs
    assert us.country == "US" and us.posted_at == ISO(5) and "We sponsor work visas" in us.jd_text
    assert us.apply_url == "https://job-boards.greenhouse.io/exampleco/jobs/101"
    assert us.source_url.startswith("https://www.example.org/")
    assert nl.country == "NL"                                               # office fallback for "Hybrid"
    assert src.stats.out_of_scope_title == 2 and src.stats.internship == 1 and src.stats.unknown_country == 1


def test_feed_window_pagination_and_single_fetch_per_day():
    http, net = _http({GH_URL: (200, GH)})
    src = GreenhouseFeed("exampleco", "Example Co", http, page_size=1)
    p1 = src.fetch(6, None, NOW)                                     # 101 is 5 h old, 102 is 10 h old
    assert [j.source_id for j in p1.jobs] == ["101"] and p1.next_cursor is None
    p = src.fetch(24, None, NOW)
    assert p.next_cursor == "1" and [j.source_id for j in src.fetch(24, "1", NOW).jobs] == ["102"]
    assert len(net.calls) == 1


def test_lever_and_ashby_feeds():
    http, _ = _http({LV_URL: (200, LEVER), AB_URL: (200, ASHBY)})
    lv = LeverFeed("exampleco", "Example Co", http).all_jobs(NOW)
    assert len(lv) == 1 and lv[0].country == "DE" and "0-2 years" in lv[0].jd_text
    assert lv[0].apply_url.endswith("/apply") and lv[0].posted_at.startswith("2026-")
    ab = AshbyFeed("exampleco", "Example Co", http).all_jobs(NOW)
    assert len(ab) == 1 and ab[0].country == "JP" and ab[0].apply_url.endswith("/application")


def test_missing_board_is_reported_not_silently_empty():
    """CR-17: a wrong/removed board token (404) stops that source with a reason instead of looking like an empty
    feed ("end of results")."""
    from job_agent.replenish import SourceBlocked
    http, _ = _http({})
    with pytest.raises(SourceBlocked, match="board not found"):
        GreenhouseFeed("nope", "Nope", http).all_jobs(NOW)


def test_registry_respects_permissions_and_merges_profile_boards(synthetic_root):
    from job_agent.config import load_config
    (synthetic_root / "config" / "boards.yaml").write_text(
        "boards:\n  - {ats: greenhouse, board: exampleco, employer: Example Co}\n"
        "  - {ats: lever, board: other, employer: Other}\n", encoding="utf-8")
    (synthetic_root / "profile").mkdir()
    (synthetic_root / "profile" / "boards.yaml").write_text(
        "boards:\n  - {ats: ashby, board: mine, employer: Mine, domains: [careers.example.org]}\n", encoding="utf-8")
    (synthetic_root / "config" / "sources.yaml").write_text(
        "sources:\n  - {id: greenhouse_api, permitted: yes}\n  - {id: lever_api, permitted: unverified}\n"
        "  - {id: ashby_api, permitted: yes}\n", encoding="utf-8")
    cfg = load_config(synthetic_root / "config" / "preferences.yaml", root=synthetic_root)
    assert len(load_boards(cfg)) == 3
    http, _ = _http({})
    srcs, skipped = build_feed_sources(cfg, http)
    assert sorted(s.id for s in srcs) == ["ashby:mine", "greenhouse:exampleco"]
    assert skipped and "lever_api not permitted" in skipped[0]


# ------------------------------------------------------------------ verification
def _ver(routes, domains=None):
    http, net = _http(routes)
    return OfficialVerifier(http, ["newgrad-jobs.com", "jobright.ai"], domains or {}, now=NOW), net


def test_verify_aggregator_is_unverified_without_request():
    v, net = _ver({})
    r = v.verify({"canonical_apply_url": "https://jobright.ai/jobs/info/123", "title": "SWE", "employer": "X"})
    assert r.status == "UNVERIFIED" and r.method == "aggregator" and not net.calls


def test_verify_feed_listing_is_open_without_request():
    v, net = _ver({})
    r = v.verify({"canonical_apply_url": "https://job-boards.greenhouse.io/exampleco/jobs/101",
                  "source": "greenhouse:exampleco", "source_url": "https://www.example.org/careers?gh_jid=101",
                  "last_seen_official_at": ISO(2), "title": "Software Engineer, New Grad", "employer": "Example Co"})
    assert r.status == "OPEN" and r.method == "official_feed" and not net.calls
    assert set(r.allowed_hosts) == {"job-boards.greenhouse.io", "www.example.org"}


def test_verification_timestamp_never_renews_feed_listing():
    """CR-11: only an actual feed sighting counts. A fresh `last_verified_at` (written by verification itself or
    by a re-import from another source) must not keep a vanished listing OPEN without a check."""
    v, net = _ver({})
    r = v.verify({"canonical_apply_url": "https://job-boards.greenhouse.io/exampleco/jobs/101",
                  "source": "greenhouse:exampleco", "last_verified_at": ISO(1),
                  "last_seen_official_at": ISO(30), "title": "Software Engineer, New Grad", "employer": "Example Co"})
    assert r.method != "official_feed" and net.calls                    # falls through to the official API


def test_verify_greenhouse_api_open_closed_and_mismatch():
    url = "https://boards-api.greenhouse.io/v1/boards/exampleco/jobs/101"
    v, _ = _ver({url: (200, {"title": "Software Engineer, New Grad", "content": JUNIOR,
                             "absolute_url": "https://job-boards.greenhouse.io/exampleco/jobs/101"})})
    row = {"canonical_apply_url": "https://job-boards.greenhouse.io/exampleco/jobs/101", "source": "newgrad_jobs_export",
           "title": "Software Engineer, New Grad", "employer": "Example Co"}
    r = v.verify(row)
    assert r.status == "OPEN" and r.method == "official_api" and "sponsor" in r.jd_text
    assert v.verify({**row, "title": "Senior Data Scientist"}).status == "UNVERIFIED"
    v2, _ = _ver({})
    assert v2.verify(row).status == "CLOSED"


def test_verify_lever_ashby_workday():
    lv = "https://api.lever.co/v0/postings/exampleco/aaaaaaaa-1111-2222-3333-444444444444"
    v, _ = _ver({lv: (200, {"text": "Junior Cloud Engineer", "descriptionPlain": "Example Co builds clouds."}),
                 "https://api.ashbyhq.com/posting-api/job-board/exampleco": (200, ASHBY)})
    assert v.verify({"canonical_apply_url": "https://jobs.lever.co/exampleco/aaaaaaaa-1111-2222-3333-444444444444/apply",
                     "title": "Junior Cloud Engineer", "employer": "Example Co"}).status == "OPEN"
    assert v.verify({"canonical_apply_url": "https://jobs.ashbyhq.com/exampleco/dddddddd-1111-2222-3333-444444444444",
                     "title": "Software Engineer", "employer": "Example Co"}).status == "CLOSED"
    r = v.verify({"canonical_apply_url": "https://exampleco.wd5.myworkdayjobs.com/en-US/careers/job/1",
                  "title": "x", "employer": "Example Co"})
    assert r.status == "OPEN" and r.method == "official_ats_host_identity_only"


def test_verify_employer_domain_with_robots():
    page = "<html><h1>Backend Engineer</h1><p>Example Co, Amsterdam</p></html>"
    routes = {"https://careers.example.org/robots.txt": (200, "User-agent: *\nDisallow: /private/\n"),
              "https://careers.example.org/jobs/1": (200, page),
              "https://careers.example.org/jobs/2": (200, "<p>This position has been filled.</p> Example Co")}
    v, _ = _ver(routes, {"example": ["careers.example.org"]})
    base = {"title": "Backend Engineer", "employer": "Example Co"}
    assert v.verify({**base, "canonical_apply_url": "https://careers.example.org/jobs/1"}).status == "OPEN"
    assert v.verify({**base, "canonical_apply_url": "https://careers.example.org/jobs/2"}).status == "CLOSED"
    assert v.verify({**base, "canonical_apply_url": "https://careers.example.org/private/3"}).status == "UNVERIFIED"
    assert v.verify({**base, "canonical_apply_url": "https://other-site.net/jobs/1"}).method == "unknown_domain"
    # a host carrying the employer's own name is an employer page (robots + page checks still apply)
    assert v.verify({**base, "canonical_apply_url": "https://jobs.example.net/1"}).method in ("employer_page",
                                                                                         "official_api")


def test_verify_errors_are_unverified_not_closed():
    url = "https://boards-api.greenhouse.io/v1/boards/exampleco/jobs/101"
    v, _ = _ver({url: (503, "")})
    r = v.verify({"canonical_apply_url": "https://job-boards.greenhouse.io/exampleco/jobs/101", "title": "SWE",
                  "employer": "Example Co"})
    assert r.status == "UNVERIFIED" and r.method == "error"


# ------------------------------------------------------------------ newgrad export
def test_newgrad_csv_import(tmp_path):
    p = tmp_path / "export.csv"
    p.write_text("Position Title,Company,Location,Date,Apply,Qualifications,H1B Sponsored\n"
                 "Software Engineer,Example Co,\"San Francisco, CA\",2 hours ago,"
                 "https://job-boards.greenhouse.io/exampleco/jobs/101,Python,Yes\n"
                 "Data Engineer,Other Co,Remote,2026-12-01,https://jobright.ai/jobs/info/1,,\n"
                 ",Broken,,,,,\n", encoding="utf-8")
    jobs, notes = load_newgrad_csv(p, NOW)
    assert [j.title for j in jobs] == ["Software Engineer", "Data Engineer"]
    assert jobs[0].posted_at is None and jobs[0].aggregator_listed_at == ISO(2)    # aggregator date != publish
    assert jobs[0].country == "US" and jobs[1].country == "US"
    assert "H1B" not in jobs[0].jd_text and "Yes" not in jobs[0].jd_text          # aggregator claim not copied
    assert any("row 4" in n for n in notes) and any("aggregator" in n for n in notes)
    assert parse_date("garbage", NOW) is None


def test_aggregator_rows_never_selected_but_official_rows_enriched(synthetic_cfg, tmp_path):
    p = tmp_path / "export.csv"
    p.write_text("Position Title,Company,Location,Date,Apply\n"
                 "\"Software Engineer, New Grad\",Example Co,\"San Francisco, CA\",1 hour ago,"
                 "https://job-boards.greenhouse.io/exampleco/jobs/101\n"
                 "Backend Engineer,Other Co,\"Austin, TX\",1 hour ago,https://jobright.ai/jobs/info/1\n",
                 encoding="utf-8")
    jobs, _ = load_newgrad_csv(p, NOW)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    from job_agent.replenish import StaticSource
    api = "https://boards-api.greenhouse.io/v1/boards/exampleco/jobs/101"
    v, _ = _ver({api: (200, {"title": "Software Engineer, New Grad", "content": JUNIOR,
                              "first_published": ISO(2)})})       # the ATS states the publication time
    is_open = make_is_open(v, repo, enrich=lambda jid, jd: reclassify_with_jd(repo, synthetic_cfg, None, jid, jd))
    plan = ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("newgrad", jobs)],
                                   is_open=is_open).run(NOW)
    sel = plan.selected_now["US"]
    assert len(sel) == 1 and len(plan.unverified) == 1
    row = repo.conn.execute("SELECT tier, evidence_json FROM jobs WHERE id=?", (sel[0],)).fetchone()
    ev = json.loads(row["evidence_json"])
    assert row["tier"] == "P0" and ev["official_verification"]["status"] == "OPEN"     # P4 -> P0 after enrichment
    other = repo.conn.execute("SELECT status, needs_review, evidence_json FROM jobs WHERE id=?",
                              (plan.unverified[0],)).fetchone()
    assert other["status"] == "REVIEW" and json.loads(other["evidence_json"])["official_verification"]["method"] \
        == "aggregator"


def test_enrichment_can_reject_after_official_jd(synthetic_cfg):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    from p2util import make_job
    job = make_job(1, kind="P4", source_url="https://job-boards.greenhouse.io/exampleco/jobs/101")
    process_batch([job], synthetic_cfg, repo, None, NOW)
    from job_agent.resume import job_id_for
    assert reclassify_with_jd(repo, synthetic_cfg, None, job_id_for(job), "7+ years of experience required.") \
        == "REJECTED"


def test_feeds_drive_international_replenishment(synthetic_cfg):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    http, _ = _http({GH_URL: (200, GH), LV_URL: (200, LEVER), AB_URL: (200, ASHBY)})
    srcs = [GreenhouseFeed("exampleco", "Example Co", http), LeverFeed("exampleco", "Example Lever Co", http),
            AshbyFeed("exampleco", "Example Ashby Co", http)]
    v = OfficialVerifier(http, [], {}, now=NOW)
    plan = ReplenishmentController(synthetic_cfg, repo, None, srcs, is_open=make_is_open(v, repo)).run(NOW)
    assert plan.intl_distribution == {"NL": 1, "DE": 1, "JP": 1} and len(plan.selected_now["US"]) == 1
    assert sum(plan.gap.values()) == 26

"""New-Grad-2027 list, Japan Dev sitemap leads, official-board probing, incremental scans, source report."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from job_agent.board_probe import BoardProbe, slug_candidates
from job_agent.db import Repo
from job_agent.discovery import _prune_slot_caches, pending_queue, scan, slot_of, source_report, source_report_md
from job_agent.jobstore import is_lead
from job_agent.pipeline import process_batch
from job_agent.replenish import StaticSource
from job_agent.sources.ats_feeds import GreenhouseFeed
from job_agent.sources.curated_lists import SimplifyListingsFeed, SitemapJobLeads
from job_agent.sources.http import HttpClient, Response
from job_agent.verify import OfficialVerifier
from p2util import JD, NOW, make_job

HOSTS = ["raw.githubusercontent.com", "japan-dev.com", "evil.example", "boards-api.greenhouse.io",
         "api.ashbyhq.com", "api.lever.co"]
VANSH_URL = "https://raw.githubusercontent.com/vanshb03/New-Grad-2027/dev/.github/scripts/listings.json"


def _http(routes, calls=None):
    def net(url, headers, timeout):
        if calls is not None:
            calls.append(url)
        st, body = routes.get(url, (404, ""))
        b = body if isinstance(body, str) else json.dumps(body)
        return Response(st, url, b.encode(), {})
    return HttpClient(HOSTS, transport=net, min_interval_s=0, sleep=lambda s: None)


def ts(h: float) -> int:
    return int((NOW - timedelta(hours=h)).timestamp())


VANSH = [
    {"id": "v1", "company_name": "Acme Robotics", "title": "Software Engineer - New Grad 2027",
     "locations": ["San Francisco, CA"], "url": "https://go.vansh.nyc/1Zm", "active": True, "is_visible": True,
     "date_posted": ts(2), "date_updated": ts(0.1), "sponsorship": "Offers Sponsorship", "source": "vanshb03"},
    {"id": "v2", "company_name": "Old Co", "title": "New Grad Software Engineer", "locations": ["Austin, TX"],
     "url": "https://go.vansh.nyc/2Ab", "active": False, "is_visible": True, "date_posted": ts(900)},
]


# ------------------------------------------------------------------ New-Grad-2027 list
def test_newgrad_2027_rows_are_undated_leads_with_short_links():
    f = SimplifyListingsFeed("newgrad_2027", VANSH_URL, _http({VANSH_URL: (200, VANSH)}), countries=["US", "CA"])
    jobs = f.all_jobs(NOW)
    assert [j.employer for j in jobs] == ["Acme Robotics"] and f.early_career
    j = jobs[0]
    assert j.source == "newgrad_list:newgrad_2027" and j.source_url == "https://go.vansh.nyc/1Zm"
    assert j.posted_at is None and j.aggregator_listed_at and j.source_updated_at       # list dates only
    assert "Sponsorship" not in j.jd_text and is_lead(j.source, j.source_url)


def test_short_links_are_never_followed_and_never_selected(synthetic_cfg):
    calls: list[str] = []
    http = _http({VANSH_URL: (200, VANSH)}, calls)
    v = OfficialVerifier(http, ["go.vansh.nyc"], {}, now=NOW)
    f = SimplifyListingsFeed("newgrad_2027", VANSH_URL, http, countries=["US"])
    row = {"canonical_apply_url": f.all_jobs(NOW)[0].source_url, "title": "x", "employer": "y"}
    assert v.verify(row).status == "UNVERIFIED" and not any("go.vansh.nyc" in c for c in calls)


def test_configured_sources_include_newgrad_2027_and_japan_dev_sitemap(synthetic_cfg):
    from job_agent.sources.registry import build_feed_sources, load_sources_cfg
    from job_agent.util import PROJECT_ROOT
    import shutil
    shutil.copy(PROJECT_ROOT / "config" / "sources.yaml", synthetic_cfg.path("config/sources.yaml"))
    ids = {s.id for s in build_feed_sources(synthetic_cfg, _http({}))[0]}
    assert {"newgrad_list:newgrad_2027", "newgrad_list:simplify_newgrad", "sitemap:japan_dev", "atom:tokyodev"} <= ids
    access = {s["id"]: s.get("access") for s in load_sources_cfg(synthetic_cfg)["sources"]}
    assert access["linkedin"] == "blocked" and access["indeed"] == "blocked"
    assert access["newgrad_jobs"] == "manual_export" and access["wellfound"] == "manual_import"
    assert access["newgrad_2027"] == "automated" and access["simplify"] == "unsupported"


# ------------------------------------------------------------------ sitemap leads
SM_INDEX = """<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<sitemap><loc>https://japan-dev.com/cdn/sitemaps/sitemap.xml</loc></sitemap>
<sitemap><loc>https://evil.example/other.xml</loc></sitemap></sitemapindex>"""
SM_CHILD = """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://japan-dev.com/jobs/acme-kk/acme-kk-backend-engineer-golang-tokyo-ab12cd</loc>
<lastmod>2026-12-01</lastmod></url>
<url><loc>https://japan-dev.com/jobs/acme-kk/acme-kk-sales-director-osaka-zz99yy</loc></url>
<url><loc>https://japan-dev.com/blog/some-post</loc></url></urlset>"""


def test_sitemap_leads_same_site_only_titles_from_slug_no_dates():
    calls: list[str] = []
    http = _http({"https://japan-dev.com/sitemap.xml": (200, SM_INDEX),
                  "https://japan-dev.com/cdn/sitemaps/sitemap.xml": (200, SM_CHILD),
                  "https://evil.example/other.xml": (200, SM_CHILD)}, calls)
    f = SitemapJobLeads("japan_dev", "https://japan-dev.com/sitemap.xml", http, countries=["JP"])
    jobs = f.all_jobs(NOW)
    assert not any("evil.example" in c for c in calls)                # child sitemaps on the same host only
    assert [(j.employer, j.title, j.location) for j in jobs] == [("Acme Kk", "Backend Engineer Golang Tokyo", "Tokyo")]
    j = jobs[0]
    assert j.country == "JP" and j.posted_at is None and j.aggregator_listed_at is None
    assert j.source_updated_at == "2026-12-01T00:00:00Z" and j.source == "sitemap:japan_dev"


def test_sitemap_with_dtd_is_refused():
    from job_agent.replenish import SourceTransient
    bad = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "x">]><urlset/>'
    f = SitemapJobLeads("japan_dev", "https://japan-dev.com/sitemap.xml",
                        _http({"https://japan-dev.com/sitemap.xml": (200, bad)}), countries=["JP"])
    with pytest.raises(SourceTransient):
        f.all_jobs(NOW)


# ------------------------------------------------------------------ board probe
GH = "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=true"


def _gh_board(title: str, jd: str) -> dict:
    return {"jobs": [{"id": 4242, "title": title, "location": {"name": "San Francisco, CA"},
                      "first_published": (NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "absolute_url": "https://job-boards.greenhouse.io/acme-robotics/jobs/4242", "content": jd}]}


def _lead_repo(synthetic_cfg):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    f = SimplifyListingsFeed("newgrad_2027", VANSH_URL, _http({VANSH_URL: (200, VANSH)}), countries=["US"])
    process_batch(f.all_jobs(NOW), synthetic_cfg, repo, None, NOW)
    return repo


def test_slug_candidates():
    assert slug_candidates("Acme Robotics, Inc.") == ["acmerobotics", "acme-robotics"]


def test_probe_attaches_official_posting_and_merges_lead(synthetic_cfg):
    repo = _lead_repo(synthetic_cfg)
    jd = "Acme Robotics builds robots. " + JD["P2"]
    calls: list[str] = []
    http = _http({GH.format("acme-robotics"): (200, _gh_board("Software Engineer (New Grad 2027)", jd))}, calls)
    res = BoardProbe(synthetic_cfg, repo, http, max_employers=5).run(NOW)
    assert res.boards_found == {"Acme Robotics": "greenhouse:acme-robotics"} and res.merged_leads == 1
    rows = repo.conn.execute("SELECT * FROM jobs").fetchall()
    assert len(rows) == 1 and rows[0]["source"] == "greenhouse:acme-robotics"
    assert rows[0]["posted_confidence"] == "high" and rows[0]["aggregator_listed_at"]
    assert not any("go.vansh.nyc" in c for c in calls)
    # cached: a second run the same week makes no requests for that employer
    calls.clear()
    BoardProbe(synthetic_cfg, repo, http, max_employers=5).run(NOW)
    assert not any("acmerobotics" in c for c in calls)


def test_probe_ignores_same_slug_board_of_another_company(synthetic_cfg):
    repo = _lead_repo(synthetic_cfg)
    http = _http({GH.format("acmerobotics"): (200, _gh_board("Software Engineer - New Grad 2027",
                                                              "Other Corp builds things. " + JD["P2"]))})
    res = BoardProbe(synthetic_cfg, repo, http, max_employers=5).run(NOW)
    assert res.boards_found == {} and repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    neg = json.loads(synthetic_cfg.path("data/board_probe.json").read_text())
    assert neg["acme robotics"]["board"] is None                       # negative result cached


# ------------------------------------------------------------------ incremental scan
def _scan_setup(synthetic_cfg, jobs_json):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    calls: list[str] = []
    routes = {GH.format("acme"): (200, jobs_json)}
    http = _http(routes, calls)
    http.cache_dir = synthetic_cfg.path("data/feed_cache")
    src = GreenhouseFeed("acme", "Acme", http, countries=["US", "DE"])
    return repo, http, src, calls


def _gh_jobs(n_fresh: int = 1) -> dict:
    jobs = []
    for i in range(n_fresh):
        jobs.append({"id": 100 + i, "title": "Software Engineer, New Grad", "location": {"name": "Austin, TX"},
                     "first_published": (NOW - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "absolute_url": f"https://job-boards.greenhouse.io/acme/jobs/{100 + i}", "content": JD["P2"]})
    jobs.append({"id": 900, "title": "Software Engineer", "location": {"name": "Austin, TX"},
                 "first_published": (NOW - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/900", "content": JD["P2"] + " old"})
    return {"jobs": jobs}


def test_scan_queues_only_fresh_eligible_and_respects_intervals(synthetic_cfg):
    repo, http, src, calls = _scan_setup(synthetic_cfg, _gh_jobs())
    rep = scan(synthetic_cfg, repo, None, http, NOW, sources=[src])
    assert rep.totals()["new"] == 2 and len(rep.queued) == 1 and rep.queued[0]["bucket"] == "<1h"
    assert [q["job_id"] for q in pending_queue(repo)] == [rep.queued[0]["job_id"]]
    assert len(calls) == 1
    # 10 minutes later: not due (default 30 min per ATS board) -> no request at all
    rep2 = scan(synthetic_cfg, repo, None, http, NOW + timedelta(minutes=10), sources=[src])
    assert rep2.sources[0].status == "skipped_not_due" and len(calls) == 1
    # 40 minutes later: due again, new slot -> a fresh request (not the morning cache); nothing re-queued
    rep3 = scan(synthetic_cfg, repo, None, http, NOW + timedelta(minutes=40), sources=[src])
    assert rep3.sources[0].status == "ok" and len(calls) == 2 and rep3.queued == []
    assert repo.conn.execute("SELECT COUNT(*) FROM events WHERE stage='engine_call'").fetchone()[0] == 0


def test_scan_never_queues_aggregator_or_unknown_dates(synthetic_cfg):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    lead = make_job(1, prefix="agg", posted_at=None, aggregator_listed_at=(NOW - timedelta(minutes=5)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"))
    undated = make_job(2, prefix="und", posted_at=None)
    rep = scan(synthetic_cfg, repo, None, _http({}), NOW, sources=[StaticSource("syn", [lead, undated])])
    assert rep.queued == []


def test_blocked_source_not_retried_same_day(synthetic_cfg):
    repo, http, src, calls = _scan_setup(synthetic_cfg, {})
    http.transport = lambda u, h, t: (calls.append(u), Response(403, u, b"", {}))[1]
    scan(synthetic_cfg, repo, None, http, NOW, sources=[src])
    scan(synthetic_cfg, repo, None, http, NOW + timedelta(hours=2), sources=[src])
    assert len(calls) == 1
    st = repo.conn.execute("SELECT * FROM scan_state").fetchone()
    assert st["last_status"] == "stopped" and "403" in st["last_error"]


def test_slot_and_cache_pruning(synthetic_cfg):
    assert slot_of(NOW, synthetic_cfg) == "-s1200"                     # 12:00 LA, 20-minute slots
    assert slot_of(NOW + timedelta(minutes=19), synthetic_cfg) == "-s1200"
    assert slot_of(NOW + timedelta(minutes=21), synthetic_cfg) == "-s1220"
    root = synthetic_cfg.path("data/feed_cache")
    for name in ("2026-12-08", "2026-12-08-s1100", "2026-12-08-s1120", "2026-12-08-s1140"):
        (root / name).mkdir(parents=True)
    _prune_slot_caches(synthetic_cfg, 2)
    assert sorted(p.name for p in root.iterdir()) == ["2026-12-08", "2026-12-08-s1120", "2026-12-08-s1140"]


def test_interval_bounds_are_validated(synthetic_cfg):
    from job_agent.config import DiscoveryCfg
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        DiscoveryCfg(interval_minutes=5)
    with pytest.raises(ValidationError):
        DiscoveryCfg(interval_minutes=45)


# ------------------------------------------------------------------ source report
def test_source_report_lists_access_and_timestamp_support(synthetic_cfg):
    import shutil
    from job_agent.util import PROJECT_ROOT
    shutil.copy(PROJECT_ROOT / "config" / "sources.yaml", synthetic_cfg.path("config/sources.yaml"))
    repo, http, src, calls = _scan_setup(synthetic_cfg, _gh_jobs())
    scan(synthetic_cfg, repo, None, http, NOW, sources=[src])
    rows = {r["id"]: r for r in source_report(synthetic_cfg, repo)}
    assert rows["newgrad_2027"]["timestamps"] == "aggregator listing date only"
    assert rows["greenhouse_api"]["timestamps"].startswith("publication")
    md = source_report_md(list(rows.values()))
    assert "| linkedin | blocked |" in md and "| japan_dev | automated |" in md

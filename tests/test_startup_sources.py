"""Multi-source startup discovery: YC public pages, Product Hunt (exploratory), startup alert emails, manual import,
research of the company's own site, ranking with source diversity, records with and without a verified contact."""
from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from job_agent import outreach as O
from job_agent import outreach_rank as K
from job_agent import startup_sources as SS
from job_agent.mail.message import MailMessage
from job_agent.resources import ResourceManager

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)


@pytest.fixture
def repo(synthetic_cfg):
    from job_agent.db import Repo
    return Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


def _yc_page(props: dict) -> str:
    return f'<div id="app" data-page="{html.escape(json.dumps({"props": props}))}"></div>'


def _posting(pid, title, exp="Any (new grads ok)", visa="Will sponsor", typ="Full-time", created="5 days"):
    return {"id": pid, "title": title, "url": f"/companies/acme/jobs/{pid}-x", "location": "San Francisco, CA, US",
            "type": typ, "minExperience": exp, "visa": visa, "skills": ["Python", "TypeScript"], "createdAt": created,
            "applyUrl": "https://account.ycombinator.com/authenticate?continue=x"}


# ------------------------------------------------------------------ YC
def test_yc_targets_by_focus_region_and_recency():
    cos = [{"slug": "acme", "name": "Acme", "website": "https://acme.dev", "tags": ["AI", "Developer Tools"],
            "regions": ["United States of America"], "stage": "Early", "batch": "Summer 2025"},
           {"slug": "shoe", "name": "Shoe", "website": "https://shoe.com", "tags": ["Consumer"],
            "regions": ["United States of America"], "stage": "Early", "batch": "Summer 2025"},
           {"slug": "far", "name": "Far", "website": "https://far.io", "tags": ["AI"], "regions": ["India"],
            "stage": "Early", "batch": "Summer 2025"},
           {"slug": "old", "name": "Old", "website": "https://old.io", "tags": ["Infrastructure"],
            "regions": ["Remote"], "stage": "Growth", "batch": "Winter 2012"}]
    got = [c["slug"] for c in SS.yc_targets(cos, countries=["US"], limit=5, skip_slugs=set())]
    assert got == ["acme", "old"]                       # off-focus and off-region companies are left out
    assert [c["slug"] for c in SS.yc_targets(cos, countries=["US"], limit=5, skip_slugs={"acme"})] == ["old"]


def test_yc_posting_rules_keep_eligibility():
    ok = _posting(1, "Software Engineer")
    assert SS.posting_check(ok, max_years=2, authorized=[]) is None
    assert "visa" in SS.posting_check(_posting(2, "Backend Engineer", visa="US citizen/visa only"),
                                      max_years=2, authorized=[])
    assert SS.posting_check(_posting(2, "Backend Engineer", visa="US citizen/visa only"),
                            max_years=2, authorized=["US"]) is None
    assert "3+ years" in SS.posting_check(_posting(3, "Full Stack Engineer", exp="3+ years"), max_years=2,
                                          authorized=[])
    assert SS.posting_check(_posting(4, "Senior Software Engineer"), max_years=2, authorized=[]) == "senior role"
    assert SS.posting_check(_posting(5, "Account Executive"), max_years=2, authorized=[]) == \
        "no target engineering role"
    assert "not full-time" in SS.posting_check(_posting(6, "Software Engineer", typ="Internship"), max_years=2,
                                               authorized=[])
    best, why = SS.best_posting([_posting(7, "Software Engineer"), _posting(8, "AI Engineer"),
                                 _posting(9, "Senior Backend Engineer")], max_years=2, authorized=[])
    assert best["title"] == "AI Engineer" and len(why) == 1
    assert SS.created_days("about 1 month") == 30 and SS.created_days("12 days") == 12
    assert SS.created_days("?") is None
    assert SS.yc_detail_check("You must be a U.S. citizen to apply.", "US", []).startswith("citizenship")
    assert SS.yc_detail_check("We will not sponsor visas for this role.", "US", []).startswith("no visa")
    assert SS.yc_detail_check("Build agents in Python.", "US", []) is None


# ------------------------------------------------------------------ Product Hunt
PH_FEED = """<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><id>tag:www.producthunt.com,2005:Post/101</id><published>2026-12-16T10:00:00-08:00</published>
<link rel="alternate" type="text/html" href="https://www.producthunt.com/products/acme?utm_x=1"/><title>Acme</title>
<content type="html">&lt;p&gt;AI agents for backend ops&lt;/p&gt;&lt;p&gt;&lt;a href="https://www.producthunt.com/r/p/101"&gt;Link&lt;/a&gt;&lt;/p&gt;</content></entry>
<entry><id>tag:www.producthunt.com,2005:Post/102</id><published>2026-12-16T11:00:00-08:00</published>
<link rel="alternate" type="text/html" href="https://www.producthunt.com/products/plant"/><title>Plant Diary</title>
<content type="html">&lt;p&gt;Water your plants&lt;/p&gt;</content></entry>
<entry><id>tag:www.producthunt.com,2005:Post/103</id><published>2026-12-16T12:00:00-08:00</published>
<link rel="alternate" type="text/html" href="https://www.producthunt.com/products/zeta"/><title>Zeta</title>
<content type="html">&lt;p&gt;Developer tools for LLM evals&lt;/p&gt;</content></entry></feed>"""


def test_product_hunt_is_exploratory_and_never_resolved_by_bypass(repo):
    entries = SS.ph_entries(PH_FEED)
    assert [e["post_id"] for e in entries] == ["101", "102", "103"] and entries[0]["url"].endswith("/products/acme")
    res = SS.collect_product_hunt(repo, lambda u, **k: PH_FEED, Path("."), now=NOW,
                                  yc_sites={"acme": "https://acme.dev"})
    assert res == {"entries": 3, "on_topic": 2}                       # "Water your plants": off topic
    assert SS.lead(repo, "product_hunt:101")["website"] == "https://acme.dev"       # known from the YC list
    z = SS.lead(repo, "product_hunt:103")
    assert z["status"] == "UNRESOLVED" and "403" in z["reject_reason"] and z["website"] is None
    assert K.rank({"post_id": "1", "headline": "Acme | AI", "text": ""}, {"site_ok": True, "email_on_source": True,
                                                                          "job_urls": ["x"], "excluded": []},
                  source="product_hunt")["category"] == "EXPLORATORY_OUTREACH"


# ------------------------------------------------------------------ alert emails
def _msg(sender, subject, anchors):
    return MailMessage("m1", sender, "", ["me@example.com"], subject, "2026-12-16T09:00:00+00:00", "", "",
                       [], anchors)


def test_startup_alerts_parse_without_fetching_the_platform():
    wf = _msg("jobs@mail.wellfound.com", "New jobs for you",
              [("https://wellfound.com/jobs/12345-ai-engineer?utm=1", "AI Engineer", "Zeta · Remote (US)"),
               ("https://wellfound.com/jobs/1-x", "View all jobs", ""),
               ("https://wellfound.com/jobs/2-x", "Head of Sales", "Zeta · Remote")])
    got = SS.parse_startup_alert(wf, set())
    assert [(g["board"], g["company"], g["title"], g["url"]) for g in got] == \
        [("wellfound", "Zeta", "AI Engineer", "https://wellfound.com/jobs/12345-ai-engineer")]
    li = [("https://www.linkedin.com/comm/jobs/view/999?trk=x", "Software Engineer", "BigCo · New York, NY")]
    assert SS.parse_startup_alert(_msg("jobalerts-noreply@linkedin.com", "Software engineer: new jobs", li),
                                  set()) == []                          # not a startup search, not a YC company
    assert SS.parse_startup_alert(_msg("jobalerts-noreply@linkedin.com", "\"AI startup\" software engineer", li),
                                  set())[0]["company"] == "BigCo"
    hs = _msg("noreply@joinhandshake.com", "Jobs picked for you",
              [("https://app.joinhandshake.com/stu/jobs/777", "Full Stack Engineer, New Grad", "Beta Labs\nBoston")])
    assert SS.parse_startup_alert(hs, set())[0]["board"] == "handshake"
    assert SS.parse_startup_alert(_msg("someone@example.com", "hi", li), set()) == []


def test_manual_import_csv(repo, tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "leads.csv").write_text(
        "url,company,website,title,note\n"
        "https://www.linkedin.com/posts/jane_hiring-activity-1,Kappa,https://kappa.ai,,We're hiring founding engineers\n"
        "https://www.linkedin.com/company/lambda-x,Lambda X,,,\n", encoding="utf-8")
    assert SS.collect_manual(repo, inbox, now=NOW, yc_sites={}) == {"rows": 2}
    k = SS.lead(repo, "manual:kappa")
    assert k["status"] == "NEW" and k["data"]["kind"] == "founder_post" and "founding engineers" in k["hiring_evidence"]
    assert SS.lead(repo, "manual:lambdax")["status"] == "UNRESOLVED"
    assert not (inbox / "leads.csv").exists() and (inbox / "leads.csv.done").exists()


def test_diversity_swaps_in_a_third_source_only_within_quality_gap():
    def r(k, src, s, cat="ACTIVE_HIRING"):
        return {"key": k, "source": src, "category": cat, "score": s, "excluded": [], "company_key": k}
    rows = [r("h1", "hn", 80), r("h2", "show_hn", 78, "EXPLORATORY_OUTREACH"), r("h3", "hn", 77),
            r("y1", "yc", 70), r("w1", "alert:wellfound", 66), r("p1", "product_hunt", 50)]
    picks = K.recommend(rows, max_n=4, min_score=55, min_sources=3)
    assert {K.source_family(p["source"]) for p in picks} == {"hn", "yc", "alert:wellfound"}
    far = [r("h1", "hn", 90), r("h2", "hn", 88), r("y1", "yc", 60)]
    assert {p["key"] for p in K.recommend(far, max_n=2, min_score=55, min_sources=3)} == {"h1", "h2"}


# ------------------------------------------------------------------ end to end (fake network)
def _network():
    yc = [{"slug": "acme", "name": "Acme", "website": "https://acme.dev", "tags": ["AI", "Developer Tools"],
           "regions": ["United States of America"], "stage": "Early", "batch": "Summer 2025", "team_size": 8,
           "one_liner": "Agents for backend ops", "status": "Active", "industry": "B2B"},
          {"slug": "nope", "name": "Nope", "website": "https://nope.io", "tags": ["AI"], "regions": ["Remote"],
           "stage": "Early", "batch": "Summer 2025", "status": "Active"}]
    acme_props = {"company": {"name": "Acme", "website": "https://acme.dev", "location": "San Francisco, CA",
                              "country": "US", "linkedin_url": "https://www.linkedin.com/company/acme",
                              "founders": [{"full_name": "Ann Lee", "title": "CEO",
                                            "linkedin_url": "https://www.linkedin.com/in/annlee"}],
                              "hiring_description": "Acme builds AI agents and APIs for backend teams."},
                  "jobPostings": [{**_posting("A1", "AI Engineer"), "url": "/companies/acme/jobs/A1-ai-engineer"},
                                  {**_posting("A2", "Account Executive"), "url": "/companies/acme/jobs/A2-ae"}]}
    nope_props = {"company": {"name": "Nope", "website": "https://nope.io"},
                  "jobPostings": [_posting("N1", "Backend Engineer", visa="US citizen/visa only")]}
    pages = {
        SS.YC_HIRING_API: json.dumps(yc),
        "https://www.ycombinator.com/companies/acme/jobs": _yc_page(acme_props),
        "https://www.ycombinator.com/companies/nope/jobs": _yc_page(nope_props),
        "https://www.ycombinator.com/companies/acme/jobs/A1-ai-engineer":
            _yc_page({"job": {"description": "Build LLM agents in Python and TypeScript. New grads welcome."}}),
        SS.PH_FEED: PH_FEED,
        "https://acme.dev": '<meta name="description" content="Acme is an AI agent platform for backend teams.">'
                            '<a href="/team">Team</a>' + "Acme " * 60,
        "https://acme.dev/team": "<p>Ann Lee, CEO</p> ann@acme.dev",
        "https://zeta.dev": '<meta name="description" content="Zeta builds developer tools for LLM evals.">'
                            '<a href="https://boards.greenhouse.io/zeta">Careers</a>' + "Zeta " * 60,
        "https://boards-api.greenhouse.io/v1/boards/zeta/jobs":
            json.dumps({"jobs": [{"title": "AI Engineer", "absolute_url": "https://boards.greenhouse.io/zeta/jobs/5"},
                                 {"title": "Staff Engineer", "absolute_url": "https://boards.greenhouse.io/zeta/jobs/6"}]}),
        "https://hn.algolia.com": json.dumps({"hits": []}),
    }
    calls = []

    def fetch(url, cache=None, **kw):
        calls.append(url)
        if cache is not None and Path(cache).is_file():
            return Path(cache).read_text(encoding="utf-8")
        key = next((k for k in pages if url == k or url.rstrip("/") == k), None)
        if key is None and "hn.algolia.com" in url:
            key = "https://hn.algolia.com"
        if key is None:
            raise OSError(f"404 {url}")
        if cache is not None:
            Path(cache).parent.mkdir(parents=True, exist_ok=True)
            Path(cache).write_text(pages[key], encoding="utf-8")
        return pages[key]
    return fetch, calls


def test_discover_research_and_batch_by_source(synthetic_cfg, synthetic_root):
    from job_agent.db import Repo
    from job_agent.outreach_recommend import build_batch
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    rm = ResourceManager(synthetic_cfg, root=synthetic_root, probe=lambda: 9 * 1024.0)
    fetch, calls = _network()
    alert = _msg("jobs@mail.wellfound.com", "New jobs for you",
                 [("https://wellfound.com/jobs/12345-ai-engineer", "AI Engineer", "Zeta · Remote (US)")])
    inbox = synthetic_cfg.path("data/outreach_research/inbox")
    inbox.mkdir(parents=True)
    (inbox / "a.csv").write_text("url,company,website,title,note\nhttps://www.linkedin.com/company/zeta,Zeta,"
                                 "https://zeta.dev,,\n", encoding="utf-8")
    out = SS.discover(synthetic_cfg, repo, rm, fetch=fetch, now=NOW, messages=[alert], log=lambda s: None)
    assert out["yc"]["eligible_openings"] == 1 and out["alerts"]["leads_by_board"] == {"wellfound": 1}
    assert not any("wellfound.com" in u or "linkedin.com" in u or "account.ycombinator" in u for u in calls)
    assert not any("/r/p/" in u or "/products/" in u for u in calls)              # Product Hunt pages: never
    acme = SS.lead(repo, "yc:acme")
    assert acme["status"] == "RESEARCHED" and acme["opening_verified"] == 1 and acme["contact_email"] == "ann@acme.dev"
    assert acme["job_url"] == "https://www.ycombinator.com/companies/acme/jobs/A1-ai-engineer"
    assert SS.lead(repo, "yc:nope")["status"] == "REJECTED" and "visa" in SS.lead(repo, "yc:nope")["reject_reason"]
    zeta = SS.lead(repo, "alert:wellfound:zeta")
    assert zeta["opening_verified"] == 1 and zeta["job_url"] == "https://boards.greenhouse.io/zeta/jobs/5"
    assert zeta["contact_email"] is None
    assert SS.lead(repo, "manual:zeta")["status"] == "DUPLICATE"                  # same company, other source

    synthetic_cfg.outreach.daily_max, synthetic_cfg.outreach.manual_max = 5, 3
    rep = build_batch(synthetic_cfg, repo, day="2026-12-17", rm=rm, fetch=fetch, now=NOW, min_score=40,
                      log=lambda s: None)
    by = {p["company"]: p for p in rep["picks"]}
    assert set(by) == {"Acme", "Zeta"}
    rows = {r["company"]: r for r in O.queue(repo, "2026-12-17")}
    a, z = rows["Acme"], rows["Zeta"]
    assert a["contact_email"] == "ann@acme.dev" and a["verified_at"] and a["category"] == "ACTIVE_HIRING"
    assert a["discovery_platform"] == "YC Work at a Startup" and a["draft_id"] is None
    assert z["contact_id"] is None and z["review_status"] == "RESEARCH" and z["job_url"].startswith("https://boards")
    assert z["uncertainties"][0].startswith("No verified professional contact: apply at https://boards.greenhouse.io")
    assert SS.lead(repo, "yc:acme")["status"] == "PICKED"
    stats = {s["source"]: s for s in SS.source_stats(repo)}
    assert stats["yc"]["companies"] == 2 and stats["yc"]["openings"] == 1 and stats["yc"]["picked"] == 1
    assert stats["alert:wellfound"]["manual"] == 1 and stats["manual"]["duplicates"] == 1
    assert any("visa" in r for r, _ in stats["yc"]["reasons"])
    rep2 = build_batch(synthetic_cfg, repo, day="2026-12-17", rm=rm, fetch=fetch, now=NOW, min_score=40,
                       log=lambda s: None)
    assert rep2["picks"] == []                                                   # never picked twice




def test_outreach_page_shows_source_statistics(synthetic_cfg, tmp_path):
    import pytest as _p
    _p.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import job_agent.cli  # noqa: F401
    from job_agent.dashboard.app import create_app
    from job_agent.db import Repo
    repo = Repo(tmp_path / "dash.sqlite3")
    SS.upsert_lead(repo, "yc:acme", NOW, source="yc", company="Acme", website="https://acme.dev",
                   opening_verified=1, status="QUALIFIED")
    SS.upsert_lead(repo, "yc:nope", NOW, source="yc", company="Nope", status="REJECTED",
                   reject_reason="no eligible opening: Backend Engineer: no visa sponsorship (US citizen/visa only)")
    c = TestClient(create_app(synthetic_cfg, repo, "tok"), base_url="http://127.0.0.1:8765")
    c.get("/login?token=tok", follow_redirects=False)
    r = c.get("/outreach")
    assert r.status_code == 200 and "YC Work at a Startup" in r.text
    assert "no eligible opening: no visa sponsorship (1)" in r.text


# ------------------------------------------------------------------ YC tags vs the posting's own description
def test_yc_tag_conflicts_with_the_description_are_flagged():
    p = _posting(1, "Software Engineer")                                   # tags: new grads ok, will sponsor
    got, need = SS.yc_tag_conflicts(p, "You have 3+ years of professional software experience.", "US")
    assert need == 3 and len(got) == 1 and "new grads ok" in got[0] and "3+ years" in got[0]
    got, _ = SS.yc_tag_conflicts(p, "Build agents. We are unable to sponsor visas for this role.", "US")
    assert len(got) == 1 and got[0].startswith("visa")
    got, _ = SS.yc_tag_conflicts(_posting(2, "Backend Engineer", visa="US citizen/visa only"),
                                 "We sponsor visas for strong candidates.", "US")
    assert len(got) == 1 and got[0].startswith("visa")
    assert SS.yc_tag_conflicts(p, "Build LLM agents. New grads welcome.", "US") == ([], None)
    assert SS.yc_tag_conflicts(p, "3+ years of experience is a plus.", "US") == ([], None)   # preferred only


def _yc_fetch(desc: str):
    fetch, calls = _network()
    url = "https://www.ycombinator.com/companies/acme/jobs/A1-ai-engineer"

    def f(u, cache=None, **kw):
        return _yc_page({"job": {"description": desc}}) if u == url else fetch(u, cache=cache, **kw)
    return f


def test_yc_description_years_override_a_lenient_tag(synthetic_cfg, repo, tmp_path):
    SS.collect_yc(synthetic_cfg, repo, _yc_fetch("Requirements:\nYou have 3+ years of backend experience."),
                  tmp_path, now=NOW, limit=5, log=lambda s: None)
    acme = SS.lead(repo, "yc:acme")
    assert acme["status"] == "REJECTED" and "3+ years" in acme["reject_reason"]
    assert "new grads ok" in acme["reject_reason"]                         # the conflict is named, not hidden


def test_yc_conflict_within_the_limit_is_kept_flagged_and_not_early_career(synthetic_cfg, repo, tmp_path):
    SS.collect_yc(synthetic_cfg, repo, _yc_fetch("Requirements:\nYou have 2+ years of backend experience."),
                  tmp_path, now=NOW, limit=5, log=lambda s: None)
    acme = SS.lead(repo, "yc:acme")
    assert acme["status"] == "NEW" and acme["data"]["tag_conflicts"]
    assert "tag conflict" in acme["hiring_evidence"]
    SS.upsert_lead(repo, "yc:acme", NOW, status="RESEARCHED")
    cand, _, _ = next(x for x in SS.lead_inputs(repo) if x[2]["key"] == "yc:acme")
    assert cand["early_career"] is False and "new grad" not in (cand["headline"] + cand["text"]).lower()
    assert not K.rank(cand, {"job_urls": ["u"], "site_ok": True}, source="yc", now=NOW)["early"]

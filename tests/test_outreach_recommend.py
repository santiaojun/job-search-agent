"""Outreach recommendation: weighted ranking, exploratory research from company sites, batch population."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from job_agent import outreach as O
from job_agent import outreach_rank as K
from job_agent import research_sites as S
from job_agent.outreach_recommend import build_batch, company_name, product_sentence
from job_agent.resources import Checkpoint, ResourceManager

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def _a(**kw):
    base = {"site_ok": True, "name_on_site": True, "job_urls": [], "email_on_source": True, "excluded": []}
    return {**base, **kw}


# ------------------------------------------------------------------ ranking
def test_alignment_and_early_career_outweigh_recency():
    fresh_senior = {"post_id": "1", "headline": "Acme | Senior Sales Engineer | London", "text": "Sell things.",
                    "posted_at": "2026-12-14T00:00:00Z"}
    older_fit = {"post_id": "2", "headline": "Beta | Backend / AI engineer, new grads welcome | Remote (US)",
                 "text": "We build LLM agents and distributed APIs in Python.", "posted_at": "2026-11-01T00:00:00Z",
                 "contact_name": "Ann", "contact_role": "CTO"}
    a, b = K.rank(fresh_senior, _a(), source="hn", now=NOW), K.rank(older_fit, _a(), source="hn", now=NOW)
    assert b["score"] > a["score"] and b["score"] >= 70
    assert b["components"]["recency"] < a["components"]["recency"]
    assert any("Early-career" in r for r in b["reasons"]) and any("Technical alignment" in r for r in b["reasons"])
    assert "role is outside the US: check work authorization there" in a["verify"]


def test_rank_sponsorship_start_date_and_exclusions():
    c = {"post_id": "3", "headline": "Co | Software Engineer | NYC", "text": "We sponsor visas. Start ASAP.",
         "posted_at": "2026-12-01"}
    r = K.rank(c, _a(), source="hn", now=NOW)
    assert r["components"]["sponsorship"] == 10 and r["sponsorship"].startswith("Stated")
    assert r["components"]["start_date"] == 2 and "they want someone to start soon" in r["verify"]
    assert K.rank(c, _a(excluded=["closed"]), source="hn", now=NOW)["score"] == 0
    assert K.rank(c, _a(job_urls=["https://jobs.ashbyhq.com/co/1"]), source="hn", now=NOW)["category"] == \
        "ACTIVE_HIRING"
    assert K.rank(c, _a(), source="show_hn", now=NOW)["category"] == "EXPLORATORY_OUTREACH"


def test_join_us_is_not_a_us_location():
    assert K.location_fit("Come join us in Berlin") == "non_us"
    assert K.location_fit("Remote (US) or NYC") == "us"


def test_recommend_prefers_the_mix_but_stays_flexible():
    def r(k, cat, s, ex=()):
        return {"key": k, "category": cat, "score": s, "excluded": list(ex), "company_key": k}
    rows = [r("a1", "ACTIVE_HIRING", 90), r("a2", "ACTIVE_HIRING", 80), r("a3", "ACTIVE_HIRING", 75),
            r("s1", "HIRING_SIGNALS", 60), r("s2", "HIRING_SIGNALS", 40), r("x", "ACTIVE_HIRING", 99, ["no visa"])]
    picks = K.recommend(rows)                    # no exploratory, one weak signal: free slots go to the best others
    assert [p["key"] for p in picks] == ["a1", "a2", "a3", "s1"]
    assert [p["key"] for p in K.recommend(rows, skip_keys={"a1"})] == ["a2", "a3", "s1"]
    assert len(K.recommend(rows, max_n=2)) == 2


# ------------------------------------------------------------------ exploratory research helpers
def test_show_hn_candidates_keep_company_sites_on_topic():
    hits = [{"objectID": 1, "title": "Show HN: Foo – an AI agent runtime", "url": "https://foo.dev", "points": 40},
            {"objectID": 2, "title": "Show HN: My dotfiles", "url": "https://bar.dev", "points": 99},
            {"objectID": 3, "title": "Show HN: Baz – LLM evals", "url": "https://github.com/baz/baz", "points": 50},
            {"objectID": 4, "title": "Show HN: Foo v2 – agent backend", "url": "https://www.foo.dev/v2", "points": 10}]
    out = S.show_hn_candidates(hits)
    assert [c["post_id"] for c in out] == ["1"] and out[0]["domain"] == "foo.dev"


def test_page_emails_and_names_are_never_guessed():
    page = ('<p>Jane Doe, Co-founder &amp; CEO</p><a href="mailto:jane@foo.dev">mail</a> hello@foo.dev '
            'x@yahoo.co.uk bob@other.com logo@2x.png careers.team@foo.dev')
    assert S.page_emails(page, "foo.dev") == ["jane@foo.dev"]
    assert S.contact_name(S.page_text(page), "jane@foo.dev") == ("Jane Doe", "Co-Founder")
    assert S.contact_name("Jane Doe, CEO", "jd@foo.dev") == ("", "")          # first name not in the address
    assert S.contact_name("I'm Max and I build things", "max@kaida.dev")[0] == "Max"


def test_internal_pages_and_meta_description():
    home = ('<meta name="description" content="Foo is an AI agent runtime for backend teams.">'
            '<a href="/about">About</a><a href="https://foo.dev/contact/">c</a><a href="https://evil.com/about">x</a>'
            '<a href="/blog/post">b</a>')
    assert S.internal_pages(home, "https://foo.dev/") == ["https://foo.dev/about", "https://foo.dev/contact/"]
    assert S.meta_description(home).startswith("Foo is an AI agent runtime")


def test_polite_fetcher_respects_robots(tmp_path):
    def fetch(url, cache=None, **kw):
        if url.endswith("robots.txt"):
            return "User-agent: *\nDisallow: /private"
        return "<html>ok</html>"
    pf = S.PoliteFetcher(tmp_path, fetch, delay_s=0)
    assert pf.get("https://foo.dev/about") == "<html>ok</html>"
    with pytest.raises(PermissionError):
        pf.get("https://foo.dev/private/team")


def test_company_name_and_product_sentence():
    assert company_name({"headline": "Foo – an AI agent runtime"}, "show_hn", "foo.dev") == "Foo"
    assert company_name({"headline": "WireScreen (Series A) | Backend"}, "hn", "w.ai") == "WireScreen"
    assert product_sentence("Literal Labs", "We make AI models small enough to run on a phone.") == \
        "Literal Labs makes AI models small enough to run on a phone"
    assert product_sentence("Zoo", "Zoo is an early-stage startup building AI-native CAD.") == \
        "Zoo is an early-stage startup building AI-native CAD"
    assert product_sentence("Foo", "Email a@b.co now", "https://x") == ""


# ------------------------------------------------------------------ composer
def test_compose_uses_the_pitch_once_and_the_sentence_form():
    rec = {"category": "EXPLORATORY_OUTREACH", "contact_reason": "", "job_title": None, "job_url": None}
    co = {"name": "Foo", "product": "Foo is an AI agent runtime", "tech_alignment": ""}
    pitch = "I build agents. I'm available for full-time engineering opportunities starting in May 2027."
    subj, body = O.compose(rec, co, {"name": ""}, [], {"name": "Sam", "pitch": pitch}, "May 2027")
    assert body.startswith("Hi there,") and "I read that Foo is an AI agent runtime." in body
    assert body.count("May 2027") == 1 and "My resume is attached." in body
    _, body2 = O.compose(rec, co, {"name": "Ann Lee"}, [], {"name": "Sam", "pitch": "I build agents."}, "May 2027")
    assert body2.startswith("Hi Ann,") and "available for full-time work from May 2027" in body2


# ------------------------------------------------------------------ the batch, end to end (fake network)
def _setup(root: Path):
    rdir = root / "data" / "outreach_research"
    (rdir / "sites").mkdir(parents=True)
    hn = [{"post_id": "11", "source_url": "https://news.ycombinator.com/item?id=11", "posted_at": "2026-12-01T00:00:00Z",
           "author": "annlee", "headline": "Beta | Backend / AI Engineer (new grad) | Remote (US)",
           "emails": ["ann@beta.dev"], "urls": ["https://jobs.ashbyhq.com/beta/1"],
           "text": "Beta | Backend / AI Engineer (new grad) | Remote (US)\nWe build LLM agents and distributed APIs.\n"
                   "I'm Ann, CTO. ann@beta.dev", "visa_negative": False, "early_career": True},
          {"post_id": "12", "source_url": "https://news.ycombinator.com/item?id=12", "posted_at": "2026-12-02T00:00:00Z",
           "author": "x", "headline": "Gamma | Backend engineer | NYC", "emails": ["joe@gamma.io"], "urls": [],
           "text": "Gamma | Backend engineer | NYC\nNo visa sponsorship. joe@gamma.io", "visa_negative": True}]
    (rdir / "2026-12-15_hn_candidates.json").write_text(json.dumps(hn), encoding="utf-8")
    (rdir / "sites" / "beta.dev.html").write_text('<meta name="description" content="Beta is an agent platform '
                                                  'for APIs.">' + "Beta " * 60, encoding="utf-8")
    ck = Checkpoint(root / "data" / "checkpoints", "startup_research_2026-12-15")
    ck.mark("hn:11", {})
    ck.mark("hn:12", {})
    ck.finish()
    pages = {
        "https://news.ycombinator.com/item?id=11": "<span>I'm Ann, CTO. ann&#64;beta.dev</span>",
        "https://foo.dev/": '<meta name="description" content="Foo is an open-source AI agent runtime.">'
                            '<a href="/about">About</a>' + "Foo " * 60,
        "https://foo.dev/about": "<p>Jane Doe, Founder</p> jane@foo.dev",
    }
    search = {"hits": [{"objectID": 21, "title": "Show HN: Foo – an AI agent runtime with a backend API",
                        "url": "https://foo.dev/", "points": 80, "author": "janed",
                        "created_at": "2026-12-05T00:00:00Z"}]}
    calls = []

    def fetch(url, cache=None, **kw):
        calls.append(url)
        if cache is not None and Path(cache).is_file():
            return Path(cache).read_text(encoding="utf-8")
        if "hn.algolia.com" in url:
            text = json.dumps(search)
        elif url.endswith("robots.txt"):
            raise OSError("404")
        elif url in pages:
            text = pages[url]
        else:
            raise OSError("not found")
        if cache is not None:
            Path(cache).parent.mkdir(parents=True, exist_ok=True)
            Path(cache).write_text(text, encoding="utf-8")
        return text
    return fetch, calls


def test_batch_populates_records_and_previews_and_never_repeats(synthetic_cfg, synthetic_root):
    from job_agent.db import Repo
    fetch, calls = _setup(synthetic_root)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    rm = ResourceManager(synthetic_cfg, root=synthetic_root, probe=lambda: 9 * 1024.0)
    rep = build_batch(synthetic_cfg, repo, day="2026-12-15", rm=rm, fetch=fetch, now=NOW, min_score=40,
                      log=lambda s: None)
    cats = {p["company"]: p["category"] for p in rep["picks"]}
    assert cats == {"Beta": "ACTIVE_HIRING", "Foo": "EXPLORATORY_OUTREACH"}           # Gamma: no sponsorship
    rows = {r["company"]: r for r in O.queue(repo, "2026-12-15")}
    beta, foo = rows["Beta"], rows["Foo"]
    assert beta["contact_email"] == "ann@beta.dev" and beta["verified_at"] and beta["contact_name"] == "Ann"
    assert beta["job_url"] == "https://jobs.ashbyhq.com/beta/1" and beta["profile_url"].endswith("id=annlee")
    assert foo["contact_email"] == "jane@foo.dev" and foo["email_source_url"] == "https://foo.dev/about"
    assert foo["verified_at"] and foo["contact_name"] == "Jane Doe" and foo["job_url"] is None
    assert all(r["draft_id"] is None for r in rows.values())                           # never a Gmail draft
    assert beta["match_reasons"] and beta["start_compat"]
    daily = synthetic_root / "startup_outreach" / "daily_reports" / "2026-12-15.md"
    assert "Beta" in daily.read_text(encoding="utf-8")
    rep2 = build_batch(synthetic_cfg, repo, day="2026-12-15", rm=rm, fetch=fetch, now=NOW, min_score=40,
                       log=lambda s: None)
    assert rep2["picks"] == [] and len(O.queue(repo)) == 2                            # no duplicates


def test_new_exclusions_and_launch_posts():
    pt = {"post_id": "9", "headline": "Mok | Part-time Python developer | Remote (US)", "text": "", "posted_at": None}
    assert "not a full-time role" in K.rank(pt, _a(), source="hn", now=NOW)["excluded"]
    mid = {"post_id": "8", "headline": "Co | AI Engineer | Remote (US)",
           "text": "We're seeking mid-level and senior-level professionals.", "posted_at": None}
    assert K.rank(mid, _a(), source="hn", now=NOW)["components"]["early_career"] == -10
    assert S.company_domain("foo.dev") and S.company_domain("foo.co.uk")
    assert not S.company_domain("piano.someone.com") and not S.company_domain("quebec.yarn.so")
    hits = [{"objectID": 5, "title": "Launch HN: Acme (YC W26) – agents for backend ops",
             "story_text": "Hi HN, I'm Rita, CEO. Try https://acme.ai or write rita@acme.ai or hello@acme.ai",
             "points": 50, "author": "rita"},
            {"objectID": 6, "title": "Show HN: not a launch", "url": "https://zed.ai", "points": 50}]
    out = S.show_hn_candidates(hits, "launch_hn")
    assert [c["domain"] for c in out] == ["acme.ai"] and out[0]["post_emails"] == ["rita@acme.ai"]
    assert S.contact_name(out[0]["text"], "rita@acme.ai") == ("Rita", "CEO")


def test_all_senior_roles_in_the_body_count_as_senior():
    c = {"post_id": "7", "headline": "Tilt | Las Vegas | ONSITE | Full-time",
         "text": "Tilt | Las Vegas\nOpen roles:\n- Senior Full-Stack Engineer (Las Vegas)\n- Staff Backend Engineer",
         "posted_at": None}
    assert K.rank(c, _a(), source="hn", now=NOW)["components"]["early_career"] == -10


def test_a_much_better_candidate_takes_the_weakest_mix_slot():
    def r(k, cat, s):
        return {"key": k, "category": cat, "score": s, "excluded": [], "company_key": k}
    rows = [r("a1", "ACTIVE_HIRING", 79), r("a2", "ACTIVE_HIRING", 77), r("a3", "ACTIVE_HIRING", 77),
            r("s1", "HIRING_SIGNALS", 66), r("s2", "HIRING_SIGNALS", 60), r("e1", "EXPLORATORY_OUTREACH", 65)]
    assert sorted(p["key"] for p in K.recommend(rows)) == ["a1", "a2", "a3", "e1", "s1"]
    assert sorted(p["key"] for p in K.recommend([*rows[:2], *rows[3:], r("a3", "ACTIVE_HIRING", 69)])) == \
        ["a1", "a2", "e1", "s1", "s2"]                       # within 10 points: the mix is kept


def test_daily_limit_covers_every_pass_of_the_day(synthetic_cfg, synthetic_root):
    """A manual 'Refresh Startup Outreach' after the scheduled pass never exceeds outreach.daily_max a day."""
    from job_agent.db import Repo
    fetch, _ = _setup(synthetic_root)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    rm = ResourceManager(synthetic_cfg, root=synthetic_root, probe=lambda: 9 * 1024.0)
    synthetic_cfg.outreach.daily_max = 1
    rep = build_batch(synthetic_cfg, repo, day="2026-12-15", rm=rm, fetch=fetch, now=NOW, min_score=40,
                      log=lambda s: None)
    assert len(rep["picks"]) == 1
    rep2 = build_batch(synthetic_cfg, repo, day="2026-12-15", rm=rm, fetch=fetch, now=NOW, min_score=40,
                       log=lambda s: None)
    assert rep2["picks"] == [] and len(O.queue(repo)) == 1


def test_a_newer_empty_hn_checkpoint_does_not_hide_earlier_research(synthetic_cfg, synthetic_root):
    """A day without a new HN thread starts an empty research checkpoint; earlier researched posts still rank."""
    from job_agent.db import Repo
    fetch, _ = _setup(synthetic_root)
    Checkpoint(synthetic_root / "data" / "checkpoints", "startup_research_2026-12-16").finish()
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    rm = ResourceManager(synthetic_cfg, root=synthetic_root, probe=lambda: 9 * 1024.0)
    rep = build_batch(synthetic_cfg, repo, day="2026-12-16", rm=rm, fetch=fetch, now=NOW, min_score=40,
                      dry_run=True, log=lambda s: None)
    assert "Beta" in {r["company"] for r in rep["ranked"]}


# ------------------------------------------------------------------ "Why this person" follows the real source
def test_address_reason_follows_the_real_source_page():
    from job_agent.outreach_recommend import address_reason, address_role
    hn = "https://news.ycombinator.com/item?id=5"
    assert address_reason(hn, "Acme", "acme.ai", "hn") == \
        "You posted the role on Hacker News, so I'm writing to you directly"
    assert address_reason(hn, "Acme", "acme.ai") == "I found your address in your Hacker News post"
    assert address_reason("https://acme.ai/team", "Acme", "acme.ai") == "I found your address on the Acme website"
    assert address_reason("https://jobs.acme.ai/x", "Acme", "acme.ai") == "I found your address on the Acme website"
    assert address_reason("https://blog.other.io/p", "Acme", "acme.ai") == "I found your address on blog.other.io"
    assert address_reason("", "Acme", "acme.ai") == ""
    assert "website" not in address_role(hn, "acme.ai") and "website" in address_role("https://acme.ai/", "acme.ai")


def test_a_stored_hn_lead_never_claims_the_address_came_from_the_website(synthetic_cfg, synthetic_root):
    """Regression: an earlier pass stores the HN post in startup_leads; the next pass must not describe its address
    as found on the company website."""
    from job_agent.db import Repo
    fetch, _ = _setup(synthetic_root)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    rm = ResourceManager(synthetic_cfg, root=synthetic_root, probe=lambda: 9 * 1024.0)
    synthetic_cfg.outreach.daily_max = 0                       # first pass ranks and stores, picks nothing
    build_batch(synthetic_cfg, repo, day="2026-12-15", rm=rm, fetch=fetch, now=NOW, min_score=40, log=lambda s: None)
    synthetic_cfg.outreach.daily_max = 5
    build_batch(synthetic_cfg, repo, day="2026-12-16", rm=rm, fetch=fetch, now=NOW, min_score=40, log=lambda s: None)
    beta = {r["company"]: r for r in O.queue(repo)}["Beta"]
    assert "website" not in beta["contact_reason"] and "Hacker News" in beta["contact_reason"]
    assert "website" not in (beta["contact_role"] or "")


# ------------------------------------------------------------------ an HN hiring post is itself a public opening
def test_an_hn_hiring_post_without_an_ats_link_is_active_hiring():
    c = {"post_id": "4", "headline": "Co | Software Engineer | NYC", "text": "Backend APIs.", "posted_at": "2026-12-01"}
    assert K.rank(c, _a(), source="hn", now=NOW)["category"] == "ACTIVE_HIRING"
    assert K.rank(c, _a(), source="yc", now=NOW)["category"] == "HIRING_SIGNALS"      # no verified opening


def _add_hn_post_without_links(root: Path) -> None:
    rdir = root / "data" / "outreach_research"
    f = rdir / "2026-12-15_hn_candidates.json"
    posts = json.loads(f.read_text(encoding="utf-8"))
    posts.append({"post_id": "13", "source_url": "https://news.ycombinator.com/item?id=13",
                  "posted_at": "2026-12-03T00:00:00Z", "author": "dl",
                  "headline": "Delta | Software Engineer (new grad) | Remote (US)", "emails": ["dee@delta.dev"],
                  "urls": [], "text": "Delta | Software Engineer (new grad) | Remote (US)\nWe build LLM agents and "
                                      "backend APIs. Email dee@delta.dev", "visa_negative": False, "early_career": True})
    f.write_text(json.dumps(posts), encoding="utf-8")
    (rdir / "sites" / "delta.dev.html").write_text("Delta " * 60, encoding="utf-8")
    ck = Checkpoint(root / "data" / "checkpoints", "startup_research_2026-12-15")
    ck.mark("hn:13", {})
    ck.finish()


def test_an_hn_hiring_post_record_names_the_post_as_its_opening(synthetic_cfg, synthetic_root):
    from job_agent.db import Repo
    fetch, _ = _setup(synthetic_root)
    _add_hn_post_without_links(synthetic_root)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    rm = ResourceManager(synthetic_cfg, root=synthetic_root, probe=lambda: 9 * 1024.0)
    build_batch(synthetic_cfg, repo, day="2026-12-15", rm=rm, fetch=fetch, now=NOW, min_score=40, log=lambda s: None)
    delta = {r["company"]: r for r in O.queue(repo)}["Delta"]
    assert delta["category"] == "ACTIVE_HIRING" and delta["job_url"] == "https://news.ycombinator.com/item?id=13"
    assert delta["job_title"] == "Software Engineer (new grad)" and "Hacker News" in delta["hiring_status"]
    daily = (synthetic_root / "startup_outreach" / "daily_reports" / "2026-12-15.md").read_text(encoding="utf-8")
    section = daily.split("Delta - ACTIVE_HIRING", 1)[1].split("\n## ", 1)[0]
    assert O.NO_OPENING not in section and "no public opening" not in section.lower()


def test_stored_hn_rows_are_not_ranked_a_second_time_as_leads(synthetic_cfg, synthetic_root):
    from job_agent.db import Repo
    fetch, _ = _setup(synthetic_root)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    rm = ResourceManager(synthetic_cfg, root=synthetic_root, probe=lambda: 9 * 1024.0)
    synthetic_cfg.outreach.daily_max = 0
    build_batch(synthetic_cfg, repo, day="2026-12-15", rm=rm, fetch=fetch, now=NOW, min_score=40, log=lambda s: None)
    assert repo.conn.execute("SELECT COUNT(*) FROM startup_leads WHERE source='hn'").fetchone()[0]
    rep = build_batch(synthetic_cfg, repo, day="2026-12-16", rm=rm, fetch=fetch, now=NOW, min_score=40,
                      dry_run=True, log=lambda s: None)
    keys = [r["key"] for r in rep["ranked"]]
    assert len(keys) == len(set(keys))

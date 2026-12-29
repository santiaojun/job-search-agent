"""Freshness buckets, timestamp provenance, reposts, unknown dates, cross-source dedupe, fallback windows."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from job_agent import db as dbmod
from job_agent.db import Repo
from job_agent.freshness import (ANY_WINDOW, bucket_of, fits_window, in_window, iso, of_input, of_row, points,
                                 windows)
from job_agent.jobstore import JobStore, is_lead
from job_agent.models import JobInput
from job_agent.pipeline import process_batch
from job_agent.replenish import ReplenishmentController, StaticSource
from p2util import DAY, JD, NOW, make_job


def H(h: float) -> str:
    return (NOW - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def repo(synthetic_cfg):
    return Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


def _row(repo, jid=None):
    q = "SELECT * FROM jobs" + (" WHERE id=?" if jid else "")
    return repo.conn.execute(q, (jid,) if jid else ()).fetchone()


# ------------------------------------------------------------------ buckets / timezones
def test_buckets_and_boundaries():
    assert [bucket_of(a) for a in (0.2, 1.0, 1.01, 6, 6.5, 24, 30, 100, 200, 400, 800, None)] == \
        ["<1h", "<1h", "1-6h", "1-6h", "6-24h", "6-24h", "1-3d", "3-7d", "7-14d", "14-30d", ">30d", "unknown"]
    assert windows([24, 1, 6, 720]) == [1, 6, 24, 720, ANY_WINDOW]
    assert windows([1, 6], unknown_pass=False) == [1, 6]


def test_timezone_normalization_and_epochs():
    assert iso("2026-12-09T05:00:00+09:00") == "2026-12-08T20:00:00Z"
    assert iso("2026-12-08T12:00:00-08:00") == "2026-12-08T20:00:00Z"
    assert iso("2026-12-08T20:00:00") == "2026-12-08T20:00:00Z"            # naive means UTC
    assert iso(1797181934) == iso(1797181934000)                          # epoch seconds == milliseconds
    assert iso("garbage") is None and iso(0) is None and iso("") is None


def test_csv_relative_and_offset_dates():
    from job_agent.sources.newgrad_csv import parse_date
    assert parse_date("2026-12-09 05:00:00+09:00", NOW) == "2026-12-08T20:00:00Z"
    assert parse_date("just now", NOW) == H(0) and parse_date("yesterday", NOW) == H(24)
    assert parse_date("30+ days ago", NOW) is None                        # a bound, not a date


# ------------------------------------------------------------------ provenance
def _job(**kw) -> JobInput:
    base = dict(source="greenhouse:acme", source_id="1", employer="Acme", title="Software Engineer",
                country="US", location="Austin, TX", jd_text=JD["P2"])
    base.update(kw)
    return JobInput.model_validate(base)


def test_only_stated_publication_reaches_priority_windows():
    pub = of_input(_job(posted_at=H(0.5), posted_confidence="high"), NOW)
    agg = of_input(_job(aggregator_listed_at=H(0.5)), NOW)
    unk = of_input(_job(), NOW)
    assert pub.bucket == "<1h" and pub.basis == "published" and fits_window(pub, 1)
    # an aggregator listed it 30 minutes ago: that says nothing about publication, so no <=24 h window
    assert agg.basis == "aggregator_listed" and agg.confidence == "low" and agg.bucket.startswith("listed ")
    assert not any(fits_window(agg, w) for w in (1, 6, 24)) and fits_window(agg, 72)
    # a lower bound: listed 100 h ago is certainly older than 72 h
    assert not fits_window(of_input(_job(aggregator_listed_at=H(100)), NOW), 72)
    assert unk.bucket == "unknown" and not any(fits_window(unk, w) for w in (1, 6, 24, 72, 720))
    assert fits_window(unk, ANY_WINDOW)
    assert points(pub) == 10 and points(agg) <= 8 and points(unk) == 0


def test_lead_dates_are_never_stored_as_publication(repo, synthetic_cfg):
    lead = _job(source="newgrad_list:sim", source_id="a", posted_at=H(0.2),   # adapter mistake, caught centrally
                source_url="https://job-boards.greenhouse.io/acme/jobs/5", apply_url=None)
    process_batch([lead], synthetic_cfg, repo, None, NOW)
    r = _row(repo)
    assert r["posted_at_is_first_seen"] == 1 and r["aggregator_listed_at"] == H(0.2)
    assert r["posted_confidence"] is None and r["posted_source"] == "first_seen"
    assert of_row(r, NOW).basis == "aggregator_listed"


def test_first_seen_and_updated_never_count_as_publication(repo, synthetic_cfg):
    j = _job(source_updated_at=H(0.1), source_url="https://job-boards.greenhouse.io/acme/jobs/6")
    process_batch([j], synthetic_cfg, repo, None, NOW)
    r = _row(repo)
    assert r["posted_at_is_first_seen"] == 1 and r["source_updated_at"] == H(0.1)
    f = of_row(r, NOW)
    assert f.basis == "unknown" and not in_window(r, 1, NOW) and in_window(r, ANY_WINDOW, NOW)
    import json
    ts = json.loads(r["evidence_json"])["timestamps"]
    assert ts["published_at"] is None and ts["published_source"] == "unknown" and ts["first_seen_at"]


LONG_JD = JD["P2"] + " " + " ".join(f"Responsibility {i}: build and operate reliable backend services, write tests, "
                                    "review code and improve observability." for i in range(8))


def test_repost_keeps_original_age(repo, synthetic_cfg):
    old = _job(source_id="1", requisition_id="R-1", posted_at=H(400), posted_confidence="high", jd_text=LONG_JD,
               source_url="https://job-boards.greenhouse.io/acme/jobs/1")
    process_batch([old], synthetic_cfg, repo, None, NOW - timedelta(hours=300))
    new = _job(source_id="2", requisition_id="R-2", posted_at=H(0.5), posted_confidence="high", jd_text=LONG_JD,
               source_url="https://job-boards.greenhouse.io/acme/jobs/2")
    res = process_batch([new], synthetic_cfg, repo, None, NOW)
    r = _row(repo, res.new[0])
    assert r["repost_of"] and r["repost_original_at"] <= H(300)
    f = of_row(r, NOW)
    assert f.basis == "repost" and not in_window(r, 24, NOW) and points(f) <= 4


def test_distinct_concurrent_postings_are_not_reposts(repo, synthetic_cfg):
    a = _job(source_id="1", requisition_id="R-1", posted_at=H(2), source_url="https://job-boards.greenhouse.io/acme/jobs/1")
    b = _job(source_id="2", requisition_id="R-2", posted_at=H(1), source_url="https://job-boards.greenhouse.io/acme/jobs/2")
    process_batch([a, b], synthetic_cfg, repo, None, NOW)
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs WHERE repost_of IS NOT NULL").fetchone()[0] == 0
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2          # never merged by text


# ------------------------------------------------------------------ cross-source dedupe
def test_aggregator_then_official_merges_by_ats_key_and_prefers_direct(repo, synthetic_cfg):
    lead = _job(source="newgrad_list:sim", source_id="a", employer="Acme Inc.", title="Software Engineer, New Grad",
                jd_text="Software Engineer, New Grad", aggregator_listed_at=H(30),
                source_url="https://boards.greenhouse.io/acme/jobs/777?utm_source=Simplify&ref=Simplify")
    official = _job(source="greenhouse:acme", source_id="777", requisition_id="gh-777",
                    title="Software Engineer, New Grad", posted_at=H(40), posted_confidence="high",
                    posted_source="greenhouse:first_published",
                    source_url="https://acme.com/careers?gh_jid=777",
                    apply_url="https://job-boards.greenhouse.io/acme/jobs/777")
    process_batch([lead], synthetic_cfg, repo, None, NOW)
    res = process_batch([official], synthetic_cfg, repo, None, NOW)
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1 and res.updated
    r = _row(repo)
    assert r["source"] == "greenhouse:acme" and r["canonical_apply_url"].startswith("https://job-boards.")
    assert r["posted_confidence"] == "high" and r["posted_at"] == H(40) and r["aggregator_listed_at"] == H(30)
    assert r["jd_text"] == JD["P2"] and r["ats_key"] == "gh:777" and not is_lead(r["source"], r["canonical_apply_url"])


def test_official_then_aggregator_is_a_duplicate(repo, synthetic_cfg):
    official = _job(source="lever:acme", source_id="x", requisition_id="0f9c1b2a-1111-2222-3333-444455556666",
                    posted_at=H(3), posted_confidence="medium",
                    source_url="https://jobs.lever.co/acme/0f9c1b2a-1111-2222-3333-444455556666")
    lead = _job(source="manual:linkedin", source_id="l1", aggregator_listed_at=H(1), jd_text="Software Engineer",
                source_url="https://jobs.lever.co/acme/0f9c1b2a-1111-2222-3333-444455556666/apply?lever-source=LinkedIn")
    process_batch([official], synthetic_cfg, repo, None, NOW)
    res = process_batch([lead], synthetic_cfg, repo, None, NOW)
    assert res.duplicates and repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    r = _row(repo)
    assert r["source"] == "lever:acme" and r["posted_at"] == H(3) and r["aggregator_listed_at"] == H(1)


def test_shortlink_lead_matches_official_by_company_title_country(repo, synthetic_cfg):
    lead = _job(source="newgrad_list:vansh", source_id="v1", employer="Acme, Inc.", title="Software Engineer - New Grad 2027",
                jd_text="Software Engineer - New Grad 2027", location="San Francisco, CA",
                source_url="https://go.vansh.nyc/1Zm")
    official = _job(source="ashby:acme", source_id="u1", employer="Acme", title="Software Engineer (New Grad 2027)",
                    requisition_id="u1", location="San Francisco, California, United States",
                    posted_at=H(5), posted_confidence="high",
                    source_url="https://jobs.ashbyhq.com/acme/0f9c1b2a-1111-2222-3333-444455556666")
    process_batch([lead, official], synthetic_cfg, repo, None, NOW)
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    r = _row(repo)
    assert "jobs.ashbyhq.com" in r["canonical_apply_url"] and r["source"] == "ashby:acme"


def test_text_match_is_never_a_guess(repo, synthetic_cfg):
    o1 = _job(source="greenhouse:acme", source_id="1", requisition_id="R-1",
              source_url="https://job-boards.greenhouse.io/acme/jobs/1")
    o2 = _job(source="greenhouse:acme", source_id="2", requisition_id="R-2", location="Denver, CO",
              source_url="https://job-boards.greenhouse.io/acme/jobs/2")
    lead = _job(source="newgrad_list:vansh", source_id="v", jd_text="Software Engineer",
                source_url="https://go.vansh.nyc/abc")
    process_batch([o1, o2, lead], synthetic_cfg, repo, None, NOW)
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 3     # ambiguous: lead kept apart


def test_different_country_or_ats_key_not_merged(repo, synthetic_cfg):
    a = _job(source="newgrad_list:sim", source_id="a", jd_text="Software Engineer", country="CA",
             source_url="https://go.vansh.nyc/a1")
    b = _job(source="greenhouse:acme", source_id="1", requisition_id="R-1",
             source_url="https://job-boards.greenhouse.io/acme/jobs/1")
    process_batch([a, b], synthetic_cfg, repo, None, NOW)
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2


def test_direct_upgrade_skipped_once_an_application_exists(repo, synthetic_cfg):
    from job_agent.tracker import Tracker
    lead = _job(source="newgrad_list:sim", source_id="a", jd_text="Software Engineer",
                source_url="https://boards.greenhouse.io/acme/jobs/9")
    res = process_batch([lead], synthetic_cfg, repo, None, NOW)
    Tracker(repo).select(res.new[0], DAY, "US", "P4")
    official = _job(source_id="9", requisition_id="gh-9", source_url="https://job-boards.greenhouse.io/acme/jobs/9")
    process_batch([official], synthetic_cfg, repo, None, NOW)
    r = _row(repo)
    assert r["source"] == "newgrad_list:sim" and r["jd_text"] == "Software Engineer"   # approved data untouched


# ------------------------------------------------------------------ migration v5
def test_migration_v5_moves_aggregator_dates_out_of_posted_at(tmp_path):
    p = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(str(p), isolation_level=None)
    for k, sql in enumerate(dbmod.MIGRATIONS[:4], start=1):
        for stmt in dbmod._split(sql):
            conn.execute(stmt)
        conn.execute(f"PRAGMA user_version={k}")
    ins = ("INSERT INTO jobs(id, source, employer, employer_norm, title, first_seen_at, posted_at, "
           "posted_at_is_first_seen, canonical_apply_url, status) VALUES (?,?,?,?,?,?,?,?,?,?)")
    conn.execute(ins, ("a", "newgrad_list:simplify_newgrad", "A", "a", "SWE", H(1), H(30), 0,
                       "https://job-boards.greenhouse.io/a/jobs/1", "REVIEW"))
    conn.execute(ins, ("b", "greenhouse:b", "B", "b", "SWE", H(1), H(5), 0,
                       "https://job-boards.greenhouse.io/b/jobs/2", "REVIEW"))
    conn.execute(ins, ("c", "lever:c", "C", "c", "SWE", H(1), H(1), 1, None, "REVIEW"))
    conn.close()
    repo = Repo(p)
    rows = {r["id"]: r for r in repo.conn.execute("SELECT * FROM jobs")}
    assert repo.conn.execute("PRAGMA user_version").fetchone()[0] == len(dbmod.MIGRATIONS)
    a, b, c = rows["a"], rows["b"], rows["c"]
    assert a["posted_at_is_first_seen"] == 1 and a["aggregator_listed_at"] == H(30) and a["posted_at"] is None   # discovery time never kept as posted_at
    assert a["ats_key"] == "gh:1"
    assert b["posted_confidence"] == "high" and b["posted_source"] == "greenhouse:first_published"
    assert c["posted_confidence"] is None and c["posted_source"] == "first_seen"


# ------------------------------------------------------------------ verification upgrade
def test_official_api_publication_time_replaces_first_seen(repo, synthetic_cfg):
    from job_agent.verify import Verification, store_verification
    lead = _job(source="newgrad_list:sim", source_id="a", jd_text="Software Engineer",
                source_url="https://boards.greenhouse.io/acme/jobs/9")
    jid = process_batch([lead], synthetic_cfg, repo, None, NOW).new[0]
    store_verification(repo, jid, Verification("OPEN", "official_api", published_at=H(3),
                                               published_confidence="high",
                                               published_source="greenhouse:first_published"))
    r = _row(repo, jid)
    assert r["posted_at"] == H(3) and r["posted_at_is_first_seen"] == 0 and r["posted_confidence"] == "high"
    assert r["posted_source"] == "official_api:greenhouse:first_published"


# ------------------------------------------------------------------ controller: fallback windows, quota
def _ctl(cfg, repo, jobs):
    return ReplenishmentController(cfg, repo, None, [StaticSource("syn", jobs, 50)], sleep=lambda s: None)


def test_freshest_windows_fill_first_then_widen(repo, synthetic_cfg):
    jobs = ([make_job(i, hours=0.5, prefix="h05") for i in range(6)] +
            [make_job(i, hours=3, prefix="h3") for i in range(6)] +
            [make_job(i, hours=12, prefix="h12") for i in range(10)] +
            [make_job(i, hours=50, prefix="h50") for i in range(10)] +
            [make_job(i, "NL", hours=0.5, prefix="nl") for i in range(12)])
    plan = _ctl(synthetic_cfg, repo, jobs).run(NOW)
    assert plan.windows_used == [1, 6, 24] and plan.gap == {}
    picked = {r["source_id"].split("-")[0] for r in repo.conn.execute(
        "SELECT j.source_id FROM applications a JOIN jobs j ON j.id=a.job_id WHERE j.country='US'")}
    assert picked == {"h05", "h3", "h12"}                                     # 6 + 6 + 6 of the 10 h12 rows
    assert repo.conn.execute("SELECT COUNT(*) FROM applications a JOIN jobs j ON j.id=a.job_id "
                             "WHERE j.source_id LIKE 'h12-%'").fetchone()[0] == 6


def test_old_and_undated_jobs_are_never_selected_even_with_a_gap(repo, synthetic_cfg):
    """Strict 24 h policy: no any-date pass. Undated jobs whose official page states no publication time and
    jobs older than 24 h leave a reported gap instead of padding the day."""
    dated = [make_job(i, hours=200, prefix="old") for i in range(10)]
    undated = [make_job(i, prefix="und", posted_at=None, posted_source=None, posted_confidence=None)
               for i in range(10)]
    intl = [make_job(i, "DE", hours=2, prefix="de") for i in range(12)]
    plan = _ctl(synthetic_cfg, repo, dated + undated + intl).run(NOW)
    assert ANY_WINDOW not in plan.windows_used and max(plan.windows_used) == 24
    picked = [r[0] for r in repo.conn.execute("SELECT j.source_id FROM applications a JOIN jobs j ON j.id=a.job_id")]
    assert len(picked) == 12 and all(p.startswith("de-") for p in picked)
    assert sum(plan.gap.values()) == 18 and plan.target == 30


def test_target_is_never_silently_reduced(repo, synthetic_cfg):
    plan = _ctl(synthetic_cfg, repo, [make_job(i, hours=2, prefix="few") for i in range(4)]).run(NOW)
    assert plan.target == 30 and sum(plan.gap.values()) == 26 and plan.remaining == 30
    assert any("Gap of 26" in s for s in plan.next_steps)


def test_freshness_never_overrides_tier(repo, synthetic_cfg):
    fresh_p3 = [make_job(i, kind="P3", hours=0.2, prefix="p3") for i in range(18)]
    old_p2 = [make_job(i, kind="P2", hours=20, prefix="p2") for i in range(18)]      # older, still within 24 h
    intl = [make_job(i, "DE", hours=1, prefix="de") for i in range(12)]
    _ctl(synthetic_cfg, repo, fresh_p3 + old_p2 + intl).run(NOW)
    tiers = [r[0] for r in repo.conn.execute("SELECT a.tier FROM applications a JOIN jobs j ON j.id=a.job_id "
                                             "WHERE j.country='US'")]
    assert tiers and set(tiers) == {"P1"}   # apply + visa unknown (no known obstacle) = P1 since 2026-12-26


def test_short_descriptions_never_make_a_new_posting_a_repost(repo, synthetic_cfg):     # R2-13
    old = _job(source_id="1", requisition_id="R-1", posted_at=H(400), posted_confidence="high",
               source_url="https://job-boards.greenhouse.io/acme/jobs/1")
    process_batch([old], synthetic_cfg, repo, None, NOW - timedelta(hours=300))
    new = _job(source_id="2", requisition_id="R-2", posted_at=H(0.5), posted_confidence="high",
               source_url="https://job-boards.greenhouse.io/acme/jobs/2")
    r = _row(repo, process_batch([new], synthetic_cfg, repo, None, NOW).new[0])
    assert not r["repost_of"] and of_row(r, NOW).basis == "published" and in_window(r, 1, NOW)


def test_a_stated_publication_older_than_the_inferred_original_wins():                  # R2-13
    r = {"repost_of": "x", "repost_original_at": H(30), "posted_at": H(200), "posted_at_is_first_seen": 0}
    assert of_row(r, NOW).age_hours >= 199

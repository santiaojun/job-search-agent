"""Strict 24 h posting-freshness policy (user rule 2026-12-15): eligibility, not ranking.

Covers stale postings, unknown dates, time-zone conversion, misleading updated/discovery/aggregator timestamps,
genuine vs. unproven reposts, the queue audit (history kept, submissions untouched) and the discovery windows."""
from datetime import datetime, timedelta, timezone

import pytest

from job_agent.db import Repo
from job_agent.freshness import (MAX_POSTING_AGE_H, strict_windows, verdict, verdict_for)
from job_agent.jobstore import JobStore
from job_agent.models import JobInput
from job_agent.replenish import ReplenishmentController, audit_queue
from job_agent.tracker import Tracker

NOW = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)


def H(h: float) -> str:
    return (NOW - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")


def row(**kw) -> dict:
    base = {"posted_at": H(2), "posted_at_is_first_seen": 0, "posted_source": "greenhouse:first_published",
            "posted_confidence": "high", "first_seen_at": H(0.1), "aggregator_listed_at": None,
            "source_updated_at": None, "repost_of": None, "repost_original_at": None, "requisition_id": "R-1"}
    base.update(kw)
    return base


# ---------------------------------------------------------------- the rule itself
@pytest.mark.parametrize("age,bucket", [(0.2, "<1h"), (1.0, "<1h"), (1.01, "1-6h"), (6.0, "1-6h"), (6.5, "6-24h"),
                                        (24.0, "6-24h")])
def test_fresh_buckets_up_to_24h(age, bucket):
    v = verdict(row(posted_at=H(age)), NOW)
    assert v.eligible and v.status == "VERIFIED_FRESH" and v.bucket == bucket
    assert v.source == "greenhouse:first_published" and v.posted_at == H(age)


@pytest.mark.parametrize("age", [24.02, 30, 114, 27141])
def test_stale_postings_are_ineligible(age):
    v = verdict(row(posted_at=H(age)), NOW)
    assert not v.eligible and v.status == "STALE" and v.bucket == ">24h"


def test_limit_is_24h_and_not_configurable():
    assert MAX_POSTING_AGE_H == 24.0
    assert strict_windows([1, 6, 24, 72, 168, 336, 720]) == [1, 6, 24]
    assert strict_windows([72, 168]) == [1, 6, 24]              # a config without narrow windows gets the defaults


def test_unknown_dates_stay_out():
    v = verdict(row(posted_at=None, posted_source="first_seen", posted_at_is_first_seen=1), NOW)
    assert not v.eligible and v.status == "UNKNOWN_DATE" and v.age_hours is None and v.source == "none"


def test_discovery_time_is_never_a_posting_time():
    # how the store keeps an undated job: posted_at = first-seen time, flagged posted_at_is_first_seen=1
    v = verdict(row(posted_at=H(0.1), posted_at_is_first_seen=1, posted_source="first_seen"), NOW)
    assert not v.eligible and v.status == "UNKNOWN_DATE"


def test_aggregator_listing_time_is_not_a_posting_time():
    v = verdict(row(posted_at=None, posted_source="first_seen", posted_at_is_first_seen=1,
                    aggregator_listed_at=H(0.5)), NOW)
    assert not v.eligible and "aggregator" in v.reason


def test_misleading_updated_timestamp_does_not_refresh_an_old_posting():
    v = verdict(row(posted_at=H(400), source_updated_at=H(0.2), first_seen_at=H(0.2)), NOW)
    assert not v.eligible and v.status == "STALE"


@pytest.mark.parametrize("src", ["listing", "greenhouse:updated_at", "lever:updatedAt", "scraped", "db_insert", ""])
def test_only_stated_ats_publication_fields_count(src):
    v = verdict(row(posted_at=H(1), posted_source=src), NOW)
    assert not v.eligible and v.status in ("UNVERIFIED_SOURCE", "UNKNOWN_DATE")


def test_official_api_restatement_counts():
    v = verdict(row(posted_at=H(3), posted_source="official_api:ashby:publishedAt"), NOW)
    assert v.eligible and v.bucket == "1-6h"


@pytest.mark.parametrize("stamp,eligible", [
    ("2026-12-15T09:30:00-08:00", True),        # 17:30Z: 2.5 h before NOW
    ("2026-12-14T11:59:00-08:00", False),       # 19:59Z the day before: 24.02 h
    ("2026-12-16T03:30:00+09:00", True),        # Tokyo 03:30 next day = 18:30Z today: 1.5 h
    ("2026-12-15T12:00:00", True),              # naive means UTC: 8 h
    (int((NOW - timedelta(hours=5)).timestamp() * 1000), True),   # epoch milliseconds
])
def test_timezone_conversion(stamp, eligible):
    assert verdict(row(posted_at=stamp), NOW).eligible is eligible


def test_local_day_boundary_does_not_matter_only_elapsed_hours():
    # 23:30 Los Angeles yesterday is 07:30Z today: 12.5 h ago, fresh although it is "yesterday" locally
    v = verdict(row(posted_at="2026-12-14T23:30:00-08:00"), NOW)
    assert v.eligible and round(v.age_hours, 1) == 12.5


def test_future_publication_time_is_not_trusted():
    v = verdict(row(posted_at=(NOW + timedelta(hours=3)).isoformat()), NOW)
    assert not v.eligible and v.status == "FUTURE_DATE"
    assert verdict(row(posted_at=(NOW + timedelta(minutes=5)).isoformat()), NOW).eligible   # clock skew


def test_repost_without_new_requisition_keeps_the_old_age():
    r = row(posted_at=H(2), repost_of="old", repost_original_at=H(900), requisition_id="R-1")
    v = verdict(r, NOW, {"requisition_id": "R-1"})
    assert not v.eligible and v.status == "REPOST_UNVERIFIED"
    assert not verdict(r, NOW, None).eligible                                 # original unknown: no evidence
    assert not verdict(row(repost_of="old", requisition_id=None), NOW, {"requisition_id": "R-1"}).eligible


def test_genuine_repost_with_new_requisition_and_fresh_ats_date_is_eligible():
    r = row(posted_at=H(3), repost_of="old", repost_original_at=H(900), requisition_id="R-2")
    v = verdict(r, NOW, {"requisition_id": "R-1"})
    assert v.eligible and v.bucket == "1-6h"
    assert not verdict({**r, "posted_at": H(30)}, NOW, {"requisition_id": "R-1"}).eligible   # new req, old date


# ---------------------------------------------------------------- queue audit and selection (DB)
@pytest.fixture
def repo(synthetic_cfg):
    return Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


def _add(repo, sid, posted=None, src=None, conf="high", agg=None, title=None):
    j = JobInput.model_validate(dict(source="greenhouse:acme", source_id=sid, employer="Acme",
                                     title=title or f"Software Engineer {sid}", country="US", location="Austin, TX",
                                     source_url=f"https://boards.greenhouse.io/acme/jobs/{sid}",
                                     apply_url=f"https://boards.greenhouse.io/acme/jobs/{sid}",
                                     requisition_id=f"R-{sid}", jd_text="x" * 50, posted_at=posted,
                                     posted_confidence=conf if posted else None, posted_source=src,
                                     aggregator_listed_at=agg))
    return JobStore(repo).upsert(j, first_seen=H(0.05)).job_id


def test_audit_withdraws_stale_and_undated_keeps_fresh_and_never_touches_submissions(repo):
    t = Tracker(repo)
    fresh = _add(repo, "1", H(3), "greenhouse:first_published")
    stale = _add(repo, "2", H(200), "greenhouse:first_published")
    undated = _add(repo, "3", agg=H(0.5))
    interrupted = _add(repo, "4", H(700), "greenhouse:first_published")
    done = _add(repo, "5", H(900), "greenhouse:first_published")
    for j in (fresh, stale, undated, interrupted, done):
        assert t.select(j, "2026-12-15", "US", "P2")
        t.move(j, "RESUME_READY")
    repo.conn.execute("UPDATE applications SET error_code='ASSIST_INTERRUPTED_UNVERIFIED' WHERE job_id=?",
                      (interrupted,))
    repo.conn.commit()
    t.move(done, "SUBMITTED")
    t.move(done, "CONFIRMED", confirmation_ref="confirmation-page:abc")

    dry = {i["job_id"]: i for i in audit_queue(repo, NOW, apply=False)}
    assert t.status(stale) == "RESUME_READY"                      # dry run changes nothing
    assert dry[fresh]["action"] == "keep" and dry[stale]["action"] == "withdraw"
    assert done not in dry                                        # submitted/confirmed are never audited

    audit_queue(repo, NOW, apply=True)
    st = lambda j: repo.conn.execute("SELECT status, error_code FROM applications WHERE job_id=?", (j,)).fetchone()
    assert tuple(st(fresh)) == ("RESUME_READY", None)
    assert tuple(st(stale)) == ("WITHDRAWN", "STALE_POSTING")
    assert tuple(st(undated)) == ("WITHDRAWN", "POSTING_DATE_UNVERIFIED")
    assert tuple(st(interrupted)) == ("BLOCKED", "STALE_POSTING")    # a later "I submitted it" stays recordable
    t.move(interrupted, "SUBMISSION_UNKNOWN")
    assert tuple(st(done))[0] == "CONFIRMED"
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 5          # history kept
    assert repo.conn.execute("SELECT confirmation_ref FROM applications WHERE job_id=?",
                             (done,)).fetchone()[0] == "confirmation-page:abc"


def test_replenish_never_selects_stale_or_undated_jobs(synthetic_cfg, repo):
    ids = {"fresh": _add(repo, "11", H(0.5), "greenhouse:first_published"),
           "stale": _add(repo, "12", H(30), "greenhouse:first_published"),
           "undated": _add(repo, "13", agg=H(0.2)),
           "listing": _add(repo, "14", H(0.5), "listing", conf="medium")}
    repo.conn.execute("UPDATE jobs SET status='ELIGIBLE', tier='P2', pool='US'")
    repo.conn.commit()
    synthetic_cfg.search.unknown_date_pass = True                     # even a permissive config cannot widen it
    synthetic_cfg.search.freshness_hours = [1, 6, 24, 72, 720]
    rc = ReplenishmentController(synthetic_cfg, repo, None, [], is_open=lambda r: "OPEN")
    assert rc._windows() == [1, 6, 24]
    rc.run(now=NOW)
    picked = {r[0] for r in repo.conn.execute("SELECT job_id FROM applications")}
    assert ids["fresh"] in picked
    assert not picked & {ids["stale"], ids["undated"], ids["listing"]}


def test_official_restatement_older_than_24h_is_caught_after_verification(synthetic_cfg, repo):
    jid = _add(repo, "21", H(0.5), "greenhouse:first_published")
    repo.conn.execute("UPDATE jobs SET status='ELIGIBLE', tier='P2', pool='US'")
    repo.conn.commit()

    def is_open(r):        # the official API states an older publication time during verification
        repo.conn.execute("UPDATE jobs SET posted_at=?, posted_source='official_api:greenhouse:first_published' "
                          "WHERE id=?", (H(48), r["id"]))
        repo.conn.commit()
        return "OPEN"
    plan = ReplenishmentController(synthetic_cfg, repo, None, [], is_open=is_open).run(now=NOW)
    assert repo.conn.execute("SELECT 1 FROM applications WHERE job_id=?", (jid,)).fetchone() is None
    assert jid in plan.stale_skipped


def test_verdict_for_looks_up_the_original_requisition(repo):
    old = _add(repo, "31", H(900), "greenhouse:first_published", title="Platform Engineer")
    new = _add(repo, "32", H(2), "greenhouse:first_published", title="Platform Engineer II")
    repo.conn.execute("UPDATE jobs SET repost_of=?, repost_original_at=? WHERE id=?", (old, H(900), new))
    repo.conn.commit()
    r = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (new,)).fetchone()
    assert verdict_for(repo, r, NOW).eligible                       # R-32 differs from R-31: a new opening
    repo.conn.execute("UPDATE jobs SET requisition_id=NULL WHERE id=?", (new,))     # no new requisition stated
    repo.conn.commit()
    r = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (new,)).fetchone()
    assert verdict_for(repo, r, NOW).status == "REPOST_UNVERIFIED"


# ---------------------------------------------------------------- seniority (user rule 2026-12-16)
import json as _json

from job_agent.replenish import seniority_block


def _sr(title, req=None, fit=80):
    return {"title": title, "fit_score": fit,
            "evidence_json": _json.dumps({"classification": {"exp_min_required": req}})}


@pytest.mark.parametrize("row,blocked", [
    (_sr("Software Engineer I", req=0), False),
    (_sr("New Grad Software Engineer"), False),
    (_sr("Staff Software Engineer", req=3), True),
    (_sr("Principal Engineer", req=2), True),
    (_sr("Tech Lead, Backend", req=2), True),
    (_sr("Engineering Manager", req=2), True),
    (_sr("Senior Software Engineer"), True),                      # no explicit requirement
    (_sr("Senior Software Engineer", req=2, fit=95), True),       # Senior title: never, whatever the fit
    (_sr("Sr. Software Engineer", req=4, fit=60), True),
    (_sr("Senior Backend Engineer", req=6, fit=95), True),
    (_sr("Backend Engineer", req=7, fit=95), True),
    (_sr("Backend Engineer", req=3, fit=95), True),               # 3+ required years: never
    (_sr("Backend Engineer", req=2, fit=50), False),
    (_sr("Backend Engineer", fit=50), False),                     # no requirement stated: not blocked here
])
def test_seniority_rule(row, blocked):
    assert (seniority_block(row) is not None) is blocked


def test_audit_withdraws_weak_senior_roles(repo):
    t = Tracker(repo)
    keep = _add(repo, "41", H(2), "greenhouse:first_published", title="Software Engineer I")
    drop = _add(repo, "42", H(2), "greenhouse:first_published", title="Senior Software Engineer")
    for j in (keep, drop):
        assert t.select(j, "2026-12-15", "US", "P3")
        t.move(j, "RESUME_READY")
    audit_queue(repo, NOW, apply=True)
    st = lambda j: tuple(repo.conn.execute("SELECT status, error_code FROM applications WHERE job_id=?", (j,)).fetchone())
    assert st(keep) == ("RESUME_READY", None) and st(drop) == ("WITHDRAWN", "SENIORITY_EXCLUDED")

"""Phase 2: daily replenishment controller and application tracker (synthetic sources, no network)."""
from __future__ import annotations

import pytest

from job_agent.db import Repo
from job_agent.freshness import ANY_WINDOW
from job_agent.replenish import Page, ReplenishmentController, SourceBlocked, SourceTransient, StaticSource, la_day
from job_agent.tracker import TransitionError, Tracker
from p2util import DAY, NOW, batch, confirm, make_job


@pytest.fixture
def repo(synthetic_cfg):
    return Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


def _run(cfg, repo, jobs, page_size=10, **kw):
    src = StaticSource("syn", jobs, page_size)
    ctl = ReplenishmentController(cfg, repo, None, [src], sleep=lambda s: None, **kw)
    return ctl.run(NOW), src


def _apps(repo, status=None):
    q, a = "SELECT * FROM applications WHERE day=?", [DAY]
    if status:
        q += " AND status=?"
        a.append(status)
    return [dict(r) for r in repo.conn.execute(q, a)]


def test_la_day_boundary():
    assert la_day(NOW) == DAY
    from datetime import datetime, timezone
    assert la_day(datetime(2026, 12, 9, 7, 59, tzinfo=timezone.utc)) == "2026-12-08"
    assert la_day(datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)) == "2026-12-09"


def test_fills_18_us_and_12_international_with_any_country_mix(synthetic_cfg, repo):
    jobs = batch(25, "US") + batch(10, "DE") + batch(2, "JP") + batch(3, "IE")
    plan, _ = _run(synthetic_cfg, repo, jobs)
    assert plan.pool_targets == {"US": 18, "INTL": 12}
    assert {p: len(v) for p, v in plan.selected_now.items()} == {"US": 18, "INTL": 12}
    assert sum(plan.intl_distribution.values()) == 12 and plan.gap == {}
    assert plan.confirmed_total == 0 and plan.remaining == 30          # selection is not confirmation
    assert plan.windows_used == [1]                                    # all jobs published <= 1 h ago


def test_no_per_country_quota_single_country_is_fine(synthetic_cfg, repo):
    plan, _ = _run(synthetic_cfg, repo, batch(20, "US") + batch(12, "NZ"))
    assert plan.intl_distribution == {"NZ": 12} and plan.gap == {}


@pytest.mark.parametrize("incremental,window", [(0, 1), (10, 24)])
def test_pagination_reaches_beyond_first_batch(synthetic_cfg, repo, incremental, window):
    # incremental (default): each board is paged once at the 24 h window, which covers the narrower ones
    synthetic_cfg.discovery.incremental_batch = incremental
    jobs = batch(18, "US") + batch(12, "DE")
    plan, src = _run(synthetic_cfg, repo, jobs, page_size=4)
    assert src.calls >= 8 and plan.gap == {}
    pages = repo.conn.execute("SELECT pages FROM search_state WHERE day=? AND window_hours=?",
                              (DAY, window)).fetchone()
    assert pages["pages"] >= 8
    picked = {r["job_id"] for r in _apps(repo)}
    assert len(picked) == 30


def test_progressive_windows_widen_only_up_to_24h(synthetic_cfg, repo):
    # strict policy: 1 h, 6 h, 24 h and never wider; older jobs leave a gap instead of padding the day
    jobs = batch(5, "US", hours=0.5) + batch(5, "US", hours=4) + batch(4, "US", hours=20) + \
        batch(4, "US", hours=50) + batch(5, "US", hours=600) + batch(12, "NL", hours=3)
    plan, _ = _run(synthetic_cfg, repo, jobs)
    assert plan.windows_used == [1, 6, 24]
    assert sum(len(v) for v in plan.selected_now.values()) == 26 and sum(plan.gap.values()) == 4
    picked = {r["job_id"] for r in _apps(repo)}
    old = {r["id"] for r in repo.conn.execute("SELECT id FROM jobs WHERE posted_at < '2026-12-07T20:00:00Z'")}
    assert not picked & old                     # 50 h and 600 h jobs are not even fetched in a <=24 h window


def test_overlap_duplicates_do_not_stall_wider_window(synthetic_cfg, repo):
    jobs = batch(15, "US", hours=1) + batch(12, "IE", hours=1) + batch(3, "US", hours=20)
    plan, _ = _run(synthetic_cfg, repo, jobs, page_size=5, max_empty_pages=2)
    assert len(plan.selected_now["US"]) == 18 and plan.gap == {}
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 30


def test_duplicates_across_sources_counted_once(synthetic_cfg, repo):
    jobs = batch(18, "US") + batch(12, "DE")
    mirror = [j.model_copy(update={"source": "mirror", "source_id": "m-" + j.source_id,
                                   "source_url": j.source_url + "&gclid=x"}) for j in jobs]
    ctl = ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("a", jobs), StaticSource("b", mirror)])
    plan = ctl.run(NOW)
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 30 and plan.gap == {}


def test_cross_pool_fill_when_us_short(synthetic_cfg, repo):
    plan, _ = _run(synthetic_cfg, repo, batch(10, "US") + batch(30, "DE"))
    assert len(plan.selected_now["US"]) == 10 and len(plan.selected_now["INTL"]) == 20
    assert len(plan.cross_pool) == 8 and plan.pool_targets == {"US": 10, "INTL": 20} and plan.gap == {}


def test_cross_pool_fill_when_international_short(synthetic_cfg, repo):
    plan, _ = _run(synthetic_cfg, repo, batch(40, "US") + batch(4, "JP"))
    assert len(plan.selected_now["US"]) == 26 and len(plan.selected_now["INTL"]) == 4 and plan.gap == {}


def test_insufficient_candidates_reports_accurate_gap(synthetic_cfg, repo):
    jobs = batch(5, "US") + batch(3, "DE") + batch(4, "US", kind="REJ", prefix="rej")
    plan, _ = _run(synthetic_cfg, repo, jobs)
    assert sum(len(v) for v in plan.selected_now.values()) == 8
    assert sum(plan.gap.values()) == 22
    assert plan.windows_used == [1, 6, 24]                                 # never wider, no undated pass
    assert any("Gap of 22" in s for s in plan.next_steps)
    assert all(v == "end_of_results" for v in plan.exhausted.values())


def test_p4_only_used_when_p0_to_p3_short(synthetic_cfg, repo):
    # P4 jobs are fresher and would be picked first if tier deferral were missing.
    jobs = batch(5, "US", kind="P4", hours=1) + batch(18, "US", kind="P0", hours=20) + batch(12, "DE")
    plan, _ = _run(synthetic_cfg, repo, jobs)
    assert "P4" not in plan.tier_counts and plan.gap == {}


def test_p4_fills_shortage(synthetic_cfg, repo):
    jobs = batch(5, "US", kind="P4") + batch(15, "US", kind="P2") + batch(12, "DE")
    plan, _ = _run(synthetic_cfg, repo, jobs)
    assert plan.tier_counts.get("P4") == 3 and plan.gap == {}


def test_review_tiers_ranked_after_explicit(synthetic_cfg, repo):
    jobs = batch(10, "US", kind="P2") + batch(10, "US", kind="P0") + batch(10, "US", kind="P1") + batch(12, "DE")
    plan, _ = _run(synthetic_cfg, repo, jobs)
    # the "P1" kind (3-5 years) is a stretch since 2026-12-26: P3, ranked after every apply job (the "P2" kind, visa unknown, is P1 now)
    assert plan.tier_counts["P0"] == 10 + 12 and plan.tier_counts["P1"] == 8 and "P3" not in plan.tier_counts


def test_25_confirmed_means_5_replacements(synthetic_cfg, repo):
    jobs = batch(30, "US") + batch(20, "DE")
    _run(synthetic_cfg, repo, jobs)
    t = Tracker(repo)
    apps = _apps(repo)
    for a in apps[:25]:
        confirm(t, a["job_id"])
    for a in apps[25:]:
        t.move(a["job_id"], "FAILED", error_code="FORM_ERROR")
    plan, _ = _run(synthetic_cfg, repo, jobs)
    assert plan.confirmed_total == 25 and plan.remaining == 5
    assert sum(len(v) for v in plan.selected_now.values()) == 5
    assert not set(plan.selected_now["US"] + plan.selected_now["INTL"]) & {a["job_id"] for a in apps}


def test_submission_unknown_reserves_slot_and_is_never_retried(synthetic_cfg, repo):
    jobs = batch(25, "US") + batch(15, "DE")
    _run(synthetic_cfg, repo, jobs)
    t = Tracker(repo)
    apps = _apps(repo)
    unknown = [a["job_id"] for a in apps[:3]]
    for j in unknown:
        for st in ("RESUME_READY", "FORM_READY", "APPROVED"):
            t.move(j, st)
        t.move(j, "SUBMISSION_UNKNOWN", error_code="NO_CONFIRMATION_PAGE")
    for a in apps[3:]:
        confirm(t, a["job_id"])
    plan, _ = _run(synthetic_cfg, repo, jobs)
    assert plan.confirmed_total == 27 and sum(plan.reserved_unknown.values()) == 3
    assert sum(len(v) for v in plan.selected_now.values()) == 0         # slots held, nothing re-selected
    assert any("SUBMISSION_UNKNOWN" in s for s in plan.next_steps)
    with pytest.raises(TransitionError):
        t.move(unknown[0], "SUBMITTED")                                # no automatic retry path
    with pytest.raises(TransitionError):
        t.move(unknown[0], "CONFIRMED")                                # needs evidence
    t.move(unknown[0], "CONFIRMED", user_confirmed=True)
    t.move(unknown[1], "FAILED")
    plan, _ = _run(synthetic_cfg, repo, jobs)
    assert plan.confirmed_total == 28 and len(plan.selected_now["US"] + plan.selected_now["INTL"]) == 1


def test_closed_jobs_trigger_replacement(synthetic_cfg, repo):
    jobs = batch(25, "US") + batch(15, "DE")
    _run(synthetic_cfg, repo, jobs)
    closing = {a["job_id"] for a in _apps(repo)[:3]}
    ctl = ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("syn", jobs)],
                                  is_open=lambda row: row.get("job_id", row.get("id")) not in closing)
    plan = ctl.run(NOW)
    assert set(plan.replaced_closed) == closing
    assert len(plan.selected_now["US"] + plan.selected_now["INTL"]) == 3
    assert {a["status"] for a in _apps(repo) if a["job_id"] in closing} == {"CLOSED"}
    assert len(_apps(repo, "SELECTED")) == 30


def test_closed_before_selection_is_skipped(synthetic_cfg, repo):
    jobs = batch(20, "US") + batch(12, "DE")
    dead = [jobs[0], jobs[1]]
    from job_agent.resume import job_id_for
    dead_ids = {job_id_for(j) for j in dead}
    ctl = ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("syn", jobs)],
                                  is_open=lambda row: row["id"] not in dead_ids)
    plan = ctl.run(NOW)
    assert not dead_ids & set(plan.selected_now["US"]) and len(plan.selected_now["US"]) == 18
    assert {r["status"] for r in repo.conn.execute(
        "SELECT status FROM jobs WHERE id IN (?,?)", list(dead_ids))} == {"CLOSED"}


def test_closed_listing_never_selected(synthetic_cfg, repo):
    jobs = [make_job(i, listing_status="closed", prefix="closed") for i in range(3)] + batch(18, "US") + \
        batch(12, "DE")
    plan, _ = _run(synthetic_cfg, repo, jobs)
    closed = {r["id"] for r in repo.conn.execute("SELECT id FROM jobs WHERE status='CLOSED'")}
    assert len(closed) == 3 and not closed & set(plan.selected_now["US"])


def test_total_never_exceeds_target_after_cross_pool(synthetic_cfg, repo):
    _run(synthetic_cfg, repo, batch(10, "US") + batch(30, "DE"))
    plan, _ = _run(synthetic_cfg, repo, batch(10, "US", prefix="late"))
    assert sum(len(v) for v in plan.selected_now.values()) == 0 and len(_apps(repo)) == 30


# ------------------------------------------------------------------ source failures and guards
class BlockedSource:
    id, permitted = "walled", True

    def __init__(self):
        self.calls = 0

    def fetch(self, window_hours, cursor, now):
        self.calls += 1
        raise SourceBlocked("login wall / CAPTCHA")


class FlakySource:
    id, permitted = "flaky", True

    def __init__(self, fails, jobs):
        self.fails, self.jobs, self.calls = fails, jobs, 0

    def fetch(self, window_hours, cursor, now):
        self.calls += 1
        if self.calls <= self.fails:
            raise SourceTransient("HTTP 503")
        return Page(self.jobs if cursor is None else [], None)


class EndlessSource:
    id, permitted = "endless", True

    def __init__(self):
        self.n = 0

    def fetch(self, window_hours, cursor, now):
        self.n += 1
        return Page([make_job(self.n, kind="REJ", prefix="endless")], str(self.n))


def test_blocked_source_stops_for_the_day_and_is_not_bypassed(synthetic_cfg, repo):
    blocked = BlockedSource()
    ctl = ReplenishmentController(synthetic_cfg, repo, None, [blocked, StaticSource("ok", batch(5, "US"))],
                                  sleep=lambda s: None)
    plan = ctl.run(NOW)
    assert blocked.calls == 1
    assert any("not bypassed" in b for b in plan.blockers)
    assert any("Resolve source blockers" in s for s in plan.next_steps)
    assert sum(plan.gap.values()) == 25


def test_transient_errors_use_bounded_backoff(synthetic_cfg, repo):
    sleeps: list[float] = []
    flaky = FlakySource(2, batch(18, "US") + batch(12, "DE"))
    plan = ReplenishmentController(synthetic_cfg, repo, None, [flaky], sleep=sleeps.append).run(NOW)
    assert sleeps == [1.0, 2.0] and plan.gap == {}


@pytest.mark.parametrize("incremental,windows", [(0, 3), (10, 1)])
def test_transient_errors_give_up_after_retries(synthetic_cfg, repo, incremental, windows):
    # legacy: the 1 h, 6 h and 24 h windows each retry; incremental: one 24 h attempt covers all three
    synthetic_cfg.discovery.incremental_batch = incremental
    sleeps: list[float] = []
    flaky = FlakySource(10 ** 6, [])
    plan = ReplenishmentController(synthetic_cfg, repo, None, [flaky], sleep=sleeps.append,
                                   max_transient_retries=2).run(NOW)
    assert flaky.calls == 3 * windows and all(s <= 30 for s in sleeps)
    assert any("transient errors" in b for b in plan.blockers) and sum(plan.gap.values()) == 30


def test_loop_guard_stops_endless_source(synthetic_cfg, repo):
    plan = ReplenishmentController(synthetic_cfg, repo, None, [EndlessSource()], max_rounds=7,
                                   max_pages_per_window=10 ** 6).run(NOW)
    assert plan.rounds == 7 and any("loop guard" in b for b in plan.blockers)


def test_page_limit_guard(synthetic_cfg, repo):
    plan = ReplenishmentController(synthetic_cfg, repo, None, [EndlessSource()], max_pages_per_window=3).run(NOW)
    assert all(v == "page_limit_3" for v in plan.exhausted.values()) and sum(plan.gap.values()) == 30


def test_not_permitted_source_never_fetched(synthetic_cfg, repo):
    src = StaticSource("tos_forbidden", batch(30, "US"), permitted=False)
    plan = ReplenishmentController(synthetic_cfg, repo, None, [src]).run(NOW)
    assert src.calls == 0 and all(v.startswith("not_permitted") for v in plan.exhausted.values())


# ------------------------------------------------------------------ tracker
def test_tracker_rules(repo, synthetic_cfg):
    from job_agent.pipeline import process_batch
    from job_agent.resume import job_id_for
    job = make_job(1)
    process_batch([job], synthetic_cfg, repo, None, NOW)
    jid = job_id_for(job)
    t = Tracker(repo)
    assert t.select(jid, DAY, "US", "P0") and not t.select(jid, DAY, "US", "P0")
    with pytest.raises(TransitionError):
        t.move(jid, "SUBMITTED")                       # must pass resume/form/approval first
    for st in ("RESUME_READY", "FORM_READY", "APPROVED", "SUBMITTED"):
        t.move(jid, st)
    with pytest.raises(TransitionError):
        t.move(jid, "CONFIRMED")                       # no ref, no user confirmation
    t.move(jid, "CONFIRMED", confirmation_ref="email:2026-12-08")
    with pytest.raises(TransitionError):
        t.move(jid, "FAILED")                          # terminal
    assert t.counts(DAY) == {"US": {"CONFIRMED": 1}, "INTL": {}}
    with pytest.raises(TransitionError):
        t.move("missing", "FAILED")


def test_each_selection_is_prepared_immediately_and_a_failure_keeps_it(synthetic_cfg, repo):
    seen = []

    def prepare(jid):
        seen.append(jid)
        if len(seen) == 2:
            raise RuntimeError("resume engine down")
    jobs = batch(18, "US") + batch(12, "DE")
    plan = ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("a", jobs)], on_select=prepare).run(NOW)
    picked = [j for v in plan.selected_now.values() for j in v]
    assert sorted(seen) == sorted(picked) and len(picked) == 30   # each one prepared while discovery runs
    assert len(seen) == len(set(seen))                             # never prepared twice
    assert repo.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 30


def test_fresh_scan_slot_reopens_a_source_exhausted_earlier_today(synthetic_cfg, tmp_path):
    repo = Repo(tmp_path / "s.sqlite3")
    src = StaticSource("syn", [])
    ctl = ReplenishmentController(synthetic_cfg, repo, None, [src])
    st = ctl._state(DAY, "syn", 24)
    st.update(exhausted=1, reason="end_of_results")
    ctl._save_state(DAY, "syn", 24, st)
    assert ctl._state(DAY, "syn", 24)["exhausted"] == 1
    src.cache_slot = "-s0920"                      # run-day --fresh-slot: a new pass over refetched boards
    assert ctl._state(DAY, "syn", 24)["exhausted"] == 0
    st = ctl._state(DAY, "syn", 24)
    st.update(exhausted=1, reason="blocked: HTTP 403")
    ctl._save_state(DAY, "syn", 24, st)
    src.cache_slot = "-s1000"
    assert ctl._blocked_today(DAY, "syn")          # a blocked source stays stopped for the whole day

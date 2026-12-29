"""Incremental discovery: boards are fetched in small batches and the best tiers are selected + prepared after
each batch (not after every board); oversized Greenhouse boards are read as list + per-job JDs; the dashboard
change marker and auto-refresh script. Synthetic data only, no network."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from job_agent.db import Repo
from job_agent.replenish import ReplenishmentController, StaticSource
from job_agent.resume import job_id_for
from p2util import NOW, batch, make_job


@pytest.fixture
def repo(synthetic_cfg):
    return Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


class Recorder:
    """Shared event log: which board was fetched and which job was prepared, in order."""

    def __init__(self):
        self.events: list[tuple[str, str]] = []


class LoggedSource(StaticSource):
    def __init__(self, log: Recorder, sid: str, jobs, **kw):
        super().__init__(sid, jobs, **kw)
        self.log = log

    def fetch(self, window_hours, cursor, now):
        self.log.events.append(("fetch", self.id))
        return super().fetch(window_hours, cursor, now)


def _boards(log, n_boards, jobs_for):
    return [LoggedSource(log, f"b{i}", jobs_for(i)) for i in range(n_boards)]


def test_jobs_are_prepared_after_the_first_batch_not_after_every_board(synthetic_cfg, repo):
    synthetic_cfg.discovery.incremental_batch = 2
    log = Recorder()
    srcs = _boards(log, 6, lambda i: batch(3, "US", kind="P2", prefix=f"b{i}"))
    ctl = ReplenishmentController(synthetic_cfg, repo, None, srcs, sleep=lambda s: None,
                                  on_select=lambda jid: log.events.append(("prepare", jid)))
    ctl.run(NOW)
    first_prepare = next(i for i, e in enumerate(log.events) if e[0] == "prepare")
    first_fetch_last_board = next(i for i, e in enumerate(log.events) if e == ("fetch", "b5"))
    assert first_prepare < first_fetch_last_board          # prepared while later boards were still unread
    fetched_before = {e[1] for e in log.events[:first_prepare] if e[0] == "fetch"}
    assert fetched_before == {"b0", "b1"}                  # exactly one batch was read before preparing


def test_legacy_order_when_disabled(synthetic_cfg, repo):
    synthetic_cfg.discovery.incremental_batch = 0
    log = Recorder()
    srcs = _boards(log, 4, lambda i: batch(3, "US", kind="P2", prefix=f"b{i}"))
    ReplenishmentController(synthetic_cfg, repo, None, srcs, sleep=lambda s: None,
                            on_select=lambda jid: log.events.append(("prepare", jid))).run(NOW)
    first_prepare = next(i for i, e in enumerate(log.events) if e[0] == "prepare")
    assert {e[1] for e in log.events[:first_prepare] if e[0] == "fetch"} == {"b0", "b1", "b2", "b3"}


def test_reserve_keeps_slots_for_a_higher_tier_found_later(synthetic_cfg, repo):
    synthetic_cfg.discovery.incremental_batch = 1
    synthetic_cfg.discovery.incremental_reserve = 3
    us_target = round(synthetic_cfg.search.target_daily_applications * synthetic_cfg.search.us_target_share)
    early = StaticSource("early", batch(us_target + 10, "US", kind="P2", prefix="p2"))
    late_p0 = make_job(1, "US", kind="P0", hours=2, prefix="lateP0")
    late = StaticSource("late", [late_p0])
    plan = ReplenishmentController(synthetic_cfg, repo, None, [early, late], sleep=lambda s: None).run(NOW)
    assert job_id_for(late_p0) in plan.selected_now["US"]   # the P0 on the last board still got a slot
    # (no international candidates: the existing cross-pool fill gives their slots to US; never above 30)
    assert sum(len(v) for v in plan.selected_now.values()) <= synthetic_cfg.search.target_daily_applications


def test_lower_tiers_wait_for_the_complete_pass(synthetic_cfg, repo):
    synthetic_cfg.discovery.incremental_batch = 1
    log = Recorder()
    srcs = [LoggedSource(log, "p3", batch(2, "US", kind="P3", prefix="p3")),
            LoggedSource(log, "last", batch(1, "US", kind="REJ", prefix="rej"))]
    ReplenishmentController(synthetic_cfg, repo, None, srcs, sleep=lambda s: None,
                            on_select=lambda jid: log.events.append(("prepare", jid))).run(NOW)
    first_prepare = next(i for i, e in enumerate(log.events) if e[0] == "prepare")
    assert ("fetch", "last") in log.events[:first_prepare]   # P3 only after every board was read


def test_newest_postings_are_selected_first_within_a_tier(synthetic_cfg, repo):
    synthetic_cfg.discovery.incremental_batch = 5
    fresh = make_job(1, "US", kind="P2", hours=0.5, prefix="fresh")
    older = batch(5, "US", kind="P2", hours=20, prefix="older")
    seen = []
    ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("a", older + [fresh])],
                            sleep=lambda s: None, on_select=seen.append).run(NOW)
    assert seen[0] == job_id_for(fresh)                       # the <1 h window is selected first


def test_freshness_limit_still_strict(synthetic_cfg, repo):
    synthetic_cfg.discovery.incremental_batch = 1
    stale = batch(5, "US", kind="P0", hours=30, prefix="stale")
    plan = ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("s", stale)],
                                   sleep=lambda s: None).run(NOW)
    assert not any(plan.selected_now.values())               # older than 24 h is never selected


# ------------------------------------------------------------------ oversized Greenhouse boards
class FakeTransport:
    def __init__(self, list_jobs, details, cap_exceeded=True):
        self.list_jobs, self.details, self.cap_exceeded = list_jobs, details, cap_exceeded
        self.urls: list[str] = []

    def __call__(self, url, headers, timeout):
        from job_agent.sources.http import MAX_BYTES, Response
        self.urls.append(url)
        if url.endswith("?content=true"):
            body = b" " * (MAX_BYTES + 1) if self.cap_exceeded else json.dumps({"jobs": []}).encode()
            return Response(200, url, body, {})
        if url.rstrip("/").endswith("/jobs"):
            return Response(200, url, json.dumps({"jobs": self.list_jobs}).encode(), {})
        jid = url.rsplit("/", 1)[1]
        if jid in self.details:
            return Response(200, url, json.dumps(self.details[jid]).encode(), {})
        return Response(404, url, b"{}", {})


def _gh_row(i, title, hours, loc="San Francisco, CA, United States"):
    ts = (NOW - timedelta(hours=hours)).isoformat()
    return {"id": i, "title": title, "location": {"name": loc}, "first_published": ts, "updated_at": ts,
            "absolute_url": f"https://boards.greenhouse.io/big/jobs/{i}", "requisition_id": f"R{i}"}


def test_oversized_greenhouse_board_reads_list_then_only_fresh_in_scope_jds(tmp_path):
    from job_agent.sources.ats_feeds import GreenhouseFeed
    from job_agent.sources.http import HttpClient
    rows = [_gh_row(1, "Software Engineer, New Grad", 2), _gh_row(2, "Backend Engineer", 30),      # stale
            _gh_row(3, "Account Executive", 1), _gh_row(4, "Senior Staff Software Engineer", 1),  # out of scope
            _gh_row(5, "Software Engineer I", 5)]
    details = {str(r["id"]): dict(r, content="&lt;p&gt;0-2 years of experience with Python.&lt;/p&gt;", offices=[])
               for r in rows}
    t = FakeTransport(rows, details)
    http = HttpClient(["boards-api.greenhouse.io"], transport=t, cache_dir=tmp_path / "fc", sleep=lambda s: None)
    feed = GreenhouseFeed("big", "Big Co", http, countries=["US"])
    jobs = feed.all_jobs(NOW)
    assert sorted(j.source_id for j in jobs) == ["1", "5"]
    assert all("0-2 years" in j.jd_text for j in jobs)
    detail_urls = [u for u in t.urls if u.rsplit("/", 1)[1].isdigit()]
    assert sorted(u.rsplit("/", 1)[1] for u in detail_urls) == ["1", "5"]   # JDs only for fresh, in-scope rows
    assert feed.stats.list_mode
    # the board is remembered as oversized: the next pass skips the oversized request entirely
    t2 = FakeTransport(rows, details)
    feed2 = GreenhouseFeed("big", "Big Co", HttpClient(["boards-api.greenhouse.io"], transport=t2,
                                                        cache_dir=tmp_path / "fc", sleep=lambda s: None),
                           countries=["US"])
    feed2.cache_slot = "-s0100"                              # a new scan slot: nothing served from the day cache
    feed2.all_jobs(NOW)
    assert not any(u.endswith("?content=true") for u in t2.urls)


def test_oversized_board_detail_fetches_are_capped(tmp_path):
    from job_agent.sources.ats_feeds import GreenhouseFeed
    from job_agent.sources.http import HttpClient
    rows = [_gh_row(i, "Software Engineer", 1 + i / 10) for i in range(1, 11)]
    details = {str(r["id"]): dict(r, content="Python", offices=[]) for r in rows}
    t = FakeTransport(rows, details)
    feed = GreenhouseFeed("big", "Big Co", HttpClient(["boards-api.greenhouse.io"], transport=t,
                                                      cache_dir=tmp_path / "fc", sleep=lambda s: None),
                          countries=["US"])
    feed.detail_max = 3
    jobs = feed.all_jobs(NOW)
    assert len(jobs) == 3 and feed.stats.detail_capped == 7
    assert sorted(j.source_id for j in jobs) == ["1", "2", "3"]       # the newest first


def test_normal_board_never_uses_list_mode(tmp_path):
    from job_agent.sources.ats_feeds import GreenhouseFeed
    from job_agent.sources.http import HttpClient
    t = FakeTransport([], {}, cap_exceeded=False)
    feed = GreenhouseFeed("small", "Small", HttpClient(["boards-api.greenhouse.io"], transport=t,
                                                       cache_dir=tmp_path / "fc", sleep=lambda s: None))
    assert feed.all_jobs(NOW) == [] and not feed.stats.list_mode and len(t.urls) == 1


# ------------------------------------------------------------------ dashboard auto-refresh
def test_dashboard_change_marker_and_script(synthetic_cfg, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import job_agent.cli  # noqa: F401
    from job_agent.dashboard.app import create_app
    from p2util import add_queue_rows
    repo = Repo(tmp_path / "dash.sqlite3")
    c = TestClient(create_app(synthetic_cfg, repo, "tok"), base_url="http://127.0.0.1:8765")
    assert c.get("/api/changes").status_code == 401                    # behind the same login
    assert c.get("/static/autorefresh.js").status_code == 401
    assert c.get("/login?token=tok", follow_redirects=False).status_code == 303
    t0 = c.get("/api/changes").json()["token"]
    page = c.get("/applications")
    assert f'data-changes="{t0}"' in page.text and '<script src="/static/autorefresh.js"' in page.text
    csp = page.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src", 1)[1]
    js = c.get("/static/autorefresh.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert "submit()" not in js.text and ".submit(" not in js.text          # never submits a form
    assert c.get("/api/changes").json()["token"] == t0                 # no change, same marker
    add_queue_rows(repo, ["a1b2c3d4e5f60718"])                         # a newly prepared application
    assert c.get("/api/changes").json()["token"] != t0


def test_loop_guard_scales_with_the_number_of_boards(synthetic_cfg):
    """Regression (2026-12-17): 315 boards hit the fixed 200-round guard after 199 boards."""
    from job_agent.db import Repo
    from job_agent.replenish import ReplenishmentController, StaticSource
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    srcs = [StaticSource(f"s{i}", [], page_size=10) for i in range(300)]
    synthetic_cfg.discovery.incremental_batch = 10
    assert ReplenishmentController(synthetic_cfg, repo, None, srcs).max_rounds >= 900
    assert ReplenishmentController(synthetic_cfg, repo, None, srcs[:5]).max_rounds == 200
    synthetic_cfg.discovery.incremental_batch = 0
    assert ReplenishmentController(synthetic_cfg, repo, None, srcs).max_rounds == 200

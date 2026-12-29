"""Regression tests for the independent Codex review (CODEX_REVIEW.md). Each test names the finding it pins.
Synthetic data only; network, gh and model calls are faked."""
from __future__ import annotations

import json
import subprocess
from datetime import timedelta

import pytest

from job_agent.db import Repo
from job_agent.engines.base import EngineRequest
from job_agent.engines.deterministic import DeterministicEngine
from job_agent.evidence.github import GitHubEvidence
from job_agent.facts import seed_registry
from job_agent.jobstore import JobStore
from job_agent.models import Bullet, JobInput
from job_agent.pipeline import process_batch, ranked
from job_agent.replenish import ReplenishmentController, SourceBlocked, SourceTransient, StaticSource
from job_agent.sources.http import HttpClient, Response
from job_agent.tracker import TransitionError, Tracker
from job_agent.util import PROJECT_ROOT
from job_agent.validate.content import validate_content
from p2util import DAY, NOW, batch, confirm, make_job

SYN = (PROJECT_ROOT / "templates" / "synthetic_master.tex").read_text(encoding="utf-8")


@pytest.fixture
def repo(synthetic_cfg):
    return Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


def _ctl(cfg, repo, jobs, page_size=10):
    return ReplenishmentController(cfg, repo, None, [StaticSource("syn", jobs, page_size)], sleep=lambda s: None)


def _classify(cfg, jd, country="US", title="Software Engineer", **over):
    from job_agent.classify import classify
    job = JobInput(source="t", source_id="1", employer="Example", title=title, country=country, location="X",
                   jd_text=jd, **over)
    return classify(job, cfg, cfg.candidate.work_authorized_countries)


# ------------------------------------------------------------------ CR-05 tier priority beats freshness
def test_cr05_older_p0_beats_fresh_p3(synthetic_cfg, repo):
    synthetic_cfg.search.target_daily_applications = 1
    synthetic_cfg.search.us_target_share = 1.0
    jobs = [make_job(1, kind="P3", hours=1, prefix="fresh"), make_job(2, kind="P0", hours=20, prefix="old")]       # older, within 24 h
    plan = _ctl(synthetic_cfg, repo, jobs).run(NOW)
    sel = repo.conn.execute("SELECT tier FROM applications").fetchall()
    assert [r["tier"] for r in sel] == ["P0"] and plan.gap == {}


def test_cr05_p0_p1_across_all_windows_before_p2_p3(synthetic_cfg, repo):
    # mirrors the dry-run pattern: many fresh P3, a few older P0/P1
    jobs = batch(25, "US", kind="P3", hours=2) + batch(3, "US", kind="P0", hours=20) + \
        batch(2, "US", kind="P1", hours=23) + batch(12, "DE", kind="P0", hours=3)
    plan = _ctl(synthetic_cfg, repo, jobs).run(NOW)
    us = [r["tier"] for r in repo.conn.execute("SELECT tier FROM applications WHERE pool='US'")]
    # the 3-5 year jobs are stretch now (P3 at best, user rule 2026-12-26)
    assert us.count("P0") == 3 and us.count("P1") == 0 and us.count("P3") == 15 and plan.gap == {}


def test_cr05_selection_records_reclassified_tier(synthetic_cfg, repo):
    """After official-JD enrichment the *fresh* tier is stored with the application, not the stale row tier."""
    synthetic_cfg.search.target_daily_applications = 1
    synthetic_cfg.search.us_target_share = 1.0
    jobs = [make_job(1, kind="P2", hours=1)]

    def is_open(row):
        repo.conn.execute("UPDATE jobs SET tier='P0' WHERE id=?", (row["id"],))
        repo.conn.commit()
        return "OPEN"
    ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("syn", jobs)], is_open=is_open,
                            sleep=lambda s: None).run(NOW)
    assert repo.conn.execute("SELECT tier FROM applications").fetchone()[0] == "P0"


# ------------------------------------------------------------------ CR-08 day accounting + atomic transitions
def test_cr08_unfinished_work_carries_over_instead_of_a_fresh_30(synthetic_cfg, repo):
    _ctl(synthetic_cfg, repo, batch(40, "US") + batch(20, "DE")).run(NOW)
    assert repo.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 30
    # next LA day (01:00), yesterday's postings are 14 h old: still fresh, still occupying today's capacity
    plan = _ctl(synthetic_cfg, repo, batch(40, "US") + batch(20, "DE")).run(NOW + timedelta(hours=13))
    assert plan.day != "2026-12-08"
    assert sum(len(v) for v in plan.selected_now.values()) == 0        # yesterday's 30 still occupy capacity
    assert repo.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 30
    assert sum(plan.active.values()) == 30


def test_cr08_confirmation_counts_on_the_day_it_happened(synthetic_cfg, repo):
    _ctl(synthetic_cfg, repo, batch(40, "US") + batch(20, "DE")).run(NOW)
    jid = repo.conn.execute("SELECT job_id FROM applications LIMIT 1").fetchone()[0]
    confirm(Tracker(repo), jid)
    repo.conn.execute("UPDATE applications SET confirmed_at='2026-12-09T18:00:00Z' WHERE job_id=?", (jid,))
    repo.conn.commit()
    t = Tracker(repo)
    assert "CONFIRMED" not in t.counts(DAY)["US"] and "CONFIRMED" not in t.counts(DAY)["INTL"]
    nxt = t.counts("2026-12-09")
    assert nxt["US"].get("CONFIRMED", 0) + nxt["INTL"].get("CONFIRMED", 0) == 1


def test_cr08_transition_is_conditional(synthetic_cfg, repo):
    process_batch([make_job(1)], synthetic_cfg, repo, None, NOW)
    jid = repo.conn.execute("SELECT id FROM jobs").fetchone()[0]
    t = Tracker(repo)
    t.select(jid, DAY, "US", "P0")
    with pytest.raises(TransitionError, match="expected RESUME_READY"):
        t.move(jid, "FORM_READY", expect="RESUME_READY")          # another process moved it already
    t.move(jid, "RESUME_READY", expect="SELECTED")
    assert t.status(jid) == "RESUME_READY"


def test_cr08_run_lock_blocks_concurrent_run(synthetic_cfg, repo):
    from job_agent.orchestrate import DailyOrchestrator
    lock = synthetic_cfg.path("data") / "run-day.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    import os
    lock.write_text(f"pid={os.getpid()}")                           # a LIVE concurrent run
    run = DailyOrchestrator(synthetic_cfg, repo, None, [], None, None, None).run(NOW, backup=False)
    assert any("another run-day" in b for b in run.blockers) and run.plan is None
    assert lock.exists()                                            # someone else's lock is left alone


# ------------------------------------------------------------------ CR-13 dedupe replay, backfill, history
def test_cr13_unclassified_row_is_classified_on_replay(synthetic_cfg, repo):
    job = make_job(1)
    JobStore(repo).upsert(job, first_seen="2026-12-08T19:00:00Z")      # crash before classification
    assert repo.conn.execute("SELECT status, tier FROM jobs").fetchone()["tier"] is None
    process_batch([job], synthetic_cfg, repo, None, NOW)
    row = repo.conn.execute("SELECT status, tier FROM jobs").fetchone()
    assert row["status"] in ("ELIGIBLE", "REVIEW") and row["tier"] == "P0"


def test_cr13_requisition_backfilled_so_distinct_requisitions_stay_distinct(synthetic_cfg, repo):
    url = "https://careers.example.org/jobs/generic"
    a = make_job(1, requisition_id=None, source_url=url, prefix="u")
    b = make_job(1, requisition_id="REQ-A", source_url=url, prefix="u")
    c = make_job(1, requisition_id="REQ-B", source_url=url, prefix="u")
    for j in (a, b, c):
        process_batch([j], synthetic_cfg, repo, None, NOW)
    reqs = sorted(r[0] for r in repo.conn.execute("SELECT requisition_id FROM jobs"))
    assert reqs == ["REQ-A", "REQ-B"]


def test_cr13_history_imported_after_ingest_is_never_selected(synthetic_cfg, repo):
    synthetic_cfg.search.target_daily_applications = 1
    synthetic_cfg.search.us_target_share = 1.0
    job = make_job(1)
    process_batch([job], synthetic_cfg, repo, None, NOW)
    JobStore(repo).import_history([{"employer": job.employer, "title": job.title,
                                    "requisition_id": job.requisition_id, "url": job.source_url}])
    _ctl(synthetic_cfg, repo, []).run(NOW)
    assert repo.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 0
    assert repo.conn.execute("SELECT status FROM jobs").fetchone()[0] == "DUPLICATE"


# ------------------------------------------------------------------ CR-14 report reflects final state
def test_cr14_refresh_reports_gap_after_a_late_block(synthetic_cfg, repo):
    ctl = _ctl(synthetic_cfg, repo, batch(18, "US") + batch(12, "DE"))
    plan = ctl.run(NOW)
    assert plan.gap == {}
    jid = repo.conn.execute("SELECT job_id FROM applications WHERE pool='US' LIMIT 1").fetchone()[0]
    Tracker(repo).move(jid, "BLOCKED", error_code="RESUME_BLOCKED")
    ctl.refresh(DAY, plan)
    assert plan.gap == {"US": 1} and sum(plan.tier_counts.values()) == 29      # BLOCKED not counted


# ------------------------------------------------------------------ CR-06 screening context
def test_cr06_preferred_section_heading_scopes_years(synthetic_cfg):
    jd = ("We sponsor work visas.\nMinimum qualifications:\n0-2 years of experience with Python.\n"
          "Preferred qualifications:\n6 years of experience with distributed systems.\n")
    c = _classify(synthetic_cfg, jd)
    assert c.status != "REJECTED" and c.experience == "junior" and c.tier == "P0", c.hard_blockers


def test_cr06_years_required_phrasings(synthetic_cfg):
    for jd in ("7 years required. Junior friendly team.", "7 years' experience in backend systems."):
        c = _classify(synthetic_cfg, jd, title="Junior Software Engineer")
        assert c.status == "REJECTED" and "experience: min 7 years" in c.hard_blockers, jd


def test_cr06_language_requirement_scoped_to_its_clause(synthetic_cfg):
    c = _classify(synthetic_cfg, "Japanese office experience preferred, Python required. 0-2 years of experience.",
                  "JP")
    assert c.language.status == "local_optional"
    c = _classify(synthetic_cfg, "日本語必須。0-2 years of experience.", "JP")
    assert c.language.status == "local_required" and c.status == "REJECTED"
    c = _classify(synthetic_cfg, "日本語は不要です。English is our working language. 0-2 years of experience.", "JP")
    assert c.language.status == "english_sufficient"


def test_cr06_graduation_by_year_is_an_upper_bound(synthetic_cfg):
    from job_agent.classify import graduation_years
    years, _ = graduation_years("Candidates must graduate by 2027.")
    assert 2026 in years and 2027 in years and 2028 not in years


def test_cr06_residency_is_not_work_authorization(synthetic_cfg):
    synthetic_cfg.candidate.work_authorized_countries = ["JP"]
    c = _classify(synthetic_cfg, "Japan residents only. 0-2 years of experience. English is our working language.",
                  "JP")
    assert c.status != "REJECTED" and any(r.startswith("residency_required_confirm_residence") for r in
                                          c.review_reasons)


def test_cr06_unknown_handling_flags_are_honored(synthetic_cfg):
    synthetic_cfg.search.allow_unknown_sponsorship = False
    c = _classify(synthetic_cfg, "0-2 years of experience with Python.")
    assert c.status == "REJECTED" and "sponsorship_unspecified_disallowed_by_config" in c.hard_blockers


def test_cr12_senior_titles_never_rank_as_junior(synthetic_cfg):
    c = _classify(synthetic_cfg, "We sponsor work visas. 1+ years of experience.", title="Sr. Software Engineer")
    assert c.verdict == "reject" and c.tier is None and "senior_title: 'Sr'" in c.hard_blockers
    # a leadership title is not rejected by the title alone, but never ranks as a 0-2 year role
    c = _classify(synthetic_cfg, "We sponsor work visas. 1+ years of experience.", title="Backend Architect")
    assert c.experience == "stretch" and c.tier == "P3" and "leadership_title_ranked_as_stretch" in c.review_reasons


def test_cr12_graduate_programme_title_classified_from_jd(synthetic_cfg):
    c = _classify(synthetic_cfg, "Join our software engineer graduate track. We sponsor work visas. "
                  "0-2 years of experience.", "UK", title="Graduate Programme 2027")
    assert c.family == "swe" and c.status != "REJECTED"


def test_cr12_feed_keeps_early_career_titles_and_japanese_locations():
    from job_agent.geo import country_of
    from job_agent.sources.ats_feeds import GreenhouseFeed
    f = GreenhouseFeed("x", "X", HttpClient([], transport=lambda *a: None))
    assert f._scope("Graduate Programme 2027") and not f._scope("Account Executive")
    assert not f._scope("Software Engineering Intern")
    assert GreenhouseFeed("x", "X", HttpClient([], transport=lambda *a: None), internships=True)._scope(
        "Software Engineering Intern")
    assert country_of("東京都千代田区") == "JP" and country_of("大阪") == "JP"


# ------------------------------------------------------------------ CR-04 factual grounding
@pytest.fixture
def reg():
    return seed_registry(SYN, source="synthetic_master.tex")


def _content_with(reg, text, fact_id="proj.incident-triage-bot.b2"):
    ids = [f.id for f in reg.usable("experience")]
    c = DeterministicEngine().generate(EngineRequest(
        JobInput(source="m", source_id="t", employer="E", title="Backend Engineer", country="US",
                 jd_text="Python FastAPI LLM role"), reg, "", ids)).model_copy(deep=True)
    proj = next(p for p in c.projects if p.project_id == fact_id.rsplit(".", 1)[0])
    proj.bullets[0] = Bullet(text=text, fact_ids=[fact_id])
    return validate_content(c, reg, ids)


def test_cr04_reused_number_with_new_meaning_is_blocked(reg):
    rep = _content_with(reg, "Led **20** engineers to add retries and timeouts to the triage service.")
    codes = {i.code for i in rep.errors()}
    assert {"NUMBER_UNIT_MISMATCH", "UNSUPPORTED_CLAIM"} <= codes, rep.issues


def test_cr04_unknown_tech_shaped_token_is_blocked(reg):
    rep = _content_with(reg, "Added retries and timeouts with Temporal and gRPC to track accuracy.")
    assert "UNSUPPORTED_TECH" in {i.code for i in rep.errors()}, rep.issues


def test_cr04_faithful_rewording_still_passes(reg):
    rep = _content_with(reg, "Added retries, timeouts and a **20-case** evaluation set to track accuracy.")
    assert rep.ok, rep.issues


# ------------------------------------------------------------------ CR-09 / CR-10 resume cache + engine
def test_cr09_damaged_cached_pdf_is_not_a_cache_hit(tmp_path):
    from job_agent.resume import _artifact_intact
    from job_agent.util import sha256_file
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4 a")
    row = {"pdf_path": str(pdf), "pdf_hash": sha256_file(pdf)}
    assert _artifact_intact(row)
    pdf.write_bytes(b"%PDF-1.4 tampered")
    assert not _artifact_intact(row)
    pdf.unlink()
    assert not _artifact_intact(row)


def test_cr10_unknown_engine_is_refused_and_budget_persists(synthetic_cfg, repo):
    from job_agent.cli_day import build_resume_pipeline
    reg = seed_registry(SYN)
    pipe, why = build_resume_pipeline(synthetic_cfg, repo, reg, "cdoex", 5)
    assert pipe is None and "unknown resume engine" in why
    for _ in range(3):                                     # 3 codex calls already made today (other process)
        repo.event("engine_call", "codex:ok")
    repo.event("engine_call", "deterministic:ok")         # deterministic calls never use the codex budget
    pipe, why = build_resume_pipeline(synthetic_cfg, repo, reg, "codex", 3)
    assert pipe is None and "3/3" in why
    pipe, _ = build_resume_pipeline(synthetic_cfg, repo, reg, "codex", 5)
    assert pipe is not None and pipe.engine.max_calls == 2


# ------------------------------------------------------------------ CR-15 partial GitHub snapshots
class _FlakyTreeGh:
    SHA = "a" * 40

    def __init__(self, tree_ok: bool):
        self.tree_ok = tree_ok

    def __call__(self, argv, timeout):
        ep, o = argv[-1], "repos/synthetic-owner/demo"
        table = {o: {"default_branch": "main", "html_url": "https://github.com/synthetic-owner/demo"},
                 f"{o}/commits/main": {"sha": self.SHA}, f"{o}/languages": {"Python": 1}}
        if self.tree_ok:
            table[f"{o}/git/trees/{self.SHA}?recursive=1"] = {"truncated": False, "tree": []}
        if ep not in table:
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 503")
        return subprocess.CompletedProcess(argv, 0, json.dumps(table[ep]), "")


def test_cr15_partial_snapshot_is_retried_not_cached(tmp_path):
    url = "https://github.com/synthetic-owner/demo"
    r = GitHubEvidence(tmp_path, runner=_FlakyTreeGh(False)).refresh(url)
    assert r.status == "PARTIAL" and "tree" in r.message
    r2 = GitHubEvidence(tmp_path, runner=_FlakyTreeGh(True)).refresh(url)
    assert r2.status == "REFRESHED"                                     # not CACHE_HIT on the same SHA
    r3 = GitHubEvidence(tmp_path, runner=_FlakyTreeGh(False)).refresh(url)
    assert r3.status in ("CACHE_HIT", "STALE_CACHE")                    # a complete snapshot is never replaced
    snap = json.loads(r3.path.read_text(encoding="utf-8"))
    assert snap["incomplete"] == []


# ------------------------------------------------------------------ CR-16 privacy
def test_cr16_protected_paths_are_refused_by_the_scanner():
    import importlib.util
    spec = importlib.util.spec_from_file_location("chk", PROJECT_ROOT / "scripts" / "check_no_pii.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main(["profile/answers.yaml"]) == 1 and mod.main(["USER_CONFIRMATION.md"]) == 1
    assert mod.main([".env.example"]) == 0


def test_cr16_unmatched_answer_value_stays_out_of_reasons():
    from job_agent.answers import Answers, FormField, resolve
    ans = Answers({"known": {"relocation": {"value": "Maybe-SECRET", "status": "user_confirmed"}}})
    f = FormField("a", "select", "select-one", "Are you open to relocation? *", required=True,
                  options=[{"label": "Yes", "idx": "1"}, {"label": "No", "idx": "0"}])
    r = resolve([f], ans, "US", None)[0]
    assert r.action == "needs_human" and "SECRET" not in r.reason and r.suggested == "Maybe-SECRET"


# ------------------------------------------------------------------ CR-17 source failures
def test_cr17_long_retry_after_stops_source_and_short_one_backs_off():
    def net(status, headers):
        return lambda url, h, t: Response(status, url, b"", headers)
    with pytest.raises(SourceBlocked, match="Retry-After 3600"):
        HttpClient(["api.example.org"], transport=net(429, {"Retry-After": "3600"}), min_interval_s=0).get(
            "https://api.example.org/x")
    with pytest.raises(SourceTransient):
        HttpClient(["api.example.org"], transport=net(429, {"Retry-After": "5"}), min_interval_s=0).get(
            "https://api.example.org/x")


def test_cr17_redirect_off_allowlist_refused_before_following():
    from job_agent.sources.http import _CheckedRedirects
    h = _CheckedRedirects(lambda u: u.startswith("https://api.example.org/"))
    with pytest.raises(SourceBlocked, match="evil.example.net"):
        h.redirect_request(None, None, 302, "Found", {}, "https://evil.example.net/x")


# ------------------------------------------------------------------ CR-03 test-only host override
def test_cr03_allow_host_is_loopback_only():
    from job_agent.ats.engine import loopback_only
    assert loopback_only(["127.0.0.1", "localhost"]) == ["127.0.0.1", "localhost"]
    with pytest.raises(ValueError):
        loopback_only(["careers.example.org"])


# ------------------------------------------------------------------ pilot: team context must survive rewording
def test_team_fact_reworded_as_solo_is_blocked(reg):
    f = reg.get("proj.order-service-demo.b1")
    object.__setattr__(f, "text", "Implemented RESTful order and inventory APIs in a four-person team with "
                                  "**Spring Boot** and PostgreSQL.")
    solo = _content_with(reg, "Built RESTful order and inventory APIs with Spring Boot and PostgreSQL.",
                         "proj.order-service-demo.b1")
    assert "TEAM_CONTEXT_DROPPED" in {i.code for i in solo.errors()}, solo.issues
    kept = _content_with(reg, "Implemented RESTful order and inventory APIs on a **four-person team** with "
                              "Spring Boot and PostgreSQL.", "proj.order-service-demo.b1")
    assert "TEAM_CONTEXT_DROPPED" not in {i.code for i in kept.issues}, kept.issues
    plain = _content_with(reg, "Added retries, timeouts and a **20-case** evaluation set to track accuracy.")
    assert plain.ok, plain.issues                                    # facts without team wording unaffected


def test_run_day_lock_of_a_killed_process_is_replaced(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import job_agent.resources as res
    from job_agent.orchestrate import _acquire
    lock = tmp_path / "run-day.lock"
    lock.write_text("pid=999999 started=x\n", encoding="utf-8")
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(res, "pid_alive", lambda pid: False)
    assert _acquire(lock, now) and "pid=" in lock.read_text(encoding="utf-8")       # dead owner: taken over
    monkeypatch.setattr(res, "pid_alive", lambda pid: True)
    assert not _acquire(lock, now)                                                  # live owner: refused
    lock.write_text("garbage", encoding="utf-8")
    assert not _acquire(lock, now)                                                  # unknown owner: refused


def test_user_can_correct_their_own_unknown_to_not_submitted(tmp_path):
    from job_agent.db import Repo
    from job_agent.package import record_manual
    from job_agent.tracker import Tracker
    from p2util import add_queue_rows
    repo = Repo(tmp_path / "u.sqlite3")
    jid = "u1abcdef"
    add_queue_rows(repo, [jid])
    assert Tracker(repo).status(jid) == "RESUME_READY"
    record_manual(repo, jid, "SUBMISSION_UNKNOWN")          # "I may have submitted it, not sure"
    record_manual(repo, jid, "NOT_SUBMITTED", overrides_own_unknown=True)   # later: "it was not submitted"
    row = repo.conn.execute("SELECT status, submitted_at FROM applications WHERE job_id=?", (jid,)).fetchone()
    assert row["status"] == "RESUME_READY" and row["submitted_at"] is None

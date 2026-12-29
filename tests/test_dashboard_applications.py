"""Job Applications dashboard: confirmed-only progress, clear statuses, review-next, resolving uncertain outcomes."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from job_agent.dashboard import app_status as A
from job_agent.dashboard.app import create_app
from job_agent.db import Repo

JOBS = [  # id, employer, country, pool, tier, status, day, submitted_at (UTC), confirmation_ref
    ("a000000000000001", "Alpha", "US", "US", "P0", "CONFIRMED", "2026-12-14", "2026-12-14T11:09:24Z",
     "confirmation-page:abc"),
    ("a000000000000002", "Beta", "US", "US", "P1", "CONFIRMED", "2026-12-14", "2026-12-15T04:09:46Z",
     "user-attested:email 123"),                         # 20:09 on Dec 14 in Los Angeles
    ("a000000000000003", "Gamma", "US", "US", "P0", "SUBMISSION_UNKNOWN", "2026-12-14", "2026-12-15T04:22:54Z", None),
    ("a000000000000004", "Delta", "UK", "INTL", "P2", "RESUME_READY", "2026-12-14", None, None),
    ("a000000000000005", "Epsilon", "US", "US", "P0", "RESUME_READY", "2026-12-15", None, None),
    ("a000000000000006", "Zeta", "DE", "INTL", "P1", "RESUME_READY", "2026-12-15", None, None),
    ("a000000000000007", "Eta", "US", "US", "P1", "SELECTED", "2026-12-15", None, None),
    ("a000000000000008", "Theta", "US", "US", "P0", "WITHDRAWN", "2026-12-08", None, None),
]


FRESH = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")   # dashboard uses wall time


@pytest.fixture
def env(synthetic_cfg):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    with repo.tx():
        for jid, emp, country, pool, tier, st, day, sub, ref in JOBS:
            repo.conn.execute("INSERT INTO jobs(id, employer, employer_norm, title, country, canonical_apply_url, "
                              "first_seen_at, posted_at, posted_at_is_first_seen, posted_source, posted_confidence) "
                              "VALUES (?,?,?,?,?,?,?,?,0,'greenhouse:first_published','high')",
                              (jid, emp, emp.lower(), "Software Engineer", country,
                               f"https://job-boards.greenhouse.io/{emp.lower()}/jobs/1", "2026-12-10T00:00:00Z",
                               FRESH))
            repo.conn.execute("INSERT INTO applications(job_id, day, pool, tier, status, submitted_at, confirmed_at, "
                              "confirmation_ref, error_code, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (jid, day, pool, tier, st, sub, sub if st == "CONFIRMED" else None, ref,
                               "NO_CONFIRMATION_RECOGNIZED" if st == "SUBMISSION_UNKNOWN" else None, "2026-12-15"))
            if st == "RESUME_READY":
                repo.conn.execute("INSERT INTO artifacts(job_id, version, cache_key, validation_status, pdf_hash, "
                                  "created_at) VALUES (?,?,?,?,?,?)", (jid, 1, jid, "PDF_VALIDATED", "h" + jid, "x"))
    launched = []
    app = create_app(synthetic_cfg, repo, "tok", lambda cfg, ids, n: launched.append((list(ids), n)))
    c = TestClient(app, base_url="http://127.0.0.1")
    c.get("/login?token=tok")
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/applications").text).group(1)
    return repo, c, csrf, launched


def test_progress_counts_confirmed_submissions_by_their_los_angeles_day(env, synthetic_cfg):
    repo, *_ = env
    rows = A.rows(synthetic_cfg, repo)
    s14, s15 = A.summary(synthetic_cfg, rows, "2026-12-14"), A.summary(synthetic_cfg, rows, "2026-12-15")
    assert s14["confirmed"] == 2 and s15["confirmed"] == 0                # never from preparation
    assert s15["ready"] == 3 and s15["preparing"] == 1 and s15["uncertain"] == 1 and s15["remaining"] == 30
    assert s15["split"]["US"]["target"] == 18 and s15["split"]["International"]["target"] == 12
    assert s15["split"]["International"]["ready"] == 2


def test_clear_labels_replace_internal_statuses():
    assert A.label("RESUME_READY")[0] == "Ready for your review"
    assert A.label("SUBMISSION_UNKNOWN")[0].startswith("Outcome uncertain")
    assert A.label("CONFIRMED")[0] == "Submitted (confirmed)"


def test_page_sections_links_and_filters(env):
    _, c, *_ = env
    t = c.get("/applications?day=2026-12-14").text
    assert "2 of 30</b> submitted on 2026-12-14" in t and "Needs your answer (1)" in t
    assert "https://job-boards.greenhouse.io/delta/jobs/1" in t and "https://job-boards.greenhouse.io/delta" in t
    assert "/resume-file/ha000000000000004" in t and "RESUME_READY" not in re.sub(r'value="[^"]*"', "", t)
    assert "Employer confirmation page seen in the review window" in t and "Confirmed by you" in t
    t = c.get("/applications?country=INTL").text
    queue = t.split("Review queue")[1].split("Submitted")[0]
    assert "Delta" in queue and "Zeta" in queue and "Epsilon" not in queue
    assert "Epsilon" not in c.get("/applications?company=delt").text.split("Review queue")[1].split("Submitted")[0]


def test_review_next_picks_by_priority_and_respects_memory(env, monkeypatch):
    from job_agent import resources
    _, c, csrf, launched = env
    monkeypatch.setattr(resources, "_PROBE", lambda: 8 * 1024.0)                            # normal: 5 tabs
    c.post("/applications/review-next", data={"csrf": csrf})
    assert launched == [(["a000000000000005", "a000000000000006", "a000000000000004"], 5)]   # P0, P1, P2
    monkeypatch.setattr(resources, "_PROBE", lambda: 3 * 1024.0)                            # low tier: 1 tab
    c.post("/applications/review-next", data={"csrf": csrf})
    assert launched[-1] == (["a000000000000005"], 1)
    monkeypatch.setattr(resources, "_PROBE", lambda: 1.5 * 1024.0)                          # critical: none
    r = c.post("/applications/review-next", data={"csrf": csrf}, follow_redirects=False)
    assert len(launched) == 2 and "Not" in r.headers["location"] and "started" in r.headers["location"]


def test_review_next_needs_csrf(env):
    _, c, _, launched = env
    assert c.post("/applications/review-next", data={"csrf": "x"}).status_code == 403 and not launched


def test_resolving_an_uncertain_outcome_moves_the_one_application(env):
    repo, c, csrf, _ = env
    n = repo.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
    r = c.post("/applications/a000000000000003/resolve", data={"csrf": csrf, "outcome": "confirmed", "ref": ""},
               follow_redirects=False)
    assert "recorded" in r.headers["location"] and "Not" in r.headers["location"]               # needs a ref
    c.post("/applications/a000000000000003/resolve", data={"csrf": csrf, "outcome": "confirmed",
                                                           "ref": "confirmation email 2026-12-15"})
    row = repo.conn.execute("SELECT status, confirmation_ref FROM applications WHERE job_id='a000000000000003'").fetchone()
    assert row["status"] == "CONFIRMED" and row["confirmation_ref"].startswith("user-attested:")
    assert repo.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == n          # no duplicate
    r = c.post("/applications/a000000000000004/resolve", data={"csrf": csrf, "outcome": "confirmed", "ref": "x"},
               follow_redirects=False)                                    # not uncertain: refused
    assert repo.conn.execute("SELECT status FROM applications WHERE job_id='a000000000000004'").fetchone()[0] == \
        "RESUME_READY"


def test_not_submitted_returns_it_to_the_review_queue(env):
    repo, c, csrf, _ = env
    c.post("/applications/a000000000000003/resolve", data={"csrf": csrf, "outcome": "not_submitted"})
    row = repo.conn.execute("SELECT status, submitted_at FROM applications WHERE job_id='a000000000000003'").fetchone()
    assert row["status"] == "RESUME_READY" and row["submitted_at"] is None


def test_single_review_button_opens_only_that_job(env):
    _, c, csrf, launched = env
    c.post("/applications/review-tabs", data={"csrf": csrf, "one": "a000000000000006",
                                              "job_id": ["a000000000000004"], "tabs": "5"})
    assert launched == [(["a000000000000006"], 5)]


def test_evidence_route_only_serves_package_screenshots(env, synthetic_cfg):
    _, c, *_ = env
    assert c.get("/evidence/..%2F..%2Fsecret/confirmation.png").status_code == 404
    shot = A.screenshot_path(synthetic_cfg, "a000000000000001")
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    r = c.get("/evidence/a000000000000001/confirmation.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"

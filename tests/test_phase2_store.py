"""Phase 2: normalization, ingestion, SQLite persistence and deduplication (synthetic data only)."""
from __future__ import annotations

import json

import pytest

from job_agent.db import Repo
from job_agent.ingest import IngestError, load_history_csv, load_jobs
from job_agent.jobstore import JobStore
from job_agent.models import JobInput
from job_agent.normalize import (canonical_url, country_code, employer_norm, jd_similarity, stable_job_id,
                                 title_norm)
from job_agent.pipeline import process_batch
from job_agent.resume import job_id_for
from p2util import NOW, make_job


@pytest.fixture
def repo(synthetic_cfg):
    return Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


# ------------------------------------------------------------------ normalization
def test_canonical_url_strips_only_tracking_params():
    a = canonical_url("HTTP://Boards.Example.com//acme/jobs/123/?utm_source=x&gh_src=y&gh_jid=123&ref=feed")
    assert a == "https://boards.example.com/acme/jobs/123?gh_jid=123"
    assert canonical_url("https://x.example.com/j?jobId=9&utm_medium=m") == "https://x.example.com/j?jobId=9"
    assert canonical_url("javascript:alert(1)") is None and canonical_url("") is None


def test_employer_title_country_normalization():
    assert employer_norm("Example Robotics, Inc.") == employer_norm("example robotics") == "example robotics"
    assert employer_norm("Beispiel GmbH") == "beispiel"
    assert title_norm("Sr. SWE (Backend)") == "senior software engineer"
    assert country_code("United States") == "US" and country_code("the netherlands") == "NL"


def test_stable_id_same_requisition_across_sources_and_tracking():
    a = stable_job_id("Example Inc", "REQ-1", "https://a.example.com/x?utm_source=1")
    b = stable_job_id("example", "req-1", "https://b.example.com/y")
    assert a == b
    assert stable_job_id("Example", None, "https://a.example.com/x?utm_source=1") == \
        stable_job_id("Example", None, "https://a.example.com/x")


def test_resume_job_id_matches_store_id(repo):
    job = make_job(1)
    assert job_id_for(job) == JobStore(repo).upsert(job).job_id


def test_jd_similarity():
    t = "build reliable backend services in python with aws and docker for customers"
    assert jd_similarity(t, t) == 1.0
    assert jd_similarity(t, "completely different words about cooking pasta at home tonight") < 0.1


# ------------------------------------------------------------------ dedupe
def test_same_requisition_from_two_sources_is_one_job(repo, synthetic_cfg):
    a = make_job(1, source="board_a")
    b = make_job(1, source="board_b", source_id="other-77", source_url="https://agg.example.com/view/abc?trk=1")
    res = process_batch([a, b], synthetic_cfg, repo, None, NOW)
    assert len(res.new) == 1 and len(res.duplicates) == 1
    row = repo.conn.execute("SELECT * FROM jobs").fetchone()
    assert {s["source"] for s in json.loads(row["sources_json"])} == {"board_a", "board_b"}
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_same_url_different_tracking_is_duplicate_without_requisition(repo, synthetic_cfg):
    a = make_job(1, requisition_id=None, source_url="https://boards.example.com/e/jobs/1?utm_source=a")
    b = make_job(1, requisition_id=None, source="other", source_url="https://boards.example.com/e/jobs/1?gclid=z")
    res = process_batch([a, b], synthetic_cfg, repo, None, NOW)
    assert len(res.new) == 1 and len(res.duplicates) == 1


def test_different_requisition_same_url_not_merged(repo):
    st = JobStore(repo)
    a = st.upsert(make_job(1, requisition_id="R-1", source_url="https://boards.example.com/e/careers"))
    b = st.upsert(make_job(1, requisition_id="R-2", source_url="https://boards.example.com/e/careers"))
    assert a.job_id != b.job_id and b.outcome == "NEW"


def test_same_title_different_location_not_merged_fuzzy_is_hint_only(repo):
    st = JobStore(repo)
    a = st.upsert(make_job(1, requisition_id=None, source_url="https://a.example.com/1"))
    b = st.upsert(make_job(1, requisition_id=None, source_url="https://a.example.com/2", location="Other City"))
    assert b.outcome == "NEW" and b.possible_duplicate_of is None
    # same employer/title/location and near-identical JD at a different URL: kept, flagged as a hint
    c = st.upsert(make_job(1, requisition_id=None, source_url="https://a.example.com/3"))
    assert c.outcome == "NEW" and c.possible_duplicate_of == a.job_id
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 3


def test_refetch_with_changed_jd_is_update(repo, synthetic_cfg):
    process_batch([make_job(1)], synthetic_cfg, repo, None, NOW)
    res = process_batch([make_job(1, jd_text="We sponsor work visas. 0-1 years of experience. Updated text.")],
                        synthetic_cfg, repo, None, NOW)
    assert len(res.updated) == 1 and not res.new


def test_history_import_marks_already_applied(repo, synthetic_cfg, tmp_path):
    csv = tmp_path / "history.csv"
    csv.write_text("employer,title,requisition_id,url,applied_on\n"
                   "Example syn 1 Inc,Software Engineer,R-syn-1,,2026-11-01\n"
                   "Example syn 2 Inc,Software Engineer,,https://boards.example.com/syn2/jobs/2,2026-11-02\n",
                   encoding="utf-8")
    assert JobStore(repo).import_history(load_history_csv(csv)) == 2
    assert JobStore(repo).import_history(load_history_csv(csv)) == 0        # idempotent
    res = process_batch([make_job(1), make_job(2, requisition_id=None), make_job(3)], synthetic_cfg, repo, None, NOW)
    assert len(res.already_applied) == 2 and len(res.new) == 1
    statuses = {r["status"] for r in repo.conn.execute("SELECT status FROM jobs WHERE id IN (?,?)",
                                                         res.already_applied)}
    assert statuses == {"DUPLICATE"}


def test_posted_at_missing_stays_null_and_is_flagged(repo, synthetic_cfg):
    process_batch([make_job(1, posted_at=None)], synthetic_cfg, repo, None, NOW)
    row = repo.conn.execute("SELECT posted_at, posted_at_is_first_seen, first_seen_at, last_seen_at FROM jobs").fetchone()
    assert row["posted_at_is_first_seen"] == 1 and row["posted_at"] is None
    assert row["first_seen_at"].startswith("2026-12-08T20") and row["last_seen_at"] == row["first_seen_at"]


# ------------------------------------------------------------------ ingestion
def test_load_jobs_json_reports_invalid_records(tmp_path):
    p = tmp_path / "jobs.json"
    p.write_text(json.dumps([make_job(1).model_dump(), {"employer": "x"}, "nope"]), encoding="utf-8")
    jobs, errors = load_jobs(p)
    assert len(jobs) == 1 and len(errors) == 2


def test_load_jobs_csv_strips_formula_residue(tmp_path):
    p = tmp_path / "jobs.csv"
    p.write_text("source,employer,title,country,jd_text,unknown_col\n"
                 "manual,=HYPERLINK(\"x\"),Software Engineer,US,0-2 years of experience.,ignored\n",
                 encoding="utf-8")
    jobs, errors = load_jobs(p)
    assert not errors and not jobs[0].employer.startswith("=")


def test_load_jobs_rejects_other_formats(tmp_path):
    p = tmp_path / "jobs.txt"
    p.write_text("x", encoding="utf-8")
    with pytest.raises(IngestError):
        load_jobs(p)


def test_fixture_feed_duplicate_resolved(repo, synthetic_cfg, jobs):
    res = process_batch([JobInput.model_validate(j) for j in jobs], synthetic_cfg, repo, None, NOW)
    assert [s for s, _ in res.duplicates] == ["feed-77"]
    assert repo.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == len(jobs) - 1


def test_resume_cache_hit_never_crosses_jobs(tmp_path):
    """Two jobs with identical JD text share a cache key; a hit must only reuse the same job's artifact."""
    repo = Repo(tmp_path / "x.db")
    repo.add_artifact(job_id="job-a", version=1, cache_key="K", pdf_path="a.pdf", validation_status="PDF_VALIDATED")
    assert repo.find_artifact("K", job_id="job-a")["pdf_path"] == "a.pdf"
    assert repo.find_artifact("K", job_id="job-b") is None

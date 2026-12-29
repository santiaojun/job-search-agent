"""Synthetic job factory for Phase 2 tests (no real employers, no personal data)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from job_agent.models import JobInput

NOW = datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)        # 12:00 in America/Los_Angeles
DAY = "2026-12-08"

JD = {
    "P0": "We sponsor work visas. English is our working language. 0-2 years of experience with Python and AWS.",
    # "P1" and "P3" kinds are stretch jobs (P3): 3+ required years is a hard reject, so a stretch comes from a
    # level III title over a 1-2 year JD (see KIND_TITLE)
    "P1": "We sponsor work visas. English is our working language. 1-2 years of experience with Python.",
    "P2": "English is our working language. 0-2 years of experience with Python and Docker.",
    "P3": "English is our working language. 1-2 years of experience with Python.",
    "P4": "English is our working language. You will build services with Python.",
    "REJ": "English is our working language. 7+ years of experience required.",
}
KIND_TITLE = {"P1": "Software Engineer III", "P3": "Software Engineer III"}


def make_job(i: int, country: str = "US", kind: str = "P0", hours: float = 1.0, prefix: str = "syn",
             source: str = "synthetic", **over) -> JobInput:
    posted = (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = dict(source=source, source_id=f"{prefix}-{i}", employer=f"Example {prefix} {i} Inc",
                title=KIND_TITLE.get(kind, "Software Engineer"), country=country, location=f"City {i}", requisition_id=f"R-{prefix}-{i}",
                source_url=f"https://boards.example.com/{prefix}{i}/jobs/{i}?utm_source=feed",
                jd_text=JD[kind] + f" Team {prefix}{i}.", posted_at=posted,
                # synthetic ATS feed rows: the date is the ATS's own stated publication time
                posted_source="greenhouse:first_published", posted_confidence="high")
    data.update(over)
    return JobInput.model_validate(data)


def batch(n: int, country: str = "US", kind: str = "P0", hours: float = 1.0, prefix: str | None = None,
          start: int = 0) -> list[JobInput]:
    prefix = prefix or f"{country.lower()}{kind.lower()}h{int(hours)}"
    return [make_job(start + i, country, kind, hours, prefix) for i in range(n)]


def confirm(tracker, job_id: str, ref: str = "CONF-1") -> None:
    for st in ("RESUME_READY", "FORM_READY", "APPROVED", "SUBMITTED"):
        tracker.move(job_id, st)
    tracker.move(job_id, "CONFIRMED", confirmation_ref=ref)


def add_queue_rows(repo, ids, hours: float = 2.0, status: str = "RESUME_READY") -> None:
    """Dashboard tests: prepared applications whose ATS-stated publication is `hours` before the REAL clock
    (the dashboard computes freshness with wall time)."""
    posted = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with repo.tx():
        for jid in ids:
            repo.conn.execute("INSERT INTO jobs(id, employer, employer_norm, title, country, canonical_apply_url, "
                              "first_seen_at, posted_at, posted_at_is_first_seen, posted_source, posted_confidence) "
                              "VALUES (?,?,?,?,?,?,?,?,0,'greenhouse:first_published','high')",
                              (jid, f"Q{jid[:4]}", f"q{jid[:4]}", "Software Engineer", "US",
                               f"https://job-boards.greenhouse.io/q{jid}/jobs/1", posted, posted))
            repo.conn.execute("INSERT INTO applications(job_id, day, pool, tier, status, updated_at) "
                              "VALUES (?,?,?,?,?,?)", (jid, "2026-12-15", "US", "P2", status, posted))

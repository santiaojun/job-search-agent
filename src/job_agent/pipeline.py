"""Batch processing: ingest -> normalize/dedupe -> classify -> fit score -> persist. Pure Python, no LLM."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from job_agent.classify import classify
from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.facts import FactRegistry
from job_agent.freshness import of_row
from job_agent.jobstore import JobStore
from job_agent.models import JobInput
from job_agent.rank import RULES_VERSION, fit_score, sort_key


@dataclass
class BatchResult:
    new: list[str] = field(default_factory=list)
    duplicates: list[tuple[str, str]] = field(default_factory=list)   # (source_id, existing job_id)
    updated: list[str] = field(default_factory=list)
    already_applied: list[str] = field(default_factory=list)
    rejected: dict[str, list[str]] = field(default_factory=dict)
    closed: list[str] = field(default_factory=list)
    fuzzy_hints: list[tuple[str, str]] = field(default_factory=list)


def process_batch(jobs: list[JobInput], cfg: AppConfig, repo: Repo, reg: FactRegistry | None,
                  now: datetime | None = None) -> BatchResult:
    store = JobStore(repo)
    res = BatchResult()
    now = now or datetime.now(timezone.utc)
    for job in jobs:
        up = store.upsert(job, first_seen=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        if up.possible_duplicate_of:
            res.fuzzy_hints.append((up.job_id, up.possible_duplicate_of))
        if up.outcome == "DUPLICATE":
            res.duplicates.append((job.source_id or "", up.job_id))
            continue
        if up.outcome == "ALREADY_APPLIED":
            res.already_applied.append(up.job_id)
            continue
        (res.updated if up.outcome == "UPDATED" else res.new).append(up.job_id)
        c = classify(job, cfg, cfg.candidate.work_authorized_countries, now=now)
        row = store.get(up.job_id)
        fr = of_row(row, now)
        fit = fit_score(job, c, reg, now, grad_year=_grad_year(cfg), fresh=fr)
        evidence = {"classification": c.as_dict(), "fit": fit.components,
                    "timestamps": timestamp_evidence(row)}
        if job.listing_flags:
            evidence["listing_flags"] = list(job.listing_flags)
        store.save_classification(up.job_id, c, fit.score, evidence, RULES_VERSION)
        if c.closed:
            res.closed.append(up.job_id)
        elif c.hard_blockers:
            res.rejected[up.job_id] = c.hard_blockers
    return res


def timestamp_evidence(row) -> dict:
    """Each timestamp kept apart with its meaning; first-seen and updated stamps are never publication times."""
    r = dict(row)
    first_seen_only = bool(r.get("posted_at_is_first_seen"))
    return {"published_at": None if first_seen_only else r.get("posted_at"),
            "published_confidence": None if first_seen_only else (r.get("posted_confidence") or "medium"),
            "published_source": "unknown" if first_seen_only else (r.get("posted_source") or "listing"),
            "aggregator_listed_at": r.get("aggregator_listed_at"),
            "source_updated_at": r.get("source_updated_at"),
            "first_seen_at": r.get("first_seen_at"),
            "repost_of": r.get("repost_of"), "repost_original_at": r.get("repost_original_at")}


def _grad_year(cfg: AppConfig) -> int | None:
    g = cfg.candidate.expected_graduation or ""
    return int(g[:4]) if g[:4].isdigit() else None


def ranked(repo: Repo, pool: str | None = None, exclude_selected: bool = True,
           now: datetime | None = None, priority_countries: tuple[str, ...] | list[str] = ()) -> list[dict]:
    """Eligible/review jobs in strict (tier, preferred country, -fit, freshness, id) order."""
    q = "SELECT j.* FROM jobs j WHERE j.status IN ('ELIGIBLE','REVIEW') AND j.tier IS NOT NULL"
    args: list = []
    if pool:
        q += " AND j.pool=?"
        args.append(pool)
    if exclude_selected:
        q += " AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.job_id=j.id)"
    rows = [dict(r) for r in repo.conn.execute(q, args)]
    now = now or datetime.now(timezone.utc)
    for r in rows:
        f = of_row(r, now)
        r["_age"], r["_fresh"] = f.age_hours, f
    rows.sort(key=lambda r: sort_key(r["tier"], r["fit_score"] or 0.0, r["_age"], r["id"], r.get("country"),
                                     priority_countries))
    return rows


def reclassify_with_jd(repo: Repo, cfg: AppConfig, reg: FactRegistry | None, job_id: str, jd_text: str,
                       now: datetime | None = None) -> str:
    """Replace a short JD (e.g. from an aggregator export) with the official posting text and re-classify."""
    store = JobStore(repo)
    row = store.get(job_id)
    if row is None:
        return "MISSING"
    from job_agent.normalize import jd_hash
    with repo.tx():
        repo.conn.execute("UPDATE jobs SET jd_text=?, jd_hash=? WHERE id=?", (jd_text, jd_hash(jd_text), job_id))
    job = store.to_input(store.get(job_id))
    c = classify(job, cfg, cfg.candidate.work_authorized_countries, now=now)
    fresh = store.get(job_id)
    now = now or datetime.now(timezone.utc)
    fit = fit_score(job, c, reg, now, grad_year=_grad_year(cfg), fresh=of_row(fresh, now))
    import json as _json
    ev = _json.loads(fresh["evidence_json"] or "{}")
    ev.update({"classification": c.as_dict(), "fit": fit.components, "jd_source": "official posting"})
    store.save_classification(job_id, c, fit.score, ev, RULES_VERSION)
    return c.status


def reclassify_stored(repo: Repo, cfg: AppConfig, reg: FactRegistry | None, now: datetime | None = None,
                      statuses: tuple[str, ...] = ("NORMALIZED", "ELIGIBLE", "REVIEW", "REJECTED")) -> dict[str, int]:
    """Re-run the current rules on stored jobs (no network, no model calls). Jobs already in an application
    keep their row but are re-scored too; selection never reopens them."""
    import json as _json
    store = JobStore(repo)
    now = now or datetime.now(timezone.utc)
    counts: dict[str, int] = {}
    q = "SELECT id FROM jobs WHERE status IN (%s)" % ",".join("?" * len(statuses))
    for (job_id,) in repo.conn.execute(q, statuses).fetchall():
        row = store.get(job_id)
        job = store.to_input(row)
        c = classify(job, cfg, cfg.candidate.work_authorized_countries, now=now)
        fit = fit_score(job, c, reg, now, grad_year=_grad_year(cfg), fresh=of_row(row, now))
        ev = _json.loads(row["evidence_json"] or "{}")
        ev.pop("posted_at_source", None)
        ev.update({"classification": c.as_dict(), "fit": fit.components, "timestamps": timestamp_evidence(row)})
        store.save_classification(job_id, c, fit.score, ev, RULES_VERSION)
        counts[c.status] = counts.get(c.status, 0) + 1
    return counts

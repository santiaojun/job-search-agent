"""Job persistence with deduplication (PLAN §6): requisition > canonical URL > fuzzy hint only.

All writes happen inside one IMMEDIATE transaction per job, and the unique indexes on
(employer_norm, requisition_id) and canonical_apply_url make concurrent duplicates impossible.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Literal

from job_agent.db import Repo, is_official_feed
from job_agent.models import JobInput
from job_agent.freshness import iso, parse_ts
from job_agent.normalize import (ats_key, canonical_url, country_code, employer_norm, is_aggregator_url, jd_hash,
                                 jd_similarity, location_norm, stable_job_id, title_match_key, title_norm)
from job_agent.util import utc_now

FUZZY_THRESHOLD = 0.85
CONF_RANK = {"high": 0, "medium": 1, "low": 2}
# Sources whose rows are aggregator leads: their dates are aggregator listing times, never publication times.
LEAD_SOURCE_PREFIXES = ("newgrad_list:", "atom:", "newgrad_jobs", "manual:", "sitemap:", "evj:", "boardlead:", "alert:")


def _listing_flags(row) -> list[str]:
    try:
        return list(json.loads(row["evidence_json"] or "{}").get("listing_flags") or [])
    except (ValueError, TypeError):
        return []


def is_lead(source: str | None, url: str | None = None) -> bool:
    return (source or "").startswith(LEAD_SOURCE_PREFIXES) or is_aggregator_url(url)


def _provenance(job: JobInput, lead: bool) -> tuple[str | None, str | None, str, str | None]:
    """(publication time, confidence, publication source, aggregator listing time). A lead's date is always an
    aggregator listing time, whatever field the adapter put it in."""
    pub, agg = iso(job.posted_at), iso(job.aggregator_listed_at)
    if lead and pub:
        agg, pub = min(filter(None, [agg, pub])), None
    if not pub:
        return None, None, "first_seen", agg
    return pub, job.posted_confidence or "medium", job.posted_source or "listing", agg


@dataclass
class UpsertResult:
    job_id: str
    outcome: Literal["NEW", "DUPLICATE", "UPDATED", "ALREADY_APPLIED"]
    duplicate_of: str | None = None
    match_rule: str = ""
    possible_duplicate_of: str | None = None


class JobStore:
    def __init__(self, repo: Repo):
        self.repo = repo
        self.conn = repo.conn

    # ------------------------------------------------------------ lookups
    def get(self, job_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def to_input(self, row: sqlite3.Row) -> JobInput:
        return JobInput(source=row["source"], source_id=row["source_id"], employer=row["employer"],
                        title=row["title"], country=row["country"], location=row["location"] or "",
                        requisition_id=row["requisition_id"], source_url=row["source_url"], jd_text=row["jd_text"],
                        apply_url=row["canonical_apply_url"], posted_at=row["posted_at"],
                        remote_type=row["remote_type"], posted_source=row["posted_source"],
                        listing_flags=_listing_flags(row))

    def _find_existing(self, emp: str, req: str | None, curl: str | None,
                       akey: str | None = None) -> tuple[sqlite3.Row | None, str]:
        if req:
            row = self.conn.execute("SELECT * FROM jobs WHERE employer_norm=? AND requisition_id=?",
                                    (emp, req)).fetchone()
            if row:
                return row, "employer+requisition_id"
        if akey:                          # same ATS posting reached through another source or host
            row = self.conn.execute("SELECT * FROM jobs WHERE ats_key=? ORDER BY first_seen_at LIMIT 1",
                                    (akey,)).fetchone()
            if row:
                return row, "ats_key"
        if curl:
            # every job that shares this URL (a shared careers page can host several requisitions): merge only
            # into the single compatible one; anything ambiguous stays a separate, unmerged job
            rows = self.conn.execute("SELECT * FROM jobs WHERE canonical_apply_url=? ORDER BY first_seen_at, id",
                                     (curl,)).fetchall()
            if req:
                # same URL AND same requisition is the same posting (the schema allows one row per pair), even
                # when it arrives under an employer alias
                same = [r for r in rows if r["requisition_id"] == req]
                if len(same) == 1:
                    return same[0], "canonical_url+requisition_id"
                rows = [r for r in rows if not r["requisition_id"]]
            else:
                rows = [r for r in rows if r["employer_norm"] == emp] or rows
            if len(rows) == 1:
                return rows[0], "canonical_url"
        return None, ""

    def _fuzzy_hint(self, emp: str, tnorm: str, lnorm: str, jd: str, exclude: str) -> str | None:
        for row in self.conn.execute("SELECT id, jd_text FROM jobs WHERE employer_norm=? AND title_norm=? AND "
                                     "location_norm=? AND id<>?", (emp, tnorm, lnorm, exclude)):
            if jd_similarity(jd, row["jd_text"] or "") >= FUZZY_THRESHOLD:
                return row["id"]
        return None

    def already_applied(self, emp: str, tnorm: str, req: str | None, curl: str | None) -> bool:
        q = ("SELECT 1 FROM applied_history WHERE employer_norm=? AND ((requisition_id IS NOT NULL AND "
             "requisition_id=?) OR (canonical_url IS NOT NULL AND canonical_url=?) OR "
             "(requisition_id IS NULL AND canonical_url IS NULL AND title_norm=?)) LIMIT 1")
        return self.conn.execute(q, (emp, req or "", curl or "", tnorm)).fetchone() is not None

    # ------------------------------------------------------------ writes
    def upsert(self, job: JobInput, first_seen: str | None = None) -> UpsertResult:
        emp, tnorm, lnorm = employer_norm(job.employer), title_norm(job.title), location_norm(job.location)
        req = (job.requisition_id or "").strip() or None
        curl = canonical_url(job.apply_url or job.source_url)
        akey = ats_key(job.apply_url) or ats_key(job.source_url)
        jid = stable_job_id(job.employer, req, job.apply_url or job.source_url, job.title, job.location)
        now = first_seen or utc_now()
        lead = is_lead(job.source, job.apply_url or job.source_url)
        pub, conf, psrc, agg = _provenance(job, lead)
        cc = country_code(job.country)
        src = {"source": job.source, "source_id": job.source_id, "source_url": job.source_url, "seen_at": now}
        with self.repo.tx():
            existing, rule = self._find_existing(emp, req, curl, akey)
            if existing is None and self.get(jid) is not None:
                existing, rule = self.get(jid), "stable_id"
            if existing is None:
                existing, rule = self._text_match(emp, job.title, cc, lead, akey, jid)
            if existing is not None:
                return self._merge(existing, rule, job, src, now, lead, req, curl, akey, pub, conf, psrc, agg)
            hint = self._fuzzy_hint(emp, tnorm, lnorm, job.jd_text, jid)
            applied = self.already_applied(emp, tnorm, req, curl)
            repost_of, repost_at = (None, None) if lead else self._repost(emp, tnorm, lnorm, akey, job.jd_text, now)
            self.conn.execute(
                "INSERT INTO jobs(id, source, source_id, source_url, canonical_apply_url, employer, employer_norm, "
                "title, title_norm, country, location, location_norm, remote_type, requisition_id, posted_at, "
                "posted_at_is_first_seen, first_seen_at, last_seen_official_at, jd_text, jd_hash, status, "
                "possible_duplicate_of, sources_json, posted_confidence, posted_source, aggregator_listed_at, "
                "source_updated_at, ats_key, repost_of, repost_original_at, last_seen_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (jid, job.source, job.source_id, job.source_url, curl, job.employer, emp, job.title, tnorm,
                 cc, job.location, lnorm, job.remote_type, req, pub,    # never the discovery time
                 0 if pub else 1, now, now if is_official_feed(job.source) else None, job.jd_text,
                 jd_hash(job.jd_text),
                 "DUPLICATE" if applied else "NORMALIZED", hint, json.dumps([src]), conf, psrc, agg,
                 iso(job.source_updated_at), akey, repost_of, repost_at, now))
        if applied:
            return UpsertResult(jid, "ALREADY_APPLIED", possible_duplicate_of=hint)
        return UpsertResult(jid, "NEW", possible_duplicate_of=hint)

    def _merge(self, existing, rule, job, src, now, lead, req, curl, akey, pub, conf, psrc, agg) -> UpsertResult:
        sources = json.loads(existing["sources_json"] or "[]")
        if not any(s.get("source") == job.source and s.get("source_id") == job.source_id for s in sources):
            sources.append(src)
        eid = existing["id"]
        self.conn.execute("UPDATE jobs SET last_seen_at=? WHERE id=?", (now, eid))      # latest sighting, any source
        # timestamps: a stated publication time with better confidence wins; aggregator dates keep the earliest
        old_rank = CONF_RANK.get(existing["posted_confidence"] if not existing["posted_at_is_first_seen"] else None, 9)
        if pub and CONF_RANK.get(conf, 9) < old_rank:
            self.conn.execute("UPDATE jobs SET posted_at=?, posted_at_is_first_seen=0, posted_confidence=?, "
                              "posted_source=? WHERE id=?", (pub, conf, psrc, eid))
        if agg and (not existing["aggregator_listed_at"] or agg < existing["aggregator_listed_at"]):
            self.conn.execute("UPDATE jobs SET aggregator_listed_at=? WHERE id=?", (agg, eid))
        if akey and not existing["ats_key"]:
            self.conn.execute("UPDATE jobs SET ats_key=? WHERE id=?", (akey, eid))
        # prefer the direct employer/ATS listing over an aggregator row (only before any application exists)
        if not lead and is_lead(existing["source"], existing["canonical_apply_url"] or existing["source_url"]) \
                and not self._has_application(eid):
            self._upgrade_to_direct(existing, job, sources, req, curl, now)
            return UpsertResult(eid, "UPDATED", match_rule=rule + "+direct_listing_preferred")
        new_hash = jd_hash(job.jd_text)
        official = '"jd_source": "official posting"' in (existing["evidence_json"] or "")
        changed = new_hash != existing["jd_hash"] and existing["source"] == job.source and \
            existing["source_id"] == job.source_id and not official   # never clobber the official JD
        if changed:                           # same listing re-fetched with a new JD: keep newest text
            self.conn.execute("UPDATE jobs SET jd_text=?, jd_hash=?, sources_json=?, status='NORMALIZED', "
                              "source_updated_at=COALESCE(?, source_updated_at), "
                              "last_seen_official_at=CASE WHEN ? THEN ? ELSE last_seen_official_at END "
                              "WHERE id=?", (job.jd_text, new_hash, json.dumps(sources), iso(job.source_updated_at),
                                             is_official_feed(job.source), now, eid))
            return UpsertResult(eid, "UPDATED", match_rule=rule)
        self.conn.execute("UPDATE jobs SET sources_json=?, last_seen_official_at=CASE WHEN ? THEN ? "
                          "ELSE last_seen_official_at END, requisition_id=COALESCE(requisition_id, ?), "
                          "source_updated_at=COALESCE(?, source_updated_at) WHERE id=?",
                          (json.dumps(sources), is_official_feed(job.source), now, req, iso(job.source_updated_at),
                           eid))
        if existing["status"] == "NORMALIZED" or existing["tier"] is None and \
                existing["status"] in ("ELIGIBLE", "REVIEW"):
            # an earlier run stopped between ingest and classification: classify it now
            return UpsertResult(eid, "UPDATED", match_rule=rule + "+unclassified_replay")
        return UpsertResult(eid, "DUPLICATE", duplicate_of=eid, match_rule=rule)

    def _upgrade_to_direct(self, existing, job, sources, req, curl, now) -> None:
        eid = existing["id"]
        longer = len(job.jd_text or "") > len(existing["jd_text"] or "")
        jd = job.jd_text if longer else existing["jd_text"]
        self.conn.execute(
            "UPDATE jobs SET source=?, source_id=?, source_url=?, requisition_id=COALESCE(?, requisition_id), "
            "location=CASE WHEN ?<>'' THEN ? ELSE location END, location_norm=CASE WHEN ?<>'' THEN ? ELSE "
            "location_norm END, remote_type=COALESCE(?, remote_type), jd_text=?, jd_hash=?, sources_json=?, "
            "status=CASE WHEN status IN ('CLOSED','DUPLICATE') THEN status ELSE 'NORMALIZED' END, "
            "last_seen_official_at=CASE WHEN ? THEN ? ELSE last_seen_official_at END, "
            "source_updated_at=COALESCE(?, source_updated_at) WHERE id=?",
            (job.source, job.source_id, job.source_url, req, job.location, job.location,
             job.location, location_norm(job.location), job.remote_type, jd, jd_hash(jd), json.dumps(sources),
             is_official_feed(job.source), now, iso(job.source_updated_at), eid))
        if curl and curl != existing["canonical_apply_url"]:
            try:
                with self._savepoint():
                    self.conn.execute("UPDATE jobs SET canonical_apply_url=? WHERE id=?", (curl, eid))
            except sqlite3.IntegrityError:
                pass                          # another row already holds that URL: keep the aggregator URL

    def _savepoint(self):
        from contextlib import contextmanager

        @contextmanager
        def sp():
            self.conn.execute("SAVEPOINT direct_url")
            try:
                yield
                self.conn.execute("RELEASE direct_url")
            except BaseException:
                self.conn.execute("ROLLBACK TO direct_url")
                self.conn.execute("RELEASE direct_url")
                raise
        return sp()

    def _has_application(self, job_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM applications WHERE job_id=?", (job_id,)).fetchone() is not None

    def _text_match(self, emp: str, title: str, cc: str, lead: bool, akey: str | None,
                    exclude: str) -> tuple[sqlite3.Row | None, str]:
        """Normalized company + title + country, used only when one side is an aggregator lead (two official
        postings with the same title are distinct requisitions and are never merged by text). Exactly one
        candidate is required; an ATS-key conflict is never merged."""
        key = title_match_key(title)
        rows = [r for r in self.conn.execute("SELECT * FROM jobs WHERE employer_norm=? AND country=? AND id<>? "
                                             "AND status NOT IN ('DUPLICATE')", (emp, cc, exclude))
                if title_match_key(r["title"]) == key]
        if len(rows) != 1:
            return None, ""
        row = rows[0]
        row_lead = is_lead(row["source"], row["canonical_apply_url"] or row["source_url"])
        if not (lead or row_lead):
            return None, ""
        if akey and row["ats_key"] and akey != row["ats_key"]:
            return None, ""
        return row, "employer+title+country(lead)"

    def _repost(self, emp: str, tnorm: str, lnorm: str, akey: str | None, jd: str,
                now: str) -> tuple[str | None, str | None]:
        """A new official posting that repeats an earlier one (same employer, title, location and near-identical
        JD, first seen more than a day ago) is a repost: it keeps the original's age for freshness. Repost needs
        POSITIVE evidence (R2-13): both descriptions long enough to compare and near-identical. A short or missing
        description never turns a genuinely new posting into an old one."""
        nowdt = parse_ts(now)
        best = None
        for r in self.conn.execute("SELECT id, ats_key, jd_text, first_seen_at, posted_at, posted_at_is_first_seen "
                                   "FROM jobs WHERE employer_norm=? AND title_norm=? AND location_norm=?",
                                   (emp, tnorm, lnorm)):
            if akey and r["ats_key"] == akey:
                continue
            seen = parse_ts(r["first_seen_at"])
            if not seen or not nowdt or (nowdt - seen).total_seconds() < 24 * 3600:
                continue
            a, b = jd or "", r["jd_text"] or ""
            if len(a) < 600 or len(b) < 600 or jd_similarity(a, b) < FUZZY_THRESHOLD:
                continue
            orig = r["posted_at"] if not r["posted_at_is_first_seen"] else r["first_seen_at"]
            orig = min(orig, r["first_seen_at"])
            if best is None or orig < best[1]:
                best = (r["id"], orig)
        return best if best else (None, None)

    def save_classification(self, job_id: str, c, fit: float | None, evidence: dict, rules_version: str) -> None:
        status = c.status if c.status != "ELIGIBLE" or c.tier else "REVIEW"
        with self.repo.tx():
            self.conn.execute(
                "UPDATE jobs SET language_status=?, visa_status=?, evidence_json=?, status=?, pool=?, tier=?, "
                "fit_score=?, needs_review=? WHERE id=? AND status NOT IN ('DUPLICATE')",
                (c.language.status, c.visa.status, json.dumps(evidence, ensure_ascii=False), status, c.pool, c.tier,
                 fit, 1 if c.review_reasons and not c.hard_blockers else 0, job_id))
            self.conn.execute(
                "INSERT OR REPLACE INTO matches(job_id, rules_version, score, tier, reasons, hard_blockers, evidence, "
                "created_at) VALUES (?,?,?,?,?,?,?,?)",
                (job_id, rules_version, fit, c.tier, json.dumps(c.review_reasons), json.dumps(c.hard_blockers),
                 json.dumps(evidence, ensure_ascii=False), utc_now()))

    def already_applied_row(self, job_id: str) -> bool:
        """Re-check applied history for an existing job (history may be imported after the job was ingested)."""
        r = self.get(job_id)
        return r is not None and self.already_applied(r["employer_norm"], r["title_norm"], r["requisition_id"],
                                                      r["canonical_apply_url"])

    def mark_duplicate(self, job_id: str, reason: str) -> None:
        with self.repo.tx():
            self.conn.execute("UPDATE jobs SET status='DUPLICATE' WHERE id=?", (job_id,))
        self.repo.event("dedupe", "DUPLICATE", job_id=job_id, message=reason)

    def mark_closed(self, job_id: str, reason: str) -> None:
        with self.repo.tx():
            self.conn.execute("UPDATE jobs SET status='CLOSED', last_verified_at=? WHERE id=?", (utc_now(), job_id))
        self.repo.event("verify", "CLOSED", job_id=job_id, message=reason)

    def import_history(self, rows: list[dict]) -> int:
        n = 0
        with self.repo.tx():
            for r in rows:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO applied_history(employer_norm, title_norm, requisition_id, canonical_url, "
                    "applied_on, source) VALUES (?,?,?,?,?,?)",
                    (employer_norm(r.get("employer", "")), title_norm(r.get("title", "")),
                     (r.get("requisition_id") or None), canonical_url(r.get("url")), r.get("applied_on"),
                     r.get("source", "history_csv")))
                n += cur.rowcount
        return n

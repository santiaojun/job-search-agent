"""SQLite persistence (PLAN §6). Migrations are tracked with PRAGMA user_version."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from job_agent.redact import redact
from job_agent.util import utc_now

MIGRATIONS = [
    """
    CREATE TABLE jobs (
      id TEXT PRIMARY KEY, source TEXT, source_id TEXT, source_url TEXT, canonical_apply_url TEXT,
      employer TEXT NOT NULL, employer_norm TEXT NOT NULL, title TEXT NOT NULL, country TEXT, location TEXT,
      remote_type TEXT, requisition_id TEXT, posted_at TEXT, first_seen_at TEXT NOT NULL, last_verified_at TEXT,
      jd_text TEXT, jd_hash TEXT, language_status TEXT, visa_status TEXT, evidence_json TEXT,
      status TEXT NOT NULL DEFAULT 'DISCOVERED'
    );
    CREATE UNIQUE INDEX ux_jobs_req ON jobs(employer_norm, requisition_id) WHERE requisition_id IS NOT NULL;
    CREATE UNIQUE INDEX ux_jobs_url ON jobs(canonical_apply_url) WHERE canonical_apply_url IS NOT NULL;
    CREATE TABLE artifacts (
      id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, version INTEGER NOT NULL, cache_key TEXT NOT NULL,
      template_hash TEXT, facts_hash TEXT, skill_hash TEXT, jd_hash TEXT, engine TEXT, engine_version TEXT,
      backend TEXT, tex_path TEXT, pdf_path TEXT, tex_hash TEXT, pdf_hash TEXT, page_count INTEGER,
      validation_status TEXT NOT NULL, created_at TEXT NOT NULL,
      UNIQUE(job_id, version)
    );
    CREATE INDEX ix_artifacts_key ON artifacts(cache_key);
    CREATE TABLE events (
      id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, run_id TEXT, job_id TEXT, stage TEXT NOT NULL,
      outcome TEXT NOT NULL, attempt INTEGER, redacted_message TEXT, elapsed_ms INTEGER, credits REAL
    );
    """,
    # ---- v2: Phase 2 job pipeline
    """
    ALTER TABLE jobs ADD COLUMN title_norm TEXT;
    ALTER TABLE jobs ADD COLUMN location_norm TEXT;
    ALTER TABLE jobs ADD COLUMN posted_at_is_first_seen INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE jobs ADD COLUMN pool TEXT;
    ALTER TABLE jobs ADD COLUMN tier TEXT;
    ALTER TABLE jobs ADD COLUMN fit_score REAL;
    ALTER TABLE jobs ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE jobs ADD COLUMN possible_duplicate_of TEXT;
    ALTER TABLE jobs ADD COLUMN sources_json TEXT;
    CREATE INDEX ix_jobs_status_tier ON jobs(status, pool, tier);
    CREATE TABLE matches (
      job_id TEXT NOT NULL, rules_version TEXT NOT NULL, score REAL, tier TEXT, reasons TEXT, hard_blockers TEXT,
      evidence TEXT, selected_project_ids TEXT, created_at TEXT NOT NULL, PRIMARY KEY (job_id, rules_version)
    );
    CREATE TABLE applications (
      job_id TEXT NOT NULL UNIQUE, day TEXT NOT NULL, pool TEXT NOT NULL, tier TEXT, status TEXT NOT NULL,
      approved_hash TEXT, approved_at TEXT, submitted_at TEXT, confirmation_ref TEXT, error_code TEXT,
      updated_at TEXT NOT NULL
    );
    CREATE INDEX ix_app_day ON applications(day, status);
    CREATE TABLE applied_history (
      employer_norm TEXT NOT NULL, title_norm TEXT NOT NULL, requisition_id TEXT, canonical_url TEXT,
      applied_on TEXT, source TEXT, UNIQUE(employer_norm, title_norm, requisition_id, canonical_url)
    );
    CREATE TABLE search_state (
      day TEXT NOT NULL, source_id TEXT NOT NULL, window_hours INTEGER NOT NULL, cursor TEXT,
      exhausted INTEGER NOT NULL DEFAULT 0, pages INTEGER NOT NULL DEFAULT 0, new_jobs INTEGER NOT NULL DEFAULT 0,
      empty_rounds INTEGER NOT NULL DEFAULT 0, reason TEXT, updated_at TEXT NOT NULL,
      PRIMARY KEY (day, source_id, window_hours)
    );
    """,
    # v3: distinct requisitions may share one generic careers URL; NULL-safe history uniqueness.
    """
    DROP INDEX IF EXISTS ux_jobs_url;
    CREATE UNIQUE INDEX ux_jobs_url ON jobs(canonical_apply_url, COALESCE(requisition_id, ''))
      WHERE canonical_apply_url IS NOT NULL;
    DELETE FROM applied_history WHERE rowid NOT IN (SELECT MIN(rowid) FROM applied_history GROUP BY employer_norm,
      title_norm, COALESCE(requisition_id, ''), COALESCE(canonical_url, ''));
    CREATE UNIQUE INDEX ux_history ON applied_history(employer_norm, title_norm, COALESCE(requisition_id, ''),
      COALESCE(canonical_url, ''));
    """,
    # v4 (review CR-08/CR-11): a feed sighting is not a verification; confirmations count on their own day.
    """
    ALTER TABLE jobs ADD COLUMN last_seen_official_at TEXT;
    UPDATE jobs SET last_seen_official_at = first_seen_at
      WHERE source LIKE 'greenhouse:%' OR source LIKE 'lever:%' OR source LIKE 'ashby:%';
    ALTER TABLE applications ADD COLUMN confirmed_at TEXT;
    UPDATE applications SET confirmed_at = updated_at WHERE status = 'CONFIRMED';
    """,
    # v5: timestamp provenance (publication vs aggregator listing vs update vs first seen), ATS job keys for
    # cross-source dedupe, repost tracking. Aggregator dates that earlier versions stored as posted_at move out.
    """
    ALTER TABLE jobs ADD COLUMN posted_confidence TEXT;
    ALTER TABLE jobs ADD COLUMN posted_source TEXT;
    ALTER TABLE jobs ADD COLUMN aggregator_listed_at TEXT;
    ALTER TABLE jobs ADD COLUMN source_updated_at TEXT;
    ALTER TABLE jobs ADD COLUMN ats_key TEXT;
    ALTER TABLE jobs ADD COLUMN repost_of TEXT;
    ALTER TABLE jobs ADD COLUMN repost_original_at TEXT;
    CREATE INDEX ix_jobs_ats_key ON jobs(ats_key) WHERE ats_key IS NOT NULL;
    CREATE INDEX ix_jobs_emp_title ON jobs(employer_norm, title_norm);
    UPDATE jobs SET aggregator_listed_at = posted_at, posted_at = first_seen_at, posted_at_is_first_seen = 1
      WHERE posted_at_is_first_seen = 0 AND (source LIKE 'newgrad_list:%' OR source LIKE 'atom:%'
        OR source LIKE 'newgrad_jobs%' OR source LIKE 'manual:%' OR source LIKE 'sitemap:%');
    UPDATE jobs SET posted_confidence = 'high', posted_source = 'greenhouse:first_published'
      WHERE posted_at_is_first_seen = 0 AND source LIKE 'greenhouse:%';
    UPDATE jobs SET posted_confidence = 'high', posted_source = 'ashby:publishedAt'
      WHERE posted_at_is_first_seen = 0 AND source LIKE 'ashby:%';
    UPDATE jobs SET posted_confidence = 'medium', posted_source = 'lever:createdAt'
      WHERE posted_at_is_first_seen = 0 AND source LIKE 'lever:%';
    UPDATE jobs SET posted_confidence = 'medium', posted_source = 'listing'
      WHERE posted_at_is_first_seen = 0 AND posted_confidence IS NULL;
    UPDATE jobs SET posted_confidence = NULL, posted_source = 'first_seen' WHERE posted_at_is_first_seen = 1;
    """,
    # v6: incremental discovery state (per source) and the queue of high-priority jobs found by scans.
    """
    CREATE TABLE scan_state (
      source_id TEXT PRIMARY KEY, last_fetch_at TEXT, last_status TEXT, last_new INTEGER NOT NULL DEFAULT 0,
      fetches INTEGER NOT NULL DEFAULT 0, last_error TEXT
    );
    CREATE TABLE scan_queue (
      job_id TEXT PRIMARY KEY, queued_at TEXT NOT NULL, bucket TEXT, tier TEXT, pool TEXT, reason TEXT,
      handled_at TEXT, outcome TEXT
    );
    """,
    # v7: Phase 7 mail events (read-only monitoring), mail check state and the notification outbox.
    """
    CREATE TABLE mail_events (
      account TEXT NOT NULL, message_id TEXT NOT NULL, kind TEXT NOT NULL, received_at TEXT, company TEXT,
      role TEXT, platform TEXT, requisition_ids TEXT, deadline_raw TEXT, deadline_utc TEXT, deadline_tz TEXT,
      deadline_note TEXT, assessment_key TEXT, job_id TEXT, match_rule TEXT, status TEXT NOT NULL,
      source_ref TEXT, links TEXT, notified_at TEXT, created_at TEXT NOT NULL,
      UNIQUE(account, message_id)
    );
    CREATE INDEX ix_mail_assessment ON mail_events(assessment_key);
    CREATE TABLE mail_state (
      account TEXT PRIMARY KEY, last_check_at TEXT, last_status TEXT, last_error TEXT, newest_seen TEXT
    );
    CREATE TABLE outbox (
      id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, dedupe_key TEXT NOT NULL UNIQUE, recipient TEXT,
      subject TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, status TEXT NOT NULL, sent_at TEXT,
      draft_path TEXT, error TEXT
    );
    """,
    # v-next: startup outreach (single source of truth; Markdown reports are exports of these tables)
    """
    CREATE TABLE companies (
      id TEXT PRIMARY KEY, name TEXT NOT NULL, domain TEXT NOT NULL UNIQUE, website TEXT NOT NULL,
      careers_url TEXT, linkedin_url TEXT, country TEXT, location TEXT, size TEXT, funding_stage TEXT,
      product TEXT, tech_alignment TEXT, sponsorship TEXT NOT NULL DEFAULT 'Unknown', alt_domains TEXT,
      discovery_source TEXT, discovery_url TEXT, status TEXT NOT NULL DEFAULT 'RESEARCH', notes TEXT,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE TABLE company_signals (
      id INTEGER PRIMARY KEY AUTOINCREMENT, company_id TEXT NOT NULL REFERENCES companies(id),
      kind TEXT NOT NULL, summary TEXT NOT NULL, url TEXT NOT NULL, signal_date TEXT, verified_hiring INTEGER NOT NULL
      DEFAULT 0, created_at TEXT NOT NULL, UNIQUE(company_id, url, kind)
    );
    CREATE TABLE contacts (
      id TEXT PRIMARY KEY, company_id TEXT NOT NULL REFERENCES companies(id), name TEXT NOT NULL, role TEXT,
      email TEXT, email_source_url TEXT, profile_url TEXT, provenance TEXT NOT NULL, verified_at TEXT,
      needs_verification INTEGER NOT NULL DEFAULT 1, superseded_by TEXT, created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL, UNIQUE(company_id, email)
    );
    CREATE TABLE outreach (
      id TEXT PRIMARY KEY, day TEXT NOT NULL, company_id TEXT NOT NULL REFERENCES companies(id),
      contact_id TEXT REFERENCES contacts(id), category TEXT NOT NULL, hiring_status TEXT NOT NULL,
      job_title TEXT, job_url TEXT, job_posted_at TEXT, job_requirements TEXT, experience_level TEXT,
      start_compat TEXT, role_family TEXT, match_score REAL, match_reasons TEXT, uncertainties TEXT,
      contact_reason TEXT, subject TEXT, body TEXT, resume_path TEXT, resume_version TEXT, resume_sha256 TEXT,
      draft_id TEXT, draft_message_id TEXT, draft_thread_id TEXT, draft_link TEXT, draft_body_hash TEXT,
      review_status TEXT NOT NULL DEFAULT 'RESEARCH', sent_status TEXT NOT NULL DEFAULT 'NOT_SENT', sent_at TEXT,
      sent_to TEXT, sent_subject TEXT, sent_body TEXT, sent_attachments TEXT, reply_status TEXT NOT NULL DEFAULT
      'NONE', replied_at TEXT, followup_status TEXT NOT NULL DEFAULT 'NONE', followup_of TEXT,
      version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX ux_outreach_company_first ON outreach(company_id) WHERE followup_of IS NULL;
    CREATE INDEX ix_outreach_day ON outreach(day);
    CREATE TABLE audit_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
      entity TEXT, entity_id TEXT, detail TEXT
    );
    """,
    # outreach attachments (external name, Gmail read-back check) + contact source attribution
    """
    ALTER TABLE outreach ADD COLUMN attachment_name TEXT;
    ALTER TABLE outreach ADD COLUMN draft_verified_at TEXT;
    ALTER TABLE outreach ADD COLUMN draft_check TEXT;
    ALTER TABLE contacts ADD COLUMN identity_status TEXT;
    ALTER TABLE contacts ADD COLUMN role_status TEXT;
    ALTER TABLE contacts ADD COLUMN role_source_url TEXT;
    ALTER TABLE contacts ADD COLUMN source_excerpt TEXT;
    """,
    # labelled freshness fallback (2026-12-17): the window an application was selected under (NULL = 24 h)
    """
    ALTER TABLE applications ADD COLUMN fresh_window INTEGER;
    """,
    # timestamps kept apart (2026-12-17): first_seen_at (discovery), last_seen_at (latest sighting in any source),
    # last_verified_at (latest official-page check), posted_at (ONLY a stated publication time, else NULL).
    # Earlier versions copied the discovery time into posted_at (flagged posted_at_is_first_seen): cleared.
    """
    ALTER TABLE jobs ADD COLUMN last_seen_at TEXT;
    UPDATE jobs SET last_seen_at = COALESCE(last_seen_official_at, first_seen_at);
    UPDATE jobs SET posted_at = NULL WHERE posted_at_is_first_seen = 1;
    """,
    # multi-source startup discovery (2026-12-17): one row per company lead and source, with its research result;
    # the outreach page's per-source statistics come from here
    """
    CREATE TABLE IF NOT EXISTS startup_leads (
      key TEXT PRIMARY KEY, source TEXT NOT NULL, source_url TEXT, company TEXT NOT NULL, website TEXT, domain TEXT,
      careers_url TEXT, job_title TEXT, job_url TEXT, apply_url TEXT, opening_verified INTEGER NOT NULL DEFAULT 0,
      hiring_evidence TEXT, location TEXT, industry TEXT, posted_at TEXT, posted_label TEXT, contact_email TEXT,
      contact_source_url TEXT, contact_name TEXT, contact_role TEXT, profile_url TEXT,
      status TEXT NOT NULL DEFAULT 'NEW', reject_reason TEXT, score REAL, category TEXT, reasons TEXT,
      duplicate_of TEXT, outreach_id TEXT, data TEXT, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
      researched_at TEXT
    );
    CREATE INDEX IF NOT EXISTS ix_startup_leads_source ON startup_leads(source);
    CREATE INDEX IF NOT EXISTS ix_startup_leads_status ON startup_leads(status);
    """,
    # archived outreach (2026-12-23): finished records are closed or hidden, never deleted, so their company keeps
    # blocking rediscovery (one outreach record per company)
    """
    ALTER TABLE outreach ADD COLUMN archived_at TEXT;
    ALTER TABLE outreach ADD COLUMN archive_reason TEXT;
    """,
]

# "board": a regional board's own feed listing its own postings (sources/regional_boards.py); open while listed
OFFICIAL_FEED_KINDS = ("greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "board")


def is_official_feed(source: str | None) -> bool:
    """Sources whose listing is itself the employer's official ATS feed (PLAN §4)."""
    return (source or "").split(":")[0] in OFFICIAL_FEED_KINDS


class Repo:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    def migrate(self) -> None:
        ver = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for k, sql in enumerate(MIGRATIONS[ver:], start=ver + 1):
            with self.tx():
                for stmt in _split(sql):
                    self.conn.execute(stmt)
                self.conn.execute(f"PRAGMA user_version={k}")
                if k == 5:
                    _backfill_ats_keys(self.conn)

    @contextmanager
    def tx(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self.conn.close()

    # ---- events
    def event(self, stage: str, outcome: str, *, run_id: str = "", job_id: str = "", attempt: int = 0,
              message: str = "", elapsed_ms: int = 0, credits: float | None = None) -> None:
        self.conn.execute(
            "INSERT INTO events(ts, run_id, job_id, stage, outcome, attempt, redacted_message, elapsed_ms, credits)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (utc_now(), run_id, job_id, stage, outcome, attempt, redact(message)[:2000], elapsed_ms, credits))

    def engine_calls_today(self, engine: str, tz: str = "America/Los_Angeles") -> int:
        """Engine calls already made on today's local day, across all processes (persisted daily budget)."""
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(tz)
        today = datetime.now(timezone.utc).astimezone(zone).date()
        n = 0
        for (ts,) in self.conn.execute("SELECT ts FROM events WHERE stage='engine_call' AND outcome LIKE ?",
                                       (f"{engine}%",)):
            try:
                n += datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(zone).date() == today
            except ValueError:
                n += 1                              # unparseable timestamp counts against the budget
        return n

    # ---- artifacts
    def find_artifact(self, cache_key: str, status: str = "PDF_VALIDATED",
                      job_id: str | None = None) -> sqlite3.Row | None:
        if job_id is not None:                      # cache hits never cross jobs (each job has its own artifact)
            return self.conn.execute("SELECT * FROM artifacts WHERE cache_key=? AND validation_status=? AND "
                                     "job_id=? ORDER BY version DESC LIMIT 1", (cache_key, status, job_id)).fetchone()
        return self.conn.execute("SELECT * FROM artifacts WHERE cache_key=? AND validation_status=? "
                                 "ORDER BY version DESC LIMIT 1", (cache_key, status)).fetchone()

    def next_version(self, job_id: str) -> int:
        row = self.conn.execute("SELECT MAX(version) FROM artifacts WHERE job_id=?", (job_id,)).fetchone()
        return (row[0] or 0) + 1

    def add_artifact(self, **cols) -> int:
        cols.setdefault("created_at", utc_now())
        keys = ",".join(cols)
        with self.tx():
            cur = self.conn.execute(f"INSERT INTO artifacts({keys}) VALUES ({','.join('?' * len(cols))})",
                                    tuple(cols.values()))
        return cur.lastrowid

    def update_artifact(self, job_id: str, version: int, **cols) -> None:
        """Complete an existing artifact row in place (on-demand PDF compiled from its cached content)."""
        sets = ",".join(f"{k}=?" for k in cols)
        with self.tx():
            self.conn.execute(f"UPDATE artifacts SET {sets} WHERE job_id=? AND version=?",
                              (*cols.values(), job_id, version))


def _backfill_ats_keys(conn) -> None:
    from job_agent.normalize import ats_key
    for jid, url, src_url in conn.execute("SELECT id, canonical_apply_url, source_url FROM jobs").fetchall():
        key = ats_key(url) or ats_key(src_url)
        if key:
            conn.execute("UPDATE jobs SET ats_key=? WHERE id=?", (key, jid))


def _split(sql: str) -> list[str]:
    return [s.strip() for s in sql.split(";") if s.strip()]

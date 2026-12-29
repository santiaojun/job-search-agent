"""Discovery runs: full daily discovery, lightweight incremental scans, and the source coverage report.

No model calls and no resume generation happen here: classification and ranking are deterministic. A scan only
fetches sources that are *due* (per-kind minimum intervals), ingests and classifies new rows, and queues the
high-priority ones (eligible tier, published within 24 h) in ``scan_queue`` for the next human/daily step.

Nothing here schedules itself. ``scan`` runs once per invocation; a Windows scheduled task is only a documented
option that needs the user's explicit approval (see README / PROGRESS).
"""
from __future__ import annotations

import json
import shutil
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.freshness import of_row
from job_agent.pipeline import process_batch
from job_agent.replenish import SourceBlocked, SourceTransient, la_day
from job_agent.sources.http import HttpClient
from job_agent.sources.registry import build_feed_sources, load_boards, load_sources_cfg
from job_agent.util import utc_now


@dataclass
class SourceRun:
    source_id: str
    status: str = "ok"                    # ok | stopped | skipped_not_due
    listed: int = 0
    in_scope: int = 0
    new: int = 0
    duplicates: int = 0
    updated: int = 0
    rejected: int = 0
    error: str = ""
    buckets: dict[str, int] = field(default_factory=dict)


@dataclass
class DiscoveryReport:
    started_at: str
    kind: str                              # full | scan
    sources: list[SourceRun] = field(default_factory=list)
    http_requests: int = 0
    queued: list[dict] = field(default_factory=list)

    def totals(self) -> dict:
        t = Counter()
        for s in self.sources:
            for k in ("new", "duplicates", "updated", "rejected"):
                t[k] += getattr(s, k)
        t["stopped"] = sum(1 for s in self.sources if s.status == "stopped")
        t["fetched_sources"] = sum(1 for s in self.sources if s.status in ("ok", "stopped"))
        return dict(t)

    def as_dict(self) -> dict:
        return {"started_at": self.started_at, "kind": self.kind, "totals": self.totals(),
                "http_requests": self.http_requests, "queued": self.queued,
                "sources": [s.__dict__ for s in self.sources]}


def _kind(source_id: str) -> str:
    return source_id.split(":")[0]


def _ingest(src, cfg, repo, reg, now, run: SourceRun) -> list[str]:
    jobs = src.all_jobs(now)
    st = getattr(src, "stats", None)
    run.listed, run.in_scope = (st.fetched, st.kept) if st else (len(jobs), len(jobs))
    res = process_batch(jobs, cfg, repo, reg, now)
    run.new, run.duplicates, run.updated, run.rejected = (len(res.new), len(res.duplicates), len(res.updated),
                                                          len(res.rejected))
    touched = res.new + res.updated
    for jid in touched:
        r = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        b = of_row(r, now).bucket
        run.buckets[b] = run.buckets.get(b, 0) + 1
    return touched


def run_discovery(cfg: AppConfig, repo: Repo, reg, http: HttpClient, now: datetime | None = None,
                  only: set[str] | None = None) -> DiscoveryReport:
    """Every permitted source once (per-LA-day cache: a rerun the same day costs no requests)."""
    now = now or datetime.now(timezone.utc)
    rep = DiscoveryReport(utc_now(), "full")
    srcs, _ = build_feed_sources(cfg, http, only)
    for src in srcs:
        run = SourceRun(src.id)
        try:
            _ingest(src, cfg, repo, reg, now, run)
            _save_scan_state(repo, src.id, now, "ok", run.new, "")
        except (SourceBlocked, SourceTransient) as exc:
            run.status, run.error = "stopped", str(exc)[:300]
            _save_scan_state(repo, src.id, now, "stopped", 0, run.error)
        rep.sources.append(run)
    rep.http_requests = http.requests
    return rep


# ------------------------------------------------------------------ incremental scan
def _save_scan_state(repo: Repo, sid: str, now: datetime, status: str, new: int, err: str) -> None:
    with repo.tx():
        repo.conn.execute(
            "INSERT INTO scan_state(source_id, last_fetch_at, last_status, last_new, fetches, last_error) "
            "VALUES (?,?,?,?,1,?) ON CONFLICT(source_id) DO UPDATE SET last_fetch_at=excluded.last_fetch_at, "
            "last_status=excluded.last_status, last_new=excluded.last_new, fetches=fetches+1, "
            "last_error=excluded.last_error", (sid, now.strftime("%Y-%m-%dT%H:%M:%SZ"), status, new, err))


def _due(repo: Repo, cfg: AppConfig, sid: str, now: datetime) -> bool:
    mins = cfg.discovery.source_min_interval_minutes
    need = mins.get(_kind(sid), mins.get("default", 30))
    r = repo.conn.execute("SELECT last_fetch_at, last_status FROM scan_state WHERE source_id=?", (sid,)).fetchone()
    if not r or not r["last_fetch_at"]:
        return True
    last = datetime.fromisoformat(r["last_fetch_at"].replace("Z", "+00:00"))
    if r["last_status"] == "stopped" and la_day(last, cfg.search.timezone) == la_day(now, cfg.search.timezone):
        return False                       # a blocked/failed source is not retried the same day
    return now - last >= timedelta(minutes=need)


def slot_of(now: datetime, cfg: AppConfig) -> str:
    local = now.astimezone(__import__("zoneinfo").ZoneInfo(cfg.search.timezone))
    m = (local.hour * 60 + local.minute) // cfg.discovery.interval_minutes * cfg.discovery.interval_minutes
    return f"-s{m // 60:02d}{m % 60:02d}"


def _prune_slot_caches(cfg: AppConfig, keep: int) -> None:
    root = cfg.path("data/feed_cache")
    if not root.is_dir():
        return
    slots = sorted(p for p in root.iterdir() if p.is_dir() and "-s" in p.name)
    for p in slots[:-keep] if keep > 0 else slots:
        shutil.rmtree(p, ignore_errors=True)


def scan(cfg: AppConfig, repo: Repo, reg, http: HttpClient, now: datetime | None = None,
         sources: list | None = None) -> DiscoveryReport:
    """One incremental pass: fetch due sources afresh, classify, queue hot jobs. No model calls."""
    now = now or datetime.now(timezone.utc)
    rep = DiscoveryReport(utc_now(), "scan")
    srcs = sources if sources is not None else build_feed_sources(cfg, http)[0]
    slot = slot_of(now, cfg)
    for src in srcs:
        run = SourceRun(src.id)
        if not _due(repo, cfg, src.id, now):
            run.status = "skipped_not_due"
            rep.sources.append(run)
            continue
        if hasattr(src, "cache_slot"):
            src.cache_slot = slot
        try:
            touched = _ingest(src, cfg, repo, reg, now, run)
            _save_scan_state(repo, src.id, now, "ok", run.new, "")
            rep.queued += queue_hot(cfg, repo, touched, now)
        except (SourceBlocked, SourceTransient) as exc:
            run.status, run.error = "stopped", str(exc)[:300]
            _save_scan_state(repo, src.id, now, "stopped", 0, run.error)
        rep.sources.append(run)
    rep.http_requests = http.requests
    _prune_slot_caches(cfg, cfg.discovery.keep_slot_caches)
    repo.event("scan", "ok", message=json.dumps(rep.totals()))
    return rep


def queue_hot(cfg: AppConfig, repo: Repo, job_ids: list[str], now: datetime) -> list[dict]:
    """Queue newly found jobs that are eligible-tier and genuinely published within 24 h."""
    out = []
    for jid in job_ids:
        r = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if r is None or r["status"] not in ("ELIGIBLE", "REVIEW") or r["tier"] not in cfg.discovery.hot_tiers:
            continue
        f = of_row(r, now)
        if f.basis != "published" or f.bucket not in cfg.discovery.hot_buckets:
            continue
        with repo.tx():
            cur = repo.conn.execute("INSERT OR IGNORE INTO scan_queue(job_id, queued_at, bucket, tier, pool, reason) "
                                    "VALUES (?,?,?,?,?,?)", (jid, now.strftime("%Y-%m-%dT%H:%M:%SZ"), f.bucket,
                                                             r["tier"], r["pool"], "fresh_eligible"))
        if cur.rowcount:
            out.append({"job_id": jid, "employer": r["employer"], "title": r["title"], "country": r["country"],
                        "tier": r["tier"], "bucket": f.bucket, "published_at": r["posted_at"]})
    return out


def pending_queue(repo: Repo) -> list[dict]:
    return [dict(r) for r in repo.conn.execute(
        "SELECT q.*, j.employer, j.title, j.country FROM scan_queue q JOIN jobs j ON j.id=q.job_id "
        "WHERE q.handled_at IS NULL ORDER BY q.tier, q.queued_at")]


# ------------------------------------------------------------------ source coverage report
TIMESTAMPS = {"greenhouse": "publication (high)", "ashby": "publication (high)", "lever": "publication (medium)",
              "newgrad_list": "aggregator listing date only", "atom": "aggregator listing date only",
              "sitemap": "none (lastmod = modification only)"}


def source_report(cfg: AppConfig, repo: Repo) -> list[dict]:
    """One row per configured source: access status, last fetch, jobs stored, timestamp support."""
    state = {r["source_id"]: dict(r) for r in repo.conn.execute("SELECT * FROM scan_state")}
    counts = Counter(r[0] for r in repo.conn.execute("SELECT source FROM jobs"))
    rows = []
    boards = load_boards(cfg)
    for s in load_sources_cfg(cfg).get("sources", []):
        sid, kind = s["id"], s.get("kind", "")
        row = {"id": sid, "access": s.get("access") or str(s.get("permitted")), "url": s.get("url", ""),
               "notes": (s.get("notes") or "")[:240]}
        if kind in ("github_listings", "atom_feed", "sitemap_leads"):
            src_id = {"github_listings": "newgrad_list", "atom_feed": "atom", "sitemap_leads": "sitemap"}[kind] + \
                f":{sid}"
            st = state.get(src_id, {})
            row.update(last_fetch=st.get("last_fetch_at"), last_status=st.get("last_status"),
                       last_error=st.get("last_error"), jobs_stored=counts.get(src_id, 0),
                       timestamps=TIMESTAMPS[src_id.split(":")[0]])
        elif sid in ("greenhouse_api", "lever_api", "ashby_api"):
            ats = sid.split("_")[0]
            ids = [f"{ats}:{b.board}" for b in boards if b.ats == ats]
            sts = [state.get(i, {}) for i in ids]
            row.update(boards=len(ids), boards_ok=sum(1 for x in sts if x.get("last_status") == "ok"),
                       boards_stopped=[i for i, x in zip(ids, sts) if x.get("last_status") == "stopped"],
                       last_fetch=max((x.get("last_fetch_at") or "" for x in sts), default="") or None,
                       jobs_stored=sum(counts.get(i, 0) for i in ids), timestamps=TIMESTAMPS[ats])
        rows.append(row)
    return rows


def source_report_md(rows: list[dict]) -> str:
    lines = ["# Source coverage", "", "| Source | Access | Last fetch | Status | Jobs stored | Timestamps |",
             "|---|---|---|---|---|---|"]
    for r in rows:
        status = r.get("last_status") or ""
        if r.get("boards") is not None:
            status = f"{r['boards_ok']}/{r['boards']} boards ok" + (
                f"; stopped: {', '.join(r['boards_stopped'][:5])}" if r["boards_stopped"] else "")
        lines.append(f"| {r['id']} | {r['access']} | {r.get('last_fetch') or '-'} | {status or '-'} | "
                     f"{r.get('jobs_stored', '-')} | {r.get('timestamps', '-')} |")
    lines += ["", "Access: automated = permitted read-only fetch; manual_export/manual_import = you copy or export "
              "postings and run `import-newgrad` / `import-leads`; blocked = robots.txt or terms forbid automation; "
              "unsupported = no checked path.", ""]
    for r in rows:
        if r.get("notes"):
            lines.append(f"- **{r['id']}**: {r['notes']}")
    return "\n".join(lines) + "\n"

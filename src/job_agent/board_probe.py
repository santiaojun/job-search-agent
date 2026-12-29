"""Find the official ATS posting behind aggregator leads (permitted public board APIs only).

For the best-ranked lead rows (aggregator lists whose links cannot or may not be followed, e.g. go.vansh.nyc short
links that robots.txt forbids), try the employer's public Greenhouse / Lever / Ashby board under obvious slugs
(``acmerobotics``, ``acme-robotics``). A board counts only if one of its postings has the same title key as the
lead, sits in the same country, and names the employer in its JD, so a same-slug board of another company is
not attached. Matching postings are ingested as official rows; dedupe then merges the lead into them.

Bounded: at most ``max_employers`` employers per run, three slug/ATS attempts each, results cached for
``ttl_days`` in ``data/board_probe.json`` (negative results too). Read-only GETs through the allowlisted client.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.jobstore import is_lead
from job_agent.normalize import employer_norm, title_match_key
from job_agent.pipeline import process_batch
from job_agent.replenish import SourceBlocked, SourceTransient
from job_agent.sources.ats_feeds import FEEDS
from job_agent.sources.http import HttpClient
from job_agent.sources.registry import load_boards


@dataclass
class ProbeResult:
    employers_tried: int = 0
    requests: int = 0
    boards_found: dict[str, str] = field(default_factory=dict)      # employer -> "ats:board"
    matched_jobs: int = 0
    merged_leads: int = 0
    skipped_cached: int = 0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def slug_candidates(employer: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", employer_norm(employer))
    if not words:
        return []
    out = ["".join(words)]
    if len(words) > 1:
        out.append("-".join(words))
    return out


def _names_employer(text: str, employer: str) -> bool:
    t = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    e = re.sub(r"[^a-z0-9]+", " ", employer_norm(employer)).strip()
    return bool(e) and f" {e} " in f" {t} "


class BoardProbe:
    def __init__(self, cfg: AppConfig, repo: Repo, http: HttpClient, reg=None, max_employers: int = 30,
                 ttl_days: int = 7, cache_path: Path | None = None):
        self.cfg, self.repo, self.http, self.reg = cfg, repo, http, reg
        self.max_employers, self.ttl = max_employers, timedelta(days=ttl_days)
        self.cache_path = cache_path or cfg.path("data/board_probe.json")
        self.cache = json.loads(self.cache_path.read_text(encoding="utf-8")) if self.cache_path.is_file() else {}

    def _leads(self) -> dict[str, list[dict]]:
        rows = self.repo.conn.execute(
            "SELECT j.* FROM jobs j WHERE j.status IN ('ELIGIBLE','REVIEW') AND j.tier IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM applications a WHERE a.job_id=j.id) ORDER BY j.tier, j.fit_score DESC").fetchall()
        known = {employer_norm(b.employer) for b in load_boards(self.cfg)}
        out: dict[str, list[dict]] = {}
        for r in rows:
            r = dict(r)
            if not is_lead(r["source"], r["canonical_apply_url"] or r["source_url"]):
                continue
            if r["employer_norm"] in known:
                continue
            out.setdefault(r["employer_norm"], []).append(r)
        return out

    def run(self, now: datetime | None = None) -> ProbeResult:
        now = now or datetime.now(timezone.utc)
        res = ProbeResult()
        for emp, leads in self._leads().items():
            if res.employers_tried >= self.max_employers:
                break
            c = self.cache.get(emp)
            if c and now - datetime.fromisoformat(c["checked_at"].replace("Z", "+00:00")) < self.ttl \
                    and not c.get("board"):
                res.skipped_cached += 1
                continue
            res.employers_tried += 1
            found = self._probe_employer(emp, leads, now, res, c.get("board") if c else None)
            self.cache[emp] = {"checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "board": found}
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.cache, indent=1, sort_keys=True), encoding="utf-8")
        return res

    def _probe_employer(self, emp: str, leads: list[dict], now: datetime, res: ProbeResult,
                        known_board: str | None) -> str | None:
        employer = leads[0]["employer"]
        attempts = [tuple(known_board.split(":", 1))] if known_board else \
            [(ats, slug) for slug in slug_candidates(employer) for ats in ("greenhouse", "ashby", "lever")][:6]
        for ats, slug in attempts:
            feed = FEEDS[ats](slug, employer, self.http, countries=self.cfg.search.countries,
                              tz=self.cfg.search.timezone, internships=self.cfg.search.internships)
            res.requests += 1
            try:
                jobs = feed.all_jobs(now)
            except (SourceBlocked, SourceTransient):
                continue                                   # no such board (404) or not reachable: next slug
            if not jobs:
                continue
            keys = {(title_match_key(r["title"]), r["country"]) for r in leads}
            hits = [j for j in jobs if (title_match_key(j.title), j.country) in keys
                    and _names_employer(j.jd_text, employer)]
            if not hits:
                continue
            before = {r["id"] for r in leads}
            batch = process_batch(hits, self.cfg, self.repo, self.reg, now)
            res.boards_found[employer] = f"{ats}:{slug}"
            res.matched_jobs += len(hits)
            res.merged_leads += len(before & set(batch.updated))
            return f"{ats}:{slug}"
        return None

"""Find new official employer boards (Greenhouse / Lever / Ashby) behind lead feeds such as EuropeVisaJobs.

A lead's apply link that points at a public ATS board names the employer's own board token. Each candidate token
is checked with ONE read-only GET to the ATS's public posting API (the same documented endpoints discovery uses);
only a board that answers, lists at least one posting and has an in-scope technical title in a target country is
proposed. Writing to profile/boards.yaml is a separate, explicit step (`--apply`), appended, never rewriting the
user's entries. No Codex calls, no browsers.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

import yaml

from job_agent.config import AppConfig
from job_agent.replenish import SourceBlocked, SourceTransient
from job_agent.sources.ats_feeds import FEEDS
from job_agent.sources.http import HttpClient, NotFound

ATS_URL_RX = [
    ("greenhouse", re.compile(r"^https://(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_app\?for=)?"
                              r"([A-Za-z0-9_-]+)", re.I), False),
    ("lever", re.compile(r"^https://jobs\.eu\.lever\.co/([A-Za-z0-9_.-]+)", re.I), True),
    ("lever", re.compile(r"^https://jobs\.lever\.co/([A-Za-z0-9_.-]+)", re.I), False),
    ("ashby", re.compile(r"^https://jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)", re.I), False),
    ("smartrecruiters", re.compile(r"^https://(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)", re.I), False),
    ("recruitee", re.compile(r"^https://([a-z0-9-]+)\.recruitee\.com/", re.I), False),
]
SKIP_TOKENS = {"embed", "jobs", "job_app", "api"}


def board_of(url: str) -> tuple[str, str, bool] | None:
    """(ats, token, eu) for a public ATS posting/board URL, else None."""
    for ats, rx, eu in ATS_URL_RX:
        m = rx.match(url or "")
        if m and m.group(1).lower() not in SKIP_TOKENS:
            return ats, m.group(1), eu
    return None


@dataclass
class Candidate:
    ats: str
    board: str
    employer: str
    eu: bool = False
    countries: set[str] = field(default_factory=set)
    lead_titles: list[str] = field(default_factory=list)
    status: str = "unchecked"          # ok | not_found | empty | out_of_scope | error:<msg>
    listed: int = 0
    in_scope: int = 0

    def as_dict(self) -> dict:
        return {"ats": self.ats, "board": self.board, "employer": self.employer, "eu": self.eu,
                "countries": sorted(self.countries), "status": self.status, "listed": self.listed,
                "in_scope": self.in_scope}


def known_boards(cfg: AppConfig) -> set[tuple[str, str]]:
    out = set()
    for rel in ("config/boards.yaml", "profile/boards.yaml"):
        p = cfg.path(rel)
        if p.is_file():
            for b in (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("boards") or []:
                if b.get("ats") and b.get("board"):
                    out.add((b["ats"], str(b["board"]).lower()))
    return out


def candidates_from_leads(cfg: AppConfig, leads) -> list[Candidate]:
    """leads: JobInput-like rows (title, employer, apply_url, country). New boards only, most leads first."""
    from job_agent.sources.ats_feeds import role_family
    known = known_boards(cfg)
    found: dict[tuple[str, str], Candidate] = {}
    for j in leads:
        b = board_of(getattr(j, "apply_url", None) or getattr(j, "source_url", "") or "")
        if not b or (b[0], b[1].lower()) in known:
            continue
        c = found.setdefault((b[0], b[1].lower()), Candidate(b[0], b[1], j.employer, b[2]))
        c.countries.add(j.country)
        if role_family(j.title)[0]:
            c.lead_titles.append(j.title)
    return sorted(found.values(), key=lambda c: (-len(c.lead_titles), c.employer.lower()))


def probe(cfg: AppConfig, http: HttpClient, cands: list[Candidate], now: datetime | None = None,
          max_probes: int = 60) -> list[Candidate]:
    """One GET per candidate (cached for the day). In-scope = a technical title in a target country."""
    now = now or datetime.now(timezone.utc)
    for c in [c for c in cands if c.lead_titles][:max_probes]:
        kw = {"eu": c.eu} if c.ats == "lever" else {}
        src = FEEDS[c.ats](c.board, c.employer, http, countries=cfg.search.countries, tz=cfg.search.timezone,
                           internships=cfg.search.internships, **kw)
        if c.ats == "greenhouse":
            src.max_age_h = 24
        if hasattr(src, "detail_max"):
            src.detail_max = 0                 # a probe reads the list only (no per-job detail requests)
        try:
            jobs = src.all_jobs(now)
        except (SourceBlocked, NotFound) as exc:
            c.status = "not_found" if "not found" in str(exc) else f"error:{exc}"[:120]
            continue
        except SourceTransient as exc:
            c.status = f"error:{exc}"[:120]
            continue
        c.listed, c.in_scope = src.stats.fetched, len([j for j in jobs if j.country != "US"])
        c.status = "empty" if not c.listed else ("ok" if c.in_scope else "out_of_scope")
    return cands


def append_boards(cfg: AppConfig, cands: list[Candidate], today: str) -> int:
    """Append verified boards to profile/boards.yaml (text append; the user's lines are never rewritten)."""
    ok = [c for c in cands if c.status == "ok"]
    if not ok:
        return 0
    p = cfg.path("profile/boards.yaml")
    text = p.read_text(encoding="utf-8") if p.is_file() else "boards:\n"
    lines = [f"  # added {today}: official boards behind EuropeVisaJobs leads (one public-API GET each)"]
    for c in ok:
        emp = c.employer.replace('"', "'")
        eu = ", eu: true" if c.eu else ""
        lines.append(f'  - {{ats: "{c.ats}", board: "{c.board}", employer: "{emp}"{eu}}}')
    p.write_text(text.rstrip("\n") + "\n" + "\n".join(lines) + "\n", encoding="utf-8")
    return len(ok)

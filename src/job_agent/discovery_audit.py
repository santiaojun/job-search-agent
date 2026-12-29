"""Discovery funnel and source health, overall and per country (dashboard "Discovery diagnostics").

Read-only over SQLite; no network. Answers "why did the number of available jobs change?":

    sources configured -> scanned (ok / failed / skipped) -> postings discovered -> duplicates -> already applied
    -> eligibility exclusions (role, seniority, sponsorship/citizenship/clearance, language, start date, ...)
    -> freshness (<=24 h verified, 72 h / 7 d fallback, older or undated) -> qualified -> selected / prepared.

"Local vs. US office": a board counts as a US company's overseas office for a country when at least 30 % of all
the board's postings ever seen are in the US; otherwise it is a local / international employer.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

REASON_GROUPS = [
    ("seniority", ("experience: min", "min_required_years", "senior_level_title")),
    ("role_not_targeted", ("role_family_not_targeted", "non_technical_role", "internship_disabled")),
    ("sponsorship", ("no_sponsorship", "sponsorship_unspecified_disallowed")),
    ("citizenship_clearance", ("citizenship_or_clearance_required", "federal_role_clearance_or_citizenship")),
    ("local_work_authorization", ("local_work_authorization_required",)),
    ("language", ("local_language_required_unconfirmed", "local_language_unspecified_disallowed")),
    ("country_not_targeted", ("country_not_targeted",)),
    ("start_date", ("start_date_incompatible",)),
    ("graduation_window", ("graduation_window_mismatch",)),
    ("freelance_contractor", ("freelance_or_contractor",)),
]
PREPARED = ("SELECTED", "RESUME_READY", "FORM_READY", "APPROVED")
SUBMITTED = ("CONFIRMED", "SUBMITTED", "SUBMISSION_UNKNOWN")


def reason_group(blocker: str) -> str:
    for g, keys in REASON_GROUPS:
        if any(blocker.startswith(k) for k in keys):
            return g
    return "other"


def _board(source: str) -> str:
    return source if ":" in (source or "") else (source or "?")


def board_countries(repo) -> dict[str, Counter]:
    out: dict[str, Counter] = defaultdict(Counter)
    for src, country, n in repo.conn.execute("SELECT source, country, COUNT(*) FROM jobs GROUP BY source, country"):
        out[_board(src)][country or "?"] += n
    return out


def office_kind(counts: Counter, country: str) -> str:
    total = sum(counts.values()) or 1
    if country == "US":
        return "us"
    return "us_company_office" if counts.get("US", 0) / total >= 0.30 else "local_or_international"


def funnel(cfg, repo, now: datetime | None = None, since_hours: float = 168.0) -> dict:
    """Funnel over postings first seen in the last `since_hours` (default 7 days), plus today's scan health."""
    from job_agent.freshness import verdict_for
    from job_agent.sources.registry import list_source_cfgs, load_boards
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=since_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    countries = list(dict.fromkeys(list(cfg.search.countries) + ["CN"]))
    bc = board_countries(repo)
    configured = {f"{b.ats}:{b.board}" for b in load_boards(cfg)}
    lists = [s["id"] for s in list_source_cfgs(cfg)]

    # scan health over the same window: per source, last ok fetch and any failure
    health: dict[str, dict] = {}
    for src, outcome, ts in repo.conn.execute(
            "SELECT substr(redacted_message, 1, instr(redacted_message || ' ', ' ') - 1), outcome, ts FROM events "
            "WHERE stage='replenish_fetch' AND ts>=?", (since,)):
        h = health.setdefault(src, {"ok": 0, "failed": 0, "last_ok": None, "last_error": None})
        if outcome == "ok":
            h["ok"] += 1
            h["last_ok"] = max(h["last_ok"] or "", ts)
        else:
            h["failed"] += 1
            h["last_error"] = outcome
    blocked = {r[0]: r[1] for r in repo.conn.execute(
        "SELECT source_id, reason FROM search_state WHERE updated_at>=? AND reason LIKE 'blocked%'", (since,))}

    per: dict[str, dict] = {c: {"country": c, "sources_configured": 0, "sources_local": 0, "sources_us_office": 0,
                                "sources_scanned": 0, "sources_failed": 0, "discovered": 0, "duplicates": 0,
                                "already_applied": 0, "excluded": Counter(), "closed": 0,
                                "fresh_24h": 0, "fallback_72h": 0, "fallback_7d": 0, "stale_or_undated": 0,
                                "qualified": 0, "grad_programs": 0, "selected_or_prepared": 0, "submitted": 0,
                                "from_us_offices": 0, "last_successful_scan": None, "backlog": 0,
                                "undated_open": 0}
                            for c in countries}
    for src, cnt in bc.items():
        for c in countries:
            if cnt.get(c):
                p = per[c]
                p["sources_configured"] += 1
                kind = office_kind(cnt, c)
                p["sources_us_office" if kind == "us_company_office" else "sources_local"] += 1
                if src in health:
                    p["sources_scanned"] += 1
                    lo = health[src]["last_ok"]
                    if lo and lo > (p["last_successful_scan"] or ""):
                        p["last_successful_scan"] = lo
                    if health[src]["failed"] or src in blocked:
                        p["sources_failed"] += 1

    apps = {r[0]: r[1] for r in repo.conn.execute("SELECT job_id, status FROM applications")}
    rows = repo.conn.execute("SELECT j.*, m.hard_blockers FROM jobs j LEFT JOIN matches m ON m.job_id=j.id "
                             "WHERE j.first_seen_at>=?", (since,)).fetchall()
    for r in rows:
        c = r["country"] if r["country"] in per else None
        if c is None:
            continue
        p = per[c]
        p["discovered"] += 1
        if office_kind(bc.get(_board(r["source"]), Counter()), c) == "us_company_office":
            p["from_us_offices"] += 1
        if r["possible_duplicate_of"]:
            p["duplicates"] += 1
            continue
        st = apps.get(r["id"])
        if st in SUBMITTED:
            p["already_applied"] += 1
            p["submitted"] += 1
            continue
        if r["status"] == "REJECTED":
            groups = {reason_group(b) for b in json.loads(r["hard_blockers"] or "[]")} or {"other"}
            for g in groups:
                p["excluded"][g] += 1
            continue
        if r["status"] == "CLOSED":
            p["closed"] += 1
            continue
        if st in PREPARED:
            p["selected_or_prepared"] += 1
        v = verdict_for(repo, r, now)
        a = v.age_hours
        if v.status == "VERIFIED_FRESH":       # (a fallback-selected row is eligible too, but not fresh)
            p["fresh_24h"] += 1
        elif a is not None and v.status not in ("UNKNOWN_DATE", "UNVERIFIED_SOURCE") and a <= 72:
            p["fallback_72h"] += 1
        elif a is not None and v.status not in ("UNKNOWN_DATE", "UNVERIFIED_SOURCE") and a <= 168:
            p["fallback_7d"] += 1
        else:
            p["stale_or_undated"] += 1
            from job_agent.freshness import official_open_check
            if v.status in ("UNKNOWN_DATE", "UNVERIFIED_SOURCE") and official_open_check(r, now)[0] and \
                    r["tier"] in ("P0", "P1", "P2", "P3"):
                p["undated_open"] += 1        # recoverable by the lowest (labelled) stage
        if is_grad_program(r["title"]):
            p["grad_programs"] += 1
        if r["tier"] in ("P0", "P1", "P2", "P3") and (v.eligible or (a is not None and a <= 168 and
                                                                      v.status not in ("UNKNOWN_DATE",
                                                                                       "UNVERIFIED_SOURCE"))):
            p["qualified"] += 1
            if st is None:
                p["backlog"] += 1             # qualified, not selected: kept lightweight (no resume, no PDF)
    for p in per.values():
        p["excluded"] = dict(p["excluded"].most_common())
    total = {k: sum(p[k] for p in per.values()) for k in per[countries[0]] if isinstance(per[countries[0]][k], int)}
    total["excluded"] = dict(sum((Counter(p["excluded"]) for p in per.values()), Counter()).most_common())
    failed = sorted([{"source": s, "error": h["last_error"] or blocked.get(s, "")} for s, h in health.items()
                     if h["failed"]] + [{"source": s, "error": r} for s, r in blocked.items() if s not in health],
                    key=lambda x: x["source"])
    last_ok = max((h["last_ok"] for h in health.values() if h["last_ok"]), default=None)
    return {"since_hours": since_hours, "since": since, "countries": [per[c] for c in countries], "total": total,
            "boards_configured": len(configured), "lists_configured": len(lists),
            "sources_scanned": len(health), "sources_never_scanned_in_window":
                sorted(configured - set(health))[:50], "failed_sources": failed[:50], "last_successful_scan": last_ok}


GRAD_PROGRAM_RX = re.compile(r"\b(graduate (programme|program|scheme|software|engineer|developer)|"
                             r"grad(uate)? (scheme|programme)|20(26|27) (graduate|grad|new grad)|new grad(uate)? 20(26|27)|"
                             r"early careers? (programme|program)|campus hire|university graduate|"
                             r"新卒|graduate trainee)\b", re.I)


def is_grad_program(title: str | None) -> bool:
    return bool(GRAD_PROGRAM_RX.search(title or ""))


def grad_backlog(repo, limit: int = 60) -> list[dict]:
    """Open graduate / 2027 programmes in any target country, whatever their age: a separate list for the user
    (never auto-selected; the posting is re-checked before any use)."""
    rows = repo.conn.execute(
        "SELECT j.id, j.employer, j.title, j.country, j.posted_at, j.first_seen_at, j.canonical_apply_url, j.tier "
        "FROM jobs j LEFT JOIN applications a ON a.job_id=j.id WHERE a.job_id IS NULL AND "
        "j.status NOT IN ('REJECTED','CLOSED') AND j.possible_duplicate_of IS NULL "
        "ORDER BY COALESCE(j.posted_at, j.first_seen_at) DESC").fetchall()
    return [dict(r) for r in rows if is_grad_program(r["title"])][:limit]


_MONTHS = {m: i for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july", "august",
                                       "september", "october", "november", "december"), start=1)}
_MON = "|".join(list(_MONTHS) + [m[:3] for m in _MONTHS])
DEADLINE_RX = re.compile(
    r"(?:application[s]? (?:deadline|close[sd]?|due)|deadline(?: for applications)?|apply (?:by|before)|closing date|"
    r"applications? (?:will )?close (?:on)?)\s*(?:is|:|on)?\s*"
    r"(?P<d>\d{4}-\d{2}-\d{2}|\d{1,2}(?:st|nd|rd|th)? (?:" + _MON + r")\.?,? \d{4}|(?:" + _MON +
    r")\.? \d{1,2}(?:st|nd|rd|th)?,? \d{4})", re.I)


def application_deadline(text: str) -> str | None:
    """An application deadline stated in the posting text (YYYY-MM-DD), or None."""
    m = DEADLINE_RX.search(text or "")
    if not m:
        return None
    s = m.group("d").lower().replace(",", "").replace(".", "")
    s = re.sub(r"(\d)(st|nd|rd|th)", r"\1", s)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    parts = s.split()
    try:
        if parts[0].isdigit():
            d, mon, y = int(parts[0]), parts[1], int(parts[2])
        else:
            mon, d, y = parts[0], int(parts[1]), int(parts[2])
        mnum = _MONTHS.get(mon) or next(v for k, v in _MONTHS.items() if k.startswith(mon[:3]))
        return f"{y:04d}-{mnum:02d}-{d:02d}"
    except (ValueError, StopIteration, IndexError):
        return None

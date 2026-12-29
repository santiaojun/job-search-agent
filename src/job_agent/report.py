"""Daily report (PLAN §7.2): target, confirmed, remaining, US share, international distribution, tier counts,
replenishment rounds, blockers and next steps. CSV export is formula-injection safe."""
from __future__ import annotations

import csv
from pathlib import Path

from job_agent.db import Repo
from job_agent.redact import csv_safe
from job_agent.replenish import DayPlan


def render_markdown(plan: DayPlan, repo: Repo) -> str:
    conf = plan.confirmed_total
    us = plan.confirmed.get("US", 0)
    share = f"{us / conf:.0%}" if conf else "n/a"
    sel = {p: len(v) for p, v in plan.selected_now.items()}
    lines = [
        f"# Daily report — {plan.day} (America/Los_Angeles)", "",
        f"- **target**: {plan.target} confirmed (pool targets US {plan.pool_targets['US']} / "
        f"international {plan.pool_targets['INTL']}; no per-country quota)",
        f"- **confirmed**: {conf} (US {us}, international {plan.confirmed.get('INTL', 0)}) — US share {share}",
        f"- **remaining**: {plan.remaining}",
        f"- in progress (not counted): {sum(plan.active.values())}; "
        f"SUBMISSION_UNKNOWN (slot reserved, not counted, never auto-retried): {sum(plan.reserved_unknown.values())}",
        f"- selected this run: US {sel['US']}, international {sel['INTL']}; cross-pool fills: {len(plan.cross_pool)}",
        f"- closed & replaced: {len(plan.replaced_closed)}",
        f"- tier counts (today's applications): {dict(sorted(plan.tier_counts.items()))}",
        f"- international distribution: {plan.intl_distribution or '{}'}",
        f"- replenishment rounds: {plan.rounds}; windows used (h): {plan.windows_used}",
        f"- gap: {plan.gap or 'none'}", "",
        "## Exhausted sources / windows",
    ]
    lines += [f"- {k}: {v}" for k, v in sorted(plan.exhausted.items())] or ["- none"]
    lines += ["", "## Blockers"] + ([f"- {b}" for b in plan.blockers] or ["- none"])
    lines += ["", "## Next steps"] + ([f"- {s}" for s in plan.next_steps] or ["- none"])
    rej = repo.conn.execute("SELECT hard_blockers FROM matches m JOIN jobs j ON j.id=m.job_id "
                            "WHERE j.status='REJECTED'").fetchall()
    reasons: dict[str, int] = {}
    for r in rej:
        for b in __import__("json").loads(r["hard_blockers"] or "[]"):
            key = b.split(":")[0]
            reasons[key] = reasons.get(key, 0) + 1
    dup = repo.conn.execute("SELECT COUNT(*) FROM jobs WHERE status='DUPLICATE'").fetchone()[0]
    review = repo.conn.execute("SELECT COUNT(*) FROM jobs WHERE status='REVIEW'").fetchone()[0]
    lines += ["", "## Pipeline totals",
              f"- rejected by reason: {reasons or '{}'}", f"- duplicates / already applied: {dup}",
              f"- jobs needing review (unknown/conditional fields): {review}"]
    lines += ["", "## Applications and their sources", "",
              "| Company | Role | Status | Source | Listing | Official application | Posted | Discovered | "
              "Last availability check |", "|---|---|---|---|---|---|---|---|---|"]
    lines += source_rows(repo, plan.day) or ["| none | | | | | | | | |"]
    return "\n".join(lines) + "\n"


def source_rows(repo: Repo, day: str) -> list[str]:
    """Where each application in the open pipeline (and each confirmed one) came from: Unknown when not recorded;
    nothing is inferred."""
    from job_agent.attribution import job_sources
    md = lambda s: str(s).replace("|", "\\|").replace("\n", " ") if s else "Unknown"      # noqa: E731
    url = lambda u, t: f"[{t}]({u})" if u else "Unknown"                                   # noqa: E731
    out = []
    for r in repo.conn.execute("SELECT a.status, j.* FROM applications a JOIN jobs j ON j.id=a.job_id "
                               "WHERE a.status NOT IN ('WITHDRAWN','CLOSED','FAILED') OR a.day=? "
                               "ORDER BY a.pool DESC, a.tier, j.employer", (day,)):
        s = job_sources(dict(r))
        out.append(f"| {md(r['employer'])} | {md(r['title'])} | {r['status']} | {md(s['platform'])} | "
                   f"{url(s['listing_url'], 'listing')} | {url(s['apply_url'], 'apply')} | {md(s['posted_at'])} | "
                   f"{md(s['discovered_at'])} | {md(s['last_checked'])} |")
    return out


def export_ranked_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = ["id", "tier", "fit_score", "pool", "country", "employer", "title", "location", "language_status",
            "visa_status", "needs_review", "canonical_apply_url", "posted_at", "posted_at_is_first_seen"]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for r in rows:
            w.writerow([csv_safe(r.get(c)) for c in cols])

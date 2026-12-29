"""Within-tier fit score (PLAN §7: technical 45, role family 25, years/graduation 20, freshness 10).

The tier always dominates: sort key is (tier, -fit, -freshness, job_id). The score is an ordering heuristic,
not a hiring probability. Every component carries its JD evidence and the profile fact IDs it relied on.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from job_agent.classify import Classification
from job_agent.facts import FactRegistry
from job_agent.freshness import Freshness, of_input, points
from job_agent.models import JobInput
from job_agent.validate.content import tech_terms

RULES_VERSION = "rules-2026-12-26.3"
TIER_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3, "P4": 4}


@dataclass
class Fit:
    score: float
    freshness_hours: float | None
    components: dict = field(default_factory=dict)


def _age_hours(posted_at: str | None, now: datetime) -> float | None:
    if not posted_at:
        return None
    try:
        dt = datetime.fromisoformat(posted_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (now - dt).total_seconds() / 3600)


def freshness_points(age: float | None) -> float:
    if age is None:
        return 0.0
    for limit, pts in ((24, 10), (72, 8), (168, 6), (336, 4), (720, 2)):
        if age <= limit:
            return float(pts)
    return 0.0


def cohort_points(c: Classification, grad_year: int | None) -> tuple[float, str]:
    """Within-tier boost for roles that fit the candidate's cohort: an explicit start at/after the
    candidate's availability, or a new-grad role naming the candidate's graduation year."""
    if c.start_date == "compatible":
        return 6.0, "start_compatible"
    if grad_year and grad_year in c.graduation_years and c.new_grad_label:
        return 5.0, f"new_grad_{grad_year}"
    if grad_year and grad_year in c.graduation_years:
        return 3.0, f"graduation_{grad_year}"
    return 0.0, ""


def fit_score(job: JobInput, c: Classification, reg: FactRegistry | None, now: datetime | None = None,
              posted_at: str | None = None, grad_year: int | None = None, fresh: Freshness | None = None) -> Fit:
    now = now or datetime.now(timezone.utc)
    jd_tech = tech_terms(job.jd_text + " " + job.title)
    skills: dict[str, str] = {}
    if reg is not None:
        for f in reg.usable("skill_category") + reg.usable("project"):
            for item in f.items:
                skills.setdefault(item.lower(), f.id)
    matched = sorted(t for t in jd_tech if t in skills)
    tech = 45.0 * len(matched) / len(jd_tech) if jd_tech else 22.5
    family = float(c.family_weight)
    years = {"junior": 20.0, "stretch": 10.0, "unknown": 8.0}.get(c.experience, 0.0)
    if c.new_grad_label and c.experience == "junior":
        years = 20.0
    if fresh is None:
        fresh = of_input(job.model_copy(update={"posted_at": posted_at or job.posted_at}), now)
    age = fresh.age_hours
    fresh_pts = points(fresh)
    cohort, cohort_why = cohort_points(c, grad_year)
    comps = {
        "technical": {"points": round(tech, 2), "jd_terms": sorted(jd_tech), "matched": matched,
                      "fact_ids": sorted({skills[m] for m in matched})},
        "role_family": {"points": family, "family": c.family},
        "years_graduation": {"points": years, "bucket": c.experience, "min_required": c.exp_min_required,
                             "evidence": c.exp_evidence[:3], "new_grad_label": c.new_grad_label},
        "freshness": {"points": fresh_pts, **fresh.as_dict()},
        "cohort": {"points": cohort, "why": cohort_why, "start_date": c.start_date},
    }
    return Fit(round(tech + family + years + fresh_pts + cohort, 2), age, comps)


def sort_key(tier: str | None, fit: float, age_hours: float | None, job_id: str,
             country: str | None = None, priority_countries: tuple[str, ...] | list[str] = ()) -> tuple:
    """(tier, preferred-country rank, -fit, age, id). The country preference only orders jobs of the same
    tier, so it can never lift a lower tier over a higher one, and it is not a quota."""
    pref = 0 if (not priority_countries or country in priority_countries) else 1
    return (TIER_ORDER.get(tier or "", 9), pref, -fit, age_hours if age_hours is not None else 1e9, job_id)

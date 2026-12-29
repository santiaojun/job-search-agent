"""Ranked shortlist of 2027 new-grad roles that fit the candidate (deterministic, from the stored jobs).

Kept: open (ELIGIBLE/REVIEW), tier P0-P3, not applied, start date not incompatible, and an early-career signal
(new-grad label, the candidate's graduation year, or a junior 0-2 year requirement). Aggregator leads without an
official posting are listed separately: they cannot be prepared until the official posting is known.
Order: tier, then early-career signal (graduation year named > new-grad label > junior requirement), then
start-date fit, then roles whose family comes from the title before those inferred only from the JD, then fit
score, then freshness (publication time only).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.freshness import of_row
from job_agent.jobstore import is_lead
from job_agent.rank import TIER_ORDER

START_ORDER = {"compatible": 0, "unspecified": 1, "review": 2}
SIGNAL_ORDER = {"grad_year": 0, "new_grad": 1, "junior": 2}
# When the role family was only inferred from the JD, the title itself must still name an engineering role
# ("Sales Development Representative" or "Product Designer" with an engineering-heavy JD is not a target).
ENGINEERING_TITLE_RX = re.compile(r"\b(engineer(ing)?|developer|programmer|scientist|swe|sde)\b", re.I)


def build_shortlist(cfg: AppConfig, repo: Repo, now: datetime | None = None, limit: int = 40,
                    grad_year: int | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    rows = repo.conn.execute(
        "SELECT j.* FROM jobs j WHERE j.status IN ('ELIGIBLE','REVIEW') AND j.tier IN ('P0','P1','P2','P3') AND "
        "NOT EXISTS (SELECT 1 FROM applications a WHERE a.job_id=j.id)").fetchall()
    official, leads = [], []
    for r in rows:
        ev = json.loads(r["evidence_json"] or "{}")
        c = ev.get("classification", {})
        start = c.get("start_date") or "unspecified"
        if start == "incompatible" or c.get("hard_blockers"):
            continue
        years = c.get("graduation_years") or []
        early = bool(c.get("new_grad_label")) or (grad_year in years if grad_year else False) or \
            c.get("experience") == "junior"
        if not early:
            continue
        signal = "grad_year" if (grad_year and grad_year in years) else \
            "new_grad" if c.get("new_grad_label") else "junior"
        inferred = any(str(x).startswith("role_family_inferred_from_jd") for x in c.get("review_reasons") or [])
        if inferred and not ENGINEERING_TITLE_RX.search(r["title"] or ""):
            continue
        f = of_row(r, now)
        item = {"job_id": r["id"], "tier": r["tier"], "fit": r["fit_score"], "employer": r["employer"],
                "title": r["title"], "country": r["country"], "location": r["location"],
                "freshness": f.bucket, "freshness_basis": f.basis, "published_at":
                    None if r["posted_at_is_first_seen"] else r["posted_at"],
                "start_date": start, "visa": r["visa_status"], "language": r["language_status"],
                "experience": c.get("experience"), "new_grad": bool(c.get("new_grad_label")),
                "graduation_years": years, "signal": signal, "family_from_jd": inferred, "url": r["canonical_apply_url"] or r["source_url"], "source": r["source"],
                "review_reasons": (c.get("review_reasons") or [])[:4],
                "verification": (ev.get("official_verification") or {}).get("status")}
        (leads if is_lead(r["source"], r["canonical_apply_url"] or r["source_url"]) else official).append(item)

    def key(x):
        return (TIER_ORDER.get(x["tier"], 9), SIGNAL_ORDER[x["signal"]], START_ORDER.get(x["start_date"], 3),
                x["family_from_jd"], -(x["fit"] or 0), x["freshness_basis"] != "published", x["job_id"])
    official.sort(key=key)
    leads.sort(key=key)
    return {"generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "official": official[:limit],
            "leads": leads[:limit], "counts": {"official": len(official), "leads": len(leads)}}


def shortlist_markdown(s: dict) -> str:
    L = [f"# 2027 new-grad shortlist ({s['generated_at']})", "",
         f"{s['counts']['official']} official postings and {s['counts']['leads']} aggregator leads pass the filters "
         "(open, tier P0-P3, early-career, start date not incompatible with your confirmed availability (candidate.available_from), not applied).", "",
         "## Official postings (ready to prepare)", "",
         "| # | Tier | Signal | Fit | Company | Title | Country | Freshness | Start date | Sponsorship | Job id |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, x in enumerate(s["official"], 1):
        fresh = x["freshness"] + ("" if x["freshness_basis"] == "published" else f" ({x['freshness_basis']})")
        sig = x["signal"] + (" (family from JD)" if x["family_from_jd"] else "")
        L.append(f"| {i} | {x['tier']} | {sig} | {x['fit']:.0f} | {x['employer']} | {x['title']} | {x['country']} | {fresh} | "
                 f"{x['start_date']} | {x['visa']} | `{x['job_id']}` |")
    L += ["", "## Aggregator leads (official posting needed before preparation)", ""]
    for x in s["leads"][:25]:
        L.append(f"- {x['tier']} {x['employer']} — {x['title']} ({x['country']}, {x['freshness']}) {x['url']}")
    return "\n".join(L) + "\n"


# posted within 1 hour, then 24 hours, then 3, 7, 14 days, then older (stated publication times only)
FRESH_GROUP = {"<1h": 0, "1-6h": 1, "6-24h": 1, "1-3d": 2, "3-7d": 3, "7-14d": 4}


CLEARANCE_RX = re.compile(r"security clearance|\b(sc|dv|ts/sci|top secret) clearance|(obtain|hold|eligib\w*)[^.]{0,40}"
                          r"clearance|baseline personnel security standard", re.I)


# an employer that explicitly limits how many roles one candidate may apply to
APPLICATION_LIMIT_RX = re.compile(r"(only|just) (apply|submit an application) (to|for) (one|a single|1)\b|"
                                  r"apply (to|for) (no more than|a maximum of|at most|up to) (one|two|three|\d)\b|"
                                  r"(one|a single) application per (candidate|person|applicant|season|cycle)|"
                                  r"(only|will only) (consider|review|accept) (one|your first) application", re.I)


def pilot_exclusions(repo: Repo, s: dict) -> dict[str, str]:
    """Shortlisted jobs that should not be prepared, with the reason. Deduplication is by requisition: a job
    whose requisition / ATS key / duplicate group already has an active or submitted application is excluded,
    but other roles at the same employer stay eligible unless the posting explicitly limits applications per
    candidate. Security-clearance requirements are excluded (eligibility the classifier does not decide)."""
    # a job dropped or closed before anything was submitted is not an application
    act = "a.submitted_at IS NOT NULL OR a.status NOT IN ('WITHDRAWN','CLOSED','BLOCKED')"
    rows = repo.conn.execute(f"SELECT j.id, j.employer_norm, j.requisition_id, j.ats_key, j.possible_duplicate_of "
                             f"FROM applications a JOIN jobs j ON j.id=a.job_id WHERE {act}").fetchall()
    applied_emp = {r["employer_norm"] for r in rows}
    reqs = {(r["employer_norm"], str(r["requisition_id"]).strip().lower()) for r in rows if r["requisition_id"]}
    keys = {r["ats_key"] for r in rows if r["ats_key"]}
    ids = {r["id"] for r in rows} | {r["possible_duplicate_of"] for r in rows if r["possible_duplicate_of"]}
    out = {}
    for x in s["official"]:
        r = repo.conn.execute("SELECT employer_norm, requisition_id, ats_key, possible_duplicate_of, jd_text "
                              "FROM jobs WHERE id=?", (x["job_id"],)).fetchone()
        if r is None:
            continue
        req = (r["employer_norm"], str(r["requisition_id"]).strip().lower()) if r["requisition_id"] else None
        if (req and req in reqs) or (r["ats_key"] and r["ats_key"] in keys) or r["possible_duplicate_of"] in ids:
            out[x["job_id"]] = "same requisition already applied to"
        elif r["employer_norm"] in applied_emp and APPLICATION_LIMIT_RX.search(r["jd_text"] or ""):
            out[x["job_id"]] = "employer limits applications per candidate and already has one"
        elif CLEARANCE_RX.search(r["jd_text"] or ""):
            out[x["job_id"]] = "security clearance required (you decide eligibility)"
    return out


def pilot_pick(s: dict, n: int = 3, us_share: float = 0.60, exclude: dict[str, str] | None = None) -> list[dict]:
    """The next pilot's candidates from a shortlist: freshest first (a STATED publication time within 1 h, then
    within 24 h; first-seen times never count as fresh), then the shortlist's own order (tier, early-career signal,
    start date, fit). The daily US / international split is kept as closely as n allows (3 -> 2 US + 1 abroad);
    a pool without enough jobs is filled from the other. Only official postings (leads cannot be prepared)."""
    pos = {x["job_id"]: i for i, x in enumerate(s["official"])}
    exclude = exclude or {}
    s = {**s, "official": [x for x in s["official"] if x["job_id"] not in exclude]}

    def key(x):
        fresh = FRESH_GROUP.get(x["freshness"], 5) if x["freshness_basis"] == "published" else 5
        return (fresh, pos[x["job_id"]])
    ranked = sorted(s["official"], key=key)
    want_us = round(n * us_share)
    us = [x for x in ranked if x["country"] == "US"][:want_us]
    intl = [x for x in ranked if x["country"] != "US"][:n - len(us)]
    picked = us + intl
    if len(picked) < n:                                  # one pool is short: fill from the other
        picked += [x for x in ranked if x not in picked][:n - len(picked)]
    return sorted(picked, key=key)


def pilot_markdown(picks: list[dict], generated_at: str, excluded: dict[str, str] | None = None,
                   names: dict[str, str] | None = None) -> str:
    L = [f"# Next pilot candidates ({generated_at})", "",
         "Freshest first (stated publication within 1 h, then within 24 h), then tier and fit; about 60% US / 40% "
         "international. Every job passed the shortlist filters (open, P0-P3, early-career, sponsorship/language/"
         "experience rules, start date not incompatible with your confirmed availability (candidate.available_from), never applied). Nothing is prepared or "
         "opened until you approve it.", "",
         "| # | Company | Title | Country | Posted | Tier | Fit | Sponsorship | Language | Start date | Job id |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, x in enumerate(picks, 1):
        posted = x["freshness"] + ("" if x["freshness_basis"] == "published" else f" ({x['freshness_basis']})")
        L.append(f"| {i} | {x['employer']} | {x['title']} | {x['country']} | {posted} | {x['tier']} | "
                 f"{x['fit']:.0f} | {x['visa']} | {x['language']} | {x['start_date']} | `{x['job_id']}` |")
    L += ["", "Links:"] + [f"- `{x['job_id']}`: {x['url']}" for x in picks]
    if excluded:
        L += ["", "Not offered (shortlisted, but):"] + [f"- `{j}` {(names or {}).get(j, '')}: {why}"
                                                      for j, why in excluded.items()]
    return "\n".join(L) + "\n"

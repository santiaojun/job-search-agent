"""Ranking of researched startups for outreach (pure functions, no network, no DB).

Weights (out of 100): technical alignment 30, early-career fit 20, company credibility 15, verified professional
contact 15, sponsorship/location compatibility 10, start-date compatibility 10; recency only 5. Hard exclusions
(no sponsorship / US person only, closed, shared inbox, job-seeker post, no engineering role, text aimed at
automated tools) always win over the score.

The candidate side of "alignment" is the user's confirmed pitch areas (answers.yaml outreach.pitch): AI agents,
full-stack, backend, distributed systems, practical AI products and automation. Nothing here invents a fact about
a company: every reason cites text from the company's own post or page.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

# area label (the user's own words) -> (company-side pattern, weight)
AREAS: dict[str, tuple[re.Pattern, int]] = {
    "AI agents": (re.compile(r"\b(ai|llms?|agents?|agentic|genai|generative|machine learning|ml|"
                                              r"language models?|inference)\b", re.I), 12),
    "backend engineering": (re.compile(r"\b(back[- ]?end|apis?|services|databases?|postgres|python|go(lang)?|rust|"
                                       r"java|node)\b", re.I), 7),
    "distributed systems": (re.compile(r"\b(distributed|infra(structure)?|scal(e|ing|able)|pipelines?|cloud|"
                                       r"kubernetes|platform|reliab(le|ility)|sre)\b", re.I), 5),
    "full-stack development": (re.compile(r"\b(full[- ]?stack|front[- ]?end|react|typescript|web app|next\.?js)\b",
                                          re.I), 4),
    "reliable automation": (re.compile(r"\b(automat(e|ion|ing)|workflows?|developer tools?|devtools?|tooling)\b",
                                       re.I), 2),
}
EARLY_RX = re.compile(r"new grad|junior|entry[- ]level|early[- ]career|graduate|all levels|any level|"
                      r"junior\s*[-–]\s*\w+|interns?hip", re.I)
SENIOR_RX = re.compile(r"\b(senior|sr\.?|staff|principal|head of|leads?|director|vp|cto|\d+\+ years)\b", re.I)
OFF_TARGET_RX = re.compile(r"\b(sysadmin|system administrator|it support|help ?desk|technician|drifttekniker)\b", re.I)
FOUNDING_RX = re.compile(r"\bfounding\b", re.I)
VISA_OK_RX = re.compile(r"(sponsor(s|ing)? (visas?|h-?1b)|visa sponsorship (is )?(available|provided|offered|ok)|"
                        r"we (can )?sponsor|h-?1b (sponsorship )?(available|ok|welcome)|visa: yes)", re.I)
_US_ABBR = re.compile(r"\b(US|USA|U\.S\.|NYC|SF|LA|MA|CA|NY|WA|TX)\b")          # case-sensitive: not "us"
_US_NAMES = re.compile(r"\b(united states|new york|san francisco|bay area|boston|seattle|austin|los angeles|"
                       r"chicago|denver|miami|fort lauderdale|watertown|las vegas)\b", re.I)
_NON_US_ABBR = re.compile(r"\b(EU|UK)\b")
_NON_US_NAMES = re.compile(r"\b(europe|london|berlin|barcelona|paris|amsterdam|stockholm|sweden|uppsala|yerevan|"
                           r"armenia|nigeria|abuja|india|canada|toronto|germany|spain|netherlands)\b", re.I)
IMMEDIATE_RX = re.compile(r"\b(asap|immediate(ly)? start|start immediately|urgent(ly)?)\b", re.I)
NOT_FULLTIME_RX = re.compile(r"\b(part[- ]time|contract(or)?|freelance|fractional|temporary|3\+? days/week)\b", re.I)
SENIOR_TEXT_RX = re.compile(r"\b(mid[- ]level and senior|senior[- ]level|\d{1,2}\+ years|at least \d{1,2} years)\b", re.I)
_ROLE_LINE_RX = re.compile(r"\b(engineer|developer|swe)\b", re.I)
EXPLORATORY_SOURCES = ("show_hn", "product_hunt")       # launches: no hiring post, so never "hiring"
FUNDING_RX = re.compile(r"\b(seed|series [a-d]|yc [swf]\d\d|y ?combinator|backed by|raised|funded)\b", re.I)


def alignment(text: str) -> tuple[int, list[str], list[str]]:
    """(score 0-30, the user's matching areas, the company's own words that matched)."""
    score, areas, words = 0, [], []
    for area, (rx, w) in AREAS.items():
        hits = list(dict.fromkeys(m.group(0).lower() for m in rx.finditer(text or "")))
        if hits:
            score += w
            areas.append(area)
            words += hits[:2]
    return min(30, score), areas, words[:6]


def location_fit(text: str) -> str:
    us = bool(_US_ABBR.search(text) or _US_NAMES.search(text))
    non = bool(_NON_US_ABBR.search(text) or _NON_US_NAMES.search(text))
    return "us" if us and not non else "mixed" if us and non else "non_us" if non else "unknown"


def _days_old(posted_at: str | None, now: datetime) -> float | None:
    try:
        t = datetime.fromisoformat(str(posted_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (now - t).total_seconds() / 86400


def rank(cand: dict, assessed: dict, *, source: str, now: datetime | None = None,
         availability: str = "") -> dict:          # from candidate.available_from (caller)
    """Score one researched company. ``cand``: the source record (post text, headline, urls, flags);
    ``assessed``: research.assess() output (site, email, exclusions). Returns components, total, reasons."""
    now = now or datetime.now(timezone.utc)
    head, text = cand.get("headline") or "", cand.get("text") or ""
    focus = head + "\n" + text[:1500]
    excluded = list(assessed.get("excluded") or [])
    if NOT_FULLTIME_RX.search(head) and not re.search(r"full[- ]time", head, re.I):
        excluded.append("not a full-time role")
    comp: dict[str, int] = {}
    reasons: list[str] = []
    verify: list[str] = []

    comp["alignment"], areas, words = alignment(focus)
    if OFF_TARGET_RX.search(head):                         # e.g. a sysadmin role: not the user's target work
        comp["alignment"] -= 10
        verify.append("the role is operations / sysadmin rather than software engineering")
    if areas:
        reasons.append(f"Technical alignment: your {', '.join(areas[:3])} experience matches their "
                       f"{', '.join(words[:4])} work")

    early = bool(EARLY_RX.search(focus)) or bool(cand.get("early_career"))
    roles = [ln for ln in text[:2500].split("\n") if _ROLE_LINE_RX.search(ln)]
    all_senior_roles = bool(roles) and all(SENIOR_RX.search(ln) for ln in roles)
    senior = (bool(SENIOR_RX.search(head)) or bool(SENIOR_TEXT_RX.search(text[:800])) or all_senior_roles) \
        and not early
    if early:
        comp["early_career"] = 20
        reasons.append("Early-career fit: the post welcomes new-grad / junior / all levels")
    elif senior:
        comp["early_career"] = -10                    # senior-only roles: a poor fit for an early-career start
        verify.append("the roles named are senior: ask about early-career openings")
    elif FOUNDING_RX.search(head):
        comp["early_career"] = 6
        verify.append("founding roles usually expect experience")
    else:
        comp["early_career"] = 10

    cred = 0
    if assessed.get("site_ok"):
        cred += 5
    if assessed.get("name_on_site"):
        cred += 4
    if FUNDING_RX.search(focus):
        cred += 3
        reasons.append("Credible: funding / accelerator mentioned in the company's own post")
    if assessed.get("job_urls"):
        cred += 3
    comp["credibility"] = min(15, cred)
    if not assessed.get("site_ok"):
        verify.append("company website not confirmed reachable")

    contact = 10 if assessed.get("email_on_source") else 0
    if cand.get("contact_name"):
        contact += 3
    if re.search(r"founder|ceo|cto", cand.get("contact_role") or "", re.I):
        contact += 2
    comp["contact"] = contact

    if VISA_OK_RX.search(focus):
        comp["sponsorship"], sponsorship = 10, "Stated: the company's post mentions visa sponsorship"
        reasons.append("Sponsorship: the post says they sponsor visas")
    else:
        loc = location_fit(focus)
        comp["sponsorship"] = {"us": 6, "mixed": 5, "unknown": 4, "non_us": 1}[loc]
        sponsorship = "Unknown (not stated)"
        if loc == "non_us":
            verify.append("role is outside the US: check work authorization there")

    if re.search(r"\b2027\b", focus) or early:
        comp["start_date"], start = 10, f"Likely compatible ({availability} start; the post mentions 2027 or new grads)"
    elif IMMEDIATE_RX.search(focus):
        comp["start_date"], start = 2, f"Post asks for an immediate start; {availability} may not fit"
        verify.append("they want someone to start soon")
    else:
        comp["start_date"], start = 6, f"Not stated; mention the {availability} start"

    days = _days_old(cand.get("posted_at"), now)
    comp["recency"] = 5 if days is not None and days <= 14 else 3 if days is not None and days <= 30 else 1

    total = 0 if excluded else sum(comp.values())
    if not cand.get("contact_name"):
        verify.append("the contact's name is not listed: the greeting stays generic")
    # an HN "Who is hiring?" post is itself a public, dated job posting by the company
    category = ("EXPLORATORY_OUTREACH" if source in EXPLORATORY_SOURCES
                else "ACTIVE_HIRING" if assessed.get("job_urls") or source == "hn" else "HIRING_SIGNALS")
    return {"key": f"{source}:{cand.get('post_id')}", "source": source, "category": category, "score": total,
            "components": comp, "reasons": reasons, "verify": verify, "excluded": excluded,
            "sponsorship": sponsorship, "start_compat": start, "areas": areas, "early": early}


def source_family(source: str) -> str:
    """Hacker News hiring posts and launches count as one source for the diversity rule."""
    return "hn" if source in ("hn", "show_hn", "launch_hn") else source


def diversify(picks: list[dict], ok: list[dict], *, min_sources: int, max_gap: int = 15) -> list[dict]:
    """When the picks come from fewer than ``min_sources`` sources, the best qualified candidate of a missing
    source replaces the weakest pick of a source that has several, but only if it scores within ``max_gap``
    points (diversity never lowers quality much; every candidate already passed min_score and the exclusions)."""
    picks = list(picks)
    for r in ok:
        fams = [source_family(p["source"]) for p in picks]
        if len(set(fams)) >= min_sources:
            break
        if r in picks or source_family(r["source"]) in fams:
            continue
        crowded = [p for p in picks if fams.count(source_family(p["source"])) > 1]
        weakest = min(crowded, key=lambda p: p["score"], default=None)
        if weakest is not None and weakest["score"] - r["score"] <= max_gap:
            picks[picks.index(weakest)] = r
    return picks


def recommend(ranked: list[dict], *, max_n: int = 5, mix: dict[str, int] | None = None, min_score: int = 60,
              skip_keys: set[str] | None = None, min_sources: int = 1) -> list[dict]:
    """Up to ``max_n`` by score: the preferred mix first (2 / 2 / 1), then any remaining slot goes to the best
    remaining candidate of any category. Nothing below ``min_score`` and nothing excluded is ever recommended."""
    mix = mix or {"ACTIVE_HIRING": 2, "HIRING_SIGNALS": 2, "EXPLORATORY_OUTREACH": 1}
    skip = skip_keys or set()
    ok = sorted((r for r in ranked if not r["excluded"] and r["score"] >= min_score and r["key"] not in skip
                 and r.get("company_key") not in skip),
                key=lambda r: (-r["score"], r["key"]))
    picks: list[dict] = []
    for cat, n in mix.items():
        picks += [r for r in ok if r["category"] == cat][:n]
    for r in ok:
        if len(picks) >= max_n:
            break
        if r not in picks:
            picks.append(r)
    # the mix is a preference: a candidate at least 10 points better takes the weakest mix slot
    for r in ok:
        if r in picks:
            continue
        weakest = min(picks, key=lambda p: p["score"], default=None)
        if weakest is None or r["score"] - weakest["score"] < 10:
            break
        picks[picks.index(weakest)] = r
    picks = diversify(picks[:max_n], ok, min_sources=min_sources) if min_sources > 1 else picks[:max_n]
    return sorted(picks, key=lambda r: (list(mix).index(r["category"]) if r["category"] in mix else 9,
                                                 -r["score"]))

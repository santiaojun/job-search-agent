"""Application Answer Bank: deterministic semantic matching of form questions to confirmed answers.

Two layers, both pure Python (no model calls):

1. **Context parsing** for questions whose answer depends on *which* country and *which* moment they ask about.
   Work authorization (current vs at the proposed start), sponsorship (immediate vs future vs "now or in the
   future"), citizenship and residency are distinct intents. The country is read from the question text,
   falling back to the job's country. An answer is never reused for another country, another timing, a
   compound question or a negated wording; those return an ambiguous context and the human answers with no
   hint. Eligibility answers are always given by the human (AGENTS.md); the bank only supplies a reminder.

2. **Bank reuse** for recurring questions worded differently ("What are you looking for in your next role?" vs
   "Describe what you want from your next position"). The user's approved answers live in
   ``profile/answers.yaml`` → ``bank`` with provenance, status, applicable countries, context and the date they
   were last verified. Matching uses normalized tokens and canonical synonyms, with a margin over the
   runner-up, so a near tie is never resolved by guessing. Company-specific questions ("Why {company}?") are
   never reused across employers: they are drafted per job (see ``drafts.py``) and reviewed by the human.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

USABLE = {"user_confirmed", "from_master"}

# ------------------------------------------------------------------ countries named in a question
COUNTRY_WORDS: dict[str, str] = {
    "united states": "US", "u.s.": "US", "usa": "US", "u.s.a": "US", "america": "US", "us": "US",
    "netherlands": "NL", "holland": "NL", "dutch": "NL", "germany": "DE", "german": "DE", "deutschland": "DE",
    "japan": "JP", "japanese": "JP", "ireland": "IE", "irish": "IE", "united kingdom": "UK", "uk": "UK",
    "britain": "UK", "great britain": "UK", "england": "UK", "canada": "CA", "canadian": "CA",
    "australia": "AU", "australian": "AU", "new zealand": "NZ", "china": "CN", "chinese": "CN",
}
# regions that are never mapped to one country (EU right-to-work is not the same as one country's)
REGION_WORDS = re.compile(r"\b(eu|e\.u\.|european union|eea|schengen|emea|europe|apac)\b", re.I)
_COUNTRY_RX = re.compile(r"(?<![\w.])(" + "|".join(sorted((re.escape(w) for w in COUNTRY_WORDS), key=len,
                                                             reverse=True)) + r")(?![\w])", re.I)


def countries_in(text: str) -> set[str]:
    found = set()
    for m in _COUNTRY_RX.finditer(text or ""):
        w = m.group(1).lower()
        if w == "us" and m.group(1) != "US":        # the pronoun "us" ("join us") is not a country
            continue
        if w in ("german", "japanese", "dutch", "chinese", "irish") and re.search(
                rf"\b{w}\b\s+(language|speaker|speaking|proficien|fluen)", text, re.I):
            continue                                # a language, not a country
        found.add(COUNTRY_WORDS[w])
    return found


# ------------------------------------------------------------------ eligibility intents
Intent = Literal["work_auth_current", "work_auth_at_start", "sponsorship_immediate", "sponsorship_future",
                 "sponsorship_now_or_future", "citizenship", "permanent_residency", "residency"]

SPONSOR = re.compile(r"\bsponsor|\bvisa\b|h-?1b|work permit (support|sponsor)|immigration (support|status)", re.I)
AUTH = re.compile(r"(legally )?(authori[sz]ed|eligible|permitted|entitled|right) to work|work authori[sz]ation|"
                  r"employment eligibility|right to work", re.I)
CITIZEN = re.compile(r"\bcitizen(ship)?\b|\bnationality\b|\bnational of\b", re.I)
PERM_RES = re.compile(r"permanent resident|green card|lawful permanent|settled status|indefinite leave", re.I)
RESIDE = re.compile(r"\breside\b|\bresiding\b|\bresident (in|of)\b|currently (live|living|located|based) in|"
                    r"do you live in", re.I)
FUTURE = re.compile(r"\bin the future\b|\bfuture\b|\bat any (point|time)\b|\bnow or later\b|\blater\b", re.I)
NOW = re.compile(r"\bnow\b|\bcurrently\b|\bat (this|the present) time\b|\bimmediate(ly)?\b|\bto begin\b|"
                 r"\bat (the )?(start|outset)\b|\bupon hire\b", re.I)
AT_START = re.compile(r"\b(at|by|on|before) (the )?(start|commencement|beginning)( date)?\b|"
                      r"\bwhen (you|employment) (begin|start)s?\b|\bupon (hire|start)\b|\bstart date\b|"
                      r"\bat the time of (hire|employment)\b", re.I)
NEGATED = re.compile(r"\b(not|never|no longer|without)\b[^?]{0,30}\b(require|need|sponsor)|"
                     r"\bdo(es)? not\b|\bdon'?t\b|\bwon'?t\b", re.I)


@dataclass
class EligibilityContext:
    intent: Intent | None
    country: str | None
    detail_key: str | None          # answers.yaml detail key the hint comes from
    ambiguous: bool = False
    reason: str = ""
    hint: Any = None                # confirmed answer for exactly this country + timing; shown, never typed


def eligibility_context(label: str, job_country: str) -> EligibilityContext:
    t = label or ""
    named = countries_in(t)
    if REGION_WORDS.search(t):
        return EligibilityContext(None, None, None, True, "question names a region (EU/EEA...), not one country")
    if len(named) > 1:
        return EligibilityContext(None, None, None, True, f"question names several countries {sorted(named)}")
    country = next(iter(named)) if named else job_country
    s, a = bool(SPONSOR.search(t)), bool(AUTH.search(t))
    c, pr, rs = bool(CITIZEN.search(t)), bool(PERM_RES.search(t)), bool(RESIDE.search(t))
    hits = sum((s, a, c or pr, rs and not (s or a or c or pr)))
    if hits > 1:
        return EligibilityContext(None, country, None, True, "compound question (several eligibility topics)")
    if s and NEGATED.search(t):
        return EligibilityContext(None, country, None, True, "negated wording; answer it yourself")
    if s:
        fut, now = bool(FUTURE.search(t)), bool(NOW.search(t))
        if fut and now:
            return EligibilityContext("sponsorship_now_or_future", country, "now_or_future")
        if fut:
            return EligibilityContext("sponsorship_future", country, "future")
        if now:
            return EligibilityContext("sponsorship_immediate", country, "immediate")
        return EligibilityContext(None, country, None, True, "sponsorship question without a time frame")
    if a:
        if AT_START.search(t):
            return EligibilityContext("work_auth_at_start", country, "at_start")
        return EligibilityContext("work_auth_current", country, "current")
    if pr:
        return EligibilityContext("permanent_residency", country, "permanent_residency")
    if c:
        return EligibilityContext("citizenship", country, "citizenship")
    if rs:
        return EligibilityContext("residency", country, "residency")
    return EligibilityContext(None, country, None, True, "not an eligibility question")


def _yes(v) -> bool | None:
    s = str(v).strip().lower() if v is not None else ""
    return True if s == "yes" else False if s == "no" else None


def eligibility_hint(data: dict, ctx: EligibilityContext) -> Any:
    """The user's confirmed answer for exactly this country and timing, or None. 'unknown'/'depends' stay as
    they are (shown to the human), and are never turned into yes/no."""
    if ctx.ambiguous or not ctx.intent or not ctx.country:
        return None
    if ctx.intent.startswith("sponsorship"):
        e = (data.get("sponsorship") or {}).get(ctx.country) or {}
    elif ctx.intent.startswith("work_auth"):
        e = (data.get("work_authorization") or {}).get(ctx.country) or {}
    elif ctx.intent == "citizenship":
        e = (data.get("citizenship") or {}).get(ctx.country) or {}
    elif ctx.intent == "permanent_residency":
        e = (data.get("permanent_residency") or {}).get(ctx.country) or {}
    else:
        e = (data.get("residency") or {}).get(ctx.country) or {}
    if not isinstance(e, dict):
        return None
    detail = e.get("detail") or {}
    if ctx.detail_key == "now_or_future" and detail:
        # "now or in the future": yes if either is yes; no only if both are a confirmed no
        a, b = _yes(detail.get("immediate")), _yes(detail.get("future"))
        if a or b:
            return "yes"
        if a is False and b is False:
            return "no"
        return "unknown"
    if ctx.detail_key in detail:
        return detail[ctx.detail_key]
    if e.get("status") in USABLE and e.get("value") not in (None, "") and ctx.detail_key in (
            "now_or_future", "current", "citizenship", "permanent_residency", "residency"):
        return e["value"]
    return None


# ------------------------------------------------------------------ language proficiency questions
LANGUAGES = {"english": "english", "japanese": "japanese", "chinese": "chinese", "mandarin": "chinese",
             "german": "german", "dutch": "dutch", "french": "french", "spanish": "spanish", "korean": "korean"}
_LANG_Q = re.compile(r"\b(proficien\w*|fluen\w*|level|speak|language skills?|command of)\b", re.I)
# the user's level -> the option words that mean the same level (an option list must contain exactly one)
LEVEL_WORDS = {
    "native": ["native", "native speaker", "mother tongue", "bilingual", "native or bilingual"],
    "professional": ["professional", "full professional", "professional working", "fluent", "advanced", "c1"],
    "conversational": ["conversational", "intermediate", "limited working", "elementary proficiency", "b1"],
    "basic": ["basic", "beginner", "elementary", "a1", "a2"],
}


def language_question(label: str) -> str | None:
    t = (label or "").lower()
    if not _LANG_Q.search(t):
        return None
    hits = {v for k, v in LANGUAGES.items() if re.search(rf"\b{k}\b", t)}
    return next(iter(hits)) if len(hits) == 1 else None


def language_option(level: str, options: list[dict]) -> str | None:
    words = LEVEL_WORDS.get((level or "").lower())
    if not words:
        return None
    norm = lambda s: re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s.lower())).strip()
    hits = [o["label"] for o in options if any(re.search(rf"\b{re.escape(w)}\b", norm(o["label"]))
                                               for w in words)]
    return hits[0] if len(hits) == 1 else None


# ------------------------------------------------------------------ bank: recurring free-text/choice answers
STOP = set("a an the of to in on for and or with your you are is do does did be as at by from this that "
           "please any our we us me my i it its if what which how would will can could should tell describe "
           "share briefly explain give provide list about re ve ll most ever have has had was were been "
           "one some an".split())
# canonical synonyms so different wordings of the same question meet on the same tokens
CANON = {
    "position": "role", "job": "role", "opportunity": "role", "opening": "role",
    "looking": "want", "seeking": "want", "hope": "want", "hoping": "want", "wish": "want",
    "interested": "interest", "interests": "interest", "excite": "interest", "excites": "interest",
    "excited": "interest", "motivates": "motivate", "motivation": "motivate", "motivated": "motivate",
    "strengths": "strength", "weaknesses": "weakness", "challenges": "challenge", "challenging": "challenge",
    "difficult": "challenge", "hardest": "challenge", "projects": "project", "proud": "proudest",
    "accomplishment": "achievement", "accomplishments": "achievement", "achievements": "achievement",
    "teammates": "team", "colleagues": "team", "coworkers": "team", "conflicts": "conflict",
    "disagreement": "conflict", "disagreed": "conflict", "failure": "fail", "failed": "fail", "mistake": "fail",
    "next": "next", "career": "career", "goals": "goal", "aspirations": "goal", "plans": "goal",
    "company": "{company}", "organization": "{company}", "organisation": "{company}", "firm": "{company}",
    "employer": "{company}", "here": "{company}",
}
MOTIVATION = re.compile(r"\bwhy\b[^?]{0,60}\b(\{company\}|join|work (for|at|with)|apply|interest)|"
                        r"\b(interest|excite|motivate)\w*\b[^?]{0,40}\{company\}", re.I)


def normalize_question(label: str, employer: str | None = None) -> str:
    t = (label or "").replace("*", " ").lower()
    if employer:
        for form in {employer.lower(), re.sub(r"\b(inc|llc|ltd|gmbh|bv|corp|co)\.?$", "", employer.lower()).strip()}:
            if form:
                t = t.replace(form, " {company} ")
    t = re.sub(r"\(.*?(optional|required|max|characters|words).*?\)", " ", t)
    t = re.sub(r"[^\w{}\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def tokens(norm: str) -> set[str]:
    out = set()
    for w in norm.split():
        if w in STOP or len(w) < 2:
            continue
        w = CANON.get(w, w)
        if w not in ("{company}",) and len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(CANON.get(w, w))
    return out


def is_company_specific(label: str, employer: str | None) -> bool:
    n = normalize_question(label, employer)
    toks = n.split()
    return "{company}" in [CANON.get(w, w) for w in toks] and bool(MOTIVATION.search(
        " ".join(CANON.get(w, w) for w in toks)))


@dataclass
class BankEntry:
    id: str
    questions: list[str]
    value: Any
    status: str = "unconfirmed"
    answer_type: str = "text"                           # text | choice | long_text
    countries: list[str] = field(default_factory=lambda: ["ALL"])
    context: str = "general"                            # general | company:<normalized employer> | role:<family>
    provenance: str = ""
    last_verified: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "BankEntry":
        return cls(id=str(d.get("id")), questions=[str(q) for q in d.get("questions") or []],
                   value=d.get("value"), status=str(d.get("status", "unconfirmed")),
                   answer_type=str(d.get("answer_type", "text")),
                   countries=[str(c).upper() for c in d.get("countries") or ["ALL"]],
                   context=str(d.get("context", "general")), provenance=str(d.get("provenance", "")),
                   last_verified=d.get("last_verified"))

    @property
    def usable(self) -> bool:
        return self.status in USABLE and self.value not in (None, "")

    def applies(self, country: str, employer_norm: str | None) -> bool:
        if "ALL" not in self.countries and country.upper() not in self.countries:
            return False
        if self.context.startswith("company:"):
            return bool(employer_norm) and self.context[8:] == employer_norm
        return True


@dataclass
class BankMatch:
    entry: BankEntry
    score: float
    runner_up: float


MIN_SCORE, MIN_MARGIN = 0.6, 0.15


def employer_key(employer: str | None) -> str | None:
    return re.sub(r"[^a-z0-9]", "", (employer or "").lower()) or None


def match_bank(label: str, entries: list[BankEntry], country: str, employer: str | None = None) -> BankMatch | None:
    """The single approved answer whose questions mean the same as `label`, or None (no guess on near ties)."""
    q = tokens(normalize_question(label, employer))
    if not q:
        return None
    ek = employer_key(employer)
    company_q = "{company}" in q
    scored: list[tuple[float, BankEntry]] = []
    for e in entries:
        if not e.usable or not e.applies(country, ek):
            continue
        if company_q and not e.context.startswith("company:"):
            continue                                # a "why {company}" answer is never reused across employers
        best = 0.0
        for ex in e.questions:
            t = tokens(normalize_question(ex, employer))
            if t:
                best = max(best, len(q & t) / len(q | t))
        scored.append((best, e))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < MIN_SCORE:
        return None
    runner = scored[1][0] if len(scored) > 1 else 0.0
    if scored[0][0] - runner < MIN_MARGIN:
        return None
    return BankMatch(scored[0][1], round(scored[0][0], 3), round(runner, 3))


def load_bank(data: dict) -> list[BankEntry]:
    return [BankEntry.from_dict(d) for d in (data.get("bank") or []) if isinstance(d, dict) and d.get("id")]


# ------------------------------------------------------------------ learning new recurring answers
def pending_from_review(review: dict, employer: str | None, existing: list[BankEntry]) -> list[dict]:
    """Questions the human had to answer on a form that look recurring and are not sensitive: proposed for the
    bank with an EMPTY value. Nothing is saved as confirmed until the user fills it in and accepts it."""
    from job_agent.answers import FormField, classify_field
    out, seen = [], set()
    for row in review.get("fields") or []:
        if row.get("action") not in ("needs_human", "human_at_submit") or row.get("type") == "file":
            continue
        f = FormField("x", "textarea" if row.get("type") == "textarea" else "input", row.get("type") or "text",
                      row.get("label") or "", row.get("name") or "")
        kind, _ = classify_field(f)
        if kind == "sensitive" or not f.label.strip():
            continue
        if is_company_specific(f.label, employer):
            continue                                # drafted per employer, never banked as a general answer
        if match_bank(f.label, existing, "ALL", employer):
            continue
        key = " ".join(sorted(tokens(normalize_question(f.label, employer))))
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({"id": "q-" + re.sub(r"[^a-z0-9]+", "-", normalize_question(f.label, employer))[:48].strip("-"),
                    "questions": [re.sub(r"\s*\*\s*$", "", f.label.strip())], "value": None,
                    "status": "unconfirmed", "answer_type": "long_text" if row.get("type") == "textarea" else "text",
                    "countries": ["ALL"], "context": "general",
                    "provenance": f"asked by a form for job {review.get('job_id', '?')}", "last_verified": None})
    return out


def accept_pending(data: dict, pending: list[dict], today: date | None = None) -> tuple[int, int]:
    """Move filled-in pending entries (value set and `confirm: true`) into the bank as user_confirmed."""
    today = today or date.today()
    bank = data.setdefault("bank", [])
    ids = {b.get("id") for b in bank if isinstance(b, dict)}
    added = skipped = 0
    for p in pending:
        if not p.get("confirm") or p.get("value") in (None, ""):
            skipped += 1
            continue
        e = {k: v for k, v in p.items() if k != "confirm"}
        e.update(status="user_confirmed", last_verified=today.isoformat(),
                 provenance=(e.get("provenance") or "") + f"; confirmed by the user {today.isoformat()}")
        if e["id"] in ids:
            bank[:] = [e if b.get("id") == e["id"] else b for b in bank]
        else:
            bank.append(e)
            ids.add(e["id"])
        added += 1
    return added, skipped

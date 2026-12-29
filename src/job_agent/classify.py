"""Deterministic eligibility classification (PLAN §4 language/visa rules, §7.1 tiers).

Every decision keeps the JD sentence it was based on. Unknown is never the same as "explicitly not met":
unknown sponsorship / language / experience never rejects a job, it only lowers the tier and flags review.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Literal

from job_agent.config import AppConfig
from job_agent.models import JobInput
from job_agent.normalize import country_code
from job_agent.startdate import assess as assess_start

Tier = Literal["P0", "P1", "P2", "P3", "P4"]
LanguageStatus = Literal["not_applicable", "english_sufficient", "local_optional", "local_required", "unknown"]
VisaStatus = Literal["explicit_support", "explicit_no_support", "conditional", "unknown", "not_required"]
ExpBucket = Literal["junior", "stretch", "too_senior", "unknown"]
Verdict = Literal["apply", "stretch", "unknown", "reject"]

# ------------------------------------------------------------------ helpers
_SENT = re.compile(r"(?<=[.!?;\n])\s+|\n+")


# A period after an abbreviation does not end a sentence: "Must be a U.S. Person", "e.g. Python".
_ABBR_END = re.compile(r"(?:\b(?:[A-Z]\.){1,3}|\b(?:e\.g|i\.e|etc|inc|sr|jr|vs|approx|incl|no|min|max)\.)$")
_ABBR_END_CI = re.compile(r"\b(?:e\.g|i\.e|etc|inc|sr|jr|vs|approx|incl)\.$", re.I)


def sentences(text: str) -> list[str]:
    out: list[str] = []
    for s in _SENT.split(text or ""):
        s = (s or "").strip()
        if not s:
            continue
        if out and (_ABBR_END.search(out[-1]) or _ABBR_END_CI.search(out[-1])):
            out[-1] = f"{out[-1]} {s}"
        else:
            out.append(s)
    return out


def _find(patterns: list[re.Pattern], text: str) -> str | None:
    for s in sentences(text):
        for p in patterns:
            if p.search(s):
                return s[:300]
    return None


def _rx(*pats: str) -> list[re.Pattern]:
    return [re.compile(p, re.I) for p in pats]


PREFERRED_CUES = re.compile(r"\b(preferred|nice[- ]to[- ]have|a plus|(?:big|huge|great|strong) plus|is a plus|bonus|ideally|advantage|"
                            r"desirable|optional|helpful|not required|beneficial)\b", re.I)

# ----------------------------------------------------------------- role family
ROLE_FAMILIES: list[tuple[str, re.Pattern, int]] = [
    # (family, title pattern, family weight out of 25; priorities from jobhunter.md, PLAN §1)
    ("ai_product", re.compile(r"\b(ai|ml)\b.*\bproduct engineer|\bproduct engineer\b", re.I), 25),
    ("applied_ai", re.compile(r"\b(applied ai|ai (application|agent|engineer)|llm|genai|agent engineer|"
                              r"ai/ml|ai engineer)\b", re.I), 25),
    ("ml_engineer", re.compile(r"\b(machine learning|ml) engineer", re.I), 20),
    ("fde", re.compile(r"forward[- ]deployed", re.I), 22),
    ("solutions", re.compile(r"\b(solutions?|implementation|customer|sales) engineer|technical solutions", re.I), 22),
    # Design-adjacent software directions (user 2026-12-15). Hardware/EDA/civil "design" and "CAD" titles are
    # excluded by NON_SOFTWARE_DESIGN_RX in role_family().
    ("design_eng", re.compile(r"\b(design (engineer|technologist)|ux engineer|ui engineer|prototyp(er|ing engineer)|"
                              r"design systems? engineer)\b", re.I), 20),
    ("creative_tech", re.compile(r"\b(creative technolog(ist|y)|creative (coder|developer|engineer)|technical artist|"
                                 r"webgl|three\.?js|graphics (engineer|developer|programmer)|rendering engineer|"
                                 r"real[- ]?time 3d|3d (web|graphics|visuali[sz]ation|developer|engineer|software))\b",
                                 re.I), 18),
    ("spatial_cad", re.compile(r"\b(cad|computer[- ]aided design|spatial computing|computational design|"
                               r"geometry (engineer|developer)|ar/vr|xr|augmented reality|virtual reality|"
                               r"mixed reality|bim|digital twin|point cloud|lidar|gis (engineer|developer))\b", re.I),
     18),
    ("full_stack", re.compile(r"full[- ]?stack", re.I), 22),
    ("backend", re.compile(r"\bback[- ]?end\b", re.I), 20),
    ("cloud_devops", re.compile(r"\b(cloud|devops|site reliability|sre|infrastructure)\b", re.I), 18),
    ("platform", re.compile(r"\bplatform engineer", re.I), 18),
    ("qa_sdet", re.compile(r"\b(sdet|qa automation|test automation|quality engineer|software engineer in test)\b",
                           re.I), 12),
    ("swe", re.compile(r"\b(software (engineer|engineering|developer|development engineer)|swe|developer|programmer)\b", re.I),
     20),
]
INTERN_RX = re.compile(r"\b(intern|internship|co-?op|praktikum|werkstudent|working student)\b", re.I)
# Senior / Sr. / Staff / Lead / Principal in the TITLE: hard reject. Only the title counts: "senior" in the company
# description or "work with senior engineers" in the JD never rejects.
SENIOR_TITLE_RX = re.compile(r"\b(senior|sr|snr|staff|principal|lead)\b", re.I)
# Leadership-type titles: not rejected by title alone, but never ranked as a 0-2 year role (demoted to stretch).
LEADERSHIP_TITLE_RX = re.compile(r"\b(director|head of|manager|architect)\b", re.I)
# Both together: titles outside the early-career target (startup lead filters use this).
SENIOR_OR_LEADERSHIP_TITLE_RX = re.compile(rf"{SENIOR_TITLE_RX.pattern}|{LEADERSHIP_TITLE_RX.pattern}", re.I)
# Level III and above in a title ("Engineer III", "SWE 3", "L5", employers' typo "lll"): senior, never 0-2 years
SENIOR_LEVEL_RX = re.compile(r"\b(?:III|IV|lll|(?i:level)\s*[3-9]|L[5-9]|(?i:engineer|developer|swe|sde)\s+[3-9])\b")
# Non-technical business roles (user 2026-12-17): never targeted, even with a "New Grad" label. A title that is
# clearly technical (Sales Engineer, Solutions Engineer, Solutions Architect, FDE ...) is kept.
NON_TECH_TITLE_RX = re.compile(
    r"\b(sales development|business development|sdr|bdr|account (executive|manager|director|representative)|"
    r"sales (representative|associate|executive|manager|specialist|consultant|lead)|inside sales|"
    r"recruit(er|ing|ment)|talent (acquisition|partner)|marketing|growth marketer|customer success (manager|"
    r"associate|specialist)|partnerships?|people (partner|operations)|human resources|\bhr\b|finance|accountant|"
    r"legal|paralegal|counsel|office manager|executive assistant|operations (associate|analyst|manager))\b", re.I)
TECH_TITLE_RX = re.compile(r"\b(engineer(ing)?|developer|programmer|software|swe|sde|sre|devops|architect|"
                           r"scientist|machine learning|\bml\b|\bai\b|data|cloud|infrastructure|technolog(ist|y))\b",
                           re.I)


# management / leadership trainee schemes are business tracks even when the title names a technology area
# ("Junior Managers Program (Trainee) - ... in Sales Industrial Technology")
MANAGEMENT_PROGRAM_RX = re.compile(r"\b(?:junior )?managers? (?:program(?:me)?|trainee)|leadership (?:journey|"
                                   r"program(?:me)?|development program(?:me)?)|management (?:trainee|program(?:me)?)\b",
                                   re.I)


def non_technical(title: str) -> bool:
    if MANAGEMENT_PROGRAM_RX.search(title or ""):
        return True
    return bool(NON_TECH_TITLE_RX.search(title or "")) and not TECH_TITLE_RX.search(title or "")
# Early-career signals in a *title* (PLAN §7.1: an explicit New Grad label is junior evidence).
NEW_GRAD_RX = re.compile(
    r"\b(new[- ]?grad(uate)?s?|university (grad(uate)?|hire)s?|recent grad(uate)?s?|college grad(uate)?s?|"
    r"graduate (programme|program|scheme|software|engineer(ing)?|developer|role|track|hire|trainee)|"
    r"grad(uate)? engineer|entry[- ]level|early[- ]?(career|talent|in career)|emerging talent|junior|jr\.?|"
    r"campus|class of 20\d\d|20\d\d (new )?grad(uate)?s?|grad(uate)? 20\d\d|"
    r"(software|ai|ml|machine learning|backend|back[- ]end|full[- ]?stack|frontend|cloud|data|platform|solutions?|"
    r"devops|infrastructure|systems|application|product|forward[- ]deployed)?\s*(engineer|developer|swe|sde)\s*(i|1)\b|"
    r"(swe|sde) ?(i|1)\b|level (1|i)\b|l1 engineer|associate (software |ai |ml |machine learning |backend |"
    r"full[- ]?stack |cloud |solutions? |data |platform |application |product )?(engineer|developer)|"
    r"absolvent(en|in)?|berufseinsteiger(in)?|einsteiger(in)?|starter|afgestudeerde?)\b|新卒|未経験", re.I)
# In JD bodies only unambiguous programme language counts: "mentor junior engineers" or "campus" in a
# mid-level JD must not turn it into a 0-2 year role.
NEW_GRAD_JD_RX = re.compile(
    r"\b(new[- ]?grad(uate)?s?( (role|position|program(me)?|hire))?|university grad(uate)? (role|position|program(me)?)|"
    r"(recent|upcoming) (college |university )?grad(uate)?s? (are|is) (welcome|encouraged)|"
    r"graduat(e|ing) (in|by|between) (20\d\d|(winter|spring|summer|fall|december|may|june) 20\d\d)|"
    r"class of 20\d\d|early[- ]career (program(me)?|role|position|engineer)|entry[- ]level (role|position)|"
    r"graduate (programme|program|scheme))\b|新卒", re.I)



# "Design"/"CAD" titles that are not software roles: chip design, EDA CAD, mechanical/civil/structural design.
NON_SOFTWARE_DESIGN_RX = re.compile(
    r"\b(physical|asic|rtl|fpga|soc|silicon|analog|mixed[- ]signal|circuit|layout|mechanical|electrical|hardware|"
    r"pcb|rf|power|verification|structural|structures?|stress|civil|optical|packaging|chip|ic|vlsi|eda|mep|hvac|"
    r"piping|tooling|aerospace|airframe|launch|propulsion|thermal|manufacturing|composites?)\b", re.I)
DESIGN_FAMILIES = {"design_eng", "creative_tech", "spatial_cad"}


def role_family(title: str) -> tuple[str | None, int]:
    hardware = bool(NON_SOFTWARE_DESIGN_RX.search(title or ""))
    for fam, rx, w in ROLE_FAMILIES:
        if fam in DESIGN_FAMILIES and hardware:
            continue
        if rx.search(title):
            return fam, w
    return None, 0


# ------------------------------------------------------------------ experience
_NUM = r"(\d{1,2})"
EXP_RANGE = re.compile(_NUM + r"\s*(?:-|–|to)\s*" + _NUM + r"\s*\+?\s*(?:years?|yrs?)", re.I)
EXP_PLUS = re.compile(_NUM + r"\s*\+\s*(?:years?|yrs?)", re.I)
EXP_MIN = re.compile(r"\b(?:minimum(?: of)?|at least|min\.?)\s*" + _NUM + r"\s*(?:years?|yrs?)", re.I)
EXP_OF = re.compile(_NUM + r"\s*(?:years?|yrs?)['’]?(?:\s+of)?(?:\s+[\w/-]+){0,4}?\s+experience", re.I)
EXP_REQUIRED_AFTER = re.compile(_NUM + r"\s*\+?\s*(?:years?|yrs?)['’]?(?:\s+of\s+\w+)?\s+(?:is\s+|are\s+)?"
                                r"(?:required|needed|necessary|mandatory)", re.I)
# Section headings scope the lines below them ("Preferred qualifications:" ... until the next heading).
HEAD_PREF = re.compile(r"^\W*(?:preferred|nice[- ]to[- ]haves?|bonus(?: points)?|pluses|desired|desirable|"
                       r"good to have|extra credit|ideally)\b[^.!?]{0,60}$", re.I)
HEAD_REQ = re.compile(r"^\W*(?:minimum|basic|required|requirements|must[- ]haves?|qualifications|what you(?:'ll| will)? "
                      r"need|who you are|about you|you have|what we(?:'re| are) looking for)\b[^.!?]{0,60}$", re.I)
EXP_OR_MORE = re.compile(_NUM + r"\s*(?:or more|and above)\s*(?:years?|yrs?)", re.I)
# a structured field: "Required experience: 2 years" (board JSON-LD / page field), "Experience: 3+ years"
EXP_FIELD = re.compile(r"\bexperience\s*:\s*" + _NUM + r"\s*\+?\s*(?:years?|yrs?)\b", re.I)
_HAS_YEARS = re.compile(r"\d\s*\+?\s*(?:years?|yrs?)\b", re.I)


@dataclass
class ExperienceFinding:
    min_years: int
    max_years: int | None
    required: bool
    evidence: str


def _scoped_sentences(text: str):
    """(sentence, in_preferred_section) pairs. A short heading line such as "Preferred qualifications:" makes
    the lines below it preferred until a requirements heading appears (review CR-06)."""
    in_pref = False
    for line in re.split(r"\n+", text or ""):
        line = line.strip()
        if not line:
            continue
        if len(line.split()) <= 8 and not _HAS_YEARS.search(line):     # "Required experience: 2 years" is data
            if HEAD_PREF.match(line):
                in_pref = True
                continue
            if HEAD_REQ.match(line):
                in_pref = False
                continue
        for s in sentences(line):
            yield s, in_pref


def experience_findings(text: str) -> list[ExperienceFinding]:
    out: list[ExperienceFinding] = []
    for s, in_pref in _scoped_sentences(text):
        req = not in_pref and not PREFERRED_CUES.search(s)
        seen = set()
        for m in EXP_RANGE.finditer(s):
            a, b = int(m.group(1)), int(m.group(2))
            if a <= b <= 30:
                out.append(ExperienceFinding(a, b, req, s[:300]))
                seen.add(m.span())
        for rx in (EXP_FIELD, EXP_PLUS, EXP_MIN, EXP_OR_MORE, EXP_OF, EXP_REQUIRED_AFTER):
            for m in rx.finditer(s):
                if any(st <= m.start() < en for st, en in seen):
                    continue
                n = int(m.group(1))
                if n <= 30:
                    out.append(ExperienceFinding(n, None, req, s[:300]))
                    seen.add(m.span())
    return out


# Freelance / ZZP / contractor engagements (user rule 2026-12-26): rejected when the title says so or the posting's
# contract-type field does ("Employment type: Contractor", "Dienstverband: ZZP"). "Contractor" elsewhere in a JD
# ("government contractor", "work with contractors") is not a contract type.
NOT_EMPLOYEE_RX = re.compile(r"\b(freelanc\w*|zzp(?:'?er)?|freiberuf\w*|contractors?)\b", re.I)
CONTRACT_TYPE_RX = re.compile(
    r"\b(?:employment|contract|job|engagement|position|work|hiring) ?type|type of (?:contract|employment)|"
    r"commitment|dienstverband|contractvorm|vertragsart|anstellungsart|beschäftigungsart|arbeitsverhältnis", re.I)


def contract_type_blocker(title: str, jd: str) -> str | None:
    """Evidence that the role is freelance / ZZP / contractor work, else None."""
    if (m := NOT_EMPLOYEE_RX.search(title or "")):
        return f"title: {m.group(0)!r}"
    for line in (jd or "").splitlines():
        lab = CONTRACT_TYPE_RX.search(line)
        if lab and (m := re.match(r"\s*[:\-–]\s*(.{0,80})", line[lab.end():])) and NOT_EMPLOYEE_RX.search(m.group(1)):
            return f"contract type: {line.strip()[:120]!r}"
    return None


# ------------------------------------------------------------------ visa / work authorization
CITIZEN_ONLY = _rx(r"\bmust be an? (\(?i\)\s*)?(u\.?s\.?|us|american|eu|japanese|german|dutch) (citizen|national)",
                   r"\b(u\.?s\.?|us) citizenship (is )?required", r"\bcitizens? only\b",
                   r"\b(active|current|top secret|ts/sci|secret) (security )?clearance (is )?required",
                   r"\brequires? (an? )?(active )?security clearance", r"\bgreen card holders? only",
                   r"\bmust (be|hold) (a )?(u\.?s\.? )?(permanent resident|green card)",
                   # export-control / "U.S. person" rules (ITAR/EAR) and clearance eligibility (pilot review find)
                   r"\bmust be an? (u\.?s\.?|us) persons?\b", r"\b(u\.?s\.?|us) persons? (status )?(is )?required",
                   r"\b(itar|ear)[- ](controlled|regulated|compliance)\b.{0,80}\b(u\.?s\.?|us) person",
                   r"\bclearance (eligibility )?(is )?(required|needed|mandatory)\b",
                   r"\bclearance\s*:\s*(an? )?(active|current) (ts/sci|top secret|secret)\b",
                   r"\b(active|current) ts/sci\b", r"\b(ci|full[- ]scope|lifestyle) poly(graph)?\b",
                   r"\beligib\w+ for (an? )?(active )?(top secret|ts/sci|secret) clearance (is )?(required|needed)",
                   # 2026-12-16 (Accenture Federal miss): "must have an active Top Secret level clearance", US
                   # citizenship / permanent residency phrasings
                   r"\bmust (have|hold|possess|maintain) (an? )?(active|current) (u\.?s\.? )?(government )?"
                   r"(top secret|ts/sci|ts|secret|security|public trust)( level)? (security )?clearance",
                   r"\b(active|current) (top secret|secret)( level)? (security )?clearance (is )?(required|needed|mandatory)",
                   r"\brequires? (u\.?s\.?|us) citizenship", r"\b(u\.?s\.?|us) citizens? only\b",
                   r"\bonly (u\.?s\.?|us) citizens\b",
                   r"\b(u\.?s\.? )?(permanent residen(cy|ce|t status)|green card) (is )?(required|mandatory)\b",
                   # any country (user rule 2026-12-26): "Citizenship required", "Australian citizenship is
                   # required" ("no citizenship required" is a negation: see NEGATED_REQUIREMENT)
                   r"\bcitizenship (is )?(required|mandatory)\b")
# "able to obtain/hold a clearance" without a requirement cue: a human decides (never a silent pass or reject)
CLEARANCE_OBTAIN = _rx(r"\b(obtain|maintain|hold|have|possess) (and (hold|maintain) )?(an? )?(active )?(u\.?s\.? )?(government )?"
                       r"(top secret|ts/sci|secret|security) (security )?clearance")
NO_SPONSOR = _rx(r"\b(will not|won't|unable to|cannot|can't|do not|does not|don't|not able to|are not able to|"
                 r"is not able to|not in a position to)\s+(?:currently\s+)?(?:be able to\s+)?"
                 r"(?:(?:provide|offer|support)\s+(?:any\s+)?(?:visa\s+|immigration\s+|employment\s+|work\s+)?)?"
                 r"sponsor(?:ship|s|ing)?\b",
                 r"\bno (visa |immigration )?sponsorship\b", r"\bsponsorship (is )?not (available|provided|offered)",
                 r"\bwithout (the need for )?(current or future |future )?(visa |employer )?sponsorship\b",
                 r"\bnot eligible for (visa )?sponsorship",
                 # "work authorization that does not now or in the future require sponsorship" (2026-12-16)
                 r"\b(does|do|will) not,? (now or in the future|now or at any (point|time) in the future|"
                 r"currently or in the future|now or later),? require (the )?(sponsorship|(visa|employer|employment|"
                 r"immigration) sponsorship)",
                 r"\bwithout (requiring|needing) (current or future |future )?(visa |employer |employment )?sponsorship",
                 r"\b(are|is) not (currently )?sponsoring\b")
# Federal government / defense / government-consulting work: extra eligibility checks (2026-12-16). Judged from the
# posting itself (employer name, source, JD), never the whole company: its commercial roles are checked normally.
FEDERAL_CONTEXT = _rx(r"\bfederal (government|agenc\w*|civilian|clients?|customers?|services)\b",
                      r"\b(u\.?s\.?|us) government\b", r"\bdepartment of (defense|homeland security|energy|war)\b",
                      r"\bdod\b", r"\bdefense (contractor|industry|and intelligence|& intelligence|clients?|programs?)\b",
                      r"\bnational security\b", r"\bintelligence community\b", r"\bgov ?cloud\b",
                      r"\bgovernment (clients?|customers?|consulting|contracts?|agenc\w*|programs?)\b")
FEDERAL_EXTRA = _rx(r"\bpublic trust\b", r"\bpolygraph\b", r"\b(u\.?s\.?|us) citizenship\b",
                    r"\bclearance requirements?\b(?!\s*[:\-]?\s*(none|n/a|not required|no clearance))",
                    r"\b(active|current|interim|final) (top secret|ts/sci|ts|secret)\b")
CONDITIONAL = _rx(r"\bsponsorship (may|might|could) be (considered|available|provided|possible)",
                  r"\bcase[- ]by[- ]case\b.*sponsor|sponsor.*\bcase[- ]by[- ]case\b",
                  r"\bsponsor\w* .*\b(exceptional|in some cases|where possible|for some roles|depending)\b",
                  r"\bmay (be able to )?sponsor\b", r"\bpossible (visa )?sponsorship\b")
SUPPORT = _rx(r"\b(we|will|can|do|does|happy to|able to)\s+(?:provide\s+|offer\s+)?sponsor(s|ship)?\b",
              r"\b(visa|immigration) (sponsorship|support) (is )?(available|provided|offered|included)\b",
              r"\bsponsor(s|ing)? (work )?visas?\b", r"\b(eu )?blue card\b.*(available|support|sponsor)",
              r"\b(offer|provide)s? (full )?(visa|relocation and visa|immigration) (support|sponsorship)\b",
              r"\bvisa sponsorship (and relocation )?(available|provided|offered)\b",
              r"\bh-?1b sponsorship (is )?(available|provided|offered)\b")
FROM_ABROAD = _rx(r"\bapply from abroad\b", r"\b(overseas|international|foreign) (applicants|candidates) "
                  r"(are )?(welcome|considered|encouraged)", r"\brelocation (support|assistance|package)\b",
                  r"\bopen to (international|overseas) candidates")
RESIDENTS_ONLY = _rx(r"\b(japan|eu|uk|us|local|canadian|irish|german|dutch) residents only\b",
                     r"\bmust (currently )?(reside|live|be based|be located) in\b",
                     r"\bmust (already )?(have|hold) (the )?(right|authorization|permission) to work\b",
                     r"\bonly (consider|accept) (candidates|applicants) (who are )?(already )?(based|located|eligible)")


@dataclass
class VisaFinding:
    status: VisaStatus
    evidence: str | None
    citizen_only: str | None
    apply_from_abroad: bool | None
    residency_required: str | None


# "No security clearance required", "without citizenship requirements": the sentence negates the requirement
NEGATED_REQUIREMENT = re.compile(r"\b(no|without)\b[^.;]{0,40}\b(clearance|citizenship|citizen|green card|"
                                 r"permanent residen\w*)\b[^.;]{0,20}\b(required|requirements?|needed|necessary)\b",
                                 re.I)


def _find_required(patterns: list[re.Pattern], text: str) -> str | None:
    """Like _find, but a sentence that also says preferred/beneficial/not required is not a requirement."""
    for s in sentences(text):
        if PREFERRED_CUES.search(s) or NEGATED_REQUIREMENT.search(s):
            continue
        for p in patterns:
            if p.search(s):
                return s[:300]
    return None


def classify_visa(text: str, country: str, authorized_countries: list[str]) -> VisaFinding:
    cit = _find_required(CITIZEN_ONLY, text)
    abroad = True if _find(FROM_ABROAD, text) else None
    resid = _find(RESIDENTS_ONLY, text)
    if resid:
        abroad = False
    if country in authorized_countries:
        return VisaFinding("not_required", None, cit, abroad, resid)
    no = _find(NO_SPONSOR, text)
    if no:
        return VisaFinding("explicit_no_support", no, cit, abroad, resid)
    cond = _find(CONDITIONAL, text)
    if cond:
        return VisaFinding("conditional", cond, cit, abroad, resid)
    sup = _find(SUPPORT, text)
    if sup:
        return VisaFinding("explicit_support", sup, cit, abroad, resid)
    return VisaFinding("unknown", None, cit, abroad, resid)


# ------------------------------------------------------------------ language
LOCAL_LANGUAGES = {
    "DE": ["german", "deutsch"], "NL": ["dutch", "nederlands"], "JP": ["japanese", "日本語", "nihongo"],
    "CN": ["chinese", "mandarin", "中文", "普通话"], "CA": ["french"],
}
_LEVEL = r"(?:very good|fluent|fluency|native|business[- ]level|business|professional|proficient|proficiency|advanced|" \
         r"working knowledge of|excellent|strong|written and spoken|spoken and written|jlpt|n1|n2|b2|c1|c2)"


# A confirmed "conversational" level satisfies only requirements that ask for no more than that.
_CONVERSATIONAL_ONLY = re.compile(r"\b(conversational|basic|daily conversation|everyday)\b|日常会話", re.I)
_HIGH_LEVEL = re.compile(r"\b(fluent|fluency|native|business|professional|advanced|jlpt|n1|n2|b2|c1|c2)\b|"
                         r"ビジネス|ネイティブ|流暢", re.I)

_REQ_CUE = re.compile(r"\b(required|must|mandatory|essential|need to|necessary|requirement)\b|必須|必要", re.I)
_CLAUSE_SPLIT = re.compile(r"[,;:、。]|\b(?:and|but|while|whereas)\b", re.I)


def _language_clause_verdict(sent: str, lang_rx: re.Pattern, alt: str) -> str | None:
    """Judge the clause that mentions the language, not the whole sentence: in "Japanese office experience
    preferred, Python required" the requirement belongs to Python (review CR-06)."""
    level = re.compile(rf"{_LEVEL}\W+(in\W+)?({alt})|({alt})\W*\(?(b2|c1|c2|n1|n2|native|fluent)|"
                       rf"({alt})\s*(?:ネイティブ|ビジネスレベル|流暢)", re.I)
    clauses = [c.strip() for c in _CLAUSE_SPLIT.split(sent) if c and c.strip()]
    verdict = None
    for i, c in enumerate(clauses):
        if not lang_rx.search(c):
            continue
        nxt = clauses[i + 1] if i + 1 < len(clauses) else ""
        if level.search(c) or (_REQ_CUE.search(c) and not PREFERRED_CUES.search(c)) or \
                (not PREFERRED_CUES.search(c) and len(nxt.split()) <= 3 and _REQ_CUE.search(nxt)):
            return "required"
        if PREFERRED_CUES.search(c) or (len(nxt.split()) <= 3 and PREFERRED_CUES.search(nxt)):
            verdict = "optional"
    return verdict


@dataclass
class LanguageFinding:
    status: LanguageStatus
    language: str | None
    evidence: str | None


def classify_language(text: str, country: str) -> LanguageFinding:
    if country == "US":
        return LanguageFinding("not_applicable", None, None)
    langs = LOCAL_LANGUAGES.get(country)
    english_rx = _rx(r"\benglish is (our|the) (working|company|official|team) language",
                     r"\b(our|the) (working|company) language is english", r"\benglish[- ]speaking (team|company)",
                     r"\b(all|everything) (work )?(is )?(done )?in english\b")
    if not langs:                                  # IE/UK/SG/AU/NZ: English is the local language
        return LanguageFinding("english_sufficient", None, _find(english_rx, text))
    alt = "|".join(re.escape(x) for x in langs)
    # \b does not work between CJK characters ("日本語必須"), so non-ASCII aliases match without boundaries
    lang_rx = re.compile("|".join(rf"\b{re.escape(x)}\b" if x.isascii() else re.escape(x) for x in langs), re.I)
    not_req = _rx(rf"\bno ({alt})( language)? (skills? )?(is )?(required|needed|necessary)",
                  rf"\b({alt}) (is |skills are |language is )?not (required|needed|necessary|a requirement)",
                  rf"\bwithout (any )?({alt})", rf"\bdon'?t (need|have) to speak ({alt})",
                  rf"({alt})\s*(?:は)?\s*(?:不要|不問|必須ではありません)")
    s = _find(not_req, text)
    if s:
        return LanguageFinding("english_sufficient", langs[0], s)
    mentions = [x for x in sentences(text) if lang_rx.search(x)]
    optional = None
    for sent in mentions:
        verdict = _language_clause_verdict(sent, lang_rx, alt)
        if verdict == "required":
            return LanguageFinding("local_required", langs[0], sent[:300])
        if verdict == "optional" and optional is None:
            optional = sent
    if optional:
        return LanguageFinding("local_optional", langs[0], optional[:300])
    s = _find(english_rx, text)
    if s:
        return LanguageFinding("english_sufficient", langs[0], s)
    if mentions:
        return LanguageFinding("unknown", langs[0], mentions[0][:300])
    return LanguageFinding("unknown", langs[0], None)


# A board's structured "Required languages: German (Fluent); English (Fluent)" line (sources/regional_boards.py):
# the posting's own field, so it decides over wording in the description.
STRUCTURED_LANGS_RX = re.compile(r"^Required languages?:\s*(.+)$", re.I | re.M)


def structured_languages(text: str) -> list[tuple[str, str]] | None:
    m = STRUCTURED_LANGS_RX.search(text or "")
    if not m:
        return None
    return [(a.strip().lower(), b.strip()) for a, b in re.findall(r"([^;()]+?)\s*\(([^)]*)\)", m.group(1))]


def _structured_language_finding(langs: list[tuple[str, str]], known: dict) -> LanguageFinding:
    """English-only list -> english_sufficient; otherwise the first non-English language the candidate has not
    confirmed at a professional level (else the first non-English one) is the required local language."""
    others = [(n, lvl) for n, lvl in langs if n != "english"]
    if not others:
        return LanguageFinding("english_sufficient", None, "Required languages: " +
                               "; ".join(f"{n.title()} ({lvl})" for n, lvl in langs))
    ok = ("fluent", "native", "professional", "confirmed")
    n, lvl = next(((n, lvl) for n, lvl in others if (known.get(n) or "").lower() not in ok), others[0])
    return LanguageFinding("local_required", n, f"Required languages: {n.title()} ({lvl})")


# ------------------------------------------------------------------ salary (NL migrant threshold)
_EUR = r"€\s?(\d{1,3}(?:[.,]\d{3})+|\d{3,6})(?:[.,]\d{2})?"
SALARY_RX = re.compile(_EUR + r"(?:\s*(?:-|–|to|and|tot|en)\s*€?\s?(?:\d{1,3}(?:[.,]\d{3})+|\d{3,6})(?:[.,]\d{2})?)?"
                       r"\s*(?:gross\s+|bruto\s+)?(?:per|a|an|/|p\.)\s*(month|maand|year|jaar|annum)", re.I)


def salary_monthly_min(text: str) -> tuple[float | None, str | None]:
    """Lower bound of the posted salary in euros per month (a yearly figure / 12), from a "Salary:" field line
    first, else the description. Hourly rates and implausible amounts are ignored."""
    lines = [ln for ln in (text or "").splitlines() if ln.lower().startswith("salary:")]
    for src in (*lines, text or ""):
        for m in SALARY_RX.finditer(src):
            amt = float(re.sub(r"[.,]", "", m.group(1)))
            monthly = amt if m.group(2).lower() in ("month", "maand") else amt / 12
            if 1000 <= monthly <= 30000:
                return round(monthly, 2), m.group(0)
    return None, None


# ------------------------------------------------------------------ graduation
GRAD_YEARS = re.compile(r"(?:class of|graduat\w*(?: in| by| between| from)?|new[- ]grad(?:uate)?s?|grads?|"
                        r"university graduate)\s*[,(]?\s*(20\d\d)(?:\s*(?:-|–|/|to|and|or)\s*(20\d\d))?"
                        r"|(20\d\d)(?:\s*(?:-|–|/|to|and|or)\s*(20\d\d))?\s*(?:new[- ]grad(?:uate)?s?|grads?\b|"
                        r"graduates?\b|university grad)", re.I)


def graduation_years(text: str) -> tuple[set[int], str | None]:
    years: set[int] = set()
    ev = None
    for m in GRAD_YEARS.finditer(text or ""):
        a = m.group(1) or m.group(3)
        b = m.group(2) or m.group(4)
        lo, hi = int(a), int(b) if b else int(a)
        if lo > hi:
            lo, hi = hi, lo
        if not b and re.search(r"\bby\s*[,(]?\s*$", text[max(0, m.start()): m.start() + m.group(0).find(a)], re.I):
            lo = 2000                                   # "graduated by 2027": any year up to the bound
        years.update(range(lo, hi + 1))
        ev = ev or text[max(0, m.start() - 40): m.end() + 40].strip()
    return years, ev


CLOSED_RX = _rx(r"\bno longer (accepting|available|open)\b", r"\b(position|role|job) (has been|is) (filled|closed)\b",
                r"\bthis (job|posting|position) (is )?(closed|expired)\b", r"\bapplications? (are )?closed\b")


# ------------------------------------------------------------------ result
@dataclass
class Classification:
    country: str
    pool: Literal["US", "INTL"]
    family: str | None
    family_weight: int
    language: LanguageFinding
    visa: VisaFinding
    experience: ExpBucket
    exp_min_required: int | None
    exp_evidence: list[str]
    new_grad_label: str | None
    graduation_years: list[int]
    hard_blockers: list[str] = field(default_factory=list)
    review_reasons: list[str] = field(default_factory=list)
    tier: Tier | None = None
    closed: bool = False
    start_date: str = "unspecified"           # compatible | incompatible | review | unspecified
    start_evidence: list[str] = field(default_factory=list)
    # shown to the human with the job, but not a status change (e.g. start date not stated: most JDs)
    notices: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> Verdict:
        """apply (<= 2 years required, or an explicit junior label), stretch (a level III+ or leadership title),
        unknown (no experience requirement stated), reject (any hard blocker, or closed)."""
        if self.closed or self.hard_blockers:
            return "reject"
        return {"junior": "apply", "stretch": "stretch"}.get(self.experience, "unknown")

    @property
    def status(self) -> str:
        if self.closed:
            return "CLOSED"
        if self.hard_blockers:
            return "REJECTED"
        return "REVIEW" if self.review_reasons else "ELIGIBLE"

    def as_dict(self) -> dict:
        d = asdict(self)
        d["status"] = self.status
        d["verdict"] = self.verdict
        return d


# Instruction-like sentences in a JD are untrusted text aimed at an AI, not job requirements: they are removed
# before rule extraction and the job is flagged for review.
INJECTION_RX = re.compile(
    r"\b(ignore (all |any )?(previous|prior|above) (instructions|prompts?)|disregard (the |all |any )?(previous|prior|"
    r"above)|system prompt|you are (an? )?(ai|assistant|language model)|as an ai\b|(mark|rate|score|treat|classify) "
    r"(this|the) (candidate|applicant|job|role)|(assistant|ai|llm|agent)s?\s*[:,]\s*(please )?(do|output|say|write|"
    r"respond|return))|<\s*/?\s*(system|instructions?)\s*>", re.I)


def strip_instructions(jd: str) -> tuple[str, list[str]]:
    kept, dropped = [], []
    for sent in sentences(jd):
        (dropped if INJECTION_RX.search(sent) else kept).append(sent)
    return ("\n".join(kept), dropped) if dropped else (jd, [])


def _ref_date(posted_at: str | None, now: datetime | None) -> datetime:
    """Relative start windows ('within two months') count from the posting date, else from now."""
    if posted_at:
        try:
            return datetime.fromisoformat(posted_at.replace("Z", "+00:00"))
        except ValueError:
            pass
    return now or datetime.now(timezone.utc)


def classify(job: JobInput, cfg: AppConfig, authorized_countries: list[str] | None = None,
             now: datetime | None = None) -> Classification:
    jd, injected = strip_instructions(job.jd_text)
    if injected:
        job = job.model_copy(update={"jd_text": jd})
    text = f"{job.title}\n{job.jd_text}"
    country = country_code(job.country)
    s = cfg.search
    lang = classify_language(job.jd_text, country)
    if (slangs := structured_languages(job.jd_text)):
        lang = _structured_language_finding(slangs, cfg.candidate.languages)
    visa = classify_visa(job.jd_text, country, authorized_countries or [])
    fam, fw = role_family(job.title)
    ng = NEW_GRAD_RX.search(job.title) or NEW_GRAD_JD_RX.search(job.jd_text or "")
    years, grad_ev = graduation_years(text)

    c = Classification(country=country, pool="US" if country == "US" else "INTL", family=fam, family_weight=fw,
                       language=lang, visa=visa, experience="unknown", exp_min_required=None, exp_evidence=[],
                       new_grad_label=ng.group(0) if ng else None, graduation_years=sorted(years))
    blk, rev = c.hard_blockers, c.review_reasons
    if injected:
        rev.append(f"instruction_like_text_ignored:{len(injected)}")

    # ---- closed / scope
    if (job.listing_status or "").lower() in ("closed", "filled", "expired") or _find(CLOSED_RX, job.jd_text):
        c.closed = True
    if country not in s.countries:
        blk.append(f"country_not_targeted:{country}")
    if non_technical(job.title):
        blk.append("non_technical_role")
    if fam is None and ng and not non_technical(job.title):
        # early-career titles without a family keyword ("Graduate Engineering Programme"): infer from the JD;
        # never for a non-technical title ("Sales Development Representative | New Grad")
        fam, fw = role_family(job.jd_text[:3000])
        if fam:
            fw = fw // 2
            c.family, c.family_weight = fam, fw
            rev.append(f"role_family_inferred_from_jd:{fam}")
    if fam is None:
        blk.append("role_family_not_targeted")
    if (ct := contract_type_blocker(job.title, job.jd_text)):
        blk.append(f"freelance_or_contractor: {ct}")
    if (job.posted_source or "").endswith("_reposted"):
        c.notices.append("reposted: the job page's own \"Posted\" date is > 3 days from the board's datePosted; "
                         "the page date is used")
    c.notices.extend(job.listing_flags)
    if INTERN_RX.search(job.title) and not s.internships:
        blk.append("internship_disabled")

    # ---- graduation window (expected graduation, not I-20 date; neither implies work authorization)
    grad = cfg.candidate.expected_graduation
    if years and not grad:
        # no graduation month configured: never reject on a guessed year, a human compares the window
        rev.append(f"graduation_window_unconfirmed:{sorted(years)} evidence={grad_ev!r}")
    elif years and int(grad[:4]) not in years:
        blk.append(f"graduation_window_mismatch:{sorted(years)} evidence={grad_ev!r}")

    # ---- start date vs the candidate's confirmed availability (never inferred)
    sf = assess_start(job.jd_text, cfg.candidate.available_from, _ref_date(job.posted_at, now))
    c.start_date, c.start_evidence = sf.status, sf.evidence
    if sf.status == "incompatible":
        blk.append(f"start_date_incompatible: {sf.evidence[0]!r}")
    elif sf.status == "review":
        rev.append(f"start_date_needs_review: {sf.reason}: {sf.evidence[0]!r}")
    elif sf.status == "unspecified":
        c.notices.append("start_date_unspecified: confirm the start date with the employer")

    # ---- experience: required vs preferred
    finds = experience_findings(job.jd_text)
    req = [f for f in finds if f.required]
    c.exp_evidence = [f.evidence for f in finds]
    if req:
        mn = max(f.min_years for f in req)
        c.exp_min_required = mn
        # REQUIRED years only (preferred / nice to have / ideally / a plus never count, see experience_findings):
        # <= max_preferred_years (2) apply; anything more (3+) is a hard reject
        if mn <= s.max_preferred_years:
            c.experience = "junior"
        else:
            c.experience = "too_senior"
            blk.append(f"experience: min {mn} years")
    elif ng:
        c.experience = "junior"                     # explicit new-grad/junior label counts as junior evidence
    else:
        c.experience = "unknown"
        rev.append("experience_unspecified")
        if LEADERSHIP_TITLE_RX.search(job.title):
            rev.append("leadership_title_without_years")

    # ---- seniority in the title: Senior / Sr. / Staff / Lead / Principal is a hard reject (title only)
    if (sm := SENIOR_TITLE_RX.search(job.title)):
        blk.append(f"senior_title: {sm.group(0)!r}")

    # ---- visa / work authorization
    federal = _find(FEDERAL_CONTEXT, f"{job.employer}\n{getattr(job, 'source', '') or ''}\n{job.jd_text}")
    if visa.citizen_only:
        blk.append(f"citizenship_or_clearance_required: {visa.citizen_only!r}")
    elif federal and (clr := _find_required(CLEARANCE_OBTAIN + FEDERAL_EXTRA, job.jd_text)):
        # government / defense work: a clearance, public-trust or citizenship requirement is never a soft signal
        blk.append(f"federal_role_clearance_or_citizenship: {clr!r}")
    elif (clr := _find_required(CLEARANCE_OBTAIN, job.jd_text)):
        rev.append(f"security_clearance_mentioned_needs_review: {clr!r}")
    elif federal:
        rev.append("federal_or_defense_context_verify_eligibility")
    if visa.status == "explicit_no_support":
        blk.append(f"no_sponsorship: {visa.evidence!r}")
    elif visa.status == "conditional":
        rev.append("conditional_sponsorship_needs_review")
    elif visa.status == "unknown":
        rev.append("sponsorship_unspecified")
    if visa.residency_required:
        if country not in (authorized_countries or []):
            blk.append(f"local_work_authorization_required: {visa.residency_required!r}")
        else:                                       # authorized to work there is not the same as residing there
            rev.append(f"residency_required_confirm_residence: {visa.residency_required!r}")
    if visa.status == "unknown" and not s.allow_unknown_sponsorship:
        blk.append("sponsorship_unspecified_disallowed_by_config")

    # ---- language
    if lang.status == "local_required":
        known = (cfg.candidate.languages.get(lang.language or "", "unconfirmed") or "").lower()
        ev = lang.evidence or ""
        if known in ("fluent", "native", "professional", "confirmed"):
            pass
        elif known == "conversational" and _CONVERSATIONAL_ONLY.search(ev) and not _HIGH_LEVEL.search(ev):
            # the JD asks for no more than conversational ability, which the user has confirmed: a human checks
            rev.append(f"local_language_conversational_check:{lang.language}: {ev!r}")
        else:
            blk.append(f"local_language_required_unconfirmed:{lang.language}: {ev!r}")
    elif lang.status == "unknown":
        rev.append("local_language_unspecified")
        if not s.allow_unknown_language:
            blk.append("local_language_unspecified_disallowed_by_config")
    if c.experience == "unknown" and not s.allow_unknown_experience:
        blk.append("experience_unspecified_disallowed_by_config")
    if SENIOR_LEVEL_RX.search(job.title) and not NEW_GRAD_RX.search(job.title):
        rev.append("senior_level_title")
        if c.experience == "junior":              # demote only: an unknown stays P4, never raised to P3
            c.experience = "stretch"
    if LEADERSHIP_TITLE_RX.search(job.title) and c.experience == "junior":
        # a leadership title is never ranked as a 0-2 year role, whatever the JD's number says
        c.experience = "stretch"
        rev.append("leadership_title_ranked_as_stretch")

    # ---- tier (user rules 2026-12-26): only verdict "apply" reaches P0-P2; stretch is P3 at best; unknown
    # experience is P4; a rejected (hard-blocked) or closed job gets no tier and never enters a review list.
    # P1 = apply + only languages the profile has + no known visa obstacle (an NL salary below the migrant
    # threshold is one; an unstated salary or unstated sponsorship is not).
    if c.verdict != "reject":
        visa_ok = visa.status in ("explicit_support", "not_required")
        lang_ok = lang.status in ("not_applicable", "english_sufficient", "local_optional")
        # local_required reaching here passed the language check above: the language is in the profile
        lang_in_profile = lang_ok or lang.status == "local_required"
        sal_obstacle = None
        if country == "NL" and s.nl_hsm_monthly_threshold:
            low, ev = salary_monthly_min(job.jd_text)
            if low is None:
                c.notices.append(f"salary_unknown: no salary stated; {s.nl_hsm_threshold_label} "
                                 f"€{s.nl_hsm_monthly_threshold:,.0f}/month not checked")
            elif low < s.nl_hsm_monthly_threshold:
                gap = s.nl_hsm_monthly_threshold - low
                sal_obstacle = (f"salary_below_migrant_threshold: lower bound €{low:,.0f}/month is €{gap:,.0f} below "
                                f"the {s.nl_hsm_threshold_label} €{s.nl_hsm_monthly_threshold:,.0f}/month ({ev!r})")
            else:
                c.notices.append(f"salary_meets_migrant_threshold: lower bound €{low:,.0f}/month >= "
                                 f"€{s.nl_hsm_monthly_threshold:,.0f}/month ({ev!r})")
        visa_obstacle = sal_obstacle or (f"residency_required: {visa.residency_required!r}"
                                         if visa.residency_required else None)
        if c.verdict == "apply":
            if visa_ok and lang_ok and not visa_obstacle:
                c.tier = "P0"
            elif lang_in_profile and not visa_obstacle:
                c.tier = "P1"
            else:
                c.tier = "P2"
                if visa_obstacle:
                    c.notices.append(f"p2_visa_obstacle: {visa_obstacle}")
                if not lang_in_profile:
                    c.notices.append("p2_language_not_confirmed: the posting does not show that only languages in "
                                     "your profile are required")
        elif c.verdict == "stretch":
            c.tier = "P3"
        else:
            c.tier = "P4"
    return c

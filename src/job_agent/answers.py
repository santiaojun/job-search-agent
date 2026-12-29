"""Application answers (PLAN §4 rules, §9) and form-field classification. Deterministic; never invents answers.

profile/answers.yaml (gitignored) holds every answer with a status. Only `user_confirmed` answers (and
`from_master`, verbatim values copied from the master resume header) are ever typed into a form. Anything
else that a form *requires* stops the run with NEEDS_HUMAN. Work authorization and sponsorship are separate
questions, answered per country, and are never inferred from graduation or I-20 dates.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

USABLE = {"user_confirmed", "from_master"}
FieldKind = Literal["standard", "file", "known", "sensitive", "free_text", "unknown"]

# ------------------------------------------------------------------ classification patterns (label + name)
# order matters: sensitive first, so "Are you legally authorized to work..." never matches a generic rule.
SENSITIVE: list[tuple[str, str]] = [
    ("sponsorship", r"sponsor|visa|h-?1b|immigration (status|support)|work permit (support|sponsor)"),
    ("work_authorization", r"(legally )?(authori[sz]ed|eligible|permitted|right) to work|work authori[sz]ation|"
                           r"employment eligibility|work permit"),
    # a commitment to start by a date is an eligibility answer: the human gives it (availability is never
    # fabricated); a conflict with the confirmed availability month is surfaced before anything is sent
    ("start_commitment", r"(start|begin|available|availability)[^?]{0,120}\b(within|in the next)\s+\S+(\s+of)?\s+"
                         r"(weeks?|months?)|start immediately|immediate start|available (to start )?immediately|"
                         r"will you be available to (start|work)\b[^?]{0,40}\bby\b"),
    ("citizenship", r"\bcitizen(ship)?\b|\bnationality\b|permanent resident|green card|lawful permanent"),
    ("residency", r"\breside\b|\bresiding\b|\bresident (in|of)\b|currently (live|living|located|based) in "
                  r"(the )?(united|u\.?s|usa|netherlands|germany|japan|ireland|uk|canada|australia|new zealand|eu)"),
    ("salary", r"salary|compensation|pay expectation|desired pay|expected (pay|rate)"),
    ("clearance", r"security clearance|clearance level|itar|export control"),
    ("criminal", r"criminal|convicted|felony|background check"),
    ("age", r"18 years|age of 18|over the age|date of birth|birth ?date|\b(current|your) age\b|\bhow old\b|"
            r"\bage (range|group|bracket)\b|\b(1[6-9]|2[0-5])\s*\+?\s*(years|yrs)\b[^?]{0,20}\b(old|older|over|"
            r"of age)\b|\byears of age\b|\b(legal|minimum) (working )?age\b"),
    ("demographic", r"\bgender\b|\bsex\b|\brace\b|ethnic|hispanic|latino|veteran|disabilit|sexual orientation|"
                    r"transgender|\bpronouns?\b|self-identif|eeo|voluntary"),
    ("legal_attestation", r"\bi (certify|attest|acknowledge|agree|consent|confirm)\b|terms (and|&) conditions|"
                          r"privacy (policy|notice)|consent|non-?compete|arbitration|signature|"
                          r"notice at collection|collection notice|"
                          # recording / AI note-taking of interviews is a consent question
                          r"note-?taking|notetaker|\brecord(ed|ing)?\b[^?]{0,40}\b(interviews?|calls?|conversations?)"),
]
IDENTITY: list[tuple[str, str]] = [
    ("name_pronunciation", r"pronunc|pronounc|phonetic|how (do you|to) (say|pronounce)"),
    # before first/last: "Preferred First & Last Name" asks for the preferred full name, not the surname
    ("preferred_full_name", r"preferred (first )?(&|and) last name|preferred full name"),
    ("preferred_name", r"preferred\b[^?]{0,20}\bname|nickname"),
    ("first_name", r"first[ _-]?name|given name|forename|_systemfield_first"),
    ("last_name", r"last[ _-]?name|family name|surname|_systemfield_last"),
    ("full_name", r"^(full )?name\b(?!\s*(pronun|pronoun|phonetic))|_systemfield_name|^name$|your name|legal name"),
    ("email", r"e-?mail"),
    ("phone_country_code", r"country code|dial(l)?ing code|phone (country|prefix)"),
    ("phone", r"phone|mobile|telephone"),
    ("linkedin", r"linkedin"),
    ("github", r"github"),
    ("website", r"website|portfolio|personal (site|url)|other (url|link)"),
    # a bare "Location" field asks where the candidate lives (city, region, country), not an office preference
    ("location", r"^\s*(your |current )?location\s*\*?\s*$|^where do you (currently )?live|"
                 r"^where are you (currently )?(located|based)\b(?!.*\bcity\b)"),
    ("city", r"\bcity\b|current location|location \(city\)|where are you (currently )?(located|based)"),
    ("state", r"^(state|province|region)( or (province|region))?\s*\*?\s*$|state/province|^state of residence"),
    ("postal_code", r"\bzip\b|postal code|postcode"),
    ("address", r"street address|address line|home address|mailing address"),
    ("country_of_residence", r"country of residence|current country|^country\s*\*?\s*$|^country/region|"
                             r"^location \(country\)"),
    ("current_company", r"current (company|employer)|^company$|\borg\b"),
    ("school", r"school|university|college|institution"),
    ("major", r"^(?!.*\b(gpa|grade point)\b)(?:(academic )?major\s*\*?\s*$|major/|.*(your major|discipline|field of study|area of study))"),
    ("degree", r"^(?!.*\b(gpa|grade point|graduat\w*)).*\bdegree\b"),
    ("graduation_year", r"graduation year|year of graduation|grad(uation)? year"),
    ("graduation_month", r"graduation month|month of graduation"),
    # "anticipated graduation season?" asks for Spring/Summer/Fall + year, not a date
    ("graduation_season", r"graduation (season|term|semester|quarter)|(season|term|semester) (of|for) (your )?"
                          r"graduation|(season|term|semester)[^?]{0,30}\bgraduat"),
    ("graduation_date", r"graduat|completion date|expected (grad|completion)"),
]
KNOWN: list[tuple[str, str]] = [
    # before onsite ("in person"): "Which Acme office would you prefer to work from?" names offices as options
    ("office_preference", r"which (\w+ ){0,3}(office|location|hub|site)s?\b[^?]{0,60}\b(prefer|like|want|work)|"
                          r"(preferred|preference for( an?)?) (office|work location|location|hub)|"
                          r"office (location )?preference|location preference"),
    ("travel", r"willing(ness)? to travel|\btravel (for work|required|requirement)|open to travel|"
               r"comfortable (with )?travel|able to travel|\btravel up to|percentage of travel"),
    ("start_date", r"start date|earliest (start|available)|when can you start|availability"),
    ("relocation", r"relocat"),
    ("hybrid", r"\bhybrid\b"),
    ("remote", r"\bremote\b|work from home|\bwfh\b"),
    ("onsite", r"on-?site|in[- ]office|in person|commute"),
    ("how_heard", r"how did you (first )?(hear|find|learn)|where did you (hear|find)|referr(al|ed) source|source of"),
    ("offers_deadlines", r"offers? from other|competing (job )?offers?|other (job )?offers?|outstanding offers?|"
                         r"pending offers?|offer deadlines?|deadlines? (that )?we should"),
    ("previously_employed", r"(previously|ever|have you) (been )?(worked|employed)|former employee"),
    ("notice_period", r"notice period"),
    ("gpa", r"\bgpa\b|grade point"),
    # "Are you located in the UK?": answered from the confirmed country of residence
    ("located_in", r"^\W*are you (currently )?(located|based|living|residing|resident) in (the )?[a-z .]+(\?|\*|$)"),
]
FILE_RESUME = r"resume|cv\b|curriculum"
# someone else's name (a referrer): never the candidate's identity fields, and never answered by the tool
REFERRER = r"referred by|who referred|referr(al|er)'?s? (name|first|last)|employee referral"
FILE_COVER = r"cover ?letter"
FILE_TRANSCRIPT = r"transcript|academic record"


@dataclass
class FormField:
    idx: str                         # value of the data-ja attribute set by the detector
    tag: str                         # input | select | textarea | radio | checkbox_group
    type: str                        # text, email, tel, file, select-one, radio, checkbox, textarea, ...
    label: str
    name: str = ""
    required: bool = False
    options: list[dict] = field(default_factory=list)    # [{"label": ..., "idx": ...}] for select/radio/checkbox
    accept: str = ""
    widget: str = "native"           # native | custom (React comboboxes etc. are left to the human)

    @property
    def text(self) -> str:
        return f"{self.label} {self.name}".lower()


@dataclass
class Resolution:
    field: FormField
    kind: FieldKind
    key: str | None
    action: Literal["fill", "upload", "skip", "needs_human", "human_at_submit"]
    value: Any = None
    option: str | None = None        # chosen option label for select/radio
    reason: str = ""
    source: str = ""
    suggested: Any = None            # private reminder of the user's saved answer; never typed into the form


MONTH_ONLY_RX = re.compile(r"\s*((jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?,?\s+\d{4}|"
                           r"\d{4}-\d{1,2}|\d{1,2}/\d{4}|(spring|summer|fall|autumn|winter)\s+\d{4})\s*", re.I)


def month_only(value: Any) -> bool:
    """'June 2030', 'Spring 2030', '2030-06': a month (or season), not an exact day."""
    return bool(MONTH_ONLY_RX.fullmatch(str(value or "")))


# a text field that wants an exact calendar day (the user confirms the day; "May 1" is never assumed)
EXACT_DATE_LABEL_RX = re.compile(r"mm\s*/\s*dd|dd\s*/\s*mm|yyyy\s*-\s*mm\s*-\s*dd|\bexact (start )?date\b|"
                                 r"\bspecific (start )?date\b|\b(start|availability) date \(?(day|date)\b", re.I)


def availability_answer(available_from: str | None) -> dict | None:
    """The start-date answer derived from the ONE confirmed source, ``candidate.available_from`` ('YYYY-MM').
    A month only: an exact day is never derived (date fields ask the user). None when unset or unparseable."""
    from job_agent.startdate import parse_month
    ym = parse_month(available_from)
    if ym is None:
        return None
    import calendar
    return {"value": f"{calendar.month_name[ym[1]]} {ym[0]}", "status": "user_confirmed",
            "source": "candidate.available_from",
            "_comment": "earliest full-time start (month only; the exact day is confirmed by you per form; "
                        "employment remains subject to valid work authorization)"}


def apply_availability(data: dict, available_from: str | None) -> str | None:
    """Make answers.known.start_date follow candidate.available_from. Returns the replaced, conflicting value
    (to report), or None."""
    want = availability_answer(available_from)
    if want is None:
        return None
    known = data.setdefault("known", {})
    old = known.get("start_date")
    old_v = old.get("value") if isinstance(old, dict) else old
    known["start_date"] = {**(old if isinstance(old, dict) else {}), **want}
    if old_v not in (None, "") and str(old_v).strip().lower() != want["value"].lower():
        return str(old_v)
    return None


def _load_memory(root: Path | None):
    from job_agent.learning import STORE_REL, Memory
    if root is None or not (Path(root) / STORE_REL).is_file():
        return None
    return Memory.load(root)


def _memory_resolution(f: "FormField", kind, answers: "Answers", country: str, employer: str | None,
                       today=None) -> "Resolution | None":
    """A learned answer (exact wording first, then deterministic semantic match). Stale or option-less matches
    become a saved suggestion for the human; never for sensitive questions (callers check)."""
    from job_agent.learning import lookup
    hit = lookup(answers.memory, f.label, country, employer, today)
    if hit is None:
        return None
    e, value = hit.entry, hit.entry.get("answer")
    src = f"learned answer {e['id']} ({hit.how} match, {e['status']}, verified {e.get('last_verified')})"
    if hit.stale:
        return Resolution(f, kind, f"memory:{e['id']}", "needs_human" if f.required else "skip", suggested=value,
                          reason=f"learned answer is older than {e.get('max_age_days')} days: confirm it again")
    if f.options:
        opt = match_option(value, f.options)
        if opt is None:
            return Resolution(f, kind, f"memory:{e['id']}", "needs_human" if f.required else "skip",
                              suggested=value, reason="learned answer matches no single option")
        return Resolution(f, kind, f"memory:{e['id']}", "fill", value=value, option=opt, source=src)
    if f.widget == "custom":
        return Resolution(f, kind, f"memory:{e['id']}", "fill", value=value, option=None, source=src)
    return Resolution(f, kind, f"memory:{e['id']}", "fill", value=str(value), source=src)


def _label_key(label: str) -> str:
    return re.sub(r"\s+", " ", (label or "").replace("*", " ")).strip().lower()


def classify_field(f: FormField) -> tuple[FieldKind, str | None]:
    t = f.text
    if f.type == "file":
        if re.search(FILE_COVER, t):
            return "file", "cover_letter"
        if re.search(FILE_TRANSCRIPT, t):
            return "file", "transcript"
        if re.search(FILE_RESUME, t) or not t.strip():
            return "file", "resume"
        return "file", None
    for key, rx in SENSITIVE:
        if re.search(rx, t, re.I):
            return "sensitive", key
    # option wording identifies consent / affinity questions only on short lists: a 2,000-school dropdown always
    # contains some "Women's College" or "Hispanic-Serving" name and is still the school question
    opts = " | ".join(o.get("label", "") for o in f.options) if len(f.options) <= POLICY_OPTION_MAX else ""
    if opts and CONSENT_OPTION_RX.search(opts):
        return "sensitive", "legal_attestation"     # e.g. "We record interviews ..." with "I consent" options
    if opts and CITIZEN_OPTION_RX.search(opts):
        return "sensitive", "citizenship"           # sanctions / export-control follow-ups with a neutral label
    if opts and DEMOGRAPHIC_OPTION_RX.search(opts):
        return "sensitive", "demographic"           # community / affinity groups reveal demographics
    if re.search(CONDITIONAL_RX, f.label, re.I):
        # "If you said yes above, please tell us ...": depends on another answer; never filled from a saved one
        return ("free_text" if f.tag == "textarea" else "unknown"), None
    if re.search(REFERRER, t, re.I):              # "referred by an employee? list their first and last name"
        return "known", "referrer_name"
    for key, rx in IDENTITY:
        if re.search(rx, f.label.lower().strip(), re.I) or re.search(rx, f.name.lower(), re.I):
            return "standard", key
    for key, rx in KNOWN:
        if re.search(rx, t, re.I):
            return "known", key
    if f.tag == "textarea":
        return "free_text", None
    return "unknown", None


# ------------------------------------------------------------------ answers file
ANSWER_COUNTRIES = ("US", "NL", "DE", "JP", "IE", "UK", "CA", "AU", "NZ", "CN")
TEMPLATE: dict[str, Any] = {
    "_readme": ("Only entries with status user_confirmed (or from_master) are ever used. Change a value AND its "
                "status together. Unknown/unconfirmed answers make the run stop for you; nothing is guessed."),
    "identity": {k: {"value": None, "status": "unconfirmed"} for k in
                 ("first_name", "last_name", "preferred_name", "full_name", "email", "phone", "linkedin", "github",
                  "website", "city", "country_of_residence", "current_company", "school", "degree",
                  "graduation_date", "phone_country_code", "state", "postal_code", "address", "major",
                  "graduation_year", "graduation_month", "name_pronunciation", "preferred_full_name",
                  "graduation_season", "location")},
    "work_authorization": {"_comment": "per country: yes | no. Separate from sponsorship. Never inferred.",
                           **{c: {"value": None, "status": "unconfirmed"} for c in ANSWER_COUNTRIES}},
    "sponsorship": {"_comment": "per country: does the candidate need sponsorship now or in the future? yes | no",
                    **{c: {"value": None, "status": "unconfirmed"} for c in ANSWER_COUNTRIES}},
    "known": {k: {"value": None, "status": "unconfirmed"} for k in
              ("start_date", "relocation", "onsite", "hybrid", "remote", "how_heard", "previously_employed",
               "notice_period", "gpa", "travel", "preferred_locations", "open_to_other_locations",
               "competing_offers", "offer_deadlines")},
    "legal": {"_comment": "legal declarations: the human always answers; the saved value only yields a suggestion",
              "export_control_restricted": {"value": None, "status": "unconfirmed"}},
    "demographics": {"_comment": "value 'decline' answers voluntary EEO questions with the decline option",
                     "policy": {"value": None, "status": "unconfirmed"}},
    "salary": {"_comment": "always handled by the human", "policy": {"value": "ask_human", "status": "fixed"}},
}


class Answers:
    def __init__(self, data: dict | None = None, overrides: dict | None = None,
                 human_fields: list[str] | None = None, root: Path | None = None):
        self.data = data or {}
        self.root = root                      # project root: registered documents live under profile/documents
        self.overrides = overrides or {}      # per-job: {"<field label>": "<value>"} written by the user
        # per-job: labels of questions the user answers personally in the visible window (supervised pilot)
        self.human_fields = {_label_key(x) for x in (human_fields or [])}
        self.memory = None                    # learned answers (learning.Memory), loaded with the profile

    @classmethod
    def load(cls, path: Path, overrides_path: Path | None = None) -> "Answers":  # noqa: D102
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
        ov = {}
        if overrides_path and overrides_path.is_file():
            ov = yaml.safe_load(overrides_path.read_text(encoding="utf-8")) or {}
        root = path.resolve().parent.parent
        if not isinstance(ov, dict):
            return cls(data or {}, root=root)
        human = ov.get("human_fields") or []
        answers = ov.get("answers", {k: v for k, v in ov.items() if k != "human_fields"})
        ans = cls(data or {}, answers or {}, list(human), root=root)
        ans.memory = _load_memory(root)
        return ans

    def fresh(self, section: str, key: str) -> Any:
        """A usable value that is also recent enough: entries with `max_age_days` (e.g. competing offers) must
        have been confirmed within that many days, otherwise they are treated as unknown."""
        from datetime import date
        v = self._entry(section, key)
        e = (self.data.get(section) or {}).get(key) or {}
        if v is None or not e.get("max_age_days"):
            return v
        try:
            age = (date.today() - date.fromisoformat(str(e.get("last_verified"))[:10])).days
        except ValueError:
            return None
        return v if age <= int(e["max_age_days"]) else None

    def transcripts(self) -> list[dict]:
        docs = (self.data.get("documents") or {}).get("transcripts") or []
        return [d for d in docs if isinstance(d, dict) and d.get("status") in USABLE and d.get("path")
                and d.get("current", True)]

    def doc_path(self, d: dict) -> Path:
        p = Path(str(d["path"]))
        return p if p.is_absolute() or self.root is None else self.root / p

    def is_human_field(self, f: "FormField") -> bool:
        return bool(self.human_fields) and _label_key(f.label) in self.human_fields

    def _entry(self, section: str, key: str) -> Any:
        e = (self.data.get(section) or {}).get(key)
        if isinstance(e, dict) and e.get("status") in USABLE and e.get("value") not in (None, ""):
            return e["value"]
        return None

    def get(self, key: str, country: str) -> tuple[Any, str]:
        if key in ("work_authorization", "sponsorship"):
            return self._entry(key, country), f"answers.{key}.{country}"
        if key == "demographic":
            return self._entry("demographics", "policy"), "answers.demographics.policy"
        if key in TEMPLATE["identity"]:
            if key == "preferred_full_name" and self._entry("identity", key) is None:
                pn, ln = self._entry("identity", "preferred_name"), self._entry("identity", "last_name")
                return (f"{pn} {ln}" if pn and ln else None), "answers.identity.preferred+last"
            if key == "full_name" and self._entry("identity", "full_name") is None:
                fn, ln = self._entry("identity", "first_name"), self._entry("identity", "last_name")
                return (f"{fn} {ln}" if fn and ln else None), "answers.identity.first+last"
            if key in ("graduation_year", "graduation_month") and self._entry("identity", key) is None:
                from job_agent.startdate import parse_month
                ym = parse_month(self._entry("identity", "graduation_date"))
                if ym is None:
                    return None, ""
                months = ["January", "February", "March", "April", "May", "June", "July", "August",
                          "September", "October", "November", "December"]
                return (str(ym[0]) if key == "graduation_year" else months[ym[1] - 1]), \
                    "derived from answers.identity.graduation_date"
            if key == "graduation_season" and self._entry("identity", key) is None:
                from job_agent.startdate import parse_month
                ym = parse_month(self._entry("identity", "graduation_date"))
                season = season_of(ym[1]) if ym else None
                return (f"{season} {ym[0]}" if season else None), "derived from answers.identity.graduation_date"
            if key == "location" and self._entry("identity", key) is None:
                city, ctry = self._entry("identity", "city"), self._entry("identity", "country_of_residence")
                if not city:
                    return None, ""
                val = city if not ctry or _norm(ctry) in _norm(city) else f"{city}, {ctry}"
                return val, "derived from answers.identity.city + country_of_residence"
            return self._entry("identity", key), f"answers.identity.{key}"
        if key == "office_preference":
            return self._entry("known", "preferred_locations"), "answers.known.preferred_locations"
        if key == "offers_deadlines":
            a, b = self.fresh("known", "competing_offers"), self.fresh("known", "offer_deadlines")
            if str(a).lower() == "no" and str(b).lower() == "no":
                return "no", "answers.known.competing_offers + offer_deadlines"
            return None, "answers.known.competing_offers + offer_deadlines"     # unknown, stale or any yes
        if key in TEMPLATE["known"]:
            return self._entry("known", key), f"answers.known.{key}"
        return None, ""

    def override(self, f: FormField) -> Any:
        norm = lambda s: " ".join((s or "").strip().rstrip("*").split()).lower()   # noqa: E731
        for k, v in self.overrides.items():
            if norm(k) in (norm(f.label), norm(f.name)):
                return v
        return None

    def digest(self) -> str:
        from job_agent.util import sha256_json
        return sha256_json({"data": self.data, "overrides": self.overrides,
                            "human_fields": sorted(self.human_fields)})


def write_template(path: Path, header_links: list[str] | None = None) -> bool:
    """Create profile/answers.yaml if missing. Only verbatim master header links are prefilled."""
    if path.exists():
        return False
    data = yaml.safe_load(yaml.safe_dump(TEMPLATE))
    for link in header_links or []:
        if link.startswith("mailto:"):
            data["identity"]["email"] = {"value": link[7:], "status": "from_master"}
        elif "linkedin.com" in link:
            data["identity"]["linkedin"] = {"value": link, "status": "from_master"}
        elif "github.com" in link:
            data["identity"]["github"] = {"value": link, "status": "from_master"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return True


# ------------------------------------------------------------------ option matching
SYN = {
    "yes": ["yes", "y", "true", "i am", "i do", "i will", "i have", "authorized", "willing"],
    "no": ["no", "n", "false", "i am not", "i do not", "i don't", "i will not", "not required"],
    "decline": ["decline", "prefer not", "don't wish", "do not wish", "not wish to", "choose not", "not to disclose",
                "not to answer", "i don't want", "rather not"],
}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s']", " ", (s or "").lower())).strip()


def match_option(value: Any, options: list[dict]) -> str | None:
    """Return the option label that unambiguously represents `value`, else None (human decides)."""
    v = _norm(str(value))
    labels = [o["label"] for o in options if _norm(o["label"]) and not _norm(o["label"]).startswith("select")]
    exact = [lb for lb in labels if _norm(lb) == v]
    if len(exact) == 1:
        return exact[0]
    for canon, words in SYN.items():
        if v == canon or v in words:
            hits = [lb for lb in labels if any(_norm(lb) == w or _norm(lb).startswith(w + " ") for w in words)]
            if len(hits) == 1:
                return hits[0]
            if canon == "decline":
                hits = [lb for lb in labels if any(w in _norm(lb) for w in words)]
                if len(hits) == 1:
                    return hits[0]
            return None
    contains = [lb for lb in labels if v and v in _norm(lb)]
    return contains[0] if len(contains) == 1 else None


DEGREE_LEVELS = {"bachelor": r"\bbachelor|\bb ?s\b|\bb ?a\b|\bbsc\b|\bb ?eng\b|\bundergrad",
                 "master": r"\bmaster|\bm ?s\b|\bmsc\b|\bm ?eng\b",
                 "phd": r"\bph ?d\b|\bdoctor"}


def degree_level(text: str) -> str | None:
    hits = {lvl for lvl, rx in DEGREE_LEVELS.items() if re.search(rx, _norm(text))}
    return hits.pop() if len(hits) == 1 else None


def degree_option(value: Any, options: list[dict]) -> str | None:
    """'M.S. Computer Science' -> the ONE option naming the same degree level ("Master's", "MS"); else None."""
    lvl = degree_level(str(value or ""))
    if lvl is None:
        return match_option(value, options)
    hits = [o["label"] for o in options if degree_level(o["label"]) == lvl]
    return hits[0] if len(hits) == 1 else None


# ------------------------------------------------------------------ graduation season, office preference
def season_of(month: int) -> str | None:
    """US academic seasons. December is left unknown (schools call it Fall or Winter)."""
    if 1 <= month <= 5:
        return "Spring"
    if 6 <= month <= 8:
        return "Summer"
    if 9 <= month <= 11:
        return "Fall"
    return None


def season_option(value: Any, options: list[dict]) -> str | None:
    """'Spring 2027' -> the ONE option naming that season and year ('Spring 2027', 'Spring 2027 (Jan-May)');
    options without any year ('Spring', 'Fall') match on the season word alone. Otherwise None."""
    m = re.fullmatch(r"\s*(spring|summer|fall|autumn|winter)\s+(\d{4})\s*", str(value or ""), re.I)
    if not m:
        return match_option(value, options)
    season, year = m.group(1).lower(), m.group(2)
    words = {"fall": ("fall", "autumn"), "autumn": ("fall", "autumn")}.get(season, (season,))
    labels = [o["label"] for o in options if _norm(o["label"])]
    has = lambda lb, w: re.search(rf"\b{w}\b", _norm(lb)) is not None          # noqa: E731
    hits = [lb for lb in labels if any(has(lb, w) for w in words) and has(lb, year)]
    if len(hits) == 1:
        return hits[0]
    if not hits and not any(re.search(r"\b(19|20)\d{2}\b", lb) for lb in labels):
        hits = [lb for lb in labels if any(has(lb, w) for w in words)]
        return hits[0] if len(hits) == 1 else None
    return None


# ------------------------------------------------------------------ GPA ranges, residence location
_NUM = r"(\d(?:\.\d{1,2})?)"


def parse_gpa(value: Any) -> tuple[float, float] | None:
    """'3.95/4.0' -> (3.95, 4.0); a bare number is taken on a 4.0 scale only when it is <= 4.0."""
    m = re.search(rf"{_NUM}\s*(?:/|out of)\s*{_NUM}", str(value or ""))
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.fullmatch(rf"\s*{_NUM}\s*", str(value or ""))
    return (float(m.group(1)), 4.0) if m and float(m.group(1)) <= 4.0 else None


def gpa_range(label: str) -> tuple[float, float] | None:
    """The GPA interval an option describes ('3.8 - 4.0', '3.9+', 'Above 3.5', 'Below 3.0', '3.5 or higher')."""
    t = (label or "").lower().replace("–", "-").replace("—", "-")
    if re.search(r"%|/\s*(5|10|100)\b|out of (5|10|100)\b", t):
        return None                                      # another scale
    nums = [float(x) for x in re.findall(r"(?<![\d.])(\d(?:\.\d{1,2})?)(?![\d.])", t) if float(x) <= 4.3]
    if not nums:
        return None
    if len(nums) >= 2 and re.search(r"\d\s*(-|to|through)\s*\d", t):
        lo, hi = nums[0], nums[1]
        return (lo, hi + 0.004) if lo <= hi else None    # '3.75-3.99' includes 3.99x
    n = nums[0]
    if re.search(r"\+|above|higher|greater|more|over|at least|or better|minimum", t):
        return (n if not re.search(r"above|greater|over|more than", t) else n + 1e-9, 4.3)
    if re.search(r"below|under|less|lower", t):
        return (0.0, n - 1e-9 if not re.search(r"or (below|lower|less)", t) else n)
    return (n, n) if len(nums) == 1 else None


def gpa_option(value: Any, options: list[dict]) -> str | None:
    """The ONE option whose stated range contains the confirmed GPA (on a 4.0 scale); when several ranges
    contain it ('3.5+' and '3.9+'), the single narrowest one. Another scale, or no unique answer -> None."""
    g = parse_gpa(value)
    if not g or abs(g[1] - 4.0) > 1e-6:
        return None
    hits = []
    for o in options:
        r = gpa_range(o.get("label") or "")
        if r and r[0] - 1e-9 <= g[0] <= r[1] + 1e-9:
            hits.append((r[1] - r[0], o["label"]))
    if not hits:
        return None
    hits.sort()
    return hits[0][1] if len(hits) == 1 or hits[0][0] < hits[1][0] else None


def location_option(value: Any, options: list[dict]) -> str | None:
    """'San Jose, California, United States' -> the ONE most specific option that names where the user lives:
    the city, else the state/metro (Bay Area), else the country. Ties at the best level -> None."""
    parts = [_norm(p) for p in str(value or "").split(",") if _norm(p)]
    if not parts:
        return None
    city, rest = parts[0], parts[1:]
    country = rest[-1] if rest else ""
    region = rest[0] if len(rest) >= 2 else ""
    levels = [[city]]
    if region:
        levels.append([region] + [w for r, ws in REGION_WORDS.items() if r == region for w in ws
                                  if w in ("bay area", "silicon valley")])
    if country:
        levels.append([country] + (["usa", "us", "u s", "u s a", "america"] if country == "united states" else []))
    for words in levels:
        hits = [o["label"] for o in options
                if any(re.search(rf"\b{re.escape(w)}\b", _norm(o["label"])) for w in words)
                and not re.search(r"\b(outside|other than|non)\b", _norm(o["label"]))]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return None
    return None


def located_in_answer(label: str, answers: "Answers") -> str | None:
    """'Are you located in the UK?' -> 'yes'/'no' from the confirmed country of residence; None when the place
    named is not a country (a city or region is left to the human)."""
    from job_agent.normalize import COUNTRY_ALIASES, country_code
    m = re.search(r"\bin (the )?([a-z .]+?)\s*\??\s*\*?\s*$", label or "", re.I)
    res = answers._entry("identity", "country_of_residence")
    if not m or not res:
        return None
    place = re.sub(r"\s+", " ", m.group(2).lower().strip(" ."))
    if place not in COUNTRY_ALIASES:
        return None
    return "yes" if COUNTRY_ALIASES[place] == country_code(str(res)) else "no"


# preferred region -> how offices / cities in it are written on forms
REGION_WORDS = {
    "california": ["california", "ca", "san francisco", "sf", "bay area", "san jose", "palo alto", "mountain view",
                   "sunnyvale", "menlo park", "redwood city", "oakland", "berkeley", "santa clara", "cupertino",
                   "san mateo", "south san francisco", "los angeles", "la", "santa monica", "irvine", "san diego",
                   "sacramento", "silicon valley"],
    "boston": ["boston", "cambridge ma", "cambridge massachusetts", "somerville", "massachusetts", "ma"],
    "seattle": ["seattle", "bellevue", "redmond", "kirkland", "washington state", "wa"],
    "new york": ["new york", "nyc", "ny", "brooklyn", "manhattan"],
}


def _regions(text: str) -> set[str]:
    t = f" {_norm(text)} "
    return {r for r, words in REGION_WORDS.items() if any(f" {w} " in t for w in words)}


def office_option(preferred: Any, options: list[dict]) -> str | None:
    """The ONE option located in one of the user's preferred regions ('California, Boston, Seattle').
    Several matching offices, or none, leave the choice to the human."""
    prefs = {_norm(p) for p in re.split(r"[,;/]| and ", str(preferred or "")) if _norm(p)}
    want = set()
    for p in prefs:
        want |= {r for r in REGION_WORDS if p == r or p in REGION_WORDS[r]} or ({p} if p in REGION_WORDS else set())
    if not want:
        return None
    hits = [o["label"] for o in options if _norm(o["label"]) and _regions(o["label"]) & want]
    return hits[0] if len(hits) == 1 else None


# option texts that turn an innocuous-looking question into a policy one (consent, demographics)
POLICY_OPTION_MAX = 40
CONDITIONAL_RX = r"^\W*if (you )?(said|answered|selected|chose|checked|responded)\b"
CITIZEN_OPTION_RX = re.compile(r"\bcitizen|permanent resident|green card|\basylum\b|\brefugee\b|"
                               r"non-citizen national", re.I)
CONSENT_OPTION_RX = re.compile(r"\b(i )?(do not |don't )?(consent|agree|opt (in|out))\b", re.I)
DEMOGRAPHIC_OPTION_RX = re.compile(r"\bwomen\b|\blgbt|queer|\bblack\b|latin[aox@]|hispanic|indigenous|"
                                   r"native american|veteran|disab|first[- ]gen|\bshpe\b|\bnsbe\b|colorstack|"
                                   r"\bpoc\b|people of color|underrepresented|\bbipoc\b|asian american", re.I)


# ------------------------------------------------------------------ "how did you hear about us"
# answers.yaml known.how_heard = "discovery_source" (user_confirmed) means: state where THIS job was actually found,
# from the job's recorded source. Text fields get the description; select/radio fields get an option only when
# exactly one option matches the description or its category, otherwise the human picks.
HOW_HEARD_FROM_SOURCE = "discovery_source"
_SOURCE_TEXT = {
    "newgrad_list:simplify_newgrad": ("SimplifyJobs New-Grad-Positions list (GitHub)", "job_board"),
    "newgrad_jobs_export": ("newgrad-jobs.com", "job_board"),
    "atom:tokyodev": ("TokyoDev", "job_board"),
    "manual:japan_dev": ("Japan Dev", "job_board"),
}
_CATEGORY_WORDS = {
    "job_board": ["job board", "online job board", "job boards", "job site", "job website", "online job posting",
                  "internet job board", "other job board"],
    "company_site": ["company website", "company careers page", "careers page", "career site", "company site",
                     "our website", "careers website", "company career site"],
}


def discovery_answer(source: str | None) -> tuple[str, str] | None:
    """(text, category) for the recorded discovery source, or None when it cannot be stated truthfully."""
    s = (source or "").strip()
    if s in _SOURCE_TEXT:
        return _SOURCE_TEXT[s]
    kind = s.split(":", 1)[0]
    if kind in ("greenhouse", "lever", "ashby", "workday", "official"):
        return "Company careers page", "company_site"
    return None


def _how_heard_option(text: str, category: str, options: list[dict]) -> str | None:
    opt = match_option(text, options)
    if opt:
        return opt
    labels = [o["label"] for o in options if _norm(o["label"])]
    hits = [lb for lb in labels if any(_norm(lb) == w for w in _CATEGORY_WORDS[category])]
    if not hits and category == "company_site":
        # "Affirm's Career Site", "Career website": the employer's own careers page, named once
        hits = [lb for lb in labels if re.search(r"\bcareers? (site|website|page)\b|\bcompany (website|site)\b",
                                                 _norm(lb).replace("’", "'"))]
    return hits[0] if len(hits) == 1 else None


# ------------------------------------------------------------------ resolution
START_CONFLICT = "START_CONFLICT"


def start_conflict(f: FormField, answers: "Answers", country: str, today=None) -> str | None:
    """A form question that asks for a start before the user's confirmed availability: an eligibility mismatch
    to show before anything is sent. Unconfirmed availability is never assumed either way."""
    from job_agent.startdate import assess, parse_month
    value, _ = answers.get("start_date", country)
    avail = parse_month(value)
    if avail is None:
        return None
    sf = assess(f.label, f"{avail[0]}-{avail[1]:02d}", today)
    if sf.status != "incompatible":
        return None
    return f"{START_CONFLICT}: the form asks for a start before your confirmed availability (eligibility mismatch)"


def start_conflicts(resolutions: list["Resolution"]) -> list[str]:
    """Unacknowledged conflicts (the user has not listed the question as theirs to answer)."""
    return [r.field.label for r in resolutions if r.reason.startswith(START_CONFLICT + ":")]


ELIGIBILITY_KEYS = ("sponsorship", "work_authorization", "citizenship", "residency")


def _sensitive_hint(f: FormField, key: str, answers: "Answers", country: str, value: Any) -> tuple[Any, str]:
    """Reminder shown to the human for a sensitive question: for eligibility, the confirmed answer for exactly
    the country and timing the question asks about (never another country's answer); salary per country."""
    from job_agent.answer_bank import eligibility_context, eligibility_hint
    sug = export_control_hint(f, answers)
    if sug is not None:
        return sug, " [export control: suggested from your confirmed citizenship/residence; check the wording]"
    if key in ELIGIBILITY_KEYS:
        ctx = eligibility_context(f.label, country)
        if ctx.ambiguous:
            return None, f" [{ctx.reason}]"
        return eligibility_hint(answers.data, ctx), f" [{ctx.intent}, {ctx.country}]"
    if key == "salary":
        e = ((answers.data.get("salary") or {}).get("by_country") or {}).get(country) or {}
        if isinstance(e, dict) and e.get("status") in USABLE and e.get("value"):
            return f"{e['value']} ({e.get('currency', '?')})", f" [{country}]"
        return None, f" [{country}]"
    return value, ""


def _language(f: FormField, answers: "Answers") -> tuple[Any, str] | None:
    from job_agent.answer_bank import language_option, language_question
    lang = language_question(f.label)
    if not lang:
        return None
    e = (answers.data.get("languages") or {}).get(lang) or {}
    if not (isinstance(e, dict) and e.get("status") in USABLE and e.get("value")):
        return None, ""
    level = str(e["value"])
    if f.options:
        return language_option(level, f.options), f"answers.languages.{lang}"
    return level.capitalize(), f"answers.languages.{lang}"


# ------------------------------------------------------------------ previous employment, export control, transcript
CORP_WORDS = {"inc", "llc", "ltd", "corp", "corporation", "co", "company", "group", "the", "plc", "gmbh", "limited",
              "holdings", "technologies", "technology", "labs"}


def _employer_core(name: str) -> str:
    return " ".join(w for w in _norm(name).split() if w not in CORP_WORDS)


def previously_employed_block(label: str, employer: str | None, answers: Answers) -> str | None:
    """Why the company-specific default ("No, never worked here") must NOT be used, or None when it may be.
    It applies only to a question about THIS employer, and never when the employer is in the history."""
    t, core = _norm(label), _employer_core(employer or "")
    named = bool(core) and re.search(rf"\b{re.escape(core)}\b", t) is not None
    us = re.search(r"\b(this company|our company|with us|for us|at our (firm|company))\b", t) is not None
    if not (named or us):
        return "general employment question (not about this employer): you answer it"
    if not core:
        return "employer unknown: you answer it"
    e = (answers.data.get("known") or {}).get("previously_employed") or {}
    for h in e.get("history_employers") or []:
        hc = _employer_core(str(h))
        if hc and (hc == core or re.search(rf"\b{re.escape(hc)}\b", core) or re.search(rf"\b{re.escape(core)}\b", hc)):
            return "this employer appears in your employment history: you answer it"
    return None


COUNTRY_WORDS = {"CN": ("china", "chinese", "prc", "people's republic"), "US": ("united states", "u.s.", "usa"),
                 "UK": ("united kingdom", "u.k.", "britain"), "NL": ("netherlands",), "DE": ("germany",),
                 "JP": ("japan",), "IE": ("ireland",), "CA": ("canada",), "AU": ("australia",),
                 "NZ": ("new zealand",)}
SANCTIONS_RX = r"sanction|export control|embargo"


def _mentions(text: str, words) -> bool:
    return any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text.lower()) for w in words)


def export_control_hint(f: FormField, answers: Answers) -> str | None:
    """Suggested option for a sanctions / export-control declaration, from the user's confirmed declaration that
    no such restriction applies plus confirmed citizenship and residence. Only an exact, single "None of the
    above" (or the follow-up's "Not applicable ... none of the above") option; never when another option names
    a country the user is a citizen or resident of. The human still answers (legal declaration)."""
    e = (answers.data.get("legal") or {}).get("export_control_restricted") or {}
    if not (isinstance(e, dict) and e.get("status") in USABLE and str(e.get("value")).lower() == "no"):
        return None
    labels, t = [o.get("label", "") for o in f.options], f.label.lower()
    if re.search(r"other than\W{0,3}none of the above", t):
        hits = [lb for lb in labels if re.search(r"^\s*not applicable\b.*none of the above", lb, re.I)]
        return hits[0] if len(hits) == 1 else None
    if not re.search(SANCTIONS_RX, t) or re.search(r"security clearance|clearance level", t):
        return None
    nones = [lb for lb in labels if re.fullmatch(r"\s*none of the (above|these)\.?\s*", lb, re.I)]
    if len(nones) != 1:
        return None
    mine = [w for sec in ("citizenship", "residency") for c, x in (answers.data.get(sec) or {}).items()
            if isinstance(x, dict) and x.get("status") in USABLE and str(x.get("value")).lower() == "yes"
            for w in COUNTRY_WORDS.get(str(c).upper(), ())]
    if not mine or any(_mentions(lb, mine) for lb in labels if lb not in nones):
        return None
    return nones[0]


def transcript_requirement(label: str) -> str:
    """official | unofficial | any, from the question wording."""
    t = (label or "").lower()
    if re.search(r"unofficial[^.;]{0,40}\bnot\b[^.;]{0,15}accepted|no unofficial", t):
        return "official"
    un, off = re.search(r"\bunofficial\b", t) is not None, re.search(r"\bofficial\b", t) is not None
    if un and off:
        return "any"
    return "unofficial" if un else "official" if off else "any"


def transcript_level(label: str) -> str | None:
    """undergraduate | graduate | current | None (no level stated)."""
    t = (label or "").lower()
    if re.search(r"\bundergrad|\bbachelor|\bb\.?s\.? transcript", t):
        return "undergraduate"
    if re.search(r"\bgraduate\b|\bmaster|\bph\.?d\b|\bpostgrad", t):
        return "graduate"
    if re.search(r"\bcurrent\b|\bmost recent\b", t):
        return "current"
    return None


def _transcript(f: FormField, kind: FieldKind, answers: Answers) -> Resolution:
    from job_agent.util import sha256_file
    need, level = transcript_requirement(f.label), transcript_level(f.label)
    if not f.required:
        return Resolution(f, kind, "transcript", "skip", reason=f"optional transcript ({need}): not attached")
    docs = answers.transcripts()
    if level in ("undergraduate", "graduate"):
        lv = [d for d in docs if d.get("level") == level]
        if not lv:
            have = sorted({str(d.get("level") or "level not recorded") for d in docs})
            return Resolution(f, kind, "transcript", "needs_human",
                              reason=f"{level} transcript required; your registered transcript is "
                                     f"{', '.join(have) or 'missing'}: not substituted")
        docs = lv
    fit = [d for d in docs if need == "any" or d.get("kind") == need]
    if len(fit) != 1:
        other = sorted({str(d.get("kind")) for d in docs} - {need})
        why = (f"{need} transcript required; your saved transcript is {', '.join(other)}: not substituted without "
               "your confirmation" if not fit and other else "no confirmed transcript is registered"
               if not fit else "several registered transcripts fit: you choose")
        return Resolution(f, kind, "transcript", "needs_human", reason=why)
    d = fit[0]
    p = answers.doc_path(d)
    if answers.root is not None and not p.resolve().is_relative_to((answers.root / "profile" / "documents").resolve()):
        return Resolution(f, kind, "transcript", "needs_human",
                          reason="registered transcript is outside profile/documents: not uploaded")
    if not p.is_file():
        return Resolution(f, kind, "transcript", "needs_human", reason="registered transcript file is missing")
    if d.get("sha256") and sha256_file(p) != d["sha256"]:
        return Resolution(f, kind, "transcript", "needs_human",
                          reason="registered transcript changed on disk since it was registered: re-register it")
    return Resolution(f, kind, "transcript", "upload", value=str(p),
                      source=f"registered {d.get('kind')} transcript ({d.get('id')})")


def resolve(fields: list[FormField], answers: Answers, country: str, resume_pdf: Path | None,
            discovery_source: str | None = None, today=None, employer: str | None = None) -> list[Resolution]:
    from job_agent.answer_bank import is_company_specific, load_bank, match_bank
    bank = load_bank(answers.data)
    out: list[Resolution] = []
    for f in fields:
        kind, key = classify_field(f)
        conflict = start_conflict(f, answers, country, today) if key == "start_commitment" else None
        if answers.is_human_field(f):
            # listed by the user for this job: never typed by the tool; the user completes it in the window
            out.append(Resolution(f, kind, key, "human_at_submit" if f.required else "skip",
                                  reason=("START_CONFLICT_ACKNOWLEDGED (listed by you): " if conflict else "")
                                  + "you complete this in the browser (listed in this job's override file)"))
            continue
        if conflict:
            out.append(Resolution(f, kind, key, "human_at_submit" if f.required else "skip", reason=conflict))
            continue
        ov = answers.override(f)
        if kind == "file":
            if key == "transcript":
                out.append(_transcript(f, kind, answers))
            elif key == "resume" and resume_pdf is not None:
                out.append(Resolution(f, kind, key, "upload", value=str(resume_pdf), source="validated resume PDF"))
            else:
                out.append(Resolution(f, kind, key, "needs_human" if f.required else "skip",
                                      reason="no confirmed file for this upload"))
            continue
        if ov is not None:
            value, src = ov, "per-job override (user)"
        elif key:
            value, src = answers.get(key, country)
        else:
            value, src = None, ""
        if kind == "sensitive":
            # AGENTS.md hard rule: eligibility, legal, salary and demographic questions are never answered by the
            # tool, even with a saved answer. Required ones are answered by the human in the visible window right
            # before they click Submit; optional ones are left blank.
            hint, ctx = _sensitive_hint(f, key, answers, country, value)
            out.append(Resolution(f, kind, key, "human_at_submit" if f.required else "skip",
                                  reason=f"{key}{ctx}: you answer this yourself before submitting"
                                  + ("" if f.required else " (optional; left blank)"),
                                  suggested=hint))
            continue
        if ov is None and kind in ("unknown", "free_text"):
            lang = _language(f, answers)
            if lang is not None:
                value, src = lang
                if value is None:
                    out.append(Resolution(f, kind, "language", "needs_human" if f.required else "skip",
                                          reason="no confirmed level for this language that matches one option"))
                    continue
                if f.options:
                    out.append(Resolution(f, kind, "language", "fill", value=value, option=value, source=src))
                else:
                    out.append(Resolution(f, kind, "language", "fill", value=str(value), source=src))
                continue
            if is_company_specific(f.label, employer):
                mr = _memory_resolution(f, kind, answers, country, employer, today)
                if mr is not None:                       # the SAME employer's same question, written by you
                    out.append(mr)
                    continue
                out.append(Resolution(f, kind, "motivation_company", "needs_human" if f.required else "skip",
                                      reason="company-specific question: run `draft-answers` for a reviewed draft, "
                                             "or answer it in this job's override file"))
                continue
            m = match_bank(f.label, bank, country, employer)
            if m is not None:
                key, value = f"bank:{m.entry.id}", m.entry.value
                src = f"answer bank {m.entry.id} ({m.entry.status}, verified {m.entry.last_verified}, " \
                      f"match {m.score})"
        if key == "how_heard" and ov is None and str(value or "").strip().lower() == HOW_HEARD_FROM_SOURCE:
            found = discovery_answer(discovery_source)
            if found is None:
                out.append(Resolution(f, kind, key, "needs_human" if f.required else "skip",
                                      reason="discovery source cannot be stated for this job"))
                continue
            text, category = found
            if f.options:
                opt = _how_heard_option(text, category, f.options)
                if opt is None:
                    out.append(Resolution(f, kind, key, "needs_human" if f.required else "skip", suggested=text,
                                          reason="discovery source matches no single option"))
                else:
                    out.append(Resolution(f, kind, key, "fill", value=text, option=opt,
                                          source=f"discovery source {discovery_source}"))
            elif f.widget == "custom":
                out.append(Resolution(f, kind, key, "fill", value=text, option=None,
                                      source=f"discovery source {discovery_source}"))
            else:
                out.append(Resolution(f, kind, key, "fill", value=text, source=f"discovery source {discovery_source}"))
            continue
        if key == "located_in" and ov is None:
            value, src = located_in_answer(f.label, answers), "derived from answers.identity.country_of_residence"
        if key == "gpa" and ov is None and re.search(r"\bmajor\b|\bin your major|\bdepartment", f.label, re.I):
            out.append(Resolution(f, kind, key, "needs_human" if f.required else "skip",
                                  reason="major GPA is not your confirmed cumulative GPA"))
            continue
        if key == "previously_employed" and ov is None:
            why = previously_employed_block(f.label, employer, answers)
            if why:
                out.append(Resolution(f, kind, key, "needs_human" if f.required else "skip", reason=why))
                continue
        if key == "offers_deadlines" and value is None:
            out.append(Resolution(f, kind, key, "needs_human" if f.required else "skip",
                                  reason="offers/deadlines: no current confirmed 'No' for both (re-confirm it in "
                                         "APPLICATION_PROFILE.md when it is older than its max_age_days, or answer)"))
            continue
        if value is None and ov is None and kind != "sensitive" and key not in TEMPLATE["identity"]:
            mr = _memory_resolution(f, kind, answers, country, employer, today)
            if mr is not None:
                out.append(mr)
                continue
        if value is None:
            out.append(Resolution(f, kind, key, "needs_human" if f.required else "skip",
                                  reason=f"no confirmed answer for {key or 'this question'}"))
            continue
        if month_only(value) and (f.type == "date" or EXACT_DATE_LABEL_RX.search(f.text)):
            out.append(Resolution(f, kind, key, "needs_human" if f.required else "skip", suggested=value,
                                  reason="date field: only the month is confirmed; no exact day is invented"))
            continue
        if f.widget == "custom":
            # options of a custom dropdown are only known once it is opened: the engine opens it, picks the one
            # option that matches this confirmed value and verifies the displayed selection, else stops for you
            out.append(Resolution(f, kind, key, "fill", value=value, option=None, source=src))
            continue
        if f.options:
            # a per-job answer written by the user names the option itself: plain matching
            if key == "graduation_season" and ov is None:
                opt = season_option(value, f.options)
            elif key == "previously_employed" and ov is None and str(value).lower() == "no":
                # "No" or a sentence such as "I have not previously been employed at X": exactly one negative option
                opt = match_option(value, f.options)
                if opt is None:
                    neg = [o["label"] for o in f.options
                           if re.search(r"\b(have not|haven't|never|not previously|no)\b", o["label"], re.I)]
                    opt = neg[0] if len(neg) == 1 else None
            elif key == "degree" and ov is None:
                opt = match_option(value, f.options) or degree_option(value, f.options)
            elif key == "graduation_date" and ov is None:
                # "Expected graduation date?" offered as seasons ("Spring/Summer 2027"): the confirmed season
                # (or the one derived from the confirmed month; December stays unknown) picks the one option
                opt = match_option(value, f.options) or season_option(answers.get("graduation_season", country)[0],
                                                                      f.options)
            elif key == "office_preference" and ov is None:
                opt = office_option(value, f.options)
            elif key == "gpa" and ov is None:
                opt = match_option(value, f.options) or gpa_option(value, f.options)
            elif key == "location" and ov is None:
                opt = location_option(value, f.options)
            else:
                opt = match_option(value, f.options)
            if opt is None:
                # the raw answer stays out of the reason (reasons reach logs/events); it is kept as a hint
                out.append(Resolution(f, kind, key, "needs_human" if f.required else "skip", suggested=value,
                                      reason="saved answer matches no single option"))
                continue
            out.append(Resolution(f, kind, key, "fill", value=value, option=opt, source=src))
        else:
            out.append(Resolution(f, kind, key, "fill", value=str(value), source=src))
    return out


# ------------------------------------------------------------------ validation (answers-check)
# What a first US application needs from the user. Values are never printed, only keys and statuses.
PILOT_REQUIRED = {"identity": ("first_name", "last_name", "email", "phone", "city", "country_of_residence",
                               "school", "degree", "graduation_date"),
                  "known": ("start_date", "how_heard", "relocation")}
PILOT_RECOMMENDED = {"identity": ("linkedin", "github", "preferred_name"),
                     "known": ("onsite", "previously_employed"),
                     "demographics": ("policy",)}
YES_NO = {"yes", "no"}
# Optional per-country detail, shown to the human at submit time only (eligibility fields are never auto-filled).
# "unknown" stays unknown: it is never turned into "no".
ELIGIBILITY_DETAIL_KEYS = {"current", "at_start", "immediate", "future"}
ELIGIBILITY_DETAIL_VALUES = {"yes", "no", "unknown", "depends"}


@dataclass
class AnswersReport:
    exists: bool
    missing_required: list[str] = field(default_factory=list)
    missing_recommended: list[str] = field(default_factory=list)
    eligibility_missing: list[str] = field(default_factory=list)   # always answered by you at submit time
    confirmed: list[str] = field(default_factory=list)
    from_master: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def pilot_ready(self) -> bool:
        return self.exists and not self.missing_required and not self.problems


def check_answers(path: Path, countries: tuple[str, ...] = ("US",)) -> AnswersReport:
    """Validate profile/answers.yaml against what forms need. Never invents or derives a value."""
    if not path.is_file():
        rep = AnswersReport(False)
        rep.missing_required = [f"{s}.{k}" for s, ks in PILOT_REQUIRED.items() for k in ks]
        rep.eligibility_missing = [f"{s}.{c}" for s in ("work_authorization", "sponsorship") for c in countries]
        rep.problems.append("profile/answers.yaml does not exist: run `answers-init`, then fill it in")
        return rep
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        return AnswersReport(True, problems=[f"answers.yaml is not valid YAML ({exc.__class__.__name__})"])
    rep = AnswersReport(True)
    allowed = USABLE | {"unconfirmed", "fixed"}

    def state(section: str, key: str) -> str:
        e = (data.get(section) or {}).get(key)
        if not isinstance(e, dict):
            return "absent"
        st, val = e.get("status"), e.get("value")
        if st not in allowed:
            rep.problems.append(f"{section}.{key}: unknown status {st!r} (use user_confirmed)")
            return "bad"
        if st in USABLE and val in (None, ""):
            rep.problems.append(f"{section}.{key}: status {st} but no value")
            return "bad"
        if st == "unconfirmed" and val not in (None, ""):
            rep.problems.append(f"{section}.{key}: has a value but is still unconfirmed (it will not be used; "
                                "set status: user_confirmed if it is right)")
            return "unconfirmed"
        return st

    for want, target in ((PILOT_REQUIRED, rep.missing_required), (PILOT_RECOMMENDED, rep.missing_recommended)):
        for section, keys in want.items():
            for k in keys:
                st = state(section, k)
                name = f"{section}.{k}"
                if st == "user_confirmed":
                    rep.confirmed.append(name)
                elif st == "from_master":
                    rep.from_master.append(name)
                elif st != "bad":
                    target.append(name)
    for section in ("work_authorization", "sponsorship"):
        for c in countries:
            st = state(section, c)
            e = (data.get(section) or {}).get(c) or {}
            if st == "user_confirmed":
                rep.confirmed.append(f"{section}.{c}")
                if str(e.get("value")).strip().lower() not in YES_NO:
                    rep.problems.append(f"{section}.{c}: value must be yes or no")
            elif st != "bad":
                rep.eligibility_missing.append(f"{section}.{c}")
            for k, v in (e.get("detail") or {}).items():
                if k not in ELIGIBILITY_DETAIL_KEYS or str(v).strip().lower() not in ELIGIBILITY_DETAIL_VALUES:
                    rep.problems.append(f"{section}.{c}.detail.{k}: use keys {sorted(ELIGIBILITY_DETAIL_KEYS)} "
                                        f"with values {sorted(ELIGIBILITY_DETAIL_VALUES)}")
    return rep

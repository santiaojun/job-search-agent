"""Outreach email writing guidelines (user-approved 2026-12-15) and the composer that follows them.

GUIDELINES (permanent; every generated startup email follows them, ``style_check`` enforces the checkable ones)
  1. Warm, polite, professional and natural: a graduate student personally reaching out to a startup they are
     genuinely interested in. No mechanical or repetitive sentences, no exaggerated claims, no excessive flattery.
  2. Greeting: "Dear <First Name>," only when the recipient's name is verified; otherwise "Dear <Company> Team,".
     Never "Hi there".
  3. Introduction: the user's confirmed intro sentence (answers.yaml outreach.intro), once.
  4. Say naturally how the company or opportunity was found (the record's own source: hiring post, launch post).
  5. One specific, verified reason for interest in the product or technology (the company's own description).
  6. Two or three relevant capabilities or verified project experiences (profile/outreach_evidence.yaml, every
     phrase traced to approved facts and, for projects, present on the attached resume), not a list of skills.
  7. Background beyond keywords: for design / CAD / creative-tool companies, the confirmed multidisciplinary path
     (landscape architecture, interaction design, computer science, from the user_confirmed education entries)
     alongside engineering; for user-facing or full-stack roles, the Interaction Design graduate degree.
  8. Availability from candidate.available_from, open to international relocation, subject to work authorization.
  9. Mention the attached resume once. Profile links (GitHub, LinkedIn: confirmed values only, never guessed) live
     ONLY in the one standard signature, never repeated in the body; regenerating never adds a second signature.
 10. A polite invitation to connect and thanks for the recipient's time and consideration. Unless the contact's
     recruiting / hiring role is printed on the source page, one courteous line asks to be pointed to the right
     person (REDIRECT; REDIRECT_EXPLORATORY for exploratory outreach) - never implying the address may be wrong.
 11. About 130-200 words (flexible when appropriate).
 12. No public opening (signals / exploratory): interest in potential future opportunities only; never imply hiring.
 13. The confirmed pitch is a factual foundation, not a paragraph to paste: wording adapts per company.
 14. Company, recipient, product, job posting, project evidence and resume attachment always belong to the same
     record. Nothing is invented; anything unverified is left out.
 15. Project descriptions are short and tied to what the company actually builds (the evidence's ``short`` form);
     no implementation detail lists in a cold email.
 16. The resume PDF itself is attached to the Gmail draft under the external name ``<First>_<Last>_Resume.pdf``
     (internal versions, hashes and application records are unchanged); the draft is read back and its single
     attachment must carry that name and the approved resume's SHA-256.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

WORDS_MIN, WORDS_MAX = 120, 220          # guideline 11 (130-200) with a little flexibility
URL_RX = re.compile(r"https?://\S+")
FLATTERY_RX = re.compile(r"\b(amazing|incredible|revolutionary|world[- ]class|best[- ]in[- ]class|groundbreaking|"
                         r"game[- ]chang\w*|visionary|huge fan|dream (job|company)|blown away)\b", re.I)
APPROVED = ("approved_master", "user_confirmed")

COMPANY_TAGS = {
    "ai": r"\b(ai|llms?|agents?|agentic|ml|machine learning|models?|inference|gpt|gemini)\b",
    "agents": r"\b(agents?|agentic|mcp)\b",
    "backend": r"\b(back[- ]?end|apis?|services?|servers?|databases?|ledger|payments?)\b",
    "infra": r"\b(infra(structure)?|cloud|vms?|compute|gpus?|cpus?|platform|distributed|scal\w+|edge)\b",
    "fullstack": r"\b(full[- ]?stack|front[- ]?end|web|react|typescript)\b",
    "devtools": r"\b(cli|developers?|devtools?|ci/cd|sdk|mcp|tooling)\b",
    "data": r"\b(data|signals?|evidence|pipelines?|analytics)\b",
    "design": r"\b(cad|ux|ui|user experience|user interfaces?|design (studio|tools?|software)|product design|"
              r"creative tools?)\b",
    "automation": r"\b(automat\w+|workflows?)\b",
    "reliability": r"\b(reliab\w+|fraud|secur\w+|uptime|fault)\b",
}
GERUND = {"make": "making", "help": "helping", "turn": "turning", "run": "running", "automate": "automating",
          "give": "giving", "enable": "enabling", "power": "powering", "let": "letting"}
DROP_VERB = {"build", "develop", "create", "design", "provide", "offer"}
CUT_RX = re.compile(r",\s*(?:instead of|powered by|using|with|so that|which|while)\b|\s+[–—-]\s+|;|:\s", re.I)


REDIRECT = ("If you are not the right person to contact regarding engineering opportunities, I would be grateful if "
            "you could point me in the right direction.")
REDIRECT_EXPLORATORY = ("If someone else on your team would be a more appropriate contact, I would greatly appreciate "
                        "your guidance.")


@dataclass
class Profile:
    name: str
    intro: str
    github: str
    design_degree: str
    relocation_international: bool
    pitch: str
    linkedin: str = ""
    attachment_name: str = "Resume.pdf"
    disciplines: list[str] = field(default_factory=list)
    evidence: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ loading (confirmed values only)
def _confirmed(node) -> object | None:
    return node.get("value") if isinstance(node, dict) and node.get("status") in ("user_confirmed", "approved") \
        else None


def load_evidence(path: Path, facts: dict[str, dict]) -> tuple[list[dict], list[str]]:
    """Evidence phrases whose every cited fact exists and is approved; problems for the rest."""
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []
    except OSError:
        return [], [f"no evidence file at {path}"]
    return load_evidence_from(raw, facts)


def load_evidence_from(raw: list[dict], facts: dict[str, dict]) -> tuple[list[dict], list[str]]:
    ok, bad = [], []
    for e in raw:
        ids = e.get("facts") or []
        missing = [i for i in ids if (facts.get(i) or {}).get("status") not in APPROVED]
        phrase = " ".join(str(e.get("phrase") or "").split())
        short = " ".join(str(e.get("short") or "").split())
        src_digits = set(re.findall(r"\d+", " ".join((facts.get(i) or {}).get("text", "") for i in ids)))
        extra_digits = set(re.findall(r"\d+", phrase + " " + short)) - src_digits
        if not ids or missing or not phrase or extra_digits:
            bad.append(f"evidence {e.get('id')}: dropped ({'unapproved facts ' + str(missing) if missing else ''}"
                       f"{'numbers not in its facts ' + str(sorted(extra_digits)) if extra_digits else ''})")
            continue
        ok.append({**e, "long": phrase.rstrip("."), "phrase": (short or phrase).rstrip(".")})   # guideline 15
    return ok, bad


def load_facts(path: Path) -> dict[str, dict]:
    try:
        d = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except OSError:
        return {}
    items = d.get("facts", d) if isinstance(d, dict) else d
    if isinstance(items, dict):
        items = [{"id": k, **v} for k, v in items.items() if isinstance(v, dict)]
    return {f["id"]: f for f in items or [] if isinstance(f, dict) and f.get("id")}


DISCIPLINES = (("landscape architecture", r"landscape architecture"), ("interaction design", r"interaction design"),
               ("computer science", r"computer science"))
LINKEDIN_RX = re.compile(r"^https://(www\.)?linkedin\.com/in/[A-Za-z0-9_%-]+/?$")
GITHUB_RX = re.compile(r"^https://github\.com/[A-Za-z0-9-]+/?$")


def disciplines(education: list) -> list[str]:
    """Fields of study from user_confirmed education entries, in chronological order (oldest first)."""
    rows = [e for e in education or [] if isinstance(e, dict) and e.get("status") in APPROVED]
    rows.sort(key=lambda e: str(e.get("dates") or "")[-4:])
    out = []
    for e in rows:
        for label, rx in DISCIPLINES:
            if re.search(rx, str(e.get("degree") or ""), re.I) and label not in out:
                out.append(label)
    return out


def attachment_filename(first: str, last: str) -> str:
    safe = lambda s: re.sub(r"[^A-Za-z0-9-]+", "", s or "")          # noqa: E731
    return "_".join(x for x in (safe(first), safe(last), "Resume") if x) + ".pdf"


def load_profile(cfg, answers: dict) -> Profile:
    out = answers.get("outreach") or {}
    ident = answers.get("identity") or {}
    first = _confirmed(ident.get("preferred_name")) or _confirmed(ident.get("first_name")) or ""
    last = _confirmed(ident.get("last_name")) or ""
    name = f"{first} {last}".strip()
    facts = load_facts(cfg.path(cfg.paths.facts))
    ev, problems = load_evidence(cfg.path("profile/outreach_evidence.yaml"), facts)
    p = Profile(name=name, intro=str(_confirmed(out.get("intro")) or ""), github=str(_confirmed(ident.get("github"))
                or ""), design_degree=str(_confirmed(out.get("design_degree")) or ""),
                relocation_international=bool(_confirmed(out.get("relocation_international"))),
                pitch=str(_confirmed(out.get("pitch")) or ""), evidence=ev, problems=problems,
                linkedin=str(_confirmed(ident.get("linkedin")) or ""),
                attachment_name=attachment_filename(str(_confirmed(ident.get("first_name")) or first), str(last)),
                disciplines=disciplines(answers.get("education") or []))
    for k in ("name", "intro"):
        if not getattr(p, k):
            p.problems.append(f"outreach style: {k} is not confirmed")
    if p.github and not GITHUB_RX.match(p.github):
        p.problems.append("outreach style: the confirmed GitHub value is not a github.com profile URL")
    if not p.linkedin:
        p.problems.append("outreach style: no confirmed LinkedIn URL (identity.linkedin): ask the user once; "
                          "never guess it")
    elif not LINKEDIN_RX.match(p.linkedin):
        p.problems.append("outreach style: the confirmed LinkedIn value is not a linkedin.com/in/ profile URL")
    return p


# ------------------------------------------------------------------ signature (guideline 9)
SIGN_OFF = "Best regards,"
_LINK_LINE_RX = re.compile(r"^\s*(GitHub|LinkedIn)\s*:.*$", re.I | re.M)


def signature(profile: Profile) -> str:
    lines = [SIGN_OFF, profile.name]
    if profile.github:
        lines.append(f"GitHub: {profile.github}")
    if profile.linkedin:
        lines.append(f"LinkedIn: {profile.linkedin}")
    return "\n".join(lines)


def split_signature(body: str) -> tuple[str, str]:
    """(text before the sign-off, the sign-off block) - the sign-off is the LAST closing line."""
    m = None
    for m in re.finditer(r"(?m)^(?:Best regards|Kind regards|Sincerely|Best),\s*$", body or ""):
        pass
    if m is None:
        return body or "", ""
    return body[:m.start()].rstrip(), body[m.start():].strip()


def with_signature(body: str, profile: Profile) -> str:
    """The body with exactly one standard signature: any earlier sign-off and stray profile-link lines are
    replaced, so applying it twice changes nothing."""
    text, _ = split_signature(body)
    text = _LINK_LINE_RX.sub("", text).rstrip()
    return f"{text}\n\n{signature(profile)}\n"


# ------------------------------------------------------------------ pieces
def company_tags(*texts: str) -> set[str]:
    t = " ".join(x or "" for x in texts)
    return {tag for tag, rx in COMPANY_TAGS.items() if re.search(rx, t, re.I)}


def interest_phrase(company_name: str, product: str | None) -> str:
    """'Zoo is an early-stage startup building AI-native CAD software ...' -> 'AI-native CAD software ...'.
    Only the company's own words, shortened at a clause boundary; '' when nothing usable."""
    p = " ".join((product or "").split()).rstrip(".")
    if not p.lower().startswith(company_name.lower() + " "):
        return ""
    rest = p[len(company_name) + 1:]
    m = re.match(r"(?i)^(?:is|are)\s+(?:an?\s+|the\s+)?(?:[\w-]+\s+){0,3}?(?:building|developing|creating|making)\s+(.+)",
                 rest)
    if m:
        phrase = m.group(1)
    elif (m := re.match(r"(?i)^(?:is|are)\s+(?:an?\s+|the\s+)?(.+)", rest)):
        phrase = m.group(1)
    else:
        verb, _, obj = rest.partition(" ")
        v = verb.lower()
        base = next((b for b in (v, v[:-1], v[:-2]) if b in GERUND or b in DROP_VERB), None)
        if base is None or not obj:
            return ""
        phrase = obj if base in DROP_VERB else f"{GERUND[base]} {obj}"
    phrase = CUT_RX.split(phrase)[0].strip(" ,")
    if len(phrase) > 150:                                       # keep it readable: stop at the last comma before
        phrase = phrase[:150].rsplit(",", 1)[0]
    return phrase if len(phrase.split()) >= 3 else ""


def possessive(name: str) -> str:
    return name + ("'" if name.endswith("s") else "'s")


def select_evidence(evidence: list[dict], tags: set[str], resume_projects: set[str] | None, n: int = 3) -> list[dict]:
    """Best-matching phrases (by shared tags), one per project / employer, only projects on the attached resume."""
    def usable(e):
        return not e.get("project") or resume_projects is None or e["project"] in resume_projects
    scored = sorted((e for e in evidence if usable(e)),
                    key=lambda e: (-len(tags & set(e.get("tags") or [])), evidence.index(e)))
    out, groups = [], set()
    for e in scored:
        g = e.get("project") or (e.get("facts") or [""])[0].split(".")[1]
        if g in groups or not tags & set(e.get("tags") or []):
            continue
        out.append(e)
        groups.add(g)
        if len(out) == n:
            break
    return out


def _month(date: str | None) -> str:
    from datetime import datetime
    try:
        return datetime.strptime(str(date)[:10], "%Y-%m-%d").strftime("%B %Y")
    except ValueError:
        return ""


def discovery_sentence(rec, company, signals: list, name: str) -> str:
    src = (company["discovery_source"] or "").lower() if "discovery_source" in company.keys() else ""
    sig = signals[0] if signals else None
    when = _month(sig["signal_date"]) if sig else ""
    if "who is hiring" in src or (sig and sig["kind"] == "founder_post"):
        where = f"the {when} Hacker News \"Who is hiring?\" thread" if when else "Hacker News"
        lead = f"I came across {name} through your post in {where}"
    elif "launch hn" in src:
        lead = f"I first learned about {name} through your Launch HN post" + (f" in {when}" if when else "")
    elif "show hn" in src:
        lead = f"I first learned about {name} through your Show HN post" + (f" in {when}" if when else "")
    else:
        lead = f"I have been learning about {name} and its work"
    if rec["category"] == "ACTIVE_HIRING":         # a missing title blocks the draft (outreach.validate)
        title = (rec["job_title"] or "").strip()
        return f"{lead}, and I would be glad to be considered for " + (f"the {title} role." if title else
                                                                         "an engineering role on your team.")
    if rec["category"] == "HIRING_SIGNALS":
        return f"{lead}, and I wanted to introduce myself in case there could be a fit on your engineering team."
    return (f"{lead}. Although I did not see a current opening, I wanted to reach out about potential future "
            "engineering opportunities.")


def _interest_link(tags: set[str]) -> str:
    """Ties the company's work to the user's confirmed interests (from the pitch), or ''."""
    if "ai" in tags or "agents" in tags:
        return ", which connects closely with my interest in building practical AI-powered products"
    if tags & {"automation", "devtools", "reliability"}:
        return ", which connects closely with my interest in reliable automation systems"
    return ""


def _join_evidence(ev: list[dict]) -> str:
    if not ev:
        return ""
    s = f"In my recent work, I {ev[0]['phrase']}."
    if len(ev) == 2:
        s += f" I also {ev[1]['phrase']}."
    elif len(ev) >= 3:
        s += f" I also {ev[1]['phrase']}, and I {ev[2]['phrase']}."
    return s


# ------------------------------------------------------------------ the email
def compose(rec, company, contact, signals: list, profile: Profile, availability: str,
            resume_projects: set[str] | None = None) -> tuple[str, str]:
    name = company["name"]
    cname = (contact["name"] or "").strip() if contact is not None else ""
    greeting = f"Dear {cname.split()[0]}," if cname else f"Dear {name} Team,"
    text = " ".join(str(company[k] or "") for k in ("product", "notes", "tech_alignment") if k in company.keys())
    tags = company_tags(text, rec["job_title"] or "", rec["job_requirements"] or "")
    role_tags = company_tags(rec["job_title"] or "")
    phrase = interest_phrase(name, company["product"])
    interest = (f"I was especially drawn to {possessive(name)} work on {phrase}{_interest_link(tags)}."
                if phrase else "")
    design = ""
    background = "design" in tags and len(profile.disciplines) >= 2
    if background:          # design / CAD / creative tools (guideline 7)
        design = (f"My background spans {_series(profile.disciplines)}, so I would bring a designer's perspective "
                  f"as well as engineering experience to {possessive(name)} tools.")
    elif profile.design_degree and ({"design"} & tags or "fullstack" in role_tags):
        design = (f"With a {profile.design_degree}, I pay close attention to how people actually use the software "
                  "I build.")
    reloc = " and am open to international relocation" if profile.relocation_international else ""
    avail = f"I am available for full-time opportunities starting in {availability}{reloc}, subject to work authorization."
    links = [k for k, v in (("GitHub", profile.github), ("LinkedIn", profile.linkedin)) if v]
    resume = ("I have attached my resume for your reference" +
              (f", and my {' and '.join(links)} {'profiles are' if len(links) > 1 else 'profile is'} linked below."
               if links else "."))
    from job_agent.attribution import hiring_contact
    redirect = "" if hiring_contact(contact) else (
        REDIRECT if rec["category"] in ("ACTIVE_HIRING", "HIRING_SIGNALS") else REDIRECT_EXPLORATORY)
    close = " ".join(x for x in ("I would welcome the chance to connect and learn more about your team.", redirect,
                                 "Thank you very much for your time and consideration.") if x)
    para1 = f"{profile.intro} {discovery_sentence(rec, company, signals, name)}"

    def body_for(ev):
        parts = (design, _join_evidence(ev)) if background else (_join_evidence(ev), design)
        paras = [greeting, para1, interest, " ".join(x for x in parts if x),
                 f"{avail} {resume}", close]
        return with_signature("\n\n".join(p for p in paras if p), profile)

    ev = select_evidence(profile.evidence, tags, resume_projects, n=3)
    target = WORDS_MAX - 15                                    # about 200 words (guideline 11)
    body = body_for(ev)
    while len(ev) > 2 and word_count(body) > target:           # three examples only when the length allows
        ev = ev[:-1]
        body = body_for(ev)
    # trim least important first: the interest link, a long second example, and only then the background sentence
    if word_count(body) > target and ", which connects" in interest:
        interest = interest.split(", which connects")[0] + "."
        body = body_for(ev)
    if word_count(body) > target and len(ev) == 2:
        pool = [e for e in select_evidence(profile.evidence, tags, resume_projects, n=6) if e is not ev[0]]
        shorter = sorted(pool, key=lambda e: len(e["phrase"].split()))
        for alt in shorter:
            if word_count(body_for([ev[0], alt])) <= target:
                ev = [ev[0], alt]
                break
        body = body_for(ev)
    if word_count(body) > target and design and background:     # design companies: keep the background (guideline 7)
        ev = ev[:1]
        body = body_for(ev)
    if word_count(body) > target and design and not background:
        design = ""
        body = body_for(ev)
    if rec["category"] == "ACTIVE_HIRING":
        subject = f"Interest in the {rec['job_title']} role at {name}"
    elif rec["category"] == "HIRING_SIGNALS":
        subject = f"Engineering opportunities at {name}"
    else:
        subject = f"Future engineering opportunities at {name}"
    return subject, body


def _series(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + (", and " if len(items) > 2 else " and ") + items[-1]


def word_count(body: str) -> int:
    """Words in the message itself (the signature block is not counted)."""
    text, _ = split_signature(body)
    return len(re.findall(r"[A-Za-z0-9][\w'’.-]*", URL_RX.sub("url", text)))


def signature_check(body: str, github: str = "", linkedin: str = "") -> list[str]:
    """One sign-off, each profile link exactly once and only in the signature."""
    p: list[str] = []
    if len(re.findall(r"(?m)^(?:Best regards|Kind regards|Sincerely|Best),\s*$", body or "")) > 1:
        p.append("duplicate signature")
    text, sig = split_signature(body or "")
    for label, url in (("GitHub", github), ("LinkedIn", linkedin)):
        if not url:
            continue
        key = url.rstrip("/").split("://", 1)[-1].lower()
        if key in text.lower():
            p.append(f"{label} link repeated in the body (it belongs in the signature only)")
        n = sig.lower().count(key)
        if n == 0:
            p.append(f"{label} link missing from the signature")
        elif n > 1:
            p.append(f"{label} link appears more than once in the signature")
    return p


def style_check(body: str, company_name: str, github: str = "", verified_name: str = "",
                linkedin: str = "") -> list[str]:
    """The checkable guidelines. Problems, or []."""
    p: list[str] = []
    first = body.strip().split("\n", 1)[0]
    want = f"Dear {verified_name.split()[0]}," if verified_name else f"Dear {company_name} Team,"
    if first != want:
        p.append(f"greeting should be '{want}'")
    if re.search(r"\bhi there\b", body, re.I):
        p.append("generic 'Hi there' greeting")
    n = word_count(body)
    if not WORDS_MIN <= n <= WORDS_MAX:
        p.append(f"length {n} words (aim for about 130-200)")
    text, _ = split_signature(body)
    if URL_RX.search(text):
        p.append("raw URLs in the body (profile links belong in the signature)")
    p += signature_check(body, github, linkedin)
    if not re.search(r"\bthank you\b", body, re.I):
        p.append("no thanks for the recipient's time")
    if not re.search(r"\bresume\b", body, re.I):
        p.append("the attached resume is not mentioned")
    if FLATTERY_RX.search(body):
        p.append("exaggerated or flattering wording")
    sents = [s.strip().lower() for s in re.split(r"(?<=[.!?])\s+", body) if len(s.strip()) > 20]
    if len(sents) != len(set(sents)):
        p.append("a sentence is repeated")
    return p

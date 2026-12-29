"""Startup outreach: companies, contacts, outreach records, validation, Gmail drafts, reconciliation, exports.

The database is the single source of truth. ``startup_outreach/`` (gitignored) holds generated exports only.

Categories
    ACTIVE_HIRING          a verified, relevant opening exists (job URL required, on the company's site or ATS)
    HIRING_SIGNALS         no matching opening; dated, sourced evidence of growth (funding, launch, founder post)
    EXPLORATORY_OUTREACH   no hiring evidence; product / technical alignment only. The email asks about future
                           engineering opportunities and never claims the company is hiring.
Rules enforced by ``validate`` before any draft exists
    * one company id, one contact id, one outreach id per record; contact, job and resume belong to that record
    * one contact per company for the first email (unique index); no second company email while one is open
    * the contact's email is publicly listed: an exact source URL is stored and verified (the address appears on
      that page), its domain is the company's domain (or a recorded alternate); never guessed or pattern-built
    * the body names this company and no other tracked company; the subject is not empty
    * non-ACTIVE categories carry no job title / job URL and the body claims no opening; ACTIVE needs both
    * the availability month in the body is the one in ``candidate.available_from``, and no other start month
    * the attached resume exists, is PDF_VALIDATED for some job, and its bytes match the recorded SHA-256
Never: sending (drafts only), invented contacts, companies, openings or emails.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

CATEGORIES = ("ACTIVE_HIRING", "HIRING_SIGNALS", "EXPLORATORY_OUTREACH")
DAILY_MIX = {"ACTIVE_HIRING": 2, "HIRING_SIGNALS": 2, "EXPLORATORY_OUTREACH": 1}
NO_OPENING = "No public opening found"
HIRING_STATUS = {"ACTIVE_HIRING": "Verified opening", "HIRING_SIGNALS": "Inferred growth signals (no public opening)",
                 "EXPLORATORY_OUTREACH": NO_OPENING}
HN_POST_OPENING = "Public opening (the company's Hacker News \"Who is hiring?\" post)"
REVIEW = ("RESEARCH", "READY_FOR_DRAFT", "DRAFTED_LOCAL", "DRAFTED_GMAIL", "NEEDS_CORRECTION", "SKIPPED", "CLOSED")
SENT_HIDDEN = "SENT_HIDDEN"            # archive_reason of a sent record: hidden from the default view, still tracked
EMAIL_RX = re.compile(r"^[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}$")
OPENING_CLAIM_RX = re.compile(r"\b(your|the) (open(ing)?|posted|advertised|listed) (role|position|job|opening)s?\b|"
                              r"\bthe (role|position) you (posted|are hiring for)\b|\byou(?:'re| are) hiring\b", re.I)
MONTH_YEAR_RX = re.compile(r"\b(january|february|march|april|may|june|july|august|september|october|november|"
                           r"december)\s+(20\d\d)\b", re.I)
# "Verify before sending" notes about the address itself: always derived from the contact's state (verified_at),
# so they can never contradict the Email source check
ADDRESS_UNVERIFIED = "contact email not verified on its public source page"
ADDRESS_NOTES = (ADDRESS_UNVERIFIED, "address not yet verified on its source page")
GENERIC_INBOX_RX = re.compile(r"^(info|hello|hi|contact|support|admin|sales|press|media|team|office|help|"
                              r"privacy|legal|security|billing|noreply|no-reply)@", re.I)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ ids
def norm_domain(url_or_domain: str) -> str:
    s = (url_or_domain or "").strip().lower()
    host = urlsplit(s if "//" in s else "https://" + s).hostname or ""
    return host[4:] if host.startswith("www.") else host


def company_id(domain: str) -> str:
    return "co_" + hashlib.sha256(norm_domain(domain).encode()).hexdigest()[:12]


def contact_id(cid: str, name: str, email: str | None) -> str:
    key = f"{cid}|{(email or '').lower()}|{' '.join((name or '').lower().split())}"
    return "ct_" + hashlib.sha256(key.encode()).hexdigest()[:12]


def outreach_id(day: str, cid: str, followup_of: str | None = None) -> str:
    base = hashlib.sha256(f"{cid}|{followup_of or ''}".encode()).hexdigest()[:8]
    return f"out_{day.replace('-', '')}_{base}" + ("_fu" if followup_of else "")


def availability_text(available_from: str | None) -> str | None:
    """'2030-06' -> 'June 2030' (the ONE source: candidate.available_from). Never an exact day."""
    m = re.fullmatch(r"(\d{4})-(\d{2})", available_from or "")
    return f"{calendar.month_name[int(m.group(2))]} {m.group(1)}" if m else None


def audit(repo, actor: str, action: str, entity: str = "", entity_id: str = "", detail: str = "") -> None:
    repo.conn.execute("INSERT INTO audit_log(ts, actor, action, entity, entity_id, detail) VALUES (?,?,?,?,?,?)",
                      (utc_now(), actor, action, entity, entity_id, detail[:2000]))


# ------------------------------------------------------------------ records
def upsert_company(repo, *, name: str, website: str, actor: str = "tool", **kw) -> str:
    dom = norm_domain(website)
    if not dom or "." not in dom:
        raise ValueError("a company needs its official website")
    cid = company_id(dom)
    now = utc_now()
    allowed = {"careers_url", "linkedin_url", "country", "location", "size", "funding_stage", "product",
               "tech_alignment", "sponsorship", "alt_domains", "discovery_source", "discovery_url", "status", "notes"}
    extra = {k: v for k, v in kw.items() if k in allowed and v not in (None, "")}
    if "alt_domains" in extra and isinstance(extra["alt_domains"], (list, tuple)):
        extra["alt_domains"] = ",".join(norm_domain(d) for d in extra["alt_domains"])
    row = repo.conn.execute("SELECT id FROM companies WHERE id=?", (cid,)).fetchone()
    with repo.tx():
        if row is None:
            cols = {"id": cid, "name": name.strip(), "domain": dom, "website": website.strip(), **extra,
                    "created_at": now, "updated_at": now}
            repo.conn.execute(f"INSERT INTO companies({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                              list(cols.values()))
        elif extra:
            sets = ", ".join(f"{k}=?" for k in extra)
            repo.conn.execute(f"UPDATE companies SET {sets}, updated_at=? WHERE id=?", [*extra.values(), now, cid])
        audit(repo, actor, "company_upsert", "company", cid, name)
    return cid


def add_signal(repo, cid: str, kind: str, summary: str, url: str, signal_date: str | None,
               verified_hiring: bool = False) -> None:
    if not url.startswith("http"):
        raise ValueError("every signal needs its source URL")
    repo.conn.execute("INSERT OR IGNORE INTO company_signals(company_id, kind, summary, url, signal_date, "
                      "verified_hiring, created_at) VALUES (?,?,?,?,?,?,?)",
                      (cid, kind, summary, url, signal_date, int(verified_hiring), utc_now()))


def add_contact(repo, cid: str, *, name: str, role: str, email: str | None, email_source_url: str | None,
                profile_url: str | None = None, provenance: str = "public_source", actor: str = "tool") -> str:
    """A contact from a public professional source. An email needs its exact source URL; it stays unverified
    (``needs_verification``) until ``verify_contact`` finds it on that page."""
    if email:
        if not EMAIL_RX.match(email):
            raise ValueError("not an email address")
        if provenance != "user_corrected" and not (email_source_url or "").startswith("http"):
            raise ValueError("an email address needs the exact public page where it is listed")
    ctid = contact_id(cid, name, email)
    now = utc_now()
    with repo.tx():
        repo.conn.execute("INSERT OR IGNORE INTO contacts(id, company_id, name, role, email, email_source_url, "
                          "profile_url, provenance, needs_verification, created_at, updated_at) "
                          "VALUES (?,?,?,?,?,?,?,?,1,?,?)",
                          (ctid, cid, name.strip(), role, (email or None) and email.strip().lower(), email_source_url,
                           profile_url, provenance, now, now))
        audit(repo, actor, "contact_add", "contact", ctid, f"{provenance}")
    return ctid


def verify_contact(repo, ctid: str, fetch) -> tuple[bool, str]:
    """Read-only GET of the stored source page; verified only if the exact address appears there."""
    c = repo.conn.execute("SELECT * FROM contacts WHERE id=?", (ctid,)).fetchone()
    if c is None or not c["email"]:
        return False, "no email to verify"
    try:
        text = fetch(c["email_source_url"]) or ""
    except Exception as exc:                             # noqa: BLE001
        return False, f"source page not readable ({type(exc).__name__})"
    found = c["email"].lower() in text.lower().replace("[at]", "@").replace("(at)", "@").replace(" at ", "@")
    if found:
        with repo.tx():
            repo.conn.execute("UPDATE contacts SET verified_at=?, needs_verification=0, updated_at=? WHERE id=?",
                              (utc_now(), utc_now(), ctid))
            audit(repo, "tool", "contact_verified", "contact", ctid, c["email_source_url"])
            for o in repo.conn.execute("SELECT id, uncertainties FROM outreach WHERE contact_id=?", (ctid,)).fetchall():
                notes = json.loads(o["uncertainties"] or "[]")
                kept = [u for u in notes if u not in ADDRESS_NOTES]
                if kept != notes:
                    repo.conn.execute("UPDATE outreach SET uncertainties=? WHERE id=?", (json.dumps(kept), o["id"]))
        record_source_checks(repo, ctid, text)
        return True, "address found on the source page (source check only: not identity or deliverability)"
    return False, "address not found on the source page: not verified"


def record_source_checks(repo, ctid: str, text: str) -> dict:
    """Identity / role / excerpt from the contact's own source page text (attribution.contact_checks)."""
    from job_agent.attribution import contact_checks
    c = repo.conn.execute("SELECT * FROM contacts WHERE id=?", (ctid,)).fetchone()
    chk = contact_checks(text, name=c["name"] or "", role=c["role"] or "", email=c["email"] or "",
                         authored=bool(re.search(r"\bauthor\b", c["role"] or "", re.I)))
    with repo.tx():
        repo.conn.execute("UPDATE contacts SET identity_status=?, role_status=?, role_source_url=?, source_excerpt=?, "
                          "updated_at=? WHERE id=?",
                          (chk["identity_status"], chk["role_status"],
                           c["email_source_url"] if chk["role_status"] == "ROLE_ON_SOURCE" else None,
                           chk["source_excerpt"] or None, utc_now(), ctid))
    return chk


def create_outreach(repo, day: str, cid: str, ctid: str | None, category: str, *, job: dict | None = None,
                    match_score: float | None = None, match_reasons: list[str] | None = None,
                    uncertainties: list[str] | None = None, contact_reason: str = "", role_family: str = "",
                    start_compat: str = "", hiring_status: str | None = None, actor: str = "tool") -> str:
    if category not in CATEGORIES:
        raise ValueError(f"category must be one of {CATEGORIES}")
    job = job or {}
    if category != "ACTIVE_HIRING" and (job.get("title") or job.get("url")):
        raise ValueError("only ACTIVE_HIRING records carry a job title / URL (no invented openings)")
    if category == "ACTIVE_HIRING" and not job.get("url"):
        raise ValueError("ACTIVE_HIRING needs the official job URL")
    if repo.conn.execute("SELECT 1 FROM outreach WHERE company_id=? AND followup_of IS NULL", (cid,)).fetchone():
        raise ValueError("this company already has an outreach record (one contact per company)")
    oid = outreach_id(day, cid)
    now = utc_now()
    status = "READY_FOR_DRAFT" if ctid else "RESEARCH"
    with repo.tx():
        repo.conn.execute(
            "INSERT INTO outreach(id, day, company_id, contact_id, category, hiring_status, job_title, job_url, "
            "job_posted_at, job_requirements, experience_level, start_compat, role_family, match_score, "
            "match_reasons, uncertainties, contact_reason, review_status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (oid, day, cid, ctid, category, hiring_status or HIRING_STATUS[category], job.get("title"), job.get("url"),
             job.get("posted_at"), job.get("requirements"), job.get("experience"), start_compat, role_family,
             match_score, json.dumps(match_reasons or []), json.dumps(uncertainties or []), contact_reason, status,
             now, now))
        audit(repo, actor, "outreach_create", "outreach", oid, category)
    return oid


# ------------------------------------------------------------------ email text (deterministic, from records)
def compose(rec, company, contact, signals: list, candidate: dict, availability: str) -> tuple[str, str]:
    """Subject + body from verified record fields only. ``candidate``: {name, pitch} - the pitch is the user's own
    confirmed text. Exploratory emails ask about future opportunities; nothing claims an opening that is not
    verified."""
    first = (contact["name"] or "").split()[0] if contact and contact["name"] else "there"
    name, pitch = candidate.get("name") or "", (candidate.get("pitch") or "").strip()
    product = (company["product"] or "").strip().rstrip(".")
    align = (company["tech_alignment"] or "").strip().rstrip(".")
    why = (rec["contact_reason"] or "").strip().rstrip(".")
    lines = [f"Hi {first},", ""]
    if rec["category"] == "ACTIVE_HIRING":
        subject = f"{rec['job_title']} at {company['name']} - {name}"
        lines.append(f"I'm reaching out about the {rec['job_title']} role at {company['name']} ({rec['job_url']}).")
    elif rec["category"] == "HIRING_SIGNALS":
        sig = signals[0] if signals else None
        subject = f"Engineering at {company['name']} - {name}"
        lead = f"I saw {sig['summary'].rstrip('.')}" if sig else f"I've been following {company['name']}"
        lines.append(f"{lead}, and I wanted to introduce myself in case your engineering team is growing.")
    else:
        subject = f"Future engineering opportunities at {company['name']} - {name}"
        lines.append(f"I've been following {company['name']} and wanted to introduce myself. I'm not aware of an "
                     "open role, so I'm asking whether there could be engineering opportunities in the future.")
    if product and product.lower().startswith(company["name"].lower() + " "):
        lines.append(f"I read that {product}.")              # the company's own one-sentence description
    elif product:
        lines.append(f"What draws me to {company['name']} is {product[0].lower() + product[1:]}.")
    if align:
        lines.append(align + ".")
    if why:
        lines.append(why + ".")
    avail = ("My resume is attached." if availability.lower() in pitch.lower()      # the pitch already says it
             else f"I'm available for full-time work from {availability} (subject to work authorization). "
                  "My resume is attached.")
    lines += ["", pitch, "", avail, "",
              "Would you be open to a short conversation?", "", "Best regards,", name]
    return subject, "\n".join(x for x in lines if x is not None).replace("\n\n\n", "\n\n").strip() + "\n"


# ------------------------------------------------------------------ validation
@dataclass
class Check:
    ok: bool
    problems: list[str] = field(default_factory=list)


def _row(repo, table: str, rid: str | None):
    return repo.conn.execute(f"SELECT * FROM {table} WHERE id=?", (rid,)).fetchone() if rid else None


def validate(repo, oid: str, available_from: str | None, *, to: str | None = None, subject: str | None = None,
             body: str | None = None, resume_path: str | None = None, resume_sha256: str | None = None) -> Check:
    """Every rule from the module docstring. Values passed in override the stored ones (an edit being saved)."""
    from job_agent.util import sha256_file
    p: list[str] = []
    rec = _row(repo, "outreach", oid)
    if rec is None:
        return Check(False, ["unknown outreach id"])
    co = _row(repo, "companies", rec["company_id"])
    ct = _row(repo, "contacts", rec["contact_id"])
    to = (to if to is not None else (ct["email"] if ct else "")) or ""
    subject = subject if subject is not None else rec["subject"]
    body = body if body is not None else rec["body"]
    resume_path = resume_path if resume_path is not None else rec["resume_path"]
    resume_sha256 = resume_sha256 if resume_sha256 is not None else rec["resume_sha256"]
    if co is None:
        p.append("company record missing")
    if ct is None:
        p.append("no verified contact: stays a research candidate (no draft)")
    elif ct["company_id"] != rec["company_id"]:
        p.append("contact belongs to a different company")
    else:
        if ct["needs_verification"] or not ct["verified_at"]:
            p.append("contact email not verified on its public source page")
        if ct["superseded_by"]:
            p.append("contact was replaced by a corrected address")
    if not EMAIL_RX.match(to):
        p.append("recipient is not a valid email address")
    elif ct is not None and to.lower() != (ct["email"] or "").lower():
        p.append("recipient differs from the record's verified contact email")
    elif co is not None:
        dom = to.split("@", 1)[1].lower()
        okd = {co["domain"], *[d for d in (co["alt_domains"] or "").split(",") if d]}
        if not any(dom == d or dom.endswith("." + d) for d in okd):
            p.append(f"recipient domain {dom} is not the company's domain ({co['domain']})")
        if GENERIC_INBOX_RX.match(to):
            p.append("recipient is a generic inbox, not a person")
    if not (subject or "").strip():
        p.append("empty subject")
    if not (body or "").strip():
        p.append("empty body")
    if co is not None and body:
        if co["name"].lower() not in body.lower():
            p.append("body does not name the company")
        others = [r["name"] for r in repo.conn.execute("SELECT name FROM companies WHERE id<>?", (co["id"],))
                  if len(r["name"]) >= 3 and re.search(r"\b" + re.escape(r["name"]) + r"\b", body, re.I)
                  and r["name"].lower() not in co["name"].lower()]
        if others:
            p.append(f"body mentions another company: {', '.join(others[:3])}")
    if rec["category"] != "ACTIVE_HIRING":
        if rec["job_url"] or rec["job_title"]:
            p.append("a non-ACTIVE record carries a job")
        if body and OPENING_CLAIM_RX.search(body):
            p.append("body claims an opening that is not verified")
    else:
        if not rec["job_url"]:
            p.append("ACTIVE_HIRING without a job URL")
        if not (rec["job_title"] or "").strip():
            p.append("ACTIVE_HIRING without a job title: no draft until the role name is known")
    want = availability_text(available_from)
    if body:
        months = {f"{m.group(1).capitalize()} {m.group(2)}" for m in MONTH_YEAR_RX.finditer(body)
                  if re.search(r"availab|start|full-time", body[max(0, m.start() - 80):m.end()], re.I)}
        wrong = {m for m in months if want is None or m.lower() != want.lower()}
        if wrong:
            p.append(f"availability in the body ({', '.join(sorted(wrong))}) differs from "
                     f"{want or 'the confirmed availability (candidate.available_from is not set)'}")
    if body:
        from job_agent.outreach_style import SIGN_OFF
        if len(re.findall(r"(?m)^(?:Best regards|Kind regards|Sincerely|Best),\s*$", body)) > 1:
            p.append("duplicate signature")
        if body.count(SIGN_OFF) == 1:
            head = body.split(SIGN_OFF, 1)[0].lower()
            if re.search(r"github\.com/|linkedin\.com/", head):
                p.append("a profile link is repeated in the body (it belongs in the signature only)")
    if not resume_path:
        p.append("no resume attached")
    else:
        rp = Path(resume_path)
        if not rp.is_file():
            p.append("resume file missing")
        elif not resume_sha256 or sha256_file(rp) != resume_sha256:
            p.append("resume bytes differ from the recorded hash")
        elif not repo.conn.execute("SELECT 1 FROM artifacts WHERE pdf_hash=? AND validation_status='PDF_VALIDATED'",
                                   (resume_sha256,)).fetchone():
            p.append("resume is not a validated artifact")
        else:
            p += resume_direction_problems(repo, rec["role_family"], resume_sha256)
    return Check(not p, p)


def resume_direction_problems(repo, email_family: str | None, resume_sha256: str) -> list[str]:
    """The attached resume must be tailored to the email's technical direction: the same library family, or (for
    SWE families only) an accepted related fallback; and it must not carry an excluded project."""
    from job_agent import resume_library as L
    from job_agent.outreach_recommend import RESUME_FALLBACK
    from job_agent.resume_profiles import excluded_projects
    entry = next((e for e in L.build_index(repo) if e.pdf_hash == resume_sha256), None)
    if entry is None:
        return ["the attached resume is not in the resume library (direction unknown)"]
    out = []
    if entry.projects & set(excluded_projects()):
        out.append("the attached resume contains a project excluded from the default pool: "
                   + ", ".join(sorted(entry.projects & set(excluded_projects()))))
    if email_family and entry.family not in RESUME_FALLBACK.get(email_family, [email_family]):
        out.append(f"the attached resume is a {entry.family} resume; this email's direction is {email_family}")
    return out


# ------------------------------------------------------------------ drafts (local first, Gmail after authorization)
def prepare_local_draft(repo, oid: str, candidate: dict, available_from: str | None, resume: dict,
                        actor: str = "tool") -> Check:
    """Compose subject/body and bind the resume; store locally (review_status DRAFTED_LOCAL) when valid."""
    rec = _row(repo, "outreach", oid)
    co, ct = _row(repo, "companies", rec["company_id"]), _row(repo, "contacts", rec["contact_id"])
    from job_agent import outreach_style as ST
    av = availability_text(available_from)
    if av is None:
        return Check(False, ["candidate.available_from is not set"])
    styled = isinstance(candidate, ST.Profile)                 # the user's writing guidelines (outreach_style)
    pitch = candidate.pitch if styled else candidate.get("pitch")
    if not (pitch or "").strip():
        return Check(False, ["no confirmed outreach pitch (answers.yaml outreach.pitch): nothing is invented"])
    sigs = repo.conn.execute("SELECT * FROM company_signals WHERE company_id=? ORDER BY signal_date DESC",
                             (rec["company_id"],)).fetchall()
    if styled:
        subject, body = ST.compose(rec, co, ct, sigs, candidate, av, resume_projects=resume.get("projects"))
    else:
        subject, body = compose(rec, co, ct, sigs, candidate, av)
    chk = validate(repo, oid, available_from, subject=subject, body=body, resume_path=resume.get("path"),
                   resume_sha256=resume.get("sha256"))
    if styled:
        chk.problems += candidate.problems + ST.style_check(body, co["name"], candidate.github,
                                                            (ct["name"] or "") if ct is not None else "",
                                                            linkedin=candidate.linkedin)
        chk.ok = not chk.problems
    if not chk.ok:
        with repo.tx():
            repo.conn.execute("UPDATE outreach SET review_status='NEEDS_CORRECTION', uncertainties=?, updated_at=? "
                              "WHERE id=?", (json.dumps(chk.problems), utc_now(), oid))
        return chk
    with repo.tx():
        att = candidate.attachment_name if styled else None
        repo.conn.execute("UPDATE outreach SET subject=?, body=?, resume_path=?, resume_version=?, resume_sha256=?, "
                          "attachment_name=COALESCE(?, attachment_name), review_status='DRAFTED_LOCAL', "
                          "version=version+1, updated_at=? WHERE id=?",
                          (subject, body, resume.get("path"), resume.get("version"), resume.get("sha256"), att,
                           utc_now(), oid))
        audit(repo, actor, "draft_local", "outreach", oid, "")
    return chk


def push_gmail_draft(repo, oid: str, client, available_from: str | None, actor: str = "tool") -> dict:
    """Create the Gmail draft for a validated local draft (after the user authorized drafts). Never sends."""
    from job_agent.mail.drafts import body_hash, build_mime
    chk = validate(repo, oid, available_from)
    if not chk.ok:
        raise ValueError("; ".join(chk.problems))
    rec = _row(repo, "outreach", oid)
    if rec["draft_id"]:
        raise ValueError("this record already has a Gmail draft (no duplicates)")
    if repo.conn.execute("SELECT 1 FROM audit_log WHERE action='draft_gmail_create' AND entity_id=?",
                         (oid,)).fetchone():
        raise ValueError("a Gmail draft was already created for this record; reconcile instead of creating another")
    ct = _row(repo, "contacts", rec["contact_id"])
    raw = build_mime(ct["email"], rec["subject"], rec["body"], Path(rec["resume_path"]), rec["resume_sha256"], oid,
                     attachment_name=rec["attachment_name"])
    d = client.create(raw)
    with repo.tx():
        repo.conn.execute("UPDATE outreach SET draft_id=?, draft_message_id=?, draft_thread_id=?, draft_link=?, "
                          "draft_body_hash=?, review_status='DRAFTED_GMAIL', version=version+1, updated_at=? "
                          "WHERE id=?", (d["draft_id"], d["message_id"], d["thread_id"], d["link"],
                                         body_hash(rec["body"]), utc_now(), oid))
        audit(repo, actor, "draft_gmail_create", "outreach", oid, d["draft_id"] or "")
    d["check"] = verify_gmail_draft(repo, oid, client)
    return d


def expected_attachment(rec) -> str:
    return rec["attachment_name"] or (Path(rec["resume_path"]).name if rec["resume_path"] else "")


def verify_gmail_draft(repo, oid: str, client) -> dict:
    """Read the actual Gmail draft back: exactly one attachment, named as expected, whose bytes hash to the
    approved resume; one signature; the text the tool wrote. Stores the result on the record."""
    from job_agent.mail.drafts import body_hash
    rec = _row(repo, "outreach", oid)
    problems: list[str] = []
    live = client.get(rec["draft_id"]) if rec["draft_id"] else None
    if live is None:
        problems.append("the Gmail draft could not be read (missing, sent or deleted)")
    else:
        atts = live.get("attachments") or []
        pdfs = [a for a in atts if (a.get("filename") or "").lower().endswith(".pdf")]
        if len(atts) != 1:
            problems.append(f"the draft has {len(atts)} attachments (expected exactly one resume PDF)")
        if not pdfs:
            problems.append("no PDF attached to the Gmail draft")
        for a in pdfs[:1]:
            if a.get("filename") != expected_attachment(rec):
                problems.append(f"attachment named {a.get('filename')!r}, expected {expected_attachment(rec)!r}")
            if a.get("sha256") != rec["resume_sha256"]:
                problems.append("the attached PDF's SHA-256 does not match the approved resume")
        if body_hash(live.get("body") or "") != rec["draft_body_hash"]:
            problems.append("the draft text differs from what the tool wrote (edited in Gmail?)")
        if len(re.findall(r"(?m)^(?:Best regards|Kind regards|Sincerely|Best),\s*$", live.get("body") or "")) > 1:
            problems.append("duplicate signature in the Gmail draft")
    result = {"ok": not problems, "problems": problems, "attachment": expected_attachment(rec),
              "resume_sha256": rec["resume_sha256"], "checked_at": utc_now()}
    with repo.tx():
        repo.conn.execute("UPDATE outreach SET draft_check=?, draft_verified_at=? WHERE id=?",
                          (json.dumps(result), result["checked_at"] if result["ok"] else None, oid))
        audit(repo, "tool", "draft_gmail_verify", "outreach", oid, "ok" if result["ok"] else "; ".join(problems))
    return result


@dataclass
class SaveResult:
    ok: bool
    conflict: bool = False
    problems: list[str] = field(default_factory=list)
    gmail: dict | None = None


def save_edit(repo, oid: str, expected_version: int, available_from: str | None, *, to: str | None = None,
              subject: str | None = None, body: str | None = None, client=None, actor: str = "dashboard") -> SaveResult:
    """An explicit save from the dashboard. Optimistic locking on the record; if a Gmail draft exists, it is
    updated only when Gmail still holds what the tool last wrote (the user's own Gmail edits are never
    overwritten: that is reported as a conflict)."""
    from job_agent.mail.drafts import body_hash, build_mime
    rec = _row(repo, "outreach", oid)
    if rec is None:
        return SaveResult(False, problems=["unknown outreach id"])
    if rec["version"] != expected_version:
        return SaveResult(False, conflict=True, problems=["the record changed since you opened it; reload"])
    if rec["sent_status"] == "SENT":
        return SaveResult(False, problems=["already sent: the sent message is the record now"])
    ct = _row(repo, "contacts", rec["contact_id"])
    new_to = to if to is not None else (ct["email"] if ct else "")
    if ct is not None and new_to and new_to.lower() != (ct["email"] or "").lower():
        # a corrected address is a NEW contact that must be verified before any draft uses it
        return SaveResult(False, problems=["a different recipient is a new contact: add it with its public source "
                                           "URL and verify it first (the record keeps the verified one)"])
    new_subject = subject if subject is not None else rec["subject"]
    new_body = body if body is not None else rec["body"]
    chk = validate(repo, oid, available_from, to=new_to, subject=new_subject, body=new_body)
    if not chk.ok:
        return SaveResult(False, problems=chk.problems)
    gm = None
    if rec["draft_id"] and client is not None:
        live = client.get(rec["draft_id"])
        if live is None:
            return SaveResult(False, conflict=True, problems=["the Gmail draft no longer exists (sent or deleted); "
                                                              "run reconciliation"])
        if body_hash(live["body"]) != rec["draft_body_hash"] or live["subject"] != rec["subject"]:
            return SaveResult(False, conflict=True, problems=["the Gmail draft was edited in Gmail since the last "
                                                              "sync; it was NOT overwritten"], gmail=live)
        raw = build_mime(new_to, new_subject, new_body, Path(rec["resume_path"]), rec["resume_sha256"], oid,
                         attachment_name=rec["attachment_name"])
        gm = client.update(rec["draft_id"], raw)
    elif rec["draft_id"]:
        return SaveResult(False, problems=["a Gmail draft exists but Gmail is not connected: edit it in Gmail"])
    with repo.tx():
        repo.conn.execute("UPDATE outreach SET subject=?, body=?, draft_body_hash=COALESCE(?, draft_body_hash), "
                          "version=version+1, updated_at=? WHERE id=? AND version=?",
                          (new_subject, new_body, body_hash(new_body) if gm else None, utc_now(), oid,
                           expected_version))
        audit(repo, actor, "outreach_edit", "outreach", oid, "gmail synced" if gm else "local")
    if gm:
        gm["check"] = verify_gmail_draft(repo, oid, client)
    return SaveResult(True, gmail=gm)


# ------------------------------------------------------------------ reconciliation (after the user sent it)
def reconcile(repo, drafts_client, read_client, now: datetime | None = None, actor: str = "tool") -> dict:
    """For each Gmail draft: still a draft (maybe edited), or sent - then record what was ACTUALLY sent (recipient,
    subject, body, attachments, time) from the sent message itself, and replies in its thread. A different
    recipient becomes a corrected contact that needs verification before reuse."""
    from job_agent.mail.drafts import body_hash
    now = now or datetime.now(timezone.utc)
    out = {"still_draft": 0, "edited_in_gmail": 0, "sent": 0, "replied": 0, "deleted": 0, "corrections": []}
    for rec in repo.conn.execute("SELECT * FROM outreach WHERE draft_id IS NOT NULL").fetchall():
        oid = rec["id"]
        if rec["sent_status"] != "SENT":
            live = drafts_client.get(rec["draft_id"])
            if live is not None:
                out["still_draft"] += 1
                if body_hash(live["body"]) != rec["draft_body_hash"]:
                    out["edited_in_gmail"] += 1
                continue
            sent = _find_sent(read_client, rec["draft_thread_id"], oid)
            if sent is None and rec["archived_at"]:              # closed; the user deleted the Gmail draft
                out["deleted"] += 1
                continue
            if sent is None:
                with repo.tx():
                    repo.conn.execute("UPDATE outreach SET review_status='NEEDS_CORRECTION', uncertainties=?, "
                                      "updated_at=? WHERE id=?", (json.dumps(["Gmail draft is gone and no sent "
                                                                             "message was found (deleted?)"]),
                                                                 utc_now(), oid))
                out["deleted"] += 1
                continue
            with repo.tx():
                repo.conn.execute("UPDATE outreach SET sent_status='SENT', sent_at=?, sent_to=?, sent_subject=?, "
                                  "sent_body=?, sent_attachments=?, version=version+1, updated_at=? WHERE id=?",
                                  (sent["sent_at"], sent["to"], sent["subject"], sent["body"],
                                   json.dumps(sent["attachments"]), utc_now(), oid))
                audit(repo, actor, "reconcile_sent", "outreach", oid,
                      "edited before sending" if body_hash(sent["body"]) != rec["draft_body_hash"] else "unchanged")
            out["sent"] += 1
            ct = _row(repo, "contacts", rec["contact_id"])
            sent_addr = _addr(sent["to"])
            if ct is not None and sent_addr and sent_addr != (ct["email"] or "").lower():
                nid = add_contact(repo, rec["company_id"], name=ct["name"], role=ct["role"], email=sent_addr,
                                  email_source_url=f"gmail-sent:{oid}", provenance="user_corrected", actor=actor)
                with repo.tx():
                    repo.conn.execute("UPDATE contacts SET superseded_by=? WHERE id=?", (nid, ct["id"]))
                out["corrections"].append({"outreach_id": oid, "new_contact": nid})
            rec = _row(repo, "outreach", oid)
        if rec["sent_status"] == "SENT" and rec["reply_status"] != "REPLIED" and read_client is not None:
            r = _find_reply(read_client, rec["draft_thread_id"], rec["sent_at"])
            if r:
                with repo.tx():
                    repo.conn.execute("UPDATE outreach SET reply_status='REPLIED', replied_at=?, updated_at=? "
                                      "WHERE id=?", (r, utc_now(), oid))
                out["replied"] += 1
    return out


def _addr(s: str) -> str:
    m = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+", s or "")
    return m.group(0).lower() if m else ""


def _find_sent(read_client, thread_id: str | None, oid: str) -> dict | None:
    if read_client is None or not thread_id:
        return None
    for m in read_client.thread_messages(thread_id):
        if "SENT" in (m.get("labelIds") or []) and "DRAFT" not in (m.get("labelIds") or []):
            p = m["parsed"]
            if p.get("outreach_id") in ("", oid):
                return {**p, "sent_at": m.get("internal_date")}
    return None


def _find_reply(read_client, thread_id: str | None, sent_at: str | None) -> str | None:
    if not thread_id:
        return None
    for m in read_client.thread_messages(thread_id):
        labels = m.get("labelIds") or []
        if "SENT" not in labels and "DRAFT" not in labels and (m.get("internal_date") or "") > (sent_at or ""):
            return m.get("internal_date")
    return None


# ------------------------------------------------------------------ archive (finished records)
def find_outreach_by_company(repo, name: str) -> list[str]:
    """First-contact outreach ids whose company name equals ``name`` (case and spacing ignored)."""
    want = " ".join((name or "").lower().split())
    return [r["id"] for r in repo.conn.execute("SELECT o.id, c.name FROM outreach o JOIN companies c ON "
                                               "c.id=o.company_id WHERE o.followup_of IS NULL ORDER BY o.id")
            if " ".join(r["name"].lower().split()) == want]


def _state(rec) -> dict:
    return {k: rec[k] for k in ("review_status", "sent_status", "reply_status", "archive_reason")}


def archive(repo, oid: str, reason: str = "APPLIED", *, actor: str = "tool") -> dict:
    """Take a finished record out of the working view without deleting it (the company keeps blocking
    rediscovery). Not sent: review_status CLOSED, ``reason`` recorded, the local draft body cleared (a Gmail draft
    is never touched; the user deletes it). Sent: status and send data kept (replies are still reconciled), only
    hidden from the default view."""
    rec = _row(repo, "outreach", oid)
    if rec is None:
        raise ValueError(f"unknown outreach id {oid}")
    co = _row(repo, "companies", rec["company_id"])
    before = _state(rec)
    out = {"id": oid, "company": co["name"] if co else "", "before": before}
    if rec["archived_at"]:
        return {**out, "after": before, "action": "unchanged"}
    sent = rec["sent_status"] == "SENT"
    now = utc_now()
    with repo.tx():
        if sent:
            repo.conn.execute("UPDATE outreach SET archived_at=?, archive_reason=?, version=version+1, updated_at=? "
                              "WHERE id=?", (now, SENT_HIDDEN, now, oid))
        else:
            repo.conn.execute("UPDATE outreach SET archived_at=?, archive_reason=?, review_status='CLOSED', body=NULL, "
                              "version=version+1, updated_at=? WHERE id=?", (now, reason, now, oid))
        after = _state(_row(repo, "outreach", oid))
        audit(repo, actor, "outreach_archive", "outreach", oid, json.dumps({"before": before, "after": after}))
    return {**out, "after": after, "action": "hidden" if sent else "closed"}


# ------------------------------------------------------------------ follow-ups
def due_followups(repo, now: datetime | None = None, days: int = 7) -> list[str]:
    """Sent, no reply after `days`, and no follow-up yet: at most ONE follow-up draft each (never sent by us)."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = repo.conn.execute("SELECT id FROM outreach WHERE followup_of IS NULL AND sent_status='SENT' AND "
                             "reply_status='NONE' AND followup_status='NONE' AND sent_at<=?", (cutoff,)).fetchall()
    return [r["id"] for r in rows]


def create_followup(repo, oid: str, candidate: dict, day: str, actor: str = "tool") -> str:
    rec = _row(repo, "outreach", oid)
    if rec is None or rec["followup_status"] != "NONE" or rec["sent_status"] != "SENT":
        raise ValueError("no follow-up for this record (not sent, already followed up, or replied)")
    co = _row(repo, "companies", rec["company_id"])
    fid = outreach_id(day, rec["company_id"], followup_of=oid)
    body = (f"Hi,\n\nI wanted to follow up on my note from {rec['sent_at'][:10]} about engineering opportunities at "
            f"{co['name']}. I'd still welcome a short conversation if the timing works.\n\nBest regards,\n"
            f"{candidate.get('name') or ''}\n")
    now = utc_now()
    with repo.tx():
        repo.conn.execute(
            "INSERT INTO outreach(id, day, company_id, contact_id, category, hiring_status, subject, body, "
            "resume_path, resume_version, resume_sha256, draft_thread_id, review_status, followup_of, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (fid, day, rec["company_id"], rec["contact_id"], rec["category"], rec["hiring_status"],
             "Re: " + (rec["sent_subject"] or rec["subject"] or ""), body, rec["resume_path"], rec["resume_version"],
             rec["resume_sha256"], rec["draft_thread_id"], "DRAFTED_LOCAL", oid, now, now))
        repo.conn.execute("UPDATE outreach SET followup_status='DRAFTED', updated_at=? WHERE id=?", (now, oid))
        audit(repo, actor, "followup_draft", "outreach", fid, oid)
    return fid


# ------------------------------------------------------------------ queue + exports
def queue(repo, day: str | None = None, archived: str = "all", **filters) -> list[dict]:
    """Records with company / contact fields. ``archived``: "all" (exports), "hide" (the dashboard's default
    view) or "only"."""
    q = ("SELECT o.*, c.name AS company, c.website, c.domain, c.careers_url, c.linkedin_url, c.country, c.location, "
         "c.size, c.funding_stage, c.product, c.tech_alignment, c.sponsorship, ct.name AS contact_name, "
         "ct.role AS contact_role, ct.email AS contact_email, ct.email_source_url, ct.profile_url, "
         "ct.verified_at, ct.provenance, ct.needs_verification, ct.identity_status, ct.role_status, "
         "ct.role_source_url, ct.source_excerpt, c.alt_domains, c.discovery_source, c.discovery_url, "
         "c.created_at AS first_discovered FROM outreach o JOIN companies c ON c.id=o.company_id "
         "LEFT JOIN contacts ct ON ct.id=o.contact_id WHERE 1=1")
    args: list = []
    if day:
        q += " AND o.day=?"
        args.append(day)
    if archived == "hide":
        q += " AND o.archived_at IS NULL"
    elif archived == "only":
        q += " AND o.archived_at IS NOT NULL"
    for k, col in (("company", "c.name"), ("country", "c.country"), ("category", "o.category"),
                   ("review_status", "o.review_status"), ("sponsorship", "c.sponsorship"),
                   ("role_family", "o.role_family"), ("sent_status", "o.sent_status")):
        v = filters.get(k)
        if v:
            q += f" AND {col} LIKE ?" if k == "company" else f" AND {col}=?"
            args.append(f"%{v}%" if k == "company" else v)
    q += " ORDER BY o.day DESC, CASE o.category WHEN 'ACTIVE_HIRING' THEN 0 WHEN 'HIRING_SIGNALS' THEN 1 ELSE 2 END, " \
         "o.match_score DESC, o.id"
    out = []
    for r in repo.conn.execute(q, args).fetchall():
        d = dict(r)
        d["signals"] = [dict(s) for s in repo.conn.execute(
            "SELECT kind, summary, url, signal_date, verified_hiring FROM company_signals WHERE company_id=? "
            "ORDER BY signal_date DESC", (r["company_id"],))]
        for k in ("match_reasons", "uncertainties", "sent_attachments"):
            try:
                d[k] = json.loads(d.get(k) or "[]")
            except ValueError:
                d[k] = []
        from job_agent.attribution import outreach_checks, platform
        d["discovery_platform"] = platform(d.get("discovery_source"), d.get("discovery_url"))
        d["checks"] = outreach_checks(d)
        d["uncertainties"] = [u for u in d["uncertainties"] if u not in ADDRESS_NOTES]
        if d.get("contact_email") and not next(c["ok"] for c in d["checks"] if c["check"] == "Email source"):
            d["uncertainties"].insert(0, ADDRESS_UNVERIFIED)
        try:
            d["draft_check"] = json.loads(d.get("draft_check") or "null")
        except ValueError:
            d["draft_check"] = None
        if filters.get("source") and filters["source"].lower() not in d["discovery_platform"].lower():
            continue
        out.append(d)
    return out


def _md(v) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ") if v not in (None, "") else "Unknown"


def export_markdown(repo, root: Path, day: str) -> list[Path]:
    """Generated from the database (never edited by hand): daily report + master tracker + rules."""
    base = Path(root) / "startup_outreach"
    (base / "daily_reports").mkdir(parents=True, exist_ok=True)
    rows = queue(repo, day)
    L = [f"# Startup outreach - {day}", "", "_Generated from the database; edit records in the dashboard, not here._",
         "", f"{len(rows)} record(s). Drafts are never sent by the tool.", ""]
    for i, r in enumerate(rows, 1):
        L += [f"## {i}. {r['company']} - {r['category']}  (`{r['id']}`)", "",
              f"- Company id: `{r['company_id']}`; website: {_md(r['website'])}; careers: {_md(r['careers_url'])}; "
              f"LinkedIn: {_md(r['linkedin_url'])}",
              f"- Location: {_md(r['location'])} ({_md(r['country'])}); size: {_md(r['size'])}; "
              f"funding: {_md(r['funding_stage'])}",
              f"- Product: {_md(r['product'])}",
              f"- Hiring status: **{r['hiring_status']}**",
              f"- Job: {_md(r['job_title']) if r['job_url'] else NO_OPENING}"
              + (f" - {r['job_url']} (posted {_md(r['job_posted_at'])})" if r["job_url"] else ""),
              f"- Requirements: {_md(r['job_requirements'])}; experience: {_md(r['experience_level'])}",
              f"- Sponsorship: {_md(r['sponsorship'])}; start-date compatibility: {_md(r['start_compat'])}"]
        for s in r["signals"]:
            L.append(f"- Signal ({'verified hiring' if s['verified_hiring'] else 'inferred'}): {s['summary']} - "
                     f"{s['url']} ({_md(s['signal_date'])})")
        L += [f"- Discovered via: {r['discovery_platform']} - {_md(r['discovery_url'])} (first discovered "
              f"{_md((r['first_discovered'] or '')[:10])})",
              f"- Contact: {_md(r['contact_name'])}, {_md(r['contact_role'])}; email {_md(r['contact_email'])}; "
              f"profile: {_md(r['profile_url'])}",
              f"- Email found at: {_md(r['email_source_url'])}; role source: {_md(r['role_source_url'])}"]
        L += [f"  - {c['check']}: {c['label']}" for c in r["checks"]]
        if r.get("source_excerpt"):
            L.append(f"  - Source excerpt: \"{_md(r['source_excerpt'])}\"")
        gm = ("not created (Gmail not authorized)" if not r["draft_id"] else "verified" if (r["draft_check"] or {})
              .get("ok") else "; ".join((r["draft_check"] or {}).get("problems") or ["not checked yet"]))
        L += [f"- Attachment: {_md(r.get('attachment_name'))} (resume sha256 "
              f"{(r['resume_sha256'] or 'Unknown')[:16]}); Gmail draft check: {gm}",
              f"- Why this person: {_md(r['contact_reason'])}",
              f"- Match score: {_md(r['match_score'])}; reasons: " + ("; ".join(r["match_reasons"]) or "Unknown"),
              "- Verify before sending: " + ("; ".join(r["uncertainties"]) or "company, posting, contact, address"),
              f"- Resume: {_md(r['resume_path'])} ({_md(r['resume_version'])}, sha256 "
              f"{(r['resume_sha256'] or 'Unknown')[:16]})",
              f"- Gmail draft: {_md(r['draft_id'])} {r['draft_link'] or ''}",
              f"- Status: review {r['review_status']}; sent {r['sent_status']}"
              + (f" at {r['sent_at']} to {r['sent_to']}" if r["sent_at"] else "")
              + f"; reply {r['reply_status']}; follow-up {r['followup_status']}"
              + (f"; archived {r['archive_reason']} at {r['archived_at']}" if r.get("archived_at") else ""), ""]
        if r["subject"] and r["body"]:
            L += [f"**Subject:** {r['subject']}", "", "```text", r["body"], "```", ""]
        elif r.get("archived_at") and not r["body"] and r["sent_status"] != "SENT":
            L += ["_The local draft text was cleared when the record was archived._", ""]
    daily = base / "daily_reports" / f"{day}.md"
    daily.write_text("\n".join(L), encoding="utf-8")
    allr = queue(repo)
    active = [r for r in allr if not r.get("archived_at")]
    done = [r for r in allr if r.get("archived_at")]
    M = ["# Startup outreach - master tracker", "", "_Generated from the database._", "",
         f"{len(active)} active record(s); {len(done)} archived (listed below, kept for deduplication and reply "
         "tracking).", "",
         "| Day | Outreach id | Company | Category | Contact | Review | Sent | Reply | Follow-up |",
         "|---|---|---|---|---|---|---|---|---|"]
    M += [f"| {r['day']} | `{r['id']}` | {_md(r['company'])} | {r['category']} | {_md(r['contact_name'])} | "
          f"{r['review_status']} | {r['sent_status']} | {r['reply_status']} | {r['followup_status']} |"
          for r in active]
    if done:
        M += ["", "## Archived", "", "Closed records and sent records hidden from the default view. Sent records "
              "keep their send data and are still checked for replies.", "",
              "| Day | Outreach id | Company | Category | Review | Sent | Reply | Archived | Reason |",
              "|---|---|---|---|---|---|---|---|---|"]
        M += [f"| {r['day']} | `{r['id']}` | {_md(r['company'])} | {r['category']} | {r['review_status']} | "
              f"{r['sent_status']} | {r['reply_status']} | {r['archived_at'][:10]} | {r['archive_reason']} |"
              for r in done]
    master = base / "MASTER_TRACKER.md"
    master.write_text("\n".join(M) + "\n", encoding="utf-8")
    rules = base / "OUTREACH_RULES.md"
    rules.write_text(RULES_MD, encoding="utf-8")
    return [daily, master, rules]


RULES_MD = """# Outreach rules (generated)

1. The tool never sends email. Gmail drafts only; you review and click Send yourself.
2. Contacts come only from public professional sources, with the exact source URL; addresses are never guessed,
   pattern-built or taken from non-public sources. An address is verified when it appears on its source page.
3. One contact per company for the first email. No second person at the same company at the same time.
4. ACTIVE_HIRING needs a verified official opening. HIRING_SIGNALS cite dated, sourced growth evidence and
   claim no opening. EXPLORATORY_OUTREACH asks about future opportunities only.
5. Availability is your confirmed month (candidate.available_from); no exact day is stated. Employment remains
   subject to valid work authorization. Sponsorship is shown as Unknown unless the company states it.
6. Every draft is validated: company / contact / recipient / job / resume all belong to the same record; the
   resume's bytes match its hash; no other company is named.
7. After you send, reconciliation records what was actually sent. At most one follow-up draft after 7 days
   without a reply.
8. Quality over volume: up to 5 drafts a day (about 2 active hiring, 2 hiring signals, 1 exploratory).
9. Writing (outreach_style.py): warm, natural and professional; "Dear <First Name>," only for a verified name,
   otherwise "Dear <Company> Team,"; your confirmed introduction once; how the company was found; one verified
   reason for interest in its product; two or three verified experiences that appear on the attached resume;
   the Interaction Design degree only when relevant; the confirmed availability month (candidate.available_from) and openness to international
   relocation, subject to work authorization; the resume and your GitHub profile; thanks and an invitation to
   connect; about 130-200 words; no flattery, no exaggeration, no raw URLs other than GitHub.
10. Regenerating previews never overwrites an email you edited, a Gmail draft or a sent email.
"""

"""Source attribution for startup outreach and formal job applications.

Rules: nothing is invented. A missing source stays "Unknown"; a claim is labelled with HOW it is known. Four
separate checks are kept for an outreach contact, and none of them alone means "fully verified":
- email source:   the exact address appears on its public source page (fetched read-only);
- company domain: the address's domain is the company's official website domain;
- identity:       the person's name is printed on the source page, or the address came from a post they authored
                  (their name may still be unstated);
- role:           the stated role (founder, recruiter, ...) is printed on the source page.
Deliverability is never tested: the tool never sends a test email, so it is always "not checked".
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

HIRING_ROLE_RX = re.compile(r"\b(recruit\w*|talent|hiring manager|head of people|people (ops|operations|partner)|"
                            r"engineering manager)\b", re.I)
ROLE_WORDS_RX = re.compile(r"\b(founder|co-?founder|ceo|cto|coo|chief \w+ officer|vp|head of \w+|director|"
                           r"engineering manager|hiring manager|recruit\w*|talent \w+|lead)\b", re.I)

PLATFORMS = (
    (r"^greenhouse\b|greenhouse\.io", "Greenhouse (employer's official board)"),
    (r"^lever\b|lever\.co", "Lever (employer's official board)"),
    (r"^ashby\b|ashbyhq\.com", "Ashby (employer's official board)"),
    (r"simplify", "Simplify new-grad list"),
    (r"newgrad", "New-grad jobs list"),
    (r"jobright", "Jobright"),
    (r"japan_dev|japan-dev", "Japan Dev"),
    (r"tokyodev", "TokyoDev"),
    (r"work at a startup|^yc\b|ycombinator\.com", "YC Work at a Startup"),
    (r"product hunt|producthunt\.com", "Product Hunt"),
    (r"handshake", "Handshake"),
    (r"wellfound|angel\.co", "Wellfound"),
    (r"built in|builtin\.com", "Built In"),
    (r"welcome to the jungle|welcometothejungle|otta", "Welcome to the Jungle"),
    (r"manual import", "Added by you"),
    (r"linkedin", "LinkedIn"),
    (r"who is hiring", "Hacker News: Who is hiring?"),
    (r"launch hn", "Hacker News: Launch HN"),
    (r"show hn", "Hacker News: Show HN"),
    (r"news\.ycombinator\.com", "Hacker News"),
    (r"^manual|user", "Added by you"),
)


def platform(source: str | None, url: str | None = None) -> str:
    """A readable discovery platform from the stored source key (or the URL host); 'Unknown' when neither."""
    for key in (source or "", urlsplit(url or "").netloc):
        for rx, label in PLATFORMS:
            if key and re.search(rx, key, re.I):
                return label
    return (source or "").split(":")[0].replace("_", " ").title() or "Unknown"


def platform_key(source: str | None, url: str | None = None) -> str:
    return platform(source, url).split(" (")[0]


# ------------------------------------------------------------------ outreach contacts
def excerpt(text: str, needle: str, width: int = 110) -> str:
    """A short excerpt around `needle` from the (untrusted) source text; '' when not found."""
    t = " ".join((text or "").split())
    i = t.lower().find((needle or "").lower())
    if not needle or i < 0:
        return ""
    a = max(0, i - width)
    starts = [m.end() for m in re.finditer(r"[.!?]\s", t[a:i])]
    a = a + starts[-1] if starts else a                     # start at a sentence boundary when there is one
    end = i + len(needle)
    tail = t[end:end + 40]
    cut = re.search(r"[.!?](\s|$)|\s(help|reply|\|)\s", tail)  # sentence end, or forum UI text after it
    b = end + (cut.start() + (1 if cut.group(0)[0] in ".!?" else 0) if cut else len(tail))
    return ("..." if a else "") + t[a:b].strip() + ("..." if b < len(t) else "")


def contact_checks(text: str, *, name: str, role: str, email: str, authored: bool) -> dict:
    """What the saved source page itself shows about this contact (no guessing)."""
    t = " ".join((text or "").split())
    low = t.lower()
    first = (name or "").split()[0].lower() if (name or "").strip() else ""
    if first and re.search(r"\b" + re.escape(first) + r"\b", low):
        identity = "NAME_ON_SOURCE"
    elif authored:
        identity = "SOURCE_AUTHOR"
    else:
        identity = "UNVERIFIED"
    role_status = "UNVERIFIED"
    words = [m.group(0).lower() for m in ROLE_WORDS_RX.finditer(role or "")]
    if words and first:
        for m in re.finditer(r"\b" + re.escape(first) + r"\b", low):
            near = low[max(0, m.start() - 120):m.end() + 120]
            if any(re.search(r"\b" + re.escape(w) + r"\b", near) for w in words):
                role_status = "ROLE_ON_SOURCE"
                break
    return {"identity_status": identity, "role_status": role_status, "source_excerpt": excerpt(t, email)}


IDENTITY_LABEL = {"NAME_ON_SOURCE": "Name printed on the source page",
                  "SOURCE_AUTHOR": "Author of the source post (real name not stated there)",
                  "UNVERIFIED": "Not verified"}
ROLE_LABEL = {"ROLE_ON_SOURCE": "Role printed on the source page", "UNVERIFIED": "Not verified (role inferred)"}


def domain_status(email: str | None, domain: str | None, alt_domains: str | None) -> tuple[bool | None, str]:
    if not email or "@" not in email or not domain:
        return None, "Unknown"
    dom = email.rsplit("@", 1)[1].lower()
    ok = {domain, *[d for d in (alt_domains or "").split(",") if d]}
    if any(dom == d or dom.endswith("." + d) for d in ok):
        return True, f"Email domain matches the official website ({domain})"
    return False, f"Email domain {dom} differs from the official website ({domain})"


def outreach_checks(r: dict) -> list[dict]:
    """The separate verification rows shown for one outreach record (dashboard and Markdown)."""
    ok_dom, dom_label = domain_status(r.get("contact_email"), r.get("domain"), r.get("alt_domains"))
    found = bool(r.get("verified_at")) and not r.get("needs_verification")
    return [
        {"check": "Email source", "ok": found,
         "label": (f"Address found on its public source page (checked {r['verified_at'][:10]})" if found
                   else "Address not found on a source page yet"), "url": r.get("email_source_url")},
        {"check": "Company domain", "ok": ok_dom, "label": dom_label, "url": r.get("website")},
        {"check": "Contact identity", "ok": r.get("identity_status") in ("NAME_ON_SOURCE", "SOURCE_AUTHOR"),
         "label": IDENTITY_LABEL.get(r.get("identity_status") or "", "Unknown"),
         "url": r.get("profile_url") or r.get("email_source_url")},
        {"check": "Professional role", "ok": r.get("role_status") == "ROLE_ON_SOURCE",
         "label": ROLE_LABEL.get(r.get("role_status") or "", "Unknown"),
         "url": r.get("role_source_url")},
        {"check": "Deliverability", "ok": None,
         "label": "Not checked: the tool never sends test emails", "url": None},
    ]


def hiring_contact(contact) -> bool:
    """True only when the contact's recruiting / hiring role is itself printed on the source page."""
    if contact is None:
        return False
    keys = contact.keys() if hasattr(contact, "keys") else []
    role_ok = "role_status" in keys and contact["role_status"] == "ROLE_ON_SOURCE"
    return bool(role_ok and HIRING_ROLE_RX.search(contact["role"] or ""))


# ------------------------------------------------------------------ formal job applications
def job_sources(r: dict) -> dict:
    return {"platform": platform(r.get("source"), r.get("source_url")),
            "listing_url": r.get("source_url"),
            "apply_url": r.get("canonical_apply_url"),
            "posted_at": (r.get("posted_at") or "")[:10] or None,
            "discovered_at": (r.get("first_seen_at") or "")[:10] or None,
            "last_checked": ((r.get("last_seen_official_at") or r.get("last_verified_at") or "")[:10] or None)}


def by_source(repo) -> dict:
    """Lightweight analytics per discovery platform: discovered jobs, confirmed applications, OA invitations,
    interviews, response rate; outreach emails actually sent and replies."""
    jobs: dict[str, dict] = {}
    for r in repo.conn.execute("SELECT j.source, j.source_url, a.status, "
                               "(SELECT COUNT(*) FROM mail_events m WHERE m.job_id=j.id AND m.kind='OA') oa, "
                               "(SELECT COUNT(*) FROM mail_events m WHERE m.job_id=j.id AND m.kind='INTERVIEW') iv "
                               "FROM jobs j LEFT JOIN applications a ON a.job_id=j.id"):
        k = platform_key(r["source"], r["source_url"])
        d = jobs.setdefault(k, {"source": k, "discovered": 0, "confirmed": 0, "oa": 0, "interviews": 0})
        d["discovered"] += 1
        d["confirmed"] += r["status"] == "CONFIRMED"
        d["oa"] += bool(r["oa"])
        d["interviews"] += bool(r["iv"])
    for d in jobs.values():
        d["response_rate"] = (f"{round(100 * (d['oa'] + d['interviews']) / d['confirmed'])}%"
                              if d["confirmed"] else "n/a")
    out: dict[str, dict] = {}
    for r in repo.conn.execute("SELECT c.discovery_source, c.discovery_url, o.sent_status, o.reply_status "
                               "FROM outreach o JOIN companies c ON c.id=o.company_id"):
        k = platform_key(r["discovery_source"], r["discovery_url"])
        d = out.setdefault(k, {"source": k, "records": 0, "sent": 0, "replied": 0})
        d["records"] += 1
        d["sent"] += r["sent_status"] == "SENT"
        d["replied"] += r["reply_status"] == "REPLIED"
    for d in out.values():
        d["reply_rate"] = f"{round(100 * d['replied'] / d['sent'])}%" if d["sent"] else "n/a"
    return {"jobs": sorted(jobs.values(), key=lambda d: -d["discovered"]),
            "outreach": sorted(out.values(), key=lambda d: -d["records"])}

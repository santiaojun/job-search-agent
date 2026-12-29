"""Multi-source startup discovery for outreach: public sources and the user's own alert emails, never a login.

Sources (each lead keeps its source and source URL):
- ``yc``: the public YC hiring dataset (yc-oss.github.io, a GitHub Pages mirror of YC's public directory) picks
  candidate companies by focus (AI, devtools, infra, SaaS, data); each company's PUBLIC jobs page on
  ycombinator.com (robots.txt allows /companies/) gives the openings with their experience and visa fields. The
  apply button needs a YC account: it is never followed; the public job page is the application link.
- ``product_hunt``: the public Atom feed. Exploratory only: Product Hunt answers automated requests for product and
  redirect pages with HTTP 403, so a launch becomes usable only when its website is known from another source
  (YC list, manual import); nothing is bypassed.
- ``alert:<board>``: job-alert emails in the user's Gmail (read-only scope already authorized) from Handshake,
  Wellfound, LinkedIn (startup searches), Built In and Welcome to the Jungle / Otta. Those platforms' pages are never
  fetched (logins / terms); the email gives company and title, and the opening is verified on the employer's own
  ATS board or careers page.
- ``manual``: rows the user adds to ``data/outreach_research/inbox/*.csv`` (LinkedIn job / company / founder-post
  links, company websites). LinkedIn URLs are stored, never fetched.
- Hacker News stays in outreach_recommend (its rankings are recorded here too for the statistics).

A contact counts only when a person's address on the company's own domain is printed on its own pages
(research_sites.explore_site) and later re-found by outreach.verify_contact. No address is ever guessed: without
one, the record carries the application link and a manual-outreach suggestion instead. Pages and emails are
untrusted data: only fields are extracted.
"""
from __future__ import annotations

import csv
import hashlib
import html as htmllib
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from job_agent import research as R
from job_agent import research_sites as S

YC_HIRING_API = "https://yc-oss.github.io/api/companies/hiring.json"
YC_BASE = "https://www.ycombinator.com"
PH_FEED = "https://www.producthunt.com/feed"

SOURCE_LABELS = {"hn": "Hacker News: Who is hiring?", "show_hn": "Hacker News: Show HN / Launch HN",
                 "yc": "YC Work at a Startup", "product_hunt": "Product Hunt",
                 "alert:handshake": "Handshake alert", "alert:wellfound": "Wellfound alert",
                 "alert:linkedin": "LinkedIn alert", "alert:builtin": "Built In alert",
                 "alert:wttj": "Welcome to the Jungle alert", "manual": "Manual import"}
EXPLORATORY_SOURCES = {"show_hn", "product_hunt"}

# YC directory tags -> focus weight (the user's priorities: AI, devtools, AI infra, SaaS, data platforms)
FOCUS_TAGS = {"AI": 3, "Generative AI": 3, "Machine Learning": 3, "AI Assistant": 2, "Developer Tools": 3,
              "Infrastructure": 3, "API": 2, "Open Source": 1, "Analytics": 2, "Data Engineering": 3,
              "Databases": 3, "Big Data": 2, "Cloud Computing": 2, "SaaS": 1, "B2B": 1, "Enterprise Software": 1,
              "Automation": 1, "Security": 1, "Data Science": 2, "Computer Vision": 1, "NLP": 2}
REGION_FOR_COUNTRY = {"US": {"United States of America", "America / Canada"}, "CA": {"Canada", "America / Canada"},
                      "UK": {"United Kingdom", "Europe"}, "DE": {"Germany", "Europe"}, "NL": {"Netherlands", "Europe"},
                      "IE": {"Ireland", "Europe"}, "JP": {"Japan"}, "AU": {"Australia"}, "NZ": {"New Zealand"},
                      "CN": {"China"}}
REMOTE_REGIONS = {"Remote", "Fully Remote", "Partly Remote"}
TARGET_ROLE_RX = re.compile(r"\b(ai engineer|ai product engineer|applied ai|ml engineer|machine learning engineer|"
                            r"software engineer|software developer|full[- ]?stack|back[- ]?end|forward[- ]deployed|"
                            r"solutions? engineer|product engineer|founding engineer|platform engineer|"
                            r"infrastructure engineer|data engineer|swe|engineers?|member of technical staff|"
                            r"techn?ical staff|mts)\b", re.I)
ROLE_ORDER = [re.compile(p, re.I) for p in (r"\bai\b|applied ai|machine learning|\bml\b", r"full[- ]?stack",
                                            r"back[- ]?end", r"forward[- ]deployed|solutions", r"product engineer",
                                            r"software engineer|swe|developer")]
NOT_TARGET_RX = re.compile(r"\b(research(er)?|scientist|game|hardware|electrical|mechanical|robotics|firmware|"
                           r"sales|recruit\w*)\b", re.I)
YEARS_RX = re.compile(r"(\d{1,2})\s*\+?\s*years?", re.I)
NO_SPONSOR_VISA_RX = re.compile(r"citizen|visa only|green card|authorized to work|no sponsorship", re.I)
REQUIRED_LANGUAGE = {"local_required"}
SPONSOR_VISA_RX = re.compile(r"will sponsor|sponsorship (available|provided)|sponsor", re.I)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def norm_company(name: str) -> str:
    n = re.sub(r"(?i)\b(inc|llc|ltd|gmbh|corp|co|labs?|ai|hq|technologies|technology|the)\b\.?", "", name or "")
    return re.sub(r"[^a-z0-9]", "", n.lower())


def domain_of(url: str) -> str:
    h = (urlsplit(url if "://" in (url or "") else f"https://{url}").netloc or "").lower().split(":")[0]
    return h[4:] if h.startswith("www.") else h


# ------------------------------------------------------------------ storage
COLS = ("source", "source_url", "company", "website", "domain", "careers_url", "job_title", "job_url", "apply_url",
        "opening_verified", "hiring_evidence", "location", "industry", "posted_at", "posted_label", "contact_email",
        "contact_source_url", "contact_name", "contact_role", "profile_url", "status", "reject_reason", "score",
        "category", "reasons", "duplicate_of", "outreach_id", "data", "researched_at")


def upsert_lead(repo, key: str, now: datetime | None = None, **fields) -> None:
    """Insert a lead or refresh its fields (first_seen_at never changes; last_seen_at = now)."""
    ts = (now or utc_now()).isoformat(timespec="seconds")
    f = {k: (json.dumps(v, ensure_ascii=False) if k in ("data", "reasons") and not isinstance(v, str) else v)
         for k, v in fields.items() if k in COLS}
    if f.get("website") and not f.get("domain"):
        f["domain"] = domain_of(f["website"])
    with repo.tx():
        row = repo.conn.execute("SELECT key FROM startup_leads WHERE key=?", (key,)).fetchone()
        if row is None:
            f.setdefault("status", "NEW")
            cols = {"key": key, **f, "first_seen_at": ts, "last_seen_at": ts}
            repo.conn.execute(f"INSERT INTO startup_leads({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                              list(cols.values()))
        else:
            f["last_seen_at"] = ts
            repo.conn.execute(f"UPDATE startup_leads SET {', '.join(k + '=?' for k in f)} WHERE key=?",
                              [*f.values(), key])


def lead(repo, key: str) -> dict | None:
    r = repo.conn.execute("SELECT * FROM startup_leads WHERE key=?", (key,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    for k in ("data", "reasons"):
        try:
            d[k] = json.loads(d.get(k) or ("{}" if k == "data" else "[]"))
        except ValueError:
            d[k] = {} if k == "data" else []
    return d


# ------------------------------------------------------------------ YC (public directory + public job pages)
def _batch_year(batch: str) -> int:
    m = re.search(r"(19|20)\d\d", batch or "")
    return int(m.group(0)) if m else 0


def yc_targets(companies: list[dict], *, countries: list[str], limit: int, skip_slugs: set[str]) -> list[dict]:
    """Hiring YC companies in the user's focus areas and regions, most focused and most recent first."""
    regions = set(REMOTE_REGIONS)
    for c in countries or ["US"]:
        regions |= REGION_FOR_COUNTRY.get(c, set())
    out = []
    for c in companies:
        if c.get("slug") in skip_slugs or not c.get("website") or (c.get("status") or "Active") != "Active":
            continue
        focus = sum(FOCUS_TAGS.get(t, 0) for t in c.get("tags") or [])
        if focus < 3 or not regions & set(c.get("regions") or []):
            continue
        score = focus + (2 if c.get("stage") == "Early" else 0) + (2 if _batch_year(c.get("batch")) >= 2023 else 0)
        out.append((score, _batch_year(c.get("batch")), c))
    out.sort(key=lambda t: (-t[0], -t[1], t[2]["slug"]))
    return [c for _, _, c in out[:limit]]


def page_props(page_html: str) -> dict:
    """The Inertia ``data-page`` JSON of a ycombinator.com page ({} when absent)."""
    m = re.search(r'data-page="([^"]+)"', page_html or "")
    if not m:
        return {}
    try:
        return (json.loads(htmllib.unescape(m.group(1))) or {}).get("props") or {}
    except ValueError:
        return {}


def created_days(label: str | None) -> float | None:
    """'12 days' / 'about 1 month' / 'over 2 years' -> approximate age in days (None when unreadable)."""
    m = re.search(r"(\d+|an?|one)\s+(minute|hour|day|week|month|year)s?", (label or "").lower())
    if not m:
        return None
    n = 1 if m.group(1) in ("a", "an", "one") else int(m.group(1))
    return n * {"minute": 1 / 1440, "hour": 1 / 24, "day": 1, "week": 7, "month": 30, "year": 365}[m.group(2)]


def min_years(text: str | None) -> int | None:
    if re.search(r"(?i)\bany\b|new grads? ok", text or ""):
        return 0
    m = YEARS_RX.search(text or "")
    return int(m.group(1)) if m else None


def posting_check(p: dict, *, max_years: int, authorized: list[str]) -> str | None:
    """Why a YC posting does not fit (None = eligible). Uses only the posting's own fields."""
    title = (p.get("title") or "").strip()
    from job_agent.classify import SENIOR_OR_LEADERSHIP_TITLE_RX, non_technical
    if not TARGET_ROLE_RX.search(title) or non_technical(title) or NOT_TARGET_RX.search(title):
        return "no target engineering role"
    if SENIOR_OR_LEADERSHIP_TITLE_RX.search(title):
        return "senior role"
    if (p.get("type") or "Full-time").lower() not in ("full-time", "fulltime", "full time"):
        return f"not full-time ({p.get('type')})"
    yrs = min_years(p.get("minExperience"))
    if yrs is not None and yrs > max_years:
        return f"requires {p.get('minExperience')} experience"
    visa = p.get("visa") or ""
    if NO_SPONSOR_VISA_RX.search(visa) and "US" not in authorized:
        return f"no visa sponsorship ({visa})"
    return None


def best_posting(postings: list[dict], *, max_years: int, authorized: list[str]) -> tuple[dict | None, list[str]]:
    """The eligible posting closest to the user's role order (AI, full-stack, backend, FDE, product, SWE), plus
    the reasons the others were left out."""
    ok, why = [], []
    for p in postings:
        r = posting_check(p, max_years=max_years, authorized=authorized)
        (why.append(f"{(p.get('title') or '').strip()[:60]}: {r}") if r else ok.append(p))
    if not ok:
        # the most informative reason: an engineering role's own blocker (visa, years, seniority) over "not a role"
        why.sort(key=lambda w: w.endswith("no target engineering role"))
        return None, why

    def order(p: dict) -> tuple:
        t = p.get("title") or ""
        rank = next((i for i, rx in enumerate(ROLE_ORDER) if rx.search(t)), 9)
        return (0 if min_years(p.get("minExperience")) in (0, None) else 1, rank, created_days(p.get("createdAt")) or 999)
    return sorted(ok, key=order)[0], why


def yc_tag_conflicts(posting: dict, desc: str, country: str) -> tuple[list[str], int | None]:
    """The YC page's Experience / Visa tags against the posting's own description. Returns the conflicts (never
    resolved in the tag's favour) and the description's required years (None when it states none). Preferred /
    "a plus" statements are not requirements (classify.experience_findings)."""
    from job_agent.classify import classify_visa, experience_findings
    out: list[str] = []
    tag = (posting.get("minExperience") or "").strip()
    req = [f.min_years for f in experience_findings(desc or "") if f.required]
    need = max(req) if req else None
    tag_years = min_years(tag)
    if need is not None and tag_years is not None and need != tag_years:
        out.append(f"experience: the YC tag says \"{tag}\" but the description requires {need}+ years")
    visa = (posting.get("visa") or "").strip()
    v = classify_visa(desc or "", country, [])              # what the text itself states, whatever the user's rights
    if visa and NO_SPONSOR_VISA_RX.search(visa):
        if v.status == "explicit_support":
            out.append(f"visa: the YC tag says \"{visa}\" but the description offers sponsorship "
                       f"({(v.evidence or '')[:80]})")
    elif visa and SPONSOR_VISA_RX.search(visa) and (v.status == "explicit_no_support" or v.citizen_only):
        out.append(f"visa: the YC tag says \"{visa}\" but the description says "
                   f"\"{(v.citizen_only or v.evidence or '')[:80]}\"")
    return out, need


def effective_experience(posting: dict, need: int | None) -> str:
    """The experience to rank on: the description's requirement when it is stricter than the tag."""
    tag = (posting.get("minExperience") or "").strip()
    tag_years = min_years(tag)
    if need is not None and (tag_years is None or need > tag_years):
        return f"experience: {need} years minimum (job description)"
    return tag


def yc_detail_check(desc: str, country: str, authorized: list[str]) -> str | None:
    """Eligibility from the posting's description (sponsorship, citizenship, local language): None = fine."""
    from job_agent.classify import classify_language, classify_visa
    v = classify_visa(desc or "", country, authorized)
    if v.citizen_only:
        return f"citizenship required ({v.citizen_only[:80]})"
    if v.status == "explicit_no_support":
        return f"no visa sponsorship ({(v.evidence or '')[:80]})"
    lang = classify_language(desc or "", country)
    if lang.status in REQUIRED_LANGUAGE:
        return f"{lang.language or 'local-language'} fluency required"
    return None


def collect_yc(cfg, repo, fetch: Callable, cache_dir: Path, *, now: datetime, limit: int,
               log: Callable[[str], None] = print, delay_s: float = 2.0) -> dict:
    """Read the hiring dataset (once a day) and up to ``limit`` company job pages not checked in 14 days."""
    day = now.date().isoformat()
    raw = fetch(YC_HIRING_API, cache=cache_dir / f"yc_hiring_{day}.json", delay_s=delay_s)
    companies = json.loads(raw)
    recent = (now - timedelta(days=14)).isoformat()
    checked = {r[0][3:] for r in repo.conn.execute(
        "SELECT key FROM startup_leads WHERE source='yc' AND researched_at IS NOT NULL AND researched_at>=?",
        (recent,))}
    taken = _taken_domains(repo)
    targets = [c for c in yc_targets(companies, countries=cfg.search.countries, limit=limit * 3, skip_slugs=checked)
               if domain_of(c["website"]) not in taken][:limit]
    authorized = list(cfg.candidate.work_authorized_countries or [])
    max_years = cfg.search.max_preferred_years
    stats = {"companies_in_dataset": len(companies), "pages_read": 0, "eligible_openings": 0}
    for c in targets:
        url = f"{YC_BASE}/companies/{c['slug']}/jobs"
        key = f"yc:{c['slug']}"
        try:
            props = page_props(fetch(url, cache=cache_dir / "yc" / f"{c['slug']}_{day}.html", delay_s=delay_s))
        except Exception as exc:                               # noqa: BLE001
            upsert_lead(repo, key, now, source="yc", source_url=url, company=c["name"], website=c["website"],
                        status="ERROR", reject_reason=f"jobs page not readable ({type(exc).__name__})")
            continue
        stats["pages_read"] += 1
        co = props.get("company") or {}
        posts = props.get("jobPostings") or []
        founders = [{"name": f.get("full_name"), "title": f.get("title") or "", "linkedin": f.get("linkedin_url")}
                    for f in co.get("founders") or [] if f.get("full_name")]
        base = dict(source="yc", source_url=url, company=co.get("name") or c["name"],
                    website=co.get("website") or c["website"], location=co.get("location") or c.get("all_locations"),
                    industry=", ".join(c.get("tags") or [])[:200] or c.get("industry"),
                    data={"batch": c.get("batch"), "team_size": c.get("team_size"), "one_liner": c.get("one_liner"),
                          "stage": c.get("stage"), "founders": founders,
                          "hiring_description": (co.get("hiring_description") or "")[:1500],
                          "linkedin_company": co.get("linkedin_url"), "openings": len(posts)},
                    profile_url=next((f["linkedin"] for f in founders if f.get("linkedin")), None),
                    researched_at=now.isoformat(timespec="seconds"))
        best, why = best_posting(posts, max_years=max_years, authorized=authorized)
        if best is None:
            upsert_lead(repo, key, now, **base, status="REJECTED",
                        reject_reason=("no openings listed" if not posts else "no eligible opening: " + why[0])[:300])
            continue
        job_url = YC_BASE + best["url"]
        desc = ""
        try:
            dprops = page_props(fetch(job_url, cache=cache_dir / "yc" / f"job_{best['id']}.html", delay_s=delay_s))
            desc = ((dprops.get("job") or {}).get("description") or "")[:6000]
        except Exception:                                      # noqa: BLE001
            pass
        country = "US" if (co.get("country") or "US") == "US" else co.get("country")
        bad = yc_detail_check(desc, country, authorized)
        conflicts, need = yc_tag_conflicts(best, desc, country)
        if not bad and need is not None and need > max_years:
            bad = f"the description requires {need}+ years of experience"
        if bad and conflicts:
            bad += " (YC tag conflict: " + "; ".join(conflicts) + ")"
        age = created_days(best.get("createdAt"))
        posted = (now - timedelta(days=age)).date().isoformat() if age is not None else None
        fields = dict(base, job_title=best["title"].strip(), job_url=job_url, apply_url=job_url, opening_verified=1,
                      hiring_evidence=f"Open role listed on the company's public YC jobs page: {best['title'].strip()} "
                                      f"({best.get('location') or 'location not stated'}; experience "
                                      f"{best.get('minExperience') or 'not stated'}; visa {best.get('visa') or 'not stated'};"
                                      f" posted {best.get('createdAt') or '?'} ago)"
                                      + ("; tag conflict: " + "; ".join(conflicts) if conflicts else ""),
                      posted_at=posted, posted_label=f"about {best.get('createdAt')} ago (YC page)")
        fields["data"] = {**base["data"], "posting": {k: best.get(k) for k in ("title", "location", "type",
                                                                               "minExperience", "visa", "salaryRange",
                                                                               "skills", "createdAt")},
                          "description": desc[:3000], "posting_description": desc[:3000],
                          "tag_conflicts": conflicts, "posting_years": need}
        if bad:
            upsert_lead(repo, key, now, **fields, status="REJECTED", reject_reason=bad)
            continue
        stats["eligible_openings"] += 1
        upsert_lead(repo, key, now, **fields, status="NEW")
        log(f"yc: {fields['company'][:30]:30} {best['title'].strip()[:50]}")
    return stats


# ------------------------------------------------------------------ Product Hunt (exploratory)
def ph_entries(feed_xml: str) -> list[dict]:
    ns = {"a": "http://www.w3.org/2005/Atom"}
    try:
        root = ET.fromstring(feed_xml)
    except ET.ParseError:
        return []
    out = []
    for e in root.findall("a:entry", ns):
        pid = (e.findtext("a:id", "", ns) or "").rsplit("/", 1)[-1]
        link = next((x.get("href") for x in e.findall("a:link", ns) if x.get("rel", "alternate") == "alternate"), "")
        content = htmllib.unescape(e.findtext("a:content", "", ns) or "")
        paras = [re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", p))).strip()
                 for p in re.findall(r"<p>(.*?)</p>", content, re.S)]
        out.append({"post_id": pid, "title": (e.findtext("a:title", "", ns) or "").strip(),
                    "tagline": paras[0] if paras else "", "url": link.split("?")[0],
                    "published": e.findtext("a:published", "", ns)})
    return [x for x in out if x["post_id"] and x["title"]]


def collect_product_hunt(repo, fetch: Callable, cache_dir: Path, *, now: datetime, yc_sites: dict[str, str],
                         delay_s: float = 2.0) -> dict:
    day = now.date().isoformat()
    entries = ph_entries(fetch(PH_FEED, cache=cache_dir / f"product_hunt_{day}.xml", delay_s=delay_s))
    kept = 0
    for e in entries:
        if not R.TOPIC_RX.search(e["title"] + " " + e["tagline"]):
            continue
        kept += 1
        site = yc_sites.get(norm_company(e["title"]))
        key = f"product_hunt:{e['post_id']}"
        old = lead(repo, key)
        fields = dict(source="product_hunt", source_url=e["url"], company=e["title"][:80],
                      hiring_evidence=None, posted_at=(e["published"] or "")[:10] or None,
                      posted_label="Product Hunt launch", data={"tagline": e["tagline"]})
        if site:
            fields.update(website=site, status=(old or {}).get("status") or "NEW")
        elif not (old and old.get("website")):
            fields.update(status="UNRESOLVED", reject_reason="website not known: Product Hunt refuses automated "
                                                             "product/redirect requests (HTTP 403); add it via the "
                                                             "manual import if interesting")
        upsert_lead(repo, key, now, **fields)
    return {"entries": len(entries), "on_topic": kept}


# ------------------------------------------------------------------ alert emails (Handshake, Wellfound, ...)
STARTUP_ALERT_SENDERS = {
    "handshake": ("joinhandshake.com",), "wellfound": ("wellfound.com", "angel.co"),
    "builtin": ("builtin.com",), "wttj": ("welcometothejungle.com", "otta.com"), "linkedin": ("linkedin.com",)}
STARTUP_ALERT_QUERY = ("from:(joinhandshake.com OR wellfound.com OR angel.co OR builtin.com OR "
                       "welcometothejungle.com OR otta.com OR jobalerts-noreply@linkedin.com)")
STARTUP_LINK_RX = {
    "handshake": re.compile(r"^https://(?:app\.|[a-z0-9-]+\.)?joinhandshake\.com/(?:stu/)?jobs/(\d+)", re.I),
    "wellfound": re.compile(r"^https://(?:www\.)?(?:wellfound\.com|angel\.co)/(?:company/[^/]+/)?jobs/(\d+)", re.I),
    "builtin": re.compile(r"^https://(?:www\.)?builtin[a-z]*\.com/job/[^?#]*?/(\d+)", re.I),
    "wttj": re.compile(r"^https://(?:app\.|www\.)?(?:welcometothejungle\.com|otta\.com)/(?:[a-z]{2}/)?"
                       r"(?:companies/[^/]+/)?jobs/([A-Za-z0-9_-]+)", re.I),
    "linkedin": re.compile(r"^https://(?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com/(?:comm/)?jobs/view/(\d+)", re.I),
}
STARTUP_HINT_RX = re.compile(r"\b(startups?|seed|series [abc]|early[- ]stage|y ?combinator|yc)\b", re.I)


def board_of_sender(from_addr: str) -> str | None:
    dom = (from_addr or "").rpartition("@")[2].lower()
    for board, doms in STARTUP_ALERT_SENDERS.items():
        if any(dom == d or dom.endswith("." + d) for d in doms):
            return board
    return None


def parse_startup_alert(msg, yc_names: set[str]) -> list[dict]:
    """Company leads from one alert email. LinkedIn alerts count only for startup searches (the alert's subject
    names a startup term) or for companies in the public YC list."""
    from job_agent.mail.job_alerts import SKIP_TEXT, _company_location
    board = board_of_sender(msg.from_addr)
    if board is None:
        return []
    startup_search = bool(STARTUP_HINT_RX.search(msg.subject or ""))
    out, seen = [], set()
    for url, text, after in msg.anchors:
        rx = STARTUP_LINK_RX[board]
        m = rx.match(url or "")
        title = re.sub(r"\s+", " ", text or "").strip()
        if not m or len(title) < 4 or SKIP_TEXT.search(title) or not TARGET_ROLE_RX.search(title):
            continue
        company, location = _company_location(after)
        if not company or norm_company(company) in seen:
            continue
        if board == "linkedin" and not startup_search and norm_company(company) not in yc_names:
            continue
        seen.add(norm_company(company))
        out.append({"board": board, "job_id": m.group(1), "title": title[:160], "company": company[:80],
                    "location": location, "url": url.split("?")[0], "received_at": msg.received_at,
                    "subject": (msg.subject or "")[:160]})
    return out


def collect_alerts(cfg, repo, *, now: datetime, yc_sites: dict[str, str], messages=None, transport=None,
                   lookback_days: int = 7) -> dict:
    if messages is None:
        from job_agent.mail.gmail import GmailClient, MailAuthError
        if not cfg.mail.enabled:
            return {"status": "disabled (mail.enabled: false)"}
        try:
            client = GmailClient(cfg.path(cfg.mail.secrets_dir), "read", transport)
            if client.identity() != (cfg.mail.account or "").lower():
                return {"status": "error: authorized Gmail account does not match mail.account (no mail read)"}
            ids = client.list_ids(f"newer_than:{lookback_days}d {STARTUP_ALERT_QUERY}", 100)
            messages = [client.get(i) for i in ids]
        except (MailAuthError, OSError, ValueError) as exc:
            return {"status": f"error: {str(exc)[:200]}"}
    by_board: dict[str, int] = {}
    yc_names = set(yc_sites)
    for msg in messages:
        for a in parse_startup_alert(msg, yc_names):
            key = f"alert:{a['board']}:{norm_company(a['company'])}"
            old = lead(repo, key)
            site = yc_sites.get(norm_company(a["company"])) or (old or {}).get("website")
            upsert_lead(repo, key, now, source=f"alert:{a['board']}", source_url=a["url"], company=a["company"],
                        job_title=a["title"], location=a["location"], website=site,
                        posted_at=(a["received_at"] or "")[:10] or None, posted_label="alert email received",
                        hiring_evidence=f"{SOURCE_LABELS[f'alert:' + a['board']]} for \"{a['title']}\" "
                                        f"(received {(a['received_at'] or '')[:10]}; the board page is not read)",
                        status=(old or {}).get("status") if old and old["status"] not in ("UNRESOLVED",) else "NEW",
                        data={"alert_subject": a["subject"]})
            by_board[a["board"]] = by_board.get(a["board"], 0) + 1
    return {"status": "ok", "emails": len(messages), "leads_by_board": by_board}


# ------------------------------------------------------------------ manual import (LinkedIn links, founder posts)
def manual_kind(url: str) -> str:
    u = (url or "").lower()
    if "linkedin.com/jobs/" in u:
        return "linkedin_job"
    if "linkedin.com/company/" in u:
        return "linkedin_company"
    if "linkedin.com/posts/" in u or "linkedin.com/feed/update" in u:
        return "founder_post"
    return "link"


def collect_manual(repo, inbox: Path, *, now: datetime, yc_sites: dict[str, str]) -> dict:
    """Rows of ``inbox/*.csv`` (header: url, company, website, title, note). Processed files are renamed *.done."""
    rows = 0
    for f in sorted(inbox.glob("*.csv")) if inbox.is_dir() else []:
        with f.open(encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
                company = row.get("company") or ""
                if not company:
                    continue
                url = row.get("url") or row.get("website") or ""
                kind = manual_kind(url)
                site = row.get("website") or yc_sites.get(norm_company(company)) or \
                    (url if kind == "link" and url.startswith("http") else "")
                key = f"manual:{norm_company(company) or hashlib.sha1(url.encode()).hexdigest()[:10]}"
                note = row.get("note") or ""
                upsert_lead(repo, key, now, source="manual", source_url=url or site, company=company,
                            website=site or None, job_title=row.get("title") or None,
                            hiring_evidence=(f"Founder post you imported ({url}): {note[:300]}" if kind == "founder_post"
                                             else f"LinkedIn job you imported ({url})" if kind == "linkedin_job"
                                             else f"Imported by you: {note[:300]}" if note else "Imported by you"),
                            posted_label="imported by you", status="NEW" if site else "UNRESOLVED",
                            reject_reason=None if site else "add the company website to the import row",
                            data={"kind": kind, "note": note[:1000]})
                rows += 1
        f.replace(f.with_suffix(".csv.done"))
    return {"rows": rows}


# ------------------------------------------------------------------ research (company site + official opening)
def _taken_domains(repo) -> set[str]:
    return {r[0] for r in repo.conn.execute("SELECT c.domain FROM outreach o JOIN companies c ON c.id=o.company_id")}


ATS_APIS = (("greenhouse", "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"),
            ("lever", "https://api.lever.co/v0/postings/{slug}?mode=json"),
            ("ashby", "https://api.ashbyhq.com/posting-api/job-board/{slug}"))


def ats_openings(raw: str, ats: str) -> list[tuple[str, str]]:
    """(title, official url) pairs from a public ATS board API response."""
    try:
        d = json.loads(raw)
    except ValueError:
        return []
    if ats == "greenhouse":
        return [(j.get("title", ""), j.get("absolute_url", "")) for j in d.get("jobs") or []]
    if ats == "lever":
        return [(j.get("text", ""), j.get("hostedUrl", "")) for j in d if isinstance(j, dict)] if isinstance(d, list) else []
    return [(j.get("title", ""), j.get("jobUrl", "")) for j in d.get("jobs") or []]


def verify_opening(repo, ld: dict, fetch: Callable, cache_dir: Path, careers_url: str, *, max_years: int,
                   delay_s: float) -> tuple[str, str, str] | None:
    """An open target role on the employer's own board: (title, url, how). Stored official postings first, then
    the careers page's ATS board, then public ATS APIs under the company's name. Never an aggregator page."""
    from job_agent.board_discovery import board_of
    from job_agent.classify import SENIOR_OR_LEADERSHIP_TITLE_RX
    name = norm_company(ld["company"])

    def fits(title: str) -> bool:
        return bool(TARGET_ROLE_RX.search(title or "")) and not SENIOR_OR_LEADERSHIP_TITLE_RX.search(title or "")
    for r in repo.conn.execute(
            "SELECT title, canonical_apply_url FROM jobs WHERE status NOT IN ('CLOSED','STALE','WITHDRAWN') AND "
            "source IN ('greenhouse','lever','ashby','smartrecruiters','recruitee') AND "
            "replace(replace(lower(employer),' ',''),'.','') LIKE ? ORDER BY first_seen_at DESC LIMIT 50",
            (f"{name}%",)).fetchall() if len(name) >= 4 else []:
        if fits(r[0]) and r[1]:
            return r[0], r[1], "employer's official ATS board (already in the jobs database)"
    slugs = []
    b = board_of(careers_url) if careers_url else None
    if b:
        slugs.append((b[0], b[1]))
    slugs += [(ats, name) for ats, _ in ATS_APIS if len(name) >= 4]
    for ats, slug in list(dict.fromkeys(slugs))[:4]:
        tpl = dict(ATS_APIS).get(ats)
        if not tpl:
            continue
        try:
            raw = fetch(tpl.format(slug=slug), cache=cache_dir / "ats" / f"{ats}_{slug}.json", delay_s=delay_s)
        except Exception:                                      # noqa: BLE001  (404: no board under that name)
            continue
        hit = [(t, u) for t, u in ats_openings(raw, ats) if fits(t) and u]
        if hit:
            want = (ld.get("job_title") or "").lower()
            t, u = next(((t, u) for t, u in hit if want and t.lower() == want), hit[0])
            return t, u, f"employer's official {ats.title()} board"
    return None


def research_leads(cfg, repo, rm, pf: S.PoliteFetcher, fetch: Callable, cache_dir: Path, *, now: datetime,
                   limit: int, log: Callable[[str], None] = print) -> dict:
    """Company site (description, personal address printed on its own pages, careers link) and the official
    opening for up to ``limit`` NEW leads. Duplicates (same domain in another lead or in outreach) are marked."""
    taken = _taken_domains(repo)
    # hiring evidence first: an exploratory launch never shadows the same company's job lead
    rows = repo.conn.execute("SELECT key FROM startup_leads WHERE status='NEW' AND website IS NOT NULL "
                             "ORDER BY opening_verified DESC, source IN ('product_hunt','show_hn'), first_seen_at "
                             "LIMIT ?", (limit,)).fetchall()
    done = {"researched": 0, "duplicates": 0}
    for (key,) in rows:
        rm.guard("startup_research")
        ld = lead(repo, key)
        dom = ld["domain"] or domain_of(ld["website"])
        ts = now.isoformat(timespec="seconds")
        if dom in taken:
            upsert_lead(repo, key, now, status="DUPLICATE", duplicate_of="outreach", researched_at=ts,
                        reject_reason="company already has an outreach record")
            done["duplicates"] += 1
            continue
        exploratory = ld["source"] in EXPLORATORY_SOURCES
        other = repo.conn.execute("SELECT key FROM startup_leads WHERE domain=? AND key<>? AND status NOT IN "
                                  "('DUPLICATE','NEW','UNRESOLVED') AND (? OR source NOT IN ('product_hunt',"
                                  "'show_hn')) ORDER BY first_seen_at LIMIT 1", (dom, key, int(exploratory))).fetchone()
        if other:
            upsert_lead(repo, key, now, status="DUPLICATE", duplicate_of=other[0], researched_at=ts,
                        reject_reason=f"same company as {other[0]}")
            done["duplicates"] += 1
            continue
        site = ld["website"] if ld["website"].startswith("http") else f"https://{ld['website']}"
        res = S.explore_site({"site": site, "domain": dom}, pf)
        fields = dict(website=site, domain=dom, careers_url=res["careers_url"] or None, researched_at=ts,
                      contact_email=res["email"] or None, contact_source_url=res["email_source_url"] or None,
                      contact_name=res["contact_name"] or None, contact_role=res["contact_role"] or None,
                      data={**ld["data"], "description": res["description"], "site_ok": res["site_ok"],
                            "profiles": res["profiles"], "automation_text": res["automation_text"],
                            "site_note": res["note"]})
        if res["profiles"] and not ld.get("profile_url"):
            fields["profile_url"] = res["profiles"][0]
        if not ld["opening_verified"] and ld["source"] not in EXPLORATORY_SOURCES:
            got = verify_opening(repo, ld, fetch, cache_dir, res["careers_url"],
                                 max_years=cfg.search.max_preferred_years, delay_s=cfg.resources.research_delay_s)
            if got:
                fields.update(job_title=got[0], job_url=got[1], apply_url=got[1], opening_verified=1,
                              hiring_evidence=(ld.get("hiring_evidence") or "") + f"; open role verified on the {got[2]}")
        status = "RESEARCHED" if res["site_ok"] else "REJECTED"
        upsert_lead(repo, key, now, **fields, status=status,
                    reject_reason=None if res["site_ok"] else f"company website not readable ({res['note']})")
        done["researched"] += 1
        if not exploratory:                                    # a job lead supersedes the company's launch lead
            with repo.tx():
                repo.conn.execute("UPDATE startup_leads SET status='DUPLICATE', duplicate_of=?, reject_reason=? "
                                  "WHERE domain=? AND key<>? AND source IN ('product_hunt','show_hn') AND "
                                  "status NOT IN ('PICKED','DUPLICATE')", (key, f"same company as {key}", dom, key))
        log(f"{key[:40]:40} site {'ok' if res['site_ok'] else 'no'}; contact "
            f"{'found' if res['email'] else 'none'}; opening {'verified' if fields.get('opening_verified') or ld['opening_verified'] else 'not verified'}")
    return done


def share_websites(repo, now: datetime) -> int:
    """A website one source knows (YC list, manual import) resolves the same company's leads from other sources
    (an alert names only the company). Matched by normalized company name; nothing is guessed."""
    known: dict[str, str] = {}
    for name, site in repo.conn.execute("SELECT company, website FROM startup_leads WHERE website IS NOT NULL "
                                        "ORDER BY first_seen_at"):
        known.setdefault(norm_company(name), site)
    n = 0
    for key, name in repo.conn.execute("SELECT key, company FROM startup_leads WHERE website IS NULL AND "
                                       "status IN ('NEW','UNRESOLVED')").fetchall():
        site = known.get(norm_company(name)) if len(norm_company(name)) >= 3 else None
        if site:
            upsert_lead(repo, key, now, website=site, status="NEW", reject_reason=None)
            n += 1
    return n


def yc_site_index(cache_dir: Path, now: datetime) -> dict[str, str]:
    """Company name -> website from today's cached YC dataset (no request; {} when not read today)."""
    f = cache_dir / f"yc_hiring_{now.date().isoformat()}.json"
    if not f.is_file():
        old = sorted(cache_dir.glob("yc_hiring_*.json"))
        f = old[-1] if old else f
    try:
        return {norm_company(c["name"]): c["website"] for c in json.loads(f.read_text(encoding="utf-8"))
                if c.get("website") and len(norm_company(c["name"])) >= 3}
    except (OSError, ValueError):
        return {}


def discover(cfg, repo, rm, *, fetch: Callable = R.fetch, now: datetime | None = None, sources=None,
             yc_limit: int = 30, research_limit: int = 40, messages=None, transport=None,
             log: Callable[[str], None] = print) -> dict:
    """One discovery pass over the permitted sources, then research of new leads. Returns counts per source."""
    now = now or utc_now()
    sources = set(sources or ("yc", "product_hunt", "alerts", "manual"))
    rdir = cfg.path("data/outreach_research")
    cache = rdir / "startup_sources"
    cache.mkdir(parents=True, exist_ok=True)
    delay = max(cfg.resources.research_delay_s, 1.0)
    out: dict = {}
    if "yc" in sources:
        try:
            out["yc"] = collect_yc(cfg, repo, fetch, cache, now=now, limit=yc_limit, log=log, delay_s=delay)
        except Exception as exc:                               # noqa: BLE001
            out["yc"] = {"status": f"error: {type(exc).__name__}: {str(exc)[:160]}"}
    sites = yc_site_index(cache, now)
    if "product_hunt" in sources:
        try:
            out["product_hunt"] = collect_product_hunt(repo, fetch, cache, now=now, yc_sites=sites, delay_s=delay)
        except Exception as exc:                               # noqa: BLE001
            out["product_hunt"] = {"status": f"error: {type(exc).__name__}: {str(exc)[:160]}"}
    if "alerts" in sources:
        out["alerts"] = collect_alerts(cfg, repo, now=now, yc_sites=sites, messages=messages, transport=transport)
    if "manual" in sources:
        out["manual"] = collect_manual(repo, rdir / "inbox", now=now, yc_sites=sites)
    out["websites_shared"] = share_websites(repo, now)
    pf = S.PoliteFetcher(rdir / "pages", fetch, delay_s=delay)
    out["research"] = research_leads(cfg, repo, rm, pf, fetch, cache, now=now, limit=research_limit, log=log)
    repo.event("startup_discovery", "ok", message=json.dumps(out, ensure_ascii=False)[:900])
    return out


# ------------------------------------------------------------------ ranking inputs (for outreach_recommend)
def lead_inputs(repo) -> list[tuple[dict, dict, dict]]:
    """(candidate, assessment, lead) for every researched lead without an outreach record, in the shapes
    outreach_rank.rank expects. Text comes from the company's own pages and the source listing only."""
    out = []
    # HN rows are only stored rankings (build_batch ranks HN posts from their own research): never a second lead
    for (key,) in repo.conn.execute("SELECT key FROM startup_leads WHERE status IN ('RESEARCHED','QUALIFIED',"
                                    "'BELOW_THRESHOLD') AND outreach_id IS NULL AND source NOT IN ('hn','show_hn')"
                                    ).fetchall():
        ld = lead(repo, key)
        d = ld["data"]
        posting = d.get("posting") or {}
        # a tag the description contradicts is never used for ranking (yc_tag_conflicts)
        exp = effective_experience(posting, d.get("posting_years"))
        visa = "" if any(c.startswith("visa") for c in d.get("tag_conflicts") or []) else posting.get("visa") or ""
        head = " | ".join(x for x in (ld["company"], ld.get("job_title") or "", ld.get("location") or "",
                                      exp, visa) if x)
        text = "\n".join(x for x in (d.get("description") or "", d.get("one_liner") or "", d.get("tagline") or "",
                                     d.get("hiring_description") or "", exp and f"Experience: {exp}" or "",
                                     visa and f"Visa: {visa}" or "",
                                     " ".join(posting.get("skills") or []), d.get("note") or "") if x)
        if re.search(r"(?i)will sponsor", visa):
            text += "\nWe sponsor visas."
        excluded = []
        if d.get("automation_text"):
            excluded.append("contains text aimed at automated tools (untrusted)")
        email = ld.get("contact_email") or ""
        if email and R.ROLE_LOCAL_RX.match(email):
            excluded.append("shared role inbox, not a person")
            email = ""
        cand = {"post_id": key.split(":", 1)[1], "headline": head, "text": text, "posted_at": ld.get("posted_at"),
                "contact_name": ld.get("contact_name") or "", "contact_role": ld.get("contact_role") or "",
                "description": d.get("description") or "", "profiles": d.get("profiles") or [],
                "careers_url": ld.get("careers_url") or "", "source_url": ld.get("source_url"),
                "early_career": min_years(exp) == 0,
                "domain": ld["domain"]}
        a = {"post_id": cand["post_id"], "company": ld["company"], "email": email,
             "email_source_url": ld.get("contact_source_url") or "", "email_on_source": bool(email),
             "official_site": ld["website"], "site_ok": bool(d.get("site_ok")), "name_on_site": bool(d.get("description")),
             "job_urls": [ld["job_url"]] if ld.get("opening_verified") and ld.get("job_url") else [],
             "excluded": excluded, "headline": head}
        out.append((cand, a, ld))
    return out


def source_stats(repo, day: str | None = None) -> list[dict]:
    """Per-source counts for the dashboard: companies discovered, verified openings, qualified, drafts,
    duplicates and the most common rejection reasons."""
    rows = repo.conn.execute(
        "SELECT l.source, COUNT(*) n, SUM(l.opening_verified) openings, "
        "SUM(l.status IN ('QUALIFIED','PICKED')) qualified, SUM(l.status='PICKED') picked, "
        "SUM(l.status='DUPLICATE') dups, SUM(l.status='UNRESOLVED') unresolved, "
        "SUM(o.draft_id IS NOT NULL) drafts, SUM(o.id IS NOT NULL AND o.contact_id IS NULL) manual "
        "FROM startup_leads l LEFT JOIN outreach o ON o.id=l.outreach_id GROUP BY l.source ORDER BY n DESC").fetchall()
    out = []
    for r in rows:
        reasons = repo.conn.execute(
            "SELECT reject_reason, COUNT(*) FROM startup_leads WHERE source=? AND status IN ('REJECTED',"
            "'BELOW_THRESHOLD','UNRESOLVED','ERROR') AND reject_reason IS NOT NULL GROUP BY 1",
            (r["source"],)).fetchall()
        short = {}
        for reason, n in reasons:
            parts = reason.split(": ")                     # "no eligible opening: <title>: <why> (<detail>)"
            k = (parts[0] + ": " + parts[-1] if len(parts) > 2 else parts[0]) if len(parts) > 1 else reason
            k = re.sub(r"\s*\(.*$", "", k)[:70]
            k = re.sub(r"^score \d+ below \d+$", "score below the minimum", k)
            short[k] = short.get(k, 0) + n
        out.append({"source": r["source"], "label": SOURCE_LABELS.get(r["source"], r["source"]), "companies": r["n"],
                    "openings": r["openings"] or 0, "qualified": r["qualified"] or 0, "picked": r["picked"] or 0,
                    "drafts": r["drafts"] or 0, "manual": r["manual"] or 0, "duplicates": r["dups"] or 0,
                    "unresolved": r["unresolved"] or 0, "reasons": sorted(short.items(), key=lambda t: -t[1])[:4]})
    return out

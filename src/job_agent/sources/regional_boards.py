"""Regional and graduate job boards with a permitted automated path (audited 2026-12-17; see config/sources.yaml).

Two kinds of rows:

* **Board-native** (source ``board:<id>``): the posting lives on the board itself (Arbeitnow, Canada Job Bank,
  Magnet.me / JobThing / Japan Dev detail pages). The board's own stated publication time is kept as the posted
  time (``posted_source = board:<id>:<field>``, confidence *medium*, labelled "board date" in the dashboard; never
  presented as an employer ATS date). A row counts as open while it is listed in the board's feed today (the same
  rule as official ATS feeds). Every eligibility rule (role, seniority, sponsorship, citizenship, language, start
  date) applies unchanged.
* **Leads** (source ``evj:<id>``): EuropeVisaJobs rows point to the employer's own ATS posting. Its date is an
  aggregator listing date (lower bound only); the official posting is verified, and its ATS publication time
  read, before a job can be selected. The feed's sponsorship evidence is the *employer's* sponsor-register
  listing, kept as a note, never as confirmation that this job sponsors.

Access rules (robots.txt / published API terms) are re-checked at run time where a page is fetched; a refused or
challenged request stops that source for the day (never bypassed).
"""
from __future__ import annotations

import html
import json
import re
import urllib.robotparser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus, urlsplit

from job_agent.freshness import iso, page_posted_date, reconcile_page_date
from job_agent.models import JobInput
from job_agent.replenish import SourceBlocked, SourceTransient, la_day
from job_agent.sources import memcache
from job_agent.sources.ats_feeds import _FeedSource
from job_agent.sources.http import HttpClient, NotFound

ATOM = "{http://www.w3.org/2005/Atom}"
SM = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
ISO2 = {"GB": "UK", "UK": "UK", "NL": "NL", "DE": "DE", "IE": "IE", "CA": "CA", "JP": "JP", "NZ": "NZ", "AU": "AU",
        "US": "US", "CN": "CN"}
TECH_SLUG = re.compile(r"engineer|developer|software|programmer|data-|machine-learning|ml-|ai-|-ai|cloud|devops|"
                       r"platform|backend|back-end|frontend|full-?stack|graduate|junior|trainee|sre|security|"
                       r"solutions|forward-deployed|ontwikkelaar|entwickler|informatik", re.I)
# robots.txt crawl delays / published request rates, applied per host by HttpClient
HOST_INTERVALS = {"www.jobbank.gc.ca": 5.0, "europevisajobs.com": 1.0, "www.arbeitnow.com": 1.0,
                  "magnet.me": 2.0, "jobthing.nl": 2.0}
SENIOR_SLUG = re.compile(r"(^|-)(senior|sr|staff|principal|lead|head|director|manager|architect)(-|$)", re.I)


def _visible_text(page: str) -> str:
    """Page text outside <script>/<style> (the JSON-LD description is not the page's own "Posted" line)."""
    return _text(re.sub(r"<(script|style)\b.*?</\1>", " ", page or "", flags=re.S | re.I))


# A board's structured job fields shown on the page (Magnet.me: "Work experience 2 to 5 years",
# "Required languages German ( Fluent ) English ( Fluent )"). Only the posting's own field block is read.
_SALARY_RX = re.compile(r"\bSalary\s+(€\s?[\d.,]+(?:\s*[-–]\s*€\s?[\d.,]+)?\s+per\s+(?:month|year|hour))", re.I)
_WORK_EXP_RX = re.compile(r"\bWork experience\s+(\d{1,2})\s*(?:\+|to\s+\d{1,2})?\s*years?\b", re.I)
_REQ_LANGS_RX = re.compile(r"\bRequired languages?\s+((?:[A-Z][a-z]+\s*\(\s*[A-Za-z /-]+?\s*\)\s*)+)")
_ONE_LANG_RX = re.compile(r"([A-Z][a-z]+)\s*\(\s*([A-Za-z /-]+?)\s*\)")


def _board_fields(visible: str) -> dict:
    out: dict = {}
    if (m := _WORK_EXP_RX.search(visible or "")):
        out["min_years"] = int(m.group(1))
    if (m := _SALARY_RX.search(visible or "")):
        out["salary"] = re.sub(r"\s+", " ", m.group(1))
    if (m := _REQ_LANGS_RX.search(visible or "")):
        out["languages"] = [f"{a} ({b})" for a, b in _ONE_LANG_RX.findall(m.group(1))]
    return out


# Sequential listing ids (user rule 2026-12-26): a posting whose id is far below the ids of the other postings
# dated the same day is probably an old listing with a refreshed date. Flagged "possibly_reposted", kept apart from
# the date-based "reposted" (freshness.reconcile_page_date); the evidence is the id, never a date.
ID_GAP = 10_000                  # Magnet.me ids grow ~500/day: 10k is roughly three weeks
ID_MIN_PEERS = 3


def flag_old_listing_ids(jobs: list, id_rx: "re.Pattern | None", label: str = "board") -> list:
    if id_rx is None:
        return jobs
    ids: dict[int, int] = {}
    days: dict[str, list[int]] = {}
    for k, j in enumerate(jobs):
        m = id_rx.search(j.source_url or "")
        if m and j.posted_at:
            ids[k] = int(m.group(1))
            days.setdefault(j.posted_at[:10], []).append(ids[k])
    out = list(jobs)
    for k, n in ids.items():
        day = jobs[k].posted_at[:10]
        peers = sorted(days[day])
        peers.remove(n)
        if len(peers) < ID_MIN_PEERS:
            continue
        med = peers[len(peers) // 2] if len(peers) % 2 else (peers[len(peers) // 2 - 1] + peers[len(peers) // 2]) // 2
        if med - n > ID_GAP:
            note = (f"possibly_reposted: {label} listing id {n} is {med - n:,} below the median id {med} of "
                    f"{len(peers)} other postings dated {day} (evidence: listing id, not a date)")
            out[k] = jobs[k].model_copy(update={"listing_flags": [*jobs[k].listing_flags, note]})
    return out


def _text(h: str) -> str:
    h = html.unescape(html.unescape(h or ""))
    h = re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", h, flags=re.I)
    return re.sub(r"[ \t]+", " ", re.sub(r"<[^>]+>", " ", h)).strip()


def _xml(text: str):
    if re.search(r"<!DOCTYPE|<!ENTITY", text[:2000], re.I):
        raise SourceTransient("XML contains a DTD; refused")
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise SourceTransient(f"not valid XML ({exc})") from exc


class _BoardSource(_FeedSource):
    """Board-native source: kind "board"; rows carry the board's stated publication time."""
    kind = "board"

    def __init__(self, source_id: str, url: str, http: HttpClient, **kw):
        super().__init__(source_id, "", http, **kw)
        self.url = url

    def _url(self) -> str:
        return self.url

    def _board_job(self, *, field: str, posted: str | None, **kw) -> JobInput | None:
        return self._job(posted_at=posted, posted_source=f"board:{self.board}:{field}" if posted else None,
                         posted_confidence="medium" if posted else None, **kw)


class ArbeitnowFeed(_BoardSource):
    """Arbeitnow's public job-board API (no key; ~100 newest postings per page, follow links.next)."""
    pages = 3

    def all_jobs(self, now: datetime) -> list[JobInput]:
        day = la_day(now, self.tz) + self.cache_slot
        hit = memcache.cached(self, day)
        if hit is not None:
            return hit
        out, url = [], self.url
        for _ in range(self.pages):
            data = self.http.get_json(url, day=day) or {}
            out += self._parse(data)
            url = (data.get("links") or {}).get("next")
            if not url or not str(url).startswith(self.url.split("?")[0]):
                break
        return memcache.remember(self, day, out)

    def _parse(self, data) -> list[JobInput]:
        out = []
        for r in (data or {}).get("data") or []:
            title, emp, url = (r.get("title") or "").strip(), (r.get("company_name") or "").strip(), r.get("url") or ""
            # LinkedIn-imported copies carry the company name with "linkedin" glued on ("Artefactlinkedin"): the
            # same posting as the direct one, so the name is normalised for deduplication
            emp = re.sub(r"(?<=[a-z0-9])linkedin$", "", emp).strip()
            if not (title and emp and url.startswith("https://")):
                continue
            loc = (r.get("location") or "").strip()
            remote = str(r.get("remote")).lower() == "true"
            hint = None if loc and loc.lower() != "remote" else ("DE" if remote else None)
            created = r.get("created_at")
            job = self._board_job(field="created_at", posted=iso(int(created)) if str(created).isdigit() else None,
                                  source_id=str(r.get("slug") or url), title=title, employer=emp,
                                  location=loc or ("Remote (Germany)" if remote else ""), location_text=loc,
                                  country_hint=hint, source_url=url, apply_url=url,
                                  remote_type="remote" if remote else None,
                                  jd_text=f"{title}\n{_text(r.get('description') or '')}"[:60000])
            if job:
                out.append(job)
        return out


class JobBankAtomFeed(_BoardSource):
    """Canada Job Bank search feeds (Atom; robots.txt asks for a 5 s crawl delay). One feed per search term."""
    terms = ("software developer", "software engineer", "web developer", "full stack developer",
             "data scientist", "machine learning engineer", "cloud engineer", "devops engineer",
             "junior developer", "computer programmer")

    def all_jobs(self, now: datetime) -> list[JobInput]:
        day = la_day(now, self.tz) + self.cache_slot
        hit = memcache.cached(self, day)
        if hit is not None:
            return hit
        out, seen = [], set()
        for t in self.terms:
            u = f"{self.url}?searchstring={quote_plus(t)}&sort=D"
            for j in self.parse_atom(self.http.get(u, day=day, accept="application/atom+xml").text()):
                if j.source_id not in seen:
                    seen.add(j.source_id)
                    out.append(j)
        return memcache.remember(self, day, out)

    def parse_atom(self, text: str) -> list[JobInput]:
        out = []
        for e in _xml(text).findall(f"{ATOM}entry"):
            title = _text(e.findtext(f"{ATOM}title") or "")
            link = next((x.get("href") for x in e.findall(f"{ATOM}link")), "") or ""
            summ = _text(e.findtext(f"{ATOM}summary") or "")
            emp = (re.search(r"Employer:\s*(.+?)(?:\n|Salary:|$)", summ) or [None, ""])[1].strip()
            loc = (re.search(r"Location:\s*(.+?)(?:\n|Employer:|$)", summ) or [None, ""])[1].strip()
            if not (title and emp and link.startswith("https://www.jobbank.gc.ca/")):
                continue
            job = self._board_job(field="updated", posted=iso(e.findtext(f"{ATOM}updated")),
                                  source_id=link.rsplit("/", 1)[-1], title=title.title(), employer=emp,
                                  location=f"{loc}, Canada", location_text=f"{loc}, Canada", country_hint="CA",
                                  source_url=link, apply_url=link, jd_text=f"{title}\n{summ}")
            if job:
                out.append(job)
        return out


class SitemapJsonLdFeed(_BoardSource):
    """A board's published job sitemap + schema.org JobPosting (JSON-LD) on each detail page (Magnet.me,
    JobThing, Japan Dev). Only URLs modified in the last 7 days whose slug names a technical, non-senior role are
    opened, at most `max_details` new pages per California day (pages are cached for the day), after checking
    robots.txt for each URL."""
    max_details = 40
    url_rx = re.compile(r".")
    default_country: str | None = None
    lead = False                  # True: the board aggregates other employers' postings -> a lead, not a posting
    id_rx: re.Pattern | None = None   # sequential listing id in the URL (possibly_reposted check)
    board_label = "board"

    def __init__(self, source_id: str, url: str, http: HttpClient, **kw):
        super().__init__(source_id, url, http, **kw)
        self._robots: urllib.robotparser.RobotFileParser | None = None

    def _robots_ok(self, url: str) -> bool:
        if self._robots is None:
            p = urlsplit(url)
            rp = urllib.robotparser.RobotFileParser()
            try:
                rp.parse(self.http.get(f"{p.scheme}://{p.netloc}/robots.txt", accept="text/plain").text().splitlines())
            except NotFound:
                rp.parse([])
            except (SourceBlocked, SourceTransient) as exc:
                raise SourceBlocked(f"robots.txt not readable ({exc}); stopped") from exc
            self._robots = rp
        return self._robots.can_fetch("*", url)

    def _sitemap_urls(self, text: str, now: datetime) -> list[tuple[str, str]]:
        root = _xml(text)
        cutoff = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
        out = []
        for u in root.findall(f"{SM}url"):
            loc, mod = (u.findtext(f"{SM}loc") or "").strip(), (u.findtext(f"{SM}lastmod") or "").strip()
            if not loc.startswith("https://") or not self.url_rx.search(loc) or (mod and mod[:19] < cutoff):
                continue
            slug = urlsplit(loc).path.rsplit("/", 1)[-1]
            if TECH_SLUG.search(slug) and not SENIOR_SLUG.search(slug):
                out.append((loc, mod))
        return sorted(out, key=lambda x: x[1], reverse=True)

    def all_jobs(self, now: datetime) -> list[JobInput]:
        day = la_day(now, self.tz)                       # detail pages: once per California day, not per slot
        hit = memcache.cached(self, day)
        if hit is not None:
            return hit
        urls = self._sitemap_urls(self.http.get(self.url, day=day, accept="application/xml").text(), now)
        out = []
        for loc, _mod in urls[: self.max_details]:
            if not self._robots_ok(loc):
                continue
            try:
                page = self.http.get(loc, day=day, accept="text/html").text()
            except NotFound:
                continue
            job = self.parse_page(page, loc)
            if job:
                out.append(job)
        return memcache.remember(self, day, flag_old_listing_ids(out, self.id_rx, self.board_label))

    def parse_page(self, page: str, url: str) -> JobInput | None:
        for m in re.finditer(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", page, re.S | re.I):
            try:
                d = json.loads(m.group(1))
            except ValueError:
                continue
            for x in (d if isinstance(d, list) else d.get("@graph", [d]) if isinstance(d, dict) else []):
                if isinstance(x, dict) and x.get("@type") == "JobPosting":
                    return self._from_ld(x, url, page)
        return None

    def _from_ld(self, x: dict, url: str, page: str | None = None) -> JobInput | None:
        title = _text(x.get("title") or "")
        org = x.get("hiringOrganization") or {}
        emp = _text(org.get("name") if isinstance(org, dict) else str(org))
        locs = x.get("jobLocation") or []
        locs = locs if isinstance(locs, list) else [locs]
        addr = (locs[0] or {}).get("address", {}) if locs and isinstance(locs[0], dict) else {}
        addr = addr if isinstance(addr, dict) else {}
        city = addr.get("addressLocality") or ""
        cc = addr.get("addressCountry") or ""
        cc = cc.get("name", "") if isinstance(cc, dict) else cc
        hint = ISO2.get(str(cc).upper()[:2]) if cc else self.default_country
        valid = x.get("validThrough")
        if valid and iso(valid) and iso(valid) < datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"):
            return None                                   # the board says the posting has expired
        exp = x.get("experienceRequirements")
        months = exp.get("monthsOfExperience") if isinstance(exp, dict) else None
        extra = f"\nRequired experience: {int(months) // 12} years" if str(months or "").isdigit() and \
            int(months) >= 12 else ""
        shown_fields = _board_fields(_visible_text(page)) if page else {}
        if not extra and shown_fields.get("min_years") is not None:
            extra = f"\nRequired experience: {shown_fields['min_years']} years"
        if shown_fields.get("salary"):
            extra += "\nSalary: " + shown_fields["salary"]
        if shown_fields.get("languages"):
            extra += "\nRequired languages: " + "; ".join(shown_fields["languages"])
        if not (title and emp):
            return None
        if self.lead:
            dated = {"aggregator_listed_at": iso(x.get("datePosted"))}
        else:
            # the page's own visible "Posted <date>" wins over the board's datePosted; > 3 days apart = reposted
            shown = page_posted_date(_visible_text(page), datetime.now(timezone.utc)) if page else None
            posted, reposted = reconcile_page_date(x.get("datePosted"), shown)
            dated = {"field": ("page_posted_reposted" if reposted else "page_posted") if shown else "datePosted",
                     "posted": posted}
        make = self._job if self.lead else self._board_job
        return make(**dated, source_id=url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1], title=title,
                               employer=emp, location=", ".join(p for p in (city, str(cc)) if p) or
                               (self.default_country or ""), location_text=f"{city} {cc}".strip(),
                               country_hint=hint, source_url=url, apply_url=url,
                               jd_text=f"{title}\n{_text(x.get('description') or '')}{extra}"[:60000])


class MagnetMeFeed(SitemapJsonLdFeed):
    url_rx = re.compile(r"^https://magnet\.me/en/opportunity/\d+/")
    id_rx = re.compile(r"/opportunity/(\d+)/")
    board_label = "Magnet.me"
    default_country = "NL"


class JobThingFeed(SitemapJsonLdFeed):
    """JobThing aggregates many employers' postings: its rows are leads (date = listing date, lower bound only);
    one is selectable only after the employer's own posting is found and verified."""
    kind = "boardlead"
    lead = True
    max_details = 20
    url_rx = re.compile(r"^https://jobthing\.nl/jobs/\d+-")
    default_country = "NL"


class EuropeVisaJobsFeed(_FeedSource):
    """EuropeVisaJobs bulk feed (free, no key; robots.txt invites bulk use of feed.json, CC BY 4.0). Rows are
    leads to the employer's own posting; also the input for discovering new official employer boards."""
    kind = "evj"

    def __init__(self, source_id: str, url: str, http: HttpClient, **kw):
        super().__init__(source_id, "", http, **kw)
        self.url = url

    def _url(self) -> str:
        return self.url

    def _parse(self, data) -> list[JobInput]:
        out = []
        for r in (data or {}).get("items") or (data or {}).get("jobs") or []:
            title, emp = (r.get("title") or "").strip(), (r.get("company") or "").strip()
            apply = r.get("apply_url") or ""
            if not (title and emp and apply.startswith("https://")):
                continue
            cc = ISO2.get((r.get("country_code") or "").upper())
            if cc is None:
                continue
            note = ""
            if r.get("sponsorship_evidence_type"):
                # worded so no visa-support pattern can match it: register listing is about the employer only
                note = (f"\n[Aggregator note, not job-specific] Employer appears on a public work-visa register "
                        f"({r.get('sponsorship_evidence_type')}).")
            job = self._job(source_id=str(r.get("id")), title=title, employer=emp,
                            location=", ".join(p for p in (r.get("city"), r.get("country")) if p),
                            location_text=f"{r.get('city') or ''} {r.get('country') or ''}", country_hint=cc,
                            source_url=apply, apply_url=apply, jd_text=f"{title}{note}",
                            aggregator_listed_at=iso(r.get("posted_date")))
            if job:
                out.append(job)
        return out


REGIONAL_KINDS = {"arbeitnow_api": ArbeitnowFeed, "jobbank_atom": JobBankAtomFeed, "magnet_sitemap": MagnetMeFeed,
                  "jobthing_sitemap": JobThingFeed,
                  "europevisajobs_feed": EuropeVisaJobsFeed}

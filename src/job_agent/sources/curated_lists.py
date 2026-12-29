"""Curated, publicly published job lists that are meant to be read (checked 2026-12-08, see config/sources.yaml).

- SimplifyJobs/New-Grad-Positions (public GitHub repo): `.github/scripts/listings.json`, the structured file the
  repo's README is generated from. One GET per LA day from raw.githubusercontent.com. Each row links to the
  employer's own ATS posting, which is verified (and its official JD fetched) before a job can be selected.
  The list's own "sponsorship" column is aggregator data and is never used as visa evidence.
- TokyoDev jobs Atom feed (advertised in the page head of tokyodev.com/jobs; robots allows /). The feed holds
  only the newest ~20 postings and links to TokyoDev pages, not to an employer ATS, so these rows are *leads*:
  verification marks them UNVERIFIED (aggregator host) and they are never selected until an official URL exists.
"""
from __future__ import annotations

from job_agent.sources import memcache

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from job_agent.freshness import iso
from job_agent.geo import country_of
from job_agent.models import JobInput
from job_agent.replenish import SourceTransient, la_day
from job_agent.sources.ats_feeds import _FeedSource, _iso
from job_agent.sources.http import HttpClient

SKIP_CATEGORIES = {"hardware"}
ATOM = "{http://www.w3.org/2005/Atom}"


class SimplifyListingsFeed(_FeedSource):
    """Early-career list: drained before any lower-priority selection (PLAN §7.1 + junior-first policy)."""
    kind = "newgrad_list"
    early_career = True

    def __init__(self, list_id: str, url: str, http: HttpClient, **kw):
        super().__init__(list_id, "", http, **kw)
        self.url = url

    def _url(self) -> str:
        return self.url

    @staticmethod
    def _country(locations: list[str], countries: list[str] | None) -> tuple[str | None, str]:
        found = [(country_of(loc), loc) for loc in locations or []]
        found = [(c, loc) for c, loc in found if c and (not countries or c in countries)]
        for c, loc in found:
            if c == "US":                                 # a US option is preferred (the list is US-focused)
                return c, loc
        return (found[0] if found else (None, ", ".join(locations or [])[:200]))

    def _parse(self, data) -> list[JobInput]:
        out = []
        if not isinstance(data, list):
            raise SourceTransient("listings.json is not a list (format changed?)")
        for r in data:
            if not (r.get("active") and r.get("is_visible", True)):
                continue
            if (r.get("category") or "").strip().lower() in SKIP_CATEGORIES:
                continue
            url, title, emp = r.get("url") or "", (r.get("title") or "").strip(), (r.get("company_name") or "").strip()
            if not (url.startswith("https://") and title and emp):
                continue
            c, loc = self._country(r.get("locations") or [], self.countries)
            # the list's date_posted is when the row was added to the list, not the employer's publication
            job = self._job(source_id=str(r.get("id")), title=title, employer=emp, location=loc,
                            location_text=loc, country_hint=c, source_url=url, apply_url=url,
                            jd_text=title, aggregator_listed_at=iso(r.get("date_posted")),
                            source_updated_at=iso(r.get("date_updated")))
            if job:
                out.append(job)
        return out


class TokyoDevAtomFeed(_FeedSource):
    kind = "atom"

    def __init__(self, feed_id: str, url: str, http: HttpClient, **kw):
        super().__init__(feed_id, "", http, **kw)
        self.url = url

    def all_jobs(self, now: datetime) -> list[JobInput]:
        day = la_day(now, self.tz) + self.cache_slot
        hit = memcache.cached(self, day)
        if hit is not None:
            return hit
        text = self.http.get(self.url, day=day, accept="application/atom+xml").text()
        jobs = self.parse_atom(text)
        return memcache.remember(self, day, jobs)

    def parse_atom(self, text: str) -> list[JobInput]:
        if re.search(r"<!DOCTYPE|<!ENTITY", text[:2000], re.I):
            raise SourceTransient("feed contains a DTD; refused")
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise SourceTransient(f"feed is not valid XML ({exc})") from exc
        out = []
        for e in root.findall(f"{ATOM}entry"):
            full = (e.findtext(f"{ATOM}title") or "").strip()
            author = (e.findtext(f"{ATOM}author/{ATOM}name") or "").strip()
            title, _, emp = full.rpartition(" at ")
            title, emp = (title or full).strip(), (emp or author).strip()
            link = next((x.get("href") for x in e.findall(f"{ATOM}link") if x.get("rel", "alternate") == "alternate"),
                        None)
            if not (link and link.startswith("https://") and title and emp):
                continue
            summary = (e.findtext(f"{ATOM}summary") or "").strip()
            job = self._job(source_id=(e.findtext(f"{ATOM}id") or link).strip(), title=title, employer=emp,
                            location="Japan", location_text="Japan", country_hint="JP", source_url=link,
                            apply_url=link, jd_text=f"{title}\n{summary}"[:4000],
                            aggregator_listed_at=_iso(e.findtext(f"{ATOM}published")),
                            source_updated_at=_iso(e.findtext(f"{ATOM}updated")))
            if job:
                out.append(job)
        return out


SM = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
JP_PLACES = {"tokyo": "Tokyo", "osaka": "Osaka", "kyoto": "Kyoto", "fukuoka": "Fukuoka", "nagoya": "Nagoya",
             "yokohama": "Yokohama", "sapporo": "Sapporo", "aichi": "Aichi", "remote": "Remote, Japan"}


class SitemapJobLeads(_FeedSource):
    """Job URLs from a site's published sitemap (robots.txt allows crawling and names the sitemap). Only the
    sitemap XML is read, never the job pages: each row is a *lead* titled from its URL slug, with no JD and no
    date (a sitemap <lastmod> is a modification time, stored as source_updated_at, never as publication).
    Leads are never selected; they are matched to official postings or reviewed by hand."""
    kind = "sitemap"
    max_child_sitemaps = 5

    def __init__(self, feed_id: str, url: str, http: HttpClient, path_prefix: str = "/jobs/",
                 country: str = "JP", **kw):
        super().__init__(feed_id, "", http, **kw)
        self.url, self.path_prefix, self.country = url, path_prefix, country

    def _xml(self, url: str, day: str):
        text = self.http.get(url, day=day, accept="application/xml").text()
        if re.search(r"<!DOCTYPE|<!ENTITY", text[:2000], re.I):
            raise SourceTransient("sitemap contains a DTD; refused")
        try:
            return ET.fromstring(text)
        except ET.ParseError as exc:
            raise SourceTransient(f"sitemap is not valid XML ({exc})") from exc

    def all_jobs(self, now: datetime) -> list[JobInput]:
        day = la_day(now, self.tz) + self.cache_slot
        hit = memcache.cached(self, day)
        if hit is not None:
            return hit
        root = self._xml(self.url, day)
        host = re.sub(r"^https://([^/]+)/.*$", r"\1", self.url)
        entries = []
        if root.tag == f"{SM}sitemapindex":
            for loc in [e.findtext(f"{SM}loc") for e in root.findall(f"{SM}sitemap")][:self.max_child_sitemaps]:
                if loc and loc.startswith(f"https://{host}/"):        # same site only
                    entries += self._xml(loc.strip(), day).findall(f"{SM}url")
        else:
            entries = root.findall(f"{SM}url")
        jobs = [j for j in (self._lead(e) for e in entries) if j]
        return memcache.remember(self, day, jobs)

    def _lead(self, e) -> JobInput | None:
        loc = (e.findtext(f"{SM}loc") or "").strip()
        m = re.match(r"^https://[^/]+" + re.escape(self.path_prefix) + r"([a-z0-9-]+)/([a-z0-9-]+)$", loc)
        if not m:
            return None
        company, slug = m.group(1), m.group(2)
        slug = re.sub(r"-[a-z0-9]{5,7}$", "", slug)                    # trailing listing id
        if slug.startswith(company + "-"):
            slug = slug[len(company) + 1:]
        words = [w for w in slug.split("-") if w]
        place = next((JP_PLACES[w] for w in words if w in JP_PLACES), "Japan")
        title = " ".join(w if w.isupper() else w.capitalize() for w in words)[:160]
        employer = " ".join(w.capitalize() for w in company.split("-"))
        return self._job(source_id=loc, title=title, employer=employer, location=place, location_text=place,
                         country_hint=self.country, source_url=loc, apply_url=loc, jd_text=title,
                         source_updated_at=_iso(e.findtext(f"{SM}lastmod")))


LIST_KINDS = {"github_listings": SimplifyListingsFeed, "atom_feed": TokyoDevAtomFeed, "sitemap_leads": SitemapJobLeads}

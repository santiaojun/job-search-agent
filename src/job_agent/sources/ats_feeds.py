"""Official, documented public job-board APIs (read-only, no auth):

- Greenhouse Job Board API  GET https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true
- Lever Postings API        GET https://api.lever.co/v0/postings/{site}?mode=json   (EU: api.eu.lever.co)
- Ashby Posting API         GET https://api.ashbyhq.com/posting-api/job-board/{board}

These endpoints exist so job boards can list openings. Each board is fetched at most once per LA day (disk
cache), filtered by role family and freshness window, and paginated locally with a cursor.
"""
from __future__ import annotations

from job_agent.sources import memcache

import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from job_agent.classify import INTERN_RX, NEW_GRAD_RX, role_family
from job_agent.freshness import input_candidate
from job_agent.geo import country_of
from job_agent.models import JobInput
from job_agent.replenish import Page, SourceBlocked, la_day
from job_agent.sources.http import HttpClient, NotFound

OUT_OF_SCOPE_TITLE = re.compile(r"\b(staff|principal|director|head of|manager|vp|vice president|distinguished|"
                                r"fellow|chief)\b", re.I)
FEED_API_HOSTS = ["boards-api.greenhouse.io", "api.lever.co", "api.eu.lever.co", "api.ashbyhq.com",
                  "api.smartrecruiters.com", "*.recruitee.com"]


OVERSIZED_FILE = "oversized_boards.json"     # in the feed cache root (cleanup removes only dated folders)
OVERSIZED_RETRY_DAYS = 7                     # the full list is tried again after a week (boards shrink)


def _oversized_path(http):
    d = getattr(http, "cache_dir", None)
    return (d / OVERSIZED_FILE) if d else None


def _oversized(http, board: str, now: datetime) -> bool:
    import json
    p = _oversized_path(http)
    if p is None or not p.is_file():
        return False
    try:
        when = json.loads(p.read_text(encoding="utf-8")).get(board)
        return bool(when) and (now - datetime.fromisoformat(when)).days < OVERSIZED_RETRY_DAYS
    except (ValueError, TypeError, OSError):
        return False


def _mark_oversized(http, board: str, now: datetime) -> None:
    import json
    p = _oversized_path(http)
    if p is None:
        return
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except (ValueError, OSError):
        d = {}
    d[board] = now.astimezone(timezone.utc).isoformat()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, indent=1), encoding="utf-8")


def html_to_text(s: str | None) -> str:
    if not s:
        return ""
    s = html.unescape(s)                                      # Greenhouse double-escapes content
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s)
    s = re.sub(r"(?i)<\s*(br|/p|/li|/h\d|/div|li)\b[^>]*>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def _iso(v) -> str | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):                           # Lever: epoch milliseconds
        if v <= 0:
            return None
        return datetime.fromtimestamp(v / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


@dataclass
class FeedStats:
    fetched: int = 0
    kept: int = 0
    out_of_scope_title: int = 0
    unknown_country: int = 0
    internship: int = 0
    unknown_country_titles: list[str] = field(default_factory=list)
    list_mode: bool = False           # oversized Greenhouse board read as list + per-job JDs
    detail_capped: int = 0            # fresh in-scope rows left out by greenhouse_detail_max


class _FeedSource:
    kind = "feed"
    permitted = True
    early_career = False          # early-career sources are fully paged before any lower-priority selection

    def __init__(self, board: str, employer: str, http: HttpClient, page_size: int = 50, tz: str =
                 "America/Los_Angeles", countries: list[str] | None = None, internships: bool = False):
        self.board, self.employer, self.http, self.page_size, self.tz = board, employer, http, page_size, tz
        self.countries, self.internships = countries, internships
        self.id = f"{self.kind}:{board}"
        self.stats = FeedStats()
        self._cache: tuple[str, list[JobInput]] | None = None
        self.cache_slot = ""          # incremental scans set e.g. "-s0920" so each scan slot fetches afresh

    # subclasses implement
    def _url(self) -> str: ...
    def _parse(self, data) -> list[JobInput]: ...

    def _scope(self, title: str) -> bool:
        if OUT_OF_SCOPE_TITLE.search(title):
            self.stats.out_of_scope_title += 1
            return False
        if INTERN_RX.search(title) and not self.internships:
            self.stats.internship += 1
            return False
        if role_family(title)[0] is None and not NEW_GRAD_RX.search(title):
            # early-career titles without a family keyword go on to JD-based classification
            self.stats.out_of_scope_title += 1
            return False
        return True

    def all_jobs(self, now: datetime) -> list[JobInput]:
        day = la_day(now, self.tz) + self.cache_slot
        hit = memcache.cached(self, day)
        if hit is not None:
            return hit
        try:
            data = self.http.get_json(self._url(), day=day)
        except NotFound as exc:
            # a wrong/removed board token is not "end of results": stop the source and say why
            raise SourceBlocked(f"board not found ({exc}); check the board token in boards.yaml") from exc
        jobs = self._parse(data) if data is not None else []
        return memcache.remember(self, day, jobs)

    def fetch(self, window_hours: int, cursor: str | None, now: datetime) -> Page:
        # stated ATS dates by window; list/undated rows only as 24 h-window candidates. At the widest (7-day)
        # window, open graduate programmes are kept whatever their age: stored for the separate backlog only
        # (they never pass the freshness check for automatic selection).
        from job_agent.discovery_audit import is_grad_program
        items = [j for j in self.all_jobs(now) if input_candidate(j, window_hours, now)
                 or (window_hours >= 168 and is_grad_program(j.title))]
        start = int(cursor or 0)
        nxt = start + self.page_size
        return Page(items[start:nxt], str(nxt) if nxt < len(items) else None)

    def _job(self, **kw) -> JobInput | None:
        self.stats.fetched += 1
        if not self._scope(kw["title"]):
            return None
        c = country_of(kw.pop("location_text", "") or "", kw.pop("country_hint", None))
        if c is None:
            self.stats.unknown_country += 1
            self.stats.unknown_country_titles.append(kw["title"][:80])
            return None
        if self.countries and c not in self.countries:
            return None
        self.stats.kept += 1
        kw.setdefault("employer", self.employer)
        return JobInput(source=self.id, country=c, **kw)


class GreenhouseFeed(_FeedSource):
    kind = "greenhouse"
    detail_max = 60                   # oversized boards: per-job JD fetches per pass (discovery.greenhouse_detail_max)

    def _url(self) -> str:
        return f"https://boards-api.greenhouse.io/v1/boards/{self.board}/jobs?content=true"

    def all_jobs(self, now: datetime) -> list[JobInput]:
        day = la_day(now, self.tz) + self.cache_slot
        hit = memcache.cached(self, day)
        if hit is not None:
            return hit
        if not _oversized(self.http, self.board, now):
            try:
                return super().all_jobs(now)
            except SourceBlocked as exc:
                if "size cap" not in str(exc):
                    raise
                _mark_oversized(self.http, self.board, now)
        return self._list_mode(now)

    def _list_mode(self, now: datetime) -> list[JobInput]:
        """Oversized board (the full list with every JD exceeds the response cap, e.g. thousands of postings):
        read the documented list WITHOUT content (ids, titles, locations, first_published), keep only rows that
        pass the same title/country scope and were published within the strict 24 h limit, then fetch the JD of
        just those through the documented single-job endpoint (same host, same politeness delay and day
        cache). The size cap itself is never raised or bypassed."""
        from job_agent.freshness import MAX_POSTING_AGE_H, age_hours
        day = la_day(now, self.tz) + self.cache_slot
        self.stats.list_mode = True
        data = self.http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{self.board}/jobs", day=day) or {}
        picked = []
        for j in data.get("jobs", []):
            title = (j.get("title") or "").strip()
            a = age_hours(_iso(j.get("first_published")), now)
            if a is None or a > max(MAX_POSTING_AGE_H, getattr(self, "max_age_h", MAX_POSTING_AGE_H)):
                continue                                  # undated or older than the widest window: never a candidate
            if OUT_OF_SCOPE_TITLE.search(title) or (INTERN_RX.search(title) and not self.internships) or \
                    (role_family(title)[0] is None and not NEW_GRAD_RX.search(title)):
                continue
            c = country_of((j.get("location") or {}).get("name", "") or "")
            if c is not None and self.countries and c not in self.countries:
                continue
            picked.append(j)
        picked.sort(key=lambda j: j.get("first_published") or "", reverse=True)      # newest first
        if len(picked) > self.detail_max:
            self.stats.detail_capped = len(picked) - self.detail_max
            picked = picked[:self.detail_max]
        full = []
        for j in picked:
            try:
                d = self.http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{self.board}/jobs/{j.get('id')}",
                                       day=day)
            except NotFound:
                continue                                  # removed between the list and the detail request
            if d:
                full.append(d)
        return memcache.remember(self, day, self._parse({"jobs": full}))

    def _parse(self, data) -> list[JobInput]:
        out = []
        for j in (data or {}).get("jobs", []):
            loc = (j.get("location") or {}).get("name", "")
            hint = None
            if country_of(loc) is None:                 # e.g. "Hybrid": fall back to the job's offices
                cs = {country_of(o.get("location") or o.get("name") or "") for o in j.get("offices") or []}
                cs.discard(None)
                hint = cs.pop() if len(cs) == 1 else None
            job = self._job(source_id=str(j.get("id")), title=j.get("title", "").strip(), location=loc,
                            location_text=loc, country_hint=hint, requisition_id=(j.get("requisition_id") or f"gh-{j.get('id')}"),
                            source_url=j.get("absolute_url"),
                            apply_url=f"https://job-boards.greenhouse.io/{self.board}/jobs/{j.get('id')}",
                            jd_text=html_to_text(j.get("content"))[:60000] or j.get("title", ""),
                            posted_at=_iso(j.get("first_published")),      # updated_at is not a publish date
                            posted_confidence="high" if j.get("first_published") else None,
                            posted_source="greenhouse:first_published" if j.get("first_published") else None,
                            source_updated_at=_iso(j.get("updated_at")))
            if job:
                out.append(job)
        return out


class LeverFeed(_FeedSource):
    kind = "lever"

    def __init__(self, *a, eu: bool = False, **k):
        super().__init__(*a, **k)
        self.eu = eu

    def _url(self) -> str:
        host = "api.eu.lever.co" if self.eu else "api.lever.co"
        return f"https://{host}/v0/postings/{self.board}?mode=json"

    def _parse(self, data) -> list[JobInput]:
        out = []
        for p in data or []:
            cats = p.get("categories") or {}
            if (cats.get("commitment") or "").lower().startswith("intern"):
                self.stats.internship += 1
                continue
            lists = "\n".join(f"{x.get('text', '')}\n{html_to_text(x.get('content'))}" for x in p.get("lists") or [])
            jd = "\n".join(filter(None, [p.get("descriptionPlain"), lists, p.get("additionalPlain")]))
            loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
            job = self._job(source_id=p.get("id"), title=(p.get("text") or "").strip(), location=loc,
                            location_text=loc, country_hint=p.get("country"), requisition_id=p.get("id"),
                            source_url=p.get("hostedUrl"), apply_url=p.get("applyUrl") or p.get("hostedUrl"),
                            jd_text=jd[:60000] or p.get("text", ""), posted_at=_iso(p.get("createdAt")),
                            posted_confidence="medium" if p.get("createdAt") else None,
                            posted_source="lever:createdAt" if p.get("createdAt") else None,
                            source_updated_at=_iso(p.get("updatedAt")),
                            remote_type=(p.get("workplaceType") or None))
            if job:
                out.append(job)
        return out


class AshbyFeed(_FeedSource):
    kind = "ashby"

    def _url(self) -> str:
        return f"https://api.ashbyhq.com/posting-api/job-board/{self.board}?includeCompensation=false"

    def _parse(self, data) -> list[JobInput]:
        out = []
        for j in (data or {}).get("jobs", []):
            if j.get("isListed") is False:
                continue
            if (j.get("employmentType") or "").lower() == "intern":
                self.stats.internship += 1
                continue
            addr = ((j.get("address") or {}).get("postalAddress") or {})
            job = self._job(source_id=j.get("id"), title=(j.get("title") or "").strip(),
                            location=j.get("location") or "", location_text=j.get("location") or "",
                            country_hint=addr.get("addressCountry"), requisition_id=j.get("id"),
                            source_url=j.get("jobUrl"), apply_url=j.get("applyUrl") or j.get("jobUrl"),
                            jd_text=(j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")))[:60000]
                            or j.get("title", ""), posted_at=_iso(j.get("publishedAt")),
                            posted_confidence="high" if j.get("publishedAt") else None,
                            posted_source="ashby:publishedAt" if j.get("publishedAt") else None,
                            source_updated_at=_iso(j.get("updatedAt")),
                            remote_type=("remote" if j.get("isRemote") else (j.get("workplaceType") or None)))
            if job:
                out.append(job)
        return out


class SmartRecruitersFeed(_FeedSource):
    """SmartRecruiters public Posting API (api.smartrecruiters.com/v1/companies/{id}/postings; documented, no key).
    The list has no description: in-scope rows (title + country) get one detail GET each, at most `detail_max`
    per California day (cached for the day). releasedDate = publication time (high confidence)."""
    kind = "smartrecruiters"
    pages = 10
    detail_max = 40

    def _url(self) -> str:
        return f"https://api.smartrecruiters.com/v1/companies/{self.board}/postings?limit=100"

    def all_jobs(self, now: datetime) -> list[JobInput]:
        day = la_day(now, self.tz) + self.cache_slot
        hit = memcache.cached(self, day)
        if hit is not None:
            return hit
        rows, total = [], None
        for page in range(self.pages):
            try:
                d = self.http.get_json(f"{self._url()}&offset={page * 100}", day=day) or {}
            except NotFound as exc:
                raise SourceBlocked(f"board not found ({exc}); check the company id in boards.yaml") from exc
            rows += d.get("content") or []
            total = d.get("totalFound") or 0
            if (page + 1) * 100 >= total:
                break
        out, details = [], 0
        for r in rows:
            title = (r.get("name") or "").strip()
            loc = r.get("location") or {}
            if not title or not self._scope(title):
                continue
            from job_agent.geo import country_of as _c
            c = _c(loc.get("fullLocation") or "", (loc.get("country") or "").upper() or None)
            if c is None or (self.countries and c not in self.countries):
                continue
            jd, url = title, None
            if details < self.detail_max:
                details += 1
                try:
                    dd = self.http.get_json(f"https://api.smartrecruiters.com/v1/companies/{self.board}/postings/"
                                            f"{r.get('id')}", la_day(now, self.tz)) or {}
                    secs = (dd.get("jobAd") or {}).get("sections") or {}
                    jd = "\n".join(html_to_text((secs.get(k) or {}).get("text")) for k in
                                   ("jobDescription", "qualifications", "additionalInformation", "companyDescription"))
                    url = dd.get("postingUrl")
                except NotFound:
                    continue                                  # withdrawn between list and detail
            self.stats.fetched -= 1                           # _job counts it again
            job = self._job(source_id=str(r.get("id")), title=title, employer=(r.get("company") or {}).get("name")
                            or self.employer, location=loc.get("fullLocation") or "",
                            location_text=loc.get("fullLocation") or "", country_hint=c,
                            requisition_id=r.get("refNumber") or str(r.get("id")),
                            source_url=url or f"https://jobs.smartrecruiters.com/{self.board}/{r.get('id')}",
                            apply_url=url or f"https://jobs.smartrecruiters.com/{self.board}/{r.get('id')}",
                            jd_text=f"{title}\n{jd}"[:60000], posted_at=_iso(r.get("releasedDate")),
                            posted_confidence="high" if r.get("releasedDate") else None,
                            posted_source="smartrecruiters:releasedDate" if r.get("releasedDate") else None,
                            remote_type="remote" if loc.get("remote") else ("hybrid" if loc.get("hybrid") else None))
            if job:
                out.append(job)
        self.stats.fetched += len(rows)
        return memcache.remember(self, day, out)


class RecruiteeFeed(_FeedSource):
    """Recruitee public careers API ({company}.recruitee.com/api/offers/; no key). published_at = publication."""
    kind = "recruitee"

    def _url(self) -> str:
        return f"https://{self.board}.recruitee.com/api/offers/"

    def _parse(self, data) -> list[JobInput]:
        out = []
        for o in (data or {}).get("offers") or []:
            if o.get("status") not in (None, "published"):
                continue
            title = (o.get("title") or "").strip()
            url = o.get("careers_url") or f"https://{self.board}.recruitee.com/o/{o.get('slug')}"
            pub = _iso((o.get("published_at") or "").replace(" UTC", "Z").replace(" ", "T") or None)
            job = self._job(source_id=str(o.get("id")), title=title, employer=o.get("company_name") or self.employer,
                            location=o.get("location") or "", location_text=o.get("location") or "",
                            country_hint=o.get("country_code"), requisition_id=str(o.get("id")),
                            source_url=url, apply_url=o.get("careers_apply_url") or url,
                            jd_text=f"{title}\n{html_to_text(o.get('description'))}\n"
                                    f"{html_to_text(o.get('requirements'))}"[:60000],
                            posted_at=pub, posted_confidence="high" if pub else None,
                            posted_source="recruitee:published_at" if pub else None,
                            remote_type="remote" if o.get("remote") else ("hybrid" if o.get("hybrid") else None))
            if job:
                out.append(job)
        return out


FEEDS = {"greenhouse": GreenhouseFeed, "lever": LeverFeed, "ashby": AshbyFeed,
         "smartrecruiters": SmartRecruitersFeed, "recruitee": RecruiteeFeed}

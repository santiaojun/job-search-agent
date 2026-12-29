"""Official career-page verification (PLAN §6: official URL check before resume/application work).

OPEN        the posting is live on the employer's ATS (official API) or the employer's own careers domain
CLOSED      404/410 or the page says it is closed/filled
UNVERIFIED  aggregator link, unknown domain, or unclear page: kept for review, never applied to

Read-only GETs through the allowlisted HttpClient. A blocked/transient failure is UNVERIFIED (not CLOSED).
"""
from __future__ import annotations

import json
import re
import urllib.robotparser
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

from job_agent.ats.base import CLOSED_PAGE_RX
from job_agent.ats.engine import page_matches_job
from job_agent.normalize import employer_norm
from job_agent.replenish import SourceBlocked, SourceTransient
from job_agent.sources.ats_feeds import _iso, html_to_text
from job_agent.db import is_official_feed
from job_agent.freshness import REPOSTED_SUFFIX, page_posted_date, reconcile_page_date
from job_agent.sources.http import HttpClient, NotFound
from job_agent.util import utc_now

GH_RX = re.compile(r"^(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io$")
LEVER_RX = re.compile(r"^jobs(?:\.eu)?\.lever\.co$")
MIN_JD_CHARS = 600                     # shorter stored JDs (titles, feed summaries) need the official JD
WORKDAY_RX = re.compile(r"\.myworkday(jobs|site)\.com$")
RECRUITEE_RX = re.compile(r"^([a-z0-9-]+)\.recruitee\.com$")
# host labels that never identify an employer on their own
GENERIC_LABELS = {"www", "careers", "career", "jobs", "job", "apply", "join", "work", "boards", "hire", "recruiting",
                  "talent", "en", "jp", "de", "nl", "uk", "co", "com", "net", "org", "io", "ai", "inc", "corp"}


@dataclass
class Verification:
    status: str                         # OPEN | CLOSED | UNVERIFIED
    method: str
    reason: str = ""
    allowed_hosts: list[str] = field(default_factory=list)
    final_url: str | None = None
    checked_at: str = field(default_factory=utc_now)
    jd_text: str | None = None          # official JD text when the stored one was short (enrichment)
    published_at: str | None = None     # publication time stated by the official ATS API (never an update time)
    published_confidence: str | None = None
    published_source: str | None = None

    def as_dict(self) -> dict:
        d = asdict(self)
        d.pop("jd_text")
        return d


class OfficialVerifier:
    def __init__(self, http: HttpClient, aggregator_hosts: list[str], employer_domains: dict[str, list[str]],
                 feed_ttl_hours: int = 24, now: datetime | None = None):
        self.http, self.aggregators = http, [h.lower() for h in aggregator_hosts]
        self.domains = employer_domains
        self.ttl = timedelta(hours=feed_ttl_hours)
        self.now = now
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    def _now(self) -> datetime:
        return self.now or datetime.now(timezone.utc)

    def verify(self, row: dict) -> Verification:
        url = row.get("canonical_apply_url") or row.get("source_url") or ""
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        title, employer = row.get("title", ""), row.get("employer", "")
        if not host:
            return Verification("UNVERIFIED", "none", "no URL")
        if any(host == a or host.endswith("." + a) for a in self.aggregators):
            return Verification("UNVERIFIED", "aggregator", f"aggregator link ({host}); official URL needed")
        src = row.get("source") or ""
        src_host = (urlsplit(row.get("source_url") or "").hostname or "").lower()
        extra = [src_host] if src_host and src_host != host else []
        # Only an actual sighting in an official feed counts; a verification timestamp never renews itself.
        if is_official_feed(src) and row.get("last_seen_official_at"):
            seen = datetime.fromisoformat(row["last_seen_official_at"].replace("Z", "+00:00"))
            if self._now() - seen <= self.ttl:
                what = "the board's own feed" if src.startswith("board:") else "today's official ATS feed"
                return Verification("OPEN", "official_feed", f"listed in {what}",
                                    [host] + extra, url)
        try:
            if GH_RX.match(host):
                return self._greenhouse(p, title, employer, extra)
            if LEVER_RX.match(host):
                return self._lever(p, host, title, employer)
            if host == "jobs.ashbyhq.com":
                return self._ashby(p, title, employer)
            if host == "jobs.smartrecruiters.com":
                return self._smartrecruiters(p, title, employer)
            if RECRUITEE_RX.match(host):
                return self._recruitee(p, host, title, employer)
            if WORKDAY_RX.search(host):
                # identity evidence only: the listing itself is checked by the browser prefill (no public API)
                return Verification("OPEN", "official_ats_host_identity_only", "Workday tenant host (identity "
                                    "only; listing open/closed is checked by the browser prefill)", [host], url)
            if self._employer_domain(host, employer) or self._named_domain(host, employer):
                board = None if row.get("posted_at_is_first_seen") else row.get("posted_at")
                return self._page(url, host, title, employer, board)
        except NotFound:
            return Verification("CLOSED", "official_api", "posting not found (404/410)", final_url=url)
        except (SourceBlocked, SourceTransient) as exc:
            return Verification("UNVERIFIED", "error", f"could not verify: {exc}")
        return Verification("UNVERIFIED", "unknown_domain", f"{host} is not an ATS host or a configured "
                            "employer domain; add it to profile/boards.yaml domains if it is official")

    # ---- ATS APIs
    def _greenhouse(self, p, title, employer, extra) -> Verification:
        m = re.match(r"^/([^/]+)/jobs/(\d+)", p.path)
        if not m:
            return Verification("UNVERIFIED", "official_api", "unrecognized Greenhouse URL")
        d = self.http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}")
        return self._api_result(d.get("title", ""), html_to_text(d.get("content")), title, employer,
                                [p.hostname] + extra + [urlsplit(d.get("absolute_url") or "").hostname or ""],
                                d.get("absolute_url"),
                                published=(d.get("first_published"), "high", "greenhouse:first_published"))

    def _lever(self, p, host, title, employer) -> Verification:
        m = re.match(r"^/([^/]+)/([0-9a-f-]{20,})", p.path)
        if not m:
            return Verification("UNVERIFIED", "official_api", "unrecognized Lever URL")
        api = "api.eu.lever.co" if ".eu." in host else "api.lever.co"
        d = self.http.get_json(f"https://{api}/v0/postings/{m.group(1)}/{m.group(2)}")
        return self._api_result(d.get("text", ""), d.get("descriptionPlain") or "", title, employer, [host],
                                d.get("hostedUrl"), published=(d.get("createdAt"), "medium", "lever:createdAt"))

    def _ashby(self, p, title, employer) -> Verification:
        m = re.match(r"^/([^/]+)/([0-9a-f-]{20,})", p.path)
        if not m:
            return Verification("UNVERIFIED", "official_api", "unrecognized Ashby URL")
        d = self.http.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{m.group(1)}")
        j = next((x for x in d.get("jobs", []) if x.get("id") == m.group(2)), None)
        if j is None or j.get("isListed") is False:
            return Verification("CLOSED", "official_api", "no longer on the employer's Ashby board")
        return self._api_result(j.get("title", ""), j.get("descriptionPlain") or "", title, employer,
                                ["jobs.ashbyhq.com"], j.get("jobUrl"),
                                published=(j.get("publishedAt"), "high", "ashby:publishedAt"))

    def _api_result(self, api_title, api_text, title, employer, hosts, final, published=(None, None, None)
                    ) -> Verification:
        ok, why = page_matches_job(api_title + " " + api_text + " " + employer, title, employer)
        if not ok:
            return Verification("UNVERIFIED", "official_api", f"official posting does not match ({why})")
        pub = _iso(published[0])
        return Verification("OPEN", "official_api", "live on the employer's ATS",
                            sorted({h for h in hosts if h}), final, jd_text=api_text or None,
                            published_at=pub, published_confidence=published[1] if pub else None,
                            published_source=published[2] if pub else None)

    def _smartrecruiters(self, p, title, employer) -> Verification:
        m = re.match(r"^/([^/]+)/(\d+)", p.path)
        if not m:
            return Verification("UNVERIFIED", "official_api", "unrecognized SmartRecruiters URL")
        d = self.http.get_json(f"https://api.smartrecruiters.com/v1/companies/{m.group(1)}/postings/{m.group(2)}")
        if d.get("active") is False:
            return Verification("CLOSED", "official_api", "SmartRecruiters posting is no longer active")
        secs = (d.get("jobAd") or {}).get("sections") or {}
        text = "\n".join(html_to_text((v or {}).get("text")) for v in secs.values())
        return self._api_result(d.get("name", ""), text, title, employer, ["jobs.smartrecruiters.com"],
                                d.get("postingUrl"),
                                published=(d.get("releasedDate"), "high", "smartrecruiters:releasedDate"))

    def _recruitee(self, p, host, title, employer) -> Verification:
        m = re.match(r"^/o/([^/?#]+)", p.path)
        if not m:
            return Verification("UNVERIFIED", "official_api", "unrecognized Recruitee URL")
        d = self.http.get_json(f"https://{host}/api/offers/")
        o = next((x for x in d.get("offers") or [] if x.get("slug") == m.group(1)), None)
        if o is None:
            return Verification("CLOSED", "official_api", "no longer on the employer's Recruitee careers site")
        pub = (o.get("published_at") or "").replace(" UTC", "Z").replace(" ", "T") or None
        return self._api_result(o.get("title", ""), html_to_text(o.get("description")) + "\n" +
                                html_to_text(o.get("requirements")), title, employer, [host],
                                o.get("careers_url"), published=(pub, "high", "recruitee:published_at"))

    # ---- employer-hosted page
    def _named_domain(self, host: str, employer: str) -> bool:
        """A careers host that carries the employer's own name (careers.mercari.com for Mercari). The host is then
        allowed for this one read-only GET (robots.txt still decides)."""
        name = re.sub(r"[^a-z0-9]", "", employer_norm(employer))
        if len(name) < 4:
            return False
        labels = [x for x in host.split(".")[:-1] if x not in GENERIC_LABELS]
        ok = any(x.replace("-", "") == name or (x.startswith(name) and len(x) - len(name) <= 6) for x in labels)
        if ok and host not in self.http.allowed:
            self.http.allowed.append(host)
        return ok

    def _employer_domain(self, host: str, employer: str) -> bool:
        doms = self.domains.get(employer_norm(employer), [])
        return any(host == d or host.endswith("." + d) for d in doms)

    def _robots_ok(self, url: str) -> bool:
        p = urlsplit(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                rp.parse(self.http.get(base + "/robots.txt", accept="text/plain").text().splitlines())
            except NotFound:
                rp.parse([])
            except (SourceBlocked, SourceTransient):
                rp = None
            self._robots[base] = rp
        rp = self._robots[base]
        return bool(rp and rp.can_fetch("*", url))

    def _page(self, url, host, title, employer, board_posted: str | None = None) -> Verification:
        if not self._robots_ok(url):
            return Verification("UNVERIFIED", "employer_page", "robots.txt disallows or could not be read")
        r = self.http.get(url, accept="text/html")
        text = html_to_text(r.text())
        shown = page_posted_date(html_to_text(re.sub(r"<(script|style)\b.*?</\1>", " ", r.text() or "",
                                                      flags=re.S | re.I)), self._now())
        if CLOSED_PAGE_RX.search(text[:8000]):
            return Verification("CLOSED", "employer_page", "page says closed/filled", final_url=r.url)
        ld = _job_posting_ld(r.text())
        if ld:
            org = ld.get("hiringOrganization")
            org = (org.get("name") if isinstance(org, dict) else org) or ""
            if org and employer_norm(str(org)) and employer_norm(str(org)) != employer_norm(employer) and \
                    employer_norm(employer) not in employer_norm(str(org)):
                return Verification("UNVERIFIED", "employer_page", f"page names another employer ({str(org)[:60]})")
            valid = _iso(ld.get("validThrough"))
            if valid and valid < utc_now():
                return Verification("CLOSED", "employer_page", f"application deadline passed ({valid[:10]})",
                                    final_url=r.url)
            text = html_to_text(str(ld.get("description") or "")) or text
        ok, why = page_matches_job((ld.get("title", "") + " " if ld else "") + text, title, employer)
        if not ok:
            return Verification("UNVERIFIED", "employer_page", f"page does not match the job ({why})")
        if "gh_jid" in parse_qs(urlsplit(url).query):
            pass                                            # employer page embedding Greenhouse: fine
        pub = _iso(ld.get("datePosted")) if ld else None
        src = "employer_page:datePosted" if pub else None
        if shown:
            # user rule: the page's visible "Posted <date>" is the posted date; > 3 days from the board's
            # datePosted (the stored date, else the page's JSON-LD) flags a repost
            pub, reposted = reconcile_page_date(board_posted or pub, shown)
            src = "employer_page:posted_text" + (REPOSTED_SUFFIX if reposted else "")
        return Verification("OPEN", "employer_page", "live on the employer's careers site", [host], r.url,
                            jd_text=text[:60000], published_at=pub, published_confidence="medium" if pub else None,
                            published_source=src)


def _job_posting_ld(page: str) -> dict | None:
    """The schema.org JobPosting an employer page publishes (JSON-LD), if any."""
    for m in re.finditer(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", page or "", re.S | re.I):
        try:
            d = json.loads(m.group(1).strip())
        except ValueError:
            continue
        for x in (d if isinstance(d, list) else d.get("@graph", [d]) if isinstance(d, dict) else []):
            if isinstance(x, dict) and x.get("@type") in ("JobPosting", ["JobPosting"]):
                return x
    return None


def store_verification(repo, job_id: str, v: Verification) -> None:
    row = repo.conn.execute("SELECT evidence_json FROM jobs WHERE id=?", (job_id,)).fetchone()
    ev = json.loads(row["evidence_json"] or "{}") if row else {}
    ev["official_verification"] = v.as_dict()
    with repo.tx():
        repo.conn.execute("UPDATE jobs SET evidence_json=?, last_verified_at=? WHERE id=?",
                          (json.dumps(ev, ensure_ascii=False), v.checked_at, job_id))
        if v.status == "OPEN" and v.published_at:
            # the official API states the publication time: it replaces first-seen or a weaker publication
            # time (an aggregator listing date stays in aggregator_listed_at)
            rank = "CASE posted_confidence WHEN 'high' THEN 0 WHEN 'medium' THEN 1 WHEN 'low' THEN 2 ELSE 9 END"
            new = {"high": 0, "medium": 1, "low": 2}.get(v.published_confidence or "", 9)
            # the job page's own visible "Posted" date wins over a board date (user rule 2026-12-26)
            page_wins = 1 if (v.published_source or "").startswith("employer_page:posted_text") else 0
            repo.conn.execute(f"UPDATE jobs SET posted_at=?, posted_at_is_first_seen=0, posted_confidence=?, "
                              f"posted_source=? WHERE id=? AND (posted_at_is_first_seen=1 OR {rank} > ? OR ?)",
                              (v.published_at, v.published_confidence, "official_api:" + (v.published_source or ""),
                               job_id, new, page_wins))
        if v.status == "UNVERIFIED":
            repo.conn.execute("UPDATE jobs SET needs_review=1, status=CASE WHEN status='ELIGIBLE' THEN 'REVIEW' "
                              "ELSE status END WHERE id=?", (job_id,))


def make_is_open(verifier: OfficialVerifier, repo, enrich: callable | None = None):
    """Adapter for ReplenishmentController: returns 'OPEN' | 'CLOSED' | 'UNVERIFIED' and stores evidence."""
    memo: dict[str, str] = {}

    def is_open(row: dict) -> str:
        jid = row.get("job_id") or row.get("id")
        if jid in memo:
            return memo[jid]
        v = verifier.verify(row)
        if v.status == "OPEN" and not v.jd_text and not is_official_feed(row.get("source") or "") and \
                len(row.get("jd_text") or "") < MIN_JD_CHARS:
            # e.g. a title-only list row pointing at Workday: the listing may be live, but there is no official
            # JD to screen or tailor against, so it is never selected automatically
            v = Verification("UNVERIFIED", v.method, "official JD not retrievable automatically (" + v.reason +
                             "); paste it with `import-leads` (description column)", v.allowed_hosts, v.final_url)
        store_verification(repo, jid, v)
        if v.status == "OPEN" and v.jd_text and enrich and len(row.get("jd_text") or "") < MIN_JD_CHARS:
            enrich(jid, v.jd_text)
        memo[jid] = v.status
        return v.status
    return is_open

"""Deterministic normalization: employer/title/location/country, canonical URLs, stable job IDs."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from job_agent.util import sha256_text

# Only known tracking parameters are removed; job identifiers (gh_jid, jobId, id, req, ...) are kept.
TRACKING_PARAMS = {
    "gh_src", "ref", "referrer", "source", "src", "lever-source", "lever-origin", "trk", "trackingid",
    "tracking_id", "fbclid", "gclid", "mc_cid", "mc_eid", "_hsenc", "_hsmi", "sid", "ccuid", "campaign",
}
TRACKING_PREFIXES = ("utm_",)

_COMPANY_SUFFIX = re.compile(
    r"[,\s]+(inc|inc\.|llc|l\.l\.c\.|ltd|ltd\.|limited|corp|corp\.|corporation|co|co\.|gmbh|ag|bv|b\.v\.|nv|kk|k\.k\."
    r"|plc|s\.a\.|sa|pte|pty|srl|oy|ab|株式会社)$", re.I)

# Aggregator / job-board hosts: never an official application URL (mirrors config/sources.yaml aggregator_hosts).
AGGREGATOR_HOSTS = ("newgrad-jobs.com", "jobright.ai", "simplify.jobs", "linkedin.com", "indeed.com",
                    "joinhandshake.com", "glassdoor.com", "wellfound.com", "builtin.com", "levels.fyi",
                    "ziprecruiter.com", "intern-list.com", "airtable.com", "tokyodev.com", "japan-dev.com",
                    "go.vansh.nyc", "welcometothejungle.com")


def is_aggregator_url(url: str | None, extra: tuple[str, ...] | list[str] = ()) -> bool:
    if not url:
        return False
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == a or host.endswith("." + a) for a in tuple(AGGREGATOR_HOSTS) + tuple(extra))


COUNTRY_ALIASES = {
    "us": "US", "usa": "US", "united states": "US", "united states of america": "US", "u.s.": "US",
    "uk": "UK", "gb": "UK", "united kingdom": "UK", "england": "UK", "great britain": "UK",
    "de": "DE", "germany": "DE", "deutschland": "DE", "nl": "NL", "netherlands": "NL", "the netherlands": "NL",
    "holland": "NL", "jp": "JP", "japan": "JP", "cn": "CN", "china": "CN", "prc": "CN", "ie": "IE",
    "ireland": "IE", "ca": "CA", "canada": "CA", "sg": "SG", "singapore": "SG", "au": "AU", "australia": "AU",
    "nz": "NZ", "new zealand": "NZ",
}


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower().strip()
    return re.sub(r"\s+", " ", s)


def employer_norm(name: str) -> str:
    s = _fold(name)
    prev = None
    while prev != s:
        prev = s
        s = _COMPANY_SUFFIX.sub("", s).strip(" ,.")
    return re.sub(r"[^\w]+", " ", s).strip()


def title_norm(title: str) -> str:
    s = _fold(title)
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"\b(sr|snr)\b\.?", "senior", s)
    s = re.sub(r"\b(jr)\b\.?", "junior", s)
    s = re.sub(r"\bswe\b", "software engineer", s)
    return re.sub(r"[^\w]+", " ", s).strip()


def title_match_key(title: str) -> str:
    """Looser title identity for cross-source lead matching: keeps parenthesized words (title_norm drops them),
    so "SWE (New Grad 2027)" and "Software Engineer - New Grad 2027" compare equal."""
    s = _fold(title)
    s = re.sub(r"\b(sr|snr)\b\.?", "senior", s)
    s = re.sub(r"\b(jr)\b\.?", "junior", s)
    s = re.sub(r"\bswe\b", "software engineer", s)
    s = re.sub(r"\bnew[\s-]*grad(uate)?s?\b", "new grad", s)
    return " ".join(re.findall(r"\w+", s))


def location_norm(location: str) -> str:
    return re.sub(r"[^\w]+", " ", _fold(location)).strip()


def country_code(country: str) -> str:
    c = _fold(country)
    return COUNTRY_ALIASES.get(c, country.strip().upper())


def canonical_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname.lower()
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"
    keep = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False)
            if k.lower() not in TRACKING_PARAMS and not k.lower().startswith(TRACKING_PREFIXES)]
    path = re.sub(r"/+", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    scheme = "http" if parts.hostname in ("127.0.0.1", "localhost") else "https"   # local test servers only
    return urlunsplit((scheme, host, path, urlencode(sorted(keep)), ""))


_GH_HOST = re.compile(r"^(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io$")
_LEVER_HOST = re.compile(r"^jobs(?:\.eu)?\.lever\.co$")
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def ats_key(url: str | None) -> str | None:
    """Source-independent identity of an ATS posting, so the same job reached through an aggregator, an
    employer page embedding the ATS (gh_jid) and the official feed dedupes to one row.

    gh:<job id> | lever:<posting uuid> | ashby:<job uuid> | wd:<tenant>:<requisition> | sr:<id> | workable:<id>
    """
    if not url:
        return None
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    path = p.path or ""
    q = {k.lower(): v for k, v in parse_qsl(p.query)}
    if _GH_HOST.match(host):
        m = re.match(r"^/[^/]+/jobs/(\d+)", path)
        if m:
            return f"gh:{m.group(1)}"
    if q.get("gh_jid", "").isdigit():
        return f"gh:{q['gh_jid']}"
    if _LEVER_HOST.match(host):
        m = re.match(rf"^/[^/]+/({_UUID})", path, re.I)
        if m:
            return f"lever:{m.group(1).lower()}"
    if host == "jobs.ashbyhq.com":
        m = re.match(rf"^/[^/]+/({_UUID})", path, re.I)
        if m:
            return f"ashby:{m.group(1).lower()}"
    if host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")):
        m = re.search(r"_([A-Za-z]*-?\d[\w-]*?)(?:-\d+)?/?$", path)
        if m:
            return f"wd:{host.split('.')[0]}:{m.group(1).lower()}"
    if host == "jobs.smartrecruiters.com":
        m = re.match(r"^/[^/]+/(\d{6,})", path)
        if m:
            return f"sr:{m.group(1)}"
    if host == "apply.workable.com":
        m = re.match(r"^/[^/]+/j/([0-9A-Za-z]{6,})", path)
        if m:
            return f"workable:{m.group(1).upper()}"
    return None


def stable_job_id(employer: str, requisition_id: str | None, url: str | None, title: str = "",
                  location: str = "") -> str:
    """Same requisition at the same employer => same ID regardless of source or tracking params."""
    emp = employer_norm(employer)
    if requisition_id and requisition_id.strip():
        key = f"req|{emp}|{requisition_id.strip().lower()}"
    elif canonical_url(url):
        key = f"url|{canonical_url(url)}"
    else:
        key = f"txt|{emp}|{title_norm(title)}|{location_norm(location)}"
    return sha256_text(key)[:16]


def jd_hash(text: str) -> str:
    return sha256_text(re.sub(r"\s+", " ", _fold(text)))


def jd_similarity(a: str, b: str) -> float:
    """Jaccard similarity over word 3-shingles (deterministic, cheap)."""
    def shingles(t: str) -> set[tuple[str, ...]]:
        w = re.findall(r"\w+", _fold(t))
        return {tuple(w[i:i + 3]) for i in range(max(1, len(w) - 2))}
    sa, sb = shingles(a), shingles(b)
    return len(sa & sb) / len(sa | sb) if sa and sb else 0.0

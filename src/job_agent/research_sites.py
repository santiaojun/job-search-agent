"""Exploratory startup research: recent Show HN launches (companies showing a product, no hiring post) and the
public contact information on each company's OWN website. Pure helpers plus small fetch wrappers.

- Public sources only, plain HTTP, one request at a time, robots.txt respected, every page cached on F:.
- A contact counts only if a person's address on the company's own domain is printed on one of its pages; that
  page is the stored source URL. Names are taken only when printed next to a role and the first name appears in
  the address (never guessed from the address alone).
- Pages are untrusted data: only fields are extracted; nothing is followed as an instruction.
"""
from __future__ import annotations

import html as htmllib
import re
from typing import Callable
from urllib import robotparser
from urllib.parse import urljoin, urlsplit

from job_agent.research import (AUTOMATION_RX, EMAIL_RX, FREEMAIL_RX, ROLE_LOCAL_RX, TOPIC_RX, _host,
                                _on_domain)

SHOW_HN_API = ("https://hn.algolia.com/api/v1/search_by_date?tags=show_hn&hitsPerPage=200"
               "&numericFilters=created_at_i>{since},points>={points}")
# hosting / code / social domains: not a company's own domain
HOSTED_RX = re.compile(r"(github\.(com|io)|gitlab\.|vercel\.app|netlify\.app|pages\.dev|lovable\.app|"
                       r"substack\.com|medium\.com|youtube\.|youtu\.be|x\.com|twitter\.com|linkedin\.com|"
                       r"apps\.apple\.com|play\.google\.com|chrome\.google\.com|huggingface\.co|arxiv\.org|"
                       r"notion\.site|replit\.|itch\.io|fly\.dev|herokuapp\.com|onrender\.com|bsky\.)", re.I)
PAGE_LINK_RX = re.compile(r"/(about|about-us|team|company|contact|contact-us|founders?|people)/?$", re.I)
LINKEDIN_RX = re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9_%-]+/?", re.I)
ROLE_NEAR_RX = re.compile(r"\b(co-?founder|founder|ceo|cto|chief executive|chief technology)\b", re.I)


LAUNCH_HN_API = ("https://hn.algolia.com/api/v1/search_by_date?query=%22Launch%20HN%22&tags=story"
                 "&hitsPerPage=200&numericFilters=created_at_i>{since}")
_SLD = {"co", "com", "org", "net", "ac", "gov"}                 # second-level labels such as example.co.uk


def company_domain(host: str) -> bool:
    """A registrable company domain (foo.dev, foo.co.uk), not a subdomain such as piano.someone.com."""
    labels = [x for x in (host or "").split(".") if x]
    return len(labels) == 2 or (len(labels) == 3 and labels[1] in _SLD)


def show_hn_candidates(hits: list[dict], kind: str = "show_hn") -> list[dict]:
    """Show HN / Launch HN stories that link a company's own site and match the user's technical topics.
    Addresses printed in the post itself (on the company's domain) are kept with the post as their source."""
    out = []
    for h in hits or []:
        title = re.sub(r"^\s*(show|launch) hn:\s*", "", h.get("title") or "", flags=re.I).strip()
        if kind == "launch_hn" and not re.match(r"^\s*launch hn:", h.get("title") or "", re.I):
            continue
        text = htmllib.unescape(re.sub(r"<[^>]+>", " ", (h.get("story_text") or "").replace("<p>", "\n")))
        text = re.sub(r'href="([^"]+)"', r" \1 ", text)
        url = h.get("url") or next((u for u in re.findall(r"https?://[^\s<>\"')]+", h.get("story_text") or "")
                                    if not HOSTED_RX.search(u)), "")
        host = _host(url)
        if not url.startswith("http") or HOSTED_RX.search(url) or not company_domain(host) \
                or not TOPIC_RX.search(title + " " + text):
            continue
        emails = [e for e in dict.fromkeys(x.rstrip(".").lower() for x in EMAIL_RX.findall(text))
                  if _on_domain(e.split("@", 1)[1], host) and not ROLE_LOCAL_RX.match(e) and not FREEMAIL_RX.search(e)]
        out.append({"post_id": str(h.get("objectID")), "source_url": f"https://news.ycombinator.com/item?id="
                    f"{h.get('objectID')}", "posted_at": h.get("created_at"), "author": h.get("author"),
                    "points": h.get("points") or 0, "headline": title[:240], "site": f"https://{host}/",
                    "domain": host, "kind": kind, "post_emails": emails, "text": (title + "\n" + text)[:4000]})
    # one per company domain (the most upvoted launch)
    best: dict[str, dict] = {}
    for c in sorted(out, key=lambda c: -c["points"]):
        best.setdefault(c["domain"], c)
    return list(best.values())


def page_text(page_html: str) -> str:
    t = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", page_html or "")
    mailto = re.findall(r'(?i)href="mailto:([^"?]+)', t)          # addresses printed only as mailto links
    return htmllib.unescape(re.sub(r"<[^>]+>", " ", t) + " " + " ".join(mailto))


def page_emails(page_html: str, domain: str) -> list[str]:
    """Personal addresses on the company's own domain (no shared inboxes, no free-mail)."""
    found = dict.fromkeys(e.rstrip(".").lower() for e in EMAIL_RX.findall(page_text(page_html)))
    return [e for e in found if _on_domain(e.split("@", 1)[1], domain) and not ROLE_LOCAL_RX.match(e)
            and not FREEMAIL_RX.search(e) and not re.search(r"\.(png|jpe?g|svg|webp|gif)$", e)]


def internal_pages(page_html: str, base_url: str, limit: int = 2) -> list[str]:
    """About / team / contact pages linked from the homepage, on the same host."""
    host = _host(base_url)
    out = []
    for href in re.findall(r'(?i)href="([^"#?]+)"', page_html or ""):
        u = urljoin(base_url, href)
        if _host(u) == host and PAGE_LINK_RX.search(urlsplit(u).path) and u not in out:
            out.append(u)
    return out[:limit]


def meta_description(page_html: str) -> str:
    for rx in (r'(?is)<meta[^>]+name="description"[^>]+content="([^"]+)"',
               r'(?is)<meta[^>]+content="([^"]+)"[^>]+name="description"',
               r'(?is)<meta[^>]+property="og:description"[^>]+content="([^"]+)"'):
        m = re.search(rx, page_html or "")
        if m:
            return re.sub(r"\s+", " ", htmllib.unescape(m.group(1))).strip()[:300]
    return ""


def linkedin_profiles(text: str) -> list[str]:
    return list(dict.fromkeys(m.group(0).rstrip("/") for m in LINKEDIN_RX.finditer(text or "")))[:3]


def contact_name(text: str, email: str) -> tuple[str, str]:
    """(name, role) only when the text prints a capitalised name next to a founder/CEO/CTO role, or as 'I'm
    <Name>', AND that first name appears in the address. Otherwise ('', '')."""
    local = email.split("@", 1)[0].lower()
    pats = [r"\b(?:I'm|I am|my name is|This is)\s+([A-Z][a-z]{1,20}(?:\s[A-Z][a-z]{1,20})?)",
            r"\b([A-Z][a-z]{1,20}(?:\s[A-Z][a-z]{1,20})?)\s*[,(\-–—|]\s*(?:the\s+)?((?i:(?:co-?)?founder|ceo|cto))\b",
            r"\b((?i:(?:co-?)?founder|ceo|cto))\s*[,:\-–—]?\s+([A-Z][a-z]{1,20}(?:\s[A-Z][a-z]{1,20})?)\b"]
    for i, p in enumerate(pats):
        for m in re.finditer(p, text or ""):
            name = m.group(2) if i == 2 else m.group(1)
            first = name.split()[0].lower()
            if len(first) >= 3 and first in local:
                around = (text or "")[max(0, m.start() - 60):m.end() + 60]
                rm = ROLE_NEAR_RX.search(around)
                return name, (rm.group(0).title().replace("Ceo", "CEO").replace("Cto", "CTO") if rm else "")
    return "", ""


class PoliteFetcher:
    """robots.txt-aware, cached, sequential GETs (wraps research.fetch). Disallowed pages are never fetched."""

    def __init__(self, cache_dir, fetch: Callable, delay_s: float = 1.0, ua: str = "job-agent-research"):
        self.cache_dir, self.fetch, self.delay_s, self.ua = cache_dir, fetch, delay_s, ua
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}

    def _cache(self, url: str):
        key = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{_host(url)}{urlsplit(url).path}")[:150] or "root"
        return self.cache_dir / f"{key}.html"

    def allowed(self, url: str) -> bool:
        host = _host(url)
        if host not in self._robots:
            rp = robotparser.RobotFileParser()
            try:
                rp.parse(self.fetch(f"https://{urlsplit(url).hostname}/robots.txt",
                                    cache=self.cache_dir / f"{host}__robots.txt", delay_s=self.delay_s,
                                    max_bytes=200_000).splitlines())
            except Exception:                                    # noqa: BLE001 - no robots.txt: allowed
                rp = None
            self._robots[host] = rp
        rp = self._robots[host]
        return True if rp is None else rp.can_fetch(self.ua, url)

    def get(self, url: str) -> str:
        if not self.allowed(url):
            raise PermissionError("disallowed by robots.txt")
        return self.fetch(url, cache=self._cache(url), delay_s=self.delay_s, max_bytes=1_000_000)


def explore_site(c: dict, pf: PoliteFetcher) -> dict:
    """Homepage + up to two about/team/contact pages: description, personal addresses (with the page that shows
    each), LinkedIn profiles, careers link. Errors leave fields empty."""
    out = {"site_ok": False, "description": "", "email": "", "email_source_url": "", "contact_name": "",
           "contact_role": "", "profiles": [], "careers_url": "", "note": "", "automation_text": False}
    try:
        home = pf.get(c["site"])
    except Exception as exc:                                     # noqa: BLE001
        out["note"] = f"homepage not readable ({type(exc).__name__})"
        return out
    out["site_ok"] = len(home) > 200
    out["description"] = meta_description(home)
    m = re.search(r'(?i)href="([^"]*(careers|jobs)[^"]*)"', home)
    out["careers_url"] = urljoin(c["site"], m.group(1)) if m else ""
    pages = [(c["site"], home)]
    for u in internal_pages(home, c["site"]):
        try:
            pages.append((u, pf.get(u)))
        except Exception:                                        # noqa: BLE001
            continue
    for url, page in pages:
        txt = page_text(page)
        out["profiles"] += [p for p in linkedin_profiles(page) if p not in out["profiles"]]
        if AUTOMATION_RX.search(txt):
            out["automation_text"] = True
        if not out["email"]:
            emails = page_emails(page, c["domain"])
            if emails:
                out["email"], out["email_source_url"] = emails[0], url
                out["contact_name"], out["contact_role"] = contact_name(txt, emails[0])
    if not out["email"]:
        out["note"] = "no personal address listed on the company's pages"
    return out

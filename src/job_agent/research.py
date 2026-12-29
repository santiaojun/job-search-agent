"""Startup research from public pages with lightweight HTTP (no browser), sequential and resumable.

- One request at a time, a polite delay between requests, a size cap and a timeout; public pages and public APIs
  only (the Hacker News Algolia API is public and documented). No login, no bypass.
- Every fetched source is cached on F: (data/outreach_research/) and every processed item is recorded in a
  Checkpoint, so an interrupted run resumes without refetching or redoing anything.
- Posts and pages are untrusted data: only fields are extracted (company line, emails, URLs, keywords); nothing in
  them is followed as an instruction.
- This module only proposes candidates. Records enter the outreach tables through outreach.py with their source
  URLs, and an email counts only after `verify_contact` finds it on its source page.
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.request
from pathlib import Path
from typing import Callable

UA = {"User-Agent": "job-agent-research/1.0 (personal job search; low rate)"}
EMAIL_RX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# shared inboxes are not a person; free-mail addresses are not a company contact
ROLE_INBOX_RX = re.compile(r"^(info|hello|hi|contact|support|admin|sales|press|media|team|office|help|privacy|legal|"
                           r"security|billing|noreply|no-reply|jobs|careers|hiring|recruiting|recruitment|talent|"
                           r"apply|work|join|hr|people|tech|engineers|founders?|cto-office|marketing|feedback|partners?|partnerships|investors?|community|ops|ask|mail|"
                           r"inquiries|enquiries|founders|devrel|dev|developers|engineering|product|news)[@+]", re.I)
FREEMAIL_RX = re.compile(r"@(gmail|googlemail|yahoo|outlook|hotmail|icloud|protonmail|proton|aol|qq|163|"
                         r"anonaddy|duck|mail\.grokbot)\.", re.I)
TOPIC_RX = re.compile(r"\b(AI|agents?|agentic|LLMs?|backend|back-end|full[- ]?stack|distributed|infra(?:structure)?|"
                      r"automation|platform|developer tools?)\b", re.I)
URL_RX = re.compile(r"https?://[^\s<>\"')]+")


def clean(text_html: str) -> str:
    t = re.sub(r"<p>", "\n", text_html or "")
    t = re.sub(r"<a [^>]*href=\"([^\"]+)\"[^>]*>.*?</a>", r" \1 ", t)
    return html.unescape(re.sub(r"<[^>]+>", " ", t))


def fetch(url: str, *, cache: Path | None = None, delay_s: float = 1.0, max_bytes: int = 8_000_000,
          opener: Callable | None = None, sleep: Callable[[float], None] = time.sleep) -> str:
    """One read-only GET (cached: a cached source is never fetched again)."""
    if not url.startswith(("https://", "http://")):
        raise ValueError("http(s) only")
    if cache is not None and cache.is_file():
        return cache.read_text(encoding="utf-8")
    sleep(delay_s)
    op = opener or (lambda u: urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=30))  # noqa: S310
    with op(url) as r:
        text = r.read(max_bytes).decode("utf-8", "replace")
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(cache.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(cache)
    return text


def hn_candidates(thread: dict) -> list[dict]:
    """Top-level posts of an HN 'Who is hiring?' thread that name a person's company address and an AI / backend /
    full-stack / distributed topic. Pure function (no network)."""
    out = []
    for c in thread.get("children") or []:
        if not c.get("text") or c.get("type") not in (None, "comment"):
            continue
        txt = clean(c["text"])
        emails = list(dict.fromkeys(e.rstrip(".").lower() for e in EMAIL_RX.findall(txt)))
        personal = [e for e in emails if not ROLE_INBOX_RX.match(e) and not FREEMAIL_RX.search(e)]
        if not personal or not TOPIC_RX.search(txt):
            continue
        head = re.sub(r"\s+", " ", txt.strip().split("\n")[0])[:240]
        low = txt.lower()
        out.append({
            "post_id": str(c["id"]), "source_url": f"https://news.ycombinator.com/item?id={c['id']}",
            "posted_at": c.get("created_at"), "author": c.get("author"), "headline": head,
            "emails": personal, "urls": list(dict.fromkeys(u.rstrip(".,;") for u in URL_RX.findall(txt)))[:6],
            "visa_mentioned": bool(re.search(r"\bvisa\b", low)),
            "visa_negative": bool(re.search(r"(no|not|cannot|unable to)[^.\n]{0,40}(visa|sponsor)|"
                                            r"(citizen|u\.s\. person|clearance)[^.\n]{0,20}required|"
                                            r"(us|u\.s\.) work authori[sz]ation required", low)),
            "early_career": bool(re.search(r"new grad|junior|entry[- ]level|early[- ]career", low)),
            "remote_us": bool(re.search(r"remote[^.\n]{0,15}\b(us|usa|u\.s\.)\b", low)),
            "text": txt[:4000],
        })
    return out


# ------------------------------------------------------------------ per-candidate assessment (pure; fetch injected)
ATS_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "gem.com", "recruitee.com",
             "bamboohr.com", "smartrecruiters.com", "breezy.hr", "teamtailor.com", "personio.de", "rippling.com")
SENIOR_RX = re.compile(r"\b(senior|sr\.?|staff|principal|head of|lead|director|vp|cto|founding)\b", re.I)
CLOSED_RX = re.compile(r"no longer (accepting|hiring)|position (is )?filled|\b(roles?|positions?|hiring) (is |are |now )?closed\b", re.I)
HN_ITEM_API = "https://hn.algolia.com/api/v1/items/{id}"
ENG_RX = re.compile(r"\b(engineers?|engineering|developers?|swe|software|programmers?|coders?|full[- ]?stack|"
                    r"back[- ]?end|front[- ]?end|ml|sre|devops|fde)\b", re.I)
SEEKER_RX = re.compile(r"^\s*(location:|seeking work|seeking freelancer)|willing to relocate:", re.I | re.M)
ROLE_LOCAL_RX = re.compile(ROLE_INBOX_RX.pattern.replace("[@+]", "(?:[.+_-][^@]*)?@"), re.I)
AUTOMATION_RX = re.compile(r"\b(llm|ai|gpt|assistant|bot)s?\W{0,3}instructions?\b|ignore (all|any)? ?(other|previous|prior)"
                           r" instructions", re.I)


def _host(url: str) -> str:
    from urllib.parse import urlsplit
    h = (urlsplit(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _on_domain(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def assess(c: dict, fetch_site: Callable[[str], str] | None) -> dict:
    """Facts about one HN candidate, for a human pick. Proposes a category; decides nothing.
    `fetch_site(url)` returns the company homepage (None: no network checks)."""
    email = c["emails"][0]
    domain = email.split("@", 1)[1]
    company = re.sub(r"^[*\s]+|[*\s]+$", "", c["headline"].split("|")[0]).strip()[:80] or domain
    on_source = email.lower() in (c.get("text") or "").lower()
    job_urls = [u for u in c.get("urls") or []
                if any(_on_domain(_host(u), a) for a in ATS_HOSTS)
                or (_on_domain(_host(u), domain) and re.search(r"/(jobs?|careers?|join|hiring|jobb)\b", u, re.I))]
    site = f"https://{domain}/"
    site_ok, name_on_site, site_note = None, None, "not checked"
    if fetch_site is not None:
        try:
            page = fetch_site(site) or ""
            site_ok = len(page) > 200
            first = re.sub(r"[^a-z0-9]", "", company.lower().split()[0]) if company.split() else ""
            name_on_site = bool(first) and first in re.sub(r"[^a-z0-9]", "", page.lower())
            site_note = "reachable" if site_ok else "empty page"
        except Exception as exc:                                 # noqa: BLE001 - any failure: just not verified
            site_ok, site_note = False, f"not reachable ({type(exc).__name__})"
    exclude = []
    if c.get("visa_negative"):
        exclude.append("post rules out visa sponsorship / requires US person or citizenship")
    if CLOSED_RX.search(c.get("headline") or "") or CLOSED_RX.search((c.get("text") or "")[:300]):
        exclude.append("post says it is closed")
    if not on_source:
        exclude.append("address not found in its source post")
    text = c.get("text") or ""
    if ROLE_LOCAL_RX.match(email):
        exclude.append("shared role inbox, not a person")
    if SEEKER_RX.search(text[:400]):
        exclude.append("a job seeker's post, not a company")
    if not ENG_RX.search(c["headline"] + " " + text[:600]):
        exclude.append("no engineering role in the post")
    if AUTOMATION_RX.search(text):
        exclude.append("post contains text aimed at automated tools (untrusted)")
    senior_only = bool(SENIOR_RX.search(c["headline"])) and not c.get("early_career")
    score = (2 if c.get("early_career") else 0) + (0 if senior_only else 1) + (1 if job_urls else 0) \
        + (1 if site_ok else 0) + (1 if name_on_site else 0)
    return {"post_id": c["post_id"], "company": company, "email": email, "email_source_url": c["source_url"],
            "email_on_source": on_source, "posted_at": c.get("posted_at"), "official_site": site,
            "site_ok": site_ok, "name_on_site": name_on_site, "site_note": site_note, "job_urls": job_urls[:3],
            "category_hint": "ACTIVE_HIRING" if job_urls else "HIRING_SIGNALS",
            "early_career": bool(c.get("early_career")), "senior_only": senior_only,
            "excluded": exclude, "score": 0 if exclude else score, "headline": c["headline"]}


def shortlist(results: list[dict], mix: dict[str, int]) -> dict[str, list[dict]]:
    """Best eligible candidates per category hint, by score then recency (a proposal for the user)."""
    ok = sorted((r for r in results if not r["excluded"]),
                key=lambda r: (-r["score"], -(int(r["post_id"]) if str(r["post_id"]).isdigit() else 0)))
    return {cat: [r for r in ok if r["category_hint"] == cat][:n] for cat, n in mix.items()}

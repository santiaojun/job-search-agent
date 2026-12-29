"""Import a CSV the user downloaded from the newgrad-jobs.com listing view (Airtable "Download CSV").

The agent never scrapes the embedded view. Column names vary, so they are matched case-insensitively against
common header names. Aggregator columns such as "H1B sponsor" are kept only as an unverified hint in the
evidence count; they are never copied into the JD and never count as explicit sponsorship. Apply links are verified against the official page later.
"""
from __future__ import annotations

import csv
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from job_agent.geo import country_of
from job_agent.ingest import MAX_FILE_BYTES, IngestError
from job_agent.models import JobInput

COLS = {
    "title": ["position title", "job title", "title", "position", "role"],
    "employer": ["company", "company name", "employer"],
    "location": ["location", "locations", "city", "work location"],
    "url": ["apply", "apply link", "application link", "job link", "link", "url", "apply url"],
    "date": ["date", "date posted", "posted", "posted at", "posted date", "age", "created"],
    "jd": ["qualifications", "description", "job description", "requirements", "notes", "summary"],
    "hint": ["h1b", "h1b sponsor", "h1b sponsored", "sponsorship", "visa"],
}


def _pick(header: list[str], names: list[str]) -> str | None:
    low = {h.strip().lower(): h for h in header if h}
    for n in names:
        if n in low:
            return low[n]
    for n in names:
        for k, h in low.items():
            if n in k:
                return h
    return None


def parse_date(v: str, now: datetime) -> str | None:
    v = (v or "").strip()
    if not v:
        return None
    low = v.lower()
    if low in ("just now", "now", "today", "just posted"):
        return now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if low == "yesterday":
        return (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if "+" in low.split(" ")[0] and "day" in low:          # "30+ days ago": only a bound, not a date
        return None
    from job_agent.freshness import iso
    if re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", v):    # ISO with any offset -> UTC
        got = iso(v.replace(" ", "T", 1))
        if got:
            return got
    m = re.match(r"^(\d+)\s*(minute|min|hour|hr|h|day|d|week|w)s?\b", v.lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"minute": timedelta(minutes=n), "min": timedelta(minutes=n), "hour": timedelta(hours=n),
                 "hr": timedelta(hours=n), "h": timedelta(hours=n), "day": timedelta(days=n), "d": timedelta(days=n),
                 "week": timedelta(weeks=n), "w": timedelta(weeks=n)}[unit]
        return (now - delta).strftime("%Y-%m-%dT%H:%M:%SZ")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(v, fmt).replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    return None                                   # unparseable -> first_seen is used and flagged


def load_newgrad_csv(path: Path, now: datetime | None = None, source: str = "newgrad_jobs_export",
                     default_country: str = "US") -> tuple[list[JobInput], list[str]]:
    """Also the generic manual-lead import (Japan Dev, TokyoDev archive, LinkedIn copies...): `source` names the
    site and `default_country` applies when a row's location does not resolve."""
    if path.stat().st_size > MAX_FILE_BYTES:
        raise IngestError(f"{path} exceeds {MAX_FILE_BYTES} bytes")
    now = now or datetime.now(timezone.utc)
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rd = csv.DictReader(fh)
        header = rd.fieldnames or []
        col = {k: _pick(header, v) for k, v in COLS.items()}
        if not (col["title"] and col["employer"] and col["url"]):
            raise IngestError(f"CSV needs title, company and apply-link columns; got {header}")
        jobs, errors, hints = [], [], 0
        for i, r in enumerate(rd):
            title, emp, url = (r.get(col["title"]) or "").strip(), (r.get(col["employer"]) or "").strip(), \
                (r.get(col["url"]) or "").strip()
            if not (title and emp and url.startswith(("http://", "https://"))):
                errors.append(f"row {i + 2}: missing title/company/apply link")
                continue
            loc = (r.get(col["location"]) or "").strip() if col["location"] else ""
            jd = (r.get(col["jd"]) or "").strip() if col["jd"] else ""
            hint = (r.get(col["hint"]) or "").strip() if col["hint"] else ""
            c = country_of(loc) or default_country     # e.g. the newgrad-jobs listing is US-focused
            text = jd or title
            if hint:
                hints += 1        # aggregator visa claims are never put into the JD (never explicit support)
            jobs.append(JobInput(source=source, source_id=f"{'ng' if source == 'newgrad_jobs_export' else source}-{i + 2}", employer=emp, title=title,
                                 country=c, location=loc, source_url=url, apply_url=url, jd_text=text[:60000],
                                 # an aggregator's date is when it listed the row, not the publication time
                                 aggregator_listed_at=parse_date(r.get(col["date"]) or "", now) if col["date"]
                                 else None))
    if hints:
        errors.append(f"note: {hints} row(s) had an aggregator visa/sponsorship column; ignored (unverified)")
    return jobs, errors

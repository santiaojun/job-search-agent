"""Publication-time provenance and freshness buckets.

Every job keeps its timestamps apart, each with a confidence:

- ``posted_at``            original publication time, only when a source states it (``posted_at_is_first_seen=0``).
                           Greenhouse ``first_published`` and Ashby ``publishedAt`` are *high*; Lever ``createdAt`` and
                           user-supplied dates are *medium*.
- ``aggregator_listed_at`` when an aggregator (Simplify / New-Grad-2027 lists, newgrad-jobs.com, TokyoDev, a GitHub
                           commit) added the row. It is a **lower bound on the age**, never a publication time.
- ``source_updated_at``    a source's "updated" stamp. Never used for freshness (an edit or repost is not new).
- ``first_seen_at``        when this system first saw the job. Never a publication time.

Freshness rules (freshness never overrides eligibility tiers):

- Only a stated publication time can place a job in the <1 h, 1–6 h and 6–24 h priority windows.
- An aggregator-only date can place a job in a window of 72 h or wider, using the aggregator age (a lower bound,
  so a job listed 30 h ago is certainly older than 24 h).
- A repost inherits the age of the original posting it repeats.
- A job with no usable date is considered only in the final ``ANY_WINDOW`` pass, after every dated window.
"""
from __future__ import annotations

import json
import re

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

ANY_WINDOW = 876000                    # hours (~100 years): the final pass that also admits undated jobs
PRIORITY_WINDOW_MAX = 24               # windows up to 24 h need a stated publication time
AGGREGATOR_MIN_WINDOW = 72             # aggregator-only dates qualify from the 72 h window on

BUCKETS: tuple[tuple[float, str], ...] = ((1, "<1h"), (6, "1-6h"), (24, "6-24h"), (72, "1-3d"), (168, "3-7d"),
                                          (336, "7-14d"), (720, "14-30d"))
CONFIDENCE = ("high", "medium", "low", "none")

# source kind -> (field name, confidence) for stated publication times
PUBLISH_FIELDS = {
    "greenhouse": ("greenhouse:first_published", "high"),
    "ashby": ("ashby:publishedAt", "high"),
    "lever": ("lever:createdAt", "medium"),
}


@dataclass(frozen=True)
class Freshness:
    age_hours: float | None            # the age used for ordering (publication, repost original or aggregator)
    basis: str                         # published | repost | aggregator_listed | unknown
    confidence: str                    # high | medium | low | none
    bucket: str                        # <1h .. 14-30d, >30d, unknown (aggregator buckets are prefixed "listed ")

    def as_dict(self) -> dict:
        return {"age_hours": None if self.age_hours is None else round(self.age_hours, 2), "basis": self.basis,
                "confidence": self.confidence, "bucket": self.bucket}


def parse_ts(v) -> datetime | None:
    """ISO-8601 (any offset; naive means UTC) or epoch seconds/milliseconds -> aware UTC datetime."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        if v <= 0:
            return None
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=timezone.utc)
    s = str(v).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def iso(v) -> str | None:
    dt = parse_ts(v)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def age_hours(ts, now: datetime) -> float | None:
    dt = parse_ts(ts)
    if dt is None:
        return None
    return max(0.0, (now - dt).total_seconds() / 3600)


def bucket_of(age: float | None) -> str:
    if age is None:
        return "unknown"
    for limit, name in BUCKETS:
        if age <= limit:
            return name
    return ">30d"


def of_row(row, now: datetime) -> Freshness:
    """Freshness of a stored job row (sqlite Row or dict)."""
    r = dict(row)
    if r.get("repost_of") and r.get("repost_original_at"):
        a = age_hours(r["repost_original_at"], now)
        if not r.get("posted_at_is_first_seen") and r.get("posted_at"):
            p = age_hours(r["posted_at"], now)
            if p is not None and (a is None or p > a):
                a = p                              # a stated publication older than the inferred original wins
        return Freshness(a, "repost", "low", bucket_of(a))
    if not r.get("posted_at_is_first_seen") and r.get("posted_at"):
        a = age_hours(r["posted_at"], now)
        if a is not None:
            return Freshness(a, "published", r.get("posted_confidence") or "medium", bucket_of(a))
    if r.get("aggregator_listed_at"):
        a = age_hours(r["aggregator_listed_at"], now)
        if a is not None:
            return Freshness(a, "aggregator_listed", "low", "listed " + bucket_of(max(a, PRIORITY_WINDOW_MAX + 1e-9)))
    return Freshness(None, "unknown", "none", "unknown")


def of_input(job, now: datetime) -> Freshness:
    """Freshness of a not-yet-stored JobInput (used by sources to page by window)."""
    if job.posted_at:
        a = age_hours(job.posted_at, now)
        if a is not None:
            return Freshness(a, "published", job.posted_confidence or "medium", bucket_of(a))
    if job.aggregator_listed_at:
        a = age_hours(job.aggregator_listed_at, now)
        if a is not None:
            return Freshness(a, "aggregator_listed", "low", "listed " + bucket_of(max(a, PRIORITY_WINDOW_MAX + 1e-9)))
    return Freshness(None, "unknown", "none", "unknown")


def fits_window(f: Freshness, window: int) -> bool:
    if window >= ANY_WINDOW:
        return True
    if f.age_hours is None:
        return False
    if f.basis == "aggregator_listed":
        return window >= AGGREGATOR_MIN_WINDOW and f.age_hours <= window
    return f.age_hours <= window


def in_window(row, window: int, now: datetime) -> bool:
    return fits_window(of_row(row, now), window)


def input_in_window(job, window: int, now: datetime) -> bool:
    return fits_window(of_input(job, now), window)


def points(f: Freshness) -> float:
    """Within-tier freshness points (max 10). Aggregator-only dates never earn the <24 h points."""
    if f.age_hours is None:
        return 0.0
    a = f.age_hours
    if f.basis == "aggregator_listed":
        a = max(a, PRIORITY_WINDOW_MAX + 1e-9)
    for limit, pts in ((1, 10.0), (6, 9.5), (24, 9.0), (72, 8.0), (168, 6.0), (336, 4.0), (720, 2.0)):
        if a <= limit:
            return pts if f.basis != "repost" else min(pts, 4.0)
    return 0.0


def windows(freshness_hours: list[int], unknown_pass: bool = True) -> list[int]:
    ws = sorted({int(w) for w in freshness_hours if 0 < int(w) < ANY_WINDOW})
    return ws + ([ANY_WINDOW] if unknown_pass else [])


def window_label(w: int) -> str:
    if w >= ANY_WINDOW:
        return "any (incl. unknown dates)"
    return f"{w}h" if w < 48 else f"{w // 24}d"


# ---------------------------------------------------------------- strict application policy (user rule, 2026-12-15)
# A verified posting age of at most 24 h is an ELIGIBILITY requirement for the application queue, not a ranking
# preference. It is deliberately not configurable. Only a publication time stated by the employer's own ATS counts;
# discovery, scraping, DB insertion, aggregator listing and "updated" times never do. Unknown dates stay out until
# verified. A repost counts only with evidence of a genuinely new opening (see verdict()).
MAX_POSTING_AGE_H = 24.0
# Labelled fallback (user decision 2026-12-17): when fewer than the daily target of qualified jobs are fresh within
# 24 h, the selection may widen to 72 h, then 7 days (highly relevant jobs only). The SAME stated-ATS-date rule
# applies; a fallback job carries its window on its application (applications.fresh_window) and its label.
FALLBACK_WINDOWS = (72, 168)
FALLBACK_STATUS = {72: "FALLBACK_72H", 168: "FALLBACK_7D"}
# Lowest-priority stage (2026-12-17): publication time unknown (or, for an open graduate programme, older than
# 7 days) but the employer's own page/API confirmed the posting open within OPEN_CHECK_MAX_H. Stored as
# applications.fresh_window = OPEN_ANY_AGE and always labelled; discovery time is never shown as publication.
OPEN_ANY_AGE = 9999
OPEN_CHECK_MAX_H = 72.0
OFFICIAL_METHODS = ("official_api", "official_feed", "employer_page")
UNDATED_LABEL = "publication date unknown; the employer's own page confirmed it open"
GRAD_LABEL = "open graduate programme (any posting age); the employer's own page confirmed it open"
FALLBACK_LABEL = {72: "fallback: posted 24-72 h ago", 168: "fallback: posted 3-7 days ago"}
FUTURE_TOLERANCE_H = 0.25              # clock skew; a publication time further in the future is not trusted
STATED_SOURCES = ("greenhouse:first_published", "ashby:publishedAt", "lever:createdAt", "smartrecruiters:releasedDate",
                  "recruitee:published_at", "employer_page:datePosted", "employer_page:posted_text",
                  "employer_page:posted_text_reposted")
FRESH_BUCKETS = ((1.0, "<1h"), (6.0, "1-6h"), (24.0, "6-24h"))
FRESH_RANK = {"<1h": 0, "1-6h": 1, "6-24h": 2}


def stated_source(src: str | None) -> bool:
    """Is this the ATS's own publication field (directly, or re-read from the official API)?"""
    s = (src or "").strip()
    if s.startswith("official_api:"):
        s = s.split(":", 1)[1]
    # a board-native posting's stated date (medium confidence; labelled "board date", never an ATS date)
    return s in STATED_SOURCES or (s.startswith("board:") and s.count(":") == 2)


@dataclass(frozen=True)
class Verdict:
    eligible: bool
    status: str             # VERIFIED_FRESH | STALE | UNKNOWN_DATE | UNVERIFIED_SOURCE | FUTURE_DATE | REPOST_UNVERIFIED
    age_hours: float | None
    bucket: str             # <1h | 1-6h | 6-24h | >24h | unknown
    posted_at: str | None   # the publication time used (UTC ISO), never a discovery time
    source: str             # the field it came from, e.g. greenhouse:first_published; "none" when unknown
    reason: str

    @property
    def rank(self) -> int:
        return FRESH_RANK.get(self.bucket, 9)

    def as_dict(self) -> dict:
        return {"eligible": self.eligible, "status": self.status, "bucket": self.bucket, "posted_at": self.posted_at,
                "age_hours": None if self.age_hours is None else round(self.age_hours, 2), "source": self.source,
                "reason": self.reason}


def _bucket24(a: float) -> str:
    for limit, name in FRESH_BUCKETS:
        if a <= limit:
            return name
    return ">24h"


def fallback_window(age: float) -> int | None:
    return next((w for w in FALLBACK_WINDOWS if age <= w), None)


def verdict(row, now: datetime, original=None, max_age: float = MAX_POSTING_AGE_H) -> Verdict:
    """Strict queue eligibility of a stored job row. `original` is the row of the earlier posting a repost repeats
    (looked up by the caller from repost_of); a repost is a genuine new opening only when the employer's ATS states
    a fresh publication time AND the employer gave it a different requisition id than the original."""
    r = dict(row)
    src = r.get("posted_source") or "none"
    if r.get("posted_at_is_first_seen") or not r.get("posted_at") or src in ("first_seen", "none"):
        why = "only an aggregator listing date is known" if r.get("aggregator_listed_at") else \
              "no publication time stated by the employer's ATS"
        return Verdict(False, "UNKNOWN_DATE", None, "unknown", None, "none",
                       why + "; discovery/listing times never count")
    if not stated_source(src):
        return Verdict(False, "UNVERIFIED_SOURCE", None, "unknown", None, src,
                       f"'{src}' is not a stated ATS publication time")
    dt = parse_ts(r["posted_at"])
    if dt is None:
        return Verdict(False, "UNKNOWN_DATE", None, "unknown", None, src, "publication time unreadable")
    ts = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    raw = (now - dt).total_seconds() / 3600
    if raw < -FUTURE_TOLERANCE_H:
        return Verdict(False, "FUTURE_DATE", None, "unknown", ts, src, "publication time is in the future")
    a = max(0.0, raw)
    if r.get("repost_of"):
        o = dict(original) if original is not None else {}
        req, oreq = (r.get("requisition_id") or "").strip(), (o.get("requisition_id") or "").strip()
        if not (req and oreq and req != oreq):
            orig_age = age_hours(r.get("repost_original_at"), now)
            return Verdict(False, "REPOST_UNVERIFIED", orig_age, _bucket24(orig_age) if orig_age is not None
                           else "unknown", ts, src, "repost of an earlier posting without evidence of a new opening "
                           "(no new requisition id); it keeps the original's age")
    if a > MAX_POSTING_AGE_H:
        w = fallback_window(a)
        if w is not None and a <= max_age:
            return Verdict(True, FALLBACK_STATUS[w], a, "1-3d" if w == 72 else "3-7d", ts, src,
                           f"posted {a:.1f} h ago per {src}; {FALLBACK_LABEL[w]}")
        return Verdict(False, "STALE", a, ">24h", ts, src, f"posted {a:.1f} h ago (limit {max_age:g} h)")
    return Verdict(True, "VERIFIED_FRESH", a, _bucket24(a), ts, src, f"posted {a:.1f} h ago per {src}")


def verdict_for(repo, row, now: datetime, max_age: float | None = None) -> Verdict:
    """verdict() with the repost's original looked up in the DB. Without max_age, an application's own window
    (applications.fresh_window: 24, or 72 / 168 for a labelled fallback selection) is used."""
    r = dict(row)
    orig = None
    if r.get("repost_of"):
        orig = repo.conn.execute("SELECT requisition_id FROM jobs WHERE id=?", (r["repost_of"],)).fetchone()
    if max_age is None:
        max_age = app_window(repo, r.get("id"))
    if max_age >= OPEN_ANY_AGE:
        return open_any_age_verdict(r, now, orig)
    return verdict(r, now, orig, max_age)


def official_open_check(row, now: datetime | None = None) -> tuple[bool, str | None]:
    """(open per an official check within OPEN_CHECK_MAX_H, checked_at)."""
    try:
        ev = json.loads(dict(row).get("evidence_json") or "{}").get("official_verification") or {}
    except ValueError:
        return False, None
    ok = ev.get("status") == "OPEN" and ev.get("method") in OFFICIAL_METHODS
    at = ev.get("checked_at")
    a = age_hours(at, now or datetime.now(timezone.utc)) if at else None
    return bool(ok and a is not None and a <= OPEN_CHECK_MAX_H), at


def open_any_age_verdict(row, now: datetime, original=None) -> Verdict:
    """Undated-but-officially-open (or an open graduate programme of any age): eligible at the lowest priority,
    labelled. Anything the dated windows accept keeps its normal verdict."""
    from job_agent.discovery_audit import application_deadline, is_grad_program
    r = dict(row)
    base = verdict(r, now, original, max(FALLBACK_WINDOWS))
    if base.eligible:
        return base
    grad = is_grad_program(r.get("title"))
    if base.status not in ("UNKNOWN_DATE", "UNVERIFIED_SOURCE") and not (grad and base.status == "STALE"):
        return base
    dl = application_deadline(r.get("jd_text") or "")
    if dl and dl < now.strftime("%Y-%m-%d"):
        return Verdict(False, "DEADLINE_PASSED", base.age_hours, base.bucket, base.posted_at, base.source,
                       f"application deadline {dl} has passed")
    ok, at = official_open_check(r, now)
    if not ok:
        return Verdict(False, base.status, base.age_hours, base.bucket, base.posted_at, base.source,
                       base.reason + "; no recent official open check")
    status, label = ("GRAD_PROGRAM_OPEN", GRAD_LABEL) if grad and base.status == "STALE" else \
        ("UNDATED_OPEN", UNDATED_LABEL)
    return Verdict(True, status, base.age_hours, "unknown" if base.age_hours is None else ">7d", base.posted_at,
                   base.source, f"{label} (checked {str(at)[:16]} UTC)" + (f"; deadline {dl}" if dl else ""))


def app_window(repo, job_id: str | None) -> float:
    """The freshness window this job's application was selected under (24 h unless a labelled fallback)."""
    if not job_id:
        return MAX_POSTING_AGE_H
    try:
        row = repo.conn.execute("SELECT fresh_window FROM applications WHERE job_id=?", (job_id,)).fetchone()
    except Exception:                                   # noqa: BLE001 - before the migration
        return MAX_POSTING_AGE_H
    return float(row[0]) if row and row[0] else MAX_POSTING_AGE_H


def strict_windows(freshness_hours) -> list[int]:
    """Discovery windows for the application queue: never wider than 24 h, never an any-date pass."""
    ws = sorted({int(w) for w in freshness_hours if 0 < int(w) <= MAX_POSTING_AGE_H})
    return ws or [1, 6, 24]


def candidate_in_window(repo, row, window: int, now: datetime) -> bool:
    """Pre-verification filter for queue selection. A verified-fresh job enters its own window. A job whose
    publication time is not yet known (e.g. a new-grad list row) is only a candidate for the official check, in
    the widest (24 h) window, and only if its aggregator listing time does not already prove it older than 24 h
    (a listing time is a lower bound on the age). The strict verdict() decides after verification."""
    v = verdict_for(repo, row, now, max_age=max(float(window), MAX_POSTING_AGE_H))
    if window >= OPEN_ANY_AGE:
        # lowest stage: undated rows (and graduate programmes of any age) go to the official check; a listing
        # date older than 60 days is treated as a stale lead
        from job_agent.discovery_audit import is_grad_program
        r = dict(row)
        if v.eligible:
            return True
        listed = age_hours(r.get("aggregator_listed_at"), now)
        if v.status in ("UNKNOWN_DATE", "UNVERIFIED_SOURCE"):
            return listed is None or listed <= 60 * 24 or is_grad_program(r.get("title"))
        return v.status == "STALE" and is_grad_program(r.get("title"))
    if v.eligible:
        return v.age_hours is None or v.age_hours <= window
    if v.status not in ("UNKNOWN_DATE", "UNVERIFIED_SOURCE") or window < MAX_POSTING_AGE_H:
        return False
    listed = age_hours(dict(row).get("aggregator_listed_at"), now)
    if window == MAX_POSTING_AGE_H:
        return listed is None or listed <= MAX_POSTING_AGE_H
    # labelled fallback window: a lead listed inside it may still carry an official date inside it (checked by
    # the verifier); undated rows were already offered in the 24 h window
    return listed is not None and listed <= window


def input_candidate(job, window: int, now: datetime) -> bool:
    """Source-side counterpart of candidate_in_window() for a not-yet-stored JobInput: a stated ATS publication
    time enters its own window; anything else (aggregator/list dates, no date) only in the 24 h window, and only
    when no date it carries already proves the posting older than 24 h. Never a selection decision."""
    if job.posted_at and stated_source(job.posted_source):
        a = age_hours(job.posted_at, now)
        return a is not None and a <= window
    if window < MAX_POSTING_AGE_H:
        return False
    ages = [a for a in (age_hours(job.posted_at, now), age_hours(job.aggregator_listed_at, now)) if a is not None]
    return not ages or min(ages) <= max(window, MAX_POSTING_AGE_H)     # fallback windows keep 1-7 day leads


# ------------------------------------------------------------------ the visible "Posted <date>" on a job page
# User rule (2026-12-26): posted_date is the "Posted <date>" text on the job page itself. When a board's datePosted
# and that page date differ by more than REPOST_GAP_H, the page date is used and the job is flagged "reposted".
REPOST_GAP_H = 72.0
REPOSTED_SUFFIX = "_reposted"
_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                            "nov", "dec"))}
_MON = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
POSTED_TEXT_RX = re.compile(
    r"\b(?:date posted|posted(?: on)?|published(?: on)?)\s*:?\s*(?P<v>"
    r"just now|today|yesterday|an? (?:minute|hour|day|week|month) ago|"
    r"\d{1,3}\+?\s*(?:minutes?|mins?|hours?|hrs?|h|days?|d|weeks?|w|months?|mo)\s+ago|"
    r"\d{4}-\d{2}-\d{2}|" + _MON + r"\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}|\d{1,2}\s+" + _MON + r",?\s+\d{4}|"
    r"\d{1,2}[./]\d{1,2}[./]\d{4})", re.I)
_UNIT_H = {"min": 1 / 60, "h": 1, "hr": 1, "hour": 1, "d": 24, "day": 24, "w": 168, "week": 168, "mo": 720,
           "month": 720}


def _rel_hours(v: str) -> float | None:
    v = v.lower()
    if v in ("just now", "today"):
        return 0.0
    if v == "yesterday":
        return 24.0
    m = re.match(r"(an?|\d+)\+?\s*([a-z]+)", v)
    if not m:
        return None
    n = 1 if m.group(1) in ("a", "an") else int(m.group(1))
    unit = m.group(2).rstrip("s")
    unit = "min" if unit.startswith("min") else unit
    return n * _UNIT_H[unit] if unit in _UNIT_H else None


def _abs_date(v: str) -> datetime | None:
    v = v.strip().lower().replace(",", " ")
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            return datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if (m := re.fullmatch(r"(\d{1,2})([./])(\d{1,2})\2(\d{4})", v)):
            a, sep, b, y = int(m.group(1)), m.group(2), int(m.group(3)), int(m.group(4))
            if sep == ".":                                      # European dd.mm.yyyy
                d, mo = a, b
            elif a > 12:
                d, mo = a, b
            elif b > 12:
                d, mo = b, a
            else:
                return None                                     # 03/04/2026 is ambiguous: not a date
            return datetime(y, mo, d, tzinfo=timezone.utc)
        parts = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", v).replace(".", "").split()
        if len(parts) == 3:
            if parts[0][:3] in _MONTHS:
                mo, d, y = _MONTHS[parts[0][:3]], int(parts[1]), int(parts[2])
            else:
                d, mo, y = int(parts[0]), _MONTHS.get(parts[1][:3]), int(parts[2])
            return datetime(y, mo, d, tzinfo=timezone.utc) if mo else None
    except (ValueError, KeyError):
        return None
    return None


def page_posted_date(text: str | None, now: datetime) -> str | None:
    """The first visible "Posted <date>" on a job page (absolute or relative to `now`) as UTC ISO, else None."""
    for m in POSTED_TEXT_RX.finditer(text or ""):
        v = m.group("v")
        rel = _rel_hours(v)
        dt = now - timedelta(hours=rel) if rel is not None else _abs_date(v)
        if dt is not None and dt <= now + timedelta(hours=FUTURE_TOLERANCE_H):
            return iso(dt)
    return None


def reconcile_page_date(board: str | None, page: str | None) -> tuple[str | None, bool]:
    """(posted_at to use, reposted). The page's own "Posted" date wins; more than REPOST_GAP_H away from the
    board's datePosted flags a repost. When they agree and fall on the same day, the board's finer timestamp is
    kept (a page date is day-precision)."""
    b, p = parse_ts(board), parse_ts(page)
    if p is None:
        return iso(b) if b else None, False
    if b is None:
        return iso(p), False
    if abs((b - p).total_seconds()) / 3600 > REPOST_GAP_H:
        return iso(p), True
    return (iso(b) if b.date() == p.date() else iso(p)), False

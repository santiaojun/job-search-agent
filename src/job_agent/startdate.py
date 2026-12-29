"""Start-date compatibility (runs before any model call).

The candidate's availability is a confirmed month (``candidate.available_from``, e.g. ``2030-06``). This module
finds what a JD or a form question says about when the job starts and compares the two:

* ``incompatible``: the latest possible start is before the candidate is available (immediate starts,
  "within the next two months", "start date: January 2027"). Hard, unless the text says the date is flexible.
* ``compatible``: the stated start window opens at or after the availability month ("Summer 2027 start").
* ``review``: the window overlaps the availability month, the text is ambiguous or flexible, or availability is
  not confirmed. Retained, flagged for a human.
* ``unspecified``: nothing about the start date. Retained, flagged for a human.

Availability is never inferred (not from graduation dates or I-20 dates): without a confirmed month any
start-date requirement is only flagged.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

StartStatus = Literal["compatible", "incompatible", "review", "unspecified"]

MONTHS = {m: i for i, names in enumerate(
    (("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",), ("june", "jun"),
     ("july", "jul"), ("august", "aug"), ("september", "sep", "sept"), ("october", "oct"),
     ("november", "nov"), ("december", "dec")), start=1) for m in names}
# (first month, last month) of a season or part of a year; winter is ambiguous across years -> whole span
SEASONS = {"spring": (3, 5), "summer": (6, 8), "fall": (9, 11), "autumn": (9, 11), "winter": (12, 14),
           "early": (1, 4), "mid": (5, 8), "late": (9, 12), "q1": (1, 3), "q2": (4, 6), "q3": (7, 9),
           "q4": (10, 12), "h1": (1, 6), "h2": (7, 12)}
NUMBERS = {"one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "eight": 8,
           "a few": 3, "a couple of": 2, "few": 3, "couple of": 2}

_MON = "|".join(sorted(MONTHS, key=len, reverse=True))
_SEA = "|".join(SEASONS)
_N = r"(\d{1,2}|one|two|three|four|five|six|eight|a few|a couple of|an?)"
# a start of employment, not "start shipping code" / "begin to learn" (onboarding descriptions)
_START = r"(?:(?:start(?:ing|s)?|begin(?:ning|s)?|commenc\w*)(?!\s+\w+ing\b)(?!\s+to\s+(?!work\b|join\b)\w)|" \
         r"join(?:ing)? (?:us|the team|our team)|onboard(?:ing)? date|available to (?:start|work|join)|" \
         r"availability|report(?:ing)? to work|employment to begin)"

IMMEDIATE = re.compile(
    rf"\b{_START}\b[^.?!\n]{{0,40}}\b(immediately|asap|as soon as possible|right away)\b"
    r"|\bimmediate(?:ly)? (?:start|availability|joiners?)\b", re.I)
RELATIVE = re.compile(
    rf"\b{_START}\b[^.?!\n]{{0,80}}?\b(?:within (?:the )?(?:next )?|in the next ){_N}\s*(weeks?|months?)\b", re.I)
ABSOLUTE = re.compile(
    rf"\b(?:{_START}|start date|cohort|intake|program(?:me)? begins)\b[^.?!\n]{{0,40}}?"
    rf"\b(?:(?P<mon>{_MON})\.?|(?P<sea>{_SEA}))?(?:\s+\d{{1,2}}(?:st|nd|rd|th)?)?(?:\s+of)?[\s,]*(?P<yr>20\d\d)\b"
    rf"|\b(?:(?P<mon2>{_MON})\.?|(?P<sea2>{_SEA}))[\s,]*(?P<yr2>20\d\d)\s+(?:start|cohort|intake|begin)",
    re.I)
FLEXIBLE = re.compile(r"\b(flexible|negotiable|ideally|preferred|preferably|or later|can be deferred|"
                      r"deferr?ed start|if possible|open to discuss|discuss(ed)?)\b", re.I)
# sentences about the company's history, not the job
NOT_JOB = re.compile(r"\b(founded|since|established|launched|we (were )?started|company started)\b", re.I)


def parse_month(value) -> tuple[int, int] | None:
    """'2027-06', 'June 2027', 'Jun 2027' -> (2027, 6). Anything else -> None (never guessed)."""
    if value is None:
        return None
    s = str(value).strip().lower()
    m = re.fullmatch(r"(20\d\d)-(\d{1,2})(?:-\d{1,2})?", s)
    if m and 1 <= int(m.group(2)) <= 12:
        return int(m.group(1)), int(m.group(2))
    m = re.fullmatch(rf"({_MON})\.?,?\s+(20\d\d)", s)
    if m:
        return int(m.group(2)), MONTHS[m.group(1)]
    return None


def _idx(y: int, m: int) -> int:
    return y * 12 + (m - 1)


def _num(s: str) -> int:
    s = s.lower().strip()
    return int(s) if s.isdigit() else NUMBERS.get(s, 1)


@dataclass
class StartFinding:
    status: StartStatus
    evidence: list[str] = field(default_factory=list)
    reason: str = ""


def _ref_month(ref: date | datetime | None) -> int:
    ref = ref or date.today()
    return _idx(ref.year, ref.month)


def windows(text: str, ref: date | datetime | None = None) -> list[tuple[int, int, bool, str]]:
    """Every stated start window as (first month idx, last month idx, flexible, evidence)."""
    out: list[tuple[int, int, bool, str]] = []
    now = _ref_month(ref)
    for sent in re.split(r"(?<=[.!?;])\s+|\n+", text or ""):
        if not sent.strip() or NOT_JOB.search(sent):
            continue
        flex = bool(FLEXIBLE.search(sent))
        ev = sent.strip()[:240]
        if IMMEDIATE.search(sent):
            out.append((now, now + 1, flex, ev))
            continue
        if (m := RELATIVE.search(sent)):
            n, unit = _num(m.group(1)), m.group(2).lower()
            months = n if unit.startswith("month") else -(-n * 7 // 30)    # weeks rounded up to months
            out.append((now, now + max(months, 1), flex, ev))
            continue
        for m in ABSOLUTE.finditer(sent):
            yr = int(m.group("yr") or m.group("yr2"))
            mon, sea = (m.group("mon") or m.group("mon2")), (m.group("sea") or m.group("sea2"))
            if mon:
                lo = hi = MONTHS[mon.lower()]
            elif sea:
                lo, hi = SEASONS[sea.lower()]
            else:
                lo, hi = 1, 12
            a, b = _idx(yr, lo), _idx(yr, 1) + hi - 1
            if b < now:                     # a past date is history, not a start requirement
                continue
            out.append((a, b, flex, ev))
    return out


def assess(text: str, available_from: str | None, ref: date | datetime | None = None) -> StartFinding:
    wins = windows(text, ref)
    if not wins:
        return StartFinding("unspecified")
    evidence = list(dict.fromkeys(w[3] for w in wins))[:3]
    avail = parse_month(available_from)
    if avail is None:
        return StartFinding("review", evidence, "start date stated; candidate availability not confirmed")
    av = _idx(*avail)
    verdicts = set()
    for lo, hi, flex, _ in wins:
        if hi < av:
            verdicts.add("review" if flex else "incompatible")
        elif lo >= av:
            verdicts.add("compatible")
        else:
            verdicts.add("review")
    if verdicts == {"incompatible"}:
        return StartFinding("incompatible", evidence, "required start is before the candidate's availability")
    if verdicts == {"compatible"}:
        return StartFinding("compatible", evidence, "stated start is at or after the candidate's availability")
    return StartFinding("review", evidence, "start window overlaps, conflicts or is flexible")

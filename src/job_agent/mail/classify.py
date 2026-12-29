"""Deterministic mail classification: CONFIRMATION, OA, INTERVIEW, REJECTION, OTHER.

The body is untrusted data. Links are recorded (host + URL for the user's own notice) and never fetched; an
assessment is never opened, started or answered. Deadlines are parsed only when a date and a time zone are
explicit (or a relative "within N days" anchored on the received time); otherwise the raw text is kept and the
deadline is reported as unknown.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from job_agent.mail.message import MailMessage

ATS_MAIL_DOMAINS = ("greenhouse.io", "greenhouse-mail.io", "lever.co", "hire.lever.co", "ashbyhq.com",
                    "myworkday.com", "myworkdayjobs.com", "smartrecruiters.com", "icims.com", "workablemail.com",
                    "workable.com", "jobvite.com", "successfactors.com", "taleo.net", "gem.com", "rippling.com",
                    "bamboohr.com", "recruitee.com", "teamtailor.com", "personio.de", "join.com")
PLATFORMS = {"hackerrank": "HackerRank", "codesignal": "CodeSignal", "codility": "Codility", "hirevue": "HireVue",
             "karat": "Karat", "testgorilla": "TestGorilla", "coderpad": "CoderPad", "mettl": "Mercer Mettl",
             "imocha": "iMocha", "pymetrics": "pymetrics", "harver": "Harver", "qualified.io": "Qualified",
             "devskiller": "DevSkiller", "byteboard": "Byteboard", "codescreen": "CodeScreen",
             "glider": "Glider", "woven": "Woven", "leetcode": "LeetCode"}

REJECT_RX = re.compile(r"\b(unfortunately|regret to inform|not (be )?moving forward|decided (not )?to (move|pursue|proceed)"
                       r" (forward )?with other|will not be (moving|proceeding)|position has been filled|no longer "
                       r"(being )?consider|not selected)\b|很遗憾|未能通过", re.I)
OA_RX = re.compile(r"\b(online assessment|coding (assessment|challenge|test|exercise)|technical assessment|"
                   r"take[- ]home (assignment|challenge|exercise|test)?|assessment invitation|invited? you to "
                   r"(complete|take) (an?|the|our) (\w+ )?(assessment|challenge|test)|complete (the|this|your|an?) "
                   r"(\w+ )?assessment|video interview (assessment)?)\b|笔试|在线测评|测评邀请|オンラインテスト", re.I)
INTERVIEW_RX = re.compile(r"\b(schedule (an?|your|the) (\w+ )?(interview|call|chat|conversation)|interview "
                          r"(invitation|invite|availability|request)|invite you to (an? |the )?(\w+ )?interview|"
                          r"(phone|recruiter|technical|initial) (screen|interview)|share your availability|"
                          r"select a time|book a time|next round)\b|面试邀请|面试安排|面談", re.I)
CONFIRM_RX = re.compile(r"\b(thank(s| you) for (applying|your application|your interest)|we('ve| have)? received "
                        r"your application|application (has been |was )?(received|submitted)|your application (to|for)"
                        r" .{1,80} (has been|was) (received|submitted)|successfully (submitted|applied))\b|"
                        r"感谢您的申请|已收到您的申请|応募を受け付け", re.I)
REQ_RX = re.compile(r"\b(?:job|requisition|req|posting|position)\s*(?:id|#|no\.?|number)\s*[:#]?\s*([A-Z0-9][A-Z0-9_-]{2,24})"
                    r"|\b((?:R|JR|REQ)-?\d{4,9}(?:-\d+)?)\b", re.I)

TZ_ABBR = {"PST": "America/Los_Angeles", "PDT": "America/Los_Angeles", "PT": "America/Los_Angeles",
           "EST": "America/New_York", "EDT": "America/New_York", "ET": "America/New_York",
           "CST": "America/Chicago", "CDT": "America/Chicago", "MST": "America/Denver", "MDT": "America/Denver",
           "UTC": "UTC", "GMT": "UTC", "JST": "Asia/Tokyo", "CET": "Europe/Berlin", "CEST": "Europe/Berlin",
           "BST": "Europe/London", "AEST": "Australia/Sydney", "AEDT": "Australia/Sydney"}
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                      "dec"], start=1)}


@dataclass
class MailFacts:
    kind: str                                    # CONFIRMATION | OA | INTERVIEW | REJECTION | OTHER
    companies: list[str] = field(default_factory=list)
    role: str | None = None
    requisition_ids: list[str] = field(default_factory=list)
    platform: str | None = None
    deadline_raw: str | None = None
    deadline_utc: str | None = None
    deadline_tz: str | None = None
    deadline_note: str = ""
    assessment_links: list[str] = field(default_factory=list)


def _platform(msg: MailMessage) -> tuple[str | None, list[str]]:
    hay = " ".join([msg.from_domain, msg.subject, msg.body[:5000]]).lower()
    links = [u for u in msg.links if any(k in (urlsplit(u).hostname or "") for k in PLATFORMS)]
    for key, name in PLATFORMS.items():
        if key in hay or any(key in (urlsplit(u).hostname or "") for u in links):
            return name, links
    return None, links


def classify(msg: MailMessage) -> MailFacts:
    text = f"{msg.subject}\n{msg.body}"
    platform, links = _platform(msg)
    if REJECT_RX.search(text):
        kind = "REJECTION"
    elif OA_RX.search(text) or (platform and re.search(r"\b(assessment|challenge|test|invit)", text, re.I)
                                and platform != "LeetCode"):
        kind = "OA"
    elif INTERVIEW_RX.search(text):
        kind = "INTERVIEW"
    elif CONFIRM_RX.search(text):
        kind = "CONFIRMATION"
    else:
        kind = "OTHER"
    f = MailFacts(kind, companies=companies(msg), role=role(msg), requisition_ids=req_ids(text),
                  platform=platform if kind in ("OA", "INTERVIEW") else None,
                  assessment_links=links if kind == "OA" else [])
    if kind in ("OA", "INTERVIEW"):
        f.deadline_raw, f.deadline_utc, f.deadline_tz, f.deadline_note = deadline(text, msg.received_at)
    return f


def companies(msg: MailMessage) -> list[str]:
    out: list[str] = []
    subj = msg.subject
    for rx in (r"(?:applying|application|applied|interest) (?:to|at|with) ([A-Z][\w&.'\- ]{1,60}?)(?:[!.,:|\-–]|$| for | -)",
               r"^(?:re:\s*)?([A-Z][\w&.'\- ]{1,40}?)\s*(?:\||-|–|:)\s*(?:application|thank|your|next steps|interview|assessment)",
               r"welcome to ([A-Z][\w&.'\- ]{1,40}?)(?:[!.,]|$)", r"from the ([A-Z][\w&.'\- ]{1,40}?) (?:team|recruiting)"):
        for src in (subj, msg.body[:3000]):
            m = re.search(rx, src, re.I if rx.startswith("from") else 0)
            if m:
                out.append(m.group(1).strip(" .-"))
    if msg.from_name:
        n = re.sub(r"\b(careers?|recruiting|recruitment|talent( acquisition)?|hiring( team)?|jobs|hr|team|via "
                   r"\w+|no[- ]?reply|notifications?)\b", "", msg.from_name, flags=re.I).strip(" -|@,")
        if n:
            out.append(n)
    dom = msg.from_domain
    if dom and not any(dom == d or dom.endswith("." + d) for d in ATS_MAIL_DOMAINS) and \
            dom not in ("gmail.com", "outlook.com", "yahoo.com"):
        out.append(dom.split(".")[-2] if dom.count(".") >= 1 else dom)
    seen, res = set(), []
    for c in out:
        k = c.lower()
        if k and k not in seen:
            seen.add(k)
            res.append(c)
    return res


def role(msg: MailMessage) -> str | None:
    for rx in (r"(?:for|for the) (?:position of |role of )?[\"“]?([A-Z][\w,/&()+.\- ]{3,90}?)[\"”]? (?:position|role|opening|job)\b",
               r"application for (?:the )?[\"“]?([A-Z][\w,/&()+.\- ]{3,90}?)[\"”]?(?: at | with |[.!]|$)",
               r"(?:position|role|job title)\s*:\s*([^\n]{3,90})"):
        for src in (msg.subject, msg.body[:4000]):
            m = re.search(rx, src)
            if m:
                return m.group(1).strip(" .\"")
    return None


def req_ids(text: str) -> list[str]:
    out = []
    for m in REQ_RX.finditer(text[:20000]):
        v = (m.group(1) or m.group(2) or "").strip()
        if v and any(ch.isdigit() for ch in v) and v.upper() not in out:
            out.append(v.upper())
    return out[:5]


def _tzinfo(abbr: str | None):
    if not abbr:
        return None
    a = abbr.upper().strip()
    if a in TZ_ABBR:
        return ZoneInfo(TZ_ABBR[a])
    m = re.fullmatch(r"(?:UTC|GMT)([+-])(\d{1,2})(?::?(\d{2}))?", a)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        return timezone(sign * timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0)))
    return None


DATE_RX = re.compile(
    r"(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?"
    r"(?:\s+(?P<year>\d{4}))?(?:\s*(?:at|,)?\s*(?P<h>\d{1,2})(?::(?P<mi>\d{2}))?\s*(?P<ap>am|pm)?)?"
    r"(?:\s*\(?(?P<tz>[A-Z]{2,4}(?:[+-]\d{1,2}(?::?\d{2})?)?)\)?)?"
    r"|(?P<iy>\d{4})-(?P<im>\d{2})-(?P<id>\d{2})(?:[ T](?P<ih>\d{2}):(?P<imi>\d{2}))?\s*(?P<itz>[A-Z]{2,4}"
    r"(?:[+-]\d{1,2}(?::?\d{2})?)?|Z)?", re.I)
DEADLINE_CUE = re.compile(r"\b(by|before|deadline|due|no later than|expires?|within|until|complete .{0,40}? in)\b",
                          re.I)
REL_RX = re.compile(r"\bwithin (?:the next )?(\d{1,2}|one|two|three|five|seven) (day|business day|hour)s?\b", re.I)
WORDS = {"one": 1, "two": 2, "three": 3, "five": 5, "seven": 7}


def deadline(text: str, received_at: str | None) -> tuple[str | None, str | None, str | None, str]:
    """(raw, utc ISO, tz name, note). Ambiguous dates are never guessed."""
    for m in DEADLINE_CUE.finditer(text):
        window = text[m.start(): m.start() + 120]
        rel = REL_RX.search(window)
        if rel and rel.start() < 20:
            n = int(WORDS.get(rel.group(1).lower(), rel.group(1)) if not rel.group(1).isdigit() else rel.group(1))
            if received_at and rel.group(2).lower() in ("day", "hour"):
                base = datetime.fromisoformat(received_at.replace("Z", "+00:00"))
                dt = base + (timedelta(days=n) if rel.group(2).lower() == "day" else timedelta(hours=n))
                return (rel.group(0), dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "relative to the email's send time",
                        "relative deadline")
            return rel.group(0), None, None, "relative deadline (business days or no send time): not computed"
        d = DATE_RX.search(window)
        if not d or d.start() > 40:
            continue
        raw = d.group(0).strip()
        if d.group("iy"):
            y, mo, da = int(d.group("iy")), int(d.group("im")), int(d.group("id"))
            h, mi = int(d.group("ih") or 23), int(d.group("imi") or 59)
            tzs = d.group("itz")
            tzs = "UTC" if tzs and tzs.upper() == "Z" else tzs
            has_time = d.group("ih") is not None
        else:
            if not d.group("year"):
                return raw, None, None, "no year given: deadline not computed"
            y, mo, da = int(d.group("year")), MONTHS[d.group("mon").lower()[:3]], int(d.group("day"))
            h = int(d.group("h") or 23)
            mi = int(d.group("mi") or 59)
            if d.group("ap"):
                h = h % 12 + (12 if d.group("ap").lower() == "pm" else 0)
            tzs = d.group("tz")
            has_time = d.group("h") is not None
        tz = _tzinfo(tzs)
        if tz is None:
            return raw, None, None, "time zone not stated: deadline not converted (check the email)"
        try:
            dt = datetime(y, mo, da, h, mi, tzinfo=tz)
        except ValueError:
            return raw, None, None, "invalid date"
        note = "" if has_time else "no time given: end of day assumed in the stated zone"
        return raw, dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), str(tzs).upper(), note
    return None, None, None, "no deadline found"

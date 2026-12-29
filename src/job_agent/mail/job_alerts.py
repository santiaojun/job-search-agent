"""Job-alert emails the user already receives (LinkedIn, Indeed, SEEK, StepStone, IrishJobs, Glassdoor, ...) read
through the existing read-only Gmail authorization (gmail.readonly; no new scope, nothing sent or modified).

Each job link in an alert becomes a LEAD (source ``alert:<board>``): its title/company come from the email, its
only date is the email's receipt time (an aggregator listing time, a lower bound on age; never a publication time).
Leads go through the normal pipeline: deduplicated against stored jobs and past applications, classified with every
eligibility rule, and selected only after the employer's official posting is found and verified (a board's own job
page never counts as official). Aggregator pages are never fetched from here. Email content is untrusted data.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit, urlunsplit

from job_agent.mail.message import MailMessage
from job_agent.models import JobInput

ALERT_SENDERS = ("jobalerts-noreply@linkedin.com", "jobs-noreply@linkedin.com", "jobs-listings@linkedin.com",
                 "alert@indeed.com", "alerts@indeed.com", "noreply@indeed.com", "invitationtoapply@indeed.com",
                 "noreply@seek.co.nz", "noreply@seek.com.au", "jobmail@s.seek.co.nz", "noreply@glassdoor.com",
                 "alerts@irishjobs.ie", "noreply@irishjobs.ie", "jobagent@stepstone.de", "noreply@stepstone.de",
                 "alerts@gradireland.com", "noreply@prosple.com", "alerts@jobs.ie")
ALERT_QUERY = ("(from:(" + " OR ".join(ALERT_SENDERS) + ") OR subject:(\"job alert\" OR \"jobs for you\" OR "
               "\"new jobs\" OR \"jobs matching\" OR \"Jobalarm\" OR \"Stellenangebote\"))")

# (board id, URL pattern with a job-id group, country implied by the domain or None)
JOB_LINK_RX = [
    ("linkedin", re.compile(r"^https://(?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com/(?:comm/)?jobs/view/(\d+)", re.I), None),
    ("indeed", re.compile(r"^https://(?:([a-z]{2})\.)?(?:www\.)?indeed\.(?:com|co\.uk|de|nl|ie|ca|jp)/"
                          r"(?:rc/clk|viewjob|pagead/clk|m/viewjob)[^?]*\?(?:.*&)?jk=([0-9a-f]+)", re.I), None),
    ("seek", re.compile(r"^https://(?:www\.)?seek\.co\.nz/job/(\d+)", re.I), "NZ"),
    ("seek", re.compile(r"^https://(?:www\.)?seek\.com\.au/job/(\d+)", re.I), "AU"),
    ("glassdoor", re.compile(r"^https://(?:www\.)?glassdoor\.[a-z.]+/(?:partner/)?job-?listing[^?]*\?(?:.*&)?jl=(\d+)",
                             re.I), None),
    ("irishjobs", re.compile(r"^https://(?:www\.)?irishjobs\.ie/job/[^?#]*?(\d{5,})", re.I), "IE"),
    ("jobs_ie", re.compile(r"^https://(?:www\.)?jobs\.ie/[^?#]*?(\d{5,})", re.I), "IE"),
    ("stepstone", re.compile(r"^https://(?:www\.)?stepstone\.de/stellenangebote--[^?#]*?(\d{5,})", re.I), "DE"),
    ("gradireland", re.compile(r"^https://(?:www\.)?gradireland\.com/graduate-jobs/[^?#]*?(\d{4,})", re.I), "IE"),
    ("prosple", re.compile(r"^https://[a-z.]*prosple\.com/graduate-employers/[^?#]+/jobs-internships/([a-z0-9-]+)",
                           re.I), None),
]
# LinkedIn shows company names in the reader's interface language; map the common localized names back to the
# employer's own name so alert leads deduplicate against official boards (unknown names are kept as given)
EMPLOYER_ALIASES = {"英伟达": "NVIDIA", "沃尔玛": "Walmart", "惠普企业服务": "Hewlett Packard Enterprise",
                    "摩根士丹利": "Morgan Stanley", "摩根大通": "JPMorgan Chase", "泰瑞达": "Teradyne", "博通": "Broadcom",
                    "思科": "Cisco", "字节跳动": "ByteDance", "应用材料公司": "Applied Materials",
                    "塔塔咨询服务公司": "Tata Consultancy Services", "美国斯坦福大学": "Stanford University",
                    "软通动力": "iSoftStone", "微软": "Microsoft", "谷歌": "Google", "亚马逊": "Amazon", "苹果": "Apple",
                    "甲骨文": "Oracle", "英特尔": "Intel", "高通": "Qualcomm", "腾讯": "Tencent", "阿里巴巴": "Alibaba",
                    "华为": "Huawei", "百度": "Baidu", "IBM": "IBM", "德勤": "Deloitte", "埃森哲": "Accenture",
                    "高盛": "Goldman Sachs", "超威半导体": "AMD", "特斯拉": "Tesla", "领英": "LinkedIn", "奥多比": "Adobe",
                    "赛富时": "Salesforce", "思爱普": "SAP", "西门子": "Siemens", "博世": "Bosch", "索尼": "Sony"}
INDEED_CC = {"uk": "UK", "de": "DE", "nl": "NL", "ie": "IE", "ca": "CA", "jp": "JP", "au": "AU", "nz": "NZ"}
SKIP_TEXT = re.compile(r"^(view|see|apply|unsubscribe|manage|search|more|show|edit|settings|privacy|help)\b", re.I)


def _official(url: str) -> bool:
    from job_agent.board_discovery import board_of
    return board_of(url) is not None or bool(re.search(r"\.myworkday(jobs|site)\.com/", url))


def _strip_tracking(url: str) -> str:
    p = urlsplit(url)
    keep = {k: v for k, v in parse_qs(p.query).items() if k in ("jk", "jl", "gh_jid")}
    q = "&".join(f"{k}={v[0]}" for k, v in keep.items())
    return urlunsplit((p.scheme, p.netloc, p.path, q, ""))


def _company_location(after: str) -> tuple[str, str]:
    lines = [x.strip() for x in re.split(r"[\n\r]+", after or "") if x.strip()]
    if not lines:
        return "", ""
    first = lines[0]
    for sep in (" · ", " • ", " | ", " - ", " – "):
        if sep in first:
            a, b = first.split(sep, 1)
            return a.strip()[:120], b.strip()[:120]
    return first[:120], (lines[1][:120] if len(lines) > 1 else "")


def parse_alert(msg: MailMessage, countries: list[str] | None = None) -> list[JobInput]:
    from job_agent.classify import NEW_GRAD_RX, role_family
    from job_agent.geo import country_of
    out, seen = [], set()
    for url, text, after in msg.anchors:
        title = re.sub(r"\s+", " ", text or "").strip()
        if not title or len(title) < 4 or SKIP_TEXT.search(title):
            continue
        if role_family(title)[0] is None and not NEW_GRAD_RX.search(title):
            continue                                   # not a role this search targets
        board, jid, cc = None, None, None
        for b, rx, c in JOB_LINK_RX:
            m = rx.match(url)
            if m:
                board, cc = b, c
                jid = m.group(m.lastindex)
                if b == "indeed" and m.group(1):
                    cc = INDEED_CC.get(m.group(1).lower())
                break
        direct = board is None and _official(url)
        if board is None and not direct:
            continue
        company, location = _company_location(after)
        company = EMPLOYER_ALIASES.get(company, company)
        if not company:
            continue
        country = country_of(location, cc) or cc
        if country is None or (countries and country not in countries):
            continue
        clean = url if direct else _strip_tracking(url)
        key = (board or "direct", jid or clean)
        if key in seen:
            continue
        seen.add(key)
        out.append(JobInput(source=f"alert:{board or 'direct'}", source_id=f"{board or 'direct'}:{jid or clean}",
                            employer=company, title=title[:160], country=country, location=location or country,
                            source_url=clean, apply_url=clean,
                            jd_text=f"{title}\n{company} - {location}\n(job-alert email; full posting not read yet)",
                            aggregator_listed_at=msg.received_at))
    return out


def fetch_alert_mail(client, expected_account: str, lookback_days: int, max_results: int = 100) -> list[MailMessage]:
    from job_agent.mail.gmail import MailAuthError
    who = client.identity()
    if not expected_account or who != expected_account.lower():
        raise MailAuthError("authorized Gmail account does not match mail.account; stopped (no mail read)")
    ids = client.list_ids(f"newer_than:{lookback_days}d {ALERT_QUERY}", max_results)
    return [client.get(i) for i in ids]


def ingest_alerts(cfg, repo, reg=None, transport=None, lookback_days: int = 7, messages=None,
                  now: datetime | None = None) -> dict:
    """Read job-alert emails (or the given messages), turn job links into leads and run them through the normal
    pipeline (dedupe, already-applied check, classification). Returns counts; never raises for a mail error."""
    from job_agent.pipeline import process_batch
    now = now or datetime.now(timezone.utc)
    if messages is None:
        from job_agent.mail.gmail import GmailClient, MailAuthError
        if not cfg.mail.enabled:
            return {"status": "disabled (mail.enabled: false)"}
        try:
            client = GmailClient(cfg.path(cfg.mail.secrets_dir), "read", transport)
            messages = fetch_alert_mail(client, (cfg.mail.account or "").lower(), lookback_days)
        except (MailAuthError, OSError, ValueError) as exc:
            repo.event("job_alerts", "error", message=str(exc)[:300])
            return {"status": f"error: {str(exc)[:200]}"}
    leads = [j for m in messages for j in parse_alert(m, cfg.search.countries)]
    res = process_batch(leads, cfg, repo, reg, now=now)
    out = {"status": "ok", "emails": len(messages), "leads": len(leads), "new": len(res.new),
           "duplicates": len(res.duplicates), "already_applied": len(res.already_applied),
           "rejected": len(res.rejected)}
    repo.event("job_alerts", "ok", message=str(out))
    return out

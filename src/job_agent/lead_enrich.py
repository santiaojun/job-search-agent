"""Re-evaluate title-only leads from boards whose job pages publish schema.org JobPosting data (Japan Dev).

Japan Dev's sitemap gives only a URL slug. Its job pages (robots.txt allows them) carry a JobPosting with the
description, the board's listing date (an aggregator date: a lower bound on age, never a publication time), an
expiry date, the employer's website, and the stated Japanese / English level. This module reads at most
`max_pages` such pages per call (cached per California day), stores what the page states and re-classifies the
row. The language rule is unchanged: the stated level is compared with the Japanese level confirmed in
candidate.languages, exactly as for any other posting (see classify.py). A Japan Dev row
stays a LEAD: it is selected only after the employer's own posting is found and verified.
"""
from __future__ import annotations

import html as _html
import json
import re
import urllib.robotparser
from datetime import datetime, timezone
from urllib.parse import urlsplit

from job_agent.freshness import iso
from job_agent.normalize import jd_hash
from job_agent.replenish import SourceBlocked, SourceTransient, la_day
from job_agent.sources.http import HttpClient, NotFound
from job_agent.util import utc_now

JP_LEVEL_RX = re.compile(r"Japanese:\s*(?:<[^>]+>\s*)*([A-Za-z][A-Za-z \-]{1,30})<", re.I)
EN_LEVEL_RX = re.compile(r"English:\s*(?:<[^>]+>\s*)*([A-Za-z][A-Za-z \-]{1,30})<", re.I)


def language_sentence(level: str | None) -> str:
    """The stated Japanese level as a plain requirement sentence the classifier reads."""
    lv = (level or "").strip().lower()
    if not lv:
        return ""
    if lv in ("none", "not required", "no japanese", "not needed"):
        return "No Japanese required."
    if "conversational" in lv or "basic" in lv or "daily" in lv:
        return "Conversational Japanese required."
    if "business" in lv or "fluent" in lv or "native" in lv or "advanced" in lv:
        return "Business-level Japanese required (fluent)."
    return f"Japanese level stated by the board: {level.strip()}."


def parse_japan_dev(page: str) -> dict | None:
    ld = None
    for m in re.finditer(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", page, re.S | re.I):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("@type") == "JobPosting":
            ld = d
            break
    if ld is None:
        return None
    org = ld.get("hiringOrganization") or {}
    jp, en = JP_LEVEL_RX.search(page), EN_LEVEL_RX.search(page)
    desc = _html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", ld.get("description")
                                                          or "", flags=re.I)))
    return {"title": (ld.get("title") or "").strip(), "employer": (org.get("name") or "").strip(),
            "employer_site": org.get("sameAs"), "listed_at": iso(ld.get("datePosted")),
            "valid_through": iso(ld.get("validThrough")), "japanese": jp.group(1).strip() if jp else None,
            "english": en.group(1).strip() if en else None, "description": re.sub(r"[ \t]+", " ", desc).strip()}


def enrich_japan_dev(cfg, repo, http: HttpClient, max_pages: int = 40, now: datetime | None = None,
                     reg=None) -> dict:
    from job_agent.classify import classify
    from job_agent.freshness import of_row
    from job_agent.jobstore import JobStore
    from job_agent.pipeline import _grad_year
    from job_agent.rank import RULES_VERSION, fit_score
    now = now or datetime.now(timezone.utc)
    day = la_day(now, cfg.search.timezone)
    store = JobStore(repo)
    rows = repo.conn.execute(
        "SELECT id, source_url, aggregator_listed_at, evidence_json FROM jobs WHERE source LIKE 'sitemap:japan_dev%' "
        "AND status NOT IN ('CLOSED','DUPLICATE') AND COALESCE(evidence_json,'') NOT LIKE '%japan_dev_page%' "
        "ORDER BY COALESCE(source_updated_at, first_seen_at) DESC LIMIT ?", (max_pages,)).fetchall()
    out = {"checked": 0, "enriched": 0, "closed": 0, "no_data": 0, "stopped": None}
    if not rows:
        return out
    if "japan-dev.com" not in http.allowed:
        http.allowed.append("japan-dev.com")
    rp = urllib.robotparser.RobotFileParser()
    try:
        rp.parse(http.get("https://japan-dev.com/robots.txt", day=day, accept="text/plain").text().splitlines())
    except (SourceBlocked, SourceTransient, NotFound) as exc:
        out["stopped"] = f"robots.txt not readable ({exc})"
        return out
    for r in rows:
        url = r["source_url"] or ""
        if urlsplit(url).hostname != "japan-dev.com" or not rp.can_fetch("*", url):
            continue
        out["checked"] += 1
        try:
            page = http.get(url, day=day, accept="text/html").text()
        except NotFound:
            store.mark_closed(r["id"], "Japan Dev page removed (404/410)")
            out["closed"] += 1
            continue
        except (SourceBlocked, SourceTransient) as exc:
            out["stopped"] = str(exc)[:200]
            break
        d = parse_japan_dev(page)
        if not d or not d["description"]:
            out["no_data"] += 1
            continue
        ev = json.loads(r["evidence_json"] or "{}")
        ev["japan_dev_page"] = {k: d[k] for k in ("japanese", "english", "employer_site", "valid_through",
                                                  "listed_at")} | {"checked_at": utc_now()}
        if d["valid_through"] and d["valid_through"] < now.strftime("%Y-%m-%dT%H:%M:%SZ"):
            with repo.tx():
                repo.conn.execute("UPDATE jobs SET evidence_json=? WHERE id=?", (json.dumps(ev), r["id"]))
            store.mark_closed(r["id"], f"Japan Dev listing expired {d['valid_through'][:10]}")
            out["closed"] += 1
            continue
        lang = " ".join(x for x in (language_sentence(d["japanese"]),
                                    f"English level stated by the board: {d['english']}." if d["english"] else "") if x)
        jd = f"{d['title']}\n{d['description']}\n{lang}"[:60000]
        listed = min(filter(None, [r["aggregator_listed_at"], d["listed_at"]]), default=None)
        with repo.tx():
            repo.conn.execute(
                "UPDATE jobs SET jd_text=?, jd_hash=?, title=CASE WHEN ?<>'' THEN ? ELSE title END, "
                "employer=CASE WHEN ?<>'' THEN ? ELSE employer END, aggregator_listed_at=?, evidence_json=? "
                "WHERE id=?", (jd, jd_hash(jd), d["title"], d["title"], d["employer"], d["employer"], listed,
                               json.dumps(ev, ensure_ascii=False), r["id"]))
        row = store.get(r["id"])
        job = store.to_input(row)
        c = classify(job, cfg, cfg.candidate.work_authorized_countries, now=now)
        fit = fit_score(job, c, reg, now, grad_year=_grad_year(cfg), fresh=of_row(row, now))
        ev2 = json.loads(row["evidence_json"] or "{}")
        ev2.update({"classification": c.as_dict(), "fit": fit.components, "jd_source": "japan_dev page (lead)"})
        store.save_classification(r["id"], c, fit.score, ev2, RULES_VERSION)
        out["enriched"] += 1
        out.setdefault("status", {}).setdefault(c.status, 0)
        out["status"][c.status] += 1
    return out

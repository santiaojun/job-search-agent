"""Daily startup recommendation: rank every researched company, pick up to five (preferably 2 ACTIVE / 2 SIGNALS /
1 EXPLORATORY, flexible), and fill the real outreach records so the dashboard and the daily report show them.

Per pick: company (official website, careers / job link, product description, sponsorship, source), a dated
signal citing the company's own post, the contact (address verified on its exact source page, founder/CEO
profile link when public), match reasoning, and a LOCAL email preview with a validated resume. Never a Gmail draft,
never a send. Companies that already have an outreach record are never picked again.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from job_agent import outreach as O
from job_agent import outreach_rank as K
from job_agent import research as R
from job_agent import research_sites as S
from job_agent import startup_sources as SS

FAMILY_FOR_AREA = {"AI agents": "AI/Agent", "backend engineering": "Backend",
                   "distributed systems": "Backend", "full-stack development": "Full Stack",
                   "reliable automation": "General SWE"}
RESUME_FALLBACK = {"AI/Agent": ["AI/Agent", "ML", "Backend", "Full Stack", "General SWE"],
                   "Backend": ["Backend", "Cloud/Infra", "Full Stack", "General SWE"],
                   "Full Stack": ["Full Stack", "Backend", "General SWE"],
                   "General SWE": ["General SWE", "Backend", "Full Stack"],
                   # design-adjacent directions: only a resume of the same direction (never an SWE fallback)
                   "CAD/Spatial": ["CAD/Spatial"], "Creative Tech/3D": ["Creative Tech/3D"],
                   "Design Engineering": ["Design Engineering"]}
LOCATION_RX = re.compile(r"remote|onsite|on-site|hybrid|\b(NYC|SF|LA|US|UK|EU)\b|york|francisco|boston|seattle|"
                         r"london|berlin|angeles|vegas|armenia|sweden", re.I)
HN_CRAWL_DELAY_S = 30.0                                    # news.ycombinator.com robots.txt crawl-delay


# ------------------------------------------------------------------ text helpers (sourced, never invented)
def company_name(c: dict, source: str, domain: str) -> str:
    head = c.get("headline") or ""
    if source == "show_hn":
        name = re.split(r"\s+[–—-]\s+|:\s|,\s", head, maxsplit=1)[0]
    else:
        name = re.split(r"\s*\|\s*|\s+--\s+|\s+[–—]\s+", head)[0]
    name = re.sub(r"\(.*?\)|^[*\s]+|[*\s]+$|https?://\S+", "", name)
    name = re.sub(r"(?i)\s+(is hiring|are hiring|hiring)\b.*$", "", name).strip(" -–—:*")
    return name[:40] if 2 <= len(name) <= 40 else domain


def segments(head: str) -> list[str]:
    return [s.strip(" *") for s in head.split("|") if s.strip(" *")]


# the user's own order of interest (pitch): roles in a multi-role post are matched in this order
ROLE_PREF = [re.compile(r"full[- ]?stack", re.I), re.compile(r"back[- ]?end", re.I),
             re.compile(r"\b(ai|agents?|llm|applied ai)\b", re.I), re.compile(r"\b(ml|machine learning)\b", re.I),
             re.compile(r"platform|infra|distributed|sre", re.I)]


def _best_item(items: list[str]) -> str:
    for rx in ROLE_PREF:
        for it in items:
            if rx.search(it) and not re.search(r"research", it, re.I):
                return it.strip()
    return items[0].strip()


def job_title(head: str) -> str:
    """One role from the post, in its own words: 'Software Engineers (SRE, ML, backend, full-stack)' becomes
    'Software Engineer (full-stack)'; 'Full Stack, FDE, ML Eng' becomes 'Full Stack'."""
    for s in segments(head)[1:]:
        if not R.ENG_RX.search(s):
            continue
        m = re.match(r"^(.*?)\s*\((.+)\)\s*$", s)
        if m and "," in m.group(2):
            base = re.sub(r"(?i)\b(engineer|developer)s\b", r"\1", m.group(1)).strip()
            return f"{base} ({_best_item(m.group(2).split(','))})"[:120]
        parts = re.split(r"\s*(?:,|&|/| and )\s*", s)
        if len(parts) > 1:
            return _best_item(parts)[:120]
        return re.sub(r"(?i)\b(engineer|developer)s\b", r"\1", s)[:120]
    return "Software Engineer"


def location(head: str) -> str:
    return "; ".join(s for s in segments(head)[1:] if LOCATION_RX.search(s) and not R.ENG_RX.search(s))[:120]


def product_sentence(name: str, *texts: str) -> str:
    """A one-sentence description in the company's own words, starting with its name, or ''."""
    for t in texts:
        for sent in re.split(r"(?<=[.!?])\s+|\n", (t or "").replace("’", "'").strip()):
            s = re.sub(r"\s+", " ", sent).strip(" -*")
            s = re.split(r":\s|\s+[–—]\s+", s)[0] if re.match(r"(?i)^(i'm|i am|we're|we are) building", s) else s
            if not 20 <= len(s) <= 200 or "@" in s or "http" in s or not re.search(r"[a-z]", s):
                continue
            if s.lower().startswith(name.lower() + " "):
                return s.rstrip(".!")
            first = name.split()[0]
            if len(first) >= 4 and first != name and s.lower().startswith(first.lower() + " "):
                return (name + s[len(first):]).rstrip(".!")          # "Radar is ..." -> "Radar Labs is ..."
            m = re.match(r"(?i)^(?:i'm|i am|we're|we are|i've been|we've been) building (.+)", s)
            if m:
                return f"{name} is building {m.group(1)}".rstrip(".!")
            m = re.match(r"(?i)^we(?:'re| are) (.+)", s)
            if m:
                return f"{name} is {m.group(1)}".rstrip(".!")
            m = re.match(r"(?i)^we (make|build|help|develop|create|design|provide|give|turn|run|automate)s? (.+)", s)
            if m:
                return f"{name} {m.group(1).lower()}s {m.group(2)}".rstrip(".!")
    return ""


COMPANY_SIDE = {"AI agents": "AI", "backend engineering": "backend", "distributed systems": "infrastructure",
                "full-stack development": "full-stack", "reliable automation": "automation"}


def alignment_sentence(areas: list[str], words: list[str], source: str) -> str:
    if not areas:
        return ""
    where = ("you described in your launch post" if source == "show_hn" else "described in your post"
             if source == "hn" else "described in your job posting" if source == "job" else
             "described on your website")
    theirs = [COMPANY_SIDE.get(a, a) for a in areas[:2]]
    return f"My experience in {' and '.join(areas[:2])} lines up with the {' and '.join(theirs)} work {where}"


# ------------------------------------------------------------------ resume choice
def pick_resume(repo, family: str) -> dict | None:
    """The newest validated resume of the email's direction (SWE families fall back to related SWE families;
    design directions only to themselves). Resumes with an excluded project (ProjectX) are never attached."""
    from job_agent import resume_library as L
    from job_agent.resume_profiles import excluded_projects
    ex = set(excluded_projects())
    idx = L.build_index(repo)
    for fam in RESUME_FALLBACK.get(family, RESUME_FALLBACK["General SWE"]):
        for e in idx:                                           # newest first
            p = Path(e.pdf_path)
            if e.family == fam and not (e.projects & ex) and p.is_file() and \
                    not L._pdf_names_other_employer(p, e.employer):
                ver = next((x for x in reversed(p.parts) if re.fullmatch(r"v\d+", x)), "v?")
                return {"path": str(p), "sha256": e.pdf_hash, "version": ver, "family": fam, "job_id": e.job_id,
                        "projects": set(e.projects)}
    return None


# ------------------------------------------------------------------ research inputs
def hn_inputs(rdir: Path, ckpt_done: dict) -> list[tuple[dict, dict]]:
    """(candidate, assessment) for every checked HN hiring post, re-assessed from cached pages only."""
    known: dict[str, dict] = {}
    for f in sorted(rdir.glob("*_hn_candidates*.json")):
        for c in json.loads(f.read_text(encoding="utf-8")):
            known.setdefault(str(c["post_id"]), c)

    def cached(u: str) -> str:
        f = rdir / "sites" / f"{R._host(u)}.html"
        if not f.is_file():
            raise OSError("not cached")
        return f.read_text(encoding="utf-8")

    out = []
    for key in ckpt_done:
        if key.startswith("hn:") and key[3:] in known:
            c = dict(known[key[3:]])
            a = R.assess(c, cached)
            c["contact_name"], c["contact_role"] = S.contact_name(c.get("text") or "", a["email"])
            try:
                c["description"] = S.meta_description(cached(a["official_site"]))
            except OSError:
                c["description"] = ""
            c["profiles"] = S.linkedin_profiles(c.get("text") or "")
            out.append((c, a))
    return out


EXPLORE_SOURCES = (("show_hn", "shn", S.SHOW_HN_API, 45), ("launch_hn", "lhn", S.LAUNCH_HN_API, 120))


def _explore_known(rdir: Path) -> dict[str, dict]:
    known: dict[str, dict] = {}
    for kind, prefix, _, _ in EXPLORE_SOURCES:
        for f in sorted(rdir.glob(f"*_{kind}_candidates.json")):
            for c in json.loads(f.read_text(encoding="utf-8")):
                if S.company_domain(c.get("domain") or ""):          # older files: same filter as today
                    known.setdefault(f"{prefix}:{c['post_id']}", {"kind": kind, "post_emails": [], **c})
    return known


def show_hn_research(rm, ck, pf: S.PoliteFetcher, rdir: Path, *, now: datetime, limit: int, fetch: Callable,
                     log: Callable[[str], None], delay_s: float, hiring_domains: set[str]) -> None:
    """Resumable: each source search once a day, then one company per checkpoint item (never redone)."""
    seen = {c["domain"] for c in _explore_known(rdir).values()}
    for kind, prefix, api, days in EXPLORE_SOURCES:
        src = f"source:{kind}_{now.date().isoformat()}"
        if ck.is_done(src):
            continue
        url = api.format(since=int((now - timedelta(days=days)).timestamp()), points=15)
        raw = fetch(url, cache=rdir / f"{kind}_{now.date().isoformat()}.json", delay_s=delay_s)
        cands = [c for c in S.show_hn_candidates(json.loads(raw).get("hits") or [], kind)
                 if c["domain"] not in hiring_domains and c["domain"] not in seen]
        cands = sorted(cands, key=lambda c: (-len(c["post_emails"]), -c["points"]))[:40]
        seen |= {c["domain"] for c in cands}
        (rdir / f"{now.date().isoformat()}_{kind}_candidates.json").write_text(
            json.dumps(cands, indent=1, ensure_ascii=False), encoding="utf-8")
        ck.enqueue(f"{prefix}:{c['post_id']}" for c in cands)
        ck.mark(src, {"candidates": len(cands)})
        log(f"{kind}: {len(cands)} candidate companies")
    known = _explore_known(rdir)
    for key in ck.pending()[:limit]:
        rm.guard("startup_research", ck)                       # checkpoint + pause when memory is short
        c = known.get(key)
        if c is None:
            ck.mark(key, {"skipped": "not a company domain or candidate missing"})
            continue
        res = S.explore_site(c, pf)
        ck.mark(key, res)
        got = res["email"] or (c["post_emails"][0] + " (in the post)" if c["post_emails"] else "")
        log(f"{key:14} {c['domain'][:30]:30} {got or res['note'] or 'no email'}")


def show_hn_inputs(rdir: Path, ckpt_done: dict, hiring_domains: set[str]) -> list[tuple[dict, dict]]:
    known = _explore_known(rdir)
    out = []
    for key, v in ckpt_done.items():
        c, res = known.get(key), v.get("result") or {}
        if c is None or "email" not in res:
            continue
        email, src_url, cname, crole = res["email"], res["email_source_url"], res["contact_name"], res["contact_role"]
        if not email and c["post_emails"]:                     # printed in the launch post itself
            email, src_url = c["post_emails"][0], c["source_url"]
            cname, crole = S.contact_name(c.get("text") or "", email)
        c = {**c, "contact_name": cname, "contact_role": crole, "description": res["description"],
             "profiles": res["profiles"], "careers_url": res["careers_url"]}
        name = company_name(c, "show_hn", c["domain"])
        excluded = []
        if email and R.ROLE_LOCAL_RX.match(email):            # stored results predate newer inbox rules
            excluded.append("shared role inbox, not a person")
        if not email:
            excluded.append("no personal address on the company's own pages or post")
        if res["automation_text"] or R.AUTOMATION_RX.search(c.get("text") or ""):
            excluded.append("contains text aimed at automated tools (untrusted)")
        if c["domain"] in hiring_domains:
            excluded.append("has a hiring post (not exploratory)")
        a = {"post_id": c["post_id"], "company": name, "email": email, "email_source_url": src_url,
             "email_on_source": bool(email), "official_site": f"https://{c['domain']}/", "site_ok": res["site_ok"],
             "name_on_site": bool(res["description"]), "job_urls": [], "excluded": excluded,
             "headline": c["headline"]}
        out.append((c, a))
    return out


# ------------------------------------------------------------------ the batch
def build_batch(cfg, repo, *, day: str, rm, fetch: Callable = R.fetch, explore_limit: int = 40,
                max_n: int = 5, min_score: int = 60, dry_run: bool = False, now: datetime | None = None,
                log: Callable[[str], None] = print) -> dict:
    now = now or datetime.now(timezone.utc)
    rdir = cfg.path("data/outreach_research")
    delay = cfg.resources.research_delay_s
    av = O.availability_text(cfg.candidate.available_from) or "the confirmed month"

    # every HN research checkpoint (one per thread / day): a day without a new thread starts an empty one, and
    # reading only the newest dropped all companies researched earlier
    hn_done: dict = {}
    for name in _hn_checkpoints(rm):
        hn_done.update(rm.checkpoint(name).data["done"])
    hn = hn_inputs(rdir, hn_done)
    hiring_domains = {a["email"].split("@", 1)[1] for _, a in hn}

    ex_ck = rm.checkpoint(f"exploratory_research_{day}").start()
    pf = S.PoliteFetcher(rdir / "pages", fetch, delay_s=delay)
    show_hn_research(rm, ex_ck, pf, rdir, now=now, limit=explore_limit, fetch=fetch, log=log, delay_s=delay,
                     hiring_domains=hiring_domains)
    (ex_ck.pause(f"{len(ex_ck.pending())} left; the next run continues") if ex_ck.pending() else ex_ck.finish())
    shn = show_hn_inputs(rdir, ex_ck.data["done"], hiring_domains)

    taken = {r["domain"] for r in repo.conn.execute(
        "SELECT c.domain FROM outreach o JOIN companies c ON c.id=o.company_id")}
    ranked, by_key = [], {}
    for source, rows in (("hn", hn), ("show_hn", shn)):
        for c, a in rows:
            r = K.rank(c, a, source=source, now=now, availability=av)
            r["company_key"] = a["email"].split("@", 1)[1] if a.get("email") else c.get("domain", "")
            ranked.append(r)
            by_key[r["key"]] = (c, a, r)
    leads = {}
    for c, a, ld in SS.lead_inputs(repo):                       # YC, Product Hunt, alert emails, manual import
        r = K.rank(c, a, source=ld["source"], now=now, availability=av)
        r["key"], r["company_key"] = ld["key"], ld["domain"]
        ranked.append(r)
        by_key[r["key"]] = (c, a, r)
        leads[r["key"]] = ld
    ocfg = getattr(cfg, "outreach", None)
    # one daily budget for all passes of a California day (scheduled + manual refresh): never more than daily_max
    # records with a contact (Gmail drafts), plus up to manual_max apply-link / manual-outreach records
    already = repo.conn.execute("SELECT COUNT(*) FROM outreach WHERE day=? AND followup_of IS NULL AND "
                                "contact_id IS NOT NULL", (day,)).fetchone()[0]
    already_manual = repo.conn.execute("SELECT COUNT(*) FROM outreach WHERE day=? AND followup_of IS NULL AND "
                                       "contact_id IS NULL", (day,)).fetchone()[0]
    room = max(0, min(max_n, getattr(ocfg, "daily_max", 5) - already))
    manual_room = max(0, getattr(ocfg, "manual_max", 0) - already_manual)
    min_sources = getattr(ocfg, "min_sources", 1)
    with_contact = [r for r in ranked if by_key[r["key"]][1].get("email")]
    picks = K.recommend(with_contact, max_n=room, min_score=min_score, skip_keys=taken,
                        min_sources=min_sources) if room else []
    picked_co = {p["company_key"] for p in picks}
    manual = [r for r in ranked if r["key"] in leads and not by_key[r["key"]][1].get("email")
              and r["category"] == "ACTIVE_HIRING" and r["company_key"] not in picked_co]
    picks += K.recommend(manual, max_n=manual_room, min_score=min_score, skip_keys=taken) if manual_room else []
    if not room:
        log(f"{day}: {already} outreach record(s) with a contact already; the daily limit is reached")
    _record_ranks(repo, ranked, by_key, leads, min_score, now)
    report = {"ranked": sorted(({"key": r["key"], "source": r["source"],
                                 "company": (leads[r["key"]]["company"] if r["key"] in leads else
                                             company_name(by_key[r["key"]][0], r["source"], r["company_key"])),
                                 "category": r["category"], "score": r["score"], "components": r["components"],
                                 "excluded": r["excluded"]} for r in ranked), key=lambda x: -x["score"]),
              "picks": [], "skipped_existing": sorted(taken)}
    for r in picks:
        c, a, _ = by_key[r["key"]]
        ld = leads.get(r["key"])
        entry = {"key": r["key"], "source": r["source"], "category": r["category"], "score": r["score"],
                 "company": ld["company"] if ld else company_name(c, r["source"], r["company_key"])}
        if not dry_run:
            try:
                entry.update(_populate_lead(cfg, repo, day, c, a, r, ld, pf, log) if ld else
                             _populate(cfg, repo, day, c, a, r, pf, fetch, log))
                if not ld and entry.get("outreach_id"):
                    SS.upsert_lead(repo, r["key"], status="PICKED", outreach_id=entry["outreach_id"])
            except ValueError as exc:                             # e.g. the company got a record meanwhile
                entry["error"] = str(exc)[:200]
        report["picks"].append(entry)
    (rdir / f"{day}_recommendations.json").write_text(json.dumps(report, indent=1, ensure_ascii=False),
                                                      encoding="utf-8")
    if not dry_run:
        report["exports"] = [str(p) for p in O.export_markdown(repo, cfg.root, day)]
    return report


def _hn_checkpoints(rm) -> list[str]:
    return sorted(c["task"] for c in rm.checkpoints() if str(c["task"]).startswith("startup_research_"))


def _latest_hn_checkpoint(rm) -> str:
    names = sorted(c["task"] for c in rm.checkpoints() if str(c["task"]).startswith("startup_research_"))
    return names[-1] if names else "startup_research_none"


def address_reason(source_url: str | None, company: str, domain: str, source: str = "") -> str:
    """'Why this person', from the page where the address was actually found (never assumed to be the website)."""
    host = R._host(source_url or "")
    if not host:
        return ""
    if host == "news.ycombinator.com":
        return ("You posted the role on Hacker News, so I'm writing to you directly" if source == "hn"
                else "I found your address in your Hacker News post")
    if domain and R._on_domain(host, domain):
        return f"I found your address on the {company} website"
    return f"I found your address on {host}"


def address_role(source_url: str | None, domain: str, source: str = "") -> str:
    """The contact's role when the page names none: where the address is listed."""
    host = R._host(source_url or "")
    if host == "news.ycombinator.com":
        return ("Author of the company's Hacker News hiring post" if source == "hn"
                else "Address listed in the company's Hacker News post")
    if domain and R._on_domain(host, domain):
        return "Address listed on the company website"
    return f"Address listed on {host}" if host else ""


def _populate(cfg, repo, day: str, c: dict, a: dict, r: dict, pf: S.PoliteFetcher, fetch: Callable,
              log: Callable[[str], None]) -> dict:
    from job_agent.cli_outreach import style_profile
    source = r["source"]
    domain = a["email"].split("@", 1)[1]
    name = company_name(c, source, domain)
    _, areas, words = K.alignment((c.get("headline") or "") + "\n" + (c.get("text") or "")[:1500])
    product = product_sentence(name, c.get("description") or "", "\n".join((c.get("text") or "").split("\n")[1:4]),
                               c.get("description") or "")
    hn_profile = f"https://news.ycombinator.com/user?id={c['author']}" if c.get("author") else None
    profile = (c.get("profiles") or [None])[0] or hn_profile
    cid = O.upsert_company(
        repo, name=name, website=a["official_site"], careers_url=c.get("careers_url") or "",
        location=location(c.get("headline") or "") if source == "hn" else "",
        product=product, tech_alignment=alignment_sentence(areas, words, source), sponsorship=r["sponsorship"],
        discovery_source=("Hacker News: Who is hiring? (Dec 2026)" if source == "hn" else
                          "Hacker News: Launch HN" if c.get("kind") == "launch_hn" else "Hacker News: Show HN"),
        discovery_url=c["source_url"], notes=(c.get("description") or "")[:300], actor="recommend")
    date = (c.get("posted_at") or "")[:10] or None
    month = datetime.strptime(date, "%Y-%m-%d").strftime("%B %Y") if date else ""
    if source == "hn":
        O.add_signal(repo, cid, "founder_post", f"your Hacker News \"Who is hiring?\" post ({month})",
                     c["source_url"], date, verified_hiring=True)
    else:
        label = "Launch HN" if c.get("kind") == "launch_hn" else "Show HN"
        O.add_signal(repo, cid, "launch", f"your {label} launch ({month})", c["source_url"], date)
    on_post = R._host(a["email_source_url"]) == "news.ycombinator.com"
    role = c.get("contact_role") or ("Address listed in the company's launch post" if on_post and source != "hn"
                                     else address_role(a["email_source_url"], domain, source))
    ctid = O.add_contact(repo, cid, name=c.get("contact_name") or "", role=role, email=a["email"],
                         email_source_url=a["email_source_url"], profile_url=profile, actor="recommend")

    def verify_fetch(url: str) -> str:
        import html
        if R._host(url) == "news.ycombinator.com":            # robots.txt crawl-delay 30 s (cached: no wait)
            if not pf.allowed(url):
                raise PermissionError("disallowed by robots.txt")
            text = fetch(url, cache=pf.cache_dir / f"hn_item_{url.rsplit('=', 1)[-1]}.html",
                         delay_s=HN_CRAWL_DELAY_S)
        else:
            text = pf.get(url)
        return html.unescape(S.page_text(text) if "<" in text else text)

    ok, why = O.verify_contact(repo, ctid, verify_fetch)
    log(f"{name}: contact {a['email']} - {why}")
    job, status = None, None
    if r["category"] == "ACTIVE_HIRING":
        # no ATS / careers link in the post: the hiring post itself is the public opening
        url = a["job_urls"][0] if a.get("job_urls") else c["source_url"]
        status = None if a.get("job_urls") else O.HN_POST_OPENING
        job = {"title": job_title(c.get("headline") or ""), "url": url, "posted_at": date,
               "requirements": ", ".join(words[:4]) or None,
               "experience": "early career welcome" if r["early"] else "not stated"}
    family = FAMILY_FOR_AREA.get((r["areas"] or ["reliable automation"])[0], "General SWE")
    from job_agent.resume_profiles import company_direction, library_label
    family = library_label(company_direction("\n".join([c.get("headline") or "", c.get("description") or "",
                                                         (c.get("text") or "")[:3000]]))) or family
    reason = ("I found your address in your Hacker News launch post" if on_post and source != "hn"
              else address_reason(a["email_source_url"], name, domain, source))
    verify = list(r["verify"]) + ([] if ok else ["address not yet verified on its source page"])
    if c.get("careers_url") and source == "show_hn":
        verify.append(f"a careers page exists ({c['careers_url']}): check it for openings")
    oid = O.create_outreach(repo, day, cid, ctid, r["category"], job=job, match_score=r["score"],
                            match_reasons=r["reasons"] + [f"Score components: {r['components']}"],
                            uncertainties=verify, contact_reason=reason, role_family=family,
                            start_compat=r["start_compat"], hiring_status=status, actor="recommend")
    res = pick_resume(repo, family)
    if res is None:
        return {"outreach_id": oid, "preview": "no validated resume found"}
    chk = O.prepare_local_draft(repo, oid, style_profile(cfg), cfg.candidate.available_from, res,
                                actor="recommend")
    return {"outreach_id": oid, "contact_verified": ok, "resume": f"{res['family']} {res['version']}",
            "preview": "ready" if chk.ok else "needs correction: " + "; ".join(chk.problems)}


def _record_ranks(repo, ranked: list[dict], by_key: dict, leads: dict, min_score: int, now: datetime) -> None:
    """Store every ranking in startup_leads (HN candidates get a row too) for the per-source statistics."""
    for r in ranked:
        reason = (r["excluded"][0] if r["excluded"] else
                  None if r["score"] >= min_score else f"score {r['score']} below {min_score}")
        status = "REJECTED" if r["excluded"] else "QUALIFIED" if r["score"] >= min_score else "BELOW_THRESHOLD"
        fields = dict(score=r["score"], category=r["category"], reasons=r["reasons"][:4], reject_reason=reason)
        if r["key"] in leads:
            if leads[r["key"]]["status"] != "PICKED":
                SS.upsert_lead(repo, r["key"], now, status=status, **fields)
            continue
        c, a, _ = by_key[r["key"]]
        dom = r["company_key"] or ""
        if not dom:
            continue
        old = SS.lead(repo, r["key"])
        SS.upsert_lead(repo, r["key"], now, source=r["source"], source_url=c.get("source_url"),
                       company=company_name(c, r["source"], dom), website=a.get("official_site") or f"https://{dom}/",
                       domain=dom, contact_email=a.get("email") or None,
                       contact_source_url=a.get("email_source_url") or None,
                       job_url=(a.get("job_urls") or [None])[0], opening_verified=int(bool(a.get("job_urls"))),
                       posted_at=(c.get("posted_at") or "")[:10] or None, researched_at=now.isoformat(timespec="seconds"),
                       status=old["status"] if old and old["status"] == "PICKED" else status, **fields)


def _manual_suggestion(ld: dict) -> str:
    """How to reach the company without a verified address: the application link and any founder profile that
    the company's own (or YC's public) page lists. Never an address."""
    founders = [f for f in (ld["data"].get("founders") or []) if f.get("linkedin")]
    url = ld.get("apply_url") or ld.get("job_url") or ld.get("careers_url") or ld.get("website")
    tip = f"No verified professional contact: apply at {url}"
    if founders:
        f = founders[0]
        tip += (f"; optional manual note to {f['name']}{' (' + f['title'] + ')' if f.get('title') else ''} via "
                f"LinkedIn ({f['linkedin']}), listed on the company's public YC page")
    elif ld.get("profile_url"):
        tip += f"; optional manual note via the LinkedIn profile linked on the company site ({ld['profile_url']})"
    return tip


def _populate_lead(cfg, repo, day: str, c: dict, a: dict, r: dict, ld: dict, pf: S.PoliteFetcher,
                   log: Callable[[str], None]) -> dict:
    """Outreach record for a YC / Product Hunt / alert / manual lead. With a personal address printed on the
    company's own pages: contact + local draft. Without one: a RESEARCH record with the application link and a
    manual-outreach suggestion (no address is ever guessed)."""
    from job_agent.cli_outreach import style_profile
    from job_agent.resume_profiles import company_direction, library_label
    d, name = ld["data"], ld["company"]
    text = (c.get("headline") or "") + "\n" + (c.get("text") or "")[:1500]
    _, areas, words = K.alignment(text)
    product = product_sentence(name, d.get("description") or "", d.get("one_liner") or "", d.get("tagline") or "",
                               d.get("hiring_description") or "")
    label = SS.SOURCE_LABELS.get(ld["source"], ld["source"])
    cid = O.upsert_company(
        repo, name=name, website=ld["website"], careers_url=ld.get("careers_url") or "",
        linkedin_url=d.get("linkedin_company") or "", location=ld.get("location") or "", product=product,
        tech_alignment=alignment_sentence(areas, words, "job" if ld.get("opening_verified") else "site"),
        sponsorship=r["sponsorship"], discovery_source=label, discovery_url=ld["source_url"] or ld["website"],
        funding_stage=f"YC {d['batch']}" if d.get("batch") else "", size=str(d.get("team_size") or ""),
        notes=f"Industry: {ld.get('industry') or 'not stated'}", actor="recommend")
    date = (ld.get("posted_at") or "")[:10] or None
    if ld.get("opening_verified") and ld.get("job_url"):
        O.add_signal(repo, cid, "job_posting", f"your open {ld['job_title']} role", ld["job_url"], date,
                     verified_hiring=True)
    if ld.get("hiring_evidence") and (ld.get("source_url") or "").startswith("http"):
        kind = "launch" if ld["source"] == "product_hunt" else "founder_post" if d.get("kind") == "founder_post" \
            else "listing"
        summary = (f"your Product Hunt launch" if kind == "launch" else
                   f"your {label.replace(' alert', '')} listing for {ld['job_title']}" if ld.get("job_title") else
                   ld["hiring_evidence"][:160])
        O.add_signal(repo, cid, kind, summary, ld["source_url"], date)
    ctid, ok = None, False
    if a.get("email"):
        ctid = O.add_contact(repo, cid, name=c.get("contact_name") or "",
                             role=c.get("contact_role") or address_role(a["email_source_url"], ld["domain"],
                                                                        ld["source"]),
                             email=a["email"], email_source_url=a["email_source_url"],
                             profile_url=ld.get("profile_url"), actor="recommend")
        ok, why = O.verify_contact(repo, ctid, lambda u: S.page_text(pf.get(u)))
        log(f"{name}: contact {a['email']} - {why}")
    job = None
    if r["category"] == "ACTIVE_HIRING":
        posting = d.get("posting") or {}
        job = {"title": ld["job_title"], "url": ld["job_url"], "posted_at": date,
               "requirements": ", ".join(posting.get("skills") or words[:4]) or None,
               "experience": SS.effective_experience(posting, d.get("posting_years")) or
               ("early career welcome" if r["early"] else "not stated")}
    family = library_label(company_direction("\n".join([text, d.get("description") or ""]))) or \
        FAMILY_FOR_AREA.get((r["areas"] or ["reliable automation"])[0], "General SWE")
    verify = list(r["verify"]) + ([] if ok or not ctid else ["address not yet verified on its source page"])
    verify += [f"YC tags vs the job description: {x}" for x in d.get("tag_conflicts") or []]
    if not ctid:
        verify = [_manual_suggestion(ld)] + verify
    if not ld.get("opening_verified") and ld["source"] not in SS.EXPLORATORY_SOURCES:
        verify.append("the opening was seen in an alert/import only: not yet found on the employer's own board")
    oid = O.create_outreach(repo, day, cid, ctid, r["category"], job=job, match_score=r["score"],
                            match_reasons=r["reasons"] + [f"Source: {label} ({ld['source_url']})",
                                                          f"Score components: {r['components']}"],
                            uncertainties=verify,
                            contact_reason=address_reason(a["email_source_url"], name, ld["domain"],
                                                          ld["source"]) if ctid else "",
                            role_family=family, start_compat=r["start_compat"], actor="recommend")
    SS.upsert_lead(repo, ld["key"], status="PICKED", outreach_id=oid)
    res = pick_resume(repo, family)
    if res is None:
        return {"outreach_id": oid, "preview": "no validated resume found"}
    if not ctid:                                                # resume chosen for the manual application
        with repo.tx():
            repo.conn.execute("UPDATE outreach SET resume_path=?, resume_version=?, resume_sha256=?, updated_at=? "
                              "WHERE id=?", (res["path"], res["version"], res["sha256"], O.utc_now(), oid))
        return {"outreach_id": oid, "contact": "none (apply link + manual suggestion)",
                "resume": f"{res['family']} {res['version']}"}
    chk = O.prepare_local_draft(repo, oid, style_profile(cfg), cfg.candidate.available_from, res, actor="recommend")
    return {"outreach_id": oid, "contact_verified": ok, "resume": f"{res['family']} {res['version']}",
            "preview": "ready" if chk.ok else "needs correction: " + "; ".join(chk.problems)}


# ------------------------------------------------------------------ regenerate previews (writing guidelines)
def _candidate_text(rdir: Path, discovery_url: str | None) -> str:
    """The company's own post text (cached research files), for a product description backfill."""
    pid = (discovery_url or "").rsplit("=", 1)[-1]
    for f in sorted(rdir.glob("*_candidates*.json")):
        for c in json.loads(f.read_text(encoding="utf-8")):
            if str(c.get("post_id")) == pid:
                return c.get("text") or ""
    return ""


def backfill_sources(cfg, repo, day: str | None = None) -> list[str]:
    """Identity / role / excerpt for existing contacts, from the copy of their source page saved on F: during
    verification (no network; contacts without a saved copy stay Unknown)."""
    import html
    pages = cfg.path("data/outreach_research") / "pages"
    q = ("SELECT DISTINCT ct.id, ct.email_source_url FROM outreach o JOIN contacts ct ON ct.id=o.contact_id "
         "WHERE ct.identity_status IS NULL AND ct.verified_at IS NOT NULL")
    done = []
    for r in repo.conn.execute(q + (" AND o.day=?" if day else ""), (day,) if day else ()).fetchall():
        url = r["email_source_url"] or ""
        saved = pages / f"hn_item_{url.rsplit('=', 1)[-1]}.html" if R._host(url) == "news.ycombinator.com" else None
        if saved is None or not saved.is_file():
            continue
        raw = saved.read_text(encoding="utf-8", errors="replace")
        O.record_source_checks(repo, r["id"], html.unescape(S.page_text(raw) if "<" in raw else raw))
        done.append(r["id"])
    return done


def regenerate_previews(cfg, repo, *, day: str | None = None, actor: str = "regenerate") -> list[dict]:
    """Re-compose local previews with the writing guidelines. Never touches a record the user edited (audit
    'outreach_edit'), a Gmail draft, a sent email or a follow-up. Keeps each record's resume."""
    from job_agent import resume_library as L
    from job_agent.cli_outreach import style_profile
    prof = style_profile(cfg)
    projects = {e.pdf_hash: set(e.projects) for e in L.build_index(repo)}
    rdir = cfg.path("data/outreach_research")
    backfill_sources(cfg, repo, day)
    q = ("SELECT o.*, c.name AS company, c.product, c.discovery_url FROM outreach o JOIN companies c "
         "ON c.id=o.company_id WHERE o.followup_of IS NULL")
    out = []
    for r in repo.conn.execute(q + (" AND o.day=?" if day else ""), (day,) if day else ()).fetchall():
        edited = repo.conn.execute("SELECT 1 FROM audit_log WHERE entity='outreach' AND entity_id=? AND "
                                   "action='outreach_edit'", (r["id"],)).fetchone()
        if edited or r["draft_id"] or r["sent_status"] != "NOT_SENT" or r["archived_at"]:
            out.append({"id": r["id"], "company": r["company"], "result": "kept: " + (
                "archived" if r["archived_at"] else "edited by you" if edited else
                "Gmail draft exists" if r["draft_id"] else "already sent")})
            continue
        if not r["contact_id"]:
            out.append({"id": r["id"], "company": r["company"], "result": "skipped: no verified contact"})
            continue
        if not r["resume_path"]:
            out.append({"id": r["id"], "company": r["company"], "result": "skipped: no resume bound"})
            continue
        if not r["product"]:                                    # backfill from the company's own post
            prod = product_sentence(r["company"], "\n".join(_candidate_text(rdir, r["discovery_url"]).split("\n")[1:5]))
            if prod:
                O.upsert_company(repo, name=r["company"], website="https://" + repo.conn.execute(
                    "SELECT domain FROM companies WHERE id=?", (r["company_id"],)).fetchone()[0], product=prod,
                    actor=actor)
        res = {"path": r["resume_path"], "sha256": r["resume_sha256"], "version": r["resume_version"],
               "projects": projects.get(r["resume_sha256"])}
        chk = O.prepare_local_draft(repo, r["id"], prof, cfg.candidate.available_from, res, actor=actor)
        out.append({"id": r["id"], "company": r["company"],
                    "result": "regenerated" if chk.ok else "needs correction: " + "; ".join(chk.problems)})
    return out

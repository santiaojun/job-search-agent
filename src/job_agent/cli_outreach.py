"""Startup outreach commands. Research results are entered as records (with source URLs); drafts are validated;
Gmail drafts need `mail-auth --purpose drafts`; nothing is ever sent by the tool."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer

from job_agent.cli import app


def _ctx(config):
    from job_agent.config import load_config
    from job_agent.db import Repo
    cfg = load_config(config, root=config.resolve().parent.parent if config else None)  # paths follow --config
    return cfg, Repo(cfg.path(cfg.paths.db))


def _today() -> str:
    from job_agent.replenish import la_day
    return la_day(datetime.now(timezone.utc))


@app.command("outreach-company")
def outreach_company(name: str = typer.Option(...), website: str = typer.Option(..., help="official website"),
                     careers_url: str = typer.Option(""), linkedin_url: str = typer.Option(""),
                     country: str = typer.Option(""), location: str = typer.Option(""), size: str = typer.Option(""),
                     funding_stage: str = typer.Option(""), product: str = typer.Option(""),
                     tech_alignment: str = typer.Option(""), sponsorship: str = typer.Option("Unknown"),
                     source: str = typer.Option("", help="discovery source, e.g. YC directory"),
                     source_url: str = typer.Option(""), config: Optional[Path] = typer.Option(None)) -> None:
    """Add or update a researched company (ids are derived from the official domain)."""
    from job_agent import outreach as O
    _, repo = _ctx(config)
    cid = O.upsert_company(repo, name=name, website=website, careers_url=careers_url, linkedin_url=linkedin_url,
                           country=country, location=location, size=size, funding_stage=funding_stage,
                           product=product, tech_alignment=tech_alignment, sponsorship=sponsorship,
                           discovery_source=source, discovery_url=source_url, actor="cli")
    typer.echo(cid)


@app.command("outreach-signal")
def outreach_signal(company_id: str = typer.Option(...), kind: str = typer.Option(..., help="funding|launch|"
                    "founder_post|growth"), summary: str = typer.Option(...), url: str = typer.Option(...),
                    date: str = typer.Option(""), verified_hiring: bool = typer.Option(False),
                    config: Optional[Path] = typer.Option(None)) -> None:
    from job_agent import outreach as O
    _, repo = _ctx(config)
    O.add_signal(repo, company_id, kind, summary, url, date or None, verified_hiring)
    typer.echo("signal added")


@app.command("outreach-contact")
def outreach_contact(company_id: str = typer.Option(...), name: str = typer.Option(...), role: str = typer.Option(...),
                     email: str = typer.Option("", help="ONLY a publicly listed professional address"),
                     source_url: str = typer.Option("", help="exact public page that lists the address"),
                     profile_url: str = typer.Option("", help="LinkedIn or official biography"),
                     verify: bool = typer.Option(True, help="check the address appears on the source page"),
                     config: Optional[Path] = typer.Option(None)) -> None:
    """Add a contact from a public professional source; the address is verified on its source page."""
    from job_agent import outreach as O
    _, repo = _ctx(config)
    ct = O.add_contact(repo, company_id, name=name, role=role, email=email or None, email_source_url=source_url
                       or None, profile_url=profile_url or None, actor="cli")
    typer.echo(ct)
    if verify and email:
        ok, why = O.verify_contact(repo, ct, _fetch)
        typer.echo(f"verification: {why}")


def _fetch(url: str) -> str:
    """One read-only GET of a public page (timeout, size cap); no login, no bypass."""
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "job-agent-verify/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:                 # noqa: S310 - http(s) only, checked
        if not url.startswith(("http://", "https://")):
            raise ValueError("http(s) only")
        return r.read(2_000_000).decode("utf-8", "replace")


def _research_checkpoint_name(rm, today: str) -> str:
    """Resume the one unfinished startup research checkpoint, else start today's."""
    open_ = [c["task"] for c in rm.checkpoints()
             if str(c["task"]).startswith("startup_research_") and c["status"] != "complete"]
    return open_[-1] if len(open_) == 1 else f"startup_research_{today}"


@app.command("outreach-research")
def outreach_research(thread_id: str = typer.Option("", help="HN 'Who is hiring?' thread id to add as a source"),
                      checkpoint: str = typer.Option("", help="checkpoint name (default: the unfinished one)"),
                      limit: int = typer.Option(10, min=1, help="candidates to check this run"),
                      site_check: bool = typer.Option(True, help="one GET of each company's homepage (cached)"),
                      reassess: bool = typer.Option(False, help="re-score checked candidates from cached pages only "
                                                    "(no network)"),
                      config: Optional[Path] = typer.Option(None)) -> None:
    """Startup research, sequential and resumable: candidates from public HN hiring posts, each checked (address
    on its source post, company domain, homepage reachable, job link). Proposes 2 ACTIVE / 2 SIGNALS; enters
    nothing in the outreach tables and drafts nothing (add picks with outreach-company / outreach-contact)."""
    from job_agent import research as R
    from job_agent.outreach import DAILY_MIX
    from job_agent.resources import LockBusy, ResourceManager, ResourcePaused
    cfg, _ = _ctx(config)
    rdir = cfg.path("data/outreach_research")
    rm = ResourceManager(cfg)
    delay = cfg.resources.research_delay_s
    try:
        with rm.phase("startup_research", essential=False):
            ck = rm.checkpoint(checkpoint or _research_checkpoint_name(rm, _today())).start()
            rm.register_worker("startup_research", essential=False)
            try:
                if thread_id and not ck.is_done(f"source:hn_{thread_id}"):
                    raw = R.fetch(R.HN_ITEM_API.format(id=int(thread_id)), cache=rdir / f"hn_{int(thread_id)}.json",
                                  delay_s=delay)
                    cands = R.hn_candidates(json.loads(raw))
                    out = rdir / f"{_today()}_hn_candidates_{int(thread_id)}.json"
                    out.write_text(json.dumps(cands, indent=1, ensure_ascii=False), encoding="utf-8")
                    new = ck.enqueue("hn:" + str(c["post_id"]) for c in cands)
                    typer.echo(f"{len(cands)} candidates, {new} new")
                    ck.mark(f"source:hn_{thread_id}", {"candidates": len(cands), "file": out.name})
                known = {}
                for f in sorted(rdir.glob("*_hn_candidates*.json")):
                    for c in json.loads(f.read_text(encoding="utf-8")):
                        known.setdefault(f"hn:{c['post_id']}", c)
                fetch_site = (lambda u: R.fetch(u, cache=rdir / "sites" / f"{R._host(u)}.html", delay_s=delay,
                                                max_bytes=1_000_000)) if site_check else None
                for key in ck.pending()[:limit]:
                    rm.guard("startup_research", ck)              # checkpoint + pause when memory is short
                    if key not in known:
                        ck.mark(key, {"excluded": ["candidate data missing"], "score": 0})
                        continue
                    r = R.assess(known[key], fetch_site)
                    ck.mark(key, r)
                    typer.echo(f"{key:12} {r['company'][:30]:30} {r['category_hint']:14} score {r['score']} "
                               f"site {r['site_note']} {'; '.join(r['excluded'])}")
                if reassess:                                      # cached pages only: never a new request
                    def cached(u):
                        f = rdir / "sites" / f"{R._host(u)}.html"
                        if not f.is_file():
                            raise OSError("not cached")
                        return f.read_text(encoding="utf-8")
                    for key in [k for k in ck.data["done"] if k.startswith("hn:") and k in known]:
                        ck.data["done"][key]["result"] = R.assess(known[key], cached)
                    ck.save()
                if ck.pending():
                    ck.pause(f"{len(ck.pending())} candidates left; re-run outreach-research to continue")
                else:
                    ck.finish()
                results = [v["result"] for k, v in ck.data["done"].items()
                           if k.startswith("hn:") and isinstance(v.get("result"), dict) and "company" in v["result"]]
                picks = R.shortlist(results, {k: v for k, v in DAILY_MIX.items() if k != "EXPLORATORY_OUTREACH"})
                sl = rdir / f"{ck.data['task']}_shortlist.json"
                sl.write_text(json.dumps({"checked": len(results), "pending": len(ck.pending()), "picks": picks,
                                          "all": results}, indent=1, ensure_ascii=False), encoding="utf-8")
            finally:
                rm.unregister_worker()
    except (ResourcePaused, LockBusy) as exc:
        typer.echo(f"PAUSED: {exc}")
        raise typer.Exit(3)
    typer.echo(f"checkpoint {ck.data['task']}: {ck.summary()['status']}, {len(ck.pending())} pending; "
               f"shortlist {sl}")
    for cat, rows in picks.items():
        for r in rows:
            typer.echo(f"  {cat:14} {r['company'][:30]:30} {r['email']} score {r['score']} {r['email_source_url']}")
    typer.echo("EXPLORATORY_OUTREACH is not proposed from hiring posts; nothing was entered or drafted.")


@app.command("outreach-recommend")
def outreach_recommend(day: str = typer.Option("", help="outreach day (default: today, Los Angeles)"),
                       max_n: int = typer.Option(5, "--max", min=1, max=10, help="companies to recommend"),
                       explore_limit: int = typer.Option(40, min=0, help="Show HN companies to check this run"),
                       min_score: Optional[int] = typer.Option(None, help="minimum score out of 100 "
                                                               "(default: outreach.min_score in preferences)"),
                       dry_run: bool = typer.Option(False, help="rank and print only; write no records"),
                       config: Optional[Path] = typer.Option(None)) -> None:
    """Rank all researched startups (alignment, early-career fit, credibility, verified contact, sponsorship,
    start date; recency counts little), research exploratory companies from Show HN, and fill the outreach
    records (dashboard + daily report) with up to five picks and LOCAL email previews. Never creates a Gmail
    draft and never sends. Resumable; one light phase, no browser."""
    from job_agent.outreach_recommend import build_batch
    from job_agent.resources import LockBusy, ResourceManager, ResourcePaused
    cfg, repo = _ctx(config)
    rm = ResourceManager(cfg)
    d = day or _today()
    try:
        with rm.phase("startup_research", essential=False):
            rm.register_worker("outreach_recommend", essential=False)
            try:
                rep = build_batch(cfg, repo, day=d, rm=rm, explore_limit=explore_limit, max_n=max_n,
                                  min_score=cfg.outreach.min_score if min_score is None else min_score,
                                  dry_run=dry_run, log=typer.echo)
            finally:
                rm.unregister_worker()
    except (ResourcePaused, LockBusy) as exc:
        typer.echo(f"PAUSED: {exc}")
        raise typer.Exit(3)
    typer.echo(f"\n{len(rep['picks'])} recommended for {d}:")
    for p in rep["picks"]:
        typer.echo(f"  {p['category']:20} {p['company'][:32]:32} score {p['score']:3}  "
                   f"{p.get('outreach_id', '(dry run)')}  {p.get('preview', '')}")
    for x in rep.get("exports", []):
        typer.echo(f"report: {x}")
    typer.echo("No Gmail draft was created and nothing was sent.")


@app.command("outreach-regenerate")
def outreach_regenerate(day: str = typer.Option("", help="only this outreach day"),
                        config: Optional[Path] = typer.Option(None)) -> None:
    """Re-compose local email previews with the writing guidelines (outreach_style). Records you edited, Gmail
    drafts and sent emails are never changed. Updates the dashboard data and the daily report."""
    from job_agent import outreach as O
    from job_agent.outreach_recommend import regenerate_previews
    cfg, repo = _ctx(config)
    rows = regenerate_previews(cfg, repo, day=day or None)
    for r in rows:
        typer.echo(f"{r['company'][:30]:30} {r['id']}  {r['result']}")
    for d in sorted({row["day"] for row in repo.conn.execute("SELECT DISTINCT day FROM outreach")}
                    if not day else {day}):
        O.export_markdown(repo, cfg.root, d)
    typer.echo("Local previews only: no Gmail draft was created and nothing was sent.")


@app.command("outreach-new")
def outreach_new(company_id: str = typer.Option(...), category: str = typer.Option(...),
                 contact_id: str = typer.Option(""), job_title: str = typer.Option(""), job_url: str = typer.Option(""),
                 job_posted_at: str = typer.Option(""), requirements: str = typer.Option(""),
                 experience: str = typer.Option(""), reason: str = typer.Option("", help="why this person"),
                 match: list[str] = typer.Option([], help="evidence-based match reason (repeatable)"),
                 verify_note: list[str] = typer.Option([], help="item you must verify (repeatable)"),
                 score: float = typer.Option(0.0), role_family: str = typer.Option(""),
                 day: str = typer.Option(""), config: Optional[Path] = typer.Option(None)) -> None:
    """Create the outreach record (one per company). Without a verified contact it stays a research candidate."""
    from job_agent import outreach as O
    _, repo = _ctx(config)
    job = {"title": job_title, "url": job_url, "posted_at": job_posted_at, "requirements": requirements,
           "experience": experience} if (job_title or job_url) else None
    oid = O.create_outreach(repo, day or _today(), company_id, contact_id or None, category, job=job,
                            match_score=score or None, match_reasons=list(match), uncertainties=list(verify_note),
                            contact_reason=reason, role_family=role_family, actor="cli")
    typer.echo(oid)


def style_profile(cfg):
    """The writing-guideline profile (outreach_style): confirmed intro, pitch, GitHub, evidence phrases."""
    from job_agent import outreach_style as ST
    from job_agent.cli_apply import answers_for
    return ST.load_profile(cfg, answers_for(cfg).data)


def _pitch(cfg) -> dict:
    from job_agent.cli_apply import answers_for
    data = answers_for(cfg).data
    ident = data.get("identity") or {}
    name = " ".join(str((ident.get(k) or {}).get("value") or "") for k in ("preferred_name", "last_name")).strip() \
        or " ".join(str((ident.get(k) or {}).get("value") or "") for k in ("first_name", "last_name")).strip()
    p = (data.get("outreach") or {}).get("pitch") or {}
    pitch = p.get("value") if isinstance(p, dict) and p.get("status") in ("user_confirmed", "approved") else ""
    return {"name": name, "pitch": pitch or ""}


@app.command("outreach-draft")
def outreach_draft(outreach_id: str = typer.Option(...), resume_job_id: str = typer.Option(
                   ..., help="job whose validated resume to attach (resume library)"),
                   gmail: bool = typer.Option(False, help="also create the Gmail draft (needs drafts authorization)"),
                   config: Optional[Path] = typer.Option(None)) -> None:
    """Compose + validate the email locally; with --gmail create the Gmail draft. Never sends."""
    from job_agent import outreach as O
    from job_agent.package import latest_pdf_artifact
    cfg, repo = _ctx(config)
    art = latest_pdf_artifact(repo, resume_job_id)
    if art is None:
        typer.echo("no validated resume for that job")
        raise typer.Exit(1)
    import re
    ver = next((p for p in reversed(Path(art["pdf_path"]).parts) if re.fullmatch(r"v\d+", p)), "v?")
    chk = O.prepare_local_draft(repo, outreach_id, style_profile(cfg), cfg.candidate.available_from,
                                {"path": art["pdf_path"], "sha256": art["pdf_hash"], "version": ver}, actor="cli")
    if not chk.ok:
        typer.echo("NOT drafted: " + "; ".join(chk.problems))
        raise typer.Exit(1)
    typer.echo("local draft validated")
    if gmail:
        from job_agent.mail.drafts import DraftClient
        d = O.push_gmail_draft(repo, outreach_id, DraftClient(cfg.path(cfg.mail.secrets_dir)),
                               cfg.candidate.available_from, actor="cli")
        typer.echo(f"Gmail draft {d['draft_id']}: {d['link']} (open it, check it, send it yourself)")


@app.command("outreach-archive")
def outreach_archive(outreach_id: list[str] = typer.Option([], "--id", help="outreach id (repeatable)"),
                     company: list[str] = typer.Option([], help="exact company name (repeatable)"),
                     reason: str = typer.Option("APPLIED", help="why the record is closed"),
                     apply: bool = typer.Option(False, help="write the change (default: dry run)"),
                     config: Optional[Path] = typer.Option(None)) -> None:
    """Archive finished records: not sent -> CLOSED with the reason and the local draft text cleared; sent ->
    status and send data kept, hidden from the dashboard's default view. Nothing is deleted (the company stays
    deduplicated) and Gmail is never touched. Regenerates the Markdown reports after --apply."""
    from job_agent import outreach as O
    cfg, repo = _ctx(config)
    ids = list(dict.fromkeys(outreach_id))
    for name in company:
        hits = O.find_outreach_by_company(repo, name)
        if len(hits) != 1:
            typer.echo(f"company {name!r}: {len(hits)} matching records; give its outreach id instead")
            raise typer.Exit(2)
        ids += [h for h in hits if h not in ids]
    unknown = [i for i in ids if not repo.conn.execute("SELECT 1 FROM outreach WHERE id=?", (i,)).fetchone()]
    if unknown:
        typer.echo("unknown outreach id(s): " + ", ".join(unknown))
        raise typer.Exit(2)
    for oid in ids:
        if apply:
            res = O.archive(repo, oid, reason, actor="cli")
        else:
            rec = repo.conn.execute("SELECT o.*, c.name FROM outreach o JOIN companies c ON c.id=o.company_id "
                                    "WHERE o.id=?", (oid,)).fetchone()
            res = {"company": rec["name"], "before": O._state(rec),
                   "action": "unchanged" if rec["archived_at"] else "hidden" if rec["sent_status"] == "SENT"
                   else "closed"}
        b = res["before"]
        typer.echo(f"{oid}  {res['company'][:30]:30} {b['review_status']}/{b['sent_status']} -> {res['action']}")
    if apply:
        for d in sorted(r[0] for r in repo.conn.execute("SELECT DISTINCT day FROM outreach")):
            O.export_markdown(repo, cfg.root, d)
        typer.echo(f"{len(ids)} record(s) archived; reports regenerated. Gmail was not touched.")
    else:
        typer.echo("dry run: nothing changed (add --apply)")


@app.command("outreach-export")
def outreach_export(day: str = typer.Option(""), config: Optional[Path] = typer.Option(None)) -> None:
    """Regenerate startup_outreach/daily_reports/<day>.md, MASTER_TRACKER.md and OUTREACH_RULES.md from the DB."""
    from job_agent import outreach as O
    cfg, repo = _ctx(config)
    for p in O.export_markdown(repo, cfg.root, day or _today()):
        typer.echo(p)


@app.command("outreach-reconcile")
def outreach_reconcile(config: Optional[Path] = typer.Option(None)) -> None:
    """After you sent drafts yourself: record what was actually sent, replies, and corrected addresses."""
    from job_agent import outreach as O
    from job_agent.mail.drafts import DraftClient
    from job_agent.mail.gmail import GmailClient
    cfg, repo = _ctx(config)
    out = O.reconcile(repo, DraftClient(cfg.path(cfg.mail.secrets_dir)),
                      GmailClient(cfg.path(cfg.mail.secrets_dir), "read"))
    typer.echo(json.dumps(out, indent=1))


@app.command("outreach-followups")
def outreach_followups(create: bool = typer.Option(False, help="create the local follow-up drafts"),
                       config: Optional[Path] = typer.Option(None)) -> None:
    """Sent 7+ days ago without a reply: at most one follow-up draft each (never sent by the tool)."""
    from job_agent import outreach as O
    cfg, repo = _ctx(config)
    due = O.due_followups(repo)
    typer.echo(f"{len(due)} follow-up(s) due: {due}")
    if create:
        for oid in due:
            typer.echo(O.create_followup(repo, oid, _pitch(cfg), _today(), actor="cli"))


@app.command("outreach-discover")
def outreach_discover(sources: str = typer.Option("", help="comma list of yc,product_hunt,alerts,manual "
                                                         "(default: outreach.sources in preferences)"),
                      yc_limit: Optional[int] = typer.Option(None, help="YC company job pages to read"),
                      research_limit: Optional[int] = typer.Option(None, help="company sites to research"),
                      config: Optional[Path] = typer.Option(None)) -> None:
    """Collect startup leads from the permitted sources (public YC pages, the Product Hunt feed, the user's
    startup job-alert emails read-only, the manual import inbox) and research each company's own site for a
    verified opening and a personal address printed there. Writes startup_leads only; never drafts or sends.
    Plain HTTP, one request at a time, robots.txt respected; resumable (exit 3 = paused)."""
    from job_agent import startup_sources as SS
    from job_agent.resources import LockBusy, ResourceManager, ResourcePaused
    cfg, repo = _ctx(config)
    rm = ResourceManager(cfg)
    src = [x.strip() for x in sources.split(",") if x.strip()] or list(cfg.outreach.sources)
    try:
        with rm.phase("startup_research", essential=False):
            rm.register_worker("outreach_discover", essential=False)
            try:
                out = SS.discover(cfg, repo, rm, sources=src,
                                  yc_limit=cfg.outreach.yc_pages_per_day if yc_limit is None else yc_limit,
                                  research_limit=cfg.outreach.research_per_run if research_limit is None
                                  else research_limit, log=typer.echo)
            finally:
                rm.unregister_worker()
    except (ResourcePaused, LockBusy) as exc:
        typer.echo(f"PAUSED: {exc}")
        raise typer.Exit(3)
    for k, v in out.items():
        typer.echo(f"{k:14} {v}")
    typer.echo("\nper source (all time):")
    for r in SS.source_stats(repo):
        typer.echo(f"  {r['label'][:34]:34} companies {r['companies']:4}  openings {r['openings']:3}  qualified "
                   f"{r['qualified']:3}  drafts {r['drafts']:3}  duplicates {r['duplicates']:3}")

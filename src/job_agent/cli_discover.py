"""Phase 4 CLI: sources, discover (official ATS feeds), import-newgrad (user export), verify."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer

from job_agent.cli import app
from job_agent.cli_apply import _cfg
from job_agent.db import Repo
from job_agent.facts import FactRegistry
from job_agent.pipeline import process_batch, reclassify_stored, reclassify_with_jd
from job_agent.replenish import SourceBlocked, SourceTransient
from job_agent.sources.newgrad_csv import load_newgrad_csv
from job_agent.sources.registry import (aggregator_hosts, build_feed_sources, employer_domains, load_boards,
                                        load_sources_cfg, make_http)
from job_agent.verify import OfficialVerifier, make_is_open


def _reg(cfg):
    p = cfg.path(cfg.paths.facts)
    return FactRegistry.load(p) if p.is_file() else None


@app.command()
def sources(config: Optional[Path] = typer.Option(None)) -> None:
    """Show every source with its access status (automated / manual / blocked / unsupported) and the boards."""
    cfg = _cfg(config)
    for s in load_sources_cfg(cfg).get("sources", []):
        typer.echo(f"{str(s.get('access') or s.get('permitted')):14} {s['id']:22} {s.get('notes', '')[:90]}")
    typer.echo(f"\n{len(load_boards(cfg))} ATS boards (config/boards.yaml + profile/boards.yaml)")


@app.command("source-report")
def source_report_cmd(config: Optional[Path] = typer.Option(None)) -> None:
    """Write reports/sources.md: access status, last fetch, stored jobs and timestamp support per source."""
    from job_agent.discovery import source_report, source_report_md
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    md = source_report_md(source_report(cfg, repo))
    out = cfg.path("reports/sources.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    typer.echo(md)
    typer.echo(f"written: {out}")


@app.command()
def discover(only: list[str] = typer.Option([], help="ats:board or source id to fetch (default all)"),
             probe: bool = typer.Option(True, help="look up official boards for top aggregator leads"),
             config: Optional[Path] = typer.Option(None)) -> None:
    """Fetch every permitted source (read-only GET, once per LA day, cached) and classify the jobs. No model calls."""
    from job_agent.discovery import run_discovery
    cfg = _cfg(config)
    repo, reg, now = Repo(cfg.path(cfg.paths.db)), _reg(cfg), datetime.now(timezone.utc)
    http = make_http(cfg)
    rep = run_discovery(cfg, repo, reg, http, now, set(only) or None)
    for r in rep.sources:
        line = (f"{r.source_id:34} listed {r.listed:5} in-scope {r.in_scope:4} new {r.new:4} upd {r.updated:3} "
                f"rejected {r.rejected:3} {dict(sorted(r.buckets.items()))}")
        typer.echo(line if r.status == "ok" else f"{r.source_id:34} STOPPED: {r.error}")
    out = {**rep.totals(), "http_requests": http.requests}
    if probe and not only:
        from job_agent.board_probe import BoardProbe
        pr = BoardProbe(cfg, repo, http, reg, max_employers=cfg.discovery.probe_max_employers).run(now)
        out["board_probe"] = {k: v for k, v in pr.as_dict().items() if k != "notes"}
        out["http_requests"] = http.requests
    typer.echo(json.dumps(out, indent=1))


@app.command("probe-boards")
def probe_boards(max_employers: int = typer.Option(30, help="employers to look up this run"),
                 config: Optional[Path] = typer.Option(None)) -> None:
    """Find the official Greenhouse/Lever/Ashby posting behind top aggregator leads (bounded, cached 7 days)."""
    from job_agent.board_probe import BoardProbe
    cfg = _cfg(config)
    repo, reg = Repo(cfg.path(cfg.paths.db)), _reg(cfg)
    http = make_http(cfg)
    pr = BoardProbe(cfg, repo, http, reg, max_employers=max_employers).run()
    typer.echo(json.dumps({**pr.as_dict(), "http_requests": http.requests}, indent=1))
    if pr.boards_found:
        typer.echo("To fetch these boards every day, add them to profile/boards.yaml, e.g.:")
        for emp, b in pr.boards_found.items():
            ats, board = b.split(":", 1)
            typer.echo(f"  - {{ats: {ats}, board: {board}, employer: \"{emp}\"}}")


@app.command("boards-from-feed")
def boards_from_feed(source: str = typer.Option("europevisajobs", help="lead feed id in config/sources.yaml"),
                     max_probes: int = typer.Option(60, help="new boards to check this run (one GET each)"),
                     apply: bool = typer.Option(False, "--apply", help="append verified boards to profile/boards.yaml"),
                     config: Optional[Path] = typer.Option(None)) -> None:
    """Find official Greenhouse/Lever/Ashby boards behind a lead feed's apply links; verify each with one GET."""
    from job_agent.board_discovery import append_boards, candidates_from_leads, probe
    from job_agent.sources.registry import LIST_KINDS, list_source_cfgs
    cfg = _cfg(config)
    http = make_http(cfg)
    s = next((x for x in list_source_cfgs(cfg) if x["id"] == source), None)
    if s is None:
        typer.echo(f"{source}: not a permitted list source in config/sources.yaml")
        raise typer.Exit(2)
    now = datetime.now(timezone.utc)
    src = LIST_KINDS[s["kind"]](s["id"], s["url"], http, countries=cfg.search.countries, tz=cfg.search.timezone,
                                internships=cfg.search.internships)
    leads = [j for j in src.all_jobs(now) if j.country != "US"]
    cands = probe(cfg, http, candidates_from_leads(cfg, leads), now, max_probes=max_probes)
    checked = [c for c in cands if c.status != "unchecked"]
    for c in checked:
        typer.echo(f"{c.status:14} {c.ats}:{c.board:28} {c.employer[:30]:30} {','.join(sorted(c.countries)):8} "
                   f"listed {c.listed:4} intl-in-scope {c.in_scope}")
    added = append_boards(cfg, checked, now.strftime("%Y-%m-%d")) if apply else 0
    typer.echo(json.dumps({"leads": len(leads), "new_board_candidates": len(cands), "checked": len(checked),
                           "verified": sum(c.status == "ok" for c in checked), "added": added,
                           "http_requests": http.requests}, indent=1))


@app.command("job-alerts")
def job_alerts(days: int = typer.Option(7, help="look back this many days"),
               config: Optional[Path] = typer.Option(None)) -> None:
    """Read job-alert emails (read-only Gmail) into leads: deduplicated, classified, verified before any use."""
    from job_agent.mail.job_alerts import ingest_alerts
    cfg = _cfg(config)
    typer.echo(json.dumps(ingest_alerts(cfg, Repo(cfg.path(cfg.paths.db)), _reg(cfg), lookback_days=days), indent=1))


@app.command("enrich-leads")
def enrich_leads(max_pages: int = typer.Option(40, help="Japan Dev job pages to read (robots-checked, cached)"),
                 config: Optional[Path] = typer.Option(None)) -> None:
    """Re-read title-only Japan Dev leads from their JobPosting pages (description, Japanese level, expiry)."""
    from job_agent.lead_enrich import enrich_japan_dev
    cfg = _cfg(config)
    http = make_http(cfg, min_interval_s=2.0)
    typer.echo(json.dumps(enrich_japan_dev(cfg, Repo(cfg.path(cfg.paths.db)), http, max_pages, reg=_reg(cfg)),
                          indent=1, ensure_ascii=False))


@app.command()
def scan(config: Optional[Path] = typer.Option(None)) -> None:
    """One incremental discovery pass: fetch only sources that are due, classify, queue fresh eligible jobs.
    No model calls, no resumes, nothing submitted. Runs once; it never schedules itself."""
    from job_agent.discovery import scan as do_scan
    from job_agent.resources import LockBusy, ResourceManager, ResourcePaused
    cfg = _cfg(config)
    repo, reg = Repo(cfg.path(cfg.paths.db)), _reg(cfg)
    http = make_http(cfg)
    try:
        with ResourceManager(cfg).phase("job_discovery"):  # one heavy phase at a time; resumable (sources due)
            rep = do_scan(cfg, repo, reg, http)
    except (ResourcePaused, LockBusy) as exc:
        typer.echo(f"PAUSED: {exc}")
        raise typer.Exit(3)
    fetched = [r for r in rep.sources if r.status != "skipped_not_due"]
    for r in fetched:
        typer.echo(f"{r.source_id:34} {r.status:8} new {r.new:3} {dict(sorted(r.buckets.items()))} {r.error}")
    typer.echo(json.dumps({**rep.totals(), "not_due": len(rep.sources) - len(fetched),
                           "http_requests": http.requests, "queued": rep.queued}, indent=1, ensure_ascii=False))


@app.command("scan-queue")
def scan_queue(config: Optional[Path] = typer.Option(None)) -> None:
    """List fresh, eligible-tier jobs queued by scans that are not handled yet."""
    from job_agent.discovery import pending_queue
    cfg = _cfg(config)
    for q in pending_queue(Repo(cfg.path(cfg.paths.db))):
        typer.echo(f"{q['tier']} {q['bucket']:6} {q['job_id']} {q['country']} {q['employer']} - {q['title']}")


@app.command("import-newgrad")
def import_newgrad(file: Path = typer.Option(..., "--file", help="CSV you downloaded from the newgrad-jobs view"),
                   config: Optional[Path] = typer.Option(None)) -> None:
    """Import a newgrad-jobs.com CSV export. Rows are verified against official pages before selection."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    jobs, notes = load_newgrad_csv(file)
    res = process_batch(jobs, cfg, repo, _reg(cfg))
    typer.echo(json.dumps({"read": len(jobs), "new": len(res.new), "duplicates": len(res.duplicates),
                           "already_applied": len(res.already_applied), "rejected": len(res.rejected),
                           "notes": notes}, indent=1))


@app.command("import-leads")
def import_leads(file: Path = typer.Option(..., "--file", help="CSV in the templates/manual_import_template.csv "
                                                                  "format (title, company, location, apply link, ...)"),
                 source: str = typer.Option(..., help="where the rows came from, e.g. japan_dev, tokyodev, linkedin"),
                 country: str = typer.Option("US", help="country for rows whose location does not resolve"),
                 config: Optional[Path] = typer.Option(None)) -> None:
    """Manual import for sites without permitted automated access. Rows are leads: each one is verified against
    the employer's official ATS/careers page (and its official JD fetched) before it can be selected."""
    import re as _re
    if not _re.fullmatch(r"[a-z0-9_]{2,32}", source):
        raise typer.BadParameter("--source must be a short lowercase id such as japan_dev")
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    jobs, notes = load_newgrad_csv(file, source=f"manual:{source}", default_country=country.upper())
    res = process_batch(jobs, cfg, repo, _reg(cfg))
    agg = sum(1 for j in jobs if any(h in (j.source_url or "") for h in aggregator_hosts(cfg)))
    typer.echo(json.dumps({"read": len(jobs), "new": len(res.new), "duplicates": len(res.duplicates),
                           "already_applied": len(res.already_applied), "rejected": len(res.rejected),
                           "aggregator_links_needing_official_url": agg, "notes": notes}, indent=1))


@app.command()
def rescore(config: Optional[Path] = typer.Option(None)) -> None:
    """Re-apply the current eligibility/ranking rules to stored jobs (offline; no model calls)."""
    cfg = _cfg(config)
    repo, reg = Repo(cfg.path(cfg.paths.db)), _reg(cfg)
    counts = reclassify_stored(repo, cfg, reg)
    typer.echo(" ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "no stored jobs")


def verifier_for(cfg, http=None) -> OfficialVerifier:
    return OfficialVerifier(http or make_http(cfg), aggregator_hosts(cfg), employer_domains(cfg))


@app.command()
def verify(job_id: list[str] = typer.Option([], help="job ids (default: today's active applications)"),
           config: Optional[Path] = typer.Option(None)) -> None:
    """Check each job against its official ATS/employer page (OPEN / CLOSED / UNVERIFIED)."""
    cfg = _cfg(config)
    repo, reg = Repo(cfg.path(cfg.paths.db)), _reg(cfg)
    ids = job_id or [r[0] for r in repo.conn.execute(
        "SELECT job_id FROM applications WHERE status IN ('SELECTED','RESUME_READY','FORM_READY','APPROVED')")]
    is_open = make_is_open(verifier_for(cfg), repo, enrich=lambda j, jd: reclassify_with_jd(repo, cfg, reg, j, jd))
    for jid in ids:
        row = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if row is None:
            typer.echo(f"{jid}: unknown")
            continue
        typer.echo(f"{jid} {is_open(dict(row)):10} {row['employer'][:24]:24} {row['title'][:44]}")


@app.command("select-job")
def select_job(job_id: str = typer.Option(...), config: Optional[Path] = typer.Option(None)) -> None:
    """Select one specific job into today's pipeline (e.g. a pilot), with the same gates as the controller:
    official verification + official JD, eligible status, not already applied, and a free slot today."""
    from job_agent.jobstore import JobStore
    from job_agent.replenish import ReplenishmentController, DayPlan, la_day as _la_day
    from job_agent.tracker import Tracker
    cfg = _cfg(config)
    repo, reg = Repo(cfg.path(cfg.paths.db)), _reg(cfg)
    row = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        typer.echo(f"{job_id}: unknown job")
        raise typer.Exit(1)
    is_open = make_is_open(verifier_for(cfg), repo, enrich=lambda j, jd: reclassify_with_jd(repo, cfg, reg, j, jd))
    state = is_open(dict(row))
    row = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    why = None
    if state != "OPEN":
        why = f"verification {state}"
    elif row["status"] not in ("ELIGIBLE", "REVIEW") or not row["tier"]:
        why = f"job is {row['status']} after official-JD classification"
    elif JobStore(repo).already_applied_row(job_id):
        why = "already applied (history)"
    if why:
        typer.echo(f"NOT SELECTED {job_id}: {why}")
        raise typer.Exit(1)
    now = datetime.now(timezone.utc)
    day = _la_day(now, cfg.search.timezone)
    ctl = ReplenishmentController(cfg, repo, reg, [])
    s = cfg.search
    us_t = round(s.target_daily_applications * s.us_target_share)
    plan = DayPlan(day=day, target=s.target_daily_applications,
                   pool_targets={"US": us_t, "INTL": s.target_daily_applications - us_t})
    pool = "US" if row["country"] == "US" else "INTL"
    if ctl._needs(day, plan)[pool] <= 0:
        typer.echo(f"NOT SELECTED {job_id}: no free {pool} slot today (target {plan.pool_targets[pool]})")
        raise typer.Exit(1)
    if not Tracker(repo).select(job_id, day, pool, row["tier"]):
        typer.echo(f"NOT SELECTED {job_id}: already has an application row")
        raise typer.Exit(1)
    typer.echo(json.dumps({"selected": job_id, "day": day, "pool": pool, "tier": row["tier"],
                           "employer": row["employer"], "title": row["title"]}))

"""Phase 2 CLI: ingest, import-history, rank, plan (replenishment dry run), evidence-refresh. Never submits."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer

from job_agent.cli import app
from job_agent.config import load_config
from job_agent.db import Repo
from job_agent.evidence.github import GitHubEvidence, repos_from_facts
from job_agent.facts import FactRegistry
from job_agent.ingest import load_history_csv, load_jobs
from job_agent.jobstore import JobStore
from job_agent.pipeline import process_batch, ranked
from job_agent.replenish import ReplenishmentController, StaticSource
from job_agent.report import export_ranked_csv, render_markdown


def _ctx(config: Optional[Path]):
    # A config at <root>/config/preferences.yaml makes <root> the data root (tests, alternate profiles).
    cfg = load_config(config, root=config.resolve().parent.parent if config else None)
    facts = cfg.path(cfg.paths.facts)
    reg = FactRegistry.load(facts) if facts.is_file() else None
    return cfg, Repo(cfg.path(cfg.paths.db)), reg


@app.command()
def ingest(file: Path = typer.Option(..., "--file", help="JSON or CSV of jobs (manual import)"),
           config: Optional[Path] = typer.Option(None)) -> None:
    """Import, normalize, dedupe and classify jobs (deterministic, no model calls)."""
    cfg, repo, reg = _ctx(config)
    jobs, errors = load_jobs(file)
    res = process_batch(jobs, cfg, repo, reg)
    typer.echo(json.dumps({"read": len(jobs), "invalid": errors, "new": len(res.new), "updated": len(res.updated),
                           "duplicates": res.duplicates, "already_applied": res.already_applied,
                           "rejected": res.rejected, "closed": res.closed, "fuzzy_duplicate_hints": res.fuzzy_hints},
                          indent=1, ensure_ascii=False))


@app.command("import-history")
def import_history(file: Path = typer.Option(..., "--file", help="CSV: employer,title,requisition_id,url,applied_on"),
                   config: Optional[Path] = typer.Option(None)) -> None:
    """Import previously submitted applications so they are never applied to again."""
    _, repo, _ = _ctx(config)
    typer.echo(f"imported {JobStore(repo).import_history(load_history_csv(file))} history rows")


@app.command()
def rank(pool: Optional[str] = typer.Option(None, help="US or INTL"), limit: int = typer.Option(30),
         csv_out: Optional[Path] = typer.Option(None, "--csv"), config: Optional[Path] = typer.Option(None)) -> None:
    """Show eligible/review jobs ordered by (tier, fit, freshness, id)."""
    _, repo, _ = _ctx(config)
    rows = ranked(repo, pool)
    for r in rows[:limit]:
        flag = " REVIEW" if r["needs_review"] else ""
        typer.echo(f"{r['tier']} {r['fit_score']:5.1f} {r['pool']:4} {r['country']} {r['id']} "
                   f"{r['employer'][:24]:24} {r['title'][:44]}{flag}")
    if csv_out:
        export_ranked_csv(rows, csv_out)
        typer.echo(f"wrote {csv_out}")


@app.command()
def plan(jobs_file: Optional[Path] = typer.Option(None, help="treat this file as a paginated manual source"),
         page_size: int = typer.Option(10), config: Optional[Path] = typer.Option(None),
         write_report: bool = typer.Option(True)) -> None:
    """Run the daily replenishment controller (selects jobs into today's pipeline; never submits)."""
    cfg, repo, reg = _ctx(config)
    sources = []
    if jobs_file:
        jobs, _ = load_jobs(jobs_file)
        sources.append(StaticSource("manual_file", jobs, page_size))
    dp = ReplenishmentController(cfg, repo, reg, sources).run()
    md = render_markdown(dp, repo)
    typer.echo(md)
    if write_report:
        out = cfg.path("reports") / f"{dp.day}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
        typer.echo(f"wrote {out}")


@app.command("evidence-refresh")
def evidence_refresh(config: Optional[Path] = typer.Option(None),
                     only: Optional[str] = typer.Option(None, help="fact id to refresh")) -> None:
    """Incrementally cache read-only GitHub evidence for projects in facts.yaml (keyed by commit SHA)."""
    cfg, _, reg = _ctx(config)
    if reg is None:
        raise typer.BadParameter("profile/facts.yaml missing: run facts-seed first")
    ev = GitHubEvidence(cfg.path("evidence_cache"))
    for fid, url in repos_from_facts(reg):
        if only and fid != only:
            continue
        r = ev.refresh(url, fid)
        typer.echo(f"{r.status:12} {fid:40} {(r.sha or '-')[:12]} {r.message}")
    typer.echo(f"gh api calls: {ev.calls}")
    from job_agent.evidence.github import project_index
    idx = project_index(reg, ev)
    out = cfg.path("evidence_cache") / "summary.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(idx, indent=1, ensure_ascii=False), encoding="utf-8")
    for e in idx:
        if e["evidence"] != "cached":
            typer.echo(f"{e['evidence']:14} {e['fact_id']:40} ({e['fact_status']})")
    typer.echo(f"wrote {out}")


@app.command("freshness-audit")
def freshness_audit(apply: bool = typer.Option(False, help="move failing jobs out of the active queue (backup first)"),
                    config: Optional[Path] = typer.Option(None)) -> None:
    """Strict 24 h audit of every not-yet-submitted application (stated ATS publication time only). Dry run by
    default. --apply backs up the DB, then withdraws stale/undated jobs from the queue (rows, resumes and history
    kept; submitted and confirmed applications are never touched)."""
    from datetime import datetime, timezone
    from job_agent.recovery import backup_db
    from job_agent.replenish import audit_queue, la_day
    cfg, repo = _ctx(config)[:2]
    if apply:
        db = cfg.path(cfg.paths.db)
        typer.echo(f"backup: {backup_db(db, db.parent / 'backups', 'pre-freshness-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))}")
    items = audit_queue(repo, apply=apply)
    for i in items:
        age = "unknown" if i["age_hours"] is None else f"{i['age_hours']:.1f}h"
        typer.echo(f"{i['action'][:8]:8} {i['job_id']} {i['status']:12} {i['bucket']:7} {age:>9} "
                   f"{i['source']:28} {i['employer']} - {i['title']}")
    keep = sum(i["action"] == "keep" for i in items)
    typer.echo(f"{len(items)} queued: {keep} fresh, {len(items) - keep} "
               + ("moved out of the queue" if apply else "would leave the queue (dry run; --apply to do it)"))

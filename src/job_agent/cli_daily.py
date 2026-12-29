"""Unified daily command (`daily`, also START.bat) and the ranked shortlist. Never submits anything.

daily = recover -> discover (+ official-board lookups) -> mail check (only if authorized) -> run-day (replenish to
the 30-confirmed target, ~60/40 US/international, Codex resumes within the daily budget, packages) -> daily report
draft -> next human actions. Each step's failure is reported and the remaining steps still run where safe.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer

from job_agent.cli import app
from job_agent.cli_apply import _cfg
from job_agent.db import Repo
from job_agent.pipeline import _grad_year
from job_agent.replenish import la_day


@app.command()
def shortlist(limit: int = typer.Option(40),
              pilot: int = typer.Option(0, help="also pick N candidates for the next pilot: freshest first (posted "
                                                "within 1 h, then 24 h), about 60% US / 40% international"),
              config: Optional[Path] = typer.Option(None)) -> None:
    """Ranked 2027 new-grad shortlist from stored jobs (reports/<day>/shortlist.md). No network, no model calls."""
    from job_agent.shortlist import build_shortlist, pilot_exclusions, pilot_markdown, pilot_pick, shortlist_markdown
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    s = build_shortlist(cfg, repo, limit=limit, grad_year=_grad_year(cfg))
    day = la_day(datetime.now(timezone.utc), cfg.search.timezone)
    out = cfg.path(f"reports/{day}/shortlist.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(shortlist_markdown(s), encoding="utf-8")
    out.with_suffix(".json").write_text(json.dumps(s, indent=1, ensure_ascii=False), encoding="utf-8")
    typer.echo(shortlist_markdown(s))
    typer.echo(f"written: {out}")
    if pilot:
        excl = pilot_exclusions(repo, s)
        picks = pilot_pick(s, pilot, cfg.search.us_target_share, excl)
        names = {x["job_id"]: f"{x['employer']} - {x['title']}" for x in s["official"]}
        top = {j: w for j, w in excl.items() if j in {x["job_id"] for x in s["official"][:25]}}
        pm = out.with_name("pilot_candidates.md")
        pm.write_text(pilot_markdown(picks, s["generated_at"], top, names), encoding="utf-8")
        pm.with_suffix(".json").write_text(json.dumps({"generated_at": s["generated_at"], "jobs": picks}, indent=1,
                                                      ensure_ascii=False), encoding="utf-8")
        typer.echo(pilot_markdown(picks, s["generated_at"], top, names))
        typer.echo(f"written: {pm}")


@app.command()
def daily(resumes: bool = typer.Option(True, "--resumes/--no-resumes",
                                       help="generate tailored resumes + packages for selected jobs (uses Codex "
                                            "within the daily budget)"),
          prefill: bool = typer.Option(False, help="also prefill forms in the browser (still never submits)"),
          max_engine_calls: int = typer.Option(0, help="override the configured daily Codex budget (0 = config)"),
          config: Optional[Path] = typer.Option(None)) -> None:
    """One complete daily run. Nothing is ever submitted; the queue lists what needs you."""
    from job_agent.board_probe import BoardProbe
    from job_agent.cli_day import run_day
    from job_agent.cli_discover import _reg
    from job_agent.discovery import pending_queue, run_discovery
    from job_agent.mail.notify import deliver
    from job_agent.mail.report import build_daily_report, save_and_queue
    from job_agent.recovery import recover
    from job_agent.sources.registry import make_http
    cfg = _cfg(config)
    repo, reg = Repo(cfg.path(cfg.paths.db)), _reg(cfg)
    now = datetime.now(timezone.utc)
    day = la_day(now, cfg.search.timezone)
    summary: dict = {"day": day}

    typer.echo("== 1/6 recover (integrity check, stale submissions, backup)")
    r = recover(repo, cfg.path(cfg.paths.db), cfg.path("data/backups"), day,
                packages_root=cfg.path(cfg.paths.runs) / "packages")
    summary["recover"] = {k: v for k, v in r.__dict__.items() if not isinstance(v, list) or v}

    typer.echo("== 2/6 discover (permitted sources only, read-only, cached per day)")
    http = make_http(cfg)
    rep = run_discovery(cfg, repo, reg, http, now)
    pr = BoardProbe(cfg, repo, http, reg, max_employers=cfg.discovery.probe_max_employers).run(now)
    summary["discover"] = {**rep.totals(), "stopped": [s.source_id for s in rep.sources if s.status == "stopped"],
                           "boards_found": pr.boards_found, "http_requests": http.requests}
    typer.echo(json.dumps(summary["discover"]))

    typer.echo("== 3/6 mail (read-only; only if you authorized it)")
    if cfg.mail.enabled:
        from job_agent.mail.gmail import MailAuthError
        from job_agent.mail.monitor import check_gmail
        try:
            res = check_gmail(cfg, repo)
            summary["mail"] = {"confirmed": res.confirmed, "invitations": len(res.invitations),
                               "needs_review": len(res.needs_review)}
        except MailAuthError as exc:
            summary["mail"] = f"FAILED: {exc}"
    else:
        summary["mail"] = "disabled (not authorized yet)"
    typer.echo(str(summary["mail"]))

    typer.echo("== 4/6 replenish to target, resumes, packages (never submits)")
    budget = cfg.execution.engine_budget(max_engine_calls)
    if resumes and budget <= 0:
        typer.echo("resume step paused: no Codex budget configured")
    run_day(feeds=True, jobs_file=[], newgrad_csv=[], verify_urls=True, prefill=prefill, headless=None,
            engine="", max_engine_calls=budget if resumes else 0, max_cycles=3, resumes=resumes,
            allow_host=[], config=config)

    typer.echo("== 5/6 daily report (local draft unless sending is authorized)")
    path, _ = save_and_queue(cfg, repo, build_daily_report(cfg, repo, day))
    summary["report"] = path
    summary["outbox"] = deliver(cfg, repo, None)

    typer.echo("== 6/6 what needs you")
    q = pending_queue(repo)
    summary["fresh_jobs_in_scan_queue"] = len(q)
    summary["next"] = [f"Review reports/{day}/queue.json and report.md",
                       "For each package: `apply --job-id ID --headed` -> review -> `approve` -> you submit",
                       "After submitting: `record --job-id ID --status confirmed --ref <confirmation>` "
                       "(or let the mail check confirm it once Gmail is authorized)"]
    typer.echo(json.dumps(summary, indent=1, ensure_ascii=False, default=str))

"""Phase 5-6 CLI: run-day (daily orchestration, never submits), recover, backup, restore."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer

from job_agent.cli import app
from job_agent.cli_apply import _cfg, _session, answers_for
from job_agent.cli_discover import _reg, verifier_for
from job_agent.db import Repo
from job_agent.ingest import load_jobs
from job_agent.orchestrate import DailyOrchestrator
from job_agent.pipeline import reclassify_with_jd
from job_agent.recovery import backup_db, dry_run_selections, recover, reset_dry_run, restore_db
from job_agent.replenish import StaticSource, la_day
from job_agent.sources.newgrad_csv import load_newgrad_csv
from job_agent.sources.registry import build_feed_sources, make_http
from job_agent.verify import make_is_open


ENGINES = ("deterministic", "codex")


def build_resume_pipeline(cfg, repo, reg, engine_name: str, max_engine_calls: int):
    from job_agent.engines.codex import CodexEngine
    from job_agent.engines.deterministic import DeterministicEngine
    from job_agent.pdf.backends import select_backend
    from job_agent.resume import ResumePipeline
    from job_agent.validate.pdf import fingerprint
    if reg is None or not cfg.path(cfg.paths.template).is_file():
        return None, "facts.yaml or templates/master.tex missing (run facts-seed)"
    if engine_name not in ENGINES:
        return None, f"unknown resume engine {engine_name!r}; use one of {', '.join(ENGINES)}"
    if engine_name == "codex":
        budget = cfg.execution.engine_budget(max_engine_calls)
        used = repo.engine_calls_today("codex", cfg.search.timezone)
        if budget - used <= 0:
            return None, f"codex budget exhausted for today ({used}/{budget} calls used; pass --max-engine-calls N)"
        eng = CodexEngine(timeout_s=cfg.execution.engine_timeout_s, model=cfg.execution.codex_model, max_calls=budget - used)
    else:
        eng = DeterministicEngine()             # explicit offline choice: verbatim facts, NOT tailored wording
    fp_path = cfg.path(cfg.pdf.baseline_fingerprint)
    fp = json.loads(fp_path.read_text(encoding="utf-8")) if fp_path.is_file() else (
        fingerprint(cfg.path(cfg.pdf.baseline_pdf)) if cfg.path(cfg.pdf.baseline_pdf).is_file() else None)
    backend = select_backend(cfg.pdf.backend, cfg.pdf.latex_bin_dir, cfg.pdf.compile_timeout_s)
    return ResumePipeline(cfg, repo, eng, backend, reg, fp), ""


@app.command("run-day")
def run_day(feeds: bool = typer.Option(True, "--feeds/--no-feeds", help="read permitted official ATS feeds"),
            jobs_file: list[Path] = typer.Option([], help="manual JSON/CSV import (paginated source)"),
            newgrad_csv: list[Path] = typer.Option([], help="newgrad-jobs CSV export(s)"),
            verify_urls: bool = typer.Option(True, "--verify/--skip-verify",
                                             help="official-URL verification (skip only for offline dry-runs)"),
            prefill: bool = typer.Option(False, help="also open each form in the browser and prefill it"),
            headless: Optional[bool] = typer.Option(None, "--headless/--headed"),
            engine: str = typer.Option("", help="codex (default) | deterministic (explicit offline dry run, NOT "
                                                "tailored)"),
            max_engine_calls: int = typer.Option(0), max_cycles: int = typer.Option(3),
            resumes: bool = typer.Option(True, "--resumes/--no-resumes", help="skip resume generation entirely"),
            allow_host: list[str] = typer.Option([], help="extra allowed host (local tests only)"),
            fresh_slot: bool = typer.Option(False, "--fresh-slot", help="re-fetch boards for the current scan slot "
                                            "(new postings since today's cached lists; same rate limits)"),
            config: Optional[Path] = typer.Option(None)) -> None:
    """One daily cycle: recover, replenish to 30 (verified), resumes, packages, optional prefill, queue + report.
    Never submits; the queue lists your next actions (approve, submit-assist, record)."""
    cfg = _cfg(config)
    from job_agent.engines.select import EngineChoiceError, engine_name as _engine_name
    try:
        engine_name = _engine_name(cfg.execution.resume_engine, engine)
    except EngineChoiceError as exc:
        raise typer.BadParameter(str(exc))
    from job_agent.ats.engine import loopback_only
    try:
        allow_host = loopback_only(allow_host)
    except ValueError as exc:
        raise typer.BadParameter(str(exc))
    if engine_name not in ENGINES:
        raise typer.BadParameter(f"unknown resume engine {engine_name!r}; use one of {', '.join(ENGINES)}")
    repo, reg = Repo(cfg.path(cfg.paths.db)), _reg(cfg)
    http = make_http(cfg)
    sources = []
    if feeds:
        s, skipped = build_feed_sources(cfg, http)
        sources += s
        for x in skipped:
            typer.echo(f"skipped source {x}")
        if fresh_slot:
            from job_agent.discovery import slot_of
            slot = slot_of(datetime.now(timezone.utc), cfg)
            for src in s:
                if hasattr(src, "cache_slot"):
                    src.cache_slot = slot
    for f in jobs_file:
        jobs, errs = load_jobs(f)
        sources.append(StaticSource(f"manual:{f.name}", jobs, 25))
        for e in errs:
            typer.echo(f"{f.name}: {e}")
    for f in newgrad_csv:
        jobs, notes = load_newgrad_csv(f)
        sources.append(StaticSource(f"newgrad:{f.name}", jobs, 25))
        for n in notes:
            typer.echo(f"{f.name}: {n}")
    is_open = make_is_open(verifier_for(cfg, http), repo,
                           enrich=lambda j, jd: reclassify_with_jd(repo, cfg, reg, j, jd)) if verify_urls else None
    pipe, why = build_resume_pipeline(cfg, repo, reg, engine_name, max_engine_calls) if resumes else \
        (None, "skipped (--no-resumes)")
    if pipe is None:
        typer.echo(f"resume step PAUSED (no untailored fallback): {why}")
    elif engine_name == "deterministic":
        typer.echo("WARNING: --engine deterministic: offline dry run, resumes are NOT tailored and cannot be "
                   "approved without --allow-untailored")
    answers = answers_for(cfg)

    if feeds:                                         # leads first, so this pass can match/verify them
        if cfg.discovery.alert_ingest:
            from job_agent.mail.job_alerts import ingest_alerts
            typer.echo(f"job alerts: {ingest_alerts(cfg, repo, reg, lookback_days=cfg.discovery.alert_lookback_days)}")
        if cfg.discovery.lead_enrich_max > 0:
            from job_agent.lead_enrich import enrich_japan_dev
            try:
                typer.echo(f"japan_dev leads: {enrich_japan_dev(cfg, repo, http, cfg.discovery.lead_enrich_max, reg=reg)}")
            except Exception as exc:                  # noqa: BLE001 - enrichment never blocks the pass
                typer.echo(f"japan_dev leads: skipped ({exc})")

    def go(factory):
        orch = DailyOrchestrator(cfg, repo, reg, sources, is_open, pipe, answers, prefill_engine_factory=factory,
                                 extra_hosts=allow_host, max_cycles=max_cycles)
        return orch.run()

    from job_agent import resources
    from job_agent.memwatch import PeakSampler
    mem = PeakSampler(interval=1.0).__enter__()
    try:
        if prefill:                                   # sequential: one browser for all prefills of this run
            from job_agent.ats.engine import ApplicationEngine
            with _session(cfg, headless) as sess:
                out = go(lambda d: ApplicationEngine(sess, answers, d, cfg.browser.max_step_retries,
                                                     cfg.browser.screenshot_each_step))
        else:
            out = go(None)
    except (resources.ResourcePaused, resources.LockBusy) as exc:
        # nothing half-done is lost: every step is recorded as it completes, and re-running resumes from there
        typer.echo(f"PAUSED: {exc}")
        raise typer.Exit(3)
    finally:
        mem.__exit__(None, None, None)
    if fresh_slot:                                    # each slot is a full board snapshot: keep only the newest
        from job_agent.discovery import _prune_slot_caches
        _prune_slot_caches(cfg, cfg.discovery.keep_slot_caches)
    try:
        from job_agent.storage import auto_cleanup
        cleaned = auto_cleanup(cfg, repo)
    except Exception as exc:                          # noqa: BLE001 - housekeeping never fails the run
        cleaned = {"error": str(exc)[:200]}
    try:
        repo.event("run_day", "memory", message=json.dumps(mem.as_dict()))
    except Exception:                                 # noqa: BLE001 - reporting only
        pass
    p = out.plan
    typer.echo(json.dumps({
        "day": out.day, "cycles": out.cycles, "target": p.target if p else None,
        "confirmed": p.confirmed_total if p else 0, "remaining": p.remaining if p else None,
        "selected_this_run": {k: len(v) for k, v in p.selected_now.items()} if p else {},
        "gap": p.gap if p else {}, "resumes": out.resumes, "packages": len(out.packages), "prefill": out.prefill,
        "blockers": out.blockers + (p.blockers if p else []), "http_requests": http.requests,
        "memory": mem.as_dict(), "cleanup": cleaned, "queue": str(out.queue_path), "report": str(out.report_path)}, indent=1))


@app.command("recover")
def recover_cmd(config: Optional[Path] = typer.Option(None)) -> None:
    """Integrity check, stale SUBMITTED -> SUBMISSION_UNKNOWN, missing PDFs flagged, daily backup."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    r = recover(repo, cfg.path(cfg.paths.db), cfg.path("data/backups"), la_day(datetime.now(timezone.utc)),
                packages_root=cfg.path(cfg.paths.runs) / "packages")
    typer.echo(json.dumps(r.__dict__, indent=1))


def engine_blocked_jobs(repo) -> list[str]:
    """BLOCKED applications whose latest resume failure was the engine itself (not content or validation)."""
    from job_agent.orchestrate import ENGINE_FAILURE_CODES
    out = []
    for r in repo.conn.execute("SELECT job_id, error_code FROM applications WHERE status='BLOCKED' AND "
                               "error_code IN ('RESUME_BLOCKED','ENGINE_FAILED_REPEATEDLY')").fetchall():
        ev = repo.conn.execute("SELECT outcome, redacted_message FROM events WHERE job_id=? AND stage='resume' "
                               "ORDER BY id DESC LIMIT 1", (r["job_id"],)).fetchone()
        msg = (ev["redacted_message"] or "") if ev else ""
        if r["error_code"] == "ENGINE_FAILED_REPEATEDLY" or any(c in msg for c in ENGINE_FAILURE_CODES):
            out.append(r["job_id"])
    return out


@app.command("retry-blocked")
def retry_blocked(job_id: list[str] = typer.Option([], help="job ids (default: every job blocked by an engine "
                                                            "failure)"),
                  dry_run: bool = typer.Option(False, help="list the jobs only"),
                  config: Optional[Path] = typer.Option(None)) -> None:
    """Put jobs whose resume failed because of the ENGINE (model unavailable, CLI error, timeout) back in the
    queue and prepare them now: resume (reused or generated) + package only. No discovery, no new selection,
    nothing submitted. Jobs blocked for content/validation reasons are never touched."""
    from job_agent import resources
    from job_agent.tracker import Tracker
    cfg = _cfg(config)
    repo, reg = Repo(cfg.path(cfg.paths.db)), _reg(cfg)
    eligible = set(engine_blocked_jobs(repo))
    ids = [j for j in (job_id or sorted(eligible)) if j in eligible]
    skipped = [j for j in job_id if j not in eligible]
    for j in skipped:
        typer.echo(f"{j}: not blocked by an engine failure (left unchanged)")
    typer.echo(f"{len(ids)} engine-blocked job(s)")
    if dry_run or not ids:
        for j in ids:
            typer.echo(f"  {j}")
        return
    pipe, why = build_resume_pipeline(cfg, repo, reg, "codex", 0)
    if pipe is None:
        typer.echo(f"resume step PAUSED: {why}")
        raise typer.Exit(1)
    t = Tracker(repo)
    for j in ids:
        t.move(j, "SELECTED", error_code="ENGINE_RETRY:0", expect="BLOCKED")
    orch = DailyOrchestrator(cfg, repo, reg, [], None, pipe, answers_for(cfg))
    from job_agent.orchestrate import DayRun
    run = DayRun(day=la_day(datetime.now(timezone.utc)))
    try:
        with resources.ResourceManager(cfg).phase("resume_preparation"):
            for j in ids:
                step = orch._prepare_one(j, run)
                st = repo.conn.execute("SELECT status, error_code FROM applications WHERE job_id=?", (j,)).fetchone()
                typer.echo(f"{j}: {step} -> {st['status']}{' (' + st['error_code'] + ')' if st['error_code'] else ''}")
    except (resources.ResourcePaused, resources.LockBusy) as exc:
        typer.echo(f"PAUSED: {exc} (jobs not yet prepared stay SELECTED; the next run-day prepares them)")
        raise typer.Exit(3)
    typer.echo(json.dumps({"resumes": run.resumes, "packages": len(run.packages), "engine_down": run.engine_down,
                           "still_waiting": run.engine_retry, "blocked": run.resume_blocked}, indent=1))


@app.command()
def backup(config: Optional[Path] = typer.Option(None)) -> None:
    """Write data/backups/jobs-<day>.sqlite3 (SQLite online backup)."""
    cfg = _cfg(config)
    typer.echo(backup_db(cfg.path(cfg.paths.db), cfg.path("data/backups"), la_day(datetime.now(timezone.utc))))


@app.command()
def restore(file: Path = typer.Option(..., "--file"), yes: bool = typer.Option(False, "--yes"),
            config: Optional[Path] = typer.Option(None)) -> None:
    """Restore the DB from a backup (the current DB is saved first as backups/jobs-before-restore.sqlite3)."""
    if not yes:
        typer.echo("refusing without --yes (this replaces data/jobs.sqlite3; a copy is kept first)")
        raise typer.Exit(1)
    cfg = _cfg(config)
    typer.echo(restore_db(file, cfg.path(cfg.paths.db)))


@app.command("reset-dry-run")
def reset_dry_run_cmd(yes: bool = typer.Option(False, "--yes"), config: Optional[Path] = typer.Option(None)) -> None:
    """Release selections that were only offline dry runs (deterministic resume, never approved or submitted),
    so they stop occupying today's slots. Backs up the DB first. Real applications are never touched."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    ids = dry_run_selections(repo, cfg.path(cfg.paths.runs) / "packages")
    if not yes:
        typer.echo(f"{len(ids)} dry-run selection(s) would be released; re-run with --yes (a DB backup is made first)")
        raise typer.Exit(1)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    b = backup_db(cfg.path(cfg.paths.db), cfg.path("data/backups"), la_day(datetime.now(timezone.utc)))
    done = reset_dry_run(repo, cfg.path(cfg.paths.runs) / "packages", stamp)
    typer.echo(json.dumps({"released": len(done), "backup": str(b), "archive": f"packages/_dry_run_archive/{stamp}"}))

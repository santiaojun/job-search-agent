"""Phase 1 CLI commands: facts-seed, baseline, resume."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
import yaml

from job_agent.cli import app
from job_agent.config import AppConfig, load_config
from job_agent.db import Repo
from job_agent.engines.codex import CodexEngine
from job_agent.engines.deterministic import DeterministicEngine
from job_agent.engines.manual import ManualEngine
from job_agent.facts import FactRegistry, merge_preserving_user_edits, seed_registry
from job_agent.models import Fact, JobInput
from job_agent.pdf.backends import LocalPdflatex, select_backend
from job_agent.resume import ResumePipeline
from job_agent.validate.pdf import fingerprint, save_fingerprint, validate_pdf


def _cfg(config: Optional[Path]) -> AppConfig:
    from job_agent import resources
    cfg = load_config(config, root=config.resolve().parent.parent if config else None)
    resources.configure(cfg)
    return cfg


@app.command("facts-seed")
def facts_seed(config: Optional[Path] = typer.Option(None),
               candidates: Optional[Path] = typer.Option(None, help="YAML list of candidate facts (status=candidate)")
               ) -> None:
    """Build profile/facts.yaml from the approved master template (keeps user decisions on re-seed)."""
    cfg = _cfg(config)
    tpl_text = cfg.path(cfg.paths.template).read_text(encoding="utf-8")
    cand_path = candidates or cfg.path("profile/candidates.yaml")
    cands = []
    if cand_path.is_file():
        for raw in yaml.safe_load(cand_path.read_text(encoding="utf-8")) or []:
            f = Fact.model_validate(raw)
            if f.status != "candidate":
                raise typer.BadParameter(f"{f.id}: candidates file may only contain status=candidate")
            cands.append(f)
    new = seed_registry(tpl_text, cands)
    facts_path = cfg.path(cfg.paths.facts)
    old = FactRegistry.load(facts_path) if facts_path.is_file() else None
    reg = merge_preserving_user_edits(new, old)
    reg.save(facts_path)
    by = {}
    for f in reg.all():
        by[f.status] = by.get(f.status, 0) + 1
    typer.echo(f"wrote {facts_path} ({len(reg.all())} facts: {by})")


@app.command("baseline")
def baseline(config: Optional[Path] = typer.Option(None),
             check_local: bool = typer.Option(False, help="compile master locally and compare every line")) -> None:
    """Fingerprint the Overleaf baseline PDF; optionally verify the local LaTeX backend reproduces it."""
    cfg = _cfg(config)
    fp = save_fingerprint(cfg.path(cfg.pdf.baseline_pdf), cfg.path(cfg.pdf.baseline_fingerprint))
    typer.echo(f"baseline: {fp['pages']} page, {fp['page_size']}, {len(fp['fonts'])} fonts, "
               f"{len(fp['locked_lines'])} locked lines, producer {fp['producer']}")
    if check_local:
        be = LocalPdflatex(cfg.pdf.latex_bin_dir, cfg.pdf.compile_timeout_s)
        out = cfg.path("baseline/local_check")
        res = be.compile(cfg.path(cfg.paths.template).read_text(encoding="utf-8"), out)
        if not res.ok:
            typer.echo(f"local compile failed: {res.error_code} {res.message}")
            raise typer.Exit(2)
        base_links = _all_links(cfg.path(cfg.pdf.baseline_pdf))
        rep = validate_pdf(res.pdf_path, fp, base_links, overfull_pt=res.overfull_pt,
                           tol=0.01, compare_all_lines=True)
        (out / "report.json").write_text(rep.model_dump_json(indent=1), encoding="utf-8")
        typer.echo(f"local vs baseline: {'MATCH' if rep.ok else 'MISMATCH'} {rep.metrics} "
                   f"{[i.code for i in rep.issues]}")
        if not rep.ok:
            raise typer.Exit(1)


def _all_links(pdf: Path) -> list[str]:
    import pymupdf
    return [lk.get("uri") for lk in pymupdf.open(pdf)[0].get_links() if lk.get("uri")]


@app.command("resume")
def resume_cmd(jobs_file: Optional[Path] = typer.Option(None, help="JSON list of jobs (manual import format)"),
               source_id: Optional[str] = typer.Option(None, help="which job in the file"),
               job_id: Optional[str] = typer.Option(None, help="a job already in the store (instead of a file)"),
               engine: str = typer.Option("", help="codex (default) | manual | deterministic (explicit offline "
                                                   "dry run, NOT tailored)"),
               max_engine_calls: int = typer.Option(0, help="budget for paid/quota engine calls in this run"),
               response: Optional[Path] = typer.Option(None, help="manual engine: JSON response file"),
               force: bool = typer.Option(False, help="ignore cache; always create a new version"),
               config: Optional[Path] = typer.Option(None)) -> None:
    """Generate a tailored, validated one-page resume for one job. Never submits anything."""
    cfg = _cfg(config)
    from job_agent.engines.select import EngineChoiceError, engine_name as _engine_name
    from job_agent.jobstore import JobStore
    store_job_id = None
    if job_id:
        _repo = Repo(cfg.path(cfg.paths.db))
        row = JobStore(_repo).get(job_id)
        if row is None:
            raise typer.BadParameter(f"job {job_id!r} is not in the store")
        job, store_job_id = JobStore(_repo).to_input(row), job_id
        _repo.close()
    else:
        if not (jobs_file and source_id):
            raise typer.BadParameter("give --job-id, or --jobs-file with --source-id")
        jobs = [JobInput.model_validate(j) for j in json.loads(jobs_file.read_text(encoding="utf-8"))]
        job = next((j for j in jobs if j.source_id == source_id), None)
        if job is None:
            raise typer.BadParameter(f"source_id {source_id!r} not in {jobs_file}")
    try:
        name = _engine_name(cfg.execution.resume_engine, engine)
    except EngineChoiceError as exc:
        raise typer.BadParameter(str(exc))
    facts_path = cfg.path(cfg.paths.facts)
    if not facts_path.is_file():
        raise typer.BadParameter("profile/facts.yaml missing: run `facts-seed` first")
    reg = FactRegistry.load(facts_path)
    repo = Repo(cfg.path(cfg.paths.db))
    if name == "codex":
        budget = cfg.execution.engine_budget(max_engine_calls)
        left = budget - repo.engine_calls_today("codex", cfg.search.timezone)
        if left <= 0:
            typer.echo(f"BLOCKED: codex call budget for today is used up or 0 (budget {budget}); "
                       "pass --max-engine-calls N to allow at most N calls today")
            raise typer.Exit(3)
        eng = CodexEngine(timeout_s=cfg.execution.engine_timeout_s, model=cfg.execution.codex_model, max_calls=left)
    elif name == "manual":
        eng = ManualEngine(cfg.path("runs/manual_prompts") / source_id, response)
    elif name == "deterministic":
        eng = DeterministicEngine()
    else:
        raise typer.BadParameter(f"unknown engine {name!r}: deterministic | codex | manual")
    fp_path = cfg.path(cfg.pdf.baseline_fingerprint)
    fp = json.loads(fp_path.read_text(encoding="utf-8")) if fp_path.is_file() else (
        fingerprint(cfg.path(cfg.pdf.baseline_pdf)) if cfg.path(cfg.pdf.baseline_pdf).is_file() else None)
    backend = select_backend(cfg.pdf.backend, cfg.pdf.latex_bin_dir, cfg.pdf.compile_timeout_s)
    pipe = ResumePipeline(cfg, repo, eng, backend, reg, fp)
    res = pipe.run(job, force=force, job_id=store_job_id)
    typer.echo(json.dumps({"status": res.status, "job_id": res.job_id, "version": res.version,
                           "out_dir": str(res.out_dir) if res.out_dir else None,
                           "pdf": str(res.pdf_path) if res.pdf_path else None, "reasons": res.reasons}, indent=1))
    repo.close()
    if res.status not in ("PDF_VALIDATED", "CACHE_HIT"):
        raise typer.Exit(1)

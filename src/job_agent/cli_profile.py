"""CLI: application profile questionnaire, answer bank learning, evidence-grounded drafts.

Values are never printed (only keys, statuses and counts); profile files stay local and gitignored.
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
import yaml

from job_agent.cli import app
from job_agent.cli_apply import _cfg, answers_for
from job_agent.db import Repo
from job_agent.package import package_dir

PENDING = "profile/answer_bank.pending.yaml"


def _backup(cfg, p: Path) -> None:
    if p.is_file():
        d = cfg.path("profile/backups")
        d.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, d / f"{p.stem}.{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}{p.suffix}")


def _save_answers(cfg, data: dict) -> None:
    p = cfg.path("profile/answers.yaml")
    _backup(cfg, p)
    p.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=110), encoding="utf-8")


@app.command("profile-form")
def profile_form(config: Optional[Path] = typer.Option(None)) -> None:
    """Write APPLICATION_PROFILE.md: every answer an application may need, prefilled and marked confirmed/unknown."""
    from job_agent.profile_form import FILE_NAME, write
    cfg = _cfg(config)
    out = cfg.root / FILE_NAME
    _backup(cfg, out)
    tex = cfg.path("templates/master.tex")
    p = write(cfg.root, answers_for(cfg).data, tex.read_text(encoding="utf-8") if tex.is_file() else None)
    typer.echo(f"wrote {p}")


@app.command("profile-import")
def profile_import(dry_run: bool = typer.Option(False, "--dry-run"), config: Optional[Path] = typer.Option(None)):
    """Read your edits from APPLICATION_PROFILE.md into profile/answers.yaml (backup first; keys only printed)."""
    from job_agent.profile_form import FILE_NAME, import_profile
    cfg = _cfg(config)
    md = (cfg.root / FILE_NAME).read_text(encoding="utf-8")
    data, changes = import_profile(answers_for(cfg).data, md)
    for c in changes:
        typer.echo(f"  {c}")
    typer.echo(f"{len(changes)} change(s){' (dry run, nothing written)' if dry_run else ''}")
    if not dry_run and changes:
        _save_answers(cfg, data)


@app.command("bank-propose")
def bank_propose(job_id: str = typer.Option(...), config: Optional[Path] = typer.Option(None)) -> None:
    """Propose the recurring questions this job's form left for you, with EMPTY answers, for one-time answering."""
    from job_agent.answer_bank import load_bank, pending_from_review
    cfg = _cfg(config)
    pkg = package_dir(cfg, job_id)
    review = json.loads((pkg / "review.json").read_text(encoding="utf-8"))
    man = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    new = pending_from_review(review, man.get("employer"), load_bank(answers_for(cfg).data))
    p = cfg.path(PENDING)
    old = (yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else None) or []
    ids = {x.get("id") for x in old}
    old += [dict(x, confirm=False) for x in new if x["id"] not in ids]
    p.write_text("# Fill in `value`, set confirm: true, then run `bank-accept`. Unconfirmed entries are never used.\n"
                 + yaml.safe_dump(old, allow_unicode=True, sort_keys=False, width=110), encoding="utf-8")
    typer.echo(f"{len(new)} question(s) proposed -> {p}")


@app.command("bank-accept")
def bank_accept(config: Optional[Path] = typer.Option(None)) -> None:
    """Save the pending answers you filled in and confirmed into the answer bank."""
    from job_agent.answer_bank import accept_pending
    cfg = _cfg(config)
    p = cfg.path(PENDING)
    pend = (yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else None) or []
    data = answers_for(cfg).data
    added, skipped = accept_pending(data, pend)
    if added:
        _save_answers(cfg, data)
        rest = [x for x in pend if not (x.get("confirm") and x.get("value"))]
        p.write_text(yaml.safe_dump(rest, allow_unicode=True, sort_keys=False, width=110), encoding="utf-8")
    typer.echo(f"saved {added}, still pending {skipped}")


@app.command("draft-answers")
def draft_answers(job_id: str = typer.Option(...), max_engine_calls: int = typer.Option(0),
                  config: Optional[Path] = typer.Option(None)) -> None:
    """Codex drafts for this job's open questions with no approved answer (company-specific motivation etc.).
    Drafts are saved for your review in the package; nothing is typed into a form until `drafts-approve`."""
    from job_agent.drafts import Drafter, save_drafts
    from job_agent.engines.base import EngineError
    from job_agent.engines.codex import CodexEngine
    from job_agent.facts import FactRegistry
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    pkg = package_dir(cfg, job_id)
    from job_agent.form_preview import open_questions
    if not (pkg / "manifest.json").is_file():
        typer.echo(f"no package for {job_id}: run `prepare --job-id {job_id}` first")
        raise typer.Exit(2)
    man = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    qs, origin = open_questions(pkg)
    if not origin:
        typer.echo(f"no form questions known yet: run `form-preview --job-id {job_id}` (Greenhouse) or the review")
        raise typer.Exit(2)
    if not qs:
        typer.echo(f"no open free-text questions in this job's form ({origin})")
        return
    budget = cfg.execution.engine_budget(max_engine_calls)
    left = budget - repo.engine_calls_today("codex", cfg.search.timezone)
    if left <= 0:
        typer.echo("Codex budget for today is used up (or not set): pass --max-engine-calls N")
        raise typer.Exit(2)
    row = repo.conn.execute("SELECT jd_text FROM jobs WHERE id=?", (job_id,)).fetchone()
    reg = FactRegistry.load(cfg.path("profile/facts.yaml"))
    stories = answers_for(cfg).data.get("star_stories") or []
    drafter = Drafter(CodexEngine(timeout_s=cfg.execution.engine_timeout_s, model=cfg.execution.codex_model, max_calls=min(left, len(qs))))
    out = []
    for q in qs:
        try:
            d = drafter.draft(q, man["employer"], man["title"], row["jd_text"] if row else "", reg, stories)
            repo.event("engine_call", "codex:ok", job_id=job_id, message="draft-answers")
        except EngineError as exc:
            repo.event("engine_call", f"codex:{exc.code}", job_id=job_id, message="draft-answers")
            typer.echo(f"  STOPPED: {exc.code}")
            break
        out.append(d)
        typer.echo(f"  [{d.status}] {q[:70]} {('; '.join(d.problems or d.missing))[:120]}")
    repo.conn.commit()
    p = save_drafts(pkg, out)
    typer.echo(f"drafts for your review: {p}  (approve with `drafts-approve --job-id {job_id}`)")


@app.command("transcript-register")
def transcript_register(path: Path = typer.Option(..., help="PDF under profile/documents/"),
                        kind: str = typer.Option("auto", help="auto (as printed on the document) | official | "
                                                               "unofficial"),
                        level: Optional[str] = typer.Option(None, help="graduate | undergraduate (forms that "
                                                                       "name a level only get a matching one)"),
                        config: Optional[Path] = typer.Option(None)) -> None:
    """Register your current university transcript (metadata only: path, kind, SHA-256, pages) in
    profile/answers.yaml. It is then attached only where a form REQUIRES a transcript of a matching kind
    (official vs unofficial are never swapped). The document's text is never stored or printed."""
    from job_agent.documents import DocumentError, register_transcript
    cfg = _cfg(config)
    try:
        e = register_transcript(cfg.root, path if path.is_absolute() else cfg.root / path, kind, level=level)
    except DocumentError as exc:
        typer.echo(f"not registered: {exc}")
        raise typer.Exit(2)
    typer.echo(f"registered {e['kind']} transcript {e['path']} ({e['pages']} pages, {e['bytes']} bytes, "
               f"sha256 {e['sha256'][:12]}..., kind {e['kind_source']})")


@app.command("form-preview")
def form_preview_cmd(job_id: list[str] = typer.Option(..., help="prepared job(s)"),
                     config: Optional[Path] = typer.Option(None)) -> None:
    """Read this job's application questions from the official Greenhouse API (read-only, no browser) and write
    form_preview.json in its package: what will be filled, what you answer yourself in the window, and which
    required questions still need an answer or file from you. No answer values are written or printed."""
    from job_agent.form_preview import build_preview, greenhouse_api_url, save_preview, summarize
    from job_agent.sources.http import NotFound, SourceBlocked, SourceTransient
    from job_agent.sources.registry import make_http
    cfg = _cfg(config)
    http, bad = make_http(cfg), 0
    for jid in dict.fromkeys(job_id):
        pkg = package_dir(cfg, jid)
        if not (pkg / "manifest.json").is_file():
            typer.echo(f"{jid}: no package (run `prepare --job-id {jid}` first)")
            bad += 1
            continue
        man = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
        url = greenhouse_api_url(man.get("official_url") or "")
        if url is None:
            typer.echo(f"{jid}: not a Greenhouse posting; its questions are listed by the review window instead")
            continue
        try:
            d = http.get_json(url)
        except NotFound:
            typer.echo(f"{jid}: posting not found (closed?); run `verify --job-id {jid}`")
            bad += 1
            continue
        except (SourceBlocked, SourceTransient) as exc:
            typer.echo(f"{jid}: could not read the form: {exc}")
            bad += 1
            continue
        pdf = Path(man["pdf_path"]) if man.get("pdf_path") else None
        rows = build_preview(d, answers_for(cfg, jid), man.get("country") or "US", pdf, man.get("employer") or "",
                             man.get("discovery_source"))
        p = save_preview(pkg, url, rows, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        s = summarize(rows)
        typer.echo(f"{jid} {man.get('employer')}: {len(rows)} questions; fill {s['fill']}, upload {s['upload']}, "
                   f"you answer at submit {s['human_at_submit']}, open {s['needs_human']}, optional blank {s['skip']}")
        for r in rows:
            if r.required and r.action == "needs_human":
                typer.echo(f"  REQUIRED, needs you: {r.label[:90]}  ({r.reason[:90]})")
        if s["draftable"]:
            typer.echo(f"  {len(s['draftable'])} free-text question(s) can get a draft: `draft-answers --job-id {jid}`")
        typer.echo(f"  -> {p}")
    if bad:
        raise typer.Exit(1)


@app.command("drafts-approve")
def drafts_approve(job_id: str = typer.Option(...), question: list[str] = typer.Option([]),
                   config: Optional[Path] = typer.Option(None)) -> None:
    """Approve reviewed drafts (all valid ones, or --question ...) as this job's answers; re-run apply after."""
    from job_agent.drafts import approve_drafts
    cfg = _cfg(config)
    n = approve_drafts(package_dir(cfg, job_id), question or None)
    typer.echo(f"approved {n} draft(s); re-run `apply --job-id {job_id}` (and `approve`) to use them")

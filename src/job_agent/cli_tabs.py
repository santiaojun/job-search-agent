"""review-tabs: review several prepared applications at once, as tabs of ONE Chrome instance.

Every tab is one job with its own engine, package folder (request files, screenshots, review.json), answers,
validated resume (hash-checked before upload and shown in the resume panel) and attempt marker. The tool fills,
highlights what needs you, and watches; YOU review and click Submit in each tab. Closing or submitting one tab
never closes the others. The next group opens only after every tab of the current group is resolved, and never
after an uncertain outcome (SUBMISSION_UNKNOWN), which stops the batch for you to settle with `record`.

Memory-aware: up to `resources.review_tabs` tabs (default 5); fewer (3, then 1) when free memory is short.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import typer

from job_agent.cli import app

TAB_STEPS = (5, 3, 1)
BATCH_STOP = ("SUBMISSION_UNKNOWN",)


def tab_budget(requested: int, free_mb: float | None, reserve_mb: int, per_tab_mb: int) -> int:
    """How many tabs to open now: the largest of `requested`, 5, 3, 1 (never above `requested`) for which
    `reserve_mb` (one browser + its first tab) plus `per_tab_mb` per extra tab is free. Unreadable memory never
    blocks work but never grows the group beyond what was asked."""
    requested = max(1, int(requested))
    steps = sorted({requested, *[n for n in TAB_STEPS if n <= requested]}, reverse=True)
    if free_mb is None or free_mb != free_mb:          # None or NaN
        return requested
    for n in steps:
        if free_mb >= reserve_mb + (n - 1) * per_tab_mb:
            return n
    return 1


@dataclass
class Tab:
    """One job's tab. Nothing in here is shared with another tab."""
    job_id: str
    man: dict
    eng: Any
    page: Any
    res: Any
    watch: Any
    owner: Optional[str]
    outcome: Any = None
    recorded: bool = False
    notes: list[str] = field(default_factory=list)


def run_groups(jobs: list[str], open_tab: Callable[[str], "Tab | str"], finish_tab: Callable[[Tab], None],
               budget: Callable[[], int], wait: Callable[[list[Tab]], None], close_tab: Callable[[Tab], None],
               log: Callable[[str], None] = print) -> dict:
    """Open up to budget() tabs, watch them in turn until all are resolved, then refill. Each outcome is recorded
    (finish_tab) the moment its tab resolves; an uncertain outcome stops further opening (open tabs are still
    watched to the end, never closed by the tool)."""
    pending = list(dict.fromkeys(jobs))                 # a job is never opened twice in one batch
    done: list[dict] = []
    skipped: list[dict] = []
    stopped = ""
    paused = ""
    group_no = 0
    while pending and not stopped:
        n = budget()
        if n <= 0:                                      # critical memory: no new tabs; the rest stays queued
            paused = "not enough available memory for a new tab group; re-run to continue with the rest"
            log(f"PAUSED: {paused}")
            break
        group_no += 1
        group: list[Tab] = []
        while pending and len(group) < n and not stopped:
            jid = pending.pop(0)
            t = open_tab(jid)
            if isinstance(t, str):
                skipped.append({"job_id": jid, "reason": t})
                log(f"skipped {jid}: {t}")
                continue
            group.append(t)
            if getattr(t.res, "hold", None) is not None:  # the tab was closed while it was being prefilled
                t.outcome = t.res.hold
                finish_tab(t)
                if t.outcome.outcome in BATCH_STOP:
                    stopped = f"{jid}: {t.outcome.outcome}"
        if group:
            log(f"group {group_no}: {len(group)} tab(s) open: " + ", ".join(t.job_id for t in group))
        active = [t for t in group if t.outcome is None]
        while active:
            for t in active:
                r = t.watch.step()
                if r is not None:
                    t.outcome = r
                    finish_tab(t)
                    if r.outcome in BATCH_STOP and not stopped:
                        stopped = f"{t.job_id}: {r.outcome}"
                        log(f"STOP after this group: {t.job_id} is {r.outcome}; no new tabs will be opened")
            active = [t for t in active if t.outcome is None]
            if active:
                wait(active)
        for t in group:
            close_tab(t)
        done += [{"job_id": t.job_id, "outcome": t.outcome.outcome if t.outcome else None,
                  "recorded": t.recorded} for t in group]
    return {"reviewed": done, "skipped": skipped, "not_opened": pending, "stopped": stopped, "paused": paused}


def _wait(active: list[Tab], poll_s: float) -> None:
    """Let Playwright deliver events (requests, closes) to every tab of the shared browser."""
    for t in active:
        try:
            if not t.page.is_closed():
                t.page.wait_for_timeout(int(poll_s * 1000))
                return
        except Exception:                                    # noqa: BLE001
            continue
    time.sleep(poll_s)


def _close(t: Tab) -> None:
    try:
        if t.outcome is not None and not t.page.is_closed():
            t.page.close()
    except Exception:                                        # noqa: BLE001
        pass


@app.command("review-tabs")
def review_tabs(job_id: list[str] = typer.Option([], help="jobs to review, in this order (repeatable)"),
                from_shortlist: int = typer.Option(0, help="take the first N jobs of the latest shortlist"),
                tabs: int = typer.Option(0, help="tabs per group (0 = resources.review_tabs, default 5; max 5)"),
                hold_timeout: int = typer.Option(0, help="per-tab limit in seconds (0 = up to 6 hours)"),
                ai_drafts: bool = typer.Option(True, "--ai-drafts/--no-ai-drafts"),
                poll_s: float = typer.Option(1.0, help="seconds between checks of the open tabs"),
                config: Optional[Path] = typer.Option(None)) -> None:
    """Review up to five prepared applications at once, as tabs of ONE Chrome window. Fields that need you are
    highlighted; the resume panel in each tab shows the exact PDF (path, version, hash check). You click Submit
    yourself in each tab. The next group opens once every tab is resolved; an uncertain outcome stops the batch."""
    from job_agent import resources
    from job_agent.cli_apply import _batch_verifier, _cfg, _shortlist_ids
    from job_agent.db import Repo

    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    jobs = list(dict.fromkeys(job_id))
    if from_shortlist:
        jobs += [j for j in _shortlist_ids(cfg, from_shortlist) if j not in jobs]
    if not jobs:
        typer.echo("nothing to review: pass --job-id ... or --from-shortlist N")
        raise typer.Exit(1)
    want = min(5, max(1, tabs or cfg.resources.review_tabs))
    jobs, unbuilt = _build_pending_pdfs(cfg, repo, jobs)
    for jid, why in unbuilt.items():
        typer.echo(f"skipped {jid}: {why}")
    if not jobs:
        typer.echo("nothing to review: no selected job has a usable resume PDF")
        raise typer.Exit(1)
    is_open = _batch_verifier(cfg, repo)
    rm = resources.ResourceManager(cfg)
    try:
        phase = rm.phase("application_review")
        phase.__enter__()                                  # sequential: no other heavy phase meanwhile
    except (resources.ResourcePaused, resources.LockBusy) as exc:
        typer.echo(f"PAUSED: {exc}")
        raise typer.Exit(3)
    try:
        _review_tabs_body(cfg, repo, jobs, want, is_open, rm, ai_drafts, hold_timeout, poll_s)
    finally:
        phase.__exit__(None, None, None)


def _build_pending_pdfs(cfg, repo, jobs: list[str]) -> tuple[list[str], dict[str, str]]:
    """On-demand PDFs, before the browser opens: compile each still-fresh job's cached resume content (local
    pdflatex, no engine call). Stale jobs are left alone (they are skipped at the tab anyway); jobs whose PDF
    could not be built are dropped from the batch with the reason."""
    from datetime import datetime, timezone
    from job_agent.freshness import verdict_for
    from job_agent.lazy_pdf import ensure_pdf, pending
    keep, failed = [], {}
    for jid in jobs:
        if pending(cfg, jid):
            row = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            v = verdict_for(repo, row, datetime.now(timezone.utc)) if row is not None else None
            if v is not None and v.eligible:
                typer.echo(f"building the resume PDF for {jid} from its cached content (no engine call)...")
                why = ensure_pdf(cfg, repo, jid)
                if why:
                    failed[jid] = why
                    continue
        keep.append(jid)
    return keep, failed


def _review_tabs_body(cfg, repo, jobs, want, is_open, rm, ai_drafts, hold_timeout, poll_s) -> None:
    from job_agent import resources
    from job_agent.ats.engine import ApplicationEngine
    from job_agent.cli_apply import (_context_or_exit, _draft_provider, _interruption_guard, _launch_or_pause,
                                     _learn, _resume_loader, _session, answers_for)
    from job_agent.package import (PackageError, claim_assist, end_assist, load_manifest, package_dir,
                                   record_assist, record_prefill, update_assist)

    sess = _launch_or_pause(lambda: _session(cfg, False))
    s = _launch_or_pause(sess.__enter__)                  # ONE browser (lock held) for the whole batch
    try:
        ctx = s.context("review_tabs")                     # one persistent profile, one Chrome instance
        spare = list(ctx.pages)

        def new_page():
            while spare:                                   # reuse the blank first tab Chrome opens with
                p = spare.pop(0)
                try:
                    if not p.is_closed() and p.url in ("about:blank", ""):
                        return p
                except Exception:                          # noqa: BLE001
                    pass
            return ctx.new_page()

        def budget() -> int:
            tier = rm.tier()                               # adaptive limits (ResourceManager tiers)
            if not tier.new_work:
                typer.echo(f"memory: {tier.message}")
                return 0
            n = min(tab_budget(want, resources.available_mb(), cfg.resources.min_free_mb_browser,
                               cfg.resources.mb_per_tab), tier.max_tabs)
            if n < want:
                typer.echo(f"memory: {n} tab(s) this group (asked for {want})")
            return n

        def open_tab(jid: str):
            try:
                _interruption_guard(cfg, repo, jid)
            except typer.Exit:
                return "guard: see the STOP message above (never reopened)"
            row = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if row is not None:
                st = is_open(dict(row))
                if st == "CLOSED":
                    return "posting closed on the official page; no tab opened"
                if st != "OPEN":
                    typer.echo(f"note {jid}: the official page could not be verified ({st}); opening anyway")
            # strict 24 h policy, re-checked right before opening (the check above may restate the date)
            from datetime import datetime, timezone
            from job_agent.freshness import verdict_for
            row = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            app = repo.conn.execute("SELECT status FROM applications WHERE job_id=?", (jid,)).fetchone()
            if app is None or app["status"] not in ("SELECTED", "RESUME_READY", "FORM_READY", "APPROVED"):
                return f"not in the review queue ({app['status'] if app else 'no application'}); no tab opened"
            v = verdict_for(repo, row, datetime.now(timezone.utc)) if row is not None else None
            if v is None or not v.eligible:
                return (f"posting freshness {v.status if v else 'UNKNOWN_DATE'}: "
                        f"{v.reason if v else 'job not found'}; no tab opened")
            typer.echo(f"    freshness {v.bucket} ({v.age_hours:.1f} h, {v.source})")
            try:
                man = load_manifest(cfg, jid)
            except (PackageError, OSError, ValueError, KeyError) as exc:
                return f"no application package ({type(exc).__name__}); run `prepare` first"
            try:
                jctx = _context_or_exit(cfg, repo, man, None, [])
            except typer.Exit:
                return "package not usable (see BLOCKED above)"
            owner = claim_assist(cfg, jid)
            eng = ApplicationEngine(s, answers_for(cfg, jid), package_dir(cfg, jid), cfg.browser.max_step_retries,
                                    cfg.browser.screenshot_each_step,
                                    answers_loader=lambda j=jid: answers_for(cfg, j),
                                    on_heartbeat=lambda n, j=jid, o=owner: update_assist(cfg, j, n, o),
                                    draft_provider=_draft_provider(cfg, repo, jid, man) if ai_drafts else None,
                                    resume_loader=_resume_loader(cfg, repo, jid), page_factory=new_page)
            typer.echo(f"=== tab: {man['title']} at {man['employer']} ({jid})")
            page, res, adapter, early = eng.open_for_review(jctx)
            record_prefill(repo, jid, res.status, res.reasons)
            w = None if res.hold is not None else eng.watcher(page, jctx, adapter, early, hold_timeout, poll_s)
            ident = getattr(eng, "resume_identity", None) or {}
            typer.echo(f"    prefill {res.status}; resume {ident.get('version', '?')} "
                       f"{ident.get('status', '?')} sha {str(ident.get('sha256') or '')[:12]}"
                       + ("" if ident.get("disk_matches_package", True) else "  ** FILE CHANGED ON DISK **"))
            return Tab(jid, man, eng, page, res, w, owner)

        def finish_tab(t: Tab) -> None:
            r = t.outcome
            try:
                if r.outcome in ("CONFIRMED", "SUBMISSION_UNKNOWN"):
                    record_assist(repo, t.job_id, r.outcome, r.evidence, r.url, r.screenshot)
                t.recorded = True
            finally:
                if t.recorded:
                    end_assist(cfg, t.job_id, t.owner)
                else:
                    typer.echo(f"WARNING: the outcome of {t.job_id} could not be recorded; it stays marked as "
                               "interrupted. Run `recover`, then `record` what happened.")
            typer.echo(f"tab {t.job_id}: {r.outcome} ({r.evidence})")
            _learn(cfg, t.job_id, t.man, t.eng, r.outcome)

        out = run_groups(jobs, open_tab, finish_tab, budget, lambda a: _wait(a, poll_s), _close, typer.echo)
    finally:
        sess.__exit__(None, None, None)
    typer.echo(json.dumps(out, indent=1))
    if out["stopped"]:
        typer.echo(f"STOPPED: {out['stopped']}. Record what happened with `record --job-id ...` before the next "
                   "batch.")
        raise typer.Exit(2)
    if out.get("paused"):
        typer.echo(f"PAUSED (memory): not opened yet: {out['not_opened']}. Close other programs and re-run.")
        raise typer.Exit(3)



# ------------------------------------------------------------------ resume preview + answer memory review
@app.command("open-resume")
def open_resume_cmd(job_id: str = typer.Option(...), config: Optional[Path] = typer.Option(None)) -> None:
    """Show the exact PDF this job's package binds (path, version, validation, hash) and open it, only if the
    file on disk still has the approved hash."""
    from job_agent.ats.engine import open_resume, resume_identity
    from job_agent.cli_apply import _cfg, _context_or_exit
    from job_agent.db import Repo
    from job_agent.package import load_manifest
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    job = _context_or_exit(cfg, repo, load_manifest(cfg, job_id), None, [])
    ident = resume_identity(job)
    typer.echo(json.dumps({k: ident[k] for k in ("path", "version", "status", "employer", "title", "sha256",
                                                 "disk_matches_package")}, indent=1, ensure_ascii=False))
    typer.echo(f"open: {open_resume(job)}")


def _mem(config):
    from job_agent import learning
    from job_agent.cli_apply import _cfg
    cfg = _cfg(config)
    return cfg, learning.Memory.load(cfg.root)


@app.command("memory-list")
def memory_list(status: str = typer.Option("", help="confirmed | candidate | example | disabled"),
                config: Optional[Path] = typer.Option(None)) -> None:
    """Learned answers (question, status, scope, freshness). Values: see memory-show."""
    _, m = _mem(config)
    for e in m.entries:
        if status and e.get("status") != status:
            continue
        scope = f"{e.get('employer') or 'any employer'} / {','.join(e.get('countries') or ['ALL'])}"
        stale = f", max {e['max_age_days']}d" if e.get("max_age_days") else ""
        typer.echo(f"{e['id']}  [{e['status']}] {e['questions'][0][:70]!r}  ({scope}; verified "
                   f"{e.get('last_verified')}{stale}; {len(e.get('versions') or [])} older version(s))")
    if not m.entries:
        typer.echo("answer memory is empty")


@app.command("memory-show")
def memory_show(entry_id: str = typer.Argument(...), config: Optional[Path] = typer.Option(None)) -> None:
    _, m = _mem(config)
    e = m.get(entry_id)
    if e is None:
        typer.echo(f"no entry {entry_id}")
        raise typer.Exit(1)
    typer.echo(json.dumps(e, indent=1, ensure_ascii=False))


def _change(entry_id: str, config, fn, what: str) -> None:
    from job_agent.learning import utc_now
    _, m = _mem(config)
    e = m.get(entry_id)
    if e is None:
        typer.echo(f"no entry {entry_id}")
        raise typer.Exit(1)
    fn(m, e)
    if e in m.entries:
        e["updated"] = utc_now()
    m.save()
    typer.echo(f"{entry_id}: {what}")


@app.command("memory-confirm")
def memory_confirm(entry_id: str = typer.Argument(...), config: Optional[Path] = typer.Option(None)) -> None:
    """Confirm a candidate (or re-verify a stale answer) - you vouch for it."""
    from datetime import date

    def f(m, e):
        if e["status"] in ("candidate", "disabled"):
            e["status"] = "confirmed"
        e["last_verified"] = date.today().isoformat()
    _change(entry_id, config, f, "confirmed / re-verified today")


@app.command("memory-edit")
def memory_edit(entry_id: str = typer.Argument(...), answer: str = typer.Option(..., prompt=True),
                config: Optional[Path] = typer.Option(None)) -> None:
    """Replace the answer (the old one is kept in the version history); the edit counts as your confirmation."""
    from datetime import date
    from job_agent.learning import utc_now

    def f(m, e):
        e.setdefault("versions", []).append({"answer": e.get("answer"), "status": e.get("status"),
                                             "until": utc_now()})
        e["answer"] = answer
        e["status"] = "example" if e["status"] == "example" else "confirmed"
        e["last_verified"] = date.today().isoformat()
    _change(entry_id, config, f, "answer replaced (old version kept)")


@app.command("memory-disable")
def memory_disable(entry_id: str = typer.Argument(...), config: Optional[Path] = typer.Option(None)) -> None:
    """Never reuse this answer (kept for reference; memory-confirm enables it again)."""
    _change(entry_id, config, lambda m, e: e.update(status="disabled"), "disabled")


@app.command("memory-delete")
def memory_delete(entry_id: str = typer.Argument(...), yes: bool = typer.Option(False, "--yes"),
                  config: Optional[Path] = typer.Option(None)) -> None:
    """Delete an entry and its history (a backup of the previous file is kept as answer_memory.prev.json)."""
    if not yes and not typer.confirm(f"delete {entry_id} and its history?", default=False):
        raise typer.Exit(1)
    _change(entry_id, config, lambda m, e: m.entries.remove(e), "deleted")


@app.command("memory-recover")
def memory_recover(config: Optional[Path] = typer.Option(None)) -> None:
    """Recover YOUR earlier per-job answers (answers.override.yaml) as candidates/examples. Nothing is invented."""
    from job_agent import learning
    from job_agent.cli_apply import _cfg
    cfg = _cfg(config)
    typer.echo(json.dumps(learning.recover(cfg.root, cfg.path(cfg.paths.runs) / "packages"), indent=1))

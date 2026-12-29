"""Phase 3 CLI: answers-init, prepare, apply (prefill only), approve, submit-assist (human submits), record, status.

No command clicks Submit. `submit-assist` opens the approved form, refills it, and waits while YOU review and
click Submit; it records CONFIRMED only when a confirmation page is recognized.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

import typer

from job_agent.answers import Answers, write_template
from job_agent.ats.engine import CANCEL_FILE, ApplicationEngine, BrowserSession, JobContext, loopback_only
from job_agent.cli import app
from job_agent.config import AppConfig, load_config
from job_agent.db import Repo
from job_agent.package import (PackageError, approve, begin_assist, build_package, check_approval, end_assist,
                               load_manifest, package_dir, package_rev, record_assist, record_manual,
                               record_prefill, resolved_pdf, update_assist, check_pdf_facts, unusable_fact_ids,
                               attempt_id, claim_assist)
from job_agent.render.latex import parse_template
from job_agent.tracker import TransitionError
from job_agent.util import utc_now


def _cfg(config: Optional[Path]) -> AppConfig:
    from job_agent import resources
    cfg = load_config(config, root=config.resolve().parent.parent if config else None)
    resources.configure(cfg)
    return cfg


def answers_for(cfg: AppConfig, job_id: str | None = None) -> Answers:
    ov = package_dir(cfg, job_id) / "answers.override.yaml" if job_id else None
    ans = Answers.load(cfg.path("profile/answers.yaml"), ov)
    from job_agent.answers import apply_availability
    # the start date has ONE source of truth: candidate.available_from (config); answers.yaml follows it
    apply_availability(ans.data, getattr(getattr(cfg, "candidate", None), "available_from", None))
    if job_id:
        # an approved AI draft whose cited facts are now on hold (or no longer confirmed) is not used
        dp = package_dir(cfg, job_id) / "drafts.json"
        try:
            drafts = json.loads(dp.read_text(encoding="utf-8")) if dp.is_file() else []
        except (OSError, ValueError):
            drafts = []
        for d in drafts:
            if d.get("status") == "approved" and d.get("question") in ans.overrides and \
                    unusable_fact_ids(cfg, d.get("fact_ids")):
                ans.overrides.pop(d["question"], None)
    return ans


def job_context(man: dict, adapter: str | None = None, extra_hosts: list[str] | None = None,
                pdf: Path | None = None) -> JobContext:
    return JobContext(man["job_id"], man["official_url"], man["employer"], man["title"], man["country"],
                      pdf or Path(man["pdf_path"]),
                      list(man.get("allowed_hosts") or []) + loopback_only(extra_hosts), adapter,
                      resume_sha256=man["pdf_hash"], package_rev=package_rev(man),
                      discovery_source=man.get("discovery_source"))


def _context_or_exit(cfg, repo, man, adapter, allow_host) -> JobContext:
    try:
        pdf = resolved_pdf(repo, man)
        check_pdf_facts(cfg, pdf)
        return job_context(man, adapter, allow_host, pdf=pdf)
    except (PackageError, ValueError) as exc:
        typer.echo(f"BLOCKED: {exc}")
        raise typer.Exit(1)


def _session(cfg: AppConfig, headless: bool | None) -> BrowserSession:
    """One application browser at a time: memory check, cleanup of orphaned project browsers, browser lock.
    Raises ResourcePaused / LockBusy before anything is opened."""
    from job_agent import resources
    try:
        from job_agent.storage import disk_guard
        disk_guard(cfg, "application browser", log=typer.echo)   # warns when the system drive runs low
    except Exception as exc:                                      # noqa: BLE001
        if type(exc).__name__ == "StoragePaused":
            raise resources.ResourcePaused(str(exc))
    lock = resources.browser_lock()
    if lock is not None:
        owner = lock.holder()
        if owner is not None:
            raise resources.LockBusy(f"an application browser is already open (process {owner}); finish or close "
                                     "it first")
        lock.acquire("the application browser")      # held before cleanup, so no new browser can race it
        try:
            if cfg.resources.cleanup_orphans:
                gone = resources.cleanup_orphans(cfg.path(cfg.browser.profiles_dir), lock)
                if gone:
                    typer.echo(f"closed {len(gone)} orphaned project browser process(es): {gone}")
            free = resources.wait_for_memory(cfg.resources.min_free_mb_browser, "application browser",
                                             log=typer.echo)
        except BaseException:
            lock.release()
            raise
        typer.echo(f"memory check: {free:.0f} MB free (need {cfg.resources.min_free_mb_browser})")
    return BrowserSession(cfg.path(cfg.browser.profiles_dir), cfg.browser.channel,
                          cfg.browser.headless if headless is None else headless, lock=lock)


def _launch_or_pause(fn):
    """Run a browser step; low memory or a busy browser pauses it with state unchanged (exit 3)."""
    from job_agent import resources
    try:
        return fn()
    except (resources.ResourcePaused, resources.LockBusy) as exc:
        typer.echo(f"PAUSED: {exc}")
        raise typer.Exit(3)


# submitted or finished applications: their form is never opened again (no second submission, ever)
NEVER_REOPEN = ("SUBMITTED", "CONFIRMED", "FAILED", "WITHDRAWN", "CLOSED")


def _interruption_guard(cfg: AppConfig, repo: Repo, job_id: str) -> None:
    """Never reopen a form whose previous review window may still have been used for a submission."""
    from job_agent.package import ATTEMPT_FILE, attempt_state, unacknowledged_interruptions
    st = attempt_state(cfg, job_id)
    if st == "live":
        typer.echo(f"STOP: a review window for {job_id} is still open (its watcher is running). Use that window.")
        raise typer.Exit(1)
    if st == "dead":
        typer.echo(f"STOP: the previous review window for {job_id} was interrupted ({ATTEMPT_FILE} left behind). "
                   "Run `recover` first; if you did not submit, then `record --status not-submitted`.")
        raise typer.Exit(1)
    if unacknowledged_interruptions(cfg, job_id):
        typer.echo(f"STOP: a previous review window for {job_id} was interrupted and not answered yet. If you did "
                   "not submit, run `record --job-id ... --status not-submitted`; otherwise record the outcome.")
        raise typer.Exit(1)
    row = repo.conn.execute("SELECT status, error_code FROM applications WHERE job_id=?", (job_id,)).fetchone()
    if row and row["status"] in NEVER_REOPEN:
        typer.echo(f"STOP: {job_id} is {row['status']}: an application that was submitted, or is finished, is never "
                   "reopened or re-applied to.")
        raise typer.Exit(1)
    if row and (row["status"] == "SUBMISSION_UNKNOWN" or row["error_code"] == "ASSIST_INTERRUPTED_UNVERIFIED"):
        typer.echo(f"STOP: {job_id} is {row['status']} ({row['error_code']}): the last window was interrupted. If you "
                   "did not submit, run `record --job-id ... --status not-submitted`; otherwise record the outcome.")
        raise typer.Exit(1)


@app.command("answers-init")
def answers_init(config: Optional[Path] = typer.Option(None)) -> None:
    """Create profile/answers.yaml (gitignored) with every answer unconfirmed. Never overwrites."""
    cfg = _cfg(config)
    tpl = cfg.path(cfg.paths.template)
    links = list(parse_template(tpl.read_text(encoding="utf-8")).header_links) if tpl.is_file() else []
    p = cfg.path("profile/answers.yaml")
    typer.echo(f"created {p}" if write_template(p, links) else f"{p} exists; left unchanged")


@app.command("answers-check")
def answers_check(country: list[str] = typer.Option(["US"], help="countries to check eligibility answers for"),
                  config: Optional[Path] = typer.Option(None)) -> None:
    """Validate profile/answers.yaml and list missing user-confirmed fields (keys only; values never printed)."""
    from job_agent.answers import check_answers
    cfg = _cfg(config)
    rep = check_answers(cfg.path("profile/answers.yaml"), tuple(c.upper() for c in country))
    typer.echo(json.dumps({"pilot_ready": rep.pilot_ready, "file_exists": rep.exists,
                           "missing_required": rep.missing_required,
                           "missing_recommended": rep.missing_recommended,
                           "eligibility_not_on_file (you answer these at submit time)": rep.eligibility_missing,
                           "from_master (check them)": rep.from_master, "confirmed": rep.confirmed,
                           "problems": rep.problems}, indent=1))
    if not rep.pilot_ready:
        raise typer.Exit(2)


@app.command()
def prepare(job_id: str = typer.Option(...), config: Optional[Path] = typer.Option(None)) -> None:
    """Build the application package (manifest + hashes) from the job's validated PDF."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    try:
        man = build_package(cfg, repo, job_id, answers_for(cfg, job_id),
                            allowed_hosts=_verified_hosts(repo, job_id))
    except PackageError as exc:
        typer.echo(f"BLOCKED: {exc}")
        raise typer.Exit(1)
    typer.echo(json.dumps({k: man[k] for k in ("job_id", "employer", "title", "official_url", "pdf_hash")}, indent=1))


def _verified_hosts(repo: Repo, job_id: str) -> list[str]:
    row = repo.conn.execute("SELECT evidence_json FROM jobs WHERE id=?", (job_id,)).fetchone()
    ev = json.loads(row["evidence_json"] or "{}") if row else {}
    return list((ev.get("official_verification") or {}).get("allowed_hosts") or [])


@app.command()
def apply(job_id: str = typer.Option(...), headless: Optional[bool] = typer.Option(None, "--headless/--headed"),
          adapter: Optional[str] = typer.Option(None, help="force greenhouse|lever|ashby|workday|generic"),
          allow_host: list[str] = typer.Option([], help="extra allowed host (local tests only)"),
          hold: Optional[bool] = typer.Option(None, "--hold/--no-hold",
                                              help="keep the headed window open for your review (default: on "
                                                   "when headed) until you close it or run assist-cancel"),
          hold_timeout: int = typer.Option(0, help="review window limit in seconds (0 = up to 6 hours)"),
          ai_drafts: bool = typer.Option(True, "--ai-drafts/--no-ai-drafts",
                                         help="type evidence-grounded AI drafts (from the JD and usable facts) into "
                                              "EMPTY company-specific questions, marked for your review"),
          config: Optional[Path] = typer.Option(None)) -> None:
    """Open the official form, detect and fill confirmed answers, upload the PDF, screenshot. Never submits."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    res = _review_one(cfg, repo, job_id, headless, adapter, allow_host, hold, hold_timeout, ai_drafts)
    if res.status != "FORM_READY":
        raise typer.Exit(2)


def _review_one(cfg: AppConfig, repo: Repo, job_id: str, headless: Optional[bool], adapter: Optional[str],
                allow_host: list[str], hold: Optional[bool], hold_timeout: int, ai_drafts: bool):
    """One job: guards, one browser, prefill, the review window, the outcome recorded once. Raises typer.Exit
    for a guard (1) or a resource pause (3); returns the PrefillResult otherwise."""
    _interruption_guard(cfg, repo, job_id)
    try:
        man = load_manifest(cfg, job_id)
        if man.get("pdf_pending"):               # on-demand PDF from the cached content (no engine call)
            from job_agent.lazy_pdf import ensure_pdf
            why = ensure_pdf(cfg, repo, job_id)
            if why:
                typer.echo(f"BLOCKED: {job_id}: {why}")
                raise typer.Exit(1)
            man = load_manifest(cfg, job_id)
    except (PackageError, OSError, ValueError, KeyError) as exc:
        typer.echo(f"BLOCKED: no application package for {job_id} ({type(exc).__name__}); run `prepare` first")
        raise typer.Exit(1)
    ctx = _context_or_exit(cfg, repo, man, adapter, allow_host)
    headed = headless is False or (headless is None and not cfg.browser.headless)
    hold = headed if hold is None else (hold and headed)
    sess = _launch_or_pause(lambda: _session(cfg, headless))
    s = _launch_or_pause(sess.__enter__)               # the application-browser lock is held from here on
    owner, recorded = None, False
    try:
        try:
            _interruption_guard(cfg, repo, job_id)      # re-checked under the lock: no second window for this job
            if hold:
                typer.echo(f"Review window: '{man['title']} at {man['employer']}' stays open until you close it or "
                           f"run `python -m job_agent assist-cancel --job-id {job_id}`. The tool never clicks Submit.")
                # if you submit here and the tool dies, recovery reserves the slot
                owner = claim_assist(cfg, job_id)
            eng = ApplicationEngine(s, answers_for(cfg, job_id), package_dir(cfg, job_id),
                                    cfg.browser.max_step_retries, cfg.browser.screenshot_each_step,
                                    answers_loader=lambda: answers_for(cfg, job_id),
                                    on_heartbeat=(lambda n: update_assist(cfg, job_id, n, owner)) if hold else None,
                                    draft_provider=_draft_provider(cfg, repo, job_id, man) if ai_drafts else None,
                                    resume_loader=_resume_loader(cfg, repo, job_id) if hold else None)
            res = eng.prefill(ctx, hold=hold, hold_timeout_s=hold_timeout)
        finally:
            sess.__exit__(None, None, None)
        st = record_prefill(repo, job_id, res.status, res.reasons)
        if res.hold is not None and res.hold.outcome in ("CONFIRMED", "SUBMISSION_UNKNOWN"):
            st = record_assist(repo, job_id, res.hold.outcome, res.hold.evidence, res.hold.url, res.hold.screenshot)
        recorded = True
    finally:
        if owner is not None and recorded:
            end_assist(cfg, job_id, owner)
        elif owner is not None:
            # the outcome could not be recorded durably: the marker stays, so this job is never reopened until
            # `recover` and your own `record` settle it
            typer.echo(f"WARNING: the outcome of the review window for {job_id} could not be recorded; it stays "
                       "marked as interrupted. Run `recover`, then `record` what happened.")
    if res.hold is not None:
        typer.echo(f"review window: {res.hold.outcome} ({res.hold.evidence})")
        _learn(cfg, job_id, man, eng, res.hold.outcome)
    typer.echo(json.dumps({"prefill": res.status, "application": st, "review": str(res.review_path),
                           "reasons": res.reasons}, indent=1, ensure_ascii=False))
    if res.fields:
        from job_agent.ats.report import format_table
        typer.echo("field report (at prefill time):\n" + format_table(res.fields))
    _offer_bank(cfg, job_id, man["employer"], res.review_path)
    return res


BATCH_STOP = ("SUBMISSION_UNKNOWN",)


@app.command("review-batch")
def review_batch(job_id: list[str] = typer.Option([], help="jobs to review, in this order (repeatable)"),
                 from_shortlist: int = typer.Option(0, help="take the first N jobs of the latest shortlist"),
                 pause: bool = typer.Option(True, "--pause/--no-pause",
                                            help="ask before opening the next job's window"),
                 headless: Optional[bool] = typer.Option(None, "--headless/--headed"),
                 allow_host: list[str] = typer.Option([], help="extra allowed host (local tests only)"),
                 hold_timeout: int = typer.Option(0, help="per-window limit in seconds (0 = up to 6 hours)"),
                 ai_drafts: bool = typer.Option(True, "--ai-drafts/--no-ai-drafts"),
                 config: Optional[Path] = typer.Option(None)) -> None:
    """Review several prepared applications one after another in ONE command: each job gets the normal review
    window (one browser at a time); the next opens only after you closed or submitted the previous one. You review
    and click Submit yourself. The batch stops at once on an uncertain outcome and never retries anything."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    jobs = list(dict.fromkeys(job_id))
    if from_shortlist:
        jobs += [j for j in _shortlist_ids(cfg, from_shortlist) if j not in jobs]
    if not jobs:
        typer.echo("nothing to review: pass --job-id ... or --from-shortlist N")
        raise typer.Exit(1)
    done: list[dict] = []
    stopped = ""
    is_open = _batch_verifier(cfg, repo) if not allow_host else None
    for i, jid in enumerate(jobs, 1):
        if i > 1 and pause and not typer.confirm(f"open job {i}/{len(jobs)} ({jid}) now?", default=True):
            stopped = "stopped by you"
            break
        typer.echo(f"=== {i}/{len(jobs)}: {jid}")
        row = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone() if is_open else None
        if row is not None:
            # the posting is re-checked on its official page right before its window opens (an unknown job
            # is left to the review's own guards)
            state = is_open(dict(row))
            if state == "CLOSED":
                typer.echo(f"skipped {jid}: posting {state.lower()} on the official page; no window opened")
                done.append({"job_id": jid, "outcome": f"SKIPPED ({state.lower()})"})
                continue
            if state != "OPEN":
                typer.echo(f"note {jid}: official page could not be verified just now ({state}); opening anyway")
        try:
            res = _review_one(cfg, repo, jid, headless, None, allow_host, True, hold_timeout, ai_drafts)
        except typer.Exit as exc:
            code = getattr(exc, "exit_code", 1)
            done.append({"job_id": jid, "outcome": "PAUSED" if code == 3 else "SKIPPED (guard)"})
            if code == 3:
                stopped = "resource pause: free memory or close the other browser, then run the batch again"
                break
            row = repo.conn.execute("SELECT status FROM applications WHERE job_id=?", (jid,)).fetchone()
            if row and row["status"] in BATCH_STOP:
                stopped = (f"{jid}: an earlier submission outcome is still uncertain; record it first. Nothing is "
                           "retried.")
                break
            continue
        outcome = res.hold.outcome if res.hold is not None else res.status
        status = repo.conn.execute("SELECT status FROM applications WHERE job_id=?", (jid,)).fetchone()
        done.append({"job_id": jid, "prefill": res.status, "outcome": outcome,
                     "application": status["status"] if status else None})
        if outcome in BATCH_STOP or (status and status["status"] in BATCH_STOP):
            stopped = (f"{jid}: the submission outcome is uncertain. Check your email or the employer portal and "
                       "record it (`record --job-id ... --status confirmed --ref ...` or `--status not-submitted`). "
                       "Nothing is retried.")
            break
    typer.echo(json.dumps({"reviewed": done, "stopped": stopped or None,
                           "not_opened": jobs[len(done):]}, indent=1, ensure_ascii=False))
    if stopped and not stopped.startswith("stopped by you"):
        raise typer.Exit(2)


def _batch_verifier(cfg: AppConfig, repo: Repo):
    """OPEN / CLOSED / UNVERIFIED for one job, from its official ATS page (read-only GET)."""
    from job_agent.cli_discover import _reg, verifier_for
    from job_agent.pipeline import reclassify_with_jd
    from job_agent.verify import make_is_open
    reg = _reg(cfg)
    return make_is_open(verifier_for(cfg), repo, enrich=lambda j, jd: reclassify_with_jd(repo, cfg, reg, j, jd))


def _shortlist_ids(cfg: AppConfig, n: int) -> list[str]:
    """Job IDs of the latest pilot candidates (reports/<day>/pilot_candidates.json), else of the latest
    shortlist's official postings (reports/<day>/shortlist.json), in order."""
    root = cfg.path("reports")
    files = [p for name in ("pilot_candidates.json", "shortlist.json") for p in
             (root.glob(f"*/{name}") if root.is_dir() else [])]
    if not files:
        typer.echo("no pilot candidates or shortlist found (run `shortlist --pilot 3` first)")
        raise typer.Exit(1)
    newest = max(files, key=lambda p: (p.stat().st_mtime, p.name == "pilot_candidates.json"))
    data = json.loads(newest.read_text(encoding="utf-8"))
    rows = (data.get("jobs") or data.get("official") or []) if isinstance(data, dict) else data
    ids = [r["job_id"] for r in rows if isinstance(r, dict) and r.get("job_id")]
    return list(dict.fromkeys(ids))[:n]


def _write_request(p: Path, text: str) -> None:
    """Publish a request file atomically: the window never reads a half-written request."""
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


def _resume_loader(cfg: AppConfig, repo: Repo, job_id: str):
    """For `replace-resume` in an open window: the package's current PDF, re-verified at the point of use."""
    def load():
        man = load_manifest(cfg, job_id)
        pdf = resolved_pdf(repo, man)
        check_pdf_facts(cfg, pdf)
        repo.event("resume_replace", "requested", job_id=job_id, message=f"pdf {man['pdf_hash'][:16]}")
        return pdf, man["pdf_hash"], package_rev(man)
    return load


def _draft_provider(cfg: AppConfig, repo: Repo, job_id: str, man: dict):
    """AI drafts for open questions: saved valid drafts first, new Codex drafts only within today's budget."""
    from job_agent.drafts import Drafter, DraftProvider
    from job_agent.engines.codex import CodexEngine
    from job_agent.facts import FactRegistry
    try:
        reg = FactRegistry.load(cfg.path("profile/facts.yaml"))
    except (OSError, ValueError) as exc:
        typer.echo(f"AI drafts off: facts not loadable ({type(exc).__name__})")
        return None
    row = repo.conn.execute("SELECT jd_text FROM jobs WHERE id=?", (job_id,)).fetchone()

    def make_drafter():
        left = cfg.execution.engine_budget() - repo.engine_calls_today("codex", cfg.search.timezone)
        if left <= 0:
            return None
        return Drafter(CodexEngine(timeout_s=cfg.execution.engine_timeout_s, model=cfg.execution.codex_model, max_calls=min(left, 3)))

    def on_call(result: str) -> None:
        repo.event("engine_call", result, job_id=job_id, message="apply ai-drafts")
        repo.conn.commit()

    from job_agent import learning
    try:
        style = learning.style_examples(learning.Memory.load(cfg.root))   # reviewed answers: tone only, never facts
    except Exception:                                                     # noqa: BLE001 - optional
        style = []
    return DraftProvider(package_dir(cfg, job_id), reg, man["employer"], man["title"],
                         row["jd_text"] if row else "", answers_for(cfg).data.get("star_stories") or [],
                         make_drafter, on_call, style_examples=style or None)


def _learn(cfg: AppConfig, job_id: str, man: dict, eng, outcome: str) -> dict | None:
    """Learning report after one review window (never raises; nothing sensitive is stored, see learning.py)."""
    from job_agent import learning
    try:
        rep = learning.after_application(
            cfg.root, package_dir(cfg, job_id),
            {"job_id": job_id, "employer": man.get("employer"), "title": man.get("title"),
             "country": man.get("country") or ""},
            outcome, list(getattr(eng, "_rows", []) or []), list(getattr(eng, "_fields", []) or []),
            getattr(eng, "last_snapshot", None), dict(getattr(eng, "_tool_values", {}) or {}),
            set(getattr(eng, "_ai_drafts", set()) or set()))
    except Exception:                                                     # noqa: BLE001
        return None
    typer.echo(learning.report_text(rep))
    return rep


def _offer_bank(cfg: AppConfig, job_id: str, employer: str, review_path) -> None:
    """After a form run: offer to save the recurring questions you had to answer by hand (never automatic)."""
    from job_agent.answer_bank import load_bank, pending_from_review
    try:
        review = json.loads(Path(review_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return
    pend = pending_from_review(review, employer, load_bank(answers_for(cfg).data))
    if pend:
        typer.echo(f"{len(pend)} recurring question(s) were left for you. To answer them once and reuse the answers "
                   f"later: `bank-propose --job-id {job_id}`, fill in profile/answer_bank.pending.yaml, `bank-accept`.")


@app.command("approve")
def approve_cmd(job_id: str = typer.Option(...),
                allow_untailored: bool = typer.Option(False, help="approve a resume that was NOT tailored "
                                                                  "(deterministic engine)"),
                config: Optional[Path] = typer.Option(None)) -> None:
    """Approve the reviewed package. Binds JD, PDF, answers, URL and fill plan; any change revokes it."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    try:
        h = approve(cfg, repo, job_id, answers_for(cfg, job_id), allow_untailored=allow_untailored)
    except (PackageError, TransitionError) as exc:
        typer.echo(f"NOT APPROVED: {exc}")
        raise typer.Exit(1)
    typer.echo(f"APPROVED {job_id} hash={h[:16]}… (nothing submitted)")


@app.command("assist-cancel")
def assist_cancel(job_id: str = typer.Option(...), config: Optional[Path] = typer.Option(None)) -> None:
    """End an open review / submit-assist window for this job WITHOUT submitting (the window then closes)."""
    cfg = _cfg(config)
    d = package_dir(cfg, job_id)
    if not d.is_dir():
        typer.echo(f"no package for {job_id}")
        raise typer.Exit(1)
    (d / CANCEL_FILE).write_text(utc_now(), encoding="utf-8")
    typer.echo(f"cancel requested for {job_id}: the open window closes within a few seconds; nothing is submitted")


@app.command("fill-open")
def fill_open(job_id: str = typer.Option(...), question: list[str] = typer.Option([], help="default: all approved drafts"),
              wait_s: int = typer.Option(30), config: Optional[Path] = typer.Option(None)) -> None:
    """Type your approved answers (e.g. drafts approved with `drafts-approve`) into this job's OPEN review window.
    Only empty free-text fields are filled; nothing you typed is overwritten; nothing is submitted."""
    from job_agent.ats.engine import FILL_FILE, FILL_RESULT
    cfg = _cfg(config)
    d = package_dir(cfg, job_id)
    labels = list(question)
    if not labels and (d / "drafts.json").is_file():
        labels = [x["question"] for x in json.loads((d / "drafts.json").read_text(encoding="utf-8"))
                  if x.get("status") == "approved"]
    if not labels:
        typer.echo("nothing to fill: approve drafts first (`drafts-approve --job-id ...`)")
        raise typer.Exit(1)
    if not (d / "assist_attempt.json").is_file():
        typer.echo("no open review window for this job (start it with `apply --job-id ... --headed`)")
        raise typer.Exit(1)
    (d / FILL_RESULT).unlink(missing_ok=True)
    _write_request(d / FILL_FILE, json.dumps({"labels": labels}))
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline and not (d / FILL_RESULT).is_file():
        time.sleep(0.5)
    if not (d / FILL_RESULT).is_file():
        (d / FILL_FILE).unlink(missing_ok=True)       # never left behind for a later window
        typer.echo("the review window did not answer in time (is it still open?)")
        raise typer.Exit(2)
    typer.echo((d / FILL_RESULT).read_text(encoding="utf-8"))


@app.command("replace-resume")
def replace_resume(job_id: str = typer.Option(...), wait_s: int = typer.Option(60),
                   config: Optional[Path] = typer.Option(None)) -> None:
    """Attach the job's CURRENT validated PDF in its OPEN review window, without closing the browser. Build and
    validate the new resume, run `prepare --job-id ...`, then this. Only the resume upload changes; every other
    field is compared before and after and any change is reported. Nothing is clicked or submitted."""
    from job_agent.ats.engine import RESUME_FILE, RESUME_RESULT
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    d = package_dir(cfg, job_id)
    if not (d / "assist_attempt.json").is_file():
        typer.echo("no open review window for this job (start it with `apply --job-id ... --headed`)")
        raise typer.Exit(1)
    try:
        man = load_manifest(cfg, job_id)
        check_pdf_facts(cfg, resolved_pdf(repo, man))
    except (PackageError, OSError, ValueError, KeyError) as exc:
        typer.echo(f"BLOCKED: {exc}")
        raise typer.Exit(1)
    (d / RESUME_RESULT).unlink(missing_ok=True)
    _write_request(d / RESUME_FILE, json.dumps({"at": utc_now(), "pdf_sha256": man["pdf_hash"]}))
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline and not (d / RESUME_RESULT).is_file():
        time.sleep(0.5)
    if not (d / RESUME_RESULT).is_file():
        (d / RESUME_FILE).unlink(missing_ok=True)
        typer.echo("the review window did not answer (a window opened by an older version cannot replace the "
                   "resume; close it with assist-cancel and run apply again)")
        raise typer.Exit(2)
    out = json.loads((d / RESUME_RESULT).read_text(encoding="utf-8"))
    typer.echo(json.dumps(out, indent=1, ensure_ascii=False))
    if out.get("changed_fields") or out.get("missing_fields"):
        typer.echo("WARNING: these fields changed while the resume was replaced; check them in the window: "
                   + "; ".join((out.get("changed_fields") or []) + (out.get("missing_fields") or [])))
    if not out.get("verified"):
        raise typer.Exit(2)


@app.command("review-audit")
def review_audit(job_id: str = typer.Option(...), wait_s: int = typer.Option(60),
                 config: Optional[Path] = typer.Option(None)) -> None:
    """Read the OPEN review window back field by field (changes nothing) and report what the tool filled
    (AUTO_FILLED_VERIFIED) versus what you entered (MANUAL_FILLED), plus why every other field is open."""
    from job_agent.ats.engine import AUDIT_FILE, AUDIT_RESULT
    from job_agent.ats.report import format_table
    cfg = _cfg(config)
    d = package_dir(cfg, job_id)
    if not (d / "assist_attempt.json").is_file():
        typer.echo("no open review window for this job; `review-report` shows the prefill-time report")
        raise typer.Exit(1)
    (d / AUDIT_RESULT).unlink(missing_ok=True)
    (d / AUDIT_FILE).write_text(utc_now(), encoding="utf-8")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline and not (d / AUDIT_RESULT).is_file():
        time.sleep(0.5)
    if not (d / AUDIT_RESULT).is_file():
        (d / AUDIT_FILE).unlink(missing_ok=True)
        typer.echo("the review window did not answer (a window opened by an older version cannot audit; "
                   "`review-report` shows the prefill-time report)")
        raise typer.Exit(2)
    data = json.loads((d / AUDIT_RESULT).read_text(encoding="utf-8"))
    if data.get("error"):
        typer.echo(f"audit failed in the window: {data['error']}")
        raise typer.Exit(2)
    typer.echo(format_table(data["fields"]))


@app.command("review-report")
def review_report(job_id: str = typer.Option(...), config: Optional[Path] = typer.Option(None)) -> None:
    """Field-by-field report of the last prefill (from review.json; no browser)."""
    from job_agent.ats.report import format_table
    cfg = _cfg(config)
    p = package_dir(cfg, job_id) / "review.json"
    if not p.is_file():
        typer.echo("no review for this job yet")
        raise typer.Exit(1)
    typer.echo(format_table(json.loads(p.read_text(encoding="utf-8")).get("fields") or []))


@app.command("submit-assist")
def submit_assist(job_id: str = typer.Option(...),
                  timeout: int = typer.Option(0, help="seconds to keep the window open (0 = until you submit, close "
                                                      "it or run assist-cancel; at most 6 hours)"),
                  adapter: Optional[str] = typer.Option(None), allow_host: list[str] = typer.Option([]),
                  config: Optional[Path] = typer.Option(None)) -> None:
    """Refill the APPROVED form in a visible window; YOU review and click Submit. Records the outcome."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    ans = answers_for(cfg, job_id)
    chk = check_approval(cfg, repo, job_id, ans)
    if not chk.ok:
        typer.echo(f"STOP: {chk.reason}")
        raise typer.Exit(1)
    man = load_manifest(cfg, job_id)
    ctx = _context_or_exit(cfg, repo, man, adapter, allow_host)
    review = json.loads((package_dir(cfg, job_id) / "review.json").read_text(encoding="utf-8"))
    for x in review.get("fields", []):
        if x.get("action") == "human_at_submit":
            typer.echo(f"  YOU answer before Submit: {x['label'][:90]}")
    typer.echo("The form will open and be refilled. Check every field, tick any consent boxes yourself, then "
               "click Submit in the browser. This tool will not click it.")
    _interruption_guard(cfg, repo, job_id)
    sess = _launch_or_pause(lambda: _session(cfg, False))
    s = _launch_or_pause(sess.__enter__)               # the application-browser lock is held from here on
    try:
        _interruption_guard(cfg, repo, job_id)
        owner = claim_assist(cfg, job_id, phase="submit")      # a crash from here on: SUBMISSION_UNKNOWN
        eng = ApplicationEngine(s, ans, package_dir(cfg, job_id), cfg.browser.max_step_retries,
                                on_heartbeat=lambda n: update_assist(cfg, job_id, n, owner))
        out = eng.assist_submit(ctx, review["plan_hash"], timeout_s=timeout)
    finally:
        sess.__exit__(None, None, None)
    if out.outcome in ("CONFIRMED", "SUBMISSION_UNKNOWN"):
        st = record_assist(repo, job_id, out.outcome, out.evidence, out.url, out.screenshot)
    else:
        st = repo.conn.execute("SELECT status FROM applications WHERE job_id=?", (job_id,)).fetchone()[0]
    end_assist(cfg, job_id, owner)
    typer.echo(json.dumps({"outcome": out.outcome, "application": st, "evidence": out.evidence}, indent=1))


@app.command()
def record(job_id: str = typer.Option(...),
           status: str = typer.Option(..., help="confirmed|failed|unknown|withdrawn|not-submitted (you did not "
                                                "submit; corrects an unknown outcome the tool inferred)"),
           ref: Optional[str] = typer.Option(None, help="confirmation email id / number (required for confirmed)"),
           overrides_own_unknown: bool = typer.Option(False, "--overrides-own-unknown",
                                                      help="with not-submitted: replace an 'unknown' you recorded "
                                                           "yourself earlier (you are now sure it was not sent)"),
           config: Optional[Path] = typer.Option(None)) -> None:
    """Record an outcome you verified yourself (e.g. a confirmation email)."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    st = {"unknown": "SUBMISSION_UNKNOWN", "not-submitted": "NOT_SUBMITTED"}.get(status.lower(), status)
    if st == "NOT_SUBMITTED":
        from job_agent.package import attempt_state
        if attempt_state(cfg, job_id) == "live":
            typer.echo("REFUSED: the review window for this job is still open; close it first")
            raise typer.Exit(1)
    try:
        from job_agent.package import unacknowledged_interruptions as _ui
        typer.echo(record_manual(repo, job_id, st, ref, interrupted=bool(_ui(cfg, job_id)),
                                 overrides_own_unknown=overrides_own_unknown))
        from job_agent.package import acknowledge_interruptions
        acknowledge_interruptions(cfg, job_id)            # your statement answers the interrupted window(s)
    except TransitionError as exc:
        typer.echo(f"REFUSED: {exc}")
        raise typer.Exit(1)


@app.command()
def status(day: Optional[str] = typer.Option(None, help="YYYY-MM-DD (America/Los_Angeles); default all"),
           config: Optional[Path] = typer.Option(None)) -> None:
    """List applications and their states."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    q = ("SELECT a.*, j.employer, j.title, j.country FROM applications a JOIN jobs j ON j.id=a.job_id" +
         (" WHERE a.day=?" if day else "") + " ORDER BY a.day, a.status")
    for r in repo.conn.execute(q, (day,) if day else ()):
        typer.echo(f"{r['day']} {r['status']:18} {r['tier'] or '-':3} {r['country']} {r['job_id']} "
                   f"{r['employer'][:22]:22} {r['title'][:40]} {r['error_code'] or ''}")

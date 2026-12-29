"""Daily orchestration (PLAN §7.2, §9.1): recover -> replenish (verified) -> resumes -> packages -> optional
prefill -> queue + report. Repeats replenishment when resumes or prefills free slots, bounded by `max_cycles`.

Never submits. The day's output is a queue of packages for human review (`approve`, then `submit-assist`).
Re-running the same day is idempotent: one application per job, resume cache hits, no duplicate packages.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from job_agent.answers import Answers
from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.facts import FactRegistry
from job_agent.jobstore import JobStore
from job_agent.package import PackageError, build_package, load_review, package_dir, record_prefill
from job_agent.recovery import RecoveryReport, recover
from job_agent.replenish import DayPlan, ReplenishmentController, la_day
from job_agent.report import render_markdown
from job_agent.tracker import Tracker
from job_agent.util import sha256_file


ENGINE_FAILURE_CODES = ("ENGINE_FAILED", "ENGINE_TIMEOUT", "ENGINE_UNAVAILABLE")
MAX_ENGINE_ATTEMPTS = 5


def engine_failure(reasons: list[str]) -> bool:
    """True when a resume failed because the engine itself failed (not the job's content or validation)."""
    return any(r.startswith(ENGINE_FAILURE_CODES) for r in reasons or [])


@dataclass
class DayRun:
    day: str
    plan: DayPlan | None = None
    cycles: int = 0
    recovery: RecoveryReport | None = None
    resumes: dict[str, int] = field(default_factory=dict)
    resume_blocked: list[tuple[str, str]] = field(default_factory=list)
    packages: list[str] = field(default_factory=list)
    prefill: dict[str, int] = field(default_factory=dict)
    budget_blocked: bool = False
    engine_down: str = ""                   # engine-level failure this run: remaining jobs wait (slots kept)
    engine_retry: list[str] = field(default_factory=list)
    manual_compile: list[str] = field(default_factory=list)
    queue_path: Path | None = None
    report_path: Path | None = None
    blockers: list[str] = field(default_factory=list)


class DailyOrchestrator:
    def __init__(self, cfg: AppConfig, repo: Repo, reg: FactRegistry | None, sources: list,
                 is_open: Callable | None, resume_pipeline, answers: Answers, *,
                 prefill_engine_factory: Callable | None = None, extra_hosts: list[str] | None = None,
                 max_cycles: int = 3, controller_kw: dict | None = None):
        self.cfg, self.repo, self.reg, self.sources, self.is_open = cfg, repo, reg, sources, is_open
        self.pipe, self.answers = resume_pipeline, answers
        self.prefill_factory = prefill_engine_factory
        self.extra_hosts, self.max_cycles = list(extra_hosts or []), max_cycles
        self.controller_kw = controller_kw or {}
        self.tracker, self.store = Tracker(repo), JobStore(repo)

    def _active(self, day: str, statuses: tuple[str, ...]) -> list:
        # open work selected on earlier days is carried over and processed today too
        q = f"SELECT a.job_id, a.status FROM applications a WHERE a.day<=? AND a.status IN ({','.join('?' * len(statuses))})"
        return self.repo.conn.execute(q, (day, *statuses)).fetchall()

    def _allowed_hosts(self, job_id: str) -> list[str]:
        row = self.repo.conn.execute("SELECT evidence_json FROM jobs WHERE id=?", (job_id,)).fetchone()
        ev = json.loads(row["evidence_json"] or "{}") if row else {}
        return list((ev.get("official_verification") or {}).get("allowed_hosts") or []) + self.extra_hosts

    # ---- resume + package for every selected job
    def _resumes(self, day: str, run: DayRun) -> int:
        freed = 0
        if self.pipe is None:
            run.blockers.append("resume step skipped: no template/facts/baseline configured")
            return 0
        for r in self._active(day, ("SELECTED", "RESUME_READY")):
            jid = r["job_id"]
            if r["status"] == "RESUME_READY" and self._package_current(jid):
                continue
            step = self._prepare_one(jid, run)
            if step == "budget":
                break
            freed += step == "freed"
        return freed

    def _prepare_one(self, jid: str, run: DayRun) -> str:
        """Resume (reused or generated) + package for ONE selected job; called as soon as it is selected, so
        it reaches the dashboard queue without waiting for the rest of discovery. Returns ok|freed|budget|skip."""
        if self.pipe is None or run.budget_blocked:
            return "skip"
        st = self.repo.conn.execute("SELECT status FROM applications WHERE job_id=?", (jid,)).fetchone()
        if st is None or st["status"] not in ("SELECTED", "RESUME_READY") or \
                (st["status"] == "RESUME_READY" and self._package_current(jid)):
            return "skip"
        job = self.store.to_input(self.store.get(jid))
        res = self._reuse(jid)
        if res is None and run.engine_down:
            return "skip"                       # engine unavailable this run: keep the slot, retry next run
        res = res or self.pipe.run(job, job_id=jid)
        run.resumes[res.status] = run.resumes.get(res.status, 0) + 1
        if res.status in ("PDF_VALIDATED", "CACHE_HIT", "CONTENT_READY"):     # CONTENT_READY: PDF on Review
            with self.repo.tx():                # an earlier engine-retry marker is cleared once a resume exists
                self.repo.conn.execute("UPDATE applications SET error_code=NULL WHERE job_id=? AND "
                                       "error_code LIKE 'ENGINE_RETRY:%'", (jid,))
            try:
                build_package(self.cfg, self.repo, jid, self.answers, allowed_hosts=self._allowed_hosts(jid),
                              verification=json.loads(self.store.get(jid)["evidence_json"] or "{}")
                              .get("official_verification"))
                run.packages.append(jid)
            except PackageError as exc:
                run.resume_blocked.append((jid, str(exc)))
            return "ok"
        if any(x.startswith("BUDGET_EXHAUSTED") for x in res.reasons):
            run.budget_blocked = True
            run.blockers.append("engine call budget exhausted: remaining resumes wait for the next run "
                                "(slots kept, nothing freed)")
            return "budget"
        if res.status == "TEX_READY_MANUAL":
            run.manual_compile.append(jid)              # compile in Overleaf by hand; slot kept
            return "ok"
        if engine_failure(res.reasons):
            return self._engine_retry(jid, run, res.reasons)
        self.tracker.move(jid, "BLOCKED", error_code="RESUME_BLOCKED")
        run.resume_blocked.append((jid, "; ".join(res.reasons)[:300]))
        return "freed"

    def _engine_retry(self, jid: str, run: DayRun, reasons: list[str]) -> str:
        """The engine itself failed (model unavailable, CLI error, timeout): not the job's fault. The job stays
        SELECTED (its slot and place in the queue are kept) with ENGINE_RETRY:<n>; this run stops calling the
        engine (reused resumes still proceed) and the next run retries. Only after MAX_ENGINE_ATTEMPTS failed runs
        is the job BLOCKED (ENGINE_FAILED_REPEATEDLY) so its slot can be refilled."""
        row = self.repo.conn.execute("SELECT error_code FROM applications WHERE job_id=?", (jid,)).fetchone()
        prev = (row["error_code"] or "") if row else ""
        n = int(prev.split(":", 1)[1]) + 1 if prev.startswith("ENGINE_RETRY:") and prev[13:].isdigit() else 1
        why = "; ".join(reasons)[:300]
        run.engine_down = why
        if n >= MAX_ENGINE_ATTEMPTS:
            self.tracker.move(jid, "BLOCKED", error_code="ENGINE_FAILED_REPEATEDLY")
            run.resume_blocked.append((jid, why))
            return "freed"
        with self.repo.tx():
            self.repo.conn.execute("UPDATE applications SET error_code=? WHERE job_id=?", (f"ENGINE_RETRY:{n}", jid))
        run.engine_retry.append(jid)
        run.blockers.append(f"resume engine unavailable ({why[:160]}): {jid} kept SELECTED for retry "
                            f"(attempt {n}/{MAX_ENGINE_ATTEMPTS}); no further engine calls this run")
        return "engine"

    def _reuse(self, jid: str):
        """A validated resume of the same role family, shared instead of generating a new one (no model call)."""
        from job_agent import resume_library
        try:
            d = resume_library.decide(self.cfg, self.repo, jid, self.reg,
                                      {"template": getattr(self.pipe, "template_hash", None),
                                       "facts": self.reg.digest() if self.reg is not None else None,
                                       "engine": getattr(getattr(self.pipe, "engine", None), "name", None)})
            if d.action != "reuse":
                return None
            resume_library.apply_reuse(self.repo, jid, d)
        except Exception:                                # noqa: BLE001 - reuse is an optimisation only
            return None
        from types import SimpleNamespace
        return SimpleNamespace(status="CACHE_HIT", reasons=[f"reused library resume ({d.score:.2f})"])

    def _package_current(self, jid: str) -> bool:
        """A package is reusable only if its PDF is intact, it is the job's latest validated artifact, and that
        artifact came from the engine requested for this run (switching to codex regenerates tailored PDFs)."""
        from job_agent.package import latest_content_artifact, latest_pdf_artifact, load_manifest
        try:
            man = load_manifest(self.cfg, jid)
        except PackageError:
            return False
        if man.get("pdf_pending"):           # cached content still current: its PDF is compiled on Review
            from job_agent.resume import content_dir
            pend, art = latest_content_artifact(self.repo, jid), latest_pdf_artifact(self.repo, jid)
            return pend is not None and pend["version"] == man.get("artifact_version") and \
                (art is None or art["version"] < pend["version"]) and \
                content_dir(self.cfg, jid, pend["version"]) is not None
        art = latest_pdf_artifact(self.repo, jid)
        pdf = Path(man.get("pdf_path") or "")
        if art is None or not pdf.is_file() or sha256_file(pdf) != man.get("pdf_hash") or \
                man.get("pdf_hash") != art["pdf_hash"]:
            return False
        want = getattr(getattr(self.pipe, "engine", None), "name", None)
        # a library reuse was checked against this run's engine when it was applied: never regenerate it
        return want is None or art["engine"] is None or art["engine"] == "library-reuse" or \
            art["engine"].split("@")[0] == want

    # ---- optional browser prefill (never submits)
    def _prefill(self, day: str, run: DayRun) -> int:
        if self.prefill_factory is None:
            return 0
        freed = 0
        from job_agent.ats.engine import JobContext
        from job_agent.package import load_manifest, package_rev, resolved_pdf
        for r in self._active(day, ("RESUME_READY",)):
            jid = r["job_id"]
            rv = load_review(self.cfg, jid)
            if rv and rv.get("status") == "NEEDS_HUMAN":
                continue                                    # waiting for the user's answers; re-run `apply`
            from job_agent.package import interruption_reason
            why = interruption_reason(self.cfg, self.repo, jid)
            if why:                                         # same gate as `apply`: never reopened unsettled
                run.resume_blocked.append((jid, f"not prefilled: {why}"))
                continue
            man = load_manifest(self.cfg, jid)
            if man.get("pdf_pending"):                      # on-demand PDF: built when you click Review
                continue
            try:
                pdf = resolved_pdf(self.repo, man)            # point-of-use check of the exact bytes
                from job_agent.package import check_pdf_facts
                check_pdf_facts(self.cfg, pdf)                 # never a PDF citing facts now on hold
            except PackageError as exc:
                run.resume_blocked.append((jid, str(exc)))
                continue
            ctx = JobContext(jid, man["official_url"], man["employer"], man["title"], man["country"], pdf,
                             list(man.get("allowed_hosts") or []) + self.extra_hosts,
                             resume_sha256=man["pdf_hash"], package_rev=package_rev(man),
                      discovery_source=man.get("discovery_source"))
            eng = self.prefill_factory(package_dir(self.cfg, jid))
            res = eng.prefill(ctx)
            st = record_prefill(self.repo, jid, res.status, res.reasons)
            run.prefill[res.status] = run.prefill.get(res.status, 0) + 1
            if st in ("BLOCKED", "CLOSED"):
                freed += 1
        return freed

    def run(self, now: datetime | None = None, backup: bool = True) -> DayRun:
        now = now or datetime.now(timezone.utc)
        day = la_day(now, self.cfg.search.timezone)
        out = DayRun(day=day)
        from job_agent.storage import StoragePaused, disk_guard
        try:
            w = disk_guard(self.cfg, "daily run", log=lambda s: None).get("warning")
            if w:
                out.blockers.append(w)                   # reported, not blocking: everything is written to F:
        except StoragePaused as exc:                     # the project drive itself is nearly full
            out.blockers.append(f"storage: {exc}")
            return self._write(out)
        out.recovery = recover(self.repo, self.cfg.path(self.cfg.paths.db), self.cfg.path("data/backups"), day, now,
                               do_backup=backup, packages_root=self.cfg.path(self.cfg.paths.runs) / "packages")
        if out.recovery.integrity != "ok":
            out.blockers += out.recovery.notes
            return self._write(out)
        lock = self.cfg.path("data") / "run-day.lock"
        if not _acquire(lock, now):
            out.blockers.append(f"another run-day holds {lock.name}; not started (delete it only if no run is active)")
            return self._write(out)
        from job_agent.resources import LockBusy, ResourceManager, ResourcePaused
        phase = ResourceManager(self.cfg).phase("resume_preparation")
        try:
            phase.__enter__()             # sequential: not while another heavy phase (e.g. tab review) runs
        except (ResourcePaused, LockBusy) as exc:
            lock.unlink(missing_ok=True)
            out.blockers.append(f"paused: {exc}")
            return self._write(out)
        try:
            ctl = None
            for _ in range(self.max_cycles):
                out.cycles += 1
                ctl = ReplenishmentController(self.cfg, self.repo, self.reg, self.sources, is_open=self.is_open,
                                              on_select=lambda jid, o=out: self._prepare_one(jid, o),
                                              **self.controller_kw)
                out.plan = ctl.run(now)
                freed = self._resumes(day, out)
                if out.budget_blocked:
                    break
                freed += self._prefill(day, out)
                if not freed:
                    break
            if ctl is not None and out.plan is not None:
                ctl.refresh(day, out.plan)        # gap/tiers after the last resume/prefill state changes
            return self._write(out)
        finally:
            phase.__exit__(None, None, None)
            lock.unlink(missing_ok=True)

    # ---- queue + report
    def _write(self, run: DayRun) -> DayRun:
        d = self.cfg.path("reports") / run.day
        d.mkdir(parents=True, exist_ok=True)
        queue = []
        for r in self.repo.conn.execute(
                "SELECT a.*, j.employer, j.title, j.country, j.canonical_apply_url, "
                "(SELECT engine FROM artifacts x WHERE x.job_id=a.job_id AND x.validation_status='PDF_VALIDATED' "
                "ORDER BY x.version DESC LIMIT 1) AS engine FROM applications a JOIN jobs j ON j.id=a.job_id "
                "WHERE a.day=? OR (a.day<? AND a.status IN ('SELECTED','RESUME_READY','FORM_READY','APPROVED',"
                "'SUBMITTED','SUBMISSION_UNKNOWN')) ORDER BY a.status, a.tier", (run.day, run.day)):
            rv = load_review(self.cfg, r["job_id"]) or {}
            pending = [x for x in rv.get("reasons", []) if x.startswith(("NEEDS_ANSWER", "YOU_MUST", "LOGIN",
                                                                          "RESUME_NOT"))]
            queue.append({"job_id": r["job_id"], "status": r["status"], "tier": r["tier"], "pool": r["pool"],
                          "employer": r["employer"], "title": r["title"], "country": r["country"],
                          "official_url": r["canonical_apply_url"], "package": str(package_dir(self.cfg,
                                                                                               r["job_id"])),
                          "prefill": rv.get("status"), "pending": pending, "error_code": r["error_code"],
                          "selected_day": r["day"], "resume_engine": r["engine"],
                          "tailored": bool(r["engine"]) and not str(r["engine"]).startswith("deterministic"),
                          "next": _next_action(r["status"], rv.get("status"), r["job_id"])})
        run.queue_path = d / "queue.json"
        run.queue_path.write_text(json.dumps(queue, indent=1, ensure_ascii=False), encoding="utf-8")
        md = render_markdown(run.plan, self.repo) if run.plan else f"# Daily report — {run.day}\n"
        md += "\n## Pipeline this run\n"
        untailored = [q for q in queue if q["resume_engine"] and not q["tailored"]]
        if untailored:
            md += (f"- WARNING: {len(untailored)} resume(s) were built by the deterministic engine (master wording, "
                   "only project order follows the JD; NOT tailored). Re-run with `--engine codex "
                   "--max-engine-calls N` before submitting.\n")
        md += f"- cycles: {run.cycles}; resumes: {run.resumes or '{}'}; packages: {len(run.packages)}; " \
              f"prefill: {run.prefill or 'not run'}\n"
        if run.plan and run.plan.unverified:
            md += f"- unverified official URLs (kept for review, not selected): {len(run.plan.unverified)}\n"
        if run.resume_blocked:
            md += f"- resume/package blocked (slots freed and replenished): {len(run.resume_blocked)}\n"
        if run.manual_compile:
            md += f"- waiting for manual Overleaf compile: {len(run.manual_compile)}\n"
        if run.recovery:
            rc = run.recovery
            md += (f"- recovery: integrity {rc.integrity}; stale SUBMITTED -> UNKNOWN {len(rc.stale_submitted)}; "
                   f"missing/changed PDFs requeued for rebuild {len(rc.missing_pdf)}; backup {Path(rc.backup).name if rc.backup else '-'}\n")
        for b in run.blockers:
            md += f"- BLOCKER: {b}\n"
        md += "\n## Your queue (nothing has been submitted)\n"
        for q in queue:
            md += f"- [{q['status']}] {q['tier'] or '-'} {q['country']} {q['employer']} — {q['title']}: {q['next']}\n"
        run.report_path = d / "report.md"
        run.report_path.write_text(md, encoding="utf-8")
        self.repo.event("run_day", "done", message=f"{run.day} cycles={run.cycles} packages={len(run.packages)}")
        return run


def _lock_owner_alive(lock: Path) -> bool:
    """Is the process that wrote the lock still running? Unknown owner counts as alive (conservative)."""
    import re as _re
    from job_agent.resources import pid_alive
    try:
        m = _re.search(r"pid=(\d+)", lock.read_text(encoding="utf-8"))
    except OSError:
        return True
    return True if m is None else pid_alive(int(m.group(1)))


def _acquire(lock: Path, now: datetime, stale_hours: float = 6.0) -> bool:
    """Single-run lock (O_EXCL). A lock older than `stale_hours` is from a crashed run and is replaced."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            age_h = (now.timestamp() - lock.stat().st_mtime) / 3600
        except FileNotFoundError:
            return _acquire(lock, now, stale_hours)
        if age_h < stale_hours and _lock_owner_alive(lock):
            return False            # a live run holds it (a killed run's lock is replaced at once)
        lock.unlink(missing_ok=True)
        return _acquire(lock, now, stale_hours)
    with os.fdopen(fd, "w") as f:
        f.write(f"pid={os.getpid()} started={now.isoformat()}\n")
    return True


def _next_action(status: str, prefill: str | None, jid: str) -> str:
    if status == "SELECTED":
        return "resume pending (re-run `run-day`)"
    if status == "RESUME_READY":
        if prefill == "NEEDS_HUMAN":
            return f"answer the pending questions (profile/answers.yaml or package answers.override.yaml), then " \
                   f"`apply --job-id {jid}`"
        return f"`apply --job-id {jid}` (prefill + screenshots)"
    if status == "FORM_READY":
        return f"review screenshots/review.json, then `approve --job-id {jid}`"
    if status == "APPROVED":
        return f"`submit-assist --job-id {jid}` and click Submit yourself"
    if status == "SUBMISSION_UNKNOWN":
        return f"check your email/portal, then `record --job-id {jid} --status confirmed --ref ...` or failed"
    return "none"


__all__ = ["DailyOrchestrator", "DayRun", "asdict"]

"""Application packages, hash-bound approval and confirmation recording (PLAN §6, §9).

A package (runs/packages/<job_id>/) holds the manifest, the prefill review and screenshots. Approval binds
sha256(JD, PDF, answers, official URL, fill plan). Any change to one of them invalidates the approval and
sends the application back to FORM_READY. Nothing in this module submits anything.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from job_agent.answers import Answers
from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.engines.select import is_tailored
from job_agent.tracker import TransitionError, Tracker
from job_agent.util import safe_join, sha256_file, sha256_json, sha256_text, utc_now, validate_job_id

FORBIDDEN = ["click Submit/Apply/Next on the user's behalf", "solve or bypass CAPTCHA/MFA/login",
             "answer eligibility, legal, salary or demographic questions without a confirmed answer",
             "upload anything except this job's validated PDF", "send email", "accept terms on the user's behalf",
             "open hosts outside the verified allowlist"]


class PackageError(RuntimeError):
    pass


def package_dir(cfg: AppConfig, job_id: str) -> Path:
    return safe_join(cfg.path(cfg.paths.runs), "packages", validate_job_id(job_id))


def latest_pdf_artifact(repo: Repo, job_id: str):
    return repo.conn.execute("SELECT * FROM artifacts WHERE job_id=? AND validation_status='PDF_VALIDATED' "
                             "ORDER BY version DESC LIMIT 1", (job_id,)).fetchone()


def latest_content_artifact(repo: Repo, job_id: str):
    """The job's newest cached resume content waiting for its on-demand PDF (execution.lazy_pdf)."""
    return repo.conn.execute("SELECT * FROM artifacts WHERE job_id=? AND validation_status='CONTENT_READY' "
                             "ORDER BY version DESC LIMIT 1", (job_id,)).fetchone()


def load_manifest(cfg: AppConfig, job_id: str) -> dict:
    p = package_dir(cfg, job_id) / "manifest.json"
    if not p.is_file():
        raise PackageError(f"{job_id}: no package; run `prepare` first")
    return json.loads(p.read_text(encoding="utf-8"))


def load_review(cfg: AppConfig, job_id: str) -> dict | None:
    p = package_dir(cfg, job_id) / "review.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def build_package(cfg: AppConfig, repo: Repo, job_id: str, answers: Answers,
                  allowed_hosts: list[str] | None = None, verification: dict | None = None) -> dict:
    job = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job is None:
        raise PackageError(f"{job_id}: unknown job")
    art = latest_pdf_artifact(repo, job_id)
    pend = latest_content_artifact(repo, job_id)
    pending = pend is not None and (art is None or pend["version"] > art["version"])
    if pending:                          # on-demand PDF: compiled from the cached content when you click Review
        from job_agent.resume import content_dir
        cdir = content_dir(cfg, job_id, pend["version"])
        if cdir is None:
            raise PackageError(f"{job_id}: cached resume content is missing; run the resume step again")
        _check_fact_ids(cfg, cdir / "manifest.json", cdir)
        art, pdf = pend, None
    else:
        if art is None or not art["pdf_path"] or not Path(art["pdf_path"]).is_file():
            raise PackageError(f"{job_id}: no validated one-page PDF; run the resume step first")
        pdf = Path(art["pdf_path"])
        if sha256_file(pdf) != art["pdf_hash"]:
            raise PackageError(f"{job_id}: PDF on disk differs from the validated artifact")
        check_pdf_facts(cfg, pdf)
    url = job["canonical_apply_url"] or job["source_url"]
    if not url:
        raise PackageError(f"{job_id}: no official application URL")
    d = package_dir(cfg, job_id)
    d.mkdir(parents=True, exist_ok=True)
    man = {"job_id": job_id, "employer": job["employer"], "title": job["title"], "country": job["country"],
           "location": job["location"], "official_url": url, "allowed_hosts": allowed_hosts or [],
           "discovery_source": job["source"],
           "verification": verification or {}, "pdf_path": str(pdf) if pdf else None, "pdf_hash": art["pdf_hash"],
           "pdf_pending": pending, "artifact_version": art["version"], "resume_engine": art["engine"],
           "resume_engine_version": art["engine_version"], "tailored": is_tailored(art["engine"]), "jd_hash": sha256_text(job["jd_text"] or ""),
           "answers_digest": answers.digest(), "tier": job["tier"], "visa_status": job["visa_status"],
           "language_status": job["language_status"], "forbidden_actions": FORBIDDEN, "created_at": utc_now()}
    (d / "manifest.json").write_text(json.dumps(man, indent=1, ensure_ascii=False), encoding="utf-8")
    t = Tracker(repo)
    if t.status(job_id) == "SELECTED":
        t.move(job_id, "RESUME_READY")
    return man


def unusable_fact_ids(cfg: AppConfig, fact_ids) -> list[str]:
    """Cited facts that are no longer usable now (put on hold, or no longer approved/confirmed)."""
    from job_agent.facts import FactRegistry
    p = cfg.path(cfg.paths.facts)
    ids = {str(x) for x in (fact_ids or [])}
    if not ids or not p.is_file():
        return []
    reg = FactRegistry.load(p)
    return sorted(ids - {f.id for f in reg.usable()})


def check_pdf_facts(cfg: AppConfig, pdf: Path) -> None:
    """A PDF built before a fact was put on hold must not be attached: every fact it cites must still be usable.
    The artifact's own manifest (next to the PDF) lists the cited fact IDs."""
    _check_fact_ids(cfg, Path(pdf).parent / "manifest.json", pdf)


def _check_fact_ids(cfg: AppConfig, m: Path, pdf) -> None:
    if not cfg.path(cfg.paths.facts).is_file():
        return                                       # no fact registry on this machine: nothing to compare with
    try:
        ids = json.loads(m.read_text(encoding="utf-8")).get("fact_ids")
    except (OSError, ValueError):
        raise PackageError(f"{pdf}: the resume's artifact manifest is missing; cannot check its cited facts")
    if not ids:
        raise PackageError(f"{pdf}: the resume's manifest lists no cited facts; regenerate the resume")
    bad = unusable_fact_ids(cfg, ids)
    if bad:
        raise PackageError(f"the resume cites facts that are on hold or no longer confirmed ({', '.join(bad)}); "
                           "regenerate the resume, then run `prepare`")


def package_rev(man: dict) -> str:
    """Revision of a manifest (everything but its timestamp): reviews and approvals are bound to it."""
    return sha256_json({k: v for k, v in man.items() if k != "created_at"})


def approval_hash(man: dict, review: dict, answers_digest: str, pdf_hash: str) -> str:
    return sha256_json({"jd": man["jd_hash"], "pdf": pdf_hash, "answers": answers_digest,
                        "url": man["official_url"], "plan": review.get("plan_hash"),
                        "package_rev": review.get("package_rev")})


def live_mismatch(repo: Repo, man: dict) -> str | None:
    """Compare the package with the job as it is *now* in the store (JD, URL, latest validated artifact)."""
    job = repo.conn.execute("SELECT jd_text, canonical_apply_url, source_url, status FROM jobs WHERE id=?",
                            (man["job_id"],)).fetchone()
    if job is None:
        return "job no longer exists"
    if job["status"] in ("CLOSED", "DUPLICATE", "REJECTED"):
        return f"job is {job['status']}"
    if sha256_text(job["jd_text"] or "") != man["jd_hash"]:
        return "job description changed since the package was built"
    if (job["canonical_apply_url"] or job["source_url"]) != man["official_url"]:
        return "official application URL changed"
    art = latest_pdf_artifact(repo, man["job_id"])
    if art is None or art["pdf_hash"] != man["pdf_hash"]:
        return "a newer/different validated resume exists for this job"
    return None


def resolved_pdf(repo: Repo, man: dict) -> Path:
    """The PDF to upload, re-resolved from the job's latest artifact and re-hashed at the point of use."""
    why = live_mismatch(repo, man)
    if why:
        raise PackageError(f"{man['job_id']}: {why}; run `run-day` or `prepare` again")
    pdf = Path(man["pdf_path"])
    if not pdf.is_file() or sha256_file(pdf) != man["pdf_hash"]:
        raise PackageError(f"{man['job_id']}: PDF on disk is missing or differs from the validated artifact")
    return pdf


@dataclass
class ApprovalCheck:
    ok: bool
    reason: str = ""


def approve(cfg: AppConfig, repo: Repo, job_id: str, answers: Answers, allow_untailored: bool = False) -> str:
    man, review = load_manifest(cfg, job_id), load_review(cfg, job_id)
    if not review or review.get("status") != "FORM_READY":
        raise PackageError(f"{job_id}: prefill review is not FORM_READY "
                           f"({(review or {}).get('status', 'missing')}); resolve it and re-run `apply`")
    t = Tracker(repo)
    if t.status(job_id) != "FORM_READY":
        raise PackageError(f"{job_id}: application is {t.status(job_id)}, expected FORM_READY")
    if review.get("package_rev") != package_rev(man):
        raise PackageError(f"{job_id}: the prefill review belongs to a different package revision; re-run `apply`")
    why = live_mismatch(repo, man)
    if why:
        raise PackageError(f"{job_id}: {why}; re-run `prepare`/`apply`")
    pdf_now = sha256_file(Path(man["pdf_path"]))
    if pdf_now != man["pdf_hash"] or answers.digest() != man["answers_digest"]:
        raise PackageError(f"{job_id}: PDF or answers changed after prepare; run prepare/apply again")
    art = latest_pdf_artifact(repo, job_id)
    if not is_tailored(art["engine"] if art else None) and not allow_untailored:
        raise PackageError(f"{job_id}: the resume was built by the {art['engine'] if art else 'unknown'} engine "
                           "(master wording, NOT tailored to this JD). Rebuild it with `resume --job-id ... --engine "
                           "codex` (then prepare/apply), or pass --allow-untailored to approve it as is")
    h = approval_hash(man, review, answers.digest(), pdf_now)
    t.move(job_id, "APPROVED")
    t.set_approval(job_id, h)
    (package_dir(cfg, job_id) / "approval.json").write_text(
        json.dumps({"job_id": job_id, "approved_hash": h, "approved_at": utc_now(),
                    "binds": ["jd_hash", "pdf_hash", "answers_digest", "official_url", "plan_hash",
                              "package_rev", "live job JD/URL/artifact"]}, indent=1),
        encoding="utf-8")
    repo.event("approval", "APPROVED", job_id=job_id, message=h[:16])
    return h


def check_approval(cfg: AppConfig, repo: Repo, job_id: str, answers: Answers) -> ApprovalCheck:
    """Recompute the approval hash; on any mismatch the approval is revoked (APPROVED -> FORM_READY)."""
    row = repo.conn.execute("SELECT status, approved_hash FROM applications WHERE job_id=?", (job_id,)).fetchone()
    if row is None or row["status"] != "APPROVED" or not row["approved_hash"]:
        return ApprovalCheck(False, f"not approved (status {row['status'] if row else None})")
    man, review = load_manifest(cfg, job_id), load_review(cfg, job_id) or {}
    pdf = Path(man["pdf_path"])
    pdf_now = sha256_file(pdf) if pdf.is_file() else "missing"
    live = live_mismatch(repo, man)
    if live or review.get("package_rev") != package_rev(man) or             approval_hash(man, review, answers.digest(), pdf_now) != row["approved_hash"]:
        t = Tracker(repo)
        t.move(job_id, "FORM_READY", error_code="APPROVAL_INVALIDATED")
        t.set_approval(job_id, None)
        repo.event("approval", "INVALIDATED", job_id=job_id, message=live or "JD/PDF/answers/URL/plan changed")
        return ApprovalCheck(False, "approval invalidated: " + (live or "JD, PDF, answers, URL, fill plan or "
                                                                 "package revision changed"))
    return ApprovalCheck(True)


def record_prefill(repo: Repo, job_id: str, status: str, reasons: list[str]) -> str:
    """Map a prefill outcome onto the application state machine. Returns the new application status."""
    t = Tracker(repo)
    cur = t.status(job_id)
    if cur == "BLOCKED" and status in ("FORM_READY", "NEEDS_HUMAN"):
        # an earlier run was blocked (e.g. a check that was later corrected) and this run got past it: back into
        # the active pipeline, so a submission from this window can still be recorded exactly once
        t.move(job_id, "SELECTED", error_code="UNBLOCKED_BY_RERUN")
        cur = "SELECTED"
    if cur == "SELECTED":
        t.move(job_id, "RESUME_READY")
        cur = "RESUME_READY"
    code = (reasons[0].split(":")[0] if reasons else status)[:60]
    if status == "FORM_READY":
        if cur == "RESUME_READY":
            t.move(job_id, "FORM_READY")
        elif cur == "APPROVED":                       # re-prefill after approval: approval no longer valid
            t.move(job_id, "FORM_READY", error_code="REPREFILLED")
            t.set_approval(job_id, None)
    elif status == "CLOSED" and cur in ("RESUME_READY", "FORM_READY", "APPROVED"):
        t.move(job_id, "CLOSED", error_code="LISTING_CLOSED")
    elif status == "BLOCKED" and cur in ("RESUME_READY", "FORM_READY", "APPROVED"):
        t.move(job_id, "BLOCKED", error_code=code)
    elif status == "NEEDS_HUMAN":
        if cur == "FORM_READY":
            t.move(job_id, "RESUME_READY", error_code=code)
        repo.conn.execute("UPDATE applications SET error_code=? WHERE job_id=?", (code, job_id))
        repo.conn.commit()
    repo.event("prefill", status, job_id=job_id, message="; ".join(reasons)[:1500])
    return t.status(job_id)


ATTEMPT_FILE = "assist_attempt.json"


def claim_assist(cfg: AppConfig, job_id: str, phase: str = "review") -> str:
    """Write the attempt marker atomically and return its owner id (never re-read from disk)."""
    import secrets
    owner = secrets.token_hex(8)
    p = package_dir(cfg, job_id) / ATTEMPT_FILE
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"job_id": job_id, "phase": phase, "started_at": utc_now(), "pid": os.getpid(),
                               "attempt_id": owner, "heartbeat_at": utc_now(), "submit_requests": 0}),
                   encoding="utf-8")
    os.replace(tmp, p)
    return owner


def begin_assist(cfg: AppConfig, job_id: str, phase: str = "review") -> Path:
    """Persist the attempt *before* the browser is handed to the human, so a crash mid-submit is recovered as
    SUBMISSION_UNKNOWN (slot reserved, never retried) instead of leaving a reusable approval."""
    claim_assist(cfg, job_id, phase)
    return package_dir(cfg, job_id) / ATTEMPT_FILE


def attempt_id(p: Path) -> str | None:
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("attempt_id")
    except (OSError, ValueError):
        return None


def update_assist(cfg: AppConfig, job_id: str, submit_requests: int, owner: str | None = None) -> None:
    """Heartbeat from the watcher: still alive, and how many real submit requests it has seen so far. With
    `owner`, only the attempt that this process started is updated."""
    p = package_dir(cfg, job_id) / ATTEMPT_FILE
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if owner is not None and d.get("attempt_id") != owner:
        return
    d.update(heartbeat_at=utc_now(), submit_requests=max(int(d.get("submit_requests") or 0), submit_requests))
    p.write_text(json.dumps(d), encoding="utf-8")


def unacknowledged_interruptions(cfg: AppConfig, job_id: str) -> list[Path]:
    """Interrupted review windows (archived by `recover`) the user has not answered with `record` yet."""
    d = package_dir(cfg, job_id)
    return sorted(p for p in d.glob("assist_attempt.interrupted-*.json") if not p.name.endswith(".acknowledged.json"))


def acknowledge_interruptions(cfg: AppConfig, job_id: str) -> int:
    files = unacknowledged_interruptions(cfg, job_id)
    for p in files:
        p.replace(p.with_name(p.stem + ".acknowledged.json"))
    return len(files)


def attempt_state(cfg: AppConfig, job_id: str, alive=None) -> str:
    """none | live (its watcher process is running) | dead (interrupted: watcher gone, marker left behind)."""
    from job_agent.resources import pid_alive
    p = package_dir(cfg, job_id) / ATTEMPT_FILE
    if not p.is_file():
        return "none"
    try:
        pid = json.loads(p.read_text(encoding="utf-8")).get("pid")
    except (OSError, ValueError):
        pid = None
    return "live" if (alive or pid_alive)(pid) else "dead"


def interruption_reason(cfg: AppConfig, repo: Repo, job_id: str) -> str | None:
    """Why this job's form must not be opened (by any entry point) until the user settles a previous window."""
    st = attempt_state(cfg, job_id)
    if st != "none":
        return f"a review window is {'still open' if st == 'live' else 'interrupted (marker left behind)'}"
    if unacknowledged_interruptions(cfg, job_id):
        return "an interrupted review window has not been answered with `record` yet"
    row = repo.conn.execute("SELECT status, error_code FROM applications WHERE job_id=?", (job_id,)).fetchone()
    if row and (row["status"] == "SUBMISSION_UNKNOWN" or (row["error_code"] or "").startswith("ASSIST_INTERRUPTED")):
        return f"{row['status']} ({row['error_code']}): the last window may have been used to submit"
    return None


def end_assist(cfg: AppConfig, job_id: str, owner: str | None = None) -> None:
    """Remove the attempt marker; with `owner`, only if it is still this process's own attempt."""
    p = package_dir(cfg, job_id) / ATTEMPT_FILE
    if owner is not None and attempt_id(p) != owner:
        return
    p.unlink(missing_ok=True)


def record_assist(repo: Repo, job_id: str, outcome: str, evidence: str, url: str = "",
                  screenshot: str | None = None) -> str:
    t = Tracker(repo)
    if t.status(job_id) == "CONFIRMED":
        # the user already recorded this submission (e.g. while this review window was still open): keep it, and
        # keep what the window observed as extra evidence instead of failing the tab
        repo.event("submit_assist", f"{outcome}_AFTER_CONFIRMED", job_id=job_id,
                   message=f"{evidence[:300]} {screenshot or ''}")
        return "CONFIRMED"
    if outcome == "CONFIRMED":
        t.move(job_id, "SUBMITTED")
        ref = f"confirmation-page:{sha256_text(evidence + '|' + url)[:16]}"
        t.move(job_id, "CONFIRMED", confirmation_ref=ref)
    elif outcome == "SUBMISSION_UNKNOWN":
        t.move(job_id, "SUBMISSION_UNKNOWN", error_code="NO_CONFIRMATION_RECOGNIZED")
    repo.event("submit_assist", outcome, job_id=job_id, message=f"{evidence[:300]} {screenshot or ''}")
    return t.status(job_id)


TOOL_INFERRED_UNKNOWN = {"NO_CONFIRMATION_RECOGNIZED", "ASSIST_INTERRUPTED"}


def record_manual(repo: Repo, job_id: str, status: str, ref: str | None = None, interrupted: bool = False,
                  overrides_own_unknown: bool = False) -> str:
    """User-reported outcome (`record` command). CONFIRMED needs a reference (email id, confirmation no.)."""
    t = Tracker(repo)
    cur = t.status(job_id)
    status = status.upper()
    if status == "CONFIRMED":
        if not ref or not ref.strip():
            raise TransitionError("record --status confirmed needs --ref (confirmation email/page reference)")
        if cur in ("APPROVED", "RESUME_READY", "FORM_READY", "CLOSED"):
            t.move(job_id, "SUBMITTED")            # submitted by hand in the review window; recorded once
        # stored as the user's own attestation, distinguishable from a browser-observed confirmation page
        t.move(job_id, "CONFIRMED", confirmation_ref=f"user-attested:{ref.strip()[:200]}", user_confirmed=True)
    elif status == "FAILED":
        t.move(job_id, "FAILED", error_code="USER_REPORTED_FAILED")
    elif status == "SUBMISSION_UNKNOWN":
        t.move(job_id, "SUBMISSION_UNKNOWN", error_code="USER_REPORTED_UNKNOWN")
    elif status == "WITHDRAWN":
        t.move(job_id, "WITHDRAWN")
    elif status == "NOT_SUBMITTED":
        row = repo.conn.execute("SELECT error_code FROM applications WHERE job_id=?", (job_id,)).fetchone()
        code = row["error_code"] if row else None
        # a tool-inferred unknown is corrected by the user's statement; the user's OWN earlier "unknown" only with
        # the explicit `record --status not-submitted --overrides-own-unknown` (no accidental flip)
        own = code == "USER_REPORTED_UNKNOWN" and overrides_own_unknown
        if cur == "SUBMISSION_UNKNOWN" and (code in TOOL_INFERRED_UNKNOWN or own):
            t.move(job_id, "RESUME_READY")
        elif code == "ASSIST_INTERRUPTED_UNVERIFIED" or (code or "").startswith("PDF_MISSING") and interrupted:
            if cur == "BLOCKED":
                t.move(job_id, "SELECTED")
                t.move(job_id, "RESUME_READY")
        else:
            raise TransitionError("not-submitted only corrects an outcome the tool inferred after an interrupted "
                                  f"or unrecognized review window (current: {cur}, {code})")
        repo.conn.execute("UPDATE applications SET submitted_at=NULL, error_code=NULL WHERE job_id=?", (job_id,))
        repo.conn.commit()
        ref = f"user-attested: nothing was submitted. {ref or ''}".strip()
    else:
        raise TransitionError(f"unsupported status {status}")
    repo.event("record", status, job_id=job_id, message=ref or "")
    return t.status(job_id)

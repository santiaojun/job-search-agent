"""Backups, integrity checks and crash recovery (PLAN §11 Phase 6). Local files only; nothing is sent anywhere.

Recovery rules:
- SUBMITTED without a confirmation for more than `stale_hours` -> SUBMISSION_UNKNOWN (slot stays reserved and
  is never retried automatically; the user verifies and records the outcome).
- An active application whose validated PDF disappeared goes back through the resume step (a new version is
  created; old versions are never overwritten).
- A package whose PDF hash no longer matches loses its approval (checked again before any submit-assist).
- An interrupted review window (its watcher process is gone, e.g. killed under memory pressure): if the watcher
  saw a real submit request, or the session predates that tracking -> SUBMISSION_UNKNOWN (slot reserved, never
  retried). If it saw none -> ASSIST_INTERRUPTED_UNVERIFIED: not a submission and not counted, but the form is not
  reopened until the user states `record --status not-submitted` (the orphaned window could have been used).
  Form autosave requests, a closed or disconnected browser and the watcher's death are never a submission.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from job_agent.db import Repo
from job_agent.tracker import Tracker
from job_agent.util import sha256_file


@dataclass
class RecoveryReport:
    integrity: str = "unknown"
    stale_submitted: list[str] = field(default_factory=list)
    missing_pdf: list[str] = field(default_factory=list)
    interrupted_unverified: list[str] = field(default_factory=list)
    backup: str | None = None
    notes: list[str] = field(default_factory=list)


def backup_db(db_path: Path, backups_dir: Path, day: str, keep: int = 14) -> Path:
    """Consistent online copy via the SQLite backup API; one per day, newest `keep` retained."""
    backups_dir.mkdir(parents=True, exist_ok=True)
    out = backups_dir / f"jobs-{day}.sqlite3"
    src = sqlite3.connect(str(db_path))
    try:
        dst = sqlite3.connect(str(out))
        with dst:
            src.backup(dst)
        dst.close()
    finally:
        src.close()
    # retention applies to dated daily backups only; pre-restore safety copies are never pruned here
    olds = sorted(p for p in backups_dir.glob("jobs-*.sqlite3") if re.fullmatch(r"jobs-\d{4}-\d{2}-\d{2}\.sqlite3", p.name))
    for p in olds[:-keep]:
        p.unlink()
    return out


def restore_db(backup: Path, db_path: Path) -> Path:
    """Restore a backup over the DB. The current DB is first saved next to it as *.before-restore."""
    if not backup.is_file():
        raise FileNotFoundError(backup)
    chk = sqlite3.connect(str(backup))
    try:
        if chk.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("backup failed integrity_check; not restored")
    finally:
        chk.close()
    if db_path.exists():                       # unique safety copy per restore (never overwritten)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup_db(db_path, db_path.parent / "backups", f"before-restore-{stamp}", keep=100000)
    src, dst = sqlite3.connect(str(backup)), sqlite3.connect(str(db_path))
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()
    return db_path


def recover(repo: Repo, db_path: Path, backups_dir: Path, day: str, now: datetime | None = None,
            stale_hours: float = 2.0, do_backup: bool = True, packages_root: Path | None = None,
            alive=None) -> RecoveryReport:
    now = now or datetime.now(timezone.utc)
    rep = RecoveryReport()
    rep.integrity = repo.conn.execute("PRAGMA integrity_check").fetchone()[0]
    if rep.integrity != "ok":
        rep.notes.append("DB integrity check failed: restore the latest backup with `restore --file ...`")
        return rep
    t = Tracker(repo)
    cutoff = (now - timedelta(hours=stale_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for r in repo.conn.execute("SELECT job_id FROM applications WHERE status='SUBMITTED' AND confirmation_ref IS NULL "
                               "AND COALESCE(submitted_at, updated_at) < ?", (cutoff,)).fetchall():
        t.move(r["job_id"], "SUBMISSION_UNKNOWN", error_code="NO_CONFIRMATION_AFTER_SUBMIT")
        rep.stale_submitted.append(r["job_id"])
    if packages_root is not None:
        # a review/submit window that never recorded its outcome (crash, kill, low memory)
        import json as _json
        from job_agent import resources
        alive = alive or resources.pid_alive
        lock = resources.browser_lock()
        browser_busy = lock is not None and lock.holder() is not None
        for r in repo.conn.execute("SELECT job_id, status FROM applications WHERE status IN "
                                   "('APPROVED','FORM_READY','RESUME_READY','BLOCKED')").fetchall():
            att = packages_root / r["job_id"] / "assist_attempt.json"
            if not att.is_file():
                continue
            try:
                d = _json.loads(att.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                d = {}
            if d.get("pid"):
                dead = not alive(d["pid"])
            else:                                   # older marker without a pid: age, or no live browser owner
                dead = (now.timestamp() - att.stat().st_mtime) / 3600 >= stale_hours or not browser_busy
            if not dead:
                continue
            seen = d.get("submit_requests")
            if seen is None or seen > 0 or d.get("phase") == "submit" or r["status"] == "APPROVED":
                t.move(r["job_id"], "SUBMISSION_UNKNOWN", error_code="ASSIST_INTERRUPTED")
                rep.stale_submitted.append(r["job_id"])
            else:
                repo.conn.execute("UPDATE applications SET error_code='ASSIST_INTERRUPTED_UNVERIFIED' WHERE job_id=?",
                                  (r["job_id"],))
                repo.conn.commit()
                rep.interrupted_unverified.append(r["job_id"])
            att.replace(att.with_name(f"assist_attempt.interrupted-{now.strftime('%Y%m%dT%H%M%SZ')}.json"))
    for r in repo.conn.execute("SELECT a.job_id, a.status FROM applications a WHERE a.status IN "
                               "('RESUME_READY','FORM_READY','APPROVED')").fetchall():
        art = repo.conn.execute("SELECT pdf_path, pdf_hash FROM artifacts WHERE job_id=? AND "
                                "validation_status='PDF_VALIDATED' ORDER BY version DESC LIMIT 1",
                                (r["job_id"],)).fetchone()
        ok = art is not None and art["pdf_path"] and Path(art["pdf_path"]).is_file() and \
            sha256_file(Path(art["pdf_path"])) == art["pdf_hash"]
        if not ok:
            jid = r["job_id"]
            rep.missing_pdf.append(jid)
            # Requeue for the resume step: approval and the prefill review no longer describe a valid PDF.
            if r["status"] == "APPROVED":
                t.move(jid, "FORM_READY", error_code="PDF_MISSING_OR_CHANGED")
                t.set_approval(jid, None)
            if t.status(jid) == "FORM_READY":
                t.move(jid, "RESUME_READY", error_code="PDF_MISSING_OR_CHANGED")
            if packages_root is not None:
                pkg = packages_root / jid
                for name in ("review.json", "approval.json"):
                    f = pkg / name
                    if f.is_file():
                        f.replace(pkg / f"{name}.stale-{now.strftime('%Y%m%dT%H%M%SZ')}")
    if rep.stale_submitted:
        rep.notes.append(f"{len(rep.stale_submitted)} submitted/interrupted without confirmation -> SUBMISSION_UNKNOWN; verify "
                         "each (confirmation email/page) and `record` the outcome")
    if rep.interrupted_unverified:
        rep.notes.append(f"{len(rep.interrupted_unverified)} review window(s) interrupted with no submission seen; "
                         "if you did not submit, `record --status not-submitted` before reopening")
    if do_backup and db_path.is_file():
        rep.backup = str(backup_db(db_path, backups_dir, day))
    repo.event("recover", rep.integrity, message=f"stale={len(rep.stale_submitted)} missing_pdf={len(rep.missing_pdf)}")
    return rep


def dry_run_selections(repo, packages_root: Path | None = None) -> list[str]:
    """Applications that only ever were offline dry runs: never approved/submitted, and the latest resume came
    from an offline engine (deterministic). Nothing was sent to any employer for these. A job that ever had a
    review window (attempt marker, interruption record, submit-assist event) or an unverified interruption is
    never a dry run: it may have been submitted by hand."""
    from job_agent.engines.select import is_tailored
    out = []
    for r in repo.conn.execute(
            "SELECT a.job_id, a.approved_hash, a.submitted_at, a.error_code, (SELECT engine FROM artifacts x WHERE "
            "x.job_id=a.job_id ORDER BY x.version DESC LIMIT 1) AS engine, (SELECT COUNT(*) FROM events e WHERE "
            "e.job_id=a.job_id AND e.stage IN ('submit_assist','resume_replace')) AS windows FROM applications a "
            "WHERE a.status IN ('SELECTED','RESUME_READY')"):
        if not (r["engine"] and not is_tailored(r["engine"]) and not r["approved_hash"] and not r["submitted_at"]):
            continue
        if r["windows"] or (r["error_code"] or "").startswith("ASSIST_INTERRUPTED"):
            continue
        if packages_root is not None and any((packages_root / r["job_id"]).glob("assist_attempt*")):
            continue
        out.append(r["job_id"])
    return out


def reset_dry_run(repo, packages_root: Path, stamp: str) -> list[str]:
    """Release dry-run selections so their jobs can be selected for real. The application row is removed
    (a dry-run selection is not an application); its package moves to packages/_dry_run_archive/<stamp>/,
    resume artifacts are kept, and an event records each reset."""
    ids = dry_run_selections(repo, packages_root)
    arch = packages_root / "_dry_run_archive" / stamp
    for jid in ids:
        d = packages_root / jid
        if d.is_dir():
            arch.mkdir(parents=True, exist_ok=True)
            d.rename(arch / jid)
        with repo.tx():
            repo.conn.execute("DELETE FROM applications WHERE job_id=? AND status IN ('SELECTED','RESUME_READY') "
                              "AND approved_hash IS NULL AND submitted_at IS NULL", (jid,))
        repo.event("dry_run_reset", "RELEASED", job_id=jid, message="offline dry-run selection released")
    return ids

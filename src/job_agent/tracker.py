"""Application state machine (PLAN §6). Only CONFIRMED counts toward the daily target.

SUBMISSION_UNKNOWN keeps its slot reserved and can only move to CONFIRMED or FAILED after verification by
the user. It is never retried automatically.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from job_agent.db import Repo
from job_agent.util import utc_now

ACTIVE = {"SELECTED", "RESUME_READY", "FORM_READY", "APPROVED", "SUBMITTED"}
RESERVED = {"SUBMISSION_UNKNOWN"}
TERMINAL_OK = {"CONFIRMED"}
FREED = {"FAILED", "CLOSED", "BLOCKED", "WITHDRAWN"}          # slot goes back to the replenishment loop

TRANSITIONS: dict[str, set[str]] = {
    "SELECTED": {"RESUME_READY", "BLOCKED", "CLOSED", "FAILED", "WITHDRAWN"},
    # SUBMITTED / SUBMISSION_UNKNOWN from RESUME_READY/FORM_READY: the human submitted in the headed review
    # window before running `approve`; the submission is recorded once so it is never repeated.
    "RESUME_READY": {"FORM_READY", "BLOCKED", "CLOSED", "FAILED", "WITHDRAWN", "SUBMITTED", "SUBMISSION_UNKNOWN"},
    "FORM_READY": {"APPROVED", "BLOCKED", "CLOSED", "FAILED", "WITHDRAWN", "RESUME_READY", "SUBMITTED",
                   "SUBMISSION_UNKNOWN"},
    "APPROVED": {"SUBMITTED", "SUBMISSION_UNKNOWN", "FORM_READY", "BLOCKED", "CLOSED", "WITHDRAWN"},
    "SUBMITTED": {"CONFIRMED", "SUBMISSION_UNKNOWN", "FAILED"},
    # -> RESUME_READY only through `record --status not-submitted`: the user's own statement that nothing was
    # submitted, accepted only when the tool (not the user) had inferred the unknown outcome.
    "SUBMISSION_UNKNOWN": {"CONFIRMED", "FAILED", "RESUME_READY"},
    # BLOCKED -> SUBMISSION_UNKNOWN: a later review window on that job was interrupted after a submit request
    "BLOCKED": {"SELECTED", "WITHDRAWN", "SUBMISSION_UNKNOWN"},
    # CLOSED -> SUBMITTED / SUBMISSION_UNKNOWN: the listing was marked closed while the user's review window was
    # open and a submission was observed there; it is recorded (never lost), and the form is never reopened
    "CLOSED": {"SUBMITTED", "SUBMISSION_UNKNOWN"},
    "CONFIRMED": set(), "FAILED": set(), "WITHDRAWN": set(),
}


class TransitionError(ValueError):
    pass


class Tracker:
    def __init__(self, repo: Repo):
        self.repo, self.conn = repo, repo.conn

    def occupied(self, day: str, tz: str = "America/Los_Angeles") -> int:
        """Slots taken on `day`: confirmed that day, reserved (SUBMISSION_UNKNOWN) and active work."""
        keep = TERMINAL_OK | RESERVED | ACTIVE
        return sum(n for by in self.counts(day, tz).values() for st, n in by.items() if st in keep)

    def select(self, job_id: str, day: str, pool: str, tier: str | None, cap: int | None = None,
               tz: str = "America/Los_Angeles") -> bool:
        """Reserve a job for today's pipeline. A job can only ever have one application (UNIQUE job_id). With
        `cap` (the daily target), capacity is re-counted inside the same IMMEDIATE transaction as the insert, so
        two planners can never fill more than the target between them."""
        with self.repo.tx():
            if cap is not None and self.occupied(day, tz) >= cap:
                return False
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO applications(job_id, day, pool, tier, status, updated_at) VALUES (?,?,?,?,?,?)",
                (job_id, day, pool, tier, "SELECTED", utc_now()))
        if cur.rowcount:
            self.repo.event("select", "SELECTED", job_id=job_id, message=f"{day} {pool} {tier}")
        return bool(cur.rowcount)

    def status(self, job_id: str) -> str | None:
        row = self.conn.execute("SELECT status FROM applications WHERE job_id=?", (job_id,)).fetchone()
        return row["status"] if row else None

    def move(self, job_id: str, new: str, *, confirmation_ref: str | None = None, error_code: str | None = None,
             user_confirmed: bool = False, expect: str | None = None, count_on_submission_day: bool = False) -> None:
        """Atomic, conditional transition: the state is read and updated in one IMMEDIATE transaction and the
        UPDATE only applies if the state is still the one validated (no lost updates between processes)."""
        if new == "CONFIRMED" and not (confirmation_ref or user_confirmed):
            raise TransitionError("CONFIRMED requires a confirmation reference or explicit user confirmation")
        with self.repo.tx():
            row = self.conn.execute("SELECT status FROM applications WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise TransitionError(f"{job_id}: no application")
            cur = row["status"]
            if expect is not None and cur != expect:
                raise TransitionError(f"{job_id}: expected {expect}, found {cur}")
            if new == cur and new in ("RESUME_READY", "FORM_READY", "BLOCKED"):
                return                                   # idempotent re-run of the same step
            if new not in TRANSITIONS.get(cur, set()):
                raise TransitionError(f"{job_id}: {cur} -> {new} not allowed")
            now = utc_now()
            n = self.conn.execute(
                "UPDATE applications SET status=?, confirmation_ref=COALESCE(?, confirmation_ref), "
                "error_code=COALESCE(?, error_code), submitted_at=CASE WHEN ? IN ('SUBMITTED','SUBMISSION_UNKNOWN',"
                "'CONFIRMED') AND submitted_at IS NULL THEN ? ELSE submitted_at END, "
                "confirmed_at=CASE WHEN ?='CONFIRMED' THEN (CASE WHEN ? THEN COALESCE(submitted_at, ?) ELSE ? END) "
                "ELSE confirmed_at END, updated_at=? WHERE job_id=? AND status=?",
                (new, confirmation_ref, error_code, new, now, new, 1 if count_on_submission_day else 0, now, now, now,
                 job_id, cur)).rowcount
            if n != 1:
                raise TransitionError(f"{job_id}: concurrent state change ({cur} -> {new} lost)")
        self.repo.event("application", new, job_id=job_id, message=error_code or confirmation_ref or "")

    def set_approval(self, job_id: str, approved_hash: str | None) -> None:
        with self.repo.tx():
            self.conn.execute("UPDATE applications SET approved_hash=?, approved_at=?, updated_at=? WHERE job_id=?",
                              (approved_hash, utc_now() if approved_hash else None, utc_now(), job_id))

    def counts(self, day: str, tz: str = "America/Los_Angeles") -> dict[str, dict[str, int]]:
        """Capacity for `day`. CONFIRMED counts on the day it was confirmed (in `tz`). Open work (active or
        SUBMISSION_UNKNOWN) occupies today's capacity whatever day it was selected, so an unfinished queue is
        carried over instead of being duplicated by a fresh 30 every day."""
        out: dict[str, dict[str, int]] = {"US": {}, "INTL": {}}
        zone = ZoneInfo(tz)
        for r in self.conn.execute("SELECT pool, status, day, confirmed_at, updated_at FROM applications"):
            st = r["status"]
            if st in TERMINAL_OK:
                ts = r["confirmed_at"] or r["updated_at"]
                try:
                    cday = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(zone).strftime("%Y-%m-%d")
                except (ValueError, AttributeError):
                    cday = r["day"]
                if cday != day:
                    continue
            elif st in ACTIVE or st in RESERVED:
                if r["day"] > day:
                    continue                             # selected for a later day (replays of old days)
            elif r["day"] != day:
                continue                                 # freed rows only matter for their own day's report
            d = out.setdefault(r["pool"], {})
            d[st] = d.get(st, 0) + 1
        return out

"""Reconcile classified mail with application records (read-only mail, conservative state changes).

Confirmation emails:
- A match needs the employer (name in subject/sender/body, or the sender's own domain) AND either the job title,
  the requisition ID, or "the only application at that employer"; the email must arrive after the application
  was prepared (within ``match_window_days``) and be addressed to the monitored account.
- Exactly one candidate may match; anything ambiguous goes to review and changes nothing.
- SUBMITTED / SUBMISSION_UNKNOWN -> CONFIRMED (ref ``email:<message id>``). An application our records show as
  not submitted is flagged for review (the user may have submitted by hand) and is never changed automatically.
- Each message is processed once (UNIQUE account+message_id); a second confirmation for an already confirmed
  application is recorded as evidence and never counted again.
- A missing email never means failure and nothing is ever resubmitted.

OA / interview emails are matched to an application when possible and kept even when unmatched. Repeated
invitations dedupe by an assessment key; a changed deadline produces one "deadline updated" notice.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.mail.classify import MailFacts, classify
from job_agent.mail.message import MailMessage
from job_agent.normalize import employer_norm, title_match_key
from job_agent.tracker import TransitionError, Tracker
from job_agent.util import sha256_text, utc_now

CANDIDATE_STATUSES = ("RESUME_READY", "FORM_READY", "APPROVED", "SUBMITTED", "SUBMISSION_UNKNOWN", "CONFIRMED")
GENERIC_TITLE_WORDS = {"the", "a", "an", "and", "of", "i", "ii", "1", "2", "2026", "2027", "2028"}


@dataclass
class ReconcileResult:
    processed: int = 0
    already_seen: int = 0
    ignored: int = 0
    confirmed: list[str] = field(default_factory=list)
    duplicate_confirmations: list[str] = field(default_factory=list)
    needs_review: list[dict] = field(default_factory=list)
    invitations: list[dict] = field(default_factory=list)
    rejections: int = 0
    notices: int = 0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _words(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (s or "").lower()))


def employer_hit(job: dict, msg: MailMessage, facts: MailFacts) -> str | None:
    emp = job["employer_norm"]
    if not emp or len(emp) < 2:
        return None
    if any(employer_norm(c) == emp for c in facts.companies):
        return "company_name"
    hay = " " + " ".join(re.findall(r"[a-z0-9]+", f"{msg.subject} {msg.from_name} {msg.body[:3000]}".lower())) + " "
    if len(emp) >= 3 and f" {emp} " in hay:
        return "employer_in_text"
    label = msg.from_domain.split(".")[-2] if msg.from_domain.count(".") >= 1 else ""
    if label and label == emp.replace(" ", ""):
        return "sender_domain"
    return None


def title_hit(job: dict, msg: MailMessage, facts: MailFacts) -> bool:
    key = _words(title_match_key(job["title"])) - GENERIC_TITLE_WORDS
    if not key:
        return False
    if facts.role and _words(title_match_key(facts.role)) - GENERIC_TITLE_WORDS == key:
        return True
    text = _words(title_match_key(f"{msg.subject} {msg.body[:4000]}"))
    return len(key & text) / len(key) >= 0.85


def role_conflicts(job: dict, facts: MailFacts) -> bool:
    """The email names a role that is clearly not this job's title."""
    if not facts.role:
        return False
    a = _words(title_match_key(facts.role)) - GENERIC_TITLE_WORDS
    b = _words(title_match_key(job["title"])) - GENERIC_TITLE_WORDS
    return bool(a and b) and len(a & b) / max(1, len(a | b)) < 0.5


def req_hit(job: dict, facts: MailFacts, msg: MailMessage) -> bool:
    req = (job.get("requisition_id") or "").upper()
    if not req or req.startswith(("GH-",)) or len(req) < 4:
        return False
    return req in facts.requisition_ids or req in msg.body.upper()


class Reconciler:
    def __init__(self, cfg: AppConfig, repo: Repo, account: str, notifier=None):
        self.cfg, self.repo, self.account = cfg, repo, (account or "").lower()
        self.tracker = Tracker(repo)
        self.notifier = notifier

    # ------------------------------------------------------------ helpers
    def _apps(self) -> list[dict]:
        q = ("SELECT a.job_id, a.status, a.submitted_at, a.approved_at, a.updated_at, a.confirmation_ref, j.employer, "
             "j.employer_norm, j.title, j.requisition_id, j.country, j.canonical_apply_url FROM applications a JOIN "
             "jobs j ON j.id=a.job_id WHERE a.status IN (%s)" % ",".join("?" * len(CANDIDATE_STATUSES)))
        return [dict(r) for r in self.repo.conn.execute(q, CANDIDATE_STATUSES)]

    def _time_ok(self, app: dict, msg: MailMessage) -> bool:
        if not msg.received_at:
            return False
        ref = app.get("submitted_at") or app.get("approved_at") or app.get("updated_at")
        if not ref:
            return False
        r = datetime.fromisoformat(msg.received_at.replace("Z", "+00:00"))
        a = datetime.fromisoformat(ref.replace("Z", "+00:00"))
        return a - timedelta(hours=2) <= r <= a + timedelta(days=self.cfg.mail.match_window_days)

    def _seen(self, msg: MailMessage) -> bool:
        return self.repo.conn.execute("SELECT 1 FROM mail_events WHERE account=? AND message_id=?",
                                      (self.account, msg.message_id)).fetchone() is not None

    def _store(self, msg: MailMessage, f: MailFacts, status: str, job_id: str | None = None, rule: str = "",
               assessment_key: str | None = None) -> None:
        with self.repo.tx():
            self.repo.conn.execute(
                "INSERT OR IGNORE INTO mail_events(account, message_id, kind, received_at, company, role, platform, "
                "requisition_ids, deadline_raw, deadline_utc, deadline_tz, deadline_note, assessment_key, job_id, "
                "match_rule, status, source_ref, links, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.account, msg.message_id, f.kind, msg.received_at, (f.companies or [None])[0], f.role,
                 f.platform, json.dumps(f.requisition_ids), f.deadline_raw, f.deadline_utc, f.deadline_tz,
                 f.deadline_note, assessment_key, job_id, rule, status, gmail_link(msg.message_id),
                 json.dumps(f.assessment_links[:5]), utc_now()))

    # ------------------------------------------------------------ main
    def process(self, messages: list[MailMessage]) -> ReconcileResult:
        res = ReconcileResult()
        for msg in messages:
            if not msg.message_id:
                continue
            if self._seen(msg):
                res.already_seen += 1
                continue
            res.processed += 1
            f = classify(msg)
            if f.kind == "OTHER":
                res.ignored += 1                    # unrelated mail is not stored
                continue
            if f.kind == "CONFIRMATION":
                self._confirmation(msg, f, res)
            elif f.kind in ("OA", "INTERVIEW"):
                self._invitation(msg, f, res)
            else:
                job, rule = self._match_any(msg, f)
                self._store(msg, f, "recorded", job, rule)
                res.rejections += 1
        return res

    def _candidates(self, msg: MailMessage, f: MailFacts) -> list[tuple[dict, str, bool, bool, bool]]:
        out = []
        for app in self._apps():
            rule = employer_hit(app, msg, f)
            if rule:
                out.append((app, rule, title_hit(app, msg, f), req_hit(app, f, msg), self._time_ok(app, msg)))
        return out

    def _match_any(self, msg: MailMessage, f: MailFacts) -> tuple[str | None, str]:
        c = self._candidates(msg, f)
        strong = [x for x in c if x[2] or x[3]]
        pick = strong if strong else c
        if len(pick) == 1:
            return pick[0][0]["job_id"], pick[0][1] + ("+title" if pick[0][2] else "") + ("+req" if pick[0][3] else "")
        return None, "ambiguous" if pick else "unmatched"

    def _confirmation(self, msg: MailMessage, f: MailFacts, res: ReconcileResult) -> None:
        if self.account and self.account not in msg.to_addrs:
            self._store(msg, f, "recipient_mismatch")
            res.needs_review.append({"message": msg.message_id, "why": "not addressed to the monitored account"})
            return
        cands = self._candidates(msg, f)
        timely = [x for x in cands if x[4]]
        strong = [x for x in timely if x[2] or x[3]]
        if len(strong) == 1:
            app, rule = strong[0][0], strong[0][1] + ("+title" if strong[0][2] else "") + ("+req" if strong[0][3] else "")
        elif not strong and len(timely) == 1 and not role_conflicts(timely[0][0], f):
            app, rule = timely[0][0], timely[0][1] + "+sole_application_at_employer"
        else:
            why = ("several applications match" if len(strong) > 1 or len(timely) > 1 else
                   "names a different role" if timely else
                   "matching application is outside the time window" if cands else "no matching application")
            self._store(msg, f, "needs_review" if cands else "unmatched", rule="ambiguous" if cands else "")
            res.needs_review.append({"message": msg.message_id, "why": why, "company": (f.companies or [""])[0]})
            return
        jid = app["job_id"]
        if app["status"] == "CONFIRMED":
            self._store(msg, f, "duplicate_confirmation", jid, rule)
            res.duplicate_confirmations.append(jid)
            return
        if app["status"] not in ("SUBMITTED", "SUBMISSION_UNKNOWN"):
            self._store(msg, f, "needs_review", jid, rule)
            res.needs_review.append({"message": msg.message_id, "job_id": jid, "why": (
                "confirmation email for an application not recorded as submitted; if you submitted it, run "
                "`record --job-id ... --status confirmed --ref email`")})
            return
        try:
            # the application counts on the day it was submitted, not the day the email arrived (CR-08); set in
            # the same transaction as the confirmation (R2-12), so a crash can never credit the wrong day
            self.tracker.move(jid, "CONFIRMED", confirmation_ref=f"email:{msg.message_id}", expect=app["status"],
                              count_on_submission_day=True)
        except TransitionError as exc:
            self._store(msg, f, "needs_review", jid, rule)
            res.needs_review.append({"message": msg.message_id, "job_id": jid, "why": str(exc)})
            return
        self._store(msg, f, "confirmed", jid, rule)
        res.confirmed.append(jid)
        self.repo.event("mail", "CONFIRMED", job_id=jid, message=f"confirmation email matched ({rule})")
        if self.notifier and self.cfg.mail.notify_confirmations:
            res.notices += self.notifier.confirmation(jid, app, msg)

    def _invitation(self, msg: MailMessage, f: MailFacts, res: ReconcileResult) -> None:
        jid, rule = self._match_any(msg, f)
        row = next((a for a in self._apps() if a["job_id"] == jid), None) if jid else None
        company = (row or {}).get("employer") or (f.companies or ["?"])[0]
        role = (row or {}).get("title") or f.role or "?"
        key = sha256_text(f"{f.kind}|{f.platform or ''}|{employer_norm(company)}|{title_match_key(role)}")[:16]
        prev = self.repo.conn.execute("SELECT deadline_utc FROM mail_events WHERE assessment_key=? ORDER BY "
                                      "received_at DESC LIMIT 1", (key,)).fetchone()
        if prev is None:
            status = "new"
        elif f.deadline_utc and f.deadline_utc != prev["deadline_utc"]:
            status = "deadline_updated"
        else:
            status = "duplicate"
        self._store(msg, f, status if jid else status + "_unmatched", jid, rule, key)
        item = {"kind": f.kind, "company": company, "role": role, "platform": f.platform, "status": status,
                "deadline_utc": f.deadline_utc, "deadline_raw": f.deadline_raw, "job_id": jid}
        res.invitations.append(item)
        if status != "duplicate" and self.notifier and self.cfg.mail.notify_invitations:
            res.notices += self.notifier.invitation(msg, f, company, role, status, key)


def gmail_link(message_id: str) -> str:
    return f"https://mail.google.com/mail/u/0/#all/{message_id}" if re.fullmatch(r"[0-9a-f]{8,24}", message_id or "") \
        else ""

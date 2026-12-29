"""One read-only mail check: fetch (Gmail or synthetic fixtures), reconcile, queue notices, record the outcome.

An authorization or network failure is recorded as ``error`` and surfaces in the daily report: it is never
reported as "no new mail".
"""
from __future__ import annotations

from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.mail.message import MailMessage
from job_agent.mail.notify import Notifier
from job_agent.mail.reconcile import Reconciler, ReconcileResult
from job_agent.util import utc_now


def record_state(repo: Repo, account: str, status: str, error: str = "") -> None:
    with repo.tx():
        repo.conn.execute("INSERT INTO mail_state(account, last_check_at, last_status, last_error) VALUES (?,?,?,?) "
                          "ON CONFLICT(account) DO UPDATE SET last_check_at=excluded.last_check_at, "
                          "last_status=excluded.last_status, last_error=excluded.last_error",
                          (account, utc_now(), status, error[:300]))


def process_messages(cfg: AppConfig, repo: Repo, account: str, messages: list[MailMessage],
                     source: str) -> ReconcileResult:
    res = Reconciler(cfg, repo, account, Notifier(cfg, repo)).process(messages)
    record_state(repo, account, f"ok:{source}")
    repo.event("mail_check", "ok", message=f"{source}: processed={res.processed} confirmed={len(res.confirmed)} "
                                           f"invitations={len(res.invitations)} review={len(res.needs_review)}")
    return res


def check_gmail(cfg: AppConfig, repo: Repo, transport=None) -> ReconcileResult:
    from job_agent.mail.gmail import GmailClient, MailAuthError, fetch_job_mail
    account = (cfg.mail.account or "").lower()
    if not cfg.mail.enabled:
        raise MailAuthError("mail monitoring is disabled (mail.enabled: false); it needs your authorization")
    try:
        client = GmailClient(cfg.path(cfg.mail.secrets_dir), "read", transport)
        msgs = fetch_job_mail(client, account, cfg.mail.lookback_days)
    except MailAuthError as exc:
        record_state(repo, account or "(unset)", "error", str(exc))
        repo.event("mail_check", "error", message=str(exc))
        raise
    return process_messages(cfg, repo, account, msgs, "gmail")

"""Notification outbox: notices and reports are queued once (UNIQUE dedupe key) and delivered only to the user.

Without ``mail.send_enabled`` (the default) delivery writes each item as a local draft under
``reports/outbox/`` and leaves it DRAFTED. With it, the recipient must be the configured own address
(``mail.notify_to``, which must also be the monitored account or explicitly the same person); employers are
never emailed. A send whose result is unclear is marked UNKNOWN, never retried blindly.
"""
from __future__ import annotations

import re
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.mail.classify import MailFacts
from job_agent.mail.message import MailMessage
from job_agent.mail.reconcile import gmail_link
from job_agent.util import utc_now

LA = ZoneInfo("America/Los_Angeles")


class RecipientRefused(PermissionError):
    pass


def la_time(utc_iso: str | None) -> str | None:
    if not utc_iso:
        return None
    return datetime.fromisoformat(utc_iso.replace("Z", "+00:00")).astimezone(LA).strftime("%Y-%m-%d %H:%M %Z")


def queue(repo: Repo, cfg: AppConfig, kind: str, dedupe_key: str, subject: str, body: str) -> int:
    with repo.tx():
        cur = repo.conn.execute("INSERT OR IGNORE INTO outbox(kind, dedupe_key, recipient, subject, body, created_at, "
                                "status) VALUES (?,?,?,?,?,?, 'QUEUED')",
                                (kind, dedupe_key, cfg.mail.notify_to, subject[:200], body, utc_now()))
    return cur.rowcount


class Notifier:
    def __init__(self, cfg: AppConfig, repo: Repo):
        self.cfg, self.repo = cfg, repo
        self.zh = cfg.mail.notify_language == "zh"

    def confirmation(self, job_id: str, app: dict, msg: MailMessage) -> int:
        subj = f"[Job Agent] Application confirmed: {app['employer']} - {app['title']}"
        lines = [f"Company: {app['employer']}", f"Role: {app['title']}", f"Country: {app.get('country') or '?'}",
                 f"Posting: {app.get('canonical_apply_url') or '?'}", f"Confirmation email: {gmail_link(msg.message_id) or msg.message_id}",
                 f"Job id: {job_id}"]
        if self.zh:
            subj = f"[求职助手] 申请已确认：{app['employer']} - {app['title']}"
            lines = [f"公司：{app['employer']}", f"岗位：{app['title']}", f"国家：{app.get('country') or '未知'}",
                     f"职位链接：{app.get('canonical_apply_url') or '未知'}",
                     f"确认邮件：{gmail_link(msg.message_id) or msg.message_id}", f"Job id：{job_id}"]
        return queue(self.repo, self.cfg, "confirmation", f"confirmation:{job_id}", subj, "\n".join(lines))

    def invitation(self, msg: MailMessage, f: MailFacts, company: str, role: str, status: str, key: str) -> int:
        oa = f.kind == "OA"
        la = la_time(f.deadline_utc)
        link = gmail_link(msg.message_id) or "(fixture; no mailbox link)"
        if self.zh:
            head = ("【在线测评邀请】" if oa else "【面试邀请】") + ("（截止时间已更新）" if status == "deadline_updated" else "")
            body = [head, f"公司：{company or '未知'}", f"岗位：{role or '未知'}", f"平台：{f.platform or '未知'}",
                    f"截止时间（原文）：{f.deadline_raw or '未注明'}",
                    f"截止时间（加州时间）：{la or '无法换算（' + (f.deadline_note or '未知') + '）'}",
                    f"原邮件：{link}", "提醒：系统不会打开测评链接、不会开始或作答、不会回复邮件。"]
            subj = f"[求职助手] {head} {company} - {role}"
        else:
            head = ("Online assessment invitation" if oa else "Interview invitation") + (
                " (deadline updated)" if status == "deadline_updated" else "")
            body = [head, f"Company: {company or 'unknown'}", f"Role: {role or 'unknown'}",
                    f"Platform: {f.platform or 'unknown'}", f"Deadline (as written): {f.deadline_raw or 'not stated'}",
                    f"Deadline (California): {la or 'not converted (' + (f.deadline_note or 'unknown') + ')'}",
                    f"Original email: {link}",
                    "The agent never opens assessment links, starts or answers tests, or replies."]
            subj = f"[Job Agent] {head}: {company} - {role}"
        return queue(self.repo, self.cfg, "invitation", f"invitation:{key}:{f.deadline_utc or ''}", subj,
                     "\n".join(body))


def _allowed_recipient(cfg: AppConfig, to: str | None) -> bool:
    """Only the user's own monitored account (the identity the read authorization was checked against); a
    notify_to that differs from it is refused, so a typo can never send mail to someone else."""
    own = (cfg.mail.account or "").strip().lower()
    return bool(to and own) and to.strip().lower() == own == (cfg.mail.notify_to or "").strip().lower()


def deliver(cfg: AppConfig, repo: Repo, sender=None) -> dict:
    """Write drafts (default) or send queued items to the user's own address."""
    out = {"drafted": 0, "sent": 0, "unknown": 0, "refused": 0}
    rows = repo.conn.execute("SELECT * FROM outbox WHERE status IN ('QUEUED','DRAFTED') ORDER BY id").fetchall()
    draft_dir = cfg.path("reports/outbox")
    for r in rows:
        if not cfg.mail.send_enabled or sender is None:
            if r["status"] == "QUEUED":
                draft_dir.mkdir(parents=True, exist_ok=True)
                p = draft_dir / f"{r['id']:05d}_{re.sub(r'[^a-z0-9]+', '_', r['kind'])}.eml"
                m = EmailMessage()
                m["To"] = r["recipient"] or "(not configured)"
                m["Subject"] = r["subject"]
                m.set_content(r["body"])
                p.write_bytes(bytes(m))
                with repo.tx():
                    repo.conn.execute("UPDATE outbox SET status='DRAFTED', draft_path=? WHERE id=? AND "
                                      "status='QUEUED'", (str(p), r["id"]))
                out["drafted"] += 1
            continue
        if not _allowed_recipient(cfg, r["recipient"]):
            with repo.tx():
                repo.conn.execute("UPDATE outbox SET status='REFUSED', error=? WHERE id=?",
                                  ("recipient is not the user's configured own address", r["id"]))
            out["refused"] += 1
            continue
        with repo.tx():                                 # mark before sending: a crash leaves UNKNOWN, not resend
            claimed = repo.conn.execute("UPDATE outbox SET status='SENDING' WHERE id=? AND status IN "
                                        "('QUEUED','DRAFTED')", (r["id"],)).rowcount
        if claimed != 1:
            continue                                    # another delivery process owns this item: never send twice
        try:
            sender.send(r["recipient"], r["subject"], r["body"])
        except Exception as exc:                       # noqa: BLE001 - the outcome of a failed send is unknown
            with repo.tx():
                repo.conn.execute("UPDATE outbox SET status='UNKNOWN', error=? WHERE id=?", (str(exc)[:300], r["id"]))
            out["unknown"] += 1
            continue
        with repo.tx():
            repo.conn.execute("UPDATE outbox SET status='SENT', sent_at=? WHERE id=?", (utc_now(), r["id"]))
        out["sent"] += 1
    return out

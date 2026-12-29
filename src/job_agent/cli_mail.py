"""Phase 7 CLI: mail-check, mail-auth, mail-events, daily-report, outbox. Gmail stays off until authorized."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer

from job_agent.cli import app
from job_agent.cli_apply import _cfg
from job_agent.db import Repo
from job_agent.replenish import la_day


@app.command("mail-check")
def mail_check(fixtures: Optional[Path] = typer.Option(None, help="folder of synthetic .json/.eml messages "
                                                                   "(test mode; the real mailbox is not touched)"),
               account: str = typer.Option("", help="monitored address for fixture mode (default mail.account)"),
               config: Optional[Path] = typer.Option(None)) -> None:
    """Read-only mail check: match confirmations to applications, detect OA/interview invitations, queue notices.
    Without --fixtures it reads Gmail, which requires mail.enabled and `mail-auth --purpose read` first."""
    from job_agent.mail.message import load_fixture_dir
    from job_agent.mail.monitor import check_gmail, process_messages
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    if fixtures:
        res = process_messages(cfg, repo, (account or cfg.mail.account or "candidate@example.com").lower(),
                               load_fixture_dir(fixtures), "fixtures")
    else:
        from job_agent.mail.gmail import MailAuthError
        try:
            res = check_gmail(cfg, repo)
        except MailAuthError as exc:
            typer.echo(f"MAIL CHECK FAILED (not 'no new mail'): {exc}")
            raise typer.Exit(4)
    typer.echo(json.dumps(res.as_dict(), indent=1, ensure_ascii=False))


@app.command("mail-auth")
def mail_auth(purpose: str = typer.Option(..., help="read (gmail.readonly), send (gmail.send) or drafts "
                                           "(gmail.compose; outreach drafts only, never sent by the tool)"),
              config: Optional[Path] = typer.Option(None)) -> None:
    """Interactive Google sign-in for ONE minimal scope. Only after you enabled it in
    profile/preferences.local.yaml (mail.enabled for read, mail.send_enabled for send)."""
    from job_agent.mail.gmail import MailAuthError, authorize
    cfg = _cfg(config)
    if purpose == "read" and not cfg.mail.enabled:
        raise typer.BadParameter("set mail.enabled: true and mail.account in profile/preferences.local.yaml first")
    if purpose == "send" and not (cfg.mail.send_enabled and cfg.mail.notify_to):
        raise typer.BadParameter("set mail.send_enabled: true and mail.notify_to (your own address) first")
    if purpose == "drafts" and not cfg.mail.drafts_enabled:
        raise typer.BadParameter("set mail.drafts_enabled: true in profile/preferences.local.yaml first")
    try:
        who = authorize(cfg.path(cfg.mail.secrets_dir), purpose)
    except MailAuthError as exc:
        typer.echo(f"authorization failed: {exc}")
        raise typer.Exit(4)
    if purpose == "read" and who != (cfg.mail.account or "").lower():
        typer.echo("WARNING: the signed-in account differs from mail.account; mail-check will refuse to read.")
    typer.echo(f"authorized: {purpose} (token stored under {cfg.mail.secrets_dir}, not printed)")


@app.command("mail-events")
def mail_events(review: bool = typer.Option(False, help="only items needing your review"),
                config: Optional[Path] = typer.Option(None)) -> None:
    """List recorded mail events (no message bodies)."""
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    q = "SELECT * FROM mail_events"
    if review:
        q += " WHERE status IN ('needs_review','unmatched','recipient_mismatch') OR status LIKE '%_unmatched'"
    for r in repo.conn.execute(q + " ORDER BY received_at DESC LIMIT 200"):
        typer.echo(f"{r['received_at'] or '?':20} {r['kind']:12} {r['status']:22} {r['company'] or '?'} - "
                   f"{r['role'] or '?'} job={r['job_id'] or '-'} deadline={r['deadline_utc'] or r['deadline_raw'] or '-'}")


@app.command("daily-report")
def daily_report(date: str = typer.Option("", help="YYYY-MM-DD (default: today, Los Angeles time)"),
                 deliver: bool = typer.Option(True, help="write queued notices/report as drafts (or send them "
                                                         "to yourself if sending is authorized)"),
                 config: Optional[Path] = typer.Option(None)) -> None:
    """Build the consolidated daily report (reports/<day>/daily_email.md) and queue it in the outbox."""
    from job_agent.mail.notify import deliver as do_deliver
    from job_agent.mail.report import build_daily_report, save_and_queue
    cfg = _cfg(config)
    repo = Repo(cfg.path(cfg.paths.db))
    day = date or la_day(datetime.now(timezone.utc), cfg.search.timezone)
    path, _ = save_and_queue(cfg, repo, build_daily_report(cfg, repo, day))
    out = {"report": path}
    if deliver:
        out["outbox"] = do_deliver(cfg, repo, _sender(cfg))
    typer.echo(json.dumps(out, indent=1))


def _sender(cfg):
    if not (cfg.mail.send_enabled and cfg.mail.notify_to):
        return None
    from job_agent.mail.gmail import GmailClient, MailAuthError
    try:
        return GmailClient(cfg.path(cfg.mail.secrets_dir), "send")
    except MailAuthError as exc:
        typer.echo(f"sending not available ({exc}); writing drafts instead")
        return None


@app.command()
def outbox(config: Optional[Path] = typer.Option(None)) -> None:
    """List notification/report outbox items and their delivery status."""
    cfg = _cfg(config)
    for r in Repo(cfg.path(cfg.paths.db)).conn.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT 100"):
        typer.echo(f"{r['id']:5} {r['status']:8} {r['kind']:13} {r['subject'][:90]} {r['draft_path'] or ''}")


def _mask(addr: str | None) -> str:
    if not addr or "@" not in addr:
        return "(not set)"
    user, dom = addr.split("@", 1)
    return f"{user[:2]}***@{dom}"


@app.command("mail-status")
def mail_status(config: Optional[Path] = typer.Option(None)) -> None:
    """Gmail readiness, step by step (reads no mail, contacts nothing, prints no secrets)."""
    from job_agent.mail.gmail import SCOPES, token_path
    cfg = _cfg(config)
    sd = cfg.path(cfg.mail.secrets_dir)
    steps = [("mail.account set (profile/preferences.local.yaml)", bool(cfg.mail.account), _mask(cfg.mail.account)),
             ("OAuth client JSON at profile/secrets/gmail_client_secret.json",
              (sd / "gmail_client_secret.json").is_file(), ""),
             ("mail.enabled: true (your authorization to read)", cfg.mail.enabled, ""),
             (f"read token ({SCOPES['read'].rsplit('/', 1)[-1]}) from `mail-auth --purpose read`",
              token_path(sd, "read").is_file(), "")]
    for i, (what, ok, note) in enumerate(steps, 1):
        typer.echo(f"{i}. [{'x' if ok else ' '}] {what} {note}".rstrip())
    from job_agent.mail.gmail import token_status
    for purpose in ("drafts", "read"):
        s = token_status(sd, purpose, testing=cfg.mail.oauth_testing)
        typer.echo(f"{purpose} authorization: {s['state']} - {s['message']}")
    send = token_path(sd, "send").is_file()
    typer.echo(f"sending: {'ENABLED' if cfg.mail.send_enabled else 'off'} (send token "
               f"{'present' if send else 'absent'}); notices and reports are local drafts while off")
    ready = all(ok for _, ok, _ in steps)
    typer.echo("ready: `mail-check` will read Gmail (read-only)" if ready else
               "not ready: Gmail is not read until every step above is done")

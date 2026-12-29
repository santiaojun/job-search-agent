"""Daily consolidated report (America/Los_Angeles day): confirmations, distribution, failures, unresolved
submissions, Codex usage, OA/interview invitations and mail-monitor health. Built locally; queued in the outbox
as a draft (sent only to the user's own address once sending is authorized)."""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.freshness import of_row, parse_ts
from job_agent.mail.notify import la_time
from job_agent.util import utc_now


def _day_of(ts: str | None, tz: ZoneInfo) -> str | None:
    dt = parse_ts(ts)
    return dt.astimezone(tz).strftime("%Y-%m-%d") if dt else None


def build_daily_report(cfg: AppConfig, repo: Repo, day: str, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    tz = ZoneInfo(cfg.search.timezone)
    apps = [dict(r) for r in repo.conn.execute(
        "SELECT a.*, j.employer, j.title, j.country, j.canonical_apply_url, j.visa_status, j.posted_at, "
        "j.posted_at_is_first_seen, j.posted_confidence, j.aggregator_listed_at, j.repost_of, j.repost_original_at "
        "FROM applications a JOIN jobs j ON j.id=a.job_id")]
    confirmed = []
    for a in apps:
        if a["status"] != "CONFIRMED" or _day_of(a["confirmed_at"] or a["updated_at"], tz) != day:
            continue
        art = repo.conn.execute("SELECT version, engine FROM artifacts WHERE job_id=? AND validation_status="
                                "'PDF_VALIDATED' ORDER BY version DESC LIMIT 1", (a["job_id"],)).fetchone()
        ref = a["confirmation_ref"] or ""
        at = parse_ts(a["submitted_at"]) or now
        confirmed.append({
            "job_id": a["job_id"], "company": a["employer"], "title": a["title"], "country": a["country"],
            "link": a["canonical_apply_url"], "sponsorship": a["visa_status"] or "unknown",
            "freshness_at_submit": of_row(a, at).bucket,
            "resume": f"v{art['version']} ({art['engine']})" if art else "?",
            "evidence": ref.split(":", 1)[0] if ref else "?"})
    target = cfg.search.target_daily_applications
    by_status = Counter(a["status"] for a in apps if a["status"] not in ("CONFIRMED",) and a["day"] <= day
                        and a["status"] in ("SELECTED", "RESUME_READY", "FORM_READY", "APPROVED", "SUBMITTED"))
    failures = [{"company": a["employer"], "title": a["title"], "status": a["status"], "error": a["error_code"]}
                for a in apps if a["status"] in ("FAILED", "BLOCKED", "CLOSED") and a["day"] == day]
    unresolved = [{"job_id": a["job_id"], "company": a["employer"], "title": a["title"], "since": a["submitted_at"]}
                  for a in apps if a["status"] == "SUBMISSION_UNKNOWN"]
    invites = []
    for r in repo.conn.execute("SELECT * FROM mail_events WHERE kind IN ('OA','INTERVIEW') AND status NOT LIKE "
                               "'duplicate%' ORDER BY received_at DESC LIMIT 50"):
        got = _day_of(r["received_at"], tz)
        # an invitation whose deadline could not be read stays listed for a week after it arrived
        unread_deadline = not r["deadline_utc"] and bool(got) and got <= day and \
            (date.fromisoformat(day) - date.fromisoformat(got)).days <= 7
        if got == day or unread_deadline or (r["deadline_utc"] and r["deadline_utc"] > now.strftime(
                "%Y-%m-%dT%H:%M:%SZ")):
            invites.append({"kind": r["kind"], "company": r["company"], "role": r["role"], "platform": r["platform"],
                            "deadline_la": la_time(r["deadline_utc"]), "deadline_raw": r["deadline_raw"],
                            "deadline_note": r["deadline_note"], "status": r["status"], "job_id": r["job_id"]})
    review = repo.conn.execute("SELECT COUNT(*) FROM mail_events WHERE status IN ('needs_review','unmatched',"
                               "'recipient_mismatch')").fetchone()[0]
    ms = repo.conn.execute("SELECT * FROM mail_state ORDER BY last_check_at DESC LIMIT 1").fetchone()
    mail_status = ("disabled (not authorized yet)" if not cfg.mail.enabled and not ms else
                   f"{ms['last_status']} at {ms['last_check_at']}" + (f" - {ms['last_error']}" if ms["last_error"]
                                                                       else "") if ms else "never checked")
    budget = cfg.execution.max_daily_engine_calls or 0
    queue = repo.conn.execute("SELECT COUNT(*) FROM scan_queue WHERE handled_at IS NULL").fetchone()[0]
    return {
        "day": day, "generated_at": utc_now(), "target": target, "confirmed": len(confirmed),
        "remaining": max(0, target - len(confirmed)),
        "us_confirmed": sum(1 for c in confirmed if c["country"] == "US"),
        "countries": dict(Counter(c["country"] for c in confirmed)),
        "freshness": dict(Counter(c["freshness_at_submit"] for c in confirmed)),
        "confirmed_applications": confirmed, "in_progress": dict(by_status), "failures": failures,
        "unresolved_submissions": unresolved,
        "codex": {"used_today": repo.engine_calls_today("codex", cfg.search.timezone), "budget": budget},
        "invitations": invites, "mail_needing_review": review, "mail_monitor": mail_status,
        "scan_queue_pending": queue}


def report_markdown(r: dict) -> str:
    us_share = f"{r['us_confirmed']}/{r['confirmed']}" if r["confirmed"] else "0/0"
    L = [f"# Job agent daily report — {r['day']} (America/Los_Angeles)", "",
         f"- Target {r['target']} confirmed · **confirmed {r['confirmed']}** · remaining {r['remaining']}",
         f"- US share {us_share} (goal ≈60%) · countries {r['countries'] or '-'}",
         f"- Freshness at submission {r['freshness'] or '-'}",
         f"- In progress {r['in_progress'] or '-'} · fresh jobs waiting in scan queue {r['scan_queue_pending']}",
         f"- Codex calls today {r['codex']['used_today']}/{r['codex']['budget']}",
         f"- Mail monitor: {r['mail_monitor']} · mail needing review {r['mail_needing_review']}", ""]
    L += ["## Confirmed applications", ""]
    if r["confirmed_applications"]:
        L += ["| Company | Title | Country | Freshness | Sponsorship | Resume | Evidence | Link |",
              "|---|---|---|---|---|---|---|---|"]
        for c in r["confirmed_applications"]:
            L.append(f"| {c['company']} | {c['title']} | {c['country']} | {c['freshness_at_submit']} | "
                     f"{c['sponsorship']} | {c['resume']} | {c['evidence']} | {c['link'] or ''} |")
    else:
        L.append("None yet today.")
    L += ["", "## OA / interview invitations", ""]
    if r["invitations"]:
        for i in r["invitations"]:
            dl = i["deadline_la"] or f"not converted ({i['deadline_note']})"
            L.append(f"- **{i['kind']}** {i['company']} — {i['role']} · {i['platform'] or 'platform ?'} · deadline "
                     f"(California) {dl} · raw: {i['deadline_raw'] or '-'} · {i['status']}")
    else:
        L.append("None." if "disabled" not in r["mail_monitor"] else "Mail monitoring is not enabled yet.")
    L += ["", "## Failures and closed listings today", ""]
    L += [f"- {f['company']} — {f['title']}: {f['status']} {f['error'] or ''}" for f in r["failures"]] or ["None."]
    L += ["", "## Unresolved submissions (never retried automatically)", ""]
    L += [f"- {u['company']} — {u['title']} (since {u['since']}): check the confirmation page/email, then "
          f"`record --job-id {u['job_id']} --status confirmed|failed`" for u in r["unresolved_submissions"]] or ["None."]
    return "\n".join(L) + "\n"


def save_and_queue(cfg: AppConfig, repo: Repo, r: dict) -> tuple[str, int]:
    out = cfg.path(f"reports/{r['day']}/daily_email.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    md = report_markdown(r)
    out.write_text(md, encoding="utf-8")
    out.with_suffix(".json").write_text(json.dumps(r, indent=1, ensure_ascii=False), encoding="utf-8")
    subj = f"[Job Agent] Daily report {r['day']}: {r['confirmed']}/{r['target']} confirmed"
    key = f"daily_report:{r['day']}"
    with repo.tx():
        repo.conn.execute("INSERT OR IGNORE INTO outbox(kind, dedupe_key, recipient, subject, body, created_at, status) "
                          "VALUES ('daily_report',?,?,?,?,?,'QUEUED')", (key, cfg.mail.notify_to, subj, md, utc_now()))
        repo.conn.execute("UPDATE outbox SET subject=?, body=?, status='QUEUED' WHERE dedupe_key=? AND status IN "
                          "('QUEUED','DRAFTED')", (subj, md, key))
    return str(out), 1

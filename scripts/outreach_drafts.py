"""Create Gmail DRAFTS (never sent) for today's recommended outreach records that have a verified contact.

Used by the daily scheduled outreach pass after `outreach-recommend`. Each draft goes through the normal
`outreach-draft --gmail` path (local validation first). Records already drafted, sent, or without a verified
contact are skipped. The attached resume is reused from the resume library with `pick_resume` (newest validated
resume of the email's direction; resumes with an excluded project such as ProjectX are never attached).
Prints ids and results only (no addresses, no bodies).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_DRAFTS = 5


def reverify(repo, oid: str) -> None:
    """A contact whose source page could not be read during the pass (e.g. a transient HN rate limit) gets one more
    read-only check of that same page; it is drafted only if the exact address is found there."""
    import time
    from job_agent import outreach as O
    from job_agent.cli_outreach import _fetch
    row = repo.conn.execute("SELECT ct.id, ct.email_source_url FROM outreach o JOIN contacts ct ON ct.id=o.contact_id "
                            "WHERE o.id=? AND ct.verified_at IS NULL AND ct.email IS NOT NULL", (oid,)).fetchone()
    if row is None:
        return
    if "news.ycombinator.com" in (row[1] or ""):
        time.sleep(30)                                          # HN robots.txt crawl-delay
    ok, why = O.verify_contact(repo, row[0], _fetch)
    print(f"{oid}: contact re-check - {why}")


def main() -> int:
    from job_agent.cli_outreach import _ctx, _today
    from job_agent.outreach_recommend import pick_resume

    cfg, repo = _ctx(None)
    day = _today()
    limit = getattr(cfg.outreach, "daily_max", MAX_DRAFTS)
    todo = repo.conn.execute(
        "SELECT id, role_family FROM outreach WHERE day = ? AND contact_id IS NOT NULL AND draft_id IS NULL "
        "AND COALESCE(sent_status, '') <> 'SENT' AND followup_of IS NULL AND archived_at IS NULL "
        "ORDER BY match_score DESC",
        (day,)).fetchall()[:limit]
    print(f"{day}: {len(todo)} record(s) to draft")
    made = 0
    for oid, family in todo:
        reverify(repo, oid)
        res = pick_resume(repo, family or "General SWE")
        if res is None:
            print(f"{oid}: not drafted (no suitable validated resume)")
            continue
        r = subprocess.run([sys.executable, "-m", "job_agent", "outreach-draft", "--outreach-id", oid,
                            "--resume-job-id", res["job_id"], "--gmail"], cwd=ROOT, shell=False,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        ok = r.returncode == 0
        made += ok
        print(f"{oid}: {'Gmail draft created' if ok else 'not drafted (exit %d)' % r.returncode} "
              f"(resume {res['family']} {res['version']})")
        if not ok:
            print("  " + (r.stdout.strip().splitlines() or ["?"])[-1][:200])
    print(f"{made} Gmail draft(s) created; nothing was sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())

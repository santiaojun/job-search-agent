"""Phase 2 task 4: Gmail preparation on fixtures only (no mailbox, no network, nothing sent).

A full synthetic mailbox: a confirmation for a SUBMITTED application, an Ashby confirmation email for an
application the review window already CONFIRMED (counted once), an online assessment, an interview invitation, a
rejection and a newsletter. Then the daily summary and the readiness check."""
from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from job_agent.mail.monitor import process_messages
from job_agent.mail.message import load_fixture_dir
from job_agent.mail.report import build_daily_report, report_markdown
from job_agent.package import record_assist
from job_agent.tracker import Tracker
from test_mail import ME, _app, env  # noqa: F401  (fixture)

FIX = Path(__file__).parent / "fixtures" / "mail_phase2"


def _window_confirmed(cfg, repo, i, employer, title):
    """An application submitted by the user in the review window and CONFIRMED from the confirmation page."""
    jid = _app(cfg, repo, i, employer, title, status="APPROVED")
    record_assist(repo, jid, "CONFIRMED", "Your application was successfully submitted", "https://x.example/ok")
    return jid


def test_full_synthetic_mailbox(env):  # noqa: F811
    cfg, repo = env
    sub = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    win = _window_confirmed(cfg, repo, 2, "Example Agents", "Software Engineer, Platform (New Grad 2027)")
    ref_before = repo.conn.execute("SELECT confirmation_ref FROM applications WHERE job_id=?", (win,)).fetchone()[0]

    res = process_messages(cfg, repo, ME, load_fixture_dir(FIX), "fixtures")

    assert res.confirmed == [sub]                                    # email confirms the SUBMITTED application
    assert res.duplicate_confirmations == [win]                      # evidence only: never counted twice
    a = repo.conn.execute("SELECT status, confirmation_ref FROM applications WHERE job_id=?", (win,)).fetchone()
    assert a["status"] == "CONFIRMED" and a["confirmation_ref"] == ref_before
    kinds = sorted(i["kind"] for i in res.invitations)
    assert kinds == ["INTERVIEW", "OA"]                              # OA + interview detected and matched
    assert all(i.get("job_id") == sub for i in res.invitations)
    assert res.rejections == 1 and Tracker(repo).status(sub) == "CONFIRMED"   # rejection changes no state
    assert res.ignored == 1                                          # the newsletter

    # the same mailbox again: nothing new, nothing counted again
    res2 = process_messages(cfg, repo, ME, load_fixture_dir(FIX), "fixtures")
    assert res2.confirmed == [] and res2.duplicate_confirmations == [] and res2.already_seen == 5

    rep = build_daily_report(cfg, repo, "2026-12-08")
    assert rep["confirmed"] == 2                                     # Acme-style + email-confirmed, once each
    later = build_daily_report(cfg, repo, "2026-12-12")
    # the interview's deadline ("by December 18") has no time: it stays listed for a week after it arrived
    assert "INTERVIEW" in {i["kind"] for i in later["invitations"]}
    assert "INTERVIEW" not in {i["kind"] for i in build_daily_report(cfg, repo, "2026-12-18")["invitations"]}
    md = report_markdown(rep)
    assert "Example Robotics" in md and "password" not in md.lower()  # injected email text never echoed
    sent = repo.conn.execute("SELECT COUNT(*) FROM outbox WHERE status='sent'").fetchone()[0]
    assert sent == 0                                                 # nothing is ever sent from fixtures


def test_mail_for_another_address_never_confirms(env):  # noqa: F811
    cfg, repo = env
    sub = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    res = process_messages(cfg, repo, "someone.else@example.com", load_fixture_dir(FIX), "fixtures")
    assert res.confirmed == [] and Tracker(repo).status(sub) == "SUBMITTED"


def test_mail_status_reports_each_authorization_step_without_reading(env, tmp_path):  # noqa: F811
    cfg, _ = env
    from job_agent.cli import app
    conf = str(cfg.path("config/preferences.yaml"))
    r = CliRunner().invoke(app, ["mail-status", "--config", conf])
    assert r.exit_code == 0, r.output
    assert "not ready" in r.output and "[ ] mail.enabled" in r.output
    assert ME not in r.output                                        # the address is masked
    assert "sending: off" in r.output


def test_gmail_read_scope_is_the_only_one_requested_for_monitoring():
    from job_agent.mail.gmail import SCOPES
    assert SCOPES["read"].endswith("/gmail.readonly")                # no modify, no full mailbox access
    assert set(SCOPES) == {"read", "send", "drafts"} and SCOPES["send"].endswith("/gmail.send")
    assert SCOPES["drafts"].endswith("/gmail.compose")                # outreach drafts; own token file
    from pathlib import Path
    from job_agent.mail.gmail import token_path
    assert len({token_path(Path("s"), p) for p in SCOPES}) == 3        # one token per purpose
    assert json.dumps(SCOPES).count("mail.google.com") == 0          # never the all-powerful scope

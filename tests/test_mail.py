"""Phase 7 mail: classification, reconciliation, invitations, outbox, daily report, Gmail client (all synthetic;
no real mailbox, no network)."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from job_agent.db import Repo
from job_agent.mail.classify import classify, deadline
from job_agent.mail.gmail import GmailClient, MailAuthError, fetch_job_mail
from job_agent.mail.message import from_eml, from_fixture, load_fixture_dir
from job_agent.mail.monitor import check_gmail, process_messages
from job_agent.mail.notify import deliver
from job_agent.mail.report import build_daily_report, report_markdown, save_and_queue
from job_agent.pipeline import process_batch
from job_agent.tracker import Tracker
from p2util import DAY, NOW, make_job

ME = "candidate@example.com"
FIX = Path(__file__).parent / "fixtures" / "mail"


def ISO(h: float) -> str:
    return (NOW + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def env(synthetic_cfg):
    synthetic_cfg.mail.account = ME
    synthetic_cfg.mail.notify_to = ME
    return synthetic_cfg, Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


def _app(cfg, repo, i, employer, title, status="SUBMITTED", req=None):
    job = make_job(i, prefix=f"m{i}", employer=employer, title=title, requisition_id=req or f"R-{1000 + i}")
    jid = process_batch([job], cfg, repo, None, NOW).new[0]
    t = Tracker(repo)
    t.select(jid, DAY, "US", "P2")
    path = {"RESUME_READY": ["RESUME_READY"], "APPROVED": ["RESUME_READY", "FORM_READY", "APPROVED"],
            "SUBMITTED": ["RESUME_READY", "FORM_READY", "APPROVED", "SUBMITTED"],
            "SUBMISSION_UNKNOWN": ["RESUME_READY", "FORM_READY", "APPROVED", "SUBMISSION_UNKNOWN"]}[status]
    for st in path:
        t.move(jid, st)
    with repo.tx():          # deterministic times: the application was prepared/submitted at NOW
        repo.conn.execute("UPDATE applications SET updated_at=?, submitted_at=CASE WHEN submitted_at IS NOT NULL "
                          "THEN ? END WHERE job_id=?", (ISO(0), ISO(0), jid))
    return jid


def msg(id_, subject, body, frm="Example Robotics Recruiting <no-reply@us.greenhouse-mail.io>", to=ME, h=1.0,
        html=""):
    return from_fixture({"id": id_, "from": frm, "to": to, "subject": subject, "date": ISO(h), "body": body,
                         "html": html})


CONF = "Thank you for applying for the Software Engineer, New Grad position at Example Robotics. We have " \
       "received your application."


# ------------------------------------------------------------------ classification
def test_classify_kinds():
    assert classify(msg("a1", "Thank you for applying to Example Robotics!", CONF)).kind == "CONFIRMATION"
    oa = classify(load_fixture_dir(FIX)[1])
    assert oa.kind == "OA" and oa.platform == "HackerRank" and oa.assessment_links
    assert oa.deadline_utc == "2026-12-19T07:59:00Z" and oa.deadline_tz == "PST"
    assert classify(msg("a3", "Next steps", "We'd like to schedule a phone screen. Please share your "
                                            "availability.")).kind == "INTERVIEW"
    assert classify(msg("a4", "Your application", "Thank you for applying. Unfortunately we decided to move "
                                                  "forward with other candidates.")).kind == "REJECTION"
    assert classify(msg("a5", "Top tips", "Read our newest articles.")).kind == "OTHER"
    assert classify(msg("a6", "笔试邀请", "请在规定时间内完成在线笔试。")).kind == "OA"


def test_deadlines_never_guessed():
    raw, utc, tz, note = deadline("Please complete it by Dec 18, 2026 at 5pm", "2026-12-09T17:00:00Z")
    assert utc is None and "time zone" in note and raw
    _, utc, _, note = deadline("Please complete it within 7 days of receiving this email.", "2026-12-09T17:00:00Z")
    assert utc == "2026-12-16T17:00:00Z" and note == "relative deadline"
    _, utc, _, note = deadline("Due by December 18 11:59 PM PST", "2026-12-09T17:00:00Z")
    assert utc is None and "no year" in note
    _, utc, tz, _ = deadline("Deadline: 2026-12-20 09:00 JST", None)
    assert utc == "2026-12-20T00:00:00Z" and tz == "JST"
    _, utc, _, note = deadline("Complete within 3 business days.", "2026-12-09T17:00:00Z")
    assert utc is None and "business" in note


def test_eml_parsing():
    raw = (b"From: Example Robotics <jobs@examplerobotics.example>\r\nTo: candidate@example.com\r\n"
           b"Subject: Application received\r\nDate: Tue, 08 Dec 2026 13:00:00 -0800\r\n"
           b"Content-Type: text/html; charset=utf-8\r\n\r\n<p>We have received your application.</p>"
           b"<a href=\"https://www.codesignal.com/x\">x</a>")
    m = from_eml(raw, "abc")
    assert m.received_at == "2026-12-08T21:00:00Z" and m.to_addrs == [ME] and "received your application" in m.body
    assert m.links == ["https://www.codesignal.com/x"]


# ------------------------------------------------------------------ confirmations
def test_confirmation_moves_submitted_to_confirmed_on_submission_day(env):
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    res = process_messages(cfg, repo, ME, load_fixture_dir(FIX), "fixtures")
    assert res.confirmed == [jid] and res.ignored == 1
    a = repo.conn.execute("SELECT * FROM applications WHERE job_id=?", (jid,)).fetchone()
    assert a["status"] == "CONFIRMED" and a["confirmation_ref"] == "email:18c0a1b2c3d4e5f6"
    assert a["confirmed_at"] == a["submitted_at"]                 # counts on the submission day
    # reprocessing the same mailbox changes nothing; a second confirmation is evidence, not a new count
    res2 = process_messages(cfg, repo, ME, load_fixture_dir(FIX), "fixtures")
    assert res2.already_seen == 2 and res2.ignored == 1 and res2.confirmed == []   # unrelated mail is not stored
    res3 = process_messages(cfg, repo, ME, [msg("dup1", "Application received - Example Robotics", CONF, h=2)],
                            "fixtures")
    assert res3.duplicate_confirmations == [jid] and res3.confirmed == []


def test_unknown_submission_confirmed_by_email(env):
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad", status="SUBMISSION_UNKNOWN")
    res = process_messages(cfg, repo, ME, [msg("c1", "Thank you for applying to Example Robotics!", CONF)], "t")
    assert res.confirmed == [jid]


def test_ambiguous_employer_match_goes_to_review(env):
    cfg, repo = env
    a = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    b = _app(cfg, repo, 2, "Example Robotics", "Backend Engineer, New Grad")
    res = process_messages(cfg, repo, ME, [msg("c1", "Thank you for applying to Example Robotics!",
                                               "Thank you for applying to Example Robotics. We have received your "
                                               "application.")], "t")
    assert res.confirmed == [] and res.needs_review and "several" in res.needs_review[0]["why"]
    assert {Tracker(repo).status(a), Tracker(repo).status(b)} == {"SUBMITTED"}


def test_title_disambiguates_two_applications(env):
    cfg, repo = env
    a = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    _app(cfg, repo, 2, "Example Robotics", "Data Engineer")
    res = process_messages(cfg, repo, ME, [msg("c1", "Thank you for applying to Example Robotics!", CONF)], "t")
    assert res.confirmed == [a]


def test_requisition_id_match(env):
    cfg, repo = env
    a = _app(cfg, repo, 1, "Example Robotics", "Software Engineer", req="R-77821")
    _app(cfg, repo, 2, "Example Robotics", "Software Engineer", req="R-99100")
    res = process_messages(cfg, repo, ME, [msg("c1", "Application received", "We have received your application "
                                               "to Example Robotics. Requisition ID: R-77821")], "t")
    assert res.confirmed == [a]


def test_wrong_recipient_time_window_and_unsubmitted_never_confirm(env):
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    r1 = process_messages(cfg, repo, ME, [msg("c1", "Thank you for applying to Example Robotics!", CONF,
                                              to="someone@else.example")], "t")
    r2 = process_messages(cfg, repo, ME, [msg("c2", "Thank you for applying to Example Robotics!", CONF, h=-30)], "t")
    assert r1.needs_review[0]["why"].startswith("not addressed") and "time window" in r2.needs_review[0]["why"]
    assert Tracker(repo).status(jid) == "SUBMITTED"
    other = _app(cfg, repo, 2, "Other Robotics", "Software Engineer", status="APPROVED")
    r3 = process_messages(cfg, repo, ME, [msg("c3", "Thank you for applying to Other Robotics!",
                                              "We have received your application to Other Robotics.",
                                              frm="Other Robotics <jobs@otherrobotics.example>")], "t")
    assert Tracker(repo).status(other) == "APPROVED" and "not recorded as submitted" in r3.needs_review[0]["why"]


def test_role_conflict_and_unknown_employer(env):
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    r = process_messages(cfg, repo, ME, [msg("c1", "Thank you for applying to Example Robotics!",
                                             "Thank you for applying for the Sales Director position at Example "
                                             "Robotics. We have received your application.")], "t")
    assert r.confirmed == [] and Tracker(repo).status(jid) == "SUBMITTED"
    r2 = process_messages(cfg, repo, ME, [msg("c2", "Thank you for applying to Nobody Inc!", "We have received your "
                                              "application to Nobody Inc.", frm="Nobody <jobs@nobody.example>")], "t")
    assert r2.needs_review[0]["why"] == "no matching application"
    assert repo.conn.execute("SELECT status FROM mail_events WHERE message_id='c2'").fetchone()[0] == "unmatched"


def test_missing_email_is_not_failure(env):
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    process_messages(cfg, repo, ME, [msg("n1", "Top tips", "Read our newest articles.")], "t")
    assert Tracker(repo).status(jid) == "SUBMITTED"


# ------------------------------------------------------------------ invitations + notices
def test_oa_notice_dedupe_and_deadline_update(env):
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    oa = load_fixture_dir(FIX)[1]
    r1 = process_messages(cfg, repo, ME, [oa], "t")
    assert r1.invitations[0]["job_id"] == jid and r1.invitations[0]["status"] == "new" and r1.notices == 1
    body = repo.conn.execute("SELECT body FROM outbox WHERE kind='invitation'").fetchone()[0]
    assert "在线测评邀请" in body and "2026-12-18 23:59 PST" in body and "不会打开测评链接" in body
    assert "password" not in body                                   # email text is never echoed as instructions
    again = from_fixture({"id": "18c0a1b2c3d4e5aa", "from": "Example Robotics <recruiting@examplerobotics.example>",
                          "to": ME, "subject": "Reminder: Online Assessment", "date": ISO(30),
                          "body": "Reminder: please complete the online assessment for the Software Engineer, New "
                                  "Grad role by December 18, 2026 11:59 PM PST.",
                          "html": '<a href="https://www.hackerrank.com/test/abc123">x</a>'})
    r2 = process_messages(cfg, repo, ME, [again], "t")
    assert r2.invitations[0]["status"] == "duplicate" and r2.notices == 0
    moved = from_fixture({**{"id": "18c0a1b2c3d4e5ab", "from": "Example Robotics <recruiting@examplerobotics.example>",
                             "to": ME, "subject": "Updated: Online Assessment deadline", "date": ISO(40),
                             "html": '<a href="https://www.hackerrank.com/test/abc123">x</a>'},
                          "body": "Please complete the online assessment for the Software Engineer, New Grad role by "
                                  "December 21, 2026 11:59 PM PST."})
    r3 = process_messages(cfg, repo, ME, [moved], "t")
    assert r3.invitations[0]["status"] == "deadline_updated" and r3.notices == 1
    assert Tracker(repo).status(jid) == "SUBMITTED"                 # invitations never change application state


def test_unmatched_invitation_is_kept(env):
    cfg, repo = env
    r = process_messages(cfg, repo, ME, [msg("i1", "Interview invitation", "We'd like to schedule an interview for "
                                             "the Platform Engineer role. Please share your availability.",
                                             frm="Talent <talent@unknownco.example>")], "t")
    assert r.invitations[0]["job_id"] is None
    assert repo.conn.execute("SELECT status FROM mail_events").fetchone()[0] == "new_unmatched"


def test_rejection_recorded_without_state_change(env):
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    r = process_messages(cfg, repo, ME, [msg("r1", "Your application to Example Robotics",
                                             "Unfortunately, we will not be moving forward with your application.")],
                         "t")
    assert r.rejections == 1 and Tracker(repo).status(jid) == "SUBMITTED"


# ------------------------------------------------------------------ outbox delivery
class FakeSender:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send(self, to, subject, body):
        if self.fail:
            raise TimeoutError("network")
        self.sent.append(to)
        return "id"


def test_drafts_only_until_sending_is_authorized(env):
    cfg, repo = env
    cfg.mail.notify_confirmations = True
    _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    process_messages(cfg, repo, ME, load_fixture_dir(FIX), "t")
    s = FakeSender()
    out = deliver(cfg, repo, s)
    assert out["drafted"] == 2 and s.sent == []                       # send_enabled is false
    assert all(Path(r[0]).is_file() for r in repo.conn.execute("SELECT draft_path FROM outbox"))


def test_sending_only_to_own_address_and_unknown_never_resent(env):
    cfg, repo = env
    cfg.mail.send_enabled = True
    from job_agent.mail.notify import queue
    queue(repo, cfg, "x", "k1", "s", "b")
    cfg.mail.notify_to = "employer@company.example"                   # misconfiguration: not the monitored account
    queue(repo, cfg, "x", "k2", "s", "b")
    cfg.mail.notify_to = ME
    s = FakeSender()
    out = deliver(cfg, repo, s)
    assert s.sent == [ME] and out["refused"] == 1
    queue(repo, cfg, "x", "k3", "s", "b")
    out2 = deliver(cfg, repo, FakeSender(fail=True))
    assert out2["unknown"] == 1
    s3 = FakeSender()
    deliver(cfg, repo, s3)
    assert s3.sent == []                                              # UNKNOWN is never re-sent automatically


# ------------------------------------------------------------------ daily report
def test_daily_report_contents(env):
    cfg, repo = env
    cfg.execution.max_daily_engine_calls = 45
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    _app(cfg, repo, 2, "Unknown Outcome Co", "Software Engineer", status="SUBMISSION_UNKNOWN")
    process_messages(cfg, repo, ME, load_fixture_dir(FIX), "fixtures")
    r = build_daily_report(cfg, repo, DAY, now=NOW + timedelta(hours=2))
    assert r["confirmed"] == 1 and r["remaining"] == 29 and r["target"] == 30
    c = r["confirmed_applications"][0]
    assert c["job_id"] == jid and c["evidence"] == "email" and c["freshness_at_submit"] == "<1h"
    assert r["unresolved_submissions"][0]["company"] == "Unknown Outcome Co"
    assert r["invitations"][0]["platform"] == "HackerRank" and r["codex"]["budget"] == 45
    md = report_markdown(r)
    assert "confirmed 1" in md and "Unresolved submissions" in md and "never retried" in md
    path, _ = save_and_queue(cfg, repo, r)
    assert Path(path).is_file()
    save_and_queue(cfg, repo, r)                                      # rerun updates, never duplicates
    assert repo.conn.execute("SELECT COUNT(*) FROM outbox WHERE kind='daily_report'").fetchone()[0] == 1


def test_mail_failure_is_visible_in_report(env):
    cfg, repo = env
    cfg.mail.enabled = True
    with pytest.raises(MailAuthError):
        check_gmail(cfg, repo)                                        # no token yet
    r = build_daily_report(cfg, repo, DAY, now=NOW)
    assert r["mail_monitor"].startswith("error") and "mail-auth" in r["mail_monitor"]


def test_disabled_mail_is_not_read(env):
    cfg, repo = env
    with pytest.raises(MailAuthError, match="disabled"):
        check_gmail(cfg, repo)


# ------------------------------------------------------------------ Gmail client (mocked transport)
def _secrets(tmp_path, scope="https://www.googleapis.com/auth/gmail.readonly", purpose="read", expires=10 ** 10):
    (tmp_path / "gmail_client_secret.json").write_text(json.dumps({"installed": {"client_id": "cid",
                                                                                 "client_secret": "cs"}}))
    (tmp_path / f"gmail_{purpose}_token.json").write_text(json.dumps({"access_token": "AT", "refresh_token": "RT",
                                                                      "expires_at": expires, "scope": scope}))
    return tmp_path


def test_gmail_identity_must_match_before_any_read(tmp_path):
    calls = []

    def t(method, url, headers, body):
        calls.append(url)
        if url.endswith("/profile"):
            return 200, json.dumps({"emailAddress": "other@example.com"}).encode()
        return 200, b'{"messages": []}'
    c = GmailClient(_secrets(tmp_path), "read", t)
    with pytest.raises(MailAuthError, match="does not match"):
        fetch_job_mail(c, ME, 7)
    assert not any("/messages" in u for u in calls)


def test_gmail_reads_with_narrow_query_and_refreshes_token(tmp_path):
    import base64
    calls = []
    body = base64.urlsafe_b64encode(CONF.encode()).decode()

    def t(method, url, headers, data):
        calls.append((method, url))
        if url.startswith("https://oauth2.googleapis.com/token"):
            return 200, b'{"access_token": "AT2", "expires_in": 3600}'
        if url.endswith("/profile"):
            return 200, json.dumps({"emailAddress": ME}).encode()
        if "/messages?" in url:
            return 200, b'{"messages": [{"id": "abc123def456"}]}'
        return 200, json.dumps({"id": "abc123def456", "internalDate": "1797200000000", "payload": {
            "headers": [{"name": "From", "value": "Example Robotics <x@us.greenhouse-mail.io>"},
                        {"name": "To", "value": ME}, {"name": "Subject", "value": "Thanks for applying"}],
            "mimeType": "text/plain", "body": {"data": body}}}).encode()
    c = GmailClient(_secrets(tmp_path, expires=0), "read", t)
    msgs = fetch_job_mail(c, ME, 7)
    assert calls[0][1].startswith("https://oauth2.googleapis.com/token")      # expired token refreshed first
    assert any("newer_than%3A7d" in u for _, u in calls) and all(m == "GET" for m, u in calls[1:])
    assert msgs[0].subject == "Thanks for applying" and "received your application" in msgs[0].body
    assert json.loads((tmp_path / "gmail_read_token.json").read_text())["access_token"] == "AT2"   # local file


def test_read_client_cannot_send_and_scope_is_checked(tmp_path):
    c = GmailClient(_secrets(tmp_path), "read", lambda *a: (200, b"{}"))
    with pytest.raises(MailAuthError, match="read-only"):
        c.send(ME, "s", "b")
    other = tmp_path / "send_dir"
    other.mkdir()
    with pytest.raises(MailAuthError, match="scope"):         # a read-scoped token can never be used to send
        GmailClient(_secrets(other, purpose="send"), "send")


def test_cli_fixture_mode(env):
    cfg, repo = env
    _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad")
    from job_agent.cli import app
    r = CliRunner().invoke(app, ["mail-check", "--fixtures", str(FIX), "--account", ME,
                                 "--config", str(cfg.path("config/preferences.yaml"))])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["confirmed"]

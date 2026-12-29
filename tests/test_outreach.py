"""Startup outreach: ids, consistency checks, categories, drafts, Gmail edits, reconciliation, never sending."""
import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import job_agent.cli  # noqa: F401
from job_agent import outreach as O
from job_agent.db import Repo
from job_agent.mail import drafts as D
from job_agent.util import sha256_file

DAY = "2026-12-15"
CAND = {"name": "Alex Example", "pitch": "I build backend and AI systems; I'm finishing an M.S. in CS."}
AV = "2027-05"


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path / "db.sqlite3")


@pytest.fixture
def resume(tmp_path, repo):
    p = tmp_path / "resume.pdf"
    p.write_bytes(b"%PDF-1.4 synthetic")
    repo.conn.execute("INSERT INTO jobs(id, employer, employer_norm, title, first_seen_at, status) "
                      "VALUES ('j','x','x','t','2026-12-01','ELIGIBLE')")
    repo.add_artifact(job_id="j", version=1, cache_key="k", pdf_path=str(p), pdf_hash=sha256_file(p),
                      validation_status="PDF_VALIDATED")
    return {"path": str(p), "sha256": sha256_file(p), "version": "v1"}


def _company(repo, name="Acme AI", site="https://www.acme.ai", **kw):
    return O.upsert_company(repo, name=name, website=site, product="An agent platform for support teams",
                            country="US", **kw)


def _verified_contact(repo, cid, email="jane@acme.ai", name="Jane Doe"):
    ct = O.add_contact(repo, cid, name=name, role="CTO", email=email, email_source_url="https://acme.ai/team")
    ok, _ = O.verify_contact(repo, ct, lambda url: f"<p>Contact {email}</p>")
    assert ok
    return ct


def _ready(repo, resume, category="EXPLORATORY_OUTREACH", **kw):
    cid = _company(repo)
    ct = _verified_contact(repo, cid)
    job = {"title": "Software Engineer, New Grad", "url": "https://jobs.ashbyhq.com/acme/1"} \
        if category == "ACTIVE_HIRING" else None
    if category == "HIRING_SIGNALS":
        O.add_signal(repo, cid, "funding", "Acme AI raised a $20M Series A", "https://news.example/acme", "2026-12-01")
    oid = O.create_outreach(repo, DAY, cid, ct, category, job=job, contact_reason="Jane leads engineering")
    chk = O.prepare_local_draft(repo, oid, CAND, AV, resume)
    assert chk.ok, chk.problems
    return cid, ct, oid


# ------------------------------------------------------------------ ids and duplicates
def test_ids_are_stable_and_company_names_cannot_collide(repo):
    a = _company(repo, "Acme", "https://acme.ai")
    b = _company(repo, "Acme", "https://acme.com")           # same name, different company
    assert a != b and a == O.company_id("acme.ai") and a == _company(repo, "Acme AI", "http://www.acme.ai/x")


def test_one_contact_per_company_and_no_duplicate_outreach(repo):
    cid = _company(repo)
    ct1 = _verified_contact(repo, cid)
    ct2 = _verified_contact(repo, cid, "bob@acme.ai", "Bob Roe")
    O.create_outreach(repo, DAY, cid, ct1, "EXPLORATORY_OUTREACH")
    with pytest.raises(ValueError, match="one contact per company"):
        O.create_outreach(repo, "2026-12-16", cid, ct2, "EXPLORATORY_OUTREACH")


def test_duplicate_gmail_draft_is_refused(repo, resume, tmp_path):
    _, _, oid = _ready(repo, resume)
    c = FakeDrafts()
    O.push_gmail_draft(repo, oid, c, AV)
    with pytest.raises(ValueError, match="already has a Gmail draft"):
        O.push_gmail_draft(repo, oid, c, AV)


# ------------------------------------------------------------------ contacts
def test_contacts_need_a_public_source_and_verification(repo):
    cid = _company(repo)
    with pytest.raises(ValueError):
        O.add_contact(repo, cid, name="Jane", role="CEO", email="jane@acme.ai", email_source_url=None)
    ct = O.add_contact(repo, cid, name="Jane", role="CEO", email="jane@acme.ai", email_source_url="https://x.y/a")
    ok, why = O.verify_contact(repo, ct, lambda url: "no address here")
    assert not ok and "not found" in why
    oid = O.create_outreach(repo, DAY, cid, ct, "EXPLORATORY_OUTREACH")
    assert "contact email not verified on its public source page" in O.validate(repo, oid, AV).problems


def test_no_contact_means_research_candidate_without_draft(repo, resume):
    cid = _company(repo)
    oid = O.create_outreach(repo, DAY, cid, None, "HIRING_SIGNALS")
    chk = O.prepare_local_draft(repo, oid, CAND, AV, resume)
    assert not chk.ok and any("research candidate" in p for p in chk.problems)


# ------------------------------------------------------------------ consistency checks
def test_company_mismatch_contact_from_another_company(repo, resume):
    a = _company(repo)
    b = _company(repo, "Globex", "https://globex.io")
    ct_b = _verified_contact(repo, b, "ceo@globex.io", "Gil Ex")
    oid = O.create_outreach(repo, DAY, a, ct_b, "EXPLORATORY_OUTREACH")
    chk = O.prepare_local_draft(repo, oid, CAND, AV, resume)
    assert not chk.ok and "contact belongs to a different company" in chk.problems


def test_body_naming_another_company_is_rejected(repo, resume):
    _company(repo, "Globex", "https://globex.io")
    _, _, oid = _ready(repo, resume)
    rec = repo.conn.execute("SELECT body FROM outreach WHERE id=?", (oid,)).fetchone()
    chk = O.validate(repo, oid, AV, body=rec["body"] + "\nI also love Globex.")
    assert any("another company" in p for p in chk.problems)


def test_recipient_mismatch_and_wrong_domain(repo, resume):
    cid, ct, oid = _ready(repo, resume)
    assert any("differs from the record" in p for p in O.validate(repo, oid, AV, to="someone@acme.ai").problems)
    repo.conn.execute("UPDATE contacts SET email='jane@freemail.example' WHERE id=?", (ct,))
    assert any("not the company's domain" in p for p in O.validate(repo, oid, AV, to="jane@freemail.example").problems)


def test_incorrect_attachment_is_rejected(repo, resume, tmp_path):
    _, _, oid = _ready(repo, resume)
    Path(resume["path"]).write_bytes(b"%PDF-1.4 changed")
    assert "resume bytes differ from the recorded hash" in O.validate(repo, oid, AV).problems
    other = tmp_path / "other.pdf"
    other.write_bytes(b"%PDF other")
    assert "resume is not a validated artifact" in O.validate(repo, oid, AV, resume_path=str(other),
                                                               resume_sha256=sha256_file(other)).problems


def test_build_mime_refuses_a_changed_attachment(tmp_path):
    p = tmp_path / "r.pdf"
    p.write_bytes(b"a")
    with pytest.raises(ValueError):
        D.build_mime("a@b.co", "s", "b", p, "0" * 64, "out_1")


# ------------------------------------------------------------------ categories and availability
def test_no_invented_openings_for_signals_and_exploratory(repo, resume):
    cid = _company(repo)
    with pytest.raises(ValueError, match="no invented openings"):
        O.create_outreach(repo, DAY, cid, None, "EXPLORATORY_OUTREACH", job={"title": "SWE", "url": "https://x"})
    _, _, oid = _ready(repo, resume)
    rec = repo.conn.execute("SELECT * FROM outreach WHERE id=?", (oid,)).fetchone()
    assert rec["job_url"] is None and rec["hiring_status"] == O.NO_OPENING
    assert "future" in rec["body"] and "May 2027" in rec["body"]
    bad = rec["body"] + "\nI'd love to apply for the role you posted."
    assert "body claims an opening that is not verified" in O.validate(repo, oid, AV, body=bad).problems


def test_active_hiring_requires_the_official_job_url(repo, resume):
    cid = _company(repo)
    with pytest.raises(ValueError):
        O.create_outreach(repo, DAY, cid, None, "ACTIVE_HIRING", job={"title": "SWE"})


def test_hiring_signal_email_cites_the_signal(repo, resume):
    _, _, oid = _ready(repo, resume, "HIRING_SIGNALS")
    body = repo.conn.execute("SELECT body FROM outreach WHERE id=?", (oid,)).fetchone()["body"]
    assert "Series A" in body and not O.OPENING_CLAIM_RX.search(body)


def test_outdated_availability_is_flagged(repo, resume):
    _, _, oid = _ready(repo, resume)
    body = repo.conn.execute("SELECT body FROM outreach WHERE id=?", (oid,)).fetchone()["body"]
    chk = O.validate(repo, oid, AV, body=body.replace("May 2027", "June 2027"))
    assert any("differs from May 2027" in p for p in chk.problems)


def test_no_draft_without_a_confirmed_pitch(repo, resume):
    cid = _company(repo)
    ct = _verified_contact(repo, cid)
    oid = O.create_outreach(repo, DAY, cid, ct, "EXPLORATORY_OUTREACH")
    assert not O.prepare_local_draft(repo, oid, {"name": "A", "pitch": ""}, AV, resume).ok


# ------------------------------------------------------------------ Gmail: drafts only, edits, reconciliation
class FakeDrafts:
    def __init__(self):
        self.store, self.n = {}, 0

    def create(self, raw):
        self.n += 1
        did = f"d{self.n}"
        self.store[did] = D.parse_raw(base64.urlsafe_b64encode(raw).decode())
        return {"draft_id": did, "message_id": f"m{self.n}", "thread_id": f"t{self.n}", "link": "L"}

    def get(self, did):
        return self.store.get(did)

    def update(self, did, raw):
        self.store[did] = D.parse_raw(base64.urlsafe_b64encode(raw).decode())
        return {"draft_id": did, "message_id": "m", "thread_id": "t", "link": "L"}


def test_gmail_draft_carries_record_id_and_exact_attachment(repo, resume):
    _, _, oid = _ready(repo, resume)
    c = FakeDrafts()
    d = O.push_gmail_draft(repo, oid, c, AV)
    got = c.store[d["draft_id"]]
    assert got["outreach_id"] == oid and got["to"] == "jane@acme.ai"
    assert got["attachments"][0]["sha256"] == resume["sha256"]


def test_manual_gmail_edit_is_never_overwritten(repo, resume):
    _, _, oid = _ready(repo, resume)
    c = FakeDrafts()
    d = O.push_gmail_draft(repo, oid, c, AV)
    c.store[d["draft_id"]]["body"] = "My own words in Gmail"            # the user edited in Gmail
    v = repo.conn.execute("SELECT version, body FROM outreach WHERE id=?", (oid,)).fetchone()
    res = O.save_edit(repo, oid, v["version"], AV, body=v["body"] + "\nP.S.", client=c)
    assert res.conflict and not res.ok and c.store[d["draft_id"]]["body"] == "My own words in Gmail"


def test_save_edit_syncs_when_gmail_is_unchanged_and_checks_versions(repo, resume):
    _, _, oid = _ready(repo, resume)
    c = FakeDrafts()
    d = O.push_gmail_draft(repo, oid, c, AV)
    v = repo.conn.execute("SELECT version, body FROM outreach WHERE id=?", (oid,)).fetchone()
    assert O.save_edit(repo, oid, v["version"] - 1, AV, body="x", client=c).conflict      # stale form
    res = O.save_edit(repo, oid, v["version"], AV, body=v["body"] + "\nThanks again.", client=c)
    assert res.ok and c.store[d["draft_id"]]["body"].strip().endswith("Thanks again.")
    res = O.save_edit(repo, oid, v["version"] + 1, AV, to="other@acme.ai", client=c)
    assert not res.ok and "new contact" in res.problems[0]


class FakeRead:
    def __init__(self, msgs):
        self.msgs = msgs

    def thread_messages(self, tid):
        return self.msgs


def test_reconcile_records_what_was_actually_sent_and_learns_corrected_address(repo, resume):
    cid, ct, oid = _ready(repo, resume)
    c = FakeDrafts()
    d = O.push_gmail_draft(repo, oid, c, AV)
    del c.store[d["draft_id"]]                                           # the user sent it
    sent = {"to": "Jane <jane.doe@acme.ai>", "subject": "Edited subject", "body": "Edited body",
            "attachments": [{"filename": "resume.pdf", "sha256": resume["sha256"]}], "outreach_id": oid}
    reply = {"to": "", "subject": "Re", "body": "Hi!", "attachments": [], "outreach_id": ""}
    r = FakeRead([{"labelIds": ["SENT"], "internal_date": "2026-12-16T10:00:00Z", "parsed": sent},
                  {"labelIds": ["INBOX"], "internal_date": "2026-12-17T10:00:00Z", "parsed": reply}])
    out = O.reconcile(repo, c, r)
    rec = repo.conn.execute("SELECT * FROM outreach WHERE id=?", (oid,)).fetchone()
    assert out["sent"] == 1 and rec["sent_subject"] == "Edited subject" and rec["sent_body"] == "Edited body"
    assert rec["reply_status"] == "REPLIED"
    new = repo.conn.execute("SELECT * FROM contacts WHERE provenance='user_corrected'").fetchone()
    assert new["email"] == "jane.doe@acme.ai" and new["needs_verification"] == 1
    assert repo.conn.execute("SELECT superseded_by FROM contacts WHERE id=?", (ct,)).fetchone()[0] == new["id"]


def test_one_followup_after_seven_days_without_reply(repo, resume):
    _, _, oid = _ready(repo, resume)
    repo.conn.execute("UPDATE outreach SET sent_status='SENT', sent_at='2026-12-01T00:00:00Z', sent_subject='Hi' "
                      "WHERE id=?", (oid,))
    now = datetime(2026, 12, 9, tzinfo=timezone.utc)
    assert O.due_followups(repo, now) == [oid]
    fid = O.create_followup(repo, oid, CAND, "2026-12-09")
    assert O.due_followups(repo, now) == []
    with pytest.raises(ValueError):
        O.create_followup(repo, oid, CAND, "2026-12-10")
    assert repo.conn.execute("SELECT review_status FROM outreach WHERE id=?", (fid,)).fetchone()[0] == "DRAFTED_LOCAL"


# ------------------------------------------------------------------ never sending
def test_drafts_transport_refuses_every_send_endpoint():
    calls = []
    t = D.no_send(lambda m, u, h, b: calls.append(u) or (200, b"{}"))
    for url in ("https://gmail.googleapis.com/gmail/v1/users/me/drafts/send",
                "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"):
        with pytest.raises(D.SendForbidden):
            t("POST", url, {}, b"{}")
    t("POST", "https://gmail.googleapis.com/gmail/v1/users/me/drafts", {}, b"{}")
    assert len(calls) == 1


def test_no_send_code_path_in_outreach_or_dashboard():
    src = Path(__file__).resolve().parents[1] / "src" / "job_agent"
    for rel in ("outreach.py", "mail/drafts.py", *[str(p.relative_to(src)) for p in (src / "dashboard").rglob("*")
                                                    if p.is_file() and p.suffix in (".py", ".html")]):
        text = (src / rel).read_text(encoding="utf-8")
        assert ".send(" not in text and "messages/send" not in text.replace("refuses", ""), rel
    assert not hasattr(D.DraftClient, "send_draft")


def test_markdown_exports_are_generated_from_the_db(repo, resume, tmp_path):
    _ready(repo, resume)
    files = O.export_markdown(repo, tmp_path, DAY)
    daily = files[0].read_text(encoding="utf-8")
    assert "## 1. Acme AI - EXPLORATORY_OUTREACH" in daily and O.NO_OPENING in daily and "May 2027" in daily
    assert "Generated from the database" in files[1].read_text(encoding="utf-8")


def test_active_hiring_without_a_job_title_gets_no_draft(repo, resume):
    """Regression: an opening without a role name produced "the None role" in the email."""
    from job_agent import outreach_style as ST
    cid = _company(repo)
    ct = _verified_contact(repo, cid)
    oid = O.create_outreach(repo, DAY, cid, ct, "ACTIVE_HIRING", job={"url": "https://jobs.ashbyhq.com/acme/1"})
    chk = O.prepare_local_draft(repo, oid, CAND, AV, resume)
    assert not chk.ok and any("job title" in p for p in chk.problems)
    rec = repo.conn.execute("SELECT body, review_status FROM outreach WHERE id=?", (oid,)).fetchone()
    assert rec["body"] is None and rec["review_status"] == "NEEDS_CORRECTION"
    with pytest.raises(ValueError, match="job title"):
        O.push_gmail_draft(repo, oid, FakeDrafts(), AV)
    rec = {"category": "ACTIVE_HIRING", "job_title": None}
    assert "None" not in ST.discovery_sentence(rec, {"discovery_source": ""}, [], "Acme AI")


def test_verify_before_sending_agrees_with_the_email_source_check(repo, resume):
    """Regression: the Verification rows said the address was found on its source page while "Verify before
    sending" still said it was not verified (a note left from an earlier failed draft attempt)."""
    cid = _company(repo)
    ct = O.add_contact(repo, cid, name="Jane Doe", role="CTO", email="jane@acme.ai",
                       email_source_url="https://acme.ai/team")
    oid = O.create_outreach(repo, DAY, cid, ct, "EXPLORATORY_OUTREACH", uncertainties=["check the product"])
    O.prepare_local_draft(repo, oid, CAND, AV, resume)                  # fails: contact not verified yet
    r = O.queue(repo)[0]
    assert r["checks"][0]["ok"] is False and O.ADDRESS_UNVERIFIED in r["uncertainties"]
    assert O.verify_contact(repo, ct, lambda url: "<p>jane@acme.ai</p>")[0]
    r = O.queue(repo)[0]
    assert r["checks"][0]["ok"] is True
    assert not any("not verified" in u or "not yet verified" in u for u in r["uncertainties"])
    stored = json.loads(repo.conn.execute("SELECT uncertainties FROM outreach WHERE id=?", (oid,)).fetchone()[0])
    assert not any("not verified" in u for u in stored)
    # an older stored note is hidden as well once the address is verified
    repo.conn.execute("UPDATE outreach SET uncertainties=? WHERE id=?",
                      (json.dumps(["address not yet verified on its source page", "check the product"]), oid))
    assert O.queue(repo)[0]["uncertainties"] == ["check the product"]

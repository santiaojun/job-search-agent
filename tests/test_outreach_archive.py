"""Archiving finished outreach records: closed (or hidden when sent), never deleted, still deduplicated."""
import json

import pytest

import job_agent.cli  # noqa: F401
from job_agent import outreach as O
from job_agent import startup_sources as SS
from job_agent.db import Repo

from test_outreach import AV, FakeDrafts, FakeRead, _ready  # noqa: F401  (resume fixture below)
from test_outreach import resume  # noqa: F401


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path / "db.sqlite3")


def _rec(repo, oid):
    return repo.conn.execute("SELECT * FROM outreach WHERE id=?", (oid,)).fetchone()


def test_archive_closes_a_record_clears_its_local_text_and_keeps_the_company(repo, resume):
    cid, _, oid = _ready(repo, resume)
    assert _rec(repo, oid)["body"]
    res = O.archive(repo, oid, "APPLIED")
    r = _rec(repo, oid)
    assert res["action"] == "closed" and res["before"]["review_status"] == "DRAFTED_LOCAL"
    assert r["review_status"] == "CLOSED" and r["archive_reason"] == "APPLIED" and r["archived_at"]
    assert r["body"] is None and r["sent_status"] == "NOT_SENT"
    # never deleted: the company keeps its record, so discovery still treats it as taken
    assert repo.conn.execute("SELECT 1 FROM companies WHERE id=?", (cid,)).fetchone()
    assert "acme.ai" in SS._taken_domains(repo)
    with pytest.raises(ValueError, match="one contact per company"):
        O.create_outreach(repo, "2026-12-30", cid, None, "EXPLORATORY_OUTREACH")
    audit = repo.conn.execute("SELECT detail FROM audit_log WHERE action='outreach_archive' AND entity_id=?",
                              (oid,)).fetchone()
    assert json.loads(audit[0])["before"]["review_status"] == "DRAFTED_LOCAL"


def test_archive_keeps_a_sent_record_and_only_hides_it(repo, resume):
    _, _, oid = _ready(repo, resume)
    repo.conn.execute("UPDATE outreach SET review_status='DRAFTED_GMAIL', sent_status='SENT', "
                      "sent_at='2026-12-16T10:00:00Z', sent_body='what was sent' WHERE id=?", (oid,))
    body = _rec(repo, oid)["body"]
    res = O.archive(repo, oid, "APPLIED")
    r = _rec(repo, oid)
    assert res["action"] == "hidden" and r["archived_at"] and r["archive_reason"] == "SENT_HIDDEN"
    assert r["review_status"] == "DRAFTED_GMAIL" and r["sent_status"] == "SENT"
    assert r["sent_body"] == "what was sent" and r["body"] == body
    assert O.archive(repo, oid, "APPLIED")["action"] == "unchanged"          # idempotent


def test_default_view_hides_archived_records(repo, resume):
    _, _, oid = _ready(repo, resume)
    O.archive(repo, oid, "APPLIED")
    assert [r["id"] for r in O.queue(repo)] == [oid]                         # exports see everything
    assert O.queue(repo, archived="hide") == []
    assert [r["id"] for r in O.queue(repo, archived="only")] == [oid]


def test_reconcile_leaves_a_closed_record_closed_when_its_gmail_draft_is_deleted(repo, resume):
    _, _, oid = _ready(repo, resume)
    c = FakeDrafts()
    d = O.push_gmail_draft(repo, oid, c, AV)
    O.archive(repo, oid, "APPLIED")
    del c.store[d["draft_id"]]                                               # the user deletes it in Gmail
    out = O.reconcile(repo, c, FakeRead([]))
    r = _rec(repo, oid)
    assert out["deleted"] == 1 and r["review_status"] == "CLOSED" and r["archive_reason"] == "APPLIED"


def test_reconcile_still_tracks_replies_to_hidden_sent_records(repo, resume):
    _, _, oid = _ready(repo, resume)
    c = FakeDrafts()
    O.push_gmail_draft(repo, oid, c, AV)
    repo.conn.execute("UPDATE outreach SET sent_status='SENT', sent_at='2026-12-16T10:00:00Z' WHERE id=?", (oid,))
    O.archive(repo, oid, "APPLIED")
    reply = {"to": "", "subject": "Re", "body": "Hi!", "attachments": [], "outreach_id": ""}
    O.reconcile(repo, c, FakeRead([{"labelIds": ["INBOX"], "internal_date": "2026-12-17T10:00:00Z",
                                    "parsed": reply}]))
    assert _rec(repo, oid)["reply_status"] == "REPLIED"


def test_master_tracker_lists_archived_records_separately(repo, resume, tmp_path):
    _, _, oid = _ready(repo, resume)
    O.archive(repo, oid, "APPLIED")
    daily, master, _ = O.export_markdown(repo, tmp_path, "2026-12-15")
    m = master.read_text(encoding="utf-8")
    assert "## Archived" in m and f"`{oid}`" in m.split("## Archived", 1)[1]
    assert "CLOSED" in m and "APPLIED" in m
    d = daily.read_text(encoding="utf-8")
    assert "archived APPLIED" in d and "local draft text was cleared" in d


def test_find_by_company_name(repo, resume):
    _, _, oid = _ready(repo, resume)
    assert O.find_outreach_by_company(repo, "acme ai") == [oid]
    assert O.find_outreach_by_company(repo, "Nobody") == []

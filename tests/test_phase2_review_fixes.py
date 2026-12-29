"""Phase 2 task 3: regression tests for the verified high findings of CODEX_REVIEW_2 (R2-01..R2-17).
Synthetic data only; browser cases use pages on 127.0.0.1 and never submit."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
import typer
import yaml

import job_agent.cli  # noqa: F401  (registers the CLI modules in import order)
from job_agent.answers import Answers, FormField, Resolution, classify_field
from job_agent.db import Repo
from job_agent.facts import FactRegistry
from job_agent.models import Fact
from job_agent.package import (PackageError, attempt_id, begin_assist, check_pdf_facts, end_assist,
                               interruption_reason, package_dir, record_assist, unusable_fact_ids, update_assist)
from job_agent.resources import LockBusy, ProcessLock
from job_agent.tracker import Tracker
from test_mail import _app, env  # noqa: F401  (fixture)


# ------------------------------------------------------------------ R2-01: submitted jobs are never reopened
@pytest.mark.parametrize("final", ["CONFIRMED", "SUBMITTED", "WITHDRAWN"])
def test_apply_refuses_submitted_or_finished_applications(env, final):  # noqa: F811
    from job_agent.cli_apply import _interruption_guard
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad", status="APPROVED")
    if final == "CONFIRMED":
        record_assist(repo, jid, "CONFIRMED", "Your application was successfully submitted", "https://x.example/ok")
    elif final == "SUBMITTED":
        Tracker(repo).move(jid, "SUBMITTED")
    else:
        Tracker(repo).move(jid, "WITHDRAWN")
    with pytest.raises(typer.Exit):
        _interruption_guard(cfg, repo, jid)


# ------------------------------------------------------------------ R2-02: one interruption gate everywhere
def test_interruption_reason_covers_markers_unknown_and_unverified(env):  # noqa: F811
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad", status="RESUME_READY")
    package_dir(cfg, jid).mkdir(parents=True, exist_ok=True)
    assert interruption_reason(cfg, repo, jid) is None
    p = begin_assist(cfg, jid)
    assert "still open" in interruption_reason(cfg, repo, jid)          # this test process is alive
    p.unlink()
    repo.conn.execute("UPDATE applications SET error_code='ASSIST_INTERRUPTED_UNVERIFIED' WHERE job_id=?", (jid,))
    repo.conn.commit()
    assert "may have been used to submit" in interruption_reason(cfg, repo, jid)


def test_dry_run_reset_never_releases_a_job_that_had_a_review_window(env, monkeypatch):  # noqa: F811
    from job_agent import recovery
    cfg, repo = env
    a = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad", status="RESUME_READY")
    b = _app(cfg, repo, 2, "Example Agents", "Software Engineer, Agent", status="RESUME_READY")
    c = _app(cfg, repo, 3, "Example Labs", "Software Engineer I", status="RESUME_READY")
    for j in (a, b, c):
        repo.conn.execute("INSERT INTO artifacts(job_id, version, cache_key, engine, validation_status, created_at) "
                          "VALUES (?,1,?, 'deterministic', 'PDF_VALIDATED', '2026-12-08T20:00:00Z')", (j, f"k{j}"))
    repo.conn.commit()
    repo.event("submit_assist", "NOT_SUBMITTED", job_id=b)               # b had a review window
    root = cfg.path("runs/packages")
    (root / c).mkdir(parents=True)
    (root / c / "assist_attempt.interrupted-1.json").write_text("{}", encoding="utf-8")
    assert recovery.dry_run_selections(repo, root) == [a]


# ------------------------------------------------------------------ R2-05: lock and attempt ownership
def test_os_lock_admits_exactly_one_owner(tmp_path):
    p = tmp_path / "browser.lock"
    a = ProcessLock(p)
    a.acquire("browser")
    b = ProcessLock(p, alive=lambda pid: False)       # even if the pid file looked stale, the OS lock decides
    with pytest.raises(LockBusy):
        b.acquire("browser")
    a.release()
    b.acquire("browser")
    b.release()


def test_only_the_owner_updates_or_removes_its_attempt(env):  # noqa: F811
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad", status="RESUME_READY")
    package_dir(cfg, jid).mkdir(parents=True, exist_ok=True)
    mine = attempt_id(begin_assist(cfg, jid))
    end_assist(cfg, jid, "someone-else")
    update_assist(cfg, jid, 3, "someone-else")
    p = package_dir(cfg, jid) / "assist_attempt.json"
    assert p.is_file() and json.loads(p.read_text(encoding="utf-8"))["submit_requests"] == 0
    end_assist(cfg, jid, mine)
    assert not p.exists()


# ------------------------------------------------------------------ R2-07: stale request files
def test_request_files_older_than_the_window_are_discarded(tmp_path):
    from job_agent.ats.engine import AUDIT_FILE, ApplicationEngine
    eng = ApplicationEngine(None, Answers({}), tmp_path)
    eng._t0 = time.time()
    old = tmp_path / AUDIT_FILE
    old.write_text("x", encoding="utf-8")
    os.utime(old, (eng._t0 - 3600, eng._t0 - 3600))
    assert not eng._take(AUDIT_FILE) and not old.exists()
    old.write_text("x", encoding="utf-8")                             # a fresh request is taken
    assert eng._take(AUDIT_FILE)


# ------------------------------------------------------------------ R2-08: protected questions
@pytest.mark.parametrize("label", ["Are you 21 years or older?", "Are you at least 18 years of age?",
                                   "Do you meet the minimum age requirement?"])
def test_age_questions_are_sensitive(label):
    kind, key = classify_field(FormField(idx="0", tag="input", type="text", label=label, name="q"))
    assert (kind, key) == ("sensitive", "age")


def test_reserved_questions_are_never_drafted(tmp_path):
    from job_agent.ats.engine import ApplicationEngine
    f = FormField(idx="0", tag="textarea", type="textarea", label="Why this company?", name="q1")
    asked = []
    eng = ApplicationEngine(None, Answers({}, {}, ["Why this company?"]), tmp_path,
                            draft_provider=lambda labels: asked.append(labels) or {})
    r = Resolution(f, "free_text", None, "skip", reason="you complete this in the browser")
    eng._prefill_drafts(None, [r], [{"action": "skip"}], [])
    assert asked == []


# ------------------------------------------------------------------ R2-10: held facts
def _facts(tmp_path: Path, disputed: list[str]):
    reg = FactRegistry([Fact(id="p.b1", kind="bullet", status="approved_master", source="t", text="Built a thing"),
                        Fact(id="p.b2", kind="bullet", status="approved_master", source="t", text="Shipped it")])
    reg.save(tmp_path / "profile" / "facts.yaml")
    (tmp_path / "profile" / "disputed_facts.yaml").write_text(
        yaml.safe_dump({"disputed": {d: "evidence missing" for d in disputed}}), encoding="utf-8")

    class Cfg:
        paths = type("P", (), {"facts": "profile/facts.yaml"})()

        def path(self, rel):
            return tmp_path / rel
    return Cfg()


def test_pdf_citing_a_fact_put_on_hold_is_not_attached(tmp_path):
    cfg = _facts(tmp_path, ["p.b2"])
    pdf = tmp_path / "runs" / "v1" / "resume.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF")
    (pdf.parent / "manifest.json").write_text(json.dumps({"fact_ids": ["p.b1"]}), encoding="utf-8")
    check_pdf_facts(cfg, pdf)                                          # only usable facts: fine
    (pdf.parent / "manifest.json").write_text(json.dumps({"fact_ids": ["p.b1", "p.b2"]}), encoding="utf-8")
    with pytest.raises(PackageError, match="p.b2"):
        check_pdf_facts(cfg, pdf)
    (pdf.parent / "manifest.json").unlink()
    with pytest.raises(PackageError, match="manifest is missing"):
        check_pdf_facts(cfg, pdf)
    assert unusable_fact_ids(cfg, ["p.b1", "nope"]) == ["nope"]


def test_approved_draft_citing_a_held_fact_is_not_used(tmp_path, monkeypatch):
    import job_agent.cli_apply as ca
    cfg = _facts(tmp_path, ["p.b2"])
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    monkeypatch.setattr(ca, "package_dir", lambda c, j: pkg)
    (pkg / "answers.override.yaml").write_text(yaml.safe_dump({"answers": {"Why us?": "old draft",
                                                                           "Why now?": "good draft"}}),
                                               encoding="utf-8")
    (pkg / "drafts.json").write_text(json.dumps([
        {"question": "Why us?", "status": "approved", "fact_ids": ["p.b2"]},
        {"question": "Why now?", "status": "approved", "fact_ids": ["p.b1"]}]), encoding="utf-8")
    ans = ca.answers_for(cfg, "j1")
    assert "Why us?" not in ans.overrides and ans.overrides["Why now?"] == "good draft"


# ------------------------------------------------------------------ R2-14: shared careers URLs
def test_shared_url_merges_only_into_the_matching_requisition(synthetic_cfg):
    from job_agent.jobstore import JobStore
    from job_agent.models import JobInput
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    st = JobStore(repo)
    url = "https://careers.example.com/jobs"

    def job(req, emp="Example Robotics", title="Software Engineer"):
        return JobInput(source="t", source_id=f"s-{req}-{emp}", employer=emp, title=title, country="US",
                        location="Remote", requisition_id=req, source_url=url, jd_text="x" * 50, apply_url=url)
    a = st.upsert(job("REQ-A")).job_id
    b = st.upsert(job("REQ-B", title="Data Engineer")).job_id
    assert a != b
    again = st.upsert(job("REQ-B", emp="Example Robotics Inc", title="Data Engineer"))
    assert again.job_id == b                                           # matched by URL + requisition
    lone = st.upsert(job(None, emp="Example Robotics", title="Platform Engineer"))
    assert lone.job_id not in (a, b)                                   # ambiguous shared URL: not merged


# ------------------------------------------------------------------ R2-16: outbox
def test_outbox_refuses_a_notify_address_that_is_not_the_account(env):  # noqa: F811
    from job_agent.mail.notify import _allowed_recipient
    cfg, _ = env
    assert _allowed_recipient(cfg, cfg.mail.account)
    cfg.mail.notify_to = "typo@example.org"
    assert not _allowed_recipient(cfg, "typo@example.org")


def test_outbox_item_claimed_elsewhere_is_never_sent(env):  # noqa: F811
    from job_agent.mail.notify import deliver, queue
    cfg, repo = env
    cfg.mail.send_enabled = True
    queue(repo, cfg, "report", "k1", "subject", "body")
    repo.conn.execute("UPDATE outbox SET status='SENDING'")             # another process owns it
    repo.conn.execute("UPDATE outbox SET status='QUEUED'")
    sent = []

    class Sender:
        def send(self, to, s, b):
            sent.append(to)
            return "id"
    real = repo.conn.execute

    def racing(sql, *a):                                               # the claim loses the race
        if sql.startswith("UPDATE outbox SET status='SENDING'"):
            real("UPDATE outbox SET status='SENDING'")
        return real(sql, *a)
    repo.conn = _Proxy(repo.conn, racing)
    out = deliver(cfg, repo, Sender())
    assert sent == [] and out["sent"] == 0


class _Proxy:
    def __init__(self, conn, execute):
        self._c, self._e = conn, execute

    def execute(self, sql, *a):
        return self._e(sql, *a)

    def __getattr__(self, name):
        return getattr(self._c, name)


# ------------------------------------------------------------------ R2-17: token files
def test_token_writes_use_unique_temporary_files(tmp_path):
    from job_agent.mail.gmail import _write_secret
    p = tmp_path / "secrets" / "gmail_read_token.json"
    _write_secret(p, {"a": 1})
    _write_secret(p, {"a": 2})
    assert json.loads(p.read_text(encoding="utf-8")) == {"a": 2}
    assert [x.name for x in p.parent.iterdir()] == [p.name]           # no temporary file left behind


# ------------------------------------------------------------------ second review (R3-xx)
def test_explicit_zero_budget_is_a_ceiling_of_zero():                      # R3-12
    from job_agent.config import ExecutionCfg
    assert ExecutionCfg(max_daily_engine_calls=0).engine_budget(3) == 0


def test_manifest_without_cited_facts_is_refused(tmp_path):                 # R3-04
    cfg = _facts(tmp_path, [])
    pdf = tmp_path / "runs" / "v1" / "resume.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF")
    (pdf.parent / "manifest.json").write_text(json.dumps({"fact_ids": []}), encoding="utf-8")
    with pytest.raises(PackageError, match="no cited facts"):
        check_pdf_facts(cfg, pdf)


def test_draft_record_is_written_before_the_override(tmp_path, monkeypatch):  # R3-04
    from job_agent import drafts
    (tmp_path / "drafts.json").write_text(json.dumps([{"question": "Why?", "answer": "A", "status": "draft",
                                                        "fact_ids": ["p.b1"]}]), encoding="utf-8")
    order = []
    real = Path.write_text

    def spy(self, *a, **k):
        order.append(self.name)
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "write_text", spy)
    drafts.approve_drafts(tmp_path)
    assert order == ["drafts.json", "answers.override.yaml"]


def test_closed_listing_still_records_an_observed_submission(env):          # R3-06
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad", status="RESUME_READY")
    Tracker(repo).move(jid, "CLOSED")
    assert record_assist(repo, jid, "CONFIRMED", "Thank you for applying", "https://x.example/ok") == "CONFIRMED"


def test_same_url_and_requisition_is_one_posting_even_under_an_alias(synthetic_cfg):   # R3-05 (not a defect)
    from job_agent.jobstore import JobStore
    from job_agent.models import JobInput
    st = JobStore(Repo(synthetic_cfg.path(synthetic_cfg.paths.db)))
    url = "https://jobs.example-host.com/apply"

    def job(emp):
        return JobInput(source="t", source_id=f"s-{emp}", employer=emp, title="Software Engineer", country="US",
                        location="Remote", requisition_id="R-1", source_url=url, jd_text="x" * 50, apply_url=url)
    # one row per (URL, requisition) is a schema invariant (ux_jobs_url); a second name is an alias, never a crash
    assert st.upsert(job("Alpha Robotics")).job_id == st.upsert(job("Alpha Robotics Group")).job_id


def test_claim_returns_its_own_owner_id(env):                               # R3-08
    from job_agent.package import claim_assist
    cfg, repo = env
    jid = _app(cfg, repo, 1, "Example Robotics", "Software Engineer, New Grad", status="RESUME_READY")
    package_dir(cfg, jid).mkdir(parents=True, exist_ok=True)
    owner = claim_assist(cfg, jid)
    assert owner and attempt_id(package_dir(cfg, jid) / "assist_attempt.json") == owner

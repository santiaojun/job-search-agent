"""Live-pilot finding (2026-12-08): the headed review window must stay open until the human finishes or cancels,
and a submission made from that window must be recorded exactly once. Synthetic pages on 127.0.0.1 only."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from job_agent.ats.engine import CANCEL_FILE
from job_agent.db import Repo
from job_agent.package import record_assist
from job_agent.recovery import recover
from job_agent.tracker import Tracker
from test_phase3_ats import _engine, _human_submits, _job, pdf, server, session  # noqa: F401  (fixtures)

pytestmark = pytest.mark.browser


def _cancel_later(eng, seconds: float) -> threading.Timer:
    t = threading.Timer(seconds, lambda: (eng.out_dir / CANCEL_FILE).write_text("x", encoding="utf-8"))
    t.start()
    return t


def test_review_window_stays_open_until_cancelled(server, session, pdf, tmp_path):  # noqa: F811
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse", pdf, "Software Engineer, New Grad", adapter="greenhouse")
    before = len(server.posts)
    t0 = {}

    def human(page):                                     # the window is open for the human from here
        t0["t"] = time.monotonic()
        _cancel_later(eng, 2.0)
    res = eng.prefill(job, hold=True, hold_timeout_s=60, poll_s=0.2, human=human)
    t0 = t0["t"]
    took = time.monotonic() - t0
    assert res.status == "FORM_READY"
    assert res.hold is not None and res.hold.outcome == "NOT_SUBMITTED" and "assist-cancel" in res.hold.evidence
    assert took >= 1.8                                   # the window really waited for the human
    assert len(server.posts) == before                   # the tool never submitted anything
    assert not (eng.out_dir / CANCEL_FILE).exists()      # the request is consumed


def test_stale_cancel_file_does_not_end_a_new_window(server, session, pdf, tmp_path):  # noqa: F811
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse", pdf, "Software Engineer, New Grad", adapter="greenhouse")
    eng.out_dir.mkdir(parents=True, exist_ok=True)
    (eng.out_dir / CANCEL_FILE).write_text("old", encoding="utf-8")
    t0 = time.monotonic()
    res = eng.prefill(job, hold=True, hold_timeout_s=1.5, poll_s=0.2)
    assert res.hold.outcome == "NOT_SUBMITTED" and "timed out" in res.hold.evidence
    assert time.monotonic() - t0 >= 1.4


def test_submission_from_review_window_is_detected(server, session, pdf, tmp_path):  # noqa: F811
    eng = _engine(session, tmp_path)
    job = _job(server, "greenhouse", pdf, "Software Engineer, New Grad", adapter="greenhouse")
    res = eng.prefill(job, hold=True, hold_timeout_s=15, poll_s=0.2, human=_human_submits)
    assert res.hold.outcome == "CONFIRMED" and res.hold.posts_seen >= 1


def _human_types(page):
    page.locator("#q1").fill("synthetic text")
    page.locator("#q1").dispatch_event("change")


def test_ashby_form_state_saves_are_not_submissions(server, session, pdf, tmp_path):  # noqa: F811
    eng = _engine(session, tmp_path)
    beats = []
    eng.on_heartbeat = beats.append                                     # what recovery would see after a kill
    job = _job(server, "ashby/example/uuid", pdf, "AI Application Engineer (New Grad)", "JP", adapter="ashby")

    def human(page):
        _human_types(page)
        _cancel_later(eng, 2.5)
    res = eng.prefill(job, hold=True, hold_timeout_s=30, poll_s=0.2, human=human)
    assert any("ApiSetFormValue" in p for p in server.posts)            # the page did POST while typing
    assert res.hold.outcome == "NOT_SUBMITTED", res.hold.evidence       # ... but that is not a submission
    assert beats and max(beats) == 0                                    # heartbeat: no submit request seen


def test_ashby_real_submit_still_detected(server, session, pdf, tmp_path):  # noqa: F811
    eng = _engine(session, tmp_path)
    job = _job(server, "ashby/example/uuid", pdf, "AI Application Engineer (New Grad)", "JP", adapter="ashby")
    res = eng.prefill(job, hold=True, hold_timeout_s=15, poll_s=0.2,
                      human=lambda p: p.evaluate("() => { document.querySelectorAll('[required]')"
                                                 ".forEach(e => e.required = false);"
                                                 " document.querySelector('form').requestSubmit(); }"))
    assert res.hold.outcome == "CONFIRMED" and res.hold.posts_seen == 1


def test_user_can_correct_an_unknown_but_never_a_confirmation(tmp_path):
    from job_agent.package import record_manual
    from job_agent.tracker import TransitionError
    repo = _repo_with(tmp_path, "FORM_READY")
    record_assist(repo, "j1", "SUBMISSION_UNKNOWN", "2 submission request(s) observed")
    assert record_manual(repo, "j1", "NOT_SUBMITTED") == "RESUME_READY"
    row = repo.conn.execute("SELECT submitted_at, error_code FROM applications WHERE job_id='j1'").fetchone()
    assert row["submitted_at"] is None and row["error_code"] is None
    assert repo.conn.execute("SELECT COUNT(*) FROM events WHERE stage='record' AND outcome='NOT_SUBMITTED'"
                             ).fetchone()[0] == 1
    repo2 = _repo_with(tmp_path / "b", "FORM_READY")
    record_manual(repo2, "j1", "SUBMISSION_UNKNOWN")                    # the user was unsure at first ...
    with pytest.raises(TransitionError):                                 # no accidental flip of their own word
        record_manual(repo2, "j1", "NOT_SUBMITTED")
    assert record_manual(repo2, "j1", "NOT_SUBMITTED", overrides_own_unknown=True) == "RESUME_READY"
    repo3 = _repo_with(tmp_path / "c", "FORM_READY")
    Tracker(repo3).move("j1", "SUBMITTED")
    record_manual(repo3, "j1", "CONFIRMED", ref="email-1")
    with pytest.raises(TransitionError):                                 # a confirmed submission never flips
        record_manual(repo3, "j1", "NOT_SUBMITTED")


# ------------------------------------------------------------------ state: counted exactly once
def _repo_with(tmp_path, status: str) -> Repo:
    repo = Repo(tmp_path / "jobs.sqlite3")
    repo.conn.execute("INSERT INTO jobs (id, source, source_id, employer, employer_norm, title, title_norm, country, "
                      "location, location_norm, jd_text, jd_hash, status, first_seen_at) VALUES "
                      "('j1','s','1','E','e','T','t','US','L','l','jd','h','REVIEW','2026-12-08T00:00:00Z')")
    t = Tracker(repo)
    assert t.select("j1", "2026-12-08", "US", "P2")
    for st in {"RESUME_READY": ["RESUME_READY"], "FORM_READY": ["RESUME_READY", "FORM_READY"]}[status]:
        t.move("j1", st)
    return repo


def test_rerun_after_a_blocked_prefill_can_record_the_confirmation(tmp_path):
    from job_agent.package import record_prefill
    repo = _repo_with(tmp_path, "FORM_READY")
    assert record_prefill(repo, "j1", "BLOCKED", ["CAPTCHA: a challenge is visible"]) == "BLOCKED"
    assert record_prefill(repo, "j1", "NEEDS_HUMAN", ["NEEDS_ANSWER: Why us?"]) == "RESUME_READY"
    assert record_assist(repo, "j1", "CONFIRMED", "Thanks for applying", "https://x") == "CONFIRMED"
    assert repo.conn.execute("SELECT COUNT(*) FROM applications WHERE job_id='j1'").fetchone()[0] == 1


def test_submit_before_approval_is_recorded_once_and_never_reselected(tmp_path):
    repo = _repo_with(tmp_path, "FORM_READY")
    assert record_assist(repo, "j1", "CONFIRMED", "Thank you for applying", "https://x") == "CONFIRMED"
    assert Tracker(repo).select("j1", "2026-12-09", "US", "P2") is False        # one application per job, ever
    n = repo.conn.execute("SELECT COUNT(*) FROM applications WHERE job_id='j1' AND status='CONFIRMED'").fetchone()[0]
    assert n == 1


def test_interrupted_review_window_is_recovered_as_unknown(tmp_path):
    repo = _repo_with(tmp_path, "FORM_READY")
    pk = tmp_path / "packages" / "j1"
    pk.mkdir(parents=True)
    att = pk / "assist_attempt.json"
    att.write_text("{}", encoding="utf-8")
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).timestamp()
    import os
    os.utime(att, (old, old))
    recover(repo, tmp_path / "jobs.sqlite3", tmp_path / "backups", "2026-12-08", do_backup=False,
            packages_root=tmp_path / "packages")
    assert Tracker(repo).status("j1") == "SUBMISSION_UNKNOWN"                   # slot reserved, never retried


def test_fill_open_types_approved_answers_into_open_window_only_into_empty_fields(server, session, pdf, tmp_path):  # noqa: F811
    import json as _json
    from job_agent.answers import Answers
    from job_agent.ats.engine import ApplicationEngine, FILL_FILE, FILL_RESULT
    from test_phase3_ats import ANS
    ov = {"Why do you want to join Example Robotics?": "Approved synthetic essay.",
          "What is your earliest start date?": "should not overwrite"}
    eng = ApplicationEngine(session, Answers(ANS), tmp_path / "pkg", answers_loader=lambda: Answers(ANS, ov))
    job = _job(server, "ashby/example/uuid", pdf, "AI Application Engineer (New Grad)", "JP", adapter="ashby")

    def human(page):
        page.locator("#q1").fill("typed by the human")

    def request():
        (eng.out_dir / FILL_FILE).write_text(_json.dumps({"labels": list(ov) + ["No such question"]}),
                                             encoding="utf-8")
    threading.Timer(1.0, request).start()

    def stop_after_result():
        for _ in range(100):
            if (eng.out_dir / FILL_RESULT).is_file():
                break
            time.sleep(0.1)
        (eng.out_dir / CANCEL_FILE).write_text("x", encoding="utf-8")
    before = len(server.posts)
    t = threading.Thread(target=stop_after_result)
    t.start()
    res = eng.prefill(job, hold=True, hold_timeout_s=30, poll_s=0.2, human=human)
    t.join()
    out = {r["label"]: r for r in _json.loads((eng.out_dir / FILL_RESULT).read_text(encoding="utf-8"))["results"]}
    essay = next(v for k, v in out.items() if k.startswith("Why do you want"))
    assert essay["filled"] and essay["verified"]
    start = next(v for k, v in out.items() if k.startswith("What is your earliest"))
    assert not start["filled"] and "already has text" in start["reason"]
    assert out["No such question"]["reason"] == "question not found on the page"
    assert res.hold.outcome == "NOT_SUBMITTED"
    assert not any("submit" in p for p in server.posts[before:])          # this window never submitted

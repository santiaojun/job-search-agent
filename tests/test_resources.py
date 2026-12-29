"""Memory-constrained, sequential execution and interrupted review windows (user request 2026-12-14).
Synthetic only: fake memory probes, fake process lists, temporary lock files; nothing is terminated."""
from __future__ import annotations

import json
import os

import pytest

from job_agent import resources
from job_agent.package import attempt_state, begin_assist, package_dir, record_manual, update_assist
from job_agent.recovery import recover
from job_agent.tracker import Tracker, TransitionError

JID = "aaaaaaaaaaaaaaaa"


def _repo_with(tmp_path, status):
    from job_agent.db import Repo
    repo = Repo(tmp_path / "jobs.sqlite3")
    repo.conn.execute("INSERT INTO jobs (id, source, source_id, employer, employer_norm, title, title_norm, country, "
                      "location, location_norm, jd_text, jd_hash, status, first_seen_at) VALUES "
                      f"('{JID}','s','1','E','e','T','t','US','L','l','jd','h','REVIEW','2026-12-08T00:00:00Z')")
    t = Tracker(repo)
    assert t.select(JID, "2026-12-08", "US", "P2")
    for st in {"RESUME_READY": ["RESUME_READY"], "FORM_READY": ["RESUME_READY", "FORM_READY"]}[status]:
        t.move(JID, st)
    return repo


# ------------------------------------------------------------------ memory checks
def test_memory_ok_low_then_recovers_and_pause():
    assert resources.wait_for_memory(1000, "x", probe=lambda: 4000, sleep=lambda s: None) == 4000
    seq = iter([500, 600, 2000])
    slept = []
    assert resources.wait_for_memory(1000, "x", max_wait_s=100, poll_s=10, probe=lambda: next(seq),
                                     sleep=slept.append) == 2000
    assert slept == [10, 10]                                       # waited, then resumed
    with pytest.raises(resources.ResourcePaused) as e:
        resources.wait_for_memory(1000, "Codex call", max_wait_s=20, poll_s=10, probe=lambda: 300,
                                  sleep=lambda s: None)
    assert "Nothing was started" in str(e.value) and "re-run" in str(e.value)
    assert resources.wait_for_memory(1000, "x", probe=lambda: None, sleep=lambda s: None) != 0   # unreadable


def test_codex_call_pauses_before_running_when_memory_is_low(tmp_path, monkeypatch):
    resources.SETTINGS.lock_dir, resources.SETTINGS.wait_max_s, resources.SETTINGS.poll_s = tmp_path, 0, 1
    monkeypatch.setattr(resources, "_PROBE", lambda: 200)
    ran = []
    with pytest.raises(resources.ResourcePaused):
        with resources.codex_slot():
            ran.append(1)
    assert ran == [] and not (tmp_path / "codex.lock").exists()


# ------------------------------------------------------------------ one at a time
def test_process_lock_live_owner_blocks_stale_owner_is_taken_over(tmp_path):
    p = tmp_path / "browser.lock"
    p.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
    with pytest.raises(resources.LockBusy):
        resources.ProcessLock(p, alive=lambda pid: True).acquire("the application browser")
    lk = resources.ProcessLock(p, alive=lambda pid: pid == os.getpid())     # 999999 is dead: stale
    lk.acquire()
    assert json.loads(p.read_text())["pid"] == os.getpid()
    lk.release()
    assert not p.exists()


def test_codex_calls_never_overlap(tmp_path):
    resources.SETTINGS.lock_dir = tmp_path
    (tmp_path / "codex.lock").write_text(json.dumps({"pid": 4242}), encoding="utf-8")
    orig = resources.pid_alive
    resources.pid_alive = lambda pid: True                       # another process is mid-call
    try:
        with pytest.raises(resources.LockBusy):
            with resources.codex_slot():
                pass
    finally:
        resources.pid_alive = orig


# ------------------------------------------------------------------ orphan cleanup: project browsers only
def _procs(profiles):
    p = str(profiles).replace("/", "\\")
    return [
        {"pid": 10, "ppid": 1, "name": "chrome.exe", "cmd": '"C:\\Chrome\\chrome.exe" --user-data-dir="C:\\Users\\me\\AppData\\Local\\Google\\Chrome\\User Data"'},
        {"pid": 20, "ppid": 1, "name": "chrome.exe", "cmd": f'"C:\\Chrome\\chrome.exe" --user-data-dir="{p}\\jobs.ashbyhq.com" --remote-debugging-pipe'},
        {"pid": 21, "ppid": 20, "name": "chrome.exe", "cmd": f'"C:\\Chrome\\chrome.exe" --type=renderer --user-data-dir="{p}\\jobs.ashbyhq.com"'},
        {"pid": 30, "ppid": 1, "name": "chrome.exe", "cmd": '"C:\\Chrome\\chrome.exe" --user-data-dir="D:\\other\\browser_profiles_backup"'},
    ]


def test_only_orphaned_project_browsers_are_stopped(tmp_path):
    profiles = tmp_path / "browser_profiles"
    profiles.mkdir()
    found = resources.project_browser_processes(profiles, lister=lambda: _procs(profiles))
    assert [p["pid"] for p in found] == [20]                     # never the user's Chrome or a child process
    killed = []
    lock = resources.ProcessLock(tmp_path / "browser.lock", alive=lambda pid: True)
    lock.path.write_text(json.dumps({"pid": 77}), encoding="utf-8")
    assert resources.cleanup_orphans(profiles, lock, lister=lambda: _procs(profiles),
                                     killer=lambda pid: killed.append(pid) or True) == []   # owner alive: keep
    lock.alive = lambda pid: False
    assert resources.cleanup_orphans(profiles, lock, lister=lambda: _procs(profiles),
                                     killer=lambda pid: killed.append(pid) or True) == [20]
    assert killed == [20]


def test_browser_session_holds_the_single_browser_lock(tmp_path):
    from job_agent.ats.engine import BrowserSession
    lock = resources.ProcessLock(tmp_path / "browser.lock")
    s = BrowserSession(tmp_path, "chrome", headless=True, lock=lock, launcher=lambda d: None)
    with s:
        assert lock.held and json.loads(lock.path.read_text())["pid"] == os.getpid()
        assert resources.ProcessLock(tmp_path / "browser.lock").holder() == os.getpid()
    assert not lock.path.exists()                                 # released when the browser closes                                 # released when the browser closes


# ------------------------------------------------------------------ interrupted review windows
def _pkg_repo(tmp_path, synthetic_cfg, status="FORM_READY"):
    repo = _repo_with(tmp_path, status)
    package_dir(synthetic_cfg, JID).mkdir(parents=True, exist_ok=True)
    return repo


def _recover(repo, synthetic_cfg, tmp_path, alive):
    return recover(repo, tmp_path / "jobs.sqlite3", tmp_path / "b", "2026-12-08", do_backup=False,
                   packages_root=synthetic_cfg.path(synthetic_cfg.paths.runs) / "packages", alive=alive)


def test_killed_watcher_with_no_submit_seen_is_not_a_submission(tmp_path, synthetic_cfg):
    repo = _pkg_repo(tmp_path, synthetic_cfg)
    begin_assist(synthetic_cfg, JID)
    update_assist(synthetic_cfg, JID, 0)                         # autosave POSTs are not counted
    assert attempt_state(synthetic_cfg, JID) == "live"
    rep = _recover(repo, synthetic_cfg, tmp_path, alive=lambda pid: True)      # watcher still running
    assert rep.interrupted_unverified == [] and rep.stale_submitted == []
    rep = _recover(repo, synthetic_cfg, tmp_path, alive=lambda pid: False)     # killed (low memory)
    assert rep.interrupted_unverified == [JID] and rep.stale_submitted == []
    assert Tracker(repo).status(JID) in ("FORM_READY", "RESUME_READY")       # not submitted, not counted
    from job_agent.package import unacknowledged_interruptions, acknowledge_interruptions
    assert len(unacknowledged_interruptions(synthetic_cfg, JID)) == 1       # blocks reopening until answered
    n = repo.conn.execute("SELECT COUNT(*) FROM applications WHERE status IN ('SUBMITTED','CONFIRMED',"
                          "'SUBMISSION_UNKNOWN')").fetchone()[0]
    assert n == 0
    assert record_manual(repo, JID, "NOT_SUBMITTED", "user statement", interrupted=True) in ("FORM_READY",
                                                                                            "RESUME_READY")
    acknowledge_interruptions(synthetic_cfg, JID)
    assert unacknowledged_interruptions(synthetic_cfg, JID) == []
    assert repo.conn.execute("SELECT error_code FROM applications WHERE job_id=?", (JID,)).fetchone()[0] is None


def test_killed_watcher_after_a_submit_request_stays_unknown(tmp_path, synthetic_cfg):
    repo = _pkg_repo(tmp_path, synthetic_cfg)
    begin_assist(synthetic_cfg, JID)
    update_assist(synthetic_cfg, JID, 1)
    rep = _recover(repo, synthetic_cfg, tmp_path, alive=lambda pid: False)
    assert rep.stale_submitted == [JID] and Tracker(repo).status(JID) == "SUBMISSION_UNKNOWN"
    assert Tracker(repo).select(JID, "2026-12-09", "US", "P2") is False      # never retried automatically


def test_interrupted_submit_assist_is_always_unknown(tmp_path, synthetic_cfg):
    repo = _pkg_repo(tmp_path, synthetic_cfg)
    begin_assist(synthetic_cfg, JID, phase="submit")
    rep = _recover(repo, synthetic_cfg, tmp_path, alive=lambda pid: False)
    assert rep.stale_submitted == [JID]


def test_old_marker_on_blocked_job_without_a_browser_owner(tmp_path, synthetic_cfg):
    from job_agent.package import record_prefill
    repo = _pkg_repo(tmp_path, synthetic_cfg)
    record_prefill(repo, JID, "BLOCKED", ["CAPTCHA: false positive"])
    (package_dir(synthetic_cfg, JID) / "assist_attempt.json").write_text(
        json.dumps({"job_id": JID, "started_at": "2026-12-08T00:00:00Z"}), encoding="utf-8")   # no pid, no count
    rep = _recover(repo, synthetic_cfg, tmp_path, alive=lambda pid: False)
    assert rep.stale_submitted == [JID] and Tracker(repo).status(JID) == "SUBMISSION_UNKNOWN"
    assert record_manual(repo, JID, "NOT_SUBMITTED", "user statement") == "RESUME_READY"


def test_user_reported_unknown_cannot_be_cleared_as_interrupted(tmp_path, synthetic_cfg):
    repo = _pkg_repo(tmp_path, synthetic_cfg)
    record_manual(repo, JID, "SUBMISSION_UNKNOWN")
    with pytest.raises(TransitionError):
        record_manual(repo, JID, "NOT_SUBMITTED")


def test_killed_profile_is_marked_clean_only_when_unused(tmp_path):
    import json as _json
    from job_agent import resources
    prof = tmp_path / "browser_profiles" / "ashby__jobs.example"
    (prof / "Default").mkdir(parents=True)
    prefs = prof / "Default" / "Preferences"
    prefs.write_text(_json.dumps({"profile": {"exit_type": "Crashed", "name": "x"}, "other": 1}), encoding="utf-8")
    in_use = [{"pid": 7, "ppid": 1, "name": "chrome.exe",
               "cmd": f'chrome.exe --user-data-dir="{prof}" --remote-debugging-pipe'}]
    assert resources.mark_profile_clean(prof, lister=lambda: in_use) is False      # never while Chrome uses it
    assert _json.loads(prefs.read_text(encoding="utf-8"))["profile"]["exit_type"] == "Crashed"
    assert resources.mark_profile_clean(prof, lister=lambda: []) is True
    data = _json.loads(prefs.read_text(encoding="utf-8"))
    assert data["profile"]["exit_type"] == "Normal" and data["profile"]["exited_cleanly"] is True
    assert data["other"] == 1 and data["profile"]["name"] == "x"                  # nothing else changed
    assert resources.mark_profile_clean(prof, lister=lambda: []) is False         # already clean
    assert resources.mark_profile_clean(tmp_path / "missing", lister=lambda: []) is False

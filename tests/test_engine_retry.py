"""Engine failures (model unavailable, CLI error, timeout) keep the job in the queue for a later retry instead of
blocking it; content/validation failures still block. `retry-blocked` re-queues only engine-blocked jobs."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from job_agent.db import Repo
from job_agent.orchestrate import MAX_ENGINE_ATTEMPTS, DailyOrchestrator, DayRun, engine_failure
from job_agent.pipeline import process_batch
from job_agent.tracker import Tracker
from p2util import DAY, NOW, make_job

MODEL_GONE = "ENGINE_FAILED: codex exit 1: ERROR: The 'x' model is not supported when using Codex with a ChatGPT account."


@pytest.fixture
def repo(synthetic_cfg):
    return Repo(synthetic_cfg.path(synthetic_cfg.paths.db))


class FakePipe:
    def __init__(self, results):
        self.results, self.calls = list(results), []

    def run(self, job, job_id):
        self.calls.append(job_id)
        return self.results.pop(0)


def _selected(synthetic_cfg, repo, n):
    process_batch([make_job(i) for i in range(1, n + 1)], synthetic_cfg, repo, None, NOW)
    ids = [r[0] for r in repo.conn.execute("SELECT id FROM jobs ORDER BY id")]
    for j in ids:
        Tracker(repo).select(j, DAY, "US", "P0")
    return ids


def _orch(cfg, repo, pipe):
    o = DailyOrchestrator(cfg, repo, None, [], None, pipe, None)
    o._reuse = lambda jid: None                       # no library resume: the engine is needed
    return o


def test_engine_failure_keeps_job_selected_and_stops_engine_calls(synthetic_cfg, repo):
    a, b = _selected(synthetic_cfg, repo, 2)
    pipe = FakePipe([SimpleNamespace(status="FAILED", reasons=[MODEL_GONE])])
    o, run = _orch(synthetic_cfg, repo, pipe), DayRun(day=DAY)
    assert o._prepare_one(a, run) == "engine"
    assert o._prepare_one(b, run) == "skip"            # no second call once the engine is known to be down
    assert pipe.calls == [a] and run.engine_down and run.engine_retry == [a]
    row = repo.conn.execute("SELECT status, error_code FROM applications WHERE job_id=?", (a,)).fetchone()
    assert (row["status"], row["error_code"]) == ("SELECTED", "ENGINE_RETRY:1")
    assert repo.conn.execute("SELECT status FROM applications WHERE job_id=?", (b,)).fetchone()[0] == "SELECTED"


def test_repeated_engine_failures_eventually_free_the_slot(synthetic_cfg, repo):
    (a,) = _selected(synthetic_cfg, repo, 1)
    for n in range(1, MAX_ENGINE_ATTEMPTS + 1):
        pipe = FakePipe([SimpleNamespace(status="FAILED", reasons=[MODEL_GONE])])
        step = _orch(synthetic_cfg, repo, pipe)._prepare_one(a, DayRun(day=DAY))
        assert step == ("freed" if n == MAX_ENGINE_ATTEMPTS else "engine")
    row = repo.conn.execute("SELECT status, error_code FROM applications WHERE job_id=?", (a,)).fetchone()
    assert (row["status"], row["error_code"]) == ("BLOCKED", "ENGINE_FAILED_REPEATEDLY")


def test_content_failures_still_block(synthetic_cfg, repo):
    (a,) = _selected(synthetic_cfg, repo, 1)
    pipe = FakePipe([SimpleNamespace(status="FAILED", reasons=["UNSUPPORTED_CLAIM: bullet cites no fact"])])
    assert _orch(synthetic_cfg, repo, pipe)._prepare_one(a, DayRun(day=DAY)) == "freed"
    assert repo.conn.execute("SELECT status FROM applications WHERE job_id=?", (a,)).fetchone()[0] == "BLOCKED"
    assert engine_failure(["ENGINE_TIMEOUT: codex exceeded 600s"]) and not engine_failure(["SCHEMA_MISMATCH: x"])


def test_engine_blocked_jobs_lists_only_engine_failures(synthetic_cfg, repo):
    from job_agent.cli_day import engine_blocked_jobs
    a, b = _selected(synthetic_cfg, repo, 2)
    t = Tracker(repo)
    t.move(a, "BLOCKED", error_code="RESUME_BLOCKED")
    t.move(b, "BLOCKED", error_code="RESUME_BLOCKED")
    repo.event("resume", "BLOCKED", job_id=a, message=MODEL_GONE)
    repo.event("resume", "BLOCKED", job_id=b, message="UNSUPPORTED_CLAIM: bullet cites no fact")
    assert engine_blocked_jobs(repo) == [a]

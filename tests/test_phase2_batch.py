"""Phase 2 task 7: sequential batch review. One job (one browser) at a time, the user reviews and submits each,
the batch stops at once on an uncertain outcome and never retries anything."""
from __future__ import annotations

import json
from types import SimpleNamespace

import typer
from typer.testing import CliRunner

import job_agent.cli  # noqa: F401  (registers the CLI modules in import order)
import job_agent.cli_apply as ca
from job_agent.cli import app


class _Repo:
    def __init__(self, statuses):
        self.statuses = statuses
        self.conn = self

    def execute(self, sql, args):
        st = self.statuses.get(args[0])
        return SimpleNamespace(fetchone=lambda: {"status": st} if st else None)


def _setup(monkeypatch, tmp_path, outcomes: dict, statuses: dict):
    calls, open_now = [], []

    def review_one(cfg, repo, jid, *a, **k):
        assert not open_now, "a second window was opened while one was still open"
        open_now.append(jid)
        calls.append(jid)
        try:
            o = outcomes[jid]
            if isinstance(o, int):
                raise typer.Exit(o)
            statuses[jid] = {"CONFIRMED": "CONFIRMED", "SUBMISSION_UNKNOWN": "SUBMISSION_UNKNOWN"}.get(o,
                                                                                                    "FORM_READY")
            return SimpleNamespace(status="FORM_READY", hold=SimpleNamespace(outcome=o))
        finally:
            open_now.pop()
    monkeypatch.setattr(ca, "_review_one", review_one)
    monkeypatch.setattr(ca, "_cfg", lambda c: SimpleNamespace(path=lambda rel: tmp_path / rel,
                                                              paths=SimpleNamespace(db="db")))
    monkeypatch.setattr(ca, "Repo", lambda p: _Repo(statuses))
    monkeypatch.setattr(ca, "_batch_verifier", lambda cfg, repo: (lambda row: "OPEN"))
    return calls


def _run(*args):
    r = CliRunner().invoke(app, ["review-batch", "--no-pause", *args])
    body = r.output[r.output.index("{"):]
    return r, json.loads(body)


def test_three_jobs_are_reviewed_one_after_another(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, {"a": "CONFIRMED", "b": "NOT_SUBMITTED", "c": "CONFIRMED"}, {})
    r, out = _run("--job-id", "a", "--job-id", "b", "--job-id", "c")
    assert r.exit_code == 0 and calls == ["a", "b", "c"]
    assert [x["outcome"] for x in out["reviewed"]] == ["CONFIRMED", "NOT_SUBMITTED", "CONFIRMED"]


def test_uncertain_outcome_stops_the_batch_and_nothing_is_retried(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, {"a": "SUBMISSION_UNKNOWN", "b": "CONFIRMED", "c": "CONFIRMED"}, {})
    r, out = _run("--job-id", "a", "--job-id", "b", "--job-id", "c")
    assert r.exit_code == 2 and calls == ["a"]                          # b and c never opened, a never retried
    assert out["not_opened"] == ["b", "c"] and "uncertain" in out["stopped"]


def test_guarded_job_is_skipped_and_a_resource_pause_stops(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, {"a": 1, "b": 3, "c": "CONFIRMED"}, {})
    r, out = _run("--job-id", "a", "--job-id", "b", "--job-id", "c")
    assert calls == ["a", "b"] and r.exit_code == 2
    assert out["reviewed"][0]["outcome"] == "SKIPPED (guard)" and out["reviewed"][1]["outcome"] == "PAUSED"


def test_duplicate_ids_open_once(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, {"a": "CONFIRMED"}, {})
    r, _ = _run("--job-id", "a", "--job-id", "a")
    assert calls == ["a"]


def test_pilot_candidates_file_is_used_in_order(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, {"x": "CONFIRMED", "y": "CONFIRMED"}, {})
    d = tmp_path / "reports" / "2026-12-14"
    d.mkdir(parents=True)
    (d / "pilot_candidates.json").write_text(json.dumps({"jobs": [{"job_id": "x"}, {"job_id": "y"}, {"job_id": "z"}]}),
                                        encoding="utf-8")
    r, _ = _run("--from-shortlist", "2")
    assert r.exit_code == 0 and calls == ["x", "y"]


def test_guard_on_an_uncertain_job_stops_the_batch(monkeypatch, tmp_path):     # R3-11
    calls = _setup(monkeypatch, tmp_path, {"a": 1, "b": "CONFIRMED"}, {"a": "SUBMISSION_UNKNOWN"})
    r, out = _run("--job-id", "a", "--job-id", "b")
    assert calls == ["a"] and r.exit_code == 2 and "uncertain" in out["stopped"]


def test_unprepared_job_is_a_guard_skip_not_a_crash(tmp_path, monkeypatch):    # R3-10
    from job_agent.package import PackageError
    monkeypatch.setattr(ca, "_interruption_guard", lambda *a: None)

    def missing(cfg, j):
        raise PackageError(f"{j}: no package")
    monkeypatch.setattr(ca, "load_manifest", missing)
    import pytest
    with pytest.raises(typer.Exit) as e:
        ca._review_one(None, None, "j1", None, None, [], True, 0, False)
    assert e.value.exit_code == 1


def test_each_posting_is_verified_before_its_window_and_closed_ones_are_skipped(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, {"a": "CONFIRMED", "b": "CONFIRMED", "c": "CONFIRMED"},
                   {"a": "FORM_READY", "b": "FORM_READY", "c": "FORM_READY"})
    states = iter(["OPEN", "CLOSED", "UNVERIFIED"])
    monkeypatch.setattr(ca, "_batch_verifier", lambda cfg, repo: (lambda row: next(states)))
    r, out = _run("--job-id", "a", "--job-id", "b", "--job-id", "c")
    assert r.exit_code == 0 and calls == ["a", "c"]                     # closed b never opened
    assert out["reviewed"][1] == {"job_id": "b", "outcome": "SKIPPED (closed)"}
    assert "skipped b" in r.output and "could not be verified" in r.output

"""review-tabs: several review tabs in one browser, isolated per job, memory-aware, stop on uncertainty."""
from types import SimpleNamespace as NS

import job_agent.cli  # noqa: F401
from job_agent.cli_tabs import Tab, run_groups, tab_budget


def test_tab_budget_falls_back_5_3_1_by_free_memory():
    assert tab_budget(5, 8000, 1500, 400) == 5
    assert tab_budget(5, 1500 + 4 * 400, 1500, 400) == 5
    assert tab_budget(5, 1500 + 3 * 400, 1500, 400) == 3
    assert tab_budget(5, 1600, 1500, 400) == 1
    assert tab_budget(5, 200, 1500, 400) == 1
    assert tab_budget(3, 99999, 1500, 400) == 3            # never above what was asked
    assert tab_budget(5, None, 1500, 400) == 5              # unreadable memory never blocks


class FakeWatch:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)

    def step(self):
        o = self.outcomes.pop(0) if self.outcomes else None
        return NS(outcome=o, evidence="e") if o else None


def make(script):
    """script: job -> list of step results (None = still open)."""
    opened, finished, closed = [], [], []

    def open_tab(jid):
        if script[jid] == "skip":
            return "posting closed"
        opened.append(jid)
        return Tab(jid, {"employer": jid}, NS(), NS(), NS(hold=None), FakeWatch(script[jid]), f"o-{jid}")

    def finish(t):
        t.recorded = True
        finished.append((t.job_id, t.outcome.outcome))

    def close(t):
        closed.append((t.job_id, len(finished)))
    return opened, finished, closed, open_tab, finish, close


def test_groups_refill_only_after_every_tab_is_resolved_and_one_tab_never_closes_others():
    script = {f"j{i}": [None] * i + ["NOT_SUBMITTED"] for i in range(1, 8)}
    opened, finished, closed, open_tab, finish, close = make(script)
    budgets = iter([5, 3])
    out = run_groups(list(script), open_tab, finish, lambda: next(budgets), lambda a: None, close, lambda s: None)
    assert opened[:5] == ["j1", "j2", "j3", "j4", "j5"]
    # no tab of group 1 is closed before all five are resolved
    assert all(n >= 5 for jid, n in closed[:5])
    assert [j for j, _ in closed[:5]] == ["j1", "j2", "j3", "j4", "j5"]
    assert len(out["reviewed"]) == 7 and not out["stopped"]


def test_each_outcome_belongs_to_its_own_job():
    script = {"a": [None, "CONFIRMED"], "b": ["NOT_SUBMITTED"], "c": [None, None, "CONFIRMED"]}
    opened, finished, closed, open_tab, finish, close = make(script)
    run_groups(list(script), open_tab, finish, lambda: 5, lambda a: None, close, lambda s: None)
    assert dict(finished) == {"a": "CONFIRMED", "b": "NOT_SUBMITTED", "c": "CONFIRMED"}
    assert len(finished) == 3                                # recorded exactly once each


def test_uncertain_outcome_stops_refill_but_open_tabs_are_still_watched():
    script = {"a": ["SUBMISSION_UNKNOWN"], "b": [None, None, "CONFIRMED"], "c": ["NOT_SUBMITTED"]}
    opened, finished, closed, open_tab, finish, close = make(script)
    out = run_groups(list(script), open_tab, finish, lambda: 2, lambda a: None, close, lambda s: None)
    assert opened == ["a", "b"] and out["not_opened"] == ["c"]
    assert ("b", "CONFIRMED") in finished                   # never abandoned
    assert out["stopped"].startswith("a")


def test_duplicates_and_skips_are_never_opened():
    script = {"a": ["NOT_SUBMITTED"], "x": "skip"}
    opened, finished, closed, open_tab, finish, close = make(script)
    out = run_groups(["a", "a", "x"], open_tab, finish, lambda: 5, lambda a: None, close, lambda s: None)
    assert opened == ["a"] and out["skipped"] == [{"job_id": "x", "reason": "posting closed"}]


def test_tab_closed_during_prefill_is_recorded_immediately():
    opened, finished, closed, open_tab, finish, close = make({})

    def open_tab2(jid):
        return Tab(jid, {}, NS(), NS(), NS(hold=NS(outcome="NOT_SUBMITTED", evidence="closed")), None, "o")
    run_groups(["a"], open_tab2, finish, lambda: 5, lambda a: None, close, lambda s: None)
    assert finished == [("a", "NOT_SUBMITTED")]


def test_tab_isolation_each_engine_has_its_own_package_folder(tmp_path):
    from job_agent.ats.engine import ApplicationEngine
    pages = []
    e1 = ApplicationEngine(NS(), NS(data={}), tmp_path / "j1", 0, False, page_factory=lambda: pages.append(1))
    e2 = ApplicationEngine(NS(), NS(data={}), tmp_path / "j2", 0, False, page_factory=lambda: pages.append(2))
    assert e1.out_dir != e2.out_dir
    (tmp_path / "j1").mkdir()
    (tmp_path / "j1" / "review.cancel").write_text("")
    assert e1._cancel_requested() and not e2._cancel_requested()   # a cancel for one tab never ends another


def test_resume_identity_reads_validation_and_detects_a_changed_file(tmp_path):
    import json
    from job_agent.ats.engine import JobContext, resume_identity
    from job_agent.util import sha256_file
    d = tmp_path / "jobs" / "x" / "v2"
    d.mkdir(parents=True)
    pdf = d / "resume.pdf"
    pdf.write_bytes(b"%PDF-1 a")
    (d / "pdf_validation.json").write_text(json.dumps({"ok": True, "issues": []}))
    job = JobContext(job_id="x", url="https://x", employer="Acme", title="SWE", country="US", allowed_hosts=[],
                     resume_pdf=pdf, resume_sha256=sha256_file(pdf))
    ident = resume_identity(job)
    assert ident["version"] == "v2" and ident["status"] == "PDF_VALIDATED" and ident["disk_matches_package"]
    pdf.write_bytes(b"%PDF-1 b")
    assert not resume_identity(job)["disk_matches_package"]

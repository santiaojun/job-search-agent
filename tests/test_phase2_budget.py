"""Phase 2 task 5: the approved daily Codex budget (45 calls, cache hits free) comes from the gitignored local
config, is a ceiling for command-line flags, and survives restarts (calls are counted from the database)."""
from __future__ import annotations

import shutil
from pathlib import Path

import yaml

from job_agent.config import ExecutionCfg, load_config
from job_agent.db import Repo

ROOT = Path(__file__).resolve().parents[1]


def _tree(tmp_path: Path, local: dict | None) -> Path:
    (tmp_path / "config").mkdir()
    shutil.copy(ROOT / "config" / "preferences.yaml", tmp_path / "config" / "preferences.yaml")
    if local is not None:
        (tmp_path / "profile").mkdir()
        (tmp_path / "profile" / "preferences.local.yaml").write_text(yaml.safe_dump(local), encoding="utf-8")
    return tmp_path


def test_local_budget_is_loaded_from_the_gitignored_file(tmp_path):
    root = _tree(tmp_path, {"execution": {"max_daily_engine_calls": 45}})
    cfg = load_config(root / "config" / "preferences.yaml", root=root)
    assert cfg.execution.engine_budget() == 45
    assert load_config(root / "config" / "preferences.yaml", root=root).execution.engine_budget() == 45  # "restart"


def test_checked_in_config_alone_allows_no_calls(tmp_path):
    root = _tree(tmp_path, None)
    assert load_config(root / "config" / "preferences.yaml", root=root).execution.engine_budget() == 0


def test_flag_can_lower_but_never_raise_the_approved_budget():
    ex = ExecutionCfg(max_daily_engine_calls=45)
    assert ex.engine_budget(0) == 45 and ex.engine_budget(10) == 10 and ex.engine_budget(500) == 45
    assert ExecutionCfg().engine_budget(3) == 3 and ExecutionCfg().engine_budget(0) == 0


def test_calls_are_counted_across_restarts_and_cache_hits_are_free(tmp_path):
    db = tmp_path / "jobs.sqlite3"
    r = Repo(db)
    for _ in range(3):
        r.event("engine_call", "codex:ok", job_id="j1")
    r.event("engine_call", "codex:TIMEOUT", job_id="j1")      # a failed call still used quota
    r.event("resume", "CACHE_HIT", job_id="j1")               # never counted
    r.conn.commit()
    r.conn.close()
    assert Repo(db).engine_calls_today("codex") == 4          # a new process sees the same count


def test_this_installation_has_the_approved_budget():
    """The real local config (if present on this machine) holds the user's approved 45 calls per day."""
    if not (ROOT / "profile" / "preferences.local.yaml").is_file():
        import pytest
        pytest.skip("no local config on this machine")
    assert load_config(root=ROOT).execution.engine_budget() == 45

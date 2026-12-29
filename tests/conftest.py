from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from job_agent.config import load_config
from job_agent.util import PROJECT_ROOT

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def synthetic_root(tmp_path: Path) -> Path:
    """A throwaway project root containing only synthetic data."""
    (tmp_path / "config").mkdir()
    (tmp_path / "templates").mkdir()
    (tmp_path / "skills" / "resume-tailoring").mkdir(parents=True)
    # the committed default leaves expected_graduation null; the synthetic candidate graduates in June 2027
    prefs = (PROJECT_ROOT / "config" / "preferences.yaml").read_text(encoding="utf-8")
    prefs, n = re.subn(r"(?m)^(\s*expected_graduation:)\s*null\b", r"\1 '2027-06'", prefs)
    assert n == 1, "config/preferences.yaml: expected_graduation line not found"
    (tmp_path / "config" / "preferences.yaml").write_text(prefs, encoding="utf-8")
    shutil.copy(PROJECT_ROOT / "templates" / "synthetic_master.tex", tmp_path / "templates" / "master.tex")
    (tmp_path / "skills" / "resume-tailoring" / "SKILL.md").write_text(
        "# Synthetic skill\nNever invent facts. Keep one page.\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def synthetic_cfg(synthetic_root: Path):
    cfg = load_config(synthetic_root / "config" / "preferences.yaml", root=synthetic_root)
    cfg.pdf.backend = "manual"
    return cfg


@pytest.fixture
def jobs() -> list[dict]:
    return json.loads((FIXTURES / "jobs.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _fixed_tracker_clock(monkeypatch):
    """Tracker timestamps (confirmed_at, updated_at) follow the synthetic test day (p2util.NOW), so day
    accounting tests do not depend on the real wall clock crossing midnight in Los Angeles."""
    import job_agent.tracker as tracker
    monkeypatch.setattr(tracker, "utc_now", lambda: "2026-12-08T20:00:00Z")


@pytest.fixture(autouse=True)
def _resources_isolated(monkeypatch):
    """CLI tests configure the global resource settings for their synthetic root; reset them after each test and
    never let the real machine's free memory pause a test (low-memory behaviour is tested explicitly)."""
    import dataclasses
    from job_agent import resources
    saved = dataclasses.replace(resources.SETTINGS)
    monkeypatch.setattr(resources, "_PROBE", lambda: 1e9)
    monkeypatch.setattr(resources, "list_processes", lambda: [])
    monkeypatch.setattr(resources, "list_project_processes", lambda root=None: [])
    yield
    for f in dataclasses.fields(saved):
        setattr(resources.SETTINGS, f.name, getattr(saved, f.name))

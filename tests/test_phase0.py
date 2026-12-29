from __future__ import annotations

import json
import subprocess

import pytest
from typer.testing import CliRunner

from job_agent import doctor as doctor_mod
from job_agent.cli import app
from job_agent.config import AppConfig, load_config
from job_agent.redact import csv_safe, redact
from job_agent.util import PROJECT_ROOT, PathEscapeError, make_job_id, safe_join, validate_job_id


def test_config_example_validates(tmp_path):
    cfg = load_config(PROJECT_ROOT / "config" / "preferences.yaml", root=tmp_path)   # committed defaults only
    assert cfg.search.target_daily_applications == 30
    assert cfg.search.us_target_share == pytest.approx(0.60)
    assert cfg.execution.submit_mode == "human_only"
    # graduation and I-20 end are stored separately; neither implies work authorization
    assert cfg.candidate.expected_graduation is None          # personal value: set locally, never committed
    assert cfg.candidate.expected_graduation_confirmed is False
    assert cfg.candidate.i20_program_end_date is None
    assert cfg.candidate.work_authorization == "unconfirmed"


@pytest.mark.parametrize("v,ok", [(None, True), ("2030-06", True), ("2030-12", True), ("2030", False),
                                  ("2030-6", False), ("2030-13", False), ("06/2030", False), ("2030-06-15", False)])
def test_expected_graduation_format(v, ok):
    base = load_config().model_dump()
    base["candidate"]["expected_graduation"] = v
    if ok:
        assert AppConfig.model_validate(base).candidate.expected_graduation == v
    else:
        with pytest.raises(Exception, match="YYYY-MM"):
            AppConfig.model_validate(base)


def test_unset_budget_fails_closed(tmp_path):
    cfg = load_config(PROJECT_ROOT / "config" / "preferences.yaml", root=tmp_path)   # committed default
    assert cfg.execution.max_daily_engine_calls is None
    assert cfg.execution.engine_calls_allowed == 0


def test_config_rejects_unknown_keys_and_bad_shares():
    base = load_config().model_dump()
    bad = dict(base, surprise=True)
    with pytest.raises(Exception):
        AppConfig.model_validate(bad)
    base["search"]["us_target_share"] = 0.9
    with pytest.raises(Exception):
        AppConfig.model_validate(base)


def test_doctor_reports_missing_tool_without_crashing(monkeypatch, synthetic_cfg):
    real_which = doctor_mod.shutil.which
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda n: None if n == "codex" else real_which(n))
    rep = doctor_mod.run_doctor(synthetic_cfg)
    assert rep.get("codex").available is False
    assert rep.get("codex-login").available is False
    assert rep.get("python").available is True
    assert rep.get("manus").required_for == "none"


def test_doctor_never_echoes_tokens(monkeypatch, synthetic_cfg):
    fake = "gho_" + "A" * 36

    def fake_run(argv, timeout=30):
        return 0, f"Logged in  Token: {fake} user@example.com"

    monkeypatch.setattr(doctor_mod, "_run", fake_run)
    text = json.dumps(doctor_mod.run_doctor(synthetic_cfg).as_dict())
    assert fake not in text and "user@example.com" not in text


def test_doctor_cli_json(monkeypatch):
    res = CliRunner().invoke(app, ["doctor", "--json"])
    assert res.exit_code == 0, res.output
    names = {c["name"] for c in json.loads(res.output)["capabilities"]}
    assert {"python", "git", "codex", "pdflatex", "py:pypdf", "playwright-chromium", "baseline-pdf"} <= names


def test_redaction():
    s = "mail a.b@example.com call 202-555-0101 token=abc123 ghp_" + "x" * 30
    r = redact(s)
    assert "example.com" not in r and "555-0101" not in r and "abc123" not in r and "ghp_" not in r


@pytest.mark.parametrize("v", ["=HYPERLINK(1)", "+1", "-2", "@SUM(A1)", "\tx"])
def test_csv_formula_injection(v):
    assert csv_safe(v).startswith("'")


def test_safe_join_and_job_id(tmp_path):
    assert safe_join(tmp_path, "a", "b") == (tmp_path / "a" / "b").resolve()
    for bad in ["..", "../x", "a/b", "C:", ""]:
        with pytest.raises(PathEscapeError):
            safe_join(tmp_path, bad)
    jid = make_job_id("Synthcorp", "R-1", "https://x")
    assert validate_job_id(jid) == jid
    with pytest.raises(PathEscapeError):
        validate_job_id("../../etc")


@pytest.mark.parametrize("rel", ["PLAN.md", "resume.pdf", "jobhunters/jobtarget.txt", "templates/master.tex",
                                 "skills/resume-tailoring/SKILL.md", "baseline/overleaf_baseline.pdf",
                                 "profile/facts.yaml", "data/jobs.sqlite3", "runs/x/resume.tex", ".env",
                                 "APPLICATION_PROFILE.md", "USER_CONFIRMATION.md", "profile/answer_bank.pending.yaml"])
def test_personal_paths_are_gitignored(rel):
    cp = subprocess.run(["git", "check-ignore", "-q", rel], cwd=PROJECT_ROOT)
    assert cp.returncode == 0, f"{rel} is not ignored"


@pytest.mark.parametrize("rel", ["README.md", "templates/synthetic_master.tex", "src/job_agent/cli.py"])
def test_public_paths_not_ignored(rel):
    cp = subprocess.run(["git", "check-ignore", "-q", rel], cwd=PROJECT_ROOT)
    assert cp.returncode == 1

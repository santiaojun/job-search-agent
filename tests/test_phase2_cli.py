"""Phase 2: CLI smoke tests, daily report and CSV safety (synthetic root, no network, no submission)."""
from __future__ import annotations

import csv
import json

import pytest
from typer.testing import CliRunner

from job_agent.cli import app
from job_agent.db import Repo
from job_agent.replenish import ReplenishmentController, StaticSource
from job_agent.report import export_ranked_csv, render_markdown
from p2util import NOW, batch
from conftest import FIXTURES


def _cfgfile(root):
    return str(root / "config" / "preferences.yaml")


def test_cli_ingest_rank_plan(synthetic_root):
    r = CliRunner()
    res = r.invoke(app, ["ingest", "--file", str(FIXTURES / "jobs.json"), "--config", _cfgfile(synthetic_root)])
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["read"] == 10 and out["new"] == 9 and len(out["duplicates"]) == 1 and len(out["rejected"]) == 4  # syn-009 (5-8 y) rejected since 2026-12-26
    assert (synthetic_root / "data").is_dir()                    # wrote into the synthetic root only

    csv_path = synthetic_root / "reports" / "ranked.csv"
    res = r.invoke(app, ["rank", "--config", _cfgfile(synthetic_root), "--csv", str(csv_path)])
    assert res.exit_code == 0 and res.output.splitlines()[0].startswith("P0")
    assert len(list(csv.reader(csv_path.open(encoding="utf-8")))) == 1 + 5

    res = r.invoke(app, ["plan", "--config", _cfgfile(synthetic_root)])
    assert res.exit_code == 0, res.output
    assert "Daily report" in res.output and "gap:" in res.output and "never auto-retried" in res.output
    assert list((synthetic_root / "reports").glob("*.md"))


def test_cli_import_history(synthetic_root, tmp_path):
    h = tmp_path / "h.csv"
    h.write_text("employer,title,requisition_id,url,applied_on\nExample Co,Engineer,R1,,2026-11-01\n",
                 encoding="utf-8")
    res = CliRunner().invoke(app, ["import-history", "--file", str(h), "--config", _cfgfile(synthetic_root)])
    assert res.exit_code == 0 and "imported 1" in res.output


def test_cli_evidence_refresh_requires_facts(synthetic_root):
    res = CliRunner().invoke(app, ["evidence-refresh", "--config", _cfgfile(synthetic_root)])
    assert res.exit_code != 0


def test_report_contents(synthetic_cfg):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    plan = ReplenishmentController(synthetic_cfg, repo, None,
                                   [StaticSource("s", batch(5, "US") + batch(2, "DE"))]).run(NOW)
    md = render_markdown(plan, repo)
    for needle in ("**target**: 30", "**confirmed**: 0", "**remaining**: 30", "gap: {'US': 13, 'INTL': 10}",
                   "international distribution: {'DE': 2}", "Gap of 23"):
        assert needle in md, needle


def test_ranked_csv_neutralizes_formulas(tmp_path):
    p = tmp_path / "r.csv"
    export_ranked_csv([{"id": "1", "employer": "=HYPERLINK(\"http://x\")", "title": "@SUM(A1)", "tier": "P0"}], p)
    rows = list(csv.reader(p.open(encoding="utf-8")))
    assert rows[1][5].startswith("'=") and rows[1][6].startswith("'@")


@pytest.mark.parametrize("incremental", [0, 10])
def test_selection_waits_for_full_window_unless_buffer_reached(synthetic_cfg, incremental):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    synthetic_cfg.search.initial_candidate_batch = 40
    synthetic_cfg.discovery.incremental_batch = incremental
    src = StaticSource("big", batch(100, "US") + batch(100, "DE"), page_size=10)
    plan = ReplenishmentController(synthetic_cfg, repo, None, [src]).run(NOW)
    # US fills from the first 40-job buffer (4 pages); paging continues only until DE jobs appear (pages 11-12),
    # far short of the 20 pages a full window scan would take.
    # incremental mode reads a board completely at 24 h first (all 20 pages), then selects from what it has
    assert plan.gap == {} and src.calls == (12 if not incremental else 20)

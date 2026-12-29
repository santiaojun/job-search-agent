"""Command line interface. Default is dry-run; nothing here submits applications."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer

from job_agent.config import load_config
from job_agent.doctor import format_report, run_doctor

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Human-in-the-loop job application agent")


@app.callback()
def _root() -> None:
    """Human-in-the-loop job application agent (dry-run by default)."""
    try:                                   # temp files and caches of this process and its children stay on F:
        from job_agent.storage import apply_process_env
        apply_process_env(load_config(None))
    except Exception:                      # noqa: BLE001 - never blocks a command
        pass


@app.command()
def doctor(as_json: bool = typer.Option(False, "--json", help="machine-readable output"),
           config: Optional[Path] = typer.Option(None, help="path to preferences.yaml")) -> None:
    """Print the capability matrix (tools, versions, auth booleans; never tokens)."""
    cfg = load_config(config, root=config.resolve().parent.parent if config else None)
    rep = run_doctor(cfg)
    typer.echo(json.dumps(rep.as_dict(), indent=2) if as_json else format_report(rep))


import importlib.util as _ilu  # noqa: E402

if _ilu.find_spec("job_agent.cli_resume") is not None:
    from job_agent import cli_resume  # noqa: E402,F401  (registers Phase 1 commands on import)
if _ilu.find_spec("job_agent.cli_jobs") is not None:
    from job_agent import cli_jobs  # noqa: E402,F401  (registers Phase 2 commands on import)
if _ilu.find_spec("job_agent.cli_apply") is not None:
    from job_agent import cli_apply  # noqa: E402,F401  (registers Phase 3 commands on import)
if _ilu.find_spec("job_agent.cli_discover") is not None:
    from job_agent import cli_discover  # noqa: E402,F401  (registers Phase 4 commands on import)
if _ilu.find_spec("job_agent.cli_day") is not None:
    from job_agent import cli_day  # noqa: E402,F401  (registers Phase 5-6 commands on import)
if _ilu.find_spec("job_agent.cli_profile") is not None:
    from job_agent import cli_profile  # noqa: E402,F401  (answer bank / profile questionnaire / drafts)
if _ilu.find_spec("job_agent.cli_daily") is not None:
    from job_agent import cli_daily  # noqa: E402,F401  (unified daily command, shortlist)
if _ilu.find_spec("job_agent.cli_mail") is not None:
    from job_agent import cli_mail  # noqa: E402,F401  (Phase 7 mail: confirmations, invitations, reports)
if _ilu.find_spec("job_agent.cli_tabs") is not None:
    from job_agent import cli_tabs  # noqa: E402,F401  (review-tabs: several review tabs in one Chrome)
if _ilu.find_spec("job_agent.cli_storage") is not None:
    from job_agent import cli_storage  # noqa: E402,F401  (storage report, cleanup dry run, resume library)
if _ilu.find_spec("job_agent.cli_outreach") is not None:
    from job_agent import cli_outreach  # noqa: E402,F401  (startup outreach records, drafts, exports)

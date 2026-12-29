"""Storage and resume-library commands: storage-report, cleanup (dry run by default), resume-library, resume-reuse."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer

from job_agent.cli import app


def _cfg_repo(config):
    from job_agent.config import load_config
    from job_agent.db import Repo
    cfg = load_config(config, root=config.resolve().parent.parent if config else None)
    return cfg, Repo(cfg.path(cfg.paths.db))


@app.command("storage-report")
def storage_report(as_json: bool = typer.Option(False, "--json"), config: Optional[Path] = typer.Option(None)) -> None:
    """Disk usage by artifact type (project and caches outside it) and free space on both drives. Read-only."""
    from job_agent import storage
    cfg, repo = _cfg_repo(config)
    rep = storage.usage_report(cfg, repo)
    typer.echo(json.dumps(rep, indent=1) if as_json else storage.format_report(rep))


@app.command("cleanup")
def cleanup(apply: bool = typer.Option(False, "--apply", help="delete the planned files (default: dry run)"),
            yes: bool = typer.Option(False, "--yes", help="confirm --apply without a prompt"),
            show: int = typer.Option(15, help="how many planned/protected files to list"),
            config: Optional[Path] = typer.Option(None)) -> None:
    """Retention cleanup. DRY RUN by default: prints what would be deleted and what is protected, deletes nothing.
    With --apply, only the planned files are deleted, each re-checked against a fresh plan, and an audit log is
    written to data/cleanup_log/."""
    from job_agent import storage
    cfg, repo = _cfg_repo(config)
    plan = storage.cleanup_plan(cfg, repo)
    d = plan.as_dict()
    mb = lambda b: f"{b / 1024 ** 2:,.1f} MB"                                   # noqa: E731
    typer.echo(f"{'CLEANUP PLAN' if apply else 'DRY RUN (nothing deleted)'}: {d['delete_files']} file(s), "
               f"{mb(d['delete_bytes'])}; {d['protected_files']} protected file(s) kept")
    for k, v in sorted(d["by_kind"].items(), key=lambda x: -x[1]["bytes"]):
        typer.echo(f"  {k:<12} {v['files']:>6} file(s)  {mb(v['bytes'])}")
    for i in plan.delete[:show]:
        typer.echo(f"  - {i.path}  ({i.reason})")
    if plan.protected:
        typer.echo("protected (examples):")
        for i in plan.protected[:show]:
            typer.echo(f"  = {i.path}  ({i.reason})")
    if not apply:
        return
    if not plan.delete:
        typer.echo("nothing to delete")
        return
    if not yes and not typer.confirm(f"delete these {d['delete_files']} file(s)?", default=False):
        raise typer.Exit(1)
    storage.apply_cleanup(cfg, repo, plan, log=typer.echo)


@app.command("resume-library")
def resume_library_cmd(config: Optional[Path] = typer.Option(None)) -> None:
    """Validated resumes by role family: content hash, source job, and every application sharing the file."""
    from job_agent.resume_library import build_index
    cfg, repo = _cfg_repo(config)
    idx = build_index(repo)
    fams: dict[str, list] = {}
    for e in idx:
        fams.setdefault(e.family, []).append(e)
    for fam in sorted(fams):
        typer.echo(f"{fam}: {len(fams[fam])} resume(s)")
        for e in fams[fam]:
            typer.echo(f"  {e.pdf_hash[:12]}  job {e.job_id} ({e.experience}, {e.tier})  shared by "
                       f"{len(e.shared_by)}: {', '.join(e.shared_by[:6])}")
    if not idx:
        typer.echo("no validated resumes yet")


@app.command("resume-reuse")
def resume_reuse(job_id: str = typer.Option(...), config: Optional[Path] = typer.Option(None)) -> None:
    """Would this job reuse a library resume? Shows the score, its parts and the reasons (changes nothing)."""
    from job_agent.facts import FactRegistry
    from job_agent.resume_library import decide
    cfg, repo = _cfg_repo(config)
    try:
        reg = FactRegistry.load(cfg.path(cfg.paths.facts))
    except (OSError, ValueError):
        reg = None
    d = decide(cfg, repo, job_id, reg)
    typer.echo(json.dumps({"action": d.action, "score": d.score, "source_job": d.source.job_id if d.source else None,
                           "components": d.components, "reasons": d.reasons}, indent=1))


@app.command("dashboard")
def dashboard(port: int = typer.Option(8765, help="local port (bound to 127.0.0.1 only)"),
              fixtures: bool = typer.Option(False, "--fixtures", help="use synthetic outreach data (separate DB)"),
              no_browser: bool = typer.Option(False, "--no-browser"),
              config: Optional[Path] = typer.Option(None)) -> None:
    """Local Job Search Dashboard at http://127.0.0.1:<port> (never exposed beyond this computer). Nothing in it
    submits applications or sends email."""
    from job_agent.config import load_config
    from job_agent.dashboard.app import serve
    from job_agent.db import Repo
    cfg = load_config(config, root=config.resolve().parent.parent if config else None)
    if fixtures:
        from job_agent.dashboard.fixtures import seed
        repo = Repo(cfg.path("data/dashboard_fixture/fixture.sqlite3"))
        seed(repo, cfg.path("data/dashboard_fixture"), cfg.candidate.available_from)
    else:
        repo = Repo(cfg.path(cfg.paths.db))
    serve(cfg, repo, port, open_browser=not no_browser)


@app.command("resources")
def resources_cmd(as_json: bool = typer.Option(False, "--json"),
                  stop_nonessential: bool = typer.Option(False, help="emergency only: stop REGISTERED non-essential "
                                                         "project workers (below the lowest memory threshold)"),
                  config: Optional[Path] = typer.Option(None)) -> None:
    """Available RAM, the current limit tier, C:/F: free space, project processes, running phase, paused tasks
    and checkpoints. Read-only unless --stop-nonessential (which never touches anything outside this project)."""
    from job_agent.config import load_config
    from job_agent.resources import ResourceManager
    rm = ResourceManager(load_config(config, root=config.resolve().parent.parent if config else None))
    if stop_nonessential:
        typer.echo(f"stopped: {rm.stop_nonessential() or 'nothing (not below the emergency threshold, or none)'}")
    s = rm.snapshot()
    if as_json:
        typer.echo(json.dumps(s, indent=1, default=str))
        return
    typer.echo(f"RAM available {s['available_gb']} / {s['total_gb']} GB -> mode {s['tier']}: {s['message']}")
    typer.echo("disks: " + ", ".join(f"{d} {v['free_gb']} GB free" for d, v in s["disks"].items()))
    typer.echo(f"phases: {[p['phase'] for p in s['phases']] or 'idle'}; paused: {list(s['paused']) or 'none'}")
    for c in s["checkpoints"]:
        typer.echo(f"checkpoint {c['task']}: {c['status']}, {c['done']} done, {c['pending']} pending {c['reason']}")
    for p in s["processes"]:
        typer.echo(f"process {p['pid']} {p['kind']} {p['mb']} MB {p['cmd']}")


@app.command("proc-audit")
def proc_audit_cmd(clean: bool = typer.Option(False, "--clean", help="remove lock/registration files whose owner "
                                              "process is dead (never stops a process)"),
                   as_json: bool = typer.Option(False, "--json"),
                   config: Optional[Path] = typer.Option(None)) -> None:
    """This project's processes and memory: duplicate workers, project browsers left without their tool, stale
    locks. Read-only unless --clean. Never lists or touches anything outside the project."""
    from job_agent.config import load_config
    from job_agent.resources import clean_stale, proc_audit
    cfg = load_config(config, root=config.resolve().parent.parent if config else None)
    a = proc_audit(cfg.root)
    if clean:
        a["cleaned"] = clean_stale(a)
    if as_json:
        typer.echo(json.dumps(a, indent=1, default=str))
        return
    for p in a["processes"]:
        typer.echo(f"{p['pid']:>6} <- {p['ppid']:>6} {p['kind']:15} {p['mb']:>5} MB  {p['cmd']}")
    typer.echo(f"project total {a['total_mb']} MB in {len(a['processes'])} processes")
    typer.echo(f"duplicate workers: {a['duplicates'] or 'none'}")
    typer.echo(f"browsers whose tool exited: {[p['pid'] for p in a['orphan_browsers']] or 'none'}"
               + (" (close them yourself once no form is open in them)" if a["orphan_browsers"] else ""))
    typer.echo(f"stale lock files: {a['stale_files'] or 'none'}")
    if clean:
        typer.echo(f"removed: {a['cleaned'] or 'nothing'}")

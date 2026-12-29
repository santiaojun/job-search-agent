"""On-demand resume PDFs (execution.lazy_pdf).

Preparation caches the engine's validated resume content (content.json) and an application package whose PDF is
still pending. When you click Review, ``ensure_pdf`` renders and compiles that cached content (local pdflatex, a
few seconds), validates the PDF exactly like an eager build (one page, locked layout, links, text), completes the
same artifact row and rebuilds the package with the real PDF hash. It never calls the resume engine: the stand-in
engine below refuses to generate. Nothing here opens a browser, submits or sends anything.
"""
from __future__ import annotations

import json
from pathlib import Path

from job_agent.config import AppConfig
from job_agent.db import Repo


class _CachedOnly:
    """Mirrors the engine that wrote the cached content (name/version) and refuses to generate anything."""

    def __init__(self, name: str, version: str):
        self.name, self._version = name or "cached", version or ""

    def version(self) -> str:
        return self._version

    def generate(self, req):                                   # pragma: no cover - never reached
        from job_agent.engines.base import EngineError
        raise EngineError("ENGINE_DISABLED", "on-demand PDF compiles cached content only; no engine call")


def pending(cfg: AppConfig, job_id: str) -> bool:
    from job_agent.package import PackageError, load_manifest
    try:
        return bool(load_manifest(cfg, job_id).get("pdf_pending"))
    except (PackageError, OSError, ValueError):
        return False


def ensure_pdf(cfg: AppConfig, repo: Repo, job_id: str, answers=None, pipeline_factory=None) -> str | None:
    """Make the job's package carry a validated PDF. Returns None when it does (already, or compiled now), else
    the reason it could not (the job is left as it was, except a definitive validation failure: BLOCKED)."""
    from job_agent.package import PackageError, build_package, latest_content_artifact, load_manifest
    from job_agent.tracker import Tracker
    try:
        man = load_manifest(cfg, job_id)
    except (PackageError, OSError, ValueError) as exc:
        return str(exc)
    if not man.get("pdf_pending"):
        return None
    art = latest_content_artifact(repo, job_id)
    if art is None or art["version"] != man.get("artifact_version"):
        return "the package's cached resume content changed; run `run-day` to prepare it again"
    job_row = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job_row is None:
        return "unknown job"
    from job_agent.jobstore import JobStore
    job = JobStore(repo).to_input(job_row)
    pipe = (pipeline_factory or _pipeline)(cfg, repo, art)
    if isinstance(pipe, str):
        return pipe
    res = pipe.compile_cached(job, job_id, art["version"])
    repo.event("lazy_pdf", res.status, job_id=job_id, message="; ".join(res.reasons)[:800])
    if res.status != "PDF_VALIDATED":
        if res.status == "BLOCKED":
            t = Tracker(repo)
            if t.status(job_id) in ("SELECTED", "RESUME_READY"):
                t.move(job_id, "BLOCKED", error_code="RESUME_BLOCKED")
        return f"resume PDF could not be built ({res.status}): " + "; ".join(res.reasons)[:300]
    if answers is None:
        from job_agent.cli_apply import answers_for
        answers = answers_for(cfg, job_id)
    try:
        build_package(cfg, repo, job_id, answers, allowed_hosts=list(man.get("allowed_hosts") or []),
                      verification=man.get("verification") or {})
    except PackageError as exc:
        return str(exc)
    return None


def _pipeline(cfg: AppConfig, repo: Repo, art):
    from job_agent.cli_discover import _reg
    from job_agent.pdf.backends import select_backend
    from job_agent.resume import ResumePipeline
    from job_agent.validate.pdf import fingerprint
    reg = _reg(cfg)
    if reg is None or not cfg.path(cfg.paths.template).is_file():
        return "facts.yaml or templates/master.tex missing"
    fp_path = cfg.path(cfg.pdf.baseline_fingerprint)
    fp = json.loads(fp_path.read_text(encoding="utf-8")) if fp_path.is_file() else (
        fingerprint(cfg.path(cfg.pdf.baseline_pdf)) if cfg.path(cfg.pdf.baseline_pdf).is_file() else None)
    backend = select_backend(cfg.pdf.backend, cfg.pdf.latex_bin_dir, cfg.pdf.compile_timeout_s)
    try:
        return ResumePipeline(cfg, repo, _CachedOnly(art["engine"], art["engine_version"]), backend, reg, fp)
    except Exception as exc:                                  # noqa: BLE001 - e.g. template/facts mismatch
        return f"resume pipeline unavailable: {exc}"


__all__ = ["ensure_pdf", "pending"]

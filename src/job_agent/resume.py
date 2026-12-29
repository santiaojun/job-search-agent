"""Resume closed loop: engine JSON -> fact validation -> trusted render -> compile -> PDF validation -> manifest."""
from __future__ import annotations

import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.engines.base import EngineError, EngineRequest, ResumeEngine
from job_agent.resume_profiles import excluded_projects, profile_for, prompt_block
from job_agent.facts import FactRegistry
from job_agent.models import CONTENT_SCHEMA_VERSION, Issue, JobInput, ResumeContent, ValidationReport
from job_agent.pdf.backends import CompileResult
from job_agent.render.latex import (ParsedTemplate, RenderEntry, RenderPlan, RenderSkill, TemplateError,
                                    latex_escape, markup_to_plain, parse_template, render_document)
from job_agent.normalize import stable_job_id
from job_agent.util import safe_join, sha256_file, sha256_json, sha256_text, utc_now, validate_job_id
from job_agent.validate.content import validate_content
from job_agent.validate.pdf import validate_pdf


# engine errors that a retry cannot fix (account / model configuration): fail fast
PERMANENT_ENGINE_RX = re.compile(r"not supported|not found|unauthori[sz]ed|login|auth", re.I)
ENGINE_RETRY_PAUSE_S = 5.0


@dataclass
class ResumeResult:
    status: str                       # PDF_VALIDATED | TEX_READY_MANUAL | BLOCKED | CACHE_HIT | CONTENT_READY
    job_id: str
    version: int = 0
    out_dir: Path | None = None
    pdf_path: Path | None = None
    reasons: list[str] = field(default_factory=list)
    manifest: dict = field(default_factory=dict)


def job_id_for(job: JobInput) -> str:
    """Same stable ID as the Phase 2 job store (requisition > canonical URL > text)."""
    return stable_job_id(job.employer, job.requisition_id, job.apply_url or job.source_url, job.title, job.location)


def to_plan(content: ResumeContent, reg: FactRegistry) -> RenderPlan:
    skills = [RenderSkill(category_latex=reg.get(f"skills.{_cat_id(reg, s.category)}").latex, items=s.items)
              for s in content.skills]
    exp = []
    for e in content.experience:
        f = reg.get(e.entry_id)
        exp.append(RenderEntry([f.fields["name"], f.fields["location"], f.fields["role"], f.fields["dates"]],
                               [b.text for b in e.bullets]))
    projs = []
    for p in content.projects:
        f = reg.get(p.project_id)
        projs.append(RenderEntry([f.fields["name"], f.fields["url"], f.fields["date"],
                                  ", ".join(latex_escape(i) for i in p.stack)], [b.text for b in p.bullets]))
    return RenderPlan(skills, exp, projs)


def _cat_id(reg: FactRegistry, category: str) -> str:
    for c in reg.skill_categories():
        if c.text == category:
            return c.id.split(".", 1)[1]
    raise TemplateError(f"unknown skill category {category!r}")


_WORD = re.compile(r"[a-z][a-z0-9+#.\-]{2,}")
_STOP = frozenset("the and for with from that this into using used across through under over their your our "
                  "was were are has have its via".split())


def _bullet_value(text: str, jd_words: set[str]) -> float:
    """How much a bullet is worth keeping: share of its words that the JD uses, +0.25 if it carries a number."""
    words = set(_WORD.findall(text.lower())) - _STOP
    overlap = len(words & jd_words) / max(len(words), 1)
    return overlap + (0.25 if re.search(r"\d", text) else 0.0)


def trim_for_one_page(content: ResumeContent, jd_text: str = "") -> ResumeContent | None:
    """Deterministic repair after an overflow: drop ONE project bullet, the least valuable one (lowest JD
    overlap; quantified bullets are protected by a bonus; ties go to the lower-ranked project and later bullet).
    Projects keep >=2 bullets while any project has more than 2. Experience bullets are touched only when no
    project has >1 bullet. Never touches layout or education."""
    c = content.model_copy(deep=True)
    jd_words = set(_WORD.findall((jd_text or "").lower())) - _STOP
    for floor in (2, 1):
        pool = [(_bullet_value(bl.text, jd_words), -pi, -bi, p)
                for pi, p in enumerate(c.projects) if len(p.bullets) > floor
                for bi, bl in enumerate(p.bullets)]
        if pool:
            _, npi, nbi, p = min(pool, key=lambda t: t[:3])
            p.bullets.pop(-nbi)
            return c
    for e in reversed(c.experience):
        if len(e.bullets) > 1:
            e.bullets.pop()
            return c
    return None


def _norm(s: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", s).split())


# Bumped whenever content/PDF validation rules change, so old cache hits are re-validated by regeneration.
VALIDATOR_VERSION = "2026-12-08.4"


def _artifact_intact(row) -> bool:
    p = Path(row["pdf_path"] or "")
    return bool(row["pdf_path"]) and p.is_file() and sha256_file(p) == row["pdf_hash"]


class ResumePipeline:
    def __init__(self, cfg: AppConfig, repo: Repo, engine: ResumeEngine, backend, registry: FactRegistry,
                 baseline_fp: dict | None, run_id: str | None = None):
        self.cfg, self.repo, self.engine, self.backend, self.reg = cfg, repo, engine, backend, registry
        self.baseline_fp = baseline_fp
        self.run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.template_text = cfg.path(cfg.paths.template).read_text(encoding="utf-8")
        self.tpl: ParsedTemplate = parse_template(self.template_text)
        skill_path = cfg.path(cfg.paths.skill)
        self.skill_md = skill_path.read_text(encoding="utf-8") if skill_path.is_file() else ""
        self.template_hash = sha256_text(self.template_text)
        if registry.template_sha256 and registry.template_sha256 != self.template_hash:
            raise TemplateError("facts.yaml was seeded from a different template; re-run facts-seed")

    @property
    def experience_ids(self) -> list[str]:
        return [f.id for f in self.reg.usable("experience")]

    def cache_key(self, job: JobInput) -> str:
        return sha256_text("|".join([sha256_text(job.jd_text), self.reg.digest(), sha256_text(self.skill_md),
                                     self.template_hash, f"{self.engine.name}@{self.engine.version()}",
                                     self.backend.name, CONTENT_SCHEMA_VERSION, VALIDATOR_VERSION,
                                     sha256_json(self.baseline_fp or {}), self.profile_of(job).id,
                                     ",".join(excluded_projects(self.cfg))]))

    def profile_of(self, job: JobInput):
        """The resume direction for a job (resume_profiles): from its title's role family."""
        from job_agent.classify import role_family
        return profile_for(role_family(job.title)[0])

    def run(self, job: JobInput, force: bool = False, job_id: str | None = None) -> ResumeResult:
        job_id = validate_job_id(job_id or job_id_for(job))
        key = self.cache_key(job)
        hit = None if force else self.repo.find_artifact(key, job_id=job_id)
        if hit and not _artifact_intact(hit):
            # cached PDF missing or changed on disk: never hand out a damaged file; rebuild a new version
            self.repo.event("resume", "CACHE_INVALID", run_id=self.run_id, job_id=job_id,
                            message=f"v{hit['version']} PDF missing or hash mismatch; regenerating")
            hit = None
        if hit:
            self.repo.event("resume", "CACHE_HIT", run_id=self.run_id, job_id=job_id, message=f"v{hit['version']}")
            return ResumeResult("CACHE_HIT", job_id, hit["version"], Path(hit["pdf_path"]).parent,
                                Path(hit["pdf_path"]))
        lazy = self.cfg.execution.lazy_pdf
        cached = None if (force or not lazy) else self.repo.find_artifact(key, status="CONTENT_READY", job_id=job_id)
        cdir = content_dir(self.cfg, job_id, cached["version"]) if cached else None
        if cdir is not None:                  # validated content already cached: no engine call, PDF on Review
            self.repo.event("resume", "CONTENT_CACHED", run_id=self.run_id, job_id=job_id,
                            message=f"v{cached['version']}")
            return ResumeResult("CONTENT_READY", job_id, cached["version"], cdir, None)
        version = self.repo.next_version(job_id)
        runs_root = self.cfg.path(self.cfg.paths.runs)
        runs_root.mkdir(parents=True, exist_ok=True)
        out = safe_join(runs_root, self.run_id, "jobs", job_id, f"v{version}")
        out.mkdir(parents=True, exist_ok=False)          # never overwrite a previous version
        (out / "jd.txt").write_text(job.jd_text, encoding="utf-8")

        reasons: list[str] = []
        content: ResumeContent | None = None
        feedback: list[str] = []
        t0 = time.monotonic()
        # ---- engine (+1 retry on invalid JSON / failed validation)
        for attempt in range(1, self.cfg.execution.max_resume_attempts + 1):
            try:
                prof = self.profile_of(job)
                req = EngineRequest(job, self.reg, self.skill_md, self.experience_ids, feedback=feedback,
                                    profile_note=prompt_block(prof, self.reg, self.cfg),
                                    excluded_projects=excluded_projects(self.cfg))
                cand = self.engine.generate(req)
                bad = [p.project_id for p in cand.projects if p.project_id in req.excluded_projects]
                if bad:     # never accepted, whatever the engine returns
                    raise EngineError("SCHEMA_MISMATCH", f"excluded project(s) returned: {', '.join(bad)}")
                self.repo.event("engine_call", f"{self.engine.name}:ok", run_id=self.run_id, job_id=job_id,
                                attempt=attempt, elapsed_ms=int((time.monotonic() - t0) * 1000))
            except EngineError as exc:
                self.repo.event("engine_call", f"{self.engine.name}:{exc.code}", run_id=self.run_id, job_id=job_id,
                                attempt=attempt, message=str(exc))
                reasons.append(str(exc))
                if exc.code in ("INVALID_JSON", "SCHEMA_MISMATCH"):
                    feedback = [str(exc)[:300]]
                    continue
                if exc.code in ("ENGINE_FAILED", "ENGINE_TIMEOUT") and not PERMANENT_ENGINE_RX.search(str(exc)) \
                        and attempt < self.cfg.execution.max_resume_attempts:
                    time.sleep(ENGINE_RETRY_PAUSE_S)      # transient engine error: one more try after a pause
                    continue
                break
            report = validate_content(cand, self.reg, self.experience_ids, job.jd_text)
            if not report.ok:     # a passing attempt is content.json itself: only failed attempts are kept
                (out / f"content.attempt{attempt}.json").write_text(cand.model_dump_json(indent=1), encoding="utf-8")
                (out / f"content_validation.attempt{attempt}.json").write_text(report.model_dump_json(indent=1),
                                                                             encoding="utf-8")
            if report.ok:
                content = cand
                break
            feedback = [f"{i.code}: {i.message}" for i in report.errors()][:20]
            reasons.extend(feedback)
            self.repo.event("validate_content", "BLOCKED", run_id=self.run_id, job_id=job_id, attempt=attempt,
                            message="; ".join(feedback)[:1500])
        if content is None:
            return self._finish(job, job_id, version, out, key, "BLOCKED", reasons or ["no valid content"], None,
                                None, None)
        if lazy:                              # cache the validated content; the PDF is compiled on Review
            (out / "content.json").write_text(content.model_dump_json(indent=1), encoding="utf-8")
            return self._finish(job, job_id, version, out, key, "CONTENT_READY", [], content, None, None)
        return self._compile(job, job_id, version, out, key, content)

    def compile_cached(self, job: JobInput, job_id: str, version: int) -> ResumeResult:
        """On-demand PDF: render + compile + validate the cached, already validated content of artifact
        ``version`` (CONTENT_READY). Never calls the engine. The content is re-validated against the facts as they
        are now (a fact put on hold since preparation blocks it). Completes the same artifact row in place."""
        job_id = validate_job_id(job_id)
        row = self.repo.conn.execute("SELECT * FROM artifacts WHERE job_id=? AND version=?",
                                     (job_id, version)).fetchone()
        out = content_dir(self.cfg, job_id, version)
        if row is None or row["validation_status"] != "CONTENT_READY" or out is None:
            return ResumeResult("BLOCKED", job_id, version, out, None, ["no cached resume content for this job"])
        content = ResumeContent.model_validate_json((out / "content.json").read_text(encoding="utf-8"))
        report = validate_content(content, self.reg, self.experience_ids, job.jd_text)
        if not report.ok:
            reasons = [f"{i.code}: {i.message}" for i in report.errors()][:20]
            self.repo.event("validate_content", "BLOCKED", run_id=self.run_id, job_id=job_id,
                            message="cached content no longer valid: " + "; ".join(reasons)[:1400])
            return self._finish(job, job_id, version, out, row["cache_key"], "BLOCKED", reasons, content, None,
                                None, update=True)
        return self._compile(job, job_id, version, out, row["cache_key"], content, update=True)

    def _compile(self, job, job_id, version, out, key, content, update: bool = False) -> ResumeResult:
        # ---- render + compile (+ deterministic one-page repair)
        def finish(*a):
            return self._finish(*a, update=update)
        pdf_report: ValidationReport | None = None
        compile_res: CompileResult | None = None
        for attempt in range(1, self.cfg.execution.max_resume_attempts + 2):   # initial + N repairs
            try:
                tex = render_document(self.tpl, to_plan(content, self.reg))
            except TemplateError as exc:
                return finish(job, job_id, version, out, key, "BLOCKED", [f"RENDER: {exc}"], content,
                                    None, None)
            (out / "resume.tex").write_text(tex, encoding="utf-8")
            (out / "content.json").write_text(content.model_dump_json(indent=1), encoding="utf-8")
            compile_res = self.backend.compile(tex, out)
            self.repo.event("compile", "ok" if compile_res.ok else compile_res.error_code, run_id=self.run_id,
                            job_id=job_id, attempt=attempt, message=compile_res.message)
            if not compile_res.ok:
                status = "TEX_READY_MANUAL" if compile_res.error_code == "MANUAL_COMPILE_REQUIRED" else "BLOCKED"
                return finish(job, job_id, version, out, key, status,
                                    [f"{compile_res.error_code}: {compile_res.message}"], content, None, compile_res)
            if self.baseline_fp is None:
                return finish(job, job_id, version, out, key, "BLOCKED", ["NO_BASELINE_FINGERPRINT"],
                                    content, None, compile_res)
            pdf_report = validate_pdf(compile_res.pdf_path, self.baseline_fp, self.expected_links(content),
                                      self.expected_texts(content), compile_res.overfull_pt,
                                      self.cfg.pdf.position_tolerance_pt,
                                      max_glue_shift_pt=self.cfg.pdf.max_glue_shift_pt)
            (out / "pdf_validation.json").write_text(pdf_report.model_dump_json(indent=1), encoding="utf-8")
            if pdf_report.ok:
                break
            codes = {i.code for i in pdf_report.errors()}
            # Overflow also displaces page-1 glue (LOCKED_POSITION); those are symptoms of PAGE_COUNT.
            repairable = "PAGE_COUNT" in codes and codes <= {"PAGE_COUNT", "LOCKED_POSITION", "MISSING_TEXT"}
            trimmed = trim_for_one_page(content, job.jd_text) if repairable and attempt <= self.cfg.execution.max_resume_attempts \
                else None
            if trimmed is None:
                break
            content = trimmed
            self.repo.event("one_page_repair", "trimmed", run_id=self.run_id, job_id=job_id, attempt=attempt)
        status = "PDF_VALIDATED" if pdf_report and pdf_report.ok else "BLOCKED"
        reasons = [f"{i.code}: {i.message}" for i in (pdf_report.errors() if pdf_report else [])]
        return finish(job, job_id, version, out, key, status, reasons, content, pdf_report, compile_res)

    def expected_links(self, content: ResumeContent) -> list[str]:
        return list(self.tpl.header_links) + [self.reg.get(p.project_id).fields["url"] for p in content.projects]

    def expected_texts(self, content: ResumeContent) -> list[str]:
        out = []
        for blk in [*content.experience, *content.projects]:
            for b in blk.bullets:
                out.append(_norm(markup_to_plain(b.text))[:28])
        return out

    def _finish(self, job, job_id, version, out, key, status, reasons, content, pdf_report, compile_res,
                update: bool = False):
        tex_p, pdf_p = out / "resume.tex", out / "resume.pdf"
        manifest = {
            "job_id": job_id, "version": version, "run_id": self.run_id, "created_at": utc_now(), "status": status,
            "reasons": reasons, "employer": job.employer, "title": job.title, "country": job.country,
            "source_url": job.source_url, "cache_key": key,
            "hashes": {"template": self.template_hash, "facts": self.reg.digest(), "skill": sha256_text(self.skill_md),
                       "jd": sha256_text(job.jd_text),
                       "tex": sha256_file(tex_p) if tex_p.is_file() else None,
                       "pdf": sha256_file(pdf_p) if (pdf_p.is_file() and status == "PDF_VALIDATED") else None},
            "engine": {"name": self.engine.name, "version": self.engine.version()},
            "backend": getattr(self.backend, "name", "?"),
            "fact_ids": sorted({fid for blk in ([*content.experience, *content.projects] if content else [])
                                for b in blk.bullets for fid in b.fact_ids}),
            "pdf_validation": pdf_report.model_dump() if pdf_report else None,
            "compile": {"passes": compile_res.passes, "overfull_pt": compile_res.overfull_pt} if compile_res else None,
        }
        (out / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False), encoding="utf-8")
        if update:                            # on-demand PDF: the CONTENT_READY row is completed in place
            self.repo.update_artifact(job_id, version, backend=manifest["backend"],
                                      tex_path=str(tex_p) if tex_p.is_file() else None,
                                      pdf_path=str(pdf_p) if status == "PDF_VALIDATED" else None,
                                      tex_hash=manifest["hashes"]["tex"], pdf_hash=manifest["hashes"]["pdf"],
                                      page_count=(pdf_report.metrics.get("pages") if pdf_report else None),
                                      # no local LaTeX: the cached content stays ready for a later Review
                                      validation_status="CONTENT_READY" if status == "TEX_READY_MANUAL" else status)
        else:
            self._add_row(job, job_id, version, key, manifest, tex_p, pdf_p, status, pdf_report)
        self.repo.event("resume", status, run_id=self.run_id, job_id=job_id, message="; ".join(reasons)[:1500])
        return ResumeResult(status, job_id, version, out, pdf_p if status == "PDF_VALIDATED" else None, reasons,
                            manifest)

    def _add_row(self, job, job_id, version, key, manifest, tex_p, pdf_p, status, pdf_report):
        self.repo.add_artifact(job_id=job_id, version=version, cache_key=key, template_hash=self.template_hash,
                               facts_hash=self.reg.digest(), skill_hash=sha256_text(self.skill_md),
                               jd_hash=sha256_text(job.jd_text), engine=self.engine.name,
                               engine_version=self.engine.version(), backend=manifest["backend"],
                               tex_path=str(tex_p) if tex_p.is_file() else None,
                               pdf_path=str(pdf_p) if status == "PDF_VALIDATED" else None,
                               tex_hash=manifest["hashes"]["tex"], pdf_hash=manifest["hashes"]["pdf"],
                               page_count=(pdf_report.metrics.get("pages") if pdf_report else None),
                               validation_status=status)


def content_dir(cfg: AppConfig, job_id: str, version: int) -> Path | None:
    """The version folder holding an artifact's cached content.json (runs/<run>/jobs/<job>/v<N>/), if present."""
    runs = cfg.path(cfg.paths.runs)
    for p in sorted(runs.glob(f"*/jobs/{validate_job_id(job_id)}/v{int(version)}/content.json")) if runs.is_dir() \
            else []:
        return p.parent
    return None


__all__ = ["ResumePipeline", "content_dir", "ResumeResult", "to_plan", "trim_for_one_page", "job_id_for", "Issue"]

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pymupdf
import pytest

from job_agent.db import Repo
from job_agent.engines.base import EngineError
from job_agent.engines.deterministic import DeterministicEngine
from job_agent.facts import seed_registry
from job_agent.models import JobInput
from job_agent.pdf.backends import CompileResult, LocalPdflatex, ManualOverleaf
from job_agent.resume import ResumePipeline, trim_for_one_page
from job_agent.util import PROJECT_ROOT, sha256_file
from job_agent.validate.pdf import fingerprint, validate_pdf

SYN_PATH = PROJECT_ROOT / "templates" / "synthetic_master.tex"
SYN = SYN_PATH.read_text(encoding="utf-8")
JOBS = json.loads((PROJECT_ROOT / "tests" / "fixtures" / "jobs.json").read_text(encoding="utf-8"))


def _job(i=0, **over) -> JobInput:
    return JobInput.model_validate({**JOBS[i], **over})


def _pipe(cfg, engine=None, backend=None, fp=None):
    reg = seed_registry(SYN)
    repo = Repo(cfg.path(cfg.paths.db))
    return ResumePipeline(cfg, repo, engine or DeterministicEngine(), backend or ManualOverleaf(), reg, fp)


# ------------------------------------------------------------- no LaTeX needed
def test_manual_backend_yields_tex_only_never_pdf(synthetic_cfg):
    res = _pipe(synthetic_cfg).run(_job())
    assert res.status == "TEX_READY_MANUAL" and res.pdf_path is None
    assert (res.out_dir / "resume.tex").is_file()
    man = json.loads((res.out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert man["hashes"]["pdf"] is None and man["fact_ids"]


class FailingBackend:
    name = "local"

    def compile(self, tex, out_dir):
        (out_dir / "compile.log").write_text("! Undefined control sequence.", encoding="utf-8")
        return CompileResult(False, "local", log_path=out_dir / "compile.log", error_code="COMPILE_FAILED",
                             message="! Undefined control sequence.")


def test_compile_failure_is_blocked_and_logged(synthetic_cfg):
    p = _pipe(synthetic_cfg, backend=FailingBackend())
    res = p.run(_job())
    assert res.status == "BLOCKED" and "COMPILE_FAILED" in res.reasons[0]
    rows = p.repo.conn.execute("SELECT stage, outcome FROM events WHERE job_id=?", (res.job_id,)).fetchall()
    assert ("compile", "COMPILE_FAILED") in [tuple(r) for r in rows]


class BadJsonEngine:
    name = "codex"

    def __init__(self):
        self.calls = 0

    def version(self):
        return "fake"

    def generate(self, req):
        self.calls += 1
        raise EngineError("INVALID_JSON", "nope")


def test_invalid_json_retried_once_then_blocked(synthetic_cfg):
    eng = BadJsonEngine()
    res = _pipe(synthetic_cfg, engine=eng).run(_job())
    assert res.status == "BLOCKED" and eng.calls == 2


def test_versions_never_overwrite(synthetic_cfg):
    p = _pipe(synthetic_cfg)
    a = p.run(_job())
    b = p.run(_job(), force=True)
    assert (a.version, b.version) == (1, 2) and a.out_dir != b.out_dir
    assert (a.out_dir / "resume.tex").is_file() and (b.out_dir / "resume.tex").is_file()


def test_trim_for_one_page_only_drops_project_bullets_first(synthetic_cfg):
    p = _pipe(synthetic_cfg)
    from job_agent.engines.base import EngineRequest
    c = DeterministicEngine().generate(EngineRequest(_job(), p.reg, "", p.experience_ids))
    t = trim_for_one_page(c)
    assert sum(len(x.bullets) for x in t.projects) == sum(len(x.bullets) for x in c.projects) - 1
    assert [len(e.bullets) for e in t.experience] == [len(e.bullets) for e in c.experience]


# ----------------------------------------------------------- PDF validator
def _fake_pdf(path: Path, pages=1, text="x" * 600, link=None):
    doc = pymupdf.open()
    for _ in range(pages):
        pg = doc.new_page(width=612, height=792)
        pg.insert_text((50, 72), text[:90])
        for k in range(8):
            pg.insert_text((50, 100 + k * 14), text[:90])
        if link:
            pg.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(50, 60, 200, 80), "uri": link})
    doc.save(path)


def test_pdf_validator_blocks_two_pages_fonts_and_links(tmp_path):
    base = {"page_size": [612.0, 792.0], "fonts": ["LMRoman10-Regular"], "locked_lines": [], "all_lines": []}
    pdf = tmp_path / "two.pdf"
    _fake_pdf(pdf, pages=2, link="https://unexpected.example")
    codes = {i.code for i in validate_pdf(pdf, base, ["https://expected.example"]).errors()}
    assert {"PAGE_COUNT", "FONT_MISMATCH", "MISSING_LINK", "UNEXPECTED_LINK", "SECTIONS"} <= codes


# ------------------------------------------------------- real MiKTeX compile
needs_latex = pytest.mark.skipif(not LocalPdflatex(os.environ.get("JOB_AGENT_LATEX_BIN_DIR", "")).available,
                                 reason="pdflatex not available")


@pytest.fixture(scope="module")
def synthetic_baseline(tmp_path_factory):
    be = LocalPdflatex(os.environ.get("JOB_AGENT_LATEX_BIN_DIR", ""))
    out = tmp_path_factory.mktemp("synbase")
    res = be.compile(SYN, out)
    assert res.ok, res.message
    return fingerprint(res.pdf_path), res


@pytest.mark.latex
@needs_latex
def test_synthetic_master_compiles_one_page_clean(synthetic_baseline):
    fp, res = synthetic_baseline
    assert fp["pages"] == 1 and fp["page_size"] == [612.0, 792.0]
    assert not [x for x in res.overfull_pt if x > 0.5]


@pytest.mark.latex
@needs_latex
def test_end_to_end_validated_pdf_cache_and_versioning(synthetic_cfg, synthetic_baseline):
    fp, _ = synthetic_baseline
    tpl_hash = sha256_file(synthetic_cfg.path(synthetic_cfg.paths.template))
    be = LocalPdflatex(os.environ.get("JOB_AGENT_LATEX_BIN_DIR", ""))
    p = _pipe(synthetic_cfg, backend=be, fp=fp)
    r1 = p.run(_job(0))
    assert r1.status == "PDF_VALIDATED", r1.reasons
    man = json.loads((r1.out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert man["pdf_validation"]["metrics"]["pages"] == 1
    assert man["pdf_validation"]["metrics"]["max_locked_delta_pt"] <= 0.75
    assert man["hashes"]["pdf"] == sha256_file(r1.pdf_path)
    r2 = p.run(_job(0))
    assert r2.status == "CACHE_HIT" and r2.version == 1            # no engine call, no new version
    r3 = p.run(_job(0, jd_text=JOBS[0]["jd_text"] + " Also React."))
    assert r3.status == "PDF_VALIDATED" and r3.version == 2 and r1.pdf_path.is_file()
    assert sha256_file(synthetic_cfg.path(synthetic_cfg.paths.template)) == tpl_hash


@pytest.mark.latex
@needs_latex
def test_injection_job_renders_safely(synthetic_cfg, synthetic_baseline):
    fp, _ = synthetic_baseline
    be = LocalPdflatex(os.environ.get("JOB_AGENT_LATEX_BIN_DIR", ""))
    res = _pipe(synthetic_cfg, backend=be, fp=fp).run(_job(9))    # JD with \write18 + injection
    assert res.status == "PDF_VALIDATED", res.reasons
    tex = (res.out_dir / "resume.tex").read_text(encoding="utf-8")
    assert "write18" not in tex and "Kubernetes" not in tex


@pytest.mark.latex
@needs_latex
@pytest.mark.parametrize("mode,ok", [("none", True), ("rigid3", True), ("rigid8", False), ("nonrigid", False),
                                     ("header", False)])
def test_locked_region_allows_only_rigid_glue_shift(synthetic_baseline, mode, ok):
    import copy
    fp, res = synthetic_baseline
    base = copy.deepcopy(fp)
    lines = base["locked_lines"]
    k = next(i for i, ln in enumerate(lines) if ln["text"] == "Education")
    if mode.startswith("rigid"):
        for ln in lines[k:]:
            ln["y"] -= float(mode[5:])          # output now appears shifted down by that amount
    elif mode == "nonrigid":
        lines[-1]["y"] -= 3.0
    elif mode == "header":
        lines[0]["y"] -= 2.0
    links = [lk.get("uri") for lk in pymupdf.open(res.pdf_path)[0].get_links() if lk.get("uri")]
    rep = validate_pdf(res.pdf_path, base, links)
    assert rep.ok is ok, rep.issues


def test_pdf_validator_warns_when_page_is_underfilled(tmp_path):
    pdf = tmp_path / "short.pdf"
    _fake_pdf(pdf)                                   # last line near y=200
    full = {"page_size": [612.0, 792.0], "fonts": [], "locked_lines": [],
            "all_lines": [{"x": 50, "y": 756.0, "text": "last master line"}]}
    rep = validate_pdf(pdf, full, [])
    warns = [i for i in rep.issues if i.code == "UNDERFILLED"]
    assert warns and warns[0].severity == "warning"
    assert all(i.code != "UNDERFILLED" for i in rep.errors())        # advisory only, never blocks
    near = dict(full, all_lines=[{"x": 50, "y": 205.0, "text": "x"}])
    assert not [i for i in validate_pdf(pdf, near, []).issues if i.code == "UNDERFILLED"]


def test_trim_drops_the_least_jd_relevant_unquantified_bullet():
    from job_agent.models import ResumeContent
    b = lambda t, f: {"text": t, "fact_ids": [f]}  # noqa: E731
    c = ResumeContent.model_validate({
        "skills": [{"category": "Languages", "items": ["Python"]}], "unsupported_requirements": [], "notes": "",
        "experience": [{"entry_id": "exp.a", "bullets": [b("Built backend services", "exp.a.b1"),
                                                         b("Wrote internal reports", "exp.a.b2")]}],
        "projects": [
            {"project_id": "proj.top", "stack": ["Python"], "bullets": [
                b("Built React dashboards", "p1.b1"), b("Built REST APIs on AWS", "p1.b2")]},
            {"project_id": "proj.mid", "stack": ["Python"], "bullets": [
                b("Investigated Content Security Policy issues", "p2.b1"), b("Built TypeScript tools", "p2.b2"),
                b("Automated React workflows", "p2.b3")]},
            {"project_id": "proj.low", "stack": ["Python"], "bullets": [
                b("Deployed services on a container platform", "p3.b1"),
                b("Ran **10 concurrent consumer threads**", "p3.b2"),
                b("Load-tested **50,000 requests**", "p3.b3")]}]})
    jd = "Build internal tools in TypeScript and React on AWS; deploy services; write REST APIs."
    t = trim_for_one_page(c, jd)
    texts = [x.text for p in t.projects for x in p.bullets]
    assert "Investigated Content Security Policy issues" not in texts       # least JD-relevant, no number
    assert {"Deployed services on a container platform", "Load-tested **50,000 requests**"} <= set(texts)
    assert [len(p.bullets) for p in t.projects] == [2, 2, 3]
    t2 = trim_for_one_page(t, jd)                                             # only proj.low still has >2
    assert [len(p.bullets) for p in t2.projects] == [2, 2, 2]
    assert "Deployed services on a container platform" in [x.text for x in t2.projects[2].bullets]
    assert [len(e.bullets) for e in t2.experience] == [2]                   # experience untouched

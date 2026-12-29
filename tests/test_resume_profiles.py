"""Resume directions (user 2026-12-15): CAD / Spatial, Creative Tech / 3D, Design Engineering next to SWE/AI.
Profiles only order/filter verified facts; unverified topics are gaps, never claims; ProjectX is out of the
default pool; an outreach email's resume must match the email's direction."""
from __future__ import annotations

import pytest

from job_agent import outreach as O
from job_agent import outreach_recommend as R
from job_agent import resume_library as L
from job_agent.classify import role_family
from job_agent.engines.base import EngineRequest, project_count, project_pool as engine_pool
from job_agent.engines.codex import build_prompt, facts_payload
from job_agent.engines.deterministic import DeterministicEngine
from job_agent.facts import seed_registry
from job_agent.models import Fact, JobInput
from job_agent.resume_profiles import (DEFAULT_EXCLUDED_PROJECTS, company_direction, evidence_report,
                                       excluded_projects, profile_for, project_pool, prompt_block, PROFILES)
from job_agent.util import PROJECT_ROOT

SYN = (PROJECT_ROOT / "templates" / "synthetic_master.tex").read_text(encoding="utf-8")


@pytest.fixture
def reg():
    piq = Fact(id="proj.projectx", kind="project", status="approved_master", source="test", text="ProjectX",
               fields={"name": "ProjectX", "url": "https://example.org/p", "date": "2026"}, items=["Python"])
    piq_b = Fact(id="proj.projectx.b1", kind="bullet", status="approved_master", source="test",
                 parent="proj.projectx", text="Built a **Python** pipeline agent with a registry and Linux jobs.")
    return seed_registry(SYN, [piq, piq_b], source="synthetic_master.tex")


def job(title="Backend Engineer", text="Python FastAPI role"):
    return JobInput(source="manual", source_id="t", employer="Synthcorp", title=title, country="US", jd_text=text)


# ---------------------------------------------------------------- role families -> profiles
@pytest.mark.parametrize("title,profile", [
    ("CAD Software Engineer", "cad_spatial"), ("Software Engineer, Spatial Computing", "cad_spatial"),
    ("AR/VR Engineer", "cad_spatial"), ("Creative Technologist", "creative_3d"), ("Three.js Developer", "creative_3d"),
    ("Design Engineer", "design_eng"), ("UX Engineer", "design_eng"), ("Backend Engineer", "swe_ai"),
    ("Applied AI Engineer", "swe_ai"), ("Software Engineer", "swe_ai"),
])
def test_titles_map_to_profiles(title, profile):
    assert profile_for(role_family(title)[0]).id == profile


@pytest.mark.parametrize("title", ["Physical Design Engineer", "ASIC Design Engineer", "Mechanical Design Engineer",
                                   "EDA CAD Engineer", "Civil CAD Technician", "PCB Design Engineer",
                                   "Structures Design Engineer I, Launch & Recovery (6751)",
                                   "Senior Structures Design Engineer, Launch & Recovery (6752)"])
def test_hardware_and_civil_design_titles_are_not_software_directions(title):
    assert role_family(title)[0] is None


# ---------------------------------------------------------------- project pool
def test_projectx_is_out_of_the_default_pool(reg):
    assert "proj.projectx" in DEFAULT_EXCLUDED_PROJECTS and "proj.projectx" in excluded_projects()
    assert "proj.projectx" in {p.id for p in reg.usable("project")}
    assert "proj.projectx" not in {p.id for p in project_pool(reg)}


def test_engines_never_see_or_return_an_excluded_project(reg):
    req = EngineRequest(job(), reg, "skill", [e.id for e in reg.usable("experience")],
                        excluded_projects=excluded_projects())
    assert "proj.projectx" not in {p.id for p in engine_pool(req)}
    assert "proj.projectx" not in {p["project_id"] for p in facts_payload(req)["projects"]}
    content = DeterministicEngine().generate(req)
    assert "proj.projectx" not in {p.project_id for p in content.projects}
    # the prompt asks for no more projects than the pool holds
    assert f"choose {project_count(req)} project_ids" in build_prompt(req)
    assert project_count(req) == min(3, len([p for p in engine_pool(req) if reg.children(p.id)]))


# ---------------------------------------------------------------- evidence: gaps are never claims
def test_unverified_topics_are_gaps_and_the_prompt_forbids_them(reg):
    cad = PROFILES["cad_spatial"]
    rep = evidence_report(cad, reg)
    assert rep["3D point-cloud preprocessing"] == []
    block = prompt_block(cad, reg)
    assert "do NOT mention" in block and "3D point-cloud preprocessing" in block
    assert "never claim CAD kernel development, computational geometry expertise" in block
    creative = prompt_block(PROFILES["creative_3d"], reg)
    assert "interactive 3D web development" in creative.split("do NOT mention", 1)[1]


def test_word_fragments_are_not_evidence(reg):
    # "registry" contains "gis", "Linux" contains "ux", both in the excluded ProjectX bullet and elsewhere
    assert evidence_report(PROFILES["creative_3d"], reg)["interaction design practice"] == []


def test_a_confirmed_fact_becomes_citable_evidence(reg):
    f = Fact(id="exp.x.b9", kind="bullet", status="user_confirmed", source="user", parent=None,
             text="Preprocessed **LiDAR** point clouds with Open3D for site models.")
    reg2 = seed_registry(SYN, [*[x for x in reg.all() if x.source == "test"], f], source="synthetic_master.tex")
    rep = evidence_report(PROFILES["cad_spatial"], reg2)
    assert rep["3D point-cloud preprocessing"] == ["exp.x.b9"]
    assert "cite only exp.x.b9" in prompt_block(PROFILES["cad_spatial"], reg2)


def test_profile_direction_reaches_the_engine_prompt(reg):
    req = EngineRequest(job("CAD Software Engineer"), reg, "skill", [], profile_note=prompt_block(
        PROFILES["cad_spatial"], reg))
    assert "RESUME DIRECTION" in build_prompt(req) and "CAD / Spatial Computing" in build_prompt(req)
    assert "RESUME DIRECTION" not in build_prompt(EngineRequest(job(), reg, "skill", []))


# ---------------------------------------------------------------- outreach direction
@pytest.mark.parametrize("text,expected", [
    ("Zoo builds CAD for hardware design: a geometry engine and parametric modeling via API.", "cad_spatial"),
    ("We render real-time 3D scenes in the browser with three.js and WebGL.", "creative_3d"),
    ("A visual editor and design tools for teams that live in Figma.", "design_eng"),
    ("We build AI agents for customer support with LLMs.", None),
    ("Our backend exports a CAD file once a month.", None),                 # one incidental mention is not enough
])
def test_company_direction(text, expected):
    assert company_direction(text) == expected


class _E:
    def __init__(self, family, sha, projects=(), job="j1"):
        self.family, self.pdf_hash, self.projects, self.job_id = family, sha, set(projects), job
        self.pdf_path, self.employer = __file__, ""


def test_design_direction_never_falls_back_to_an_swe_resume(monkeypatch):
    monkeypatch.setattr(L, "build_index", lambda repo: [_E("AI/Agent", "a"), _E("Backend", "b")])
    monkeypatch.setattr(L, "_pdf_names_other_employer", lambda p, e: False)
    assert R.pick_resume(None, "CAD/Spatial") is None
    assert R.pick_resume(None, "AI/Agent")["sha256"] == "a"


def test_resumes_with_an_excluded_project_are_not_attached(monkeypatch):
    monkeypatch.setattr(L, "build_index", lambda repo: [_E("AI/Agent", "old", ["proj.projectx"]),
                                                        _E("AI/Agent", "new", ["proj.fair-n-square"])])
    monkeypatch.setattr(L, "_pdf_names_other_employer", lambda p, e: False)
    assert R.pick_resume(None, "AI/Agent")["sha256"] == "new"


def test_validate_flags_a_resume_of_another_direction(monkeypatch):
    monkeypatch.setattr(L, "build_index", lambda repo: [_E("AI/Agent", "ai"), _E("CAD/Spatial", "cad"),
                                                        _E("Backend", "be", ["proj.projectx"])])
    assert O.resume_direction_problems(None, "CAD/Spatial", "cad") == []
    assert "AI/Agent resume" in O.resume_direction_problems(None, "CAD/Spatial", "ai")[0]
    assert O.resume_direction_problems(None, "AI/Agent", "ai") == []
    probs = O.resume_direction_problems(None, "Backend", "be")
    assert any("excluded" in p for p in probs)
    assert O.resume_direction_problems(None, "AI/Agent", "zzz")[0].startswith("the attached resume is not in")

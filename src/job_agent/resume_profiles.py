"""Resume profiles: one technical direction per resume, so a validated PDF can be reused across jobs (and outreach
emails) of the same direction instead of generating a new one each time.

A profile only ORDERS and FILTERS verified material: which projects come first, which are left out, which skill
categories lead, and what the engine is told to emphasize. It never adds a claim. Emphasis topics a profile wants
but the fact registry cannot support (e.g. point-cloud preprocessing before the user confirms a fact for it) are
reported as evidence gaps, never written.

Default project pool excludes ProjectX (user 2026-12-15); a profile may not re-add an excluded project either.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

DEFAULT_EXCLUDED_PROJECTS = ("proj.projectx",)


@dataclass(frozen=True)
class Profile:
    id: str
    label: str
    families: tuple[str, ...]                 # classifier role families that map to this profile
    skills_first: tuple[str, ...] = ()        # skill_category fact ids to lead with
    emphasis: tuple[str, ...] = ()            # what the engine should foreground, from verified facts only
    evidence_topics: dict[str, str] = field(default_factory=dict)   # topic -> regex a usable fact must match


PROFILES: dict[str, Profile] = {p.id: p for p in (
    Profile("swe_ai", "Software / AI Engineering",
            ("ai_product", "applied_ai", "ml_engineer", "fde", "solutions", "full_stack", "backend", "cloud_devops",
             "platform", "qa_sdet", "swe"),
            emphasis=("backend services, AI/agent systems and full-stack delivery from the verified experience and "
                      "projects",)),
    Profile("cad_spatial", "CAD / Spatial Computing", ("spatial_cad",),
            skills_first=("skills.programming-languages", "skills.backend-frontend"),
            emphasis=("the Bachelor of Landscape Architecture (spatial design training) and the M.S. in Computer "
                      "Science together; spatial/urban-planning data work at the planning institute; data "
                      "pipelines and validation; 3D point-cloud preprocessing ONLY if a cited fact states it",
                      "never claim CAD kernel development, computational geometry expertise, B-rep/NURBS, "
                      "GPU/graphics programming or any CAD product skill that no fact states"),
            evidence_topics={"3D point-cloud preprocessing": r"\b(point[- ]?clouds?|lidar|open3d|pdal|pcl)\b|\.(las|ply|pcd)\b",
                             "spatial / urban-planning data": r"\b(urban planning|spatial|gis|geospatial|planning research)\b"}),
    Profile("creative_3d", "Creative Technology / 3D", ("creative_tech",),
            skills_first=("skills.backend-frontend", "skills.programming-languages"),
            emphasis=("the M.F.A. in Interaction Design together with the M.S. in Computer Science; interactive web "
                      "front ends; interactive 3D web development ONLY if a cited fact states it",
                      "never claim shader/GPU programming, game-engine or rendering-engine work, or 3D tools "
                      "(three.js, WebGL, Unity, Blender) that no fact states"),
            evidence_topics={"interactive 3D web development": r"\b(three\.?js|webgl|react[- ]three|r3f|babylon(\.js)?|3d web|"
                                                                r"interactive 3d)\b",
                             "interaction design practice": r"\b(interaction design|prototyp\w*|user research|ux)\b"}),
    Profile("design_eng", "Design Engineering", ("design_eng",),
            skills_first=("skills.backend-frontend", "skills.programming-languages"),
            emphasis=("the M.F.A. in Interaction Design and the Bachelor of Landscape Architecture as design "
                      "training, with the M.S. in Computer Science; front-end and full-stack delivery, prototyping "
                      "and user-facing product work from verified projects",
                      "never claim design-system ownership, visual-design tools or user research that no fact "
                      "states"),
            evidence_topics={"front-end / UI engineering": r"\b(react|typescript|front[- ]?end|ui|javascript|next\.js)\b",
                             "prototyping / interaction design": r"\b(prototyp\w*|interaction design|ux|user[- ]facing)\b"}),
)}
FAMILY_TO_PROFILE = {fam: p.id for p in PROFILES.values() for fam in p.families}
LIBRARY_LABEL = {"cad_spatial": "CAD/Spatial", "creative_3d": "Creative Tech/3D", "design_eng": "Design Engineering"}


def profile_for(family: str | None) -> Profile:
    return PROFILES[FAMILY_TO_PROFILE.get(family or "", "swe_ai")]


def excluded_projects(cfg=None) -> tuple[str, ...]:
    extra = tuple(getattr(getattr(cfg, "resume", None), "excluded_projects", None) or ())
    return tuple(dict.fromkeys(DEFAULT_EXCLUDED_PROJECTS + extra))


def project_pool(reg, cfg=None) -> list:
    """Usable project facts minus the excluded ones (the default pool for every profile)."""
    ex = set(excluded_projects(cfg))
    return [p for p in reg.usable("project") if p.id not in ex]


def evidence_report(profile: Profile, reg, cfg=None) -> dict[str, list[str]]:
    """topic -> fact ids (approved_master / user_confirmed, not disputed, not excluded) that support it.
    An empty list is an evidence gap: the topic must not appear on the resume."""
    ex = set(excluded_projects(cfg))
    facts = [f for f in reg.usable() if f.id not in ex and (f.parent or "") not in ex]
    out = {}
    for topic, rx in profile.evidence_topics.items():
        r = re.compile(rx, re.I)
        out[topic] = [f.id for f in facts if r.search(" ".join(str(x) for x in (f.text, *(f.items or ()))))]
    return out


def prompt_block(profile: Profile, reg, cfg=None) -> str:
    """Instructions for the engine: direction, emphasis, and the topics it must NOT mention (no evidence)."""
    rep = evidence_report(profile, reg, cfg)
    gaps = [t for t, ids in rep.items() if not ids]
    lines = [f"Resume direction: {profile.label}.",
             *[f"- Emphasize (verified facts only): {e}" for e in profile.emphasis]]
    for t, ids in rep.items():
        if ids:
            lines.append(f"- Evidence for '{t}': cite only {', '.join(ids[:8])}")
    if gaps:
        lines.append("- NO verified evidence, so do NOT mention: " + "; ".join(gaps))
    return "\n".join(lines)


# ---------------------------------------------------------------- outreach: the company's technical direction
# Read from the company's OWN text (post, description). It only chooses which resume direction is attached; it is
# never written into the email as the candidate's experience.
DIRECTION_RX = {
    "cad_spatial": re.compile(r"\b(cad|computer[- ]aided design|spatial computing|point clouds?|lidar|bim|"
                              r"digital twins?|geometry (engine|kernel)|3d model(l)?ing|parametric|"
                              r"mechanical (design|engineering) (software|tools?)|hardware design tools?)\b", re.I),
    "creative_3d": re.compile(r"\b(three\.?js|webgl|3d (web|graphics|engine|rendering|scenes?)|real[- ]?time 3d|"
                              r"creative (tools?|technology|coding)|generative art|game engines?|rendering engines?|"
                              r"(ar|vr|xr) experiences?)\b", re.I),
    "design_eng": re.compile(r"\b(design tools?|design engineer(ing)?|prototyping tools?|figma|ux engineering|"
                             r"design systems?|no[- ]code (builder|editor)|visual editor)\b", re.I),
}
DIRECTION_MIN_HITS = 2


def company_direction(text: str) -> str | None:
    """The design-adjacent profile a company's own text points to (>= 2 distinct hits), else None (SWE/AI)."""
    best, n = None, 0
    for pid, rx in DIRECTION_RX.items():
        k = len({m.group(0).lower() for m in rx.finditer(text or "")})
        if k > n:
            best, n = pid, k
    return best if n >= DIRECTION_MIN_HITS else None


def library_label(profile_id: str | None) -> str | None:
    return LIBRARY_LABEL.get(profile_id or "")

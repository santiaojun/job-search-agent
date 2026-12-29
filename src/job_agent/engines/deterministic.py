"""Deterministic engine: selects and orders approved facts by JD keyword overlap.

It is the mock engine for tests and the offline fallback. It never rewrites wording, so every bullet is an
approved fact verbatim, and untrusted JD text can only influence *ordering*, never content.
"""
from __future__ import annotations

import re

from job_agent.engines.base import EngineRequest, project_pool
from job_agent.facts import plain_of
from job_agent.models import Bullet, ExperienceBlock, ProjectBlock, ResumeContent, SkillLine
from job_agent.validate.content import tech_terms

_WORD = re.compile(r"[a-z][a-z0-9+#.]{2,}")
_STOP = set("the and for with you our are will this that from have your team work build using who about into "
            "years experience role new grad".split())


def _words(text: str) -> set[str]:
    return {w.strip(".") for w in _WORD.findall(text.lower())} - _STOP


class DeterministicEngine:
    name = "deterministic"

    def version(self) -> str:
        return "1"

    def generate(self, req: EngineRequest) -> ResumeContent:
        reg, jd = req.registry, req.job.jd_text
        jd_words, jd_tech = _words(jd), tech_terms(jd)

        def score(text: str, items: list[str] = ()) -> float:
            t = text + " " + " ".join(items)
            return 3 * len(tech_terms(t) & jd_tech) + len(_words(t) & jd_words) * 0.25

        # Skills keep master order: reordering changes line wrapping and the master has almost no vertical slack.
        skills = [SkillLine(category=cat.text, items=list(cat.items)) for cat in reg.skill_categories()]

        experience = []
        for eid in req.experience_ids:
            bullets = [Bullet(text=b.text, fact_ids=[b.id]) for b in reg.children(eid) if b.kind == "bullet"]
            experience.append(ExperienceBlock(entry_id=eid, bullets=bullets))

        projects = []
        pool = project_pool(req)
        master_order = {f.id: k for k, f in enumerate(pool)}
        for p in pool:
            bullets = [b for b in reg.children(p.id) if b.kind == "bullet"]
            if not bullets:
                continue
            s = score(p.text + " " + " ".join(plain_of(b) for b in bullets), p.items)
            projects.append((s, master_order[p.id], p, bullets))
        projects.sort(key=lambda x: (-x[0], x[1]))
        blocks = []
        for _, _, p, bullets in projects[: req.max_projects]:
            stack_hits = [i for i in p.items if i.lower() in jd_tech]
            blocks.append(ProjectBlock(project_id=p.id, stack=stack_hits + [i for i in p.items if i not in stack_hits],
                                       bullets=[Bullet(text=b.text, fact_ids=[b.id]) for b in bullets]))
        supported = {i.lower() for i in reg.verified_skill_items()}
        unsupported = sorted(t for t in jd_tech if t not in supported)
        return ResumeContent(skills=skills, experience=experience, projects=blocks,
                             unsupported_requirements=unsupported, notes="deterministic selection; wording verbatim")

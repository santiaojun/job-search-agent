"""Resume engine interface. Engines only return ResumeContent; they never write files or TeX."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from job_agent.facts import FactRegistry
from job_agent.models import JobInput, ResumeContent


class EngineError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass
class EngineRequest:
    job: JobInput
    registry: FactRegistry
    skill_md: str
    experience_ids: list[str]
    max_projects: int = 3
    feedback: list[str] = field(default_factory=list)   # validator messages from a previous attempt
    profile_note: str = ""                               # resume_profiles.prompt_block: direction + evidence gaps
    excluded_projects: tuple[str, ...] = ()             # never offered or accepted (default pool, user 2026-12-15)


def project_pool(req: "EngineRequest") -> list:
    """Usable project facts offered to an engine: the registry's usable projects minus the excluded ones."""
    return [p for p in req.registry.usable("project") if p.id not in set(req.excluded_projects)]


def project_count(req: "EngineRequest") -> int:
    return min(req.max_projects, len([p for p in project_pool(req) if req.registry.children(p.id)]))


class ResumeEngine(Protocol):
    name: str

    def version(self) -> str: ...

    def generate(self, req: EngineRequest) -> ResumeContent: ...

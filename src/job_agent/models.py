"""Pydantic models shared across stages."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

CONTENT_SCHEMA_VERSION = "resume-content/1"


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ----------------------------------------------------------------- facts
FactStatus = Literal["approved_master", "user_confirmed", "candidate", "rejected"]
USABLE_STATUSES: frozenset[str] = frozenset({"approved_master", "user_confirmed"})


class Fact(_M):
    id: str
    kind: Literal["experience", "project", "bullet", "skill_category", "education", "candidate_project", "claim"]
    status: FactStatus
    source: str
    parent: str | None = None
    text: str = ""                     # plain text (unicode, **bold** markup for bullets)
    latex: str = ""                    # original LaTeX for approved_master facts
    fields: dict[str, str] = Field(default_factory=dict)
    items: list[str] = Field(default_factory=list)   # skills / stack items
    numbers: list[str] = Field(default_factory=list)
    notes: str = ""

    @property
    def usable(self) -> bool:
        return self.status in USABLE_STATUSES


# ------------------------------------------------- engine output (resume)
class Bullet(_M):
    text: str = Field(min_length=10, max_length=340)
    fact_ids: list[str] = Field(min_length=1)


class SkillLine(_M):
    category: str
    items: list[str] = Field(min_length=1)


class ExperienceBlock(_M):
    entry_id: str
    bullets: list[Bullet] = Field(min_length=1, max_length=5)


class ProjectBlock(_M):
    project_id: str
    stack: list[str] = Field(min_length=1, max_length=8)
    bullets: list[Bullet] = Field(min_length=1, max_length=5)


class ResumeContent(_M):
    skills: list[SkillLine]
    experience: list[ExperienceBlock]
    projects: list[ProjectBlock] = Field(min_length=1, max_length=4)
    unsupported_requirements: list[str] = Field(default_factory=list)
    notes: str = ""


# ------------------------------------------------------------------ jobs
class JobInput(_M):
    source: str
    source_id: str | None = None
    employer: str
    title: str
    country: str
    location: str = ""
    requisition_id: str | None = None
    source_url: str | None = None
    jd_text: str
    # Phase 2 (all optional so Phase 1 fixtures stay valid)
    apply_url: str | None = None          # official apply URL if different from the listing URL
    posted_at: str | None = None          # ISO-8601; None => first_seen is used and flagged
    remote_type: str | None = None        # remote | hybrid | onsite | None
    listing_status: str | None = None     # "closed" if the source marks it closed/filled/expired
    # Timestamp provenance (freshness.py). posted_at is set ONLY for a stated original publication time.
    posted_confidence: Literal["high", "medium", "low"] | None = None
    posted_source: str | None = None      # e.g. "greenhouse:first_published", "manual"
    aggregator_listed_at: str | None = None   # when an aggregator/list added the row (lower bound on age)
    source_updated_at: str | None = None  # a source's "updated" stamp; never used as a publication time
    # notes about the listing itself, shown with the job (e.g. "possibly_reposted: ..."); never a status change
    listing_flags: list[str] = Field(default_factory=list)


# -------------------------------------------------------------- results
class Issue(_M):
    code: str
    message: str
    severity: Literal["error", "warning"] = "error"


class ValidationReport(_M):
    ok: bool
    issues: list[Issue] = Field(default_factory=list)
    metrics: dict[str, float | int | str] = Field(default_factory=dict)

    @classmethod
    def from_issues(cls, issues: list[Issue], **metrics) -> "ValidationReport":
        return cls(ok=not any(i.severity == "error" for i in issues), issues=issues, metrics=metrics)

    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]


ArtifactStatus = Literal["PDF_VALIDATED", "TEX_READY_MANUAL", "BLOCKED"]

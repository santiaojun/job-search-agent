"""Fact registry. Facts parsed from the user-approved master are `approved_master`; everything else
(candidate projects, tailored-variant bullets, GitHub evidence) stays `candidate` until the user confirms."""
from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from job_agent.models import Fact
from job_agent.render.latex import ParsedTemplate, latex_to_markup, latex_to_plain, norm_ws, parse_template
from job_agent.util import sha256_json, sha256_text

NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")


def slug(text: str) -> str:
    plain = latex_to_plain(text) if "\\" in text else text
    s = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")
    return s[:40] or "x"


def numbers_in(text: str) -> list[str]:
    return sorted({n.replace(",", "") for n in NUMBER_RE.findall(text)})


class FactFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = 1
    template_sha256: str
    facts: list[Fact] = Field(default_factory=list)


DISPUTED_FILE = "disputed_facts.yaml"     # next to facts.yaml: {fact_id: reason}; excluded until resolved


class FactRegistry:
    def __init__(self, facts: list[Fact], template_sha256: str = "", disputed: dict[str, str] | None = None):
        self.template_sha256 = template_sha256
        # facts the user put on hold (claims the evidence does not support): kept on record, never used for
        # resumes or application answers until the user resolves them
        self.disputed: dict[str, str] = dict(disputed or {})
        self._by_id: dict[str, Fact] = {}
        for f in facts:
            if f.id in self._by_id:
                raise ValueError(f"duplicate fact id {f.id}")
            self._by_id[f.id] = f

    # -- access
    def get(self, fid: str) -> Fact | None:
        return self._by_id.get(fid)

    def all(self) -> list[Fact]:
        return list(self._by_id.values())

    def usable(self, kind: str | None = None) -> list[Fact]:
        return [f for f in self._by_id.values() if f.usable and f.id not in self.disputed
                and (kind is None or f.kind == kind)]

    def children(self, parent: str) -> list[Fact]:
        return [f for f in self._by_id.values() if f.parent == parent and f.usable and f.id not in self.disputed]

    def skill_categories(self) -> list[Fact]:
        return self.usable("skill_category")

    def verified_skill_items(self) -> set[str]:
        out: set[str] = set()
        for f in self.usable("skill_category") + self.usable("project"):
            out.update(f.items)
        return out

    def digest(self) -> str:
        return sha256_json([f.model_dump() for f in sorted(self._by_id.values(), key=lambda x: x.id)])

    # -- io
    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = FactFile(template_sha256=self.template_sha256, facts=self.all()).model_dump(mode="json")
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "FactRegistry":
        data = FactFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        dp = path.parent / DISPUTED_FILE
        disputed = {}
        if dp.is_file():
            raw = yaml.safe_load(dp.read_text(encoding="utf-8")) or {}
            disputed = {str(k): str(v) for k, v in (raw.get("disputed") or {}).items()}
        return cls(data.facts, data.template_sha256, disputed)


def facts_from_template(tpl: ParsedTemplate, source: str = "master.tex") -> list[Fact]:
    facts: list[Fact] = []
    for cat_latex, items in tpl.skills:
        facts.append(Fact(id=f"skills.{slug(cat_latex)}", kind="skill_category", status="approved_master",
                          source=source, latex=cat_latex, text=latex_to_plain(cat_latex),
                          items=[latex_to_plain(i) for i in items]))
    for e in tpl.experience:
        eid = f"exp.{slug(e.args[0])}"
        facts.append(Fact(id=eid, kind="experience", status="approved_master", source=source,
                          text=latex_to_plain(e.args[0]),
                          fields={"name": e.args[0], "location": e.args[1], "role": e.args[2], "dates": e.args[3]}))
        for k, b in enumerate(e.bullets_latex, 1):
            mk = latex_to_markup(b)
            facts.append(Fact(id=f"{eid}.b{k}", kind="bullet", status="approved_master", source=source, parent=eid,
                              latex=b, text=mk, numbers=numbers_in(mk)))
    for p in tpl.projects:
        name_plain = latex_to_plain(p.args[0])
        pid = f"proj.{slug(name_plain.split(' – ')[0])}"
        stack = [latex_to_plain(x).strip() for x in p.args[3].split(",") if x.strip()]
        facts.append(Fact(id=pid, kind="project", status="approved_master", source=source, text=name_plain,
                          fields={"name": p.args[0], "url": p.args[1], "date": p.args[2]}, items=stack))
        for k, b in enumerate(p.bullets_latex, 1):
            mk = latex_to_markup(b)
            facts.append(Fact(id=f"{pid}.b{k}", kind="bullet", status="approved_master", source=source, parent=pid,
                              latex=b, text=mk, numbers=numbers_in(mk)))
    return facts


def seed_registry(template_text: str, candidates: list[Fact] | None = None,
                  source: str = "master.tex") -> FactRegistry:
    tpl = parse_template(template_text)
    facts = facts_from_template(tpl, source)
    facts.extend(candidates or [])
    return FactRegistry(facts, sha256_text(template_text))


def merge_preserving_user_edits(new: FactRegistry, old: FactRegistry | None) -> FactRegistry:
    """Re-seeding keeps user_confirmed/rejected decisions and user-added facts."""
    if old is None:
        return new
    merged = {f.id: f for f in new.all()}
    for f in old.all():
        if f.status in ("user_confirmed", "rejected") or f.id not in merged:
            merged[f.id] = f
    return FactRegistry(list(merged.values()), new.template_sha256)


def plain_of(fact: Fact) -> str:
    return norm_ws(fact.text.replace("**", ""))

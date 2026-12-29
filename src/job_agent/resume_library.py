"""Resume library: validated resumes indexed by role family, reused before a new one is generated.

The index is the existing ``artifacts`` table (content hash, template / facts / skill hashes, engine, validation),
joined with each job's classification. Nothing is copied: a reused resume is a new ``artifacts`` row for the new
job that points at the SAME PDF (same path, same SHA-256), so many applications share one file and the storage
cleanup sees every reference.

Reuse score (0-1), deterministic, no model call:
    0.50 x skills coverage   JD technologies the resume shows / JD technologies the candidate can show at all
    0.20 x role family       same library family 1.0, related 0.5, else 0
    0.10 x seniority         same experience bucket 1.0, else 0.6
    0.20 x project evidence  overlap of the projects the new job's fit uses with the projects on the resume
>= reuse_threshold (0.90): reused as is.  >= edit_threshold (0.75): reported as "targeted edit" (a fresh, tailored
resume is generated).  Similarity alone is not proof: a reuse also needs the same template and facts versions,
a PDF_VALIDATED artifact whose bytes still match, every cited fact still usable, and no other employer's name in
the PDF. High-priority tiers (``deep_tiers``, default P0) are always tailored fresh.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from job_agent.config import AppConfig
from job_agent.validate.content import tech_terms

LIBRARY_FAMILIES = {
    "ai_product": "AI/Agent", "applied_ai": "AI/Agent", "ml_engineer": "ML", "fde": "FDE/Solutions",
    "solutions": "FDE/Solutions", "full_stack": "Full Stack", "backend": "Backend", "cloud_devops": "Cloud/Infra",
    "platform": "Cloud/Infra", "swe": "General SWE", "qa_sdet": "General SWE",
    # design-adjacent directions (resume_profiles): never related to the SWE families, so no cross-direction reuse
    "spatial_cad": "CAD/Spatial", "creative_tech": "Creative Tech/3D", "design_eng": "Design Engineering",
}
DESIGN_DIRECTIONS = {"CAD/Spatial", "Creative Tech/3D", "Design Engineering"}
RELATED = [{"AI/Agent", "ML"}, {"Backend", "Full Stack", "General SWE"}, {"Backend", "Cloud/Infra"},
           {"FDE/Solutions", "Full Stack"}, {"Data Engineer", "Backend"}, {"AI/Agent", "Backend"}]
DATA_ENG_RX = re.compile(r"\bdata (platform )?engineer", re.I)


def library_family(classifier_family: str | None, title: str = "") -> str:
    if DATA_ENG_RX.search(title or ""):
        return "Data Engineer"
    return LIBRARY_FAMILIES.get(classifier_family or "", "General SWE")


def _family_score(a: str, b: str) -> float:
    if a == b:
        return 1.0
    return 0.5 if any({a, b} <= g for g in RELATED) else 0.0


@dataclass
class LibraryEntry:
    artifact_id: int
    job_id: str
    family: str
    experience: str
    tier: str | None
    employer: str
    pdf_path: str
    pdf_hash: str
    template_hash: str | None
    facts_hash: str | None
    terms: set[str] = field(default_factory=set)
    projects: set[str] = field(default_factory=set)
    shared_by: list[str] = field(default_factory=list)
    engine: str = ""                # engine of the ORIGINAL artifact (a reuse row inherits its source's)


@dataclass
class ReuseDecision:
    action: str                     # reuse | targeted_edit | generate | keep
    score: float = 0.0
    source: LibraryEntry | None = None
    components: dict = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)


def _classification(row) -> dict:
    try:
        return (json.loads(row["evidence_json"] or "{}").get("classification") or {})
    except (ValueError, TypeError, KeyError, IndexError):
        return {}


def _content(pdf: Path) -> dict:
    try:
        return json.loads((pdf.parent / "content.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _resume_terms(content: dict) -> tuple[set[str], set[str]]:
    words = []
    for s in content.get("skills") or []:
        words += [str(x) for x in s.get("items") or []]
    for p in content.get("projects") or []:
        words += [str(x) for x in p.get("stack") or []] + [str(b) for b in p.get("bullets") or []]
    for e in content.get("experience") or []:
        words += [str(b) for b in e.get("bullets") or []]
    return tech_terms(" ".join(words)), {p.get("project_id") for p in content.get("projects") or []
                                         if p.get("project_id")}


def build_index(repo) -> list[LibraryEntry]:
    """Every PDF_VALIDATED artifact, newest first, one entry per distinct PDF content."""
    rows = repo.conn.execute(
        "SELECT a.*, j.title, j.employer, j.tier, j.evidence_json FROM artifacts a JOIN jobs j ON j.id=a.job_id "
        "WHERE a.validation_status='PDF_VALIDATED' AND a.pdf_path IS NOT NULL ORDER BY a.id DESC").fetchall()
    by_hash: dict[str, LibraryEntry] = {}
    for r in rows:
        c = _classification(r)
        h = r["pdf_hash"]
        if h in by_hash:
            by_hash[h].shared_by.append(r["job_id"])
            if (r["engine"] or "") != "library-reuse":
                by_hash[h].engine = r["engine"] or ""      # rows are newest first: ends at the original's engine
            continue
        terms, projects = _resume_terms(_content(Path(r["pdf_path"])))
        by_hash[h] = LibraryEntry(r["id"], r["job_id"], library_family(c.get("family"), r["title"]),
                                  c.get("experience") or "unknown", r["tier"], r["employer"], r["pdf_path"], h,
                                  r["template_hash"], r["facts_hash"], terms, projects, [r["job_id"]],
                                  "" if r["engine"] == "library-reuse" else (r["engine"] or ""))
    return list(by_hash.values())


def score(entry: LibraryEntry, jd_terms: set[str], achievable: set[str], family: str, experience: str,
          fit_projects: set[str]) -> tuple[float, dict]:
    target = jd_terms & achievable if achievable else jd_terms
    cov = (len(target & entry.terms) / len(target)) if target else 0.5
    fam = _family_score(entry.family, family)
    sen = 1.0 if entry.experience == experience else 0.6
    proj = (len(fit_projects & entry.projects) / len(fit_projects)) if fit_projects else (0.5 if entry.projects
                                                                                           else 0.0)
    total = round(0.5 * cov + 0.2 * fam + 0.1 * sen + 0.2 * proj, 3)
    return total, {"skills_coverage": round(cov, 3), "role_family": fam, "seniority": sen,
                   "project_evidence": round(proj, 3), "covered": sorted(target & entry.terms),
                   "missing": sorted(target - entry.terms)}


def _pdf_names_other_employer(pdf: Path, employer: str) -> bool:
    if not employer or len(employer) < 3:
        return False
    try:
        import fitz                                     # pymupdf
        with fitz.open(str(pdf)) as doc:
            text = " ".join(p.get_text() for p in doc)
    except Exception:                                    # noqa: BLE001 - unreadable: treat as unsafe
        return True
    return re.search(r"\b" + re.escape(employer) + r"\b", text, re.I) is not None


def decide(cfg: AppConfig, repo, job_id: str, reg=None, current_hashes: dict | None = None) -> ReuseDecision:
    """Reuse, targeted edit, or generate - with the reasons. Never reuses on doubt."""
    from job_agent.jobstore import JobStore
    from job_agent.util import sha256_file
    lib = cfg.resume_library
    if not lib.enabled:
        return ReuseDecision("generate", reasons=["resume library disabled"])
    row = JobStore(repo).get(job_id)
    if row is None:
        return ReuseDecision("generate", reasons=["unknown job"])
    if repo.conn.execute("SELECT 1 FROM artifacts WHERE job_id=? AND validation_status='PDF_VALIDATED'",
                         (job_id,)).fetchone():
        return ReuseDecision("keep", reasons=["this job already has its own validated resume; it is never replaced "
                                              "silently"])
    c = _classification(row)
    fam = library_family(c.get("family"), row["title"])
    exp = c.get("experience") or "unknown"
    jd = tech_terms((row["jd_text"] or "") + " " + row["title"])
    achievable: set[str] = set()
    if reg is not None:
        for f in reg.usable("skill_category") + reg.usable("project"):
            achievable |= {i.lower() for i in f.items}
    try:
        fit = json.loads(row["evidence_json"] or "{}").get("fit") or {}
        fit_projects = {x for x in (fit.get("technical") or {}).get("fact_ids") or [] if str(x).startswith("proj")}
    except ValueError:
        fit_projects = set()
    best: tuple[float, LibraryEntry | None, dict] = (0.0, None, {})
    for e in build_index(repo):
        if e.job_id == job_id or job_id in e.shared_by:
            continue
        s, comp = score(e, jd, achievable, fam, exp, fit_projects)
        if s > best[0]:
            best = (s, e, comp)
    s, e, comp = best
    if e is None:
        return ReuseDecision("generate", reasons=["no validated resume in the library yet"])
    reasons = [f"best match: {e.family} resume of job {e.job_id} (score {s:.2f})"]
    action = "reuse" if s >= lib.reuse_threshold else ("targeted_edit" if s >= lib.edit_threshold else "generate")
    if action == "reuse":
        problems = []
        if row["tier"] in lib.deep_tiers:
            problems.append(f"tier {row['tier']} is high priority: tailored fresh")
        p = Path(e.pdf_path)
        if not p.is_file() or sha256_file(p) != e.pdf_hash:
            problems.append("library PDF missing or changed on disk")
        if current_hashes:
            if current_hashes.get("template") and e.template_hash != current_hashes["template"]:
                problems.append("built from an older template version")
            if current_hashes.get("facts") and e.facts_hash != current_hashes["facts"]:
                problems.append("built from an older facts version")
            want = current_hashes.get("engine")
            if want and e.engine and e.engine.split("@")[0] != want:
                problems.append(f"built by the {e.engine.split('@')[0]} engine, this run uses {want}")
        if row["employer"] and e.employer and row["employer"].lower() != e.employer.lower() and p.is_file() \
                and _pdf_names_other_employer(p, e.employer):
            problems.append(f"the PDF names another employer ({e.employer})")
        if not problems:
            try:
                from job_agent.package import check_pdf_facts
                check_pdf_facts(cfg, p)
            except Exception as exc:                     # noqa: BLE001
                problems.append(f"cited facts no longer usable ({type(exc).__name__})")
        from job_agent.resume_profiles import excluded_projects
        if e.projects & set(excluded_projects(cfg)):
            problems.append("contains a project excluded from the default pool: "
                            + ", ".join(sorted(e.projects & set(excluded_projects(cfg)))))
        if (e.family in DESIGN_DIRECTIONS or fam in DESIGN_DIRECTIONS) and e.family != fam:
            problems.append(f"different resume direction ({e.family} vs {fam})")
        if problems:
            action = "generate"
            reasons += problems
    return ReuseDecision(action, s, e, comp, reasons)


def apply_reuse(repo, job_id: str, d: ReuseDecision) -> int:
    """Bind the new job to the library PDF: a new artifacts row with the same path and hash (no copy)."""
    if d.action != "reuse" or d.source is None:
        raise ValueError("only a 'reuse' decision can be applied")
    src = repo.conn.execute("SELECT * FROM artifacts WHERE id=?", (d.source.artifact_id,)).fetchone()
    row = repo.conn.execute("SELECT MAX(version) FROM artifacts WHERE job_id=?", (job_id,)).fetchone()
    version = (row[0] or 0) + 1
    from datetime import datetime, timezone
    cols = {"job_id": job_id, "version": version, "cache_key": f"reuse:{src['id']}:{src['pdf_hash'][:16]}",
            "template_hash": src["template_hash"], "facts_hash": src["facts_hash"], "skill_hash": src["skill_hash"],
            "jd_hash": src["jd_hash"], "engine": "library-reuse", "engine_version": f"from:{src['job_id']}",
            "backend": src["backend"], "tex_path": src["tex_path"], "pdf_path": src["pdf_path"],
            "tex_hash": src["tex_hash"], "pdf_hash": src["pdf_hash"], "page_count": src["page_count"],
            "validation_status": "PDF_VALIDATED", "created_at": datetime.now(timezone.utc).isoformat()}
    with repo.tx():
        cur = repo.conn.execute(f"INSERT INTO artifacts({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                list(cols.values()))
        repo.event("resume_reuse", "applied", job_id=job_id,
                   message=f"pdf {src['pdf_hash'][:16]} from {src['job_id']} score {d.score:.2f}")
    return cur.lastrowid

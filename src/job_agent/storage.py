"""Storage: keep project data on the project drive (F:), watch the system drive (C:), and plan safe cleanups.

* ``apply_process_env`` - TEMP/TMP, pip cache and (for future installs) Playwright browsers point to F: for this
  process and its children (Chrome, Codex, pdflatex). System-wide Windows settings are never changed.
* ``disk_guard`` - warns when C: has less than ``storage.warn_c_free_gb`` free and pauses non-essential work
  that would write to C: (``StoragePaused``).
* ``usage_report`` - sizes by artifact type, inside and outside the project.
* ``cleanup_plan`` / ``apply_cleanup`` - retention rules with protected artifacts. A plan is always shown first;
  nothing is deleted without ``cleanup --apply --yes``. Never touched: the database, profile/ (facts, answers,
  answer memory, credentials), baseline resumes, resume source (``.tex``/``content.json``), manifests,
  review/submission evidence, browser profiles, and anything referenced by an active tab, a pending or uncertain
  application, or an open OA/interview process.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from job_agent.config import AppConfig

GB = 1024 ** 3
LATEX_TEMP = (".aux", ".out", ".fls", ".fdb_latexmk", ".synctex.gz", ".toc", ".xdv")
PENDING_SKIP = {"SUBMITTED", "CONFIRMED", "WITHDRAWN", "CLOSED", "FAILED", "REJECTED"}
INTERVIEW_KINDS = ("oa", "assessment", "interview", "invitation", "OA_INVITE", "INTERVIEW_INVITE")


class StoragePaused(RuntimeError):
    """Not enough free space on the system drive for a non-essential operation."""


# ------------------------------------------------------------------ environment
def apply_process_env(cfg: AppConfig, env: dict | None = None) -> dict:
    """Point temp/cache locations of this process (and its children) at the project drive. Returns the changes.
    PLAYWRIGHT_BROWSERS_PATH is set only when that folder already holds browsers, so the existing working
    installation keeps being used until a browser is (re)installed there on purpose."""
    env = os.environ if env is None else env
    s = cfg.storage
    changed = {}
    tmp = cfg.path(s.temp_dir)
    root = cfg.root.resolve()
    if tmp.resolve() == root or root in tmp.resolve().parents:
        return changed                                  # never inside the repository (Codex workdir isolation)
    try:
        tmp.mkdir(parents=True, exist_ok=True)
        for k in ("TEMP", "TMP", "TMPDIR"):
            if env.get(k) != str(tmp):
                env[k] = str(tmp)
                changed[k] = str(tmp)
    except OSError:
        pass
    if s.pip_cache_dir and not env.get("PIP_CACHE_DIR"):
        env["PIP_CACHE_DIR"] = s.pip_cache_dir
        changed["PIP_CACHE_DIR"] = s.pip_cache_dir
    pw = Path(s.playwright_browsers_path) if s.playwright_browsers_path else None
    if pw is not None and not env.get("PLAYWRIGHT_BROWSERS_PATH") and pw.is_dir() and any(pw.iterdir()):
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(pw)
        changed["PLAYWRIGHT_BROWSERS_PATH"] = str(pw)
    try:
        import tempfile
        tempfile.tempdir = None                         # re-read TEMP on next use
    except Exception:                                    # noqa: BLE001
        pass
    return changed


# ------------------------------------------------------------------ disk space
def free_gb(path: str | Path) -> float | None:
    try:
        return shutil.disk_usage(str(path)).free / GB
    except OSError:
        return None


def system_drive() -> str:
    return (os.environ.get("SystemDrive") or "C:") + "\\" if os.name == "nt" else "/"


def disk_guard(cfg: AppConfig, what: str, writes_to_system_drive: bool = False, essential: bool = True,
               log: Callable[[str], None] | None = None, probe: Callable[[str], float | None] | None = None) -> dict:
    """Check free space before a large operation. Warns below ``warn_c_free_gb`` on the system drive; raises
    StoragePaused for a non-essential operation that would write to the system drive while it is that low, or
    when the project drive has less than ``min_project_free_gb``."""
    probe = probe or free_gb
    s = cfg.storage
    c, f = probe(system_drive()), probe(str(cfg.root))
    out = {"system_free_gb": None if c is None else round(c, 1), "project_free_gb": None if f is None else round(f, 1)}
    if c is not None and c < s.warn_c_free_gb:
        msg = f"WARNING: {system_drive()} has only {c:.1f} GB free (warning below {s.warn_c_free_gb} GB) - {what}"
        (log or print)(msg)
        out["warning"] = msg
        if writes_to_system_drive and not essential:
            raise StoragePaused(f"{what}: paused, {system_drive()} has {c:.1f} GB free; free space or move the "
                                "operation to the project drive")
    if f is not None and f < s.min_project_free_gb:
        raise StoragePaused(f"{what}: paused, the project drive has only {f:.1f} GB free")
    return out


# ------------------------------------------------------------------ usage report
def dir_size(p: Path) -> int:
    total = 0
    if p.is_file():
        return p.stat().st_size
    for root, _dirs, files in os.walk(p, onerror=lambda e: None):
        for n in files:
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    return total


def _by_type(runs: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for root, _d, files in os.walk(runs, onerror=lambda e: None):
        for n in files:
            ext = "latex-temp" if n.endswith(LATEX_TEMP) else (Path(n).suffix.lower().lstrip(".") or "other")
            try:
                out[ext] = out.get(ext, 0) + os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    return dict(sorted(out.items(), key=lambda x: -x[1]))


def file_count(p: Path) -> int:
    if p.is_file():
        return 1
    return sum(len(files) for _r, _d, files in os.walk(p, onerror=lambda e: None))


def resume_stats(repo) -> dict:
    """How many resume PDFs were actually generated vs reused, per day (from the artifacts table)."""
    try:
        rows = repo.conn.execute("SELECT engine, substr(created_at,1,10) d FROM artifacts "
                                 "WHERE validation_status='PDF_VALIDATED'").fetchall()
    except Exception:                                    # noqa: BLE001
        return {}
    per: dict[str, dict] = {}
    for engine, d in rows:
        k = "reused" if engine == "library-reuse" else "generated"
        per.setdefault(d, {"generated": 0, "reused": 0})[k] += 1
    gen = sum(v["generated"] for v in per.values())
    reu = sum(v["reused"] for v in per.values())
    return {"resumes_bound_to_jobs": gen + reu, "pdfs_generated": gen, "reused": reu,
            "reuse_rate": round(reu / (gen + reu), 3) if gen + reu else 0.0, "per_day": dict(sorted(per.items()))}


def usage_report(cfg: AppConfig, repo=None) -> dict:
    root = cfg.root
    inside = {name: dir_size(cfg.path(rel)) for name, rel in (
        ("venv", ".venv"), ("runs", cfg.paths.runs), ("feed_cache", "data/feed_cache"), ("db_backups", "data/backups"),
        ("database", cfg.paths.db), ("browser_profiles", cfg.browser.profiles_dir), ("profile", "profile"),
        ("reports", "reports"), ("project_temp", cfg.storage.temp_dir), ("startup_outreach", "startup_outreach"))
        if cfg.path(rel).exists()}
    local = Path(os.environ.get("LOCALAPPDATA", "")) if os.name == "nt" else Path.home() / ".cache"
    outside = {}
    for name, p in (("pip_cache_system_drive", local / "pip" / "cache"),
                    ("playwright_browsers_system_drive", local / "ms-playwright"),
                    ("pip_cache_project_drive", Path(cfg.storage.pip_cache_dir or "")),
                    ("playwright_browsers_project_drive", Path(cfg.storage.playwright_browsers_path or ""))):
        if str(p) not in ("", ".") and p.exists():
            outside[name] = {"path": str(p), "bytes": dir_size(p)}
    pdfs: dict[str, list[str]] = {}
    runs = cfg.path(cfg.paths.runs)
    from job_agent.util import sha256_file
    for p in runs.rglob("*.pdf") if runs.is_dir() else []:
        try:
            pdfs.setdefault(sha256_file(p), []).append(str(p.relative_to(root)))
        except OSError:
            pass
    dup = {h: ps for h, ps in pdfs.items() if len(ps) > 1}
    return {"project_root": str(root), "disk": {"system_free_gb": _r(free_gb(system_drive())),
                                                "project_free_gb": _r(free_gb(root))},
            "inside_project_bytes": inside, "runs_by_type_bytes": _by_type(runs) if runs.is_dir() else {},
            "inside_project_files": {name: file_count(cfg.path(rel)) for name, rel in (
                ("runs", cfg.paths.runs), ("feed_cache", "data/feed_cache"), ("db_backups", "data/backups"),
                ("browser_profiles", cfg.browser.profiles_dir)) if cfg.path(rel).exists()},
            "resume_job_folders": sum(1 for _ in runs.glob("*/jobs/*/v*")) if runs.is_dir() else 0,
            "resumes": resume_stats(repo) if repo is not None else {},
            "outside_project": outside, "pdfs": {"files": sum(len(v) for v in pdfs.values()),
                                                 "unique": len(pdfs), "duplicate_groups": len(dup)}}


def _r(x):
    return None if x is None else round(x, 1)


def format_report(rep: dict) -> str:
    h = lambda b: f"{b / 1024 ** 2:,.1f} MB" if b < GB else f"{b / GB:,.2f} GB"     # noqa: E731
    L = [f"project: {rep['project_root']}",
         f"free: system drive {rep['disk']['system_free_gb']} GB, project drive {rep['disk']['project_free_gb']} GB",
         "inside the project:"]
    nf = rep.get("inside_project_files", {})
    L += [f"  {k:<18} {h(v):>10}" + (f"  {nf[k]:,} files" if k in nf else "")
          for k, v in sorted(rep["inside_project_bytes"].items(), key=lambda x: -x[1])]
    L.append("runs/ by file type:")
    L += [f"  {k:<18} {h(v)}" for k, v in list(rep["runs_by_type_bytes"].items())[:10]]
    L.append(f"resume PDFs: {rep['pdfs']['files']} files, {rep['pdfs']['unique']} unique contents, "
             f"{rep['pdfs']['duplicate_groups']} duplicate group(s); "
             f"{rep.get('resume_job_folders', 0)} per-job resume folder(s)")
    rs = rep.get("resumes") or {}
    if rs:
        L.append(f"resumes bound to jobs: {rs['resumes_bound_to_jobs']} = {rs['pdfs_generated']} PDFs generated + "
                 f"{rs['reused']} reused (reuse rate {rs['reuse_rate']:.0%})")
        L += [f"  {d}: generated {v['generated']}, reused {v['reused']}" for d, v in rs["per_day"].items()]
    if rep["outside_project"]:
        L.append("outside the project (not touched by cleanup):")
        L += [f"  {k:<34} {h(v['bytes'])}  {v['path']}" for k, v in rep["outside_project"].items()]
    return "\n".join(L)


# ------------------------------------------------------------------ retention / cleanup plan
@dataclass
class Item:
    path: str
    bytes: int
    kind: str
    reason: str


@dataclass
class Plan:
    delete: list[Item] = field(default_factory=list)
    protected: list[Item] = field(default_factory=list)
    generated_at: str = ""

    @property
    def total(self) -> int:
        return sum(i.bytes for i in self.delete)

    def as_dict(self) -> dict:
        by: dict[str, dict] = {}
        for i in self.delete:
            b = by.setdefault(i.kind, {"files": 0, "bytes": 0})
            b["files"] += 1
            b["bytes"] += i.bytes
        return {"generated_at": self.generated_at, "delete_files": len(self.delete), "delete_bytes": self.total,
                "by_kind": by, "protected_files": len(self.protected),
                "delete": [i.__dict__ for i in self.delete], "protected": [i.__dict__ for i in self.protected]}


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _mtime(p: Path) -> datetime:
    return datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)


def references(cfg: AppConfig, repo) -> dict[str, dict]:
    """PDF path (resolved, lower-case) -> why it is referenced: {job_id, status, keep_until, protected}."""
    from job_agent.package import ATTEMPT_FILE
    r = cfg.storage.retention
    now = datetime.now(timezone.utc)
    apps = {row["job_id"]: dict(row) for row in repo.conn.execute("SELECT * FROM applications")}
    interview = set()
    try:
        q = "SELECT DISTINCT job_id FROM mail_events WHERE job_id IS NOT NULL AND (%s)" % " OR ".join(
            "lower(kind) LIKE ?" for _ in INTERVIEW_KINDS)
        interview = {row[0] for row in repo.conn.execute(q, [f"%{k.lower()}%" for k in INTERVIEW_KINDS])}
    except Exception:                                    # noqa: BLE001 - no mail table yet
        pass
    out: dict[str, dict] = {}
    pk = cfg.path(cfg.paths.runs) / "packages"
    for man_p in pk.glob("*/manifest.json") if pk.is_dir() else []:
        try:
            man = json.loads(man_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        jid, pdf = man.get("job_id"), man.get("pdf_path")
        if not pdf:
            continue
        a = apps.get(jid) or {}
        st = a.get("status") or "PACKAGE_ONLY"
        info = {"job_id": jid, "status": st, "protected": None, "keep_until": None}
        if (man_p.parent / ATTEMPT_FILE).exists():
            info["protected"] = "review tab open or interrupted (attempt marker present)"
        elif jid in interview:
            info["protected"] = "OA / interview process (until it ends)"
        elif st == "SUBMISSION_UNKNOWN":
            info["protected"] = "uncertain submission"
        elif st not in PENDING_SKIP:
            info["protected"] = f"pending application ({st})"
        elif st in ("SUBMITTED", "CONFIRMED"):
            info["protected"] = "the exact version submitted to the employer (kept permanently)"
        else:                                            # withdrawn / rejected / closed / failed
            t = _parse(a.get("updated_at")) or now
            info["keep_until"] = (t + timedelta(days=r.rejected_days)).isoformat()
        key = str(Path(pdf).resolve()).lower()
        prev = out.get(key)
        # several applications may share one PDF: the strongest claim wins
        if prev is None or (info["protected"] and not prev["protected"]) or (
                not prev["protected"] and (info["keep_until"] or "") > (prev["keep_until"] or "")):
            out[key] = info
    # the latest validated resume of a job whose application is still open, even before a package exists
    try:
        rows = repo.conn.execute(
            "SELECT a.job_id, a.pdf_path FROM artifacts a WHERE a.validation_status='PDF_VALIDATED' AND a.version="
            "(SELECT MAX(b.version) FROM artifacts b WHERE b.job_id=a.job_id AND b.validation_status='PDF_VALIDATED')"
        ).fetchall()
    except Exception:                                    # noqa: BLE001
        rows = []
    # every resume version of a submitted / possibly submitted application or one in an OA / interview process:
    # an earlier review window may have uploaded an older version than the final package names
    try:
        every = repo.conn.execute("SELECT job_id, pdf_path FROM artifacts WHERE pdf_path IS NOT NULL").fetchall()
    except Exception:                                    # noqa: BLE001
        every = []
    for jid, pdf in every:
        st = (apps.get(jid) or {}).get("status")
        why = ("OA / interview process (until it ends)" if jid in interview else
               "a version possibly sent to the employer (submitted application; kept permanently)"
               if st in ("SUBMITTED", "CONFIRMED", "SUBMISSION_UNKNOWN") else None)
        key = str(Path(pdf).resolve()).lower()
        if why and not (out.get(key) or {}).get("protected"):
            out[key] = {"job_id": jid, "status": st, "protected": why, "keep_until": None}
    for jid, pdf in rows:
        st = (apps.get(jid) or {}).get("status")
        key = str(Path(pdf).resolve()).lower() if pdf else None
        if key and key not in out and st and st not in PENDING_SKIP:
            out[key] = {"job_id": jid, "status": st, "protected": f"latest resume of an open application ({st})",
                        "keep_until": None}
    return out


def base_resumes(cfg: AppConfig, repo) -> dict[str, str]:
    """The small reusable resume library: per role family, the newest ``base_resumes_per_family`` PDFs that the
    library could still reuse (current facts version, tailored engine, no excluded project). PDF key -> family."""
    n = cfg.storage.retention.base_resumes_per_family
    if n <= 0:
        return {}
    try:
        from job_agent.resume_library import build_index
        from job_agent.resume_profiles import excluded_projects
        idx = build_index(repo)
    except Exception:                                    # noqa: BLE001 - no artifacts table yet
        return {}
    row = repo.conn.execute("SELECT facts_hash FROM artifacts WHERE validation_status='PDF_VALIDATED' "
                            "AND facts_hash IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    current = row[0] if row else None
    excl = set(excluded_projects(cfg))
    out: dict[str, str] = {}
    per: dict[str, int] = {}
    for e in idx:                                        # newest first
        if (current and e.facts_hash != current) or e.engine.startswith("deterministic") or (e.projects & excl) \
                or not Path(e.pdf_path).is_file() or per.get(e.family, 0) >= n:
            continue
        per[e.family] = per.get(e.family, 0) + 1
        out[str(Path(e.pdf_path).resolve()).lower()] = e.family
    return out


def cleanup_plan(cfg: AppConfig, repo, now: datetime | None = None, active_paths: set[str] | None = None) -> Plan:
    now = now or datetime.now(timezone.utc)
    r = cfg.storage.retention
    plan = Plan(generated_at=now.isoformat())
    refs = references(cfg, repo)
    bases = base_resumes(cfg, repo)
    gone: list[Path] = []                                # version folders whose resume PDF is planned for deletion
    active = {str(Path(p).resolve()).lower() for p in (active_paths or set())}
    runs = cfg.path(cfg.paths.runs)
    baseline = cfg.path("baseline").resolve()

    def add(p: Path, kind: str, reason: str, delete: bool):
        try:
            item = Item(str(p), p.stat().st_size, kind, reason)
        except OSError:
            return
        (plan.delete if delete else plan.protected).append(item)

    for p in sorted(runs.rglob("*")) if runs.is_dir() else []:
        if not p.is_file():
            continue
        rp = p.resolve()
        if baseline in rp.parents:
            continue
        name = p.name.lower()
        age = now - _mtime(p)
        if name.endswith(LATEX_TEMP):
            add(p, "latex-temp", "temporary LaTeX build file", True)
        elif name.endswith(".pdf"):
            key = str(rp).lower()
            ref = refs.get(key)
            if key in active:
                add(p, "resume-pdf", "attached in an open review tab", False)
            elif ref and ref["protected"]:
                add(p, "resume-pdf", f"{ref['job_id']}: {ref['protected']}", False)
            elif key in bases:
                add(p, "resume-pdf", f"base resume library ({bases[key]})", False)
            elif ref and ref["keep_until"] and now.isoformat() < ref["keep_until"]:
                add(p, "resume-pdf", f"{ref['job_id']} {ref['status']}: kept until {ref['keep_until'][:10]}", False)
            elif ref:
                add(p, "resume-pdf", f"{ref['job_id']} {ref['status']}: retention ended {ref['keep_until'][:10]}",
                    True)
                gone.append(p.parent)
            elif age.days >= r.obsolete_pdf_days:
                add(p, "resume-pdf", f"no application references it; {age.days} days old (obsolete version)", True)
                gone.append(p.parent)
            else:
                add(p, "resume-pdf", f"unreferenced but recent ({age.days} d < {r.obsolete_pdf_days} d)", False)
        elif name.endswith(".png") and "screenshots" in p.parts:
            jid = p.parent.parent.name
            st = next((v["status"] for v in refs.values() if v["job_id"] == jid), None)
            oa = any(v["job_id"] == jid and "interview" in (v["protected"] or "") for v in refs.values())
            if name.startswith("confirmation") or name.startswith("submit"):
                add(p, "screenshot", "submission evidence: always kept", False)
            elif oa:
                add(p, "screenshot", f"{jid}: OA / interview process", False)
            elif st in (None, "SUBMISSION_UNKNOWN") or (st and st not in PENDING_SKIP):
                add(p, "screenshot", f"{jid}: application still open ({st})", False)
            elif age.days >= r.screenshot_days:
                add(p, "screenshot", f"{age.days} days old (> {r.screenshot_days})", True)
        elif name.endswith((".log",)) and age.days >= r.log_days:
            add(p, "log", f"{age.days} days old (> {r.log_days})", True)
    # the rest of a deleted resume's build folder (tex, content json, jd copy, validation, compile log): the job's
    # database record keeps the facts; nothing in a folder that still holds a kept PDF is touched
    kept_dirs = {Path(i.path).parent for i in plan.protected if i.kind == "resume-pdf"}
    for d in sorted(set(gone)):
        if d in kept_dirs or "packages" in d.parts or not d.is_dir():
            continue
        for p in sorted(d.iterdir()):
            if p.is_file() and not p.name.lower().endswith(".pdf") and not p.name.lower().endswith(LATEX_TEMP) \
                    and not (p.name.endswith(".log") and (now - _mtime(p)).days >= r.log_days):
                add(p, "resume-workdir", f"build files of a deleted resume ({d.parent.name})", True)
    # cached resume content never compiled (on-demand PDFs): its folder holds no PDF, so the loop above never
    # reaches it. Removed once its job is withdrawn / closed / rejected / failed and the retention has ended;
    # pending, uncertain, submitted or OA/interview jobs and folders in use by a package are never touched.
    try:
        crows = repo.conn.execute("SELECT job_id, version FROM artifacts WHERE validation_status='CONTENT_READY'"
                                  ).fetchall()
    except Exception:                                    # noqa: BLE001 - no artifacts table yet
        crows = []
    if crows:
        from job_agent.resume import content_dir
        apps = {row["job_id"]: dict(row) for row in repo.conn.execute("SELECT job_id, status, updated_at "
                                                                      "FROM applications")}
        held = {v["job_id"] for v in refs.values() if v["protected"]}
        for jid, ver in crows:
            d = content_dir(cfg, jid, ver)
            a = apps.get(jid) or {}
            st = a.get("status")
            if d is None or d in kept_dirs or jid in held or st not in ("WITHDRAWN", "CLOSED", "REJECTED", "FAILED") \
                    or any(p.name.lower().endswith(".pdf") for p in d.iterdir()):
                continue
            until = (_parse(a.get("updated_at")) or now) + timedelta(days=r.rejected_days)
            if now < until:
                continue
            for p in sorted(d.iterdir()):
                if p.is_file():
                    add(p, "resume-content", f"{jid} {st}: cached resume content, retention ended", True)
    fc = cfg.path("data/feed_cache")
    from zoneinfo import ZoneInfo
    today = now.astimezone(ZoneInfo(cfg.search.timezone)).strftime("%Y-%m-%d")
    for d in sorted(fc.iterdir()) if fc.is_dir() else []:
        if d.name.startswith(today):                     # today's LA-day cache and its scan slots are in use
            continue
        # a previous LA day's cache is never read again (sources key it by today's day): it expires at once
        if d.is_dir() and (d.name[:10] < today or (now - _mtime(d)).days >= r.feed_cache_days):
            for p in d.rglob("*"):
                if p.is_file():
                    add(p, "feed-cache", f"discovery cache older than {r.feed_cache_days} days", True)
    bk = cfg.path("data/backups")
    if bk.is_dir():
        files = sorted((p for p in bk.glob("*.sqlite3") if p.is_file()), key=lambda p: p.stat().st_mtime,
                       reverse=True)
        for i, p in enumerate(files):
            if i >= r.keep_db_backups:
                add(p, "db-backup", f"older than the newest {r.keep_db_backups} database backups", True)
    return plan


def apply_cleanup(cfg: AppConfig, repo, plan: Plan, log: Callable[[str], None] = print) -> dict:
    """Delete exactly the planned files, each re-checked against a FRESH plan (anything that became protected or
    changed since the plan was shown is skipped). Writes an audit log under data/cleanup_log/."""
    fresh = {i.path for i in cleanup_plan(cfg, repo).delete}
    done, skipped, freed = [], [], 0
    for i in plan.delete:
        p = Path(i.path)
        if i.path not in fresh or not p.is_file():
            skipped.append(i.path)
            continue
        try:
            n = p.stat().st_size
            p.unlink()
            done.append(i.path)
            freed += n
        except OSError:
            skipped.append(i.path)
    root = cfg.root.resolve()
    for d in sorted({Path(x).parent for x in done}, key=lambda x: -len(x.parts)):
        while True:                                      # empty folders up the tree (v1 -> job -> run)
            try:
                if not (d.is_dir() and not any(d.iterdir()) and root in d.resolve().parents) or \
                        d.resolve() in (root / "runs", root / "data", root / "data" / "feed_cache"):
                    break
                d.rmdir()
            except OSError:
                break
            d = d.parent
    logd = cfg.path("data/cleanup_log")
    logd.mkdir(parents=True, exist_ok=True)
    rec = {"at": datetime.now(timezone.utc).isoformat(), "deleted": done, "skipped": skipped, "freed_bytes": freed}
    (logd / f"cleanup-{int(time.time())}.json").write_text(json.dumps(rec, indent=1), encoding="utf-8")
    log(f"deleted {len(done)} file(s), {freed / 1024 ** 2:.1f} MB freed; skipped {len(skipped)}")
    return rec


AUTO_INTERVAL_H = 6


def auto_cleanup(cfg: AppConfig, repo, now: datetime | None = None, log: Callable[[str], None] = lambda s: None) -> dict:
    """Routine retention cleanup without a prompt, when ``storage.auto_cleanup`` is on (approved by the user,
    2026-12-16). Same plan and protections as ``cleanup`` (pending, submitted versions, OA/interview, evidence,
    base resumes, newest DB backups); never while a review browser is open; at most every AUTO_INTERVAL_H hours.
    Every run writes an audit log under data/cleanup_log/."""
    if not cfg.storage.auto_cleanup:
        return {"skipped": "storage.auto_cleanup is off"}
    now = now or datetime.now(timezone.utc)
    stamp = cfg.path("data/cleanup_log/last_auto.txt")
    try:
        last = _parse(stamp.read_text(encoding="utf-8").strip())
    except OSError:
        last = None
    if last and now - last < timedelta(hours=AUTO_INTERVAL_H):
        return {"skipped": f"ran {last.isoformat()[:16]}Z (every {AUTO_INTERVAL_H} h)"}
    from job_agent.resources import ProcessLock
    lock_dir = cfg.path(getattr(cfg.resources, "lock_dir", "data/locks"))
    if ProcessLock(lock_dir / "browser.lock").holder():
        return {"skipped": "a review browser is open"}
    plan = cleanup_plan(cfg, repo, now=now)
    rec = apply_cleanup(cfg, repo, plan, log=log) if plan.delete else {"deleted": [], "freed_bytes": 0}
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(now.isoformat(), encoding="utf-8")
    return {"deleted_files": len(rec.get("deleted", [])), "freed_mb": round(rec.get("freed_bytes", 0) / 2**20, 1)}

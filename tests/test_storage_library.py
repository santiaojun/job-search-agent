"""Storage lifecycle + resume library: dedup, references, protection, retention, reuse thresholds, F: environment."""
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

import job_agent.cli  # noqa: F401
from job_agent import resume_library as RL
from job_agent import storage as S
from job_agent.db import Repo
from job_agent.util import sha256_file

NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)


def _job(repo, jid, title="Backend Engineer, New Grad", employer="Acme", family="backend", tier="P1",
         jd="Python Go PostgreSQL Kubernetes REST APIs"):
    ev = {"classification": {"family": family, "experience": "junior"},
          "fit": {"technical": {"fact_ids": ["proj_a"]}}}
    repo.conn.execute("INSERT INTO jobs(id, employer, employer_norm, title, first_seen_at, jd_text, evidence_json, "
                      "status, tier) VALUES (?,?,?,?,?,?,?,?,?)",
                      (jid, employer, employer.lower(), title, "2026-12-01T00:00:00Z", jd, json.dumps(ev),
                       "ELIGIBLE", tier))
    repo.conn.commit()


def _pdf(root, jid, body=b"%PDF-1.4 x", content=None, age_days=0):
    d = root / "runs" / "r1" / "jobs" / jid / "v1"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "resume.pdf"
    p.write_bytes(body)
    (d / "content.json").write_text(json.dumps(content or {
        "skills": [{"category": "Languages", "items": ["Python", "Go", "PostgreSQL", "Kubernetes"]}],
        "projects": [{"project_id": "proj_a", "stack": ["Python"], "bullets": ["REST APIs"]}]}), encoding="utf-8")
    (d / "manifest.json").write_text(json.dumps({"fact_ids": ["f1"]}), encoding="utf-8")
    if age_days:
        t = (NOW - timedelta(days=age_days)).timestamp()
        os.utime(p, (t, t))
    return p


def _artifact(repo, jid, p, version=1, template="t1", facts="f1"):
    return repo.add_artifact(job_id=jid, version=version, cache_key=f"k-{jid}-{version}", template_hash=template,
                             facts_hash=facts, pdf_path=str(p), pdf_hash=sha256_file(p),
                             validation_status="PDF_VALIDATED")


def _package(cfg, jid, p):
    d = cfg.path(cfg.paths.runs) / "packages" / jid
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"job_id": jid, "pdf_path": str(p), "pdf_hash": sha256_file(p)}))
    return d


def _app(repo, jid, status, updated="2026-12-14T00:00:00Z", submitted=None):
    repo.conn.execute("INSERT INTO applications(job_id, day, pool, status, updated_at, submitted_at) "
                      "VALUES (?,?,?,?,?,?)", (jid, "2026-12-14", "US", status, updated, submitted))
    repo.conn.commit()


@pytest.fixture
def env(synthetic_cfg):
    cfg = synthetic_cfg
    repo = Repo(cfg.path(cfg.paths.db))
    return cfg, repo


# ------------------------------------------------------------------ retention and protection
def test_protected_artifacts_are_never_planned_for_deletion(env):
    cfg, repo = env
    root = cfg.root
    cases = {"pend": "RESUME_READY", "unk": "SUBMISSION_UNKNOWN", "sub": "CONFIRMED", "old": "WITHDRAWN"}
    paths = {}
    for jid, st in cases.items():
        _job(repo, jid)
        paths[jid] = _pdf(root, jid, body=f"%PDF {jid}".encode(), age_days=30)
        _package(cfg, jid, paths[jid])
    _app(repo, "pend", "RESUME_READY")
    _app(repo, "unk", "SUBMISSION_UNKNOWN")
    _app(repo, "sub", "CONFIRMED", submitted="2026-12-10T00:00:00Z")
    _app(repo, "old", "WITHDRAWN", updated="2026-12-01T00:00:00Z")
    # an open review tab (attempt marker) and an interview process protect too
    _job(repo, "tab"); paths["tab"] = _pdf(root, "tab", b"%PDF tab", age_days=30)
    (_package(cfg, "tab", paths["tab"]) / "assist_attempt.json").write_text("{}")
    _app(repo, "tab", "WITHDRAWN", updated="2026-11-01T00:00:00Z")
    plan = S.cleanup_plan(cfg, repo, now=NOW)
    gone = {os.path.basename(os.path.dirname(os.path.dirname(i.path))) for i in plan.delete if i.kind == "resume-pdf"}
    assert gone == {"old"}                              # withdrawn > 24 h: the only removable PDF
    kept = {i.reason for i in plan.protected}
    assert any("uncertain" in r for r in kept) and any("pending" in r for r in kept)
    assert any("submitted to the employer (kept permanently)" in r for r in kept)


def test_interview_process_protects_the_resume(env):
    cfg, repo = env
    _job(repo, "iv")
    p = _pdf(cfg.root, "iv", age_days=60)
    _package(cfg, "iv", p)
    _app(repo, "iv", "CONFIRMED", submitted="2026-10-01T00:00:00Z")
    repo.conn.execute("INSERT INTO mail_events(account, message_id, kind, job_id, status, created_at) "
                      "VALUES ('a','m1','INTERVIEW_INVITE','iv','new','2026-12-01')")
    repo.conn.commit()
    plan = S.cleanup_plan(cfg, repo, now=NOW)
    assert not [i for i in plan.delete if i.kind == "resume-pdf"]
    assert any("interview" in i.reason for i in plan.protected)


def test_latex_temp_removed_but_resume_source_kept(env):
    cfg, repo = env
    p = _pdf(cfg.root, "x")
    for n in ("resume.aux", "resume.out", "resume.tex", "content.json"):
        (p.parent / n).write_text("x")
    plan = S.cleanup_plan(cfg, repo, now=NOW)
    names = {os.path.basename(i.path) for i in plan.delete}
    assert {"resume.aux", "resume.out"} <= names
    assert not names & {"resume.tex", "content.json", "manifest.json"}


def test_confirmation_screenshots_are_always_kept(env):
    cfg, repo = env
    _job(repo, "s")
    p = _pdf(cfg.root, "s")
    d = _package(cfg, "s", p) / "screenshots"
    d.mkdir()
    for n in ("confirmation.png", "01_open.png"):
        f = d / n
        f.write_bytes(b"png")
        t = (NOW - timedelta(days=90)).timestamp()
        os.utime(f, (t, t))
    _app(repo, "s", "CONFIRMED", submitted="2026-09-01T00:00:00Z")
    plan = S.cleanup_plan(cfg, repo, now=NOW)
    assert [os.path.basename(i.path) for i in plan.delete if i.kind == "screenshot"] == ["01_open.png"]


def test_apply_cleanup_rechecks_and_writes_an_audit_log(env):
    cfg, repo = env
    p = _pdf(cfg.root, "y")
    (p.parent / "resume.aux").write_text("x")
    plan = S.cleanup_plan(cfg, repo)
    rec = S.apply_cleanup(cfg, repo, plan, log=lambda s: None)
    assert any(x.endswith("resume.aux") for x in rec["deleted"])
    assert p.is_file()                                   # the PDF itself was not in the plan (recent)
    assert list((cfg.root / "data" / "cleanup_log").glob("*.json"))


def test_a_file_that_became_protected_after_the_plan_is_skipped(env):
    cfg, repo = env
    _job(repo, "z")
    p = _pdf(cfg.root, "z", age_days=30)
    plan = S.cleanup_plan(cfg, repo, now=datetime.now(timezone.utc) + timedelta(days=30))
    assert any(i.path == str(p) for i in plan.delete)
    _package(cfg, "z", p)
    _app(repo, "z", "RESUME_READY")                     # now pending
    rec = S.apply_cleanup(cfg, repo, plan, log=lambda s: None)
    assert str(p) in rec["skipped"] and p.is_file()


# ------------------------------------------------------------------ dedup / library / reuse
def test_shared_pdf_is_one_library_entry_with_all_references(env):
    cfg, repo = env
    _job(repo, "a"); _job(repo, "b")
    p = _pdf(cfg.root, "a")
    _artifact(repo, "a", p)
    _artifact(repo, "b", p)
    idx = RL.build_index(repo)
    assert len(idx) == 1 and set(idx[0].shared_by) == {"a", "b"}
    assert S.usage_report(cfg)["pdfs"]["duplicate_groups"] == 0


def test_reuse_thresholds_and_guards(env, monkeypatch):
    cfg, repo = env
    monkeypatch.setattr("job_agent.package.check_pdf_facts", lambda cfg, p: None)
    monkeypatch.setattr(RL, "_pdf_names_other_employer", lambda p, e: False)
    _job(repo, "src")
    _artifact(repo, "src", _pdf(cfg.root, "src"))
    _job(repo, "new", employer="Globex")
    d = RL.decide(cfg, repo, "new")
    assert d.action == "reuse" and d.score >= 0.9, d
    # high-priority jobs are tailored fresh
    _job(repo, "p0", employer="Initech", tier="P0")
    assert RL.decide(cfg, repo, "p0").action == "generate"
    # a different family with other technologies: generate
    _job(repo, "ml", title="Machine Learning Engineer", family="ml_engineer", employer="Hooli",
         jd="PyTorch CUDA TensorFlow")
    assert RL.decide(cfg, repo, "ml").action == "generate"
    # outdated template: similarity alone is not proof
    assert RL.decide(cfg, repo, "new", current_hashes={"template": "t2"}).action == "generate"
    # a job that already has its own resume is never switched
    _artifact(repo, "new", _pdf(cfg.root, "new", b"%PDF other"))
    assert RL.decide(cfg, repo, "new").action == "keep"


def test_apply_reuse_shares_the_same_file(env, monkeypatch):
    cfg, repo = env
    monkeypatch.setattr("job_agent.package.check_pdf_facts", lambda cfg, p: None)
    monkeypatch.setattr(RL, "_pdf_names_other_employer", lambda p, e: False)
    _job(repo, "src")
    p = _pdf(cfg.root, "src")
    _artifact(repo, "src", p)
    _job(repo, "new", employer="Globex")
    d = RL.decide(cfg, repo, "new")
    RL.apply_reuse(repo, "new", d)
    row = repo.conn.execute("SELECT * FROM artifacts WHERE job_id='new'").fetchone()
    assert row["pdf_path"] == str(p) and row["pdf_hash"] == sha256_file(p) and row["engine"] == "library-reuse"
    with pytest.raises(ValueError):
        RL.apply_reuse(repo, "new", RL.ReuseDecision("generate"))


def test_library_config_is_validated():
    from job_agent.config import ResumeLibraryCfg
    with pytest.raises(Exception):
        ResumeLibraryCfg(reuse_threshold=0.7, edit_threshold=0.8)


def test_family_mapping():
    assert RL.library_family("applied_ai") == "AI/Agent"
    assert RL.library_family("swe", "Data Engineer, New Grad") == "Data Engineer"
    assert RL.library_family("fde") == "FDE/Solutions"


# ------------------------------------------------------------------ drives and environment
def test_process_env_points_to_project_drive_and_keeps_existing_browsers(synthetic_cfg, tmp_path):
    cfg = synthetic_cfg
    cfg.storage.playwright_browsers_path = str(tmp_path / "pw")
    cfg.storage.temp_dir = str(tmp_path.parent / (tmp_path.name + "-temp"))   # outside the synthetic repo
    env = {}
    ch = S.apply_process_env(cfg, env)
    assert env["TEMP"] == env["TMP"] == str(cfg.path(cfg.storage.temp_dir))
    assert "PLAYWRIGHT_BROWSERS_PATH" not in env          # empty folder: the working install stays in use
    (tmp_path / "pw" / "chromium-1").mkdir(parents=True)
    S.apply_process_env(cfg, env)
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(tmp_path / "pw")
    assert "TEMP" in ch


def test_disk_guard_warns_and_pauses_nonessential_system_drive_work(synthetic_cfg):
    cfg = synthetic_cfg
    logs = []
    low = lambda p: 4.0 if p == S.system_drive() else 200.0          # noqa: E731
    out = S.disk_guard(cfg, "batch", log=logs.append, probe=low)
    assert "warning" in out and logs
    with pytest.raises(S.StoragePaused):
        S.disk_guard(cfg, "browser download", writes_to_system_drive=True, essential=False, log=logs.append,
                     probe=low)
    S.disk_guard(cfg, "review", writes_to_system_drive=True, essential=True, log=logs.append, probe=low)
    assert "warning" not in S.disk_guard(cfg, "x", probe=lambda p: 50.0)


def test_a_pdf_naming_another_employer_is_never_reused(env, monkeypatch):
    cfg, repo = env
    monkeypatch.setattr("job_agent.package.check_pdf_facts", lambda cfg, p: None)
    monkeypatch.setattr(RL, "_pdf_names_other_employer", lambda p, e: True)
    _job(repo, "src")
    _artifact(repo, "src", _pdf(cfg.root, "src"))
    _job(repo, "new", employer="Globex")
    d = RL.decide(cfg, repo, "new")
    assert d.action == "generate" and any("another employer" in r for r in d.reasons)


def test_temp_dir_is_never_inside_the_repository(synthetic_cfg):
    cfg = synthetic_cfg
    cfg.storage.temp_dir = ".tmp"
    env = {}
    assert S.apply_process_env(cfg, env) == {} and "TEMP" not in env


# ------------------------------------------------------------------ storage optimisation (24 h / 7 d / base library)
def test_withdrawn_resume_and_its_build_folder_go_after_24h(env):
    cfg, repo = env
    cfg.storage.retention.base_resumes_per_family = 0      # (the base library is tested below)
    _job(repo, "w")
    p = _pdf(cfg.root, "w", b"%PDF w", age_days=3)
    (p.parent / "resume.tex").write_text("x")
    _artifact(repo, "w", p, facts="old")
    _package(cfg, "w", p)
    _app(repo, "w", "WITHDRAWN", updated=(NOW - timedelta(hours=30)).isoformat())
    plan = S.cleanup_plan(cfg, repo, now=NOW)
    names = {os.path.basename(i.path) for i in plan.delete}
    assert {"resume.pdf", "resume.tex", "content.json", "manifest.json"} <= names
    S.apply_cleanup(cfg, repo, plan, log=lambda s: None)
    assert not (cfg.root / "runs" / "r1" / "jobs" / "w").exists()      # empty folders removed up the tree
    assert (cfg.path(cfg.paths.runs) / "packages" / "w" / "manifest.json").exists()


def test_newest_reusable_resume_per_family_is_kept_as_base(env):
    cfg, repo = env
    for i, jid in enumerate(("b1", "b2", "b3")):
        _job(repo, jid)
        p = _pdf(cfg.root, jid, f"%PDF {jid}".encode(), age_days=5)
        _artifact(repo, jid, p, facts="cur")
        _app(repo, jid, "WITHDRAWN", updated="2026-12-01T00:00:00Z")
    bases = S.base_resumes(cfg, repo)
    assert len(bases) == cfg.storage.retention.base_resumes_per_family == 2
    plan = S.cleanup_plan(cfg, repo, now=NOW)
    gone = {os.path.basename(os.path.dirname(os.path.dirname(i.path))) for i in plan.delete if i.kind == "resume-pdf"}
    assert gone == {"b1"}                                # oldest of three; b2/b3 are the family's base resumes
    assert sum("base resume library" in i.reason for i in plan.protected) == 2


def test_old_facts_version_is_not_a_base_resume(env):
    cfg, repo = env
    _job(repo, "o"); _job(repo, "n")
    _artifact(repo, "o", _pdf(cfg.root, "o", b"%PDF o"), facts="old")
    _artifact(repo, "n", _pdf(cfg.root, "n", b"%PDF n"), facts="new")
    assert list(S.base_resumes(cfg, repo).values()) and all("/n/" in k.replace("\\", "/")
                                                            for k in S.base_resumes(cfg, repo))


def test_ordinary_screenshots_go_after_7_days_but_oa_and_submission_evidence_stay(env):
    cfg, repo = env
    for jid in ("s", "iv"):
        _job(repo, jid)
        p = _pdf(cfg.root, jid, f"%PDF {jid}".encode())
        _package(cfg, jid, p)
        _app(repo, jid, "CONFIRMED", submitted="2026-12-01T00:00:00Z")
        sd = cfg.path(cfg.paths.runs) / "packages" / jid / "screenshots"
        sd.mkdir()
        for n in ("step1.png", "confirmation.png"):
            (sd / n).write_bytes(b"png")
            t = (NOW - timedelta(days=8)).timestamp()
            os.utime(sd / n, (t, t))
    repo.conn.execute("INSERT INTO mail_events(account, message_id, kind, job_id, status, created_at) "
                      "VALUES ('a','m1','OA_INVITE','iv','new','2026-12-02')")
    repo.conn.commit()
    plan = S.cleanup_plan(cfg, repo, now=NOW)
    gone = {(os.path.basename(os.path.dirname(os.path.dirname(i.path))), os.path.basename(i.path))
            for i in plan.delete if i.kind == "screenshot"}
    assert gone == {("s", "step1.png")}


def test_library_entry_keeps_the_original_engine_through_reuse_rows(env):
    cfg, repo = env
    _job(repo, "a"); _job(repo, "b")
    p = _pdf(cfg.root, "a")
    repo.add_artifact(job_id="a", version=1, cache_key="k-a", template_hash="t1", facts_hash="f1", pdf_path=str(p),
                      pdf_hash=sha256_file(p), validation_status="PDF_VALIDATED", engine="codex")
    repo.add_artifact(job_id="b", version=1, cache_key="reuse:1", template_hash="t1", facts_hash="f1",
                      pdf_path=str(p), pdf_hash=sha256_file(p), validation_status="PDF_VALIDATED",
                      engine="library-reuse")
    [e] = RL.build_index(repo)
    assert e.engine == "codex" and set(e.shared_by) == {"a", "b"}


def test_package_of_a_reused_resume_counts_as_current_for_a_codex_run(env, monkeypatch):
    from types import SimpleNamespace
    from job_agent import orchestrate as O
    cfg, repo = env
    _job(repo, "r")
    p = _pdf(cfg.root, "r")
    repo.add_artifact(job_id="r", version=1, cache_key="reuse:9", template_hash="t1", facts_hash="f1",
                      pdf_path=str(p), pdf_hash=sha256_file(p), validation_status="PDF_VALIDATED",
                      engine="library-reuse")
    monkeypatch.setattr("job_agent.package.load_manifest",
                        lambda c, j: {"pdf_path": str(p), "pdf_hash": sha256_file(p)})
    orch = SimpleNamespace(cfg=cfg, repo=repo, pipe=SimpleNamespace(engine=SimpleNamespace(name="codex")))
    assert O.DailyOrchestrator._package_current(orch, "r")    # never regenerated just because it was reused


def test_every_version_of_a_submitted_application_is_kept(env):
    cfg, repo = env
    _job(repo, "c")
    v1 = _pdf(cfg.root, "c", b"%PDF v1", age_days=20)
    d2 = cfg.root / "runs" / "r2" / "jobs" / "c" / "v2"
    d2.mkdir(parents=True)
    v2 = d2 / "resume.pdf"
    v2.write_bytes(b"%PDF v2")
    _artifact(repo, "c", v1, version=1, facts="old")
    _artifact(repo, "c", v2, version=2, facts="old")
    _package(cfg, "c", v2)                               # the final package names v2 only
    _app(repo, "c", "CONFIRMED", submitted="2026-12-01T00:00:00Z")
    plan = S.cleanup_plan(cfg, repo, now=NOW)
    assert not [i for i in plan.delete if i.kind == "resume-pdf"]   # v1 may have been uploaded in an earlier window


def test_auto_cleanup_is_off_by_default_then_runs_at_most_every_6h(env):
    cfg, repo = env
    _job(repo, "w")
    p = _pdf(cfg.root, "w", b"%PDF w", age_days=3)
    _app(repo, "w", "WITHDRAWN", updated="2026-12-01T00:00:00Z")
    cfg.storage.retention.base_resumes_per_family = 0
    assert "off" in S.auto_cleanup(cfg, repo, now=NOW)["skipped"]
    assert p.exists()
    cfg.storage.auto_cleanup = True
    assert S.auto_cleanup(cfg, repo, now=NOW)["deleted_files"] >= 1 and not p.exists()
    assert "every 6 h" in S.auto_cleanup(cfg, repo, now=NOW + timedelta(hours=1))["skipped"]


def test_auto_cleanup_waits_while_a_review_browser_is_open(env, monkeypatch):
    cfg, repo = env
    cfg.storage.auto_cleanup = True
    monkeypatch.setattr("job_agent.resources.ProcessLock.holder", lambda self: 4242)
    assert S.auto_cleanup(cfg, repo, now=NOW) == {"skipped": "a review browser is open"}


def test_previous_la_day_feed_cache_expires_at_once_but_today_is_kept(env):
    cfg, repo = env
    fc = cfg.path("data/feed_cache")
    for d in ("2026-12-14", "2026-12-15", "2026-12-15-s0940"):        # NOW is 2026-12-15 04:00 in Los Angeles
        (fc / d).mkdir(parents=True)
        (fc / d / "a.json.gz").write_bytes(b"x")
    plan = S.cleanup_plan(cfg, repo, now=NOW)
    gone = {os.path.basename(os.path.dirname(i.path)) for i in plan.delete if i.kind == "feed-cache"}
    assert gone == {"2026-12-14"}

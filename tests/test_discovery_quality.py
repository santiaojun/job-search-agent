"""Junior-first discovery, curated new-grad / Japan sources, manual leads, Codex-by-default and answers checks.
Synthetic data only; all network traffic goes through a fake transport."""
from __future__ import annotations

import json
import shutil
from datetime import timedelta

import pytest
import yaml
from typer.testing import CliRunner

from job_agent.answers import check_answers, write_template
from job_agent.classify import NEW_GRAD_RX, classify
from job_agent.cli import app
from job_agent.db import Repo
from job_agent.engines.select import EngineChoiceError, engine_name, is_tailored
from job_agent.geo import country_of
from job_agent.models import JobInput
from job_agent.replenish import ReplenishmentController, StaticSource
from job_agent.sources.curated_lists import SimplifyListingsFeed, TokyoDevAtomFeed
from job_agent.sources.http import HttpClient, Response
from job_agent.sources.registry import build_feed_sources, make_http
from job_agent.util import PROJECT_ROOT
from job_agent.verify import OfficialVerifier, make_is_open
from p2util import NOW, make_job

LIST_URL = "https://raw.githubusercontent.com/example/New-Grad/dev/listings.json"


def _http(routes):
    def net(url, headers, timeout):
        st, body = routes.get(url, (404, ""))
        b = body if isinstance(body, str) else json.dumps(body)
        return Response(st, url, b.encode(), {})
    return HttpClient(["raw.githubusercontent.com", "www.tokyodev.com", "boards-api.greenhouse.io"], transport=net,
                      min_interval_s=0, sleep=lambda s: None)


def _job(title, jd="", country="US"):
    return JobInput(source="t", source_id="1", employer="Example", title=title, country=country, location="X",
                    jd_text=jd)


# ------------------------------------------------------------------ early-career title signals
@pytest.mark.parametrize("title", ["Software Engineer I", "SWE I", "Associate Software Engineer", "Associate Engineer",
                                   "Junior Backend Developer", "Jr. Full Stack Engineer", "New Grad AI Engineer",
                                   "Graduate Engineer", "Early Career Cloud Engineer", "Software Engineer, University Grad",
                                   "Solutions Engineer I", "AI Product Engineer - New Grad 2027", "新卒エンジニア"])
def test_early_career_titles_are_recognised(title):
    assert NEW_GRAD_RX.search(title), title


@pytest.mark.parametrize("title", ["Software Engineer II", "Senior Software Engineer", "Associate Director",
                                   "Software Engineer, Infrastructure", "Software Engineer III"])
def test_mid_level_titles_are_not_early_career(title):
    assert not NEW_GRAD_RX.search(title), title


def test_mentoring_juniors_does_not_make_a_job_junior(synthetic_cfg):
    c = classify(_job("Backend Engineer", "You will mentor junior engineers and speak at campus events. "
                      "English is our working language."), synthetic_cfg, [])
    assert c.experience == "unknown" and c.tier == "P4"
    c = classify(_job("Backend Engineer", "This is a new grad role for candidates graduating in May 2027."),
                 synthetic_cfg, [])
    assert c.experience == "junior" and c.tier == "P1"


def test_role_families_for_target_titles():
    from job_agent.classify import role_family
    for title, fam in [("AI Engineer", "applied_ai"), ("AI Product Engineer", "ai_product"),
                       ("Backend Engineer I", "backend"), ("Full Stack Engineer", "full_stack"),
                       ("Cloud Engineer", "cloud_devops"), ("Solutions Engineer", "solutions"),
                       ("Software Engineering Intern", "swe")]:
        assert role_family(title)[0] == fam, title


# ------------------------------------------------------------------ curated new-grad list
LISTING = [
    {"id": "a1", "company_name": "Example AI", "title": "Software Engineer, New Grad", "active": True,
     "is_visible": True, "category": "Software", "date_posted": int((NOW - timedelta(hours=30)).timestamp()),
     "url": "https://job-boards.greenhouse.io/exampleai/jobs/111", "locations": ["Toronto, ON", "New York, NY"],
     "sponsorship": "Offers Sponsorship"},
    {"id": "a2", "company_name": "Example HW", "title": "Hardware Engineer, New Grad", "active": True,
     "is_visible": True, "category": "Hardware", "date_posted": 1, "url": "https://x.example.com/1",
     "locations": ["Austin, TX"]},
    {"id": "a3", "company_name": "Old Co", "title": "Software Engineer I", "active": False, "is_visible": True,
     "category": "Software", "date_posted": 1, "url": "https://x.example.com/2", "locations": ["Boston, MA"]},
    {"id": "a4", "company_name": "Staff Co", "title": "Staff Software Engineer", "active": True, "is_visible": True,
     "category": "Software", "date_posted": 1, "url": "https://x.example.com/3", "locations": ["Boston, MA"]},
]


def test_newgrad_list_parsing_and_policy():
    f = SimplifyListingsFeed("sim", LIST_URL, _http({LIST_URL: (200, LISTING)}), countries=["US", "CA"])
    jobs = f.all_jobs(NOW)
    assert [j.employer for j in jobs] == ["Example AI"] and f.early_career
    j = jobs[0]
    assert j.country == "US" and j.location == "New York, NY"          # a US option is preferred
    assert j.jd_text == j.title and "Sponsorship" not in j.jd_text       # aggregator visa column never used
    assert j.source_url == "https://job-boards.greenhouse.io/exampleai/jobs/111"
    # the list's date is when the row was listed, never the employer's publication time
    assert j.posted_at is None
    assert j.aggregator_listed_at == (NOW - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_list_row_is_enriched_from_the_official_posting(synthetic_cfg):
    from job_agent.pipeline import process_batch, reclassify_with_jd
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    http = _http({LIST_URL: (200, LISTING), "https://boards-api.greenhouse.io/v1/boards/exampleai/jobs/111": (200, {
        "title": "Software Engineer, New Grad", "absolute_url": "https://job-boards.greenhouse.io/exampleai/jobs/111",
        "content": "Example AI builds agents. We sponsor work visas. English is our working language. 0-2 years of "
                   "experience with Python. " + "Details. " * 80})})
    f = SimplifyListingsFeed("sim", LIST_URL, http, countries=["US"])
    process_batch(f.all_jobs(NOW), synthetic_cfg, repo, None, NOW)
    row = dict(repo.conn.execute("SELECT * FROM jobs").fetchone())
    assert row["tier"] == "P1"                                           # title-only: junior, visa unknown = no known obstacle: P1
    is_open = make_is_open(OfficialVerifier(http, [], {}, now=NOW), repo,
                           enrich=lambda jid, jd: reclassify_with_jd(repo, synthetic_cfg, None, jid, jd))
    assert is_open(row) == "OPEN"
    assert repo.conn.execute("SELECT tier FROM jobs").fetchone()[0] == "P0"   # official JD: explicit sponsorship


def test_title_only_row_without_an_official_jd_is_never_selected(synthetic_cfg):
    from job_agent.pipeline import process_batch
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    job = make_job(1, source="newgrad_list:sim", title="Software Engineer I", jd_text="Software Engineer I",
                   source_url="https://example.wd5.myworkdayjobs.com/External/job/1", requisition_id=None)
    process_batch([job], synthetic_cfg, repo, None, NOW)
    row = dict(repo.conn.execute("SELECT * FROM jobs").fetchone())
    is_open = make_is_open(OfficialVerifier(_http({}), [], {}, now=NOW), repo)
    assert is_open(row) == "UNVERIFIED"
    ev = json.loads(repo.conn.execute("SELECT evidence_json FROM jobs").fetchone()[0])
    assert "official JD not retrievable" in ev["official_verification"]["reason"]


# ------------------------------------------------------------------ TokyoDev Atom feed (leads)
ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Jobs</title>
<entry><id>tag:x,2005:Job/1</id><published>2026-12-08T10:00:00+09:00</published>
<link rel="alternate" type="text/html" href="https://www.tokyodev.com/companies/example/jobs/backend-engineer"/>
<title>Backend Engineer at Example KK</title>
<summary>Example KK is hiring a Backend Engineer. No Japanese required. Apply from abroad.</summary>
<author><name>Example KK</name></author></entry>
<entry><id>tag:x,2005:Job/2</id><published>2026-12-08T09:00:00+09:00</published>
<link rel="alternate" href="https://www.tokyodev.com/companies/example/jobs/sales"/>
<title>Account Executive at Example KK</title><summary>Sales.</summary></entry>
</feed>"""


def test_tokyodev_feed_rows_are_leads_not_applications(synthetic_cfg):
    url = "https://www.tokyodev.com/jobs/atom.xml"
    f = TokyoDevAtomFeed("tokyodev", url, _http({url: (200, ATOM)}), countries=["JP"])
    jobs = f.all_jobs(NOW)
    assert len(jobs) == 1 and jobs[0].employer == "Example KK" and jobs[0].title == "Backend Engineer"
    assert jobs[0].country == "JP" and "No Japanese required" in jobs[0].jd_text
    v = OfficialVerifier(_http({}), ["tokyodev.com"], {}, now=NOW).verify(
        {"source": f.id, "source_url": jobs[0].source_url, "title": "Backend Engineer", "employer": "Example KK"})
    assert v.status == "UNVERIFIED" and v.method == "aggregator"


def test_feed_with_a_dtd_is_refused():
    from job_agent.replenish import SourceTransient
    with pytest.raises(SourceTransient, match="DTD"):
        TokyoDevAtomFeed("t", "https://www.tokyodev.com/x", _http({})).parse_atom(
            '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><feed/>')


# ------------------------------------------------------------------ registry and permissions
def test_registry_builds_permitted_lists_first_and_skips_manual_sites(synthetic_root):
    from job_agent.config import load_config
    shutil.copy(PROJECT_ROOT / "config" / "sources.yaml", synthetic_root / "config" / "sources.yaml")
    (synthetic_root / "config" / "boards.yaml").write_text(yaml.safe_dump(
        {"boards": [{"ats": "greenhouse", "board": "exampleco", "employer": "Example Co"}]}), encoding="utf-8")
    cfg = load_config(synthetic_root / "config" / "preferences.yaml", root=synthetic_root)
    http = make_http(cfg)
    srcs, _ = build_feed_sources(cfg, http)
    ids = [s.id for s in srcs]
    assert ids[0] == "newgrad_list:simplify_newgrad" and srcs[0].early_career
    # Japan Dev (2026-12-14): its published sitemap only, as undated leads; job pages are never fetched
    assert "atom:tokyodev" in ids and "sitemap:japan_dev" in ids and "newgrad_list:newgrad_2027" in ids
    assert http.host_ok("https://raw.githubusercontent.com/x") and http.host_ok("https://www.tokyodev.com/x")
    assert not http.host_ok("https://go.vansh.nyc/abc")                  # robots.txt disallows: never fetched
    src_cfg = yaml.safe_load((PROJECT_ROOT / "config" / "sources.yaml").read_text(encoding="utf-8"))
    by_id = {s["id"]: s for s in src_cfg["sources"]}
    assert by_id["japan_dev"]["kind"] == "sitemap_leads" and "tokyodev.com" in src_cfg["aggregator_hosts"]
    assert "go.vansh.nyc" in src_cfg["aggregator_hosts"] and by_id["linkedin"]["access"] == "blocked"


def test_manual_lead_import(synthetic_root):
    csv = synthetic_root / "leads.csv"
    shutil.copy(PROJECT_ROOT / "templates" / "manual_import_template.csv", csv)
    cfgfile = str(synthetic_root / "config" / "preferences.yaml")
    r = CliRunner().invoke(app, ["import-leads", "--file", str(csv), "--source", "japan_dev", "--country", "JP",
                                 "--config", cfgfile])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["new"] == 1
    from job_agent.config import load_config
    cfg = load_config(synthetic_root / "config" / "preferences.yaml", root=synthetic_root)
    row = Repo(cfg.path(cfg.paths.db)).conn.execute("SELECT source, country FROM jobs").fetchone()
    assert (row["source"], row["country"]) == ("manual:japan_dev", "JP")
    bad = CliRunner().invoke(app, ["import-leads", "--file", str(csv), "--source", "Japan Dev; rm", "--config",
                                   cfgfile])
    assert bad.exit_code != 0


# ------------------------------------------------------------------ junior-first selection (no quotas)
class _EarlySource(StaticSource):
    early_career = True


def _one_slot(cfg):
    cfg.search.target_daily_applications = 1
    cfg.search.us_target_share = 1.0


def test_p2_in_any_window_beats_a_fresh_p3(synthetic_cfg):
    _one_slot(synthetic_cfg)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    jobs = [make_job(1, kind="P3", hours=1, prefix="mid"), make_job(2, kind="P2", hours=20, prefix="jr")]
    ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("s", jobs)], sleep=lambda s: None).run(NOW)
    assert [r[0] for r in repo.conn.execute("SELECT tier FROM applications")] == ["P1"]   # within 24 h, tier wins


def test_a_p2_older_than_24h_never_beats_the_fresh_p3(synthetic_cfg):
    _one_slot(synthetic_cfg)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    jobs = [make_job(1, kind="P3", hours=1, prefix="mid"), make_job(2, kind="P2", hours=300, prefix="jr")]
    ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("s", jobs)], sleep=lambda s: None).run(NOW)
    assert [r[0] for r in repo.conn.execute("SELECT tier FROM applications")] == ["P3"]


def test_early_career_source_is_drained_before_lower_priority_selection(synthetic_cfg):
    _one_slot(synthetic_cfg)
    synthetic_cfg.search.initial_candidate_batch = 1          # the buffer shortcut would select at once
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    general = StaticSource("general", [make_job(i, kind="P3", hours=1, prefix="g") for i in range(5)], page_size=5)
    early = _EarlySource("newgrad", [make_job(i, kind="P4", hours=2, prefix="e") for i in range(20)] +
                         [make_job(99, kind="P2", hours=22, prefix="e")], page_size=5)
    plan = ReplenishmentController(synthetic_cfg, repo, None, [general, early], sleep=lambda s: None).run(NOW)
    assert [r[0] for r in repo.conn.execute("SELECT tier FROM applications")] == ["P1"]
    assert any("covered_by_early_career_drain" in v for v in plan.exhausted.values())


def test_no_minimum_quota_for_p0_p1(synthetic_cfg):
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    jobs = [make_job(i, kind="P3", hours=1, prefix="m") for i in range(30)] + \
        [make_job(i, kind="P3", hours=1, prefix="d", country="DE") for i in range(20)]
    plan = ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("s", jobs, 25)],
                                   sleep=lambda s: None).run(NOW)
    assert plan.gap == {} and plan.tier_counts == {"P3": 30}            # P3 still fills when nothing better exists


def test_job_promoted_by_its_official_jd_is_taken_in_a_lower_group(synthetic_cfg):
    _one_slot(synthetic_cfg)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))

    def is_open(row):
        repo.conn.execute("UPDATE jobs SET tier='P0' WHERE id=?", (row["id"],))
        repo.conn.commit()
        return "OPEN"
    ReplenishmentController(synthetic_cfg, repo, None, [StaticSource("s", [make_job(1, kind="P2")])],
                            is_open=is_open, sleep=lambda s: None).run(NOW)
    assert repo.conn.execute("SELECT tier FROM applications").fetchone()[0] == "P0"


# ------------------------------------------------------------------ Codex by default, no silent fallback
def test_engine_policy():
    assert engine_name(None, None) == "codex" and engine_name("codex", None) == "codex"
    with pytest.raises(EngineChoiceError, match="NOT tailored"):
        engine_name("deterministic", None)                             # config can never pick it silently
    assert engine_name("deterministic", "deterministic") == "deterministic"   # explicit CLI choice only
    assert not is_tailored("deterministic@1") and is_tailored("codex@0.172.0") and not is_tailored(None)
    cfg = yaml.safe_load((PROJECT_ROOT / "config" / "preferences.yaml").read_text(encoding="utf-8"))
    assert cfg["execution"]["resume_engine"] == "codex"


def test_run_day_without_codex_budget_pauses_instead_of_falling_back(synthetic_cfg):
    from job_agent.cli_day import build_resume_pipeline
    from job_agent.facts import seed_registry
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    reg = seed_registry((PROJECT_ROOT / "templates" / "synthetic_master.tex").read_text(encoding="utf-8"))
    pipe, why = build_resume_pipeline(synthetic_cfg, repo, reg, engine_name(synthetic_cfg.execution.resume_engine,
                                                                            None), 0)
    assert pipe is None and "codex budget" in why


def test_cli_refuses_deterministic_from_config(synthetic_root):
    p = synthetic_root / "config" / "preferences.yaml"
    p.write_text(p.read_text(encoding="utf-8").replace("resume_engine: codex", "resume_engine: deterministic"),
                 encoding="utf-8")
    r = CliRunner().invoke(app, ["run-day", "--no-feeds", "--skip-verify", "--config", str(p)])
    assert r.exit_code != 0 and "NOT tailored" in r.output


# ------------------------------------------------------------------ answers.yaml validation
def test_answers_check_reports_missing_fields_without_values(tmp_path):
    p = tmp_path / "answers.yaml"
    rep = check_answers(p)
    assert not rep.pilot_ready and "identity.first_name" in rep.missing_required
    write_template(p, ["mailto:someone@example.org", "https://github.com/example-user"])
    rep = check_answers(p)
    assert not rep.pilot_ready and "identity.email" in rep.from_master and "identity.phone" in rep.missing_required
    assert rep.eligibility_missing == ["work_authorization.US", "sponsorship.US"]
    d = yaml.safe_load(p.read_text(encoding="utf-8"))
    for k in ("first_name", "last_name", "phone", "city", "country_of_residence", "school", "degree",
              "graduation_date"):
        d["identity"][k] = {"value": f"SECRET-{k}", "status": "user_confirmed"}
    for k in ("start_date", "how_heard", "relocation"):
        d["known"][k] = {"value": "x", "status": "user_confirmed"}
    d["sponsorship"]["US"] = {"value": "maybe", "status": "user_confirmed"}
    d["work_authorization"]["US"] = {"value": "yes", "status": "unconfirmed"}
    p.write_text(yaml.safe_dump(d), encoding="utf-8")
    rep = check_answers(p)
    assert not rep.missing_required
    assert any("sponsorship.US: value must be yes or no" in x for x in rep.problems)
    assert any("work_authorization.US: has a value but is still unconfirmed" in x for x in rep.problems)
    assert not rep.pilot_ready
    assert "SECRET" not in json.dumps(rep.__dict__)


def test_answers_check_cli_exit_code(synthetic_root):
    r = CliRunner().invoke(app, ["answers-check", "--config", str(synthetic_root / "config" / "preferences.yaml")])
    assert r.exit_code == 2 and json.loads(r.output)["pilot_ready"] is False


# ------------------------------------------------------------------ geo
@pytest.mark.parametrize("loc,want", [("Remote US", "US"), ("US Remote", "US"), ("Remote Canada", "CA"),
                                      ("Hybrid Berlin", "DE"), ("北海道札幌市", "JP"), ("Remote CA", None),
                                      ("Remote - CA", None), ("Hybrid", None)])
def test_geo_work_mode_words(loc, want):
    assert country_of(loc) == want


# ------------------------------------------------------------------ releasing offline dry-run selections
def test_reset_dry_run_releases_only_untailored_unapproved_selections(synthetic_cfg, tmp_path):
    from job_agent.pipeline import process_batch
    from job_agent.recovery import reset_dry_run
    from job_agent.tracker import Tracker
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    process_batch([make_job(i) for i in range(3)], synthetic_cfg, repo, None, NOW)
    ids = [r[0] for r in repo.conn.execute("SELECT id FROM jobs ORDER BY id")]
    t = Tracker(repo)
    for jid, eng in zip(ids, ("deterministic", "codex", "deterministic")):
        t.select(jid, "2026-12-08", "US", "P0")
        repo.add_artifact(job_id=jid, version=1, cache_key=jid, validation_status="PDF_VALIDATED", engine=eng)
        t.move(jid, "RESUME_READY")
    t.move(ids[2], "FORM_READY")                                        # past the dry-run stage: kept
    pk = tmp_path / "packages"
    (pk / ids[0]).mkdir(parents=True)
    assert reset_dry_run(repo, pk, "s1") == [ids[0]]
    left = {r[0] for r in repo.conn.execute("SELECT job_id FROM applications")}
    assert left == {ids[1], ids[2]} and (pk / "_dry_run_archive" / "s1" / ids[0]).is_dir()
    assert repo.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 3       # resumes kept
    assert t.select(ids[0], "2026-12-08", "US", "P0")                    # selectable again


def _list_row_env(synthetic_cfg, official_age_h):
    _one_slot(synthetic_cfg)
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    lead = make_job(1, kind="P4", prefix="e", source="newgrad_list:sim", posted_at=None, posted_source=None,
                    posted_confidence=None, aggregator_listed_at=(NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    early = _EarlySource("newgrad_list:sim", [lead])
    general = StaticSource("general", [make_job(2, kind="P3", hours=1, prefix="g")])
    probed = []

    def is_open(row):      # the official ATS: junior JD (P2) and its own stated publication time
        if row["source"] == "newgrad_list:sim":
            probed.append(row["id"])
            repo.conn.execute("UPDATE jobs SET tier='P2', posted_at=?, posted_at_is_first_seen=0, posted_confidence="
                              "'high', posted_source='official_api:greenhouse:first_published' WHERE id=?",
                              ((NOW - timedelta(hours=official_age_h)).strftime("%Y-%m-%dT%H:%M:%SZ"), row["id"]))
            repo.conn.commit()
        return "OPEN"
    ReplenishmentController(synthetic_cfg, repo, None, [early, general], is_open=is_open,
                            sleep=lambda s: None).run(NOW)
    return repo, probed


def test_early_list_rows_without_a_level_are_probed_before_p3(synthetic_cfg):
    """A new-grad list row (aggregator date only, title without a level) is a candidate for the official check;
    the official ATS states a fresh publication time and a junior JD, so it wins the slot over a fresh P3."""
    repo, probed = _list_row_env(synthetic_cfg, official_age_h=5)
    assert probed and [r[0] for r in repo.conn.execute("SELECT tier FROM applications")] == ["P2"]


def test_list_row_whose_official_date_is_older_than_24h_is_not_selected(synthetic_cfg):
    """Listed by the aggregator 3 h ago, but the employer's ATS says it was published 40 h ago: stale."""
    repo, probed = _list_row_env(synthetic_cfg, official_age_h=40)
    assert probed and [r[0] for r in repo.conn.execute("SELECT tier FROM applications")] == ["P3"]


@pytest.mark.parametrize("jd", [
    "Must be a U.S. Person due to required access to U.S. export controlled information or facilities.",
    "Eligibility for Top Secret clearance is required for this position.",
    "Security clearance is required.",
    "What You Must Have\nClearance: Active TS/SCI with willingness to obtain CI Polygraph\nEducation: BS in STEM"])
def test_us_person_and_clearance_rules_reject(synthetic_cfg, jd):
    """Pilot find: an AI new-grad JD that requires U.S.-person status / clearance must not reach selection."""
    c = classify(_job("AI Engineer New Grad", "0-2 years of experience with Python. " + jd), synthetic_cfg, [])
    assert c.status == "REJECTED" and any(b.startswith("citizenship_or_clearance_required") for b in c.hard_blockers)


def test_unrelated_persons_wording_is_not_a_citizenship_rule(synthetic_cfg):
    c = classify(_job("AI Engineer New Grad", "0-2 years of experience. You will work with US persons and "
                      "partners. Clearance not required."), synthetic_cfg, [])
    assert c.status != "REJECTED"


@pytest.mark.parametrize("jd", [
    "Active US Security clearance, or eligibility and willingness to obtain a US Security clearance is beneficial, "
    "but not required.",
    "May be expected to obtain and hold a U.S. Top Secret security clearance."])
def test_soft_clearance_wording_goes_to_review_not_rejection(synthetic_cfg, jd):
    c = classify(_job("Backend Engineer New Grad", "0-2 years of experience with Python. " + jd), synthetic_cfg, [])
    assert c.status != "REJECTED", c.hard_blockers
    if "beneficial" not in jd:
        assert any(r.startswith("security_clearance_mentioned_needs_review") for r in c.review_reasons)

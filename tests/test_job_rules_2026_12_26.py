"""User job-search rules of 2026-12-26: freelance/ZZP/contractor reject, any-country "citizenship required",
and the job page's own "Posted <date>" as the posted date (board datePosted > 3 days away = reposted)."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from job_agent.classify import classify, contract_type_blocker
from job_agent.discovery_audit import reason_group
from job_agent.freshness import page_posted_date, reconcile_page_date, stated_source
from job_agent.models import JobInput
from job_agent.sources.http import HttpClient, Response
from job_agent.sources.regional_boards import MagnetMeFeed
from job_agent.verify import OfficialVerifier

NOW = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
JD = "We sponsor visas. 0-2 years of experience. Build services with Python."


def _c(cfg, jd=JD, title="Software Engineer", **over):
    job = JobInput(source="t", source_id="1", employer="Example", title=title, country="US", location="X",
                   jd_text=jd, **over)
    return classify(job, cfg, cfg.candidate.work_authorized_countries)


# ------------------------------------------------------------------ freelance / ZZP / contractor
@pytest.mark.parametrize("title", ["Freelance Python Developer", "ZZP Software Engineer", "Backend Contractor",
                                   "Software Engineer (Freelancer)"])
def test_freelance_titles_rejected(synthetic_cfg, title):
    c = _c(synthetic_cfg, title=title)
    assert c.status == "REJECTED" and any(b.startswith("freelance_or_contractor") for b in c.hard_blockers)
    assert reason_group(next(b for b in c.hard_blockers if b.startswith("freelance"))) == "freelance_contractor"


@pytest.mark.parametrize("line", ["Employment type: Contractor", "Contract type: Freelance", "Dienstverband: ZZP",
                                  "Job Type - Contractor", "Vertragsart: Freiberuflich"])
def test_contract_type_field_rejected(synthetic_cfg, line):
    c = _c(synthetic_cfg, jd=f"{JD}\n{line}")
    assert any(b.startswith("freelance_or_contractor") for b in c.hard_blockers), c.hard_blockers


@pytest.mark.parametrize("jd", ["We are a government contractor building data tools.",
                                "You will coordinate with contractors and vendors.",
                                "Employment type: Full-time"])
def test_contractor_mention_outside_contract_type_is_fine(jd):
    assert contract_type_blocker("Software Engineer", jd) is None


# ------------------------------------------------------------------ citizenship / clearance
@pytest.mark.parametrize("jd", ["Citizenship required.", "Australian citizenship is required for this role.",
                                "An active security clearance is required.", "Security clearance required."])
def test_citizenship_or_clearance_required_rejected(synthetic_cfg, jd):
    assert _c(synthetic_cfg, jd=f"{JD} {jd}").status == "REJECTED"


@pytest.mark.parametrize("jd", ["No citizenship required; we sponsor.", "No security clearance required.",
                                "Citizenship is not required."])
def test_negated_citizenship_or_clearance_not_rejected(synthetic_cfg, jd):
    c = _c(synthetic_cfg, jd=f"{JD} {jd}")
    assert not any("citizenship" in b or "clearance" in b for b in c.hard_blockers), c.hard_blockers


# ------------------------------------------------------------------ page "Posted <date>"
@pytest.mark.parametrize("text,want", [
    ("Posted 3 days ago", "2026-12-23T12:00:00Z"), ("Posted on Dec 20, 2026", "2026-12-20T00:00:00Z"),
    ("Date posted: 2026-12-01", "2026-12-01T00:00:00Z"), ("Posted: 21.12.2026", "2026-12-21T00:00:00Z"),
    ("Posted yesterday", "2026-12-25T12:00:00Z"), ("Published 5 Dec 2026", "2026-12-05T00:00:00Z"),
    ("posted 03/04/2026", None), ("We have posted offices worldwide", None), ("Posted Jan 5, 2027", None)])
def test_page_posted_date(text, want):
    assert page_posted_date(text, NOW) == want


def test_reconcile_page_date():
    assert reconcile_page_date("2026-12-25T10:00:00Z", "2026-12-20T00:00:00Z") == ("2026-12-20T00:00:00Z", True)
    assert reconcile_page_date("2026-12-23T10:00:00Z", "2026-12-21T00:00:00Z") == ("2026-12-21T00:00:00Z", False)
    # same day: the board's finer timestamp is kept
    assert reconcile_page_date("2026-12-25T10:00:00Z", "2026-12-25T00:00:00Z") == ("2026-12-25T10:00:00Z", False)
    assert reconcile_page_date(None, "2026-12-20T00:00:00Z") == ("2026-12-20T00:00:00Z", False)
    assert reconcile_page_date("2026-12-20T00:00:00Z", None) == ("2026-12-20T00:00:00Z", False)


def _ld_page(date_posted: str, visible: str) -> str:
    d = {"@type": "JobPosting", "title": "Junior Software Engineer", "datePosted": date_posted,
         "hiringOrganization": {"name": "Org BV"}, "description": "<p>Posted 1 hour ago in our blog.</p>",
         "jobLocation": {"address": {"addressLocality": "Utrecht", "addressCountry": "NL"}}}
    return f'<html><script type="application/ld+json">{json.dumps(d)}</script><body>{visible}</body></html>'


def test_board_page_date_wins_and_flags_repost(synthetic_cfg):
    f = MagnetMeFeed("magnet_me", "https://magnet.me/x.xml", HttpClient([]), countries=["NL"])
    j = f.parse_page(_ld_page("2026-12-25T08:00:00Z", "<p>Posted on 10 Dec 2026</p>"),
                     "https://magnet.me/en/opportunity/5/junior-swe")
    assert j.posted_at == "2026-12-10T00:00:00Z" and j.posted_source == "board:magnet_me:page_posted_reposted"
    assert stated_source(j.posted_source)
    c = classify(j.model_copy(update={"jd_text": JD}), synthetic_cfg, ["NL"])
    assert any(n.startswith("reposted") for n in c.notices)
    # no visible date: the board's datePosted (the JSON-LD description's "Posted" text is ignored)
    j2 = f.parse_page(_ld_page("2026-12-25T08:00:00Z", "<p>Apply now</p>"), "https://magnet.me/en/opportunity/6/x")
    assert j2.posted_at == "2026-12-25T08:00:00Z" and j2.posted_source == "board:magnet_me:datePosted"


def test_employer_page_date_compared_with_board_date():
    page = ('<html><head><title>Junior Software Engineer</title></head><body><h1>Junior Software Engineer</h1>'
            '<p>Example Corp</p><p>Posted on Dec 1, 2026</p><p>Build services with Python for Example Corp.</p>'
            '</body></html>')

    def transport(url, headers, timeout):
        body = "User-agent: *\nAllow: /\n" if url.endswith("robots.txt") else page
        return Response(200, url, body.encode(), {})
    v = OfficialVerifier(HttpClient(["careers.example.com"], transport=transport, sleep=lambda s: None), [],
                         {"Example Corp": ["careers.example.com"]}, now=NOW)
    out = v.verify({"canonical_apply_url": "https://careers.example.com/jobs/1", "title": "Junior Software Engineer",
                    "employer": "Example Corp", "source": "board:arbeitnow", "posted_at": "2026-12-24T09:00:00Z",
                    "posted_at_is_first_seen": 0})
    assert out.status == "OPEN", out.reason
    assert out.published_at == "2026-12-01T00:00:00Z"
    assert out.published_source == "employer_page:posted_text_reposted"


# ------------------------------------------------------------------ rules of 2026-12-26 (second set)
# Synthetic pages shaped like a Magnet.me detail page: JSON-LD + the visible field block
# ("Posted <date>", "Work experience X to Y years", "Required language(s) Name ( Level )").
def _board_page(title, *, months=None, work="0 to 2 years", langs="English ( Fluent )", posted="25 Dec 2026",
                desc="Build services with Python."):
    d = {"@type": "JobPosting", "title": title, "datePosted": "2026-12-25T08:00:00Z",
         "hiringOrganization": {"name": "Org BV"}, "description": f"<p>{desc}</p>",
         "jobLocation": {"address": {"addressLocality": "Utrecht", "addressCountry": "NL"}}}
    if months:
        d["experienceRequirements"] = {"monthsOfExperience": str(months)}
    many = "languages" if langs.count("(") > 1 else "language"
    return (f'<html><script type="application/ld+json">{json.dumps(d)}</script><body><h1>{title}</h1>'
            f'<div>Job • Utrecht, NL Posted {posted}</div><div>Work experience</div><div>{work}</div>'
            f'<div>Required {many} {langs}</div><p>{desc}</p></body></html>')


def _board(cfg, html):
    f = MagnetMeFeed("magnet_me", "https://magnet.me/x.xml", HttpClient([]), countries=["NL"])
    j = f.parse_page(html, "https://magnet.me/en/opportunity/9/x")
    return j, classify(j, cfg, cfg.candidate.work_authorized_countries, now=NOW)


@pytest.mark.parametrize("work,months,verdict,tier", [
    ("0 to 2 years", None, "apply", "P1"), ("2 to 5 years", 24, "apply", "P1"),  # English only, no salary
    ("3 to 25 years", 36, "reject", None), ("4 to 6 years", None, "reject", None),     # 3+ required: rejected
    ("5 to 7 years", 60, "reject", None)])
def test_board_experience_bands(synthetic_cfg, work, months, verdict, tier):
    _, c = _board(synthetic_cfg, _board_page("Software Engineer", months=months, work=work))
    assert (c.verdict, c.tier) == (verdict, tier), (c.hard_blockers, c.review_reasons)
    if verdict == "reject":
        assert f"experience: min {work.split()[0]} years" in c.hard_blockers


def test_no_experience_stated_is_unknown_not_rejected(synthetic_cfg):
    html = _board_page("Software Engineer", work="").replace("<div>Work experience</div><div></div>", "")
    _, c = _board(synthetic_cfg, html)
    assert c.verdict == "unknown" and c.tier == "P4" and c.status == "REVIEW"


def test_board_required_languages_field_decides(synthetic_cfg):
    _, c = _board(synthetic_cfg, _board_page("Software Engineer", langs="English ( Fluent ) Dutch ( Fluent )"))
    assert c.verdict == "reject" and any(b.startswith("local_language_required_unconfirmed:dutch")
                                         for b in c.hard_blockers)
    _, c = _board(synthetic_cfg, _board_page("Software Engineer", langs="English ( Fluent )"))
    assert c.language.status == "english_sufficient" and c.verdict == "apply"


def test_very_good_local_language_in_text_is_required():
    from job_agent.classify import classify_language
    f = classify_language("Very good Dutch/German and English language skills, both written and spoken.", "NL")
    assert f.status == "local_required" and f.language == "dutch"
    assert classify_language("Good command of English and Dutch is a big plus.", "NL").status == "local_optional"


def test_rejected_jobs_get_no_tier_and_no_review_flag(synthetic_cfg, tmp_path):
    from job_agent.db import Repo
    from job_agent.pipeline import process_batch, ranked
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    jobs = [JobInput(source="t", source_id=str(i), employer=f"E{i}", title="Software Engineer", country="US",
                     location="X", jd_text=jd, posted_at="2026-12-26T10:00:00Z", posted_source="manual")
            for i, jd in enumerate(["We sponsor visas. 6+ years of experience. Sponsorship may be considered.",
                                    "We sponsor visas. 0-2 years of experience."])]
    process_batch(jobs, synthetic_cfg, repo, None, NOW)
    rej = repo.conn.execute("SELECT status, tier, needs_review FROM jobs WHERE employer='E0'").fetchone()
    assert tuple(rej) == ("REJECTED", None, 0)
    assert [r["employer"] for r in ranked(repo, "US", now=NOW)] == ["E1"]


# ------------------------------------------------------------------ rules of 2026-12-26 (third set)
from job_agent.classify import salary_monthly_min
from job_agent.sources.regional_boards import ID_GAP, flag_old_listing_ids


def _nl(cfg, jd, threshold=4523, title="Software Engineer"):
    cfg.search.nl_hsm_monthly_threshold = threshold
    cfg.search.nl_hsm_threshold_label = "HSM threshold"
    job = JobInput(source="t", source_id="1", employer="Org", title=title, country="NL", location="X",
                   jd_text=jd)
    return classify(job, cfg, cfg.candidate.work_authorized_countries, now=NOW)


ENGLISH_ONLY = "0-2 years of experience.\nRequired languages: English (Fluent)"


@pytest.mark.parametrize("text,want", [
    ("Salary: €4,547 - €6,496 per month", 4547), ("Salary: €75,000 - €90,000 per year", 6250),
    ("A salary between €38,448 and €60,072 per year (excluding holiday allowance)", 3204),
    ("€ 3.500 per maand", 3500), ("€25 per hour", None), ("Competitive salary", None)])
def test_salary_monthly_min(text, want):
    low, _ = salary_monthly_min(text)
    assert (round(low) if low else None) == want


def test_p1_needs_profile_languages_and_no_known_visa_obstacle(synthetic_cfg):
    c = _nl(synthetic_cfg, ENGLISH_ONLY + "\nSalary: €4,600 - €6,000 per month")
    assert (c.verdict, c.tier) == ("apply", "P1")
    c = _nl(synthetic_cfg, ENGLISH_ONLY)                                     # salary not stated: not an obstacle
    assert c.tier == "P1" and any(n.startswith("salary_unknown") for n in c.notices)
    c = _nl(synthetic_cfg, ENGLISH_ONLY + "\nSalary: €38,448 - €60,072 per year")
    assert c.tier == "P2"
    note = next(n for n in c.notices if n.startswith("p2_visa_obstacle"))
    assert "€3,204/month is €1,319 below" in note
    c = _nl(synthetic_cfg, "0-2 years of experience. Build services.")      # languages unknown: P2
    assert c.tier == "P2" and any(n.startswith("p2_language_not_confirmed") for n in c.notices)


def test_stretch_never_p1_even_with_good_salary(synthetic_cfg):
    jd = "{} of experience.\nRequired languages: English (Fluent)\nSalary: €6,000 per month"
    c = _nl(synthetic_cfg, jd.format("1-2 years"), title="Software Engineer III")    # stretch from the title level
    assert (c.verdict, c.tier) == ("stretch", "P3")
    c = _nl(synthetic_cfg, jd.format("3 years"))                                       # 3 required years: rejected
    assert (c.verdict, c.tier) == ("reject", None) and "experience: min 3 years" in c.hard_blockers


def test_possibly_reposted_by_listing_id():
    def j(i, day="2026-12-25"):
        return JobInput(source="board:magnet_me", source_id=str(i), employer="E", title="SWE", country="NL",
                        location="X", jd_text="x", posted_at=f"{day}T08:00:00Z",
                        source_url=f"https://magnet.me/en/opportunity/{i}/x")
    import re as _re
    rx = _re.compile(r"/opportunity/(\d+)/")
    jobs = [j(1136200), j(1136250), j(1136300), j(1052097), j(1136200 - ID_GAP + 1000), j(900000, "2026-12-24")]
    out = flag_old_listing_ids(jobs, rx, "Magnet.me")
    flagged = [x.source_id for x in out if x.listing_flags]
    assert flagged == ["1052097"]                       # the 12-24 posting has no same-day peers: not judged
    assert "evidence: listing id, not a date" in out[3].listing_flags[0]
    assert out[3].listing_flags[0].startswith("possibly_reposted:") and out[3].posted_source != "_reposted"


def test_listing_flags_survive_reclassification(synthetic_cfg):
    from job_agent.db import Repo
    from job_agent.jobstore import JobStore
    from job_agent.pipeline import process_batch, reclassify_stored
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    job = JobInput(source="t", source_id="1", employer="E", title="Software Engineer", country="US", location="X",
                   jd_text="0-2 years of experience.", listing_flags=["possibly_reposted: test"])
    process_batch([job], synthetic_cfg, repo, None, NOW)
    reclassify_stored(repo, synthetic_cfg, None, NOW)
    row = repo.conn.execute("SELECT * FROM jobs").fetchone()
    ev = json.loads(row["evidence_json"])
    assert ev["listing_flags"] == ["possibly_reposted: test"]
    assert "possibly_reposted: test" in ev["classification"]["notices"]
    assert JobStore(repo).to_input(row).listing_flags == ["possibly_reposted: test"]

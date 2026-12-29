"""Phase 2 task 6: next-pilot candidates. Stated publication within 1 h first, then within 24 h; first-seen times
are never fresh; about 60% US / 40% international; a short pool is filled from the other."""
from __future__ import annotations

from job_agent.shortlist import pilot_pick
from test_mail import env  # noqa: F401  (fixture)


def _x(jid, country, fresh, basis="published"):
    return {"job_id": jid, "country": country, "freshness": fresh, "freshness_basis": basis, "employer": "E",
            "title": "Software Engineer, New Grad", "tier": "P2", "fit": 50.0, "visa": "unknown",
            "language": "ok", "start_date": "compatible", "url": "https://x.example/" + jid}


def test_freshest_first_with_the_us_international_split():
    s = {"official": [_x("us_old", "US", "3-7d"), _x("us_6h", "US", "6-24h"), _x("nl_1h", "NL", "<1h"),
                      _x("us_1h", "US", "<1h"), _x("de_2d", "DE", "1-3d"), _x("us_seen", "US", "<1h", "first_seen")]}
    picks = pilot_pick(s, 3, 0.60)
    assert [p["job_id"] for p in picks] == ["nl_1h", "us_1h", "us_6h"]          # 2 US + 1 abroad, freshest first


def test_first_seen_is_never_treated_as_fresh():
    s = {"official": [_x("seen", "US", "<1h", "first_seen"), _x("pub", "US", "6-24h"), _x("jp", "JP", "1-3d")]}
    assert pilot_pick(s, 2, 0.5)[0]["job_id"] == "pub"


def test_short_pool_is_filled_from_the_other():
    s = {"official": [_x("us1", "US", "<1h"), _x("us2", "US", "6-24h"), _x("us3", "US", "1-3d")]}
    assert [p["job_id"] for p in pilot_pick(s, 3, 0.60)] == ["us1", "us2", "us3"]


def test_excluded_jobs_are_never_picked():
    s = {"official": [_x("acme_uk", "UK", "<1h"), _x("us1", "US", "<1h"), _x("db_uk", "UK", "1-3d"),
                      _x("us2", "US", "6-24h")]}
    picks = pilot_pick(s, 3, 0.60, {"acme_uk": "employer already applied to"})
    assert [p["job_id"] for p in picks] == ["us1", "us2", "db_uk"]


def test_clearance_wording_is_detected():
    from job_agent.shortlist import CLEARANCE_RX
    assert CLEARANCE_RX.search("Candidates must be eligible to obtain UK SC clearance")
    assert CLEARANCE_RX.search("requires an active security clearance")
    assert not CLEARANCE_RX.search("clear communication and ownership")


def test_dropped_unsubmitted_job_does_not_exclude_its_employer(env):  # noqa: F811
    """A job the user dropped before submitting (WITHDRAWN, never submitted) is not an application with that
    employer: the employer stays eligible for later pilots. Submitted or active applications still exclude it."""
    from job_agent.shortlist import pilot_exclusions
    from job_agent.tracker import Tracker
    from test_mail import _app
    cfg, repo = env
    t = Tracker(repo)
    t.move(_app(cfg, repo, 1, "Example Trading", "Systems Engineer", status="RESUME_READY"), "WITHDRAWN")
    _app(cfg, repo, 2, "Example Data", "Software Engineer", status="RESUME_READY")
    t.move(_app(cfg, repo, 3, "Example Agents", "Software Engineer", status="SUBMITTED"), "CONFIRMED",
           confirmation_ref="x")
    others = {}
    for n, emp in ((11, "Example Trading"), (12, "Example Data"), (13, "Example Agents")):
        others[emp] = _app(cfg, repo, n, emp, "Platform Engineer", status="RESUME_READY")
        repo.conn.execute("DELETE FROM applications WHERE job_id=?", (others[emp],))
    repo.conn.commit()
    ex = pilot_exclusions(repo, {"official": [{"job_id": j} for j in others.values()]})
    # 2026-12-15 policy: deduplicate by requisition, not by employer
    assert not ex
    repo.conn.execute("UPDATE jobs SET jd_text='Please only apply to one role this season.' WHERE id=?",
                      (others["Example Data"],))
    repo.conn.commit()
    ex = pilot_exclusions(repo, {"official": [{"job_id": j} for j in others.values()]})
    assert list(ex) == [others["Example Data"]]

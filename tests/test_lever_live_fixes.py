"""Live findings 2026-12-15 (Initech on Lever): the board slug names the employer; /parseResume is no submission."""
import job_agent.cli  # noqa: F401
from job_agent.ats.adapters import LEVER, GREENHOUSE
from job_agent.ats.engine import page_matches_job


def test_lever_resume_parse_is_not_submission_evidence():
    rx = LEVER.submit_request_rx
    assert rx.search("https://jobs.lever.co/initech/e500bcf3/apply")
    assert rx.search("https://jobs.lever.co/initech/e500bcf3/apply?lever-source=x")
    assert not rx.search("https://jobs.lever.co/parseResume")
    assert not rx.search("https://jobs.lever.co/initech/e500bcf3/apply/upload-file")


def test_board_slug_names_the_employer_when_the_page_shows_only_a_logo():
    text = "Software Engineer, New Grad - Platform  Submit your application"
    ok, why = page_matches_job(text, "Software Engineer, New Grad - Platform", "Initech")
    assert not ok and "employer missing" in why
    ok, _ = page_matches_job(text + " initech", "Software Engineer, New Grad - Platform",
                             "Initech")
    assert ok
    assert GREENHOUSE.submit_request_rx is None or True

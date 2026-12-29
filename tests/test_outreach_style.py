"""Regression tests for the outreach writing guidelines (outreach_style). Synthetic people and companies only."""
from __future__ import annotations

import pytest

from job_agent import outreach as O
from job_agent import outreach_style as ST

FACTS = {"proj.alpha.c1": {"status": "user_confirmed", "text": "Built an agent runtime with FastAPI."},
         "proj.beta.b1": {"status": "approved_master", "text": "Owned a Java checkout service with RabbitMQ."},
         "exp.gamma.b1": {"status": "approved_master", "text": "Built data workflows at Gamma Corp."},
         "proj.cand.b1": {"status": "candidate", "text": "Unverified claim."}}
EVIDENCE = [
    {"id": "alpha", "facts": ["proj.alpha.c1"], "project": "proj.alpha", "tags": ["ai", "agents", "backend"],
     "phrase": "built an agent runtime with FastAPI that validates model output before acting on it"},
    {"id": "beta", "facts": ["proj.beta.b1"], "project": "proj.beta", "tags": ["backend", "infra"],
     "phrase": "owned a Java checkout service that publishes order events to RabbitMQ"},
    {"id": "gamma", "facts": ["exp.gamma.b1"], "tags": ["data", "ai", "automation"],
     "phrase": "built data processing workflows during an internship at Gamma Corp"},
]
GITHUB = "https://github.com/example-user"
LINKEDIN = "https://www.linkedin.com/in/example-user"


def _profile(**kw):
    base = dict(name="Alex Example", intro="My name is Alex Example, and I am currently pursuing a Master's degree in "
                "Computer Science at Example University.", github=GITHUB,
                design_degree="graduate degree in Interaction Design", relocation_international=True,
                pitch="I build practical AI products.", evidence=list(EVIDENCE), linkedin=LINKEDIN,
                attachment_name="Alex_Example_Resume.pdf")
    return ST.Profile(**{**base, **kw})


def _rec(cat="ACTIVE_HIRING", title="Backend Engineer"):
    return {"category": cat, "job_title": title if cat == "ACTIVE_HIRING" else None,
            "job_url": "https://jobs.example.com/1" if cat == "ACTIVE_HIRING" else None, "job_requirements": "",
            "contact_reason": ""}


class Row(dict):
    def keys(self):
        return super().keys()


def _co(name="Orbit", product="Orbit is a startup building AI agents for backend operations teams",
        source="Hacker News: Who is hiring? (Dec 2026)"):
    return Row(name=name, product=product, notes="", tech_alignment="", discovery_source=source)


SIG_HN = [{"kind": "founder_post", "signal_date": "2026-12-03", "summary": "post"}]
SIG_LAUNCH = [{"kind": "launch", "signal_date": "2026-08-18", "summary": "launch"}]


def _email(rec=None, co=None, contact_name="", sigs=SIG_HN, profile=None, projects=None):
    return ST.compose(rec or _rec(), co or _co(), {"name": contact_name}, sigs, profile or _profile(), "May 2027",
                      resume_projects=projects)


def test_greeting_uses_verified_first_name_or_company_team():
    _, b = _email(contact_name="Rita Lane")
    assert b.startswith("Dear Rita,\n")
    _, b = _email(contact_name="")
    assert b.startswith("Dear Orbit Team,\n") and "hi there" not in b.lower()


def test_active_email_follows_every_guideline():
    subj, b = _email()
    assert subj == "Interest in the Backend Engineer role at Orbit"
    assert b.count("My name is Alex Example") == 1
    assert "Hacker News \"Who is hiring?\" thread" in b and "December 2026" in b
    assert "considered for the Backend Engineer role" in b
    assert "work on AI agents for backend operations teams" in b
    assert "starting in May 2027" in b and "international relocation" in b and "subject to work authorization" in b
    assert "attached my resume" in b and GITHUB in b
    assert "jobs.example.com" not in b                                  # no unnecessary raw URLs
    assert "Thank you very much for your time and consideration" in b
    assert b.rstrip().endswith(f"Best regards,\nAlex Example\nGitHub: {GITHUB}\nLinkedIn: {LINKEDIN}")
    assert ST.style_check(b, "Orbit", GITHUB, linkedin=LINKEDIN) == []
    assert 120 <= ST.word_count(b) <= 220


def test_two_or_three_verified_experiences_not_a_skill_list():
    _, b = _email()
    used = [e for e in EVIDENCE if e["phrase"] in b]
    assert 2 <= len(used) <= 3
    assert "My technical experience spans" not in b                      # the pitch is not pasted verbatim


def test_only_projects_on_the_attached_resume_are_cited():
    _, b = _email(projects={"proj.beta"})
    assert EVIDENCE[0]["phrase"] not in b                                 # alpha is not on this resume
    assert EVIDENCE[1]["phrase"] in b


def test_exploratory_email_never_implies_hiring():
    rec = _rec("EXPLORATORY_OUTREACH")
    subj, b = _email(rec=rec, co=_co(source="Hacker News: Launch HN"), sigs=SIG_LAUNCH, contact_name="Rita Lane")
    assert subj == "Future engineering opportunities at Orbit"
    assert "Launch HN post in August 2026" in b and "did not see a current opening" in b
    assert "future engineering opportunities" in b
    assert not O.OPENING_CLAIM_RX.search(b) and "role" not in b.split("\n\n")[1]


def test_design_degree_only_when_relevant():
    _, b = _email()
    assert "Interaction Design" not in b                                  # backend role, agent product
    _, b = _email(co=_co(product="Orbit is building AI-native CAD software for hardware engineers"))
    assert "Interaction Design" in b
    _, b = _email(rec=_rec(title="Full Stack Engineer"))
    assert "Interaction Design" in b


def test_nothing_unverified_enters_the_email():
    ev, problems = ST.load_evidence_from(
        [*EVIDENCE, {"id": "bad", "facts": ["proj.cand.b1"], "tags": ["ai"], "phrase": "did something unverified"},
         {"id": "nums", "facts": ["proj.beta.b1"], "tags": ["backend"], "phrase": "served 50,000 users"}], FACTS)
    assert [e["id"] for e in ev] == ["alpha", "beta", "gamma"] and len(problems) == 2
    _, b = _email(co=_co(product=None))
    assert "drawn to" not in b                                            # no product description: no invented reason


@pytest.mark.parametrize("name,product,want", [
    ("Literal Labs", "Literal Labs makes AI models small and fast enough to run on a phone, a laptop or a "
     "microcontroller, instead of in a data centre",
     "making AI models small and fast enough to run on a phone, a laptop or a microcontroller"),
    ("Zoo", "Zoo is an early-stage startup building AI-native CAD software for hardware engineers",
     "AI-native CAD software for hardware engineers"),
    ("Radar Labs", "Radar Labs helps teams fight fraud, optimize operations, and engage customers, powered by the "
     "most accurate signals", "helping teams fight fraud, optimize operations, and engage customers"),
    ("Acme", "Acme builds developer tools for data teams", "developer tools for data teams"),
    ("Acme", "Something unrelated", ""),
])
def test_interest_phrase_uses_the_company_own_words(name, product, want):
    assert ST.interest_phrase(name, product) == want


def test_style_check_catches_mechanical_or_risky_text():
    bad = "Hi there,\n\nYou are an amazing team. See https://jobs.example.com/1 now.\n\nBest,\nAlex\n"
    p = ST.style_check(bad, "Orbit", GITHUB)
    assert any("greeting" in x for x in p) and any("Hi there" in x for x in p)
    assert any("raw URLs" in x for x in p) and any("flattering" in x for x in p)
    assert any("length" in x for x in p) and any("thanks" in x for x in p)
    _, good = _email()
    assert ST.style_check(good + good.split("\n\n")[1] + "\n", "Orbit", GITHUB) != []      # repeated sentence


def test_length_stays_near_the_target_with_long_inputs():
    long_ev = [{**e, "phrase": e["phrase"] + " and documented every step for the rest of the team in detail"}
               for e in EVIDENCE]
    _, b = _email(profile=_profile(evidence=long_ev), rec=_rec(title="Full Stack Engineer"))
    assert ST.word_count(b) <= 220


def test_regenerate_keeps_records_the_user_edited(synthetic_cfg):
    from job_agent.db import Repo
    from job_agent.outreach_recommend import regenerate_previews
    repo = Repo(synthetic_cfg.path(synthetic_cfg.paths.db))
    cid = O.upsert_company(repo, name="Orbit", website="https://orbit.example.com", product="Orbit is a startup")
    ct = O.add_contact(repo, cid, name="", role="x", email="rita@orbit.example.com",
                       email_source_url="https://orbit.example.com/about")
    oid = O.create_outreach(repo, "2026-12-15", cid, ct, "EXPLORATORY_OUTREACH")
    with repo.tx():
        repo.conn.execute("UPDATE outreach SET body='my own words', review_status='DRAFTED_LOCAL' WHERE id=?", (oid,))
        O.audit(repo, "dashboard", "outreach_edit", "outreach", oid, "local")
    out = regenerate_previews(synthetic_cfg, repo)
    assert out == [{"id": oid, "company": "Orbit", "result": "kept: edited by you"}]
    assert repo.conn.execute("SELECT body FROM outreach WHERE id=?", (oid,)).fetchone()[0] == "my own words"

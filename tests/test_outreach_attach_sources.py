"""Resume attachment + signature (Gmail read-back check), the 'right person' line, multidisciplinary background for
design companies, and source attribution for outreach and applications. Synthetic data only; Gmail is faked."""
from __future__ import annotations

import base64

import pytest

from job_agent import attribution as AT
from job_agent import outreach as O
from job_agent import outreach_style as ST
from job_agent.db import Repo
from job_agent.mail import drafts as D
from job_agent.util import sha256_file

DAY, AV = "2026-12-15", "2027-05"
GITHUB, LINKEDIN = "https://github.com/example-user", "https://www.linkedin.com/in/example-user"
FACTS = {"proj.alpha.c1": {"status": "user_confirmed", "text": "Built an agent runtime with FastAPI."},
         "proj.beta.b1": {"status": "approved_master", "text": "Owned a Java checkout service with RabbitMQ."}}
EVIDENCE = [
    {"id": "alpha", "facts": ["proj.alpha.c1"], "tags": ["ai", "agents", "backend", "design"],
     "phrase": "built an agent runtime with FastAPI, Pydantic validation, webhook signature checks and retries",
     "short": "built an agent runtime with FastAPI"},
    {"id": "beta", "facts": ["proj.beta.b1"], "tags": ["backend", "infra", "design"],
     "phrase": "owned a Java checkout service that publishes order events to RabbitMQ"},
]


def _profile(**kw):
    ev, _ = ST.load_evidence_from(EVIDENCE, FACTS)
    base = dict(name="Alex Example", intro="My name is Alex Example, and I am currently pursuing a Master's degree "
                "in Computer Science at Example University.", github=GITHUB, linkedin=LINKEDIN,
                design_degree="graduate degree in Interaction Design", relocation_international=True,
                pitch="I build practical AI products.", evidence=ev, attachment_name="Alex_Example_Resume.pdf",
                disciplines=["landscape architecture", "interaction design", "computer science"])
    return ST.Profile(**{**base, **kw})


class Row(dict):
    def keys(self):
        return super().keys()


def _rec(cat="ACTIVE_HIRING"):
    return {"category": cat, "job_title": "Software Engineer" if cat == "ACTIVE_HIRING" else None,
            "job_url": "https://jobs.example.com/1" if cat == "ACTIVE_HIRING" else None, "job_requirements": ""}


def _co(product="Orbit is a startup building AI agents for backend operations teams"):
    return Row(name="Orbit", product=product, notes="", tech_alignment="",
               discovery_source="Hacker News: Who is hiring? (Dec 2026)")


def _email(rec=None, co=None, contact=None, profile=None):
    return ST.compose(rec or _rec(), co or _co(), contact if contact is not None else Row(name="", role="Founder"),
                      [{"kind": "founder_post", "signal_date": "2026-12-03", "summary": "p"}], profile or _profile(),
                      "May 2027")[1]


# ------------------------------------------------------------------ signature
def test_one_signature_with_both_links_and_none_in_the_body():
    b = _email()
    text, sig = ST.split_signature(b)
    assert sig == f"Best regards,\nAlex Example\nGitHub: {GITHUB}\nLinkedIn: {LINKEDIN}"
    assert "github.com" not in text and "linkedin.com" not in text
    assert "GitHub and LinkedIn profiles are linked below" in text
    assert ST.style_check(b, "Orbit", GITHUB, linkedin=LINKEDIN) == []


def test_signature_is_idempotent_and_duplicates_are_flagged():
    b = _email()
    assert ST.with_signature(b, _profile()) == b and ST.with_signature(ST.with_signature(b, _profile()),
                                                                       _profile()) == b
    doubled = b.rstrip() + "\n\n" + ST.signature(_profile()) + "\n"
    assert "duplicate signature" in ST.signature_check(doubled, GITHUB, LINKEDIN)
    in_body = b.replace("Thank you very much", f"See {GITHUB}. Thank you very much")
    assert any("repeated in the body" in p for p in ST.signature_check(in_body, GITHUB, LINKEDIN))


def test_linkedin_is_never_guessed(tmp_path):
    class Cfg:
        class paths:
            facts = "facts.yaml"

        def path(self, p):
            return tmp_path / p
    ans = {"identity": {"first_name": {"value": "Alex", "status": "user_confirmed"},
                        "last_name": {"value": "Example", "status": "user_confirmed"},
                        "github": {"value": GITHUB, "status": "user_confirmed"},
                        "linkedin": {"value": "https://www.linkedin.com/in/guess", "status": "candidate"}},
           "outreach": {"intro": {"value": "Hi.", "status": "user_confirmed"}},
           "education": [{"degree": "M.S. in Computer Science", "dates": "2025 - 2027", "status": "user_confirmed"},
                         {"degree": "Bachelor of Landscape Architecture", "dates": "2019 - 2023",
                          "status": "user_confirmed"}]}
    p = ST.load_profile(Cfg(), ans)
    assert p.linkedin == "" and any("LinkedIn" in x and "never guess" in x for x in p.problems)
    assert p.attachment_name == "Alex_Example_Resume.pdf"
    assert p.disciplines == ["landscape architecture", "computer science"]


# ------------------------------------------------------------------ politeness + personalization
def test_right_person_line_only_when_hiring_role_is_not_shown_on_the_source():
    assert ST.REDIRECT in _email(contact=Row(name="", role="Founder", role_status="ROLE_ON_SOURCE"))
    assert ST.REDIRECT_EXPLORATORY in _email(rec=_rec("EXPLORATORY_OUTREACH"))
    recruiter = Row(name="Rita Lane", role="Technical Recruiter", role_status="ROLE_ON_SOURCE")
    assert ST.REDIRECT not in _email(contact=recruiter)
    unconfirmed = Row(name="Rita Lane", role="Technical Recruiter", role_status="UNVERIFIED")
    assert ST.REDIRECT in _email(contact=unconfirmed)
    b = _email()
    assert "wrong" not in b.lower() and "unverified" not in b.lower()


def test_design_company_gets_the_multidisciplinary_background():
    b = _email(co=_co("Orbit is building AI-native CAD software for hardware engineers"))
    assert "landscape architecture, interaction design, and computer science" in b
    assert "designer's perspective as well as engineering experience" in b
    assert "landscape architecture" not in _email()                       # not for a non-design product


def test_concise_project_descriptions_are_preferred():
    b = _email()
    assert "built an agent runtime with FastAPI" in b and "webhook signature checks" not in b
    assert ST.load_evidence_from([{**EVIDENCE[0], "short": "shipped 40 agents"}], FACTS)[0] == []  # no new numbers


# ------------------------------------------------------------------ attachment + Gmail read-back
@pytest.fixture
def ready(tmp_path):
    repo = Repo(tmp_path / "db.sqlite3")
    p = tmp_path / "resume_v7_internal.pdf"
    p.write_bytes(b"%PDF-1.4 synthetic")
    repo.conn.execute("INSERT INTO jobs(id, employer, employer_norm, title, first_seen_at, status) "
                      "VALUES ('j','x','x','t','2026-12-01','ELIGIBLE')")
    repo.add_artifact(job_id="j", version=1, cache_key="k", pdf_path=str(p), pdf_hash=sha256_file(p),
                      validation_status="PDF_VALIDATED")
    cid = O.upsert_company(repo, name="Acme AI", website="https://www.acme.ai",
                           product="Acme AI is building AI agents for support teams", country="US")
    ct = O.add_contact(repo, cid, name="Jane Doe", role="Founder", email="jane@acme.ai",
                       email_source_url="https://acme.ai/team")
    assert O.verify_contact(repo, ct, lambda u: "<p>Jane Doe, Founder and CEO. Write to jane@acme.ai</p>")[0]
    oid = O.create_outreach(repo, DAY, cid, ct, "EXPLORATORY_OUTREACH")
    prof = _profile(evidence=[{**e, "tags": ["ai", "agents"]} for e in _profile().evidence], disciplines=[])
    chk = O.prepare_local_draft(repo, oid, prof, AV, {"path": str(p), "sha256": sha256_file(p), "version": "v7"})
    assert chk.ok, chk.problems
    return repo, oid, p


class FakeDrafts:
    def __init__(self, tamper=None):
        self.store, self.n, self.tamper = {}, 0, tamper

    def create(self, raw):
        self.n += 1
        got = D.parse_raw(base64.urlsafe_b64encode(raw).decode())
        self.store[f"d{self.n}"] = self.tamper(got) if self.tamper else got
        return {"draft_id": f"d{self.n}", "message_id": "m", "thread_id": "t", "link": "L"}

    def get(self, did):
        return self.store.get(did)

    def update(self, did, raw):
        self.store[did] = D.parse_raw(base64.urlsafe_b64encode(raw).decode())
        return {"draft_id": did, "message_id": "m", "thread_id": "t", "link": "L"}


def test_draft_attaches_the_real_pdf_under_the_external_name_and_is_read_back(ready):
    repo, oid, p = ready
    c = FakeDrafts()
    d = O.push_gmail_draft(repo, oid, c, AV)
    att = c.store["d1"]["attachments"]
    assert [a["filename"] for a in att] == ["Alex_Example_Resume.pdf"] and att[0]["sha256"] == sha256_file(p)
    assert d["check"]["ok"]
    rec = repo.conn.execute("SELECT * FROM outreach WHERE id=?", (oid,)).fetchone()
    assert rec["draft_verified_at"] and rec["resume_path"] == str(p) and rec["resume_version"] == "v7"
    with pytest.raises(ValueError):                                      # never a second draft
        O.push_gmail_draft(repo, oid, c, AV)
    assert c.n == 1


@pytest.mark.parametrize("tamper,problem", [
    (lambda g: {**g, "attachments": []}, "no PDF attached"),
    (lambda g: {**g, "attachments": g["attachments"] * 2}, "2 attachments"),
    (lambda g: {**g, "attachments": [{**g["attachments"][0], "filename": "resume_v7_internal.pdf"}]}, "expected"),
    (lambda g: {**g, "attachments": [{**g["attachments"][0], "sha256": "0" * 64}]}, "SHA-256"),
])
def test_read_back_catches_a_wrong_attachment(ready, tamper, problem):
    repo, oid, _ = ready
    d = O.push_gmail_draft(repo, oid, FakeDrafts(tamper), AV)
    assert not d["check"]["ok"] and any(problem in x for x in d["check"]["problems"])
    assert repo.conn.execute("SELECT draft_verified_at FROM outreach WHERE id=?", (oid,)).fetchone()[0] is None


def test_build_mime_refuses_non_pdf(tmp_path):
    p = tmp_path / "r.pdf"
    p.write_bytes(b"not a pdf")
    with pytest.raises(ValueError):
        D.build_mime("a@b.co", "s", "b", p, sha256_file(p), "o", attachment_name="X_Resume.pdf")


# ------------------------------------------------------------------ source attribution
def test_contact_source_checks_are_separate_and_never_claim_deliverability(ready):
    repo, oid, _ = ready
    r = O.queue(repo, DAY)[0]
    checks = {c["check"]: c for c in r["checks"]}
    assert checks["Email source"]["ok"] and checks["Company domain"]["ok"]
    assert r["identity_status"] == "NAME_ON_SOURCE" and r["role_status"] == "ROLE_ON_SOURCE"
    assert checks["Deliverability"]["ok"] is None and "never sends test emails" in checks["Deliverability"]["label"]
    assert "jane@acme.ai" in r["source_excerpt"]
    assert "Unknown" in AT.outreach_checks({"contact_email": None})[1]["label"]


def test_authored_post_without_a_name_and_unstated_role():
    c = AT.contact_checks("Acme | Remote | email ops@x.io", name="", role="Author of the company's hiring post",
                          email="ops@x.io", authored=True)
    assert c["identity_status"] == "SOURCE_AUTHOR" and c["role_status"] == "UNVERIFIED"
    c = AT.contact_checks("nothing here", name="Bo Li", role="CTO", email="bo@x.io", authored=False)
    assert c["identity_status"] == "UNVERIFIED" and c["source_excerpt"] == ""


def test_platform_labels_and_unknowns():
    assert AT.platform("greenhouse:anthropic").startswith("Greenhouse")
    assert AT.platform("newgrad_list:simplify_newgrad") == "Simplify new-grad list"
    assert AT.platform("Hacker News: Launch HN") == "Hacker News: Launch HN"
    assert AT.platform(None, None) == "Unknown"
    s = AT.job_sources({"source": "ashby:x", "source_url": None, "canonical_apply_url": "https://a/1",
                        "first_seen_at": "2026-12-10T01:00:00Z"})
    assert s["listing_url"] is None and s["posted_at"] is None and s["discovered_at"] == "2026-12-10"


def test_markdown_export_carries_sources_and_checks(ready, tmp_path):
    repo, oid, _ = ready
    daily = O.export_markdown(repo, tmp_path, DAY)[0].read_text(encoding="utf-8")
    assert "Email found at: https://acme.ai/team" in daily and "Deliverability: Not checked" in daily
    assert "Attachment: Alex_Example_Resume.pdf" in daily and "not created (Gmail not authorized)" in daily


def test_analytics_by_source(ready):
    repo, *_ = ready
    a = AT.by_source(repo)
    assert a["jobs"][0]["discovered"] == 1 and a["jobs"][0]["response_rate"] == "n/a"
    assert a["outreach"][0]["sent"] == 0 and a["outreach"][0]["reply_rate"] == "n/a"

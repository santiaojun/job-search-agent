"""Synthetic outreach data for the dashboard's fixture mode (example.* domains; no real people or companies)."""
from __future__ import annotations

from pathlib import Path

from job_agent import outreach as O
from job_agent.util import sha256_file

DAY = "2026-12-15"
CANDIDATE = {"name": "Alex Example", "pitch": "I'm finishing an M.S. in Computer Science and build backend and "
                                              "AI systems end to end."}


def seed(repo, root: Path, available_from: str = "2030-06") -> None:
    if repo.conn.execute("SELECT COUNT(*) FROM outreach").fetchone()[0]:
        return
    pdf = Path(root) / "resume_fixture.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"%PDF-1.4\n% synthetic fixture resume\n%%EOF\n")
    repo.conn.execute("INSERT OR IGNORE INTO jobs(id, employer, employer_norm, title, first_seen_at, status) "
                      "VALUES ('fixture','Example','example','Fixture','2026-12-01','ELIGIBLE')")
    repo.add_artifact(job_id="fixture", version=1, cache_key="fixture", pdf_path=str(pdf),
                      pdf_hash=sha256_file(pdf), validation_status="PDF_VALIDATED")
    resume = {"path": str(pdf), "sha256": sha256_file(pdf), "version": "v1"}
    specs = [
        ("Orbit Agents", "https://orbit-agents.example", "ACTIVE_HIRING",
         {"title": "Software Engineer, New Grad", "url": "https://orbit-agents.example/careers/swe-new-grad",
          "posted_at": "2026-12-14", "requirements": "Python, TypeScript, LLM tooling", "experience": "0-2 years"},
         ("Rae Founder", "CTO", "rae@orbit-agents.example"), None),
        ("Ledgerline", "https://ledgerline.example", "HIRING_SIGNALS", None,
         ("Sam Lead", "Head of Engineering", "sam@ledgerline.example"),
         ("funding", "Ledgerline announced a $12M seed round", "https://news.example/ledgerline-seed", "2026-12-02")),
        ("Quiet Systems", "https://quiet-systems.example", "EXPLORATORY_OUTREACH", None,
         ("Kai Builder", "Founder & CEO", "kai@quiet-systems.example"), None),
        ("Nameless Robotics", "https://nameless-robotics.example", "HIRING_SIGNALS", None, None,
         ("launch", "Nameless Robotics launched its first product", "https://blog.nameless-robotics.example/launch",
          "2026-12-10")),
    ]
    for name, site, cat, job, person, signal in specs:
        cid = O.upsert_company(repo, name=name, website=site, product=f"{name} builds developer tools for teams",
                               country="US", location="San Francisco, CA", size="11-50", funding_stage="Seed",
                               tech_alignment="Its stack (Python, distributed services) matches my projects",
                               linkedin_url=f"https://www.linkedin.com/company/{name.lower().replace(' ', '-')}")
        if signal:
            O.add_signal(repo, cid, *signal)
        ct = None
        if person:
            ct = O.add_contact(repo, cid, name=person[0], role=person[1], email=person[2],
                               email_source_url=f"{site}/team", profile_url=f"{site}/team#{person[0].split()[0]}")
            O.verify_contact(repo, ct, lambda url, e=person[2]: e)
        oid = O.create_outreach(repo, DAY, cid, ct, cat, job=job, match_score=0.8,
                                match_reasons=["backend + AI projects match the product"],
                                uncertainties=["fixture data: not a real company"],
                                contact_reason=f"{person[0]} leads engineering" if person else "",
                                role_family="Backend", start_compat="compatible" if job else "")
        if ct:
            O.prepare_local_draft(repo, oid, CANDIDATE, available_from, resume)

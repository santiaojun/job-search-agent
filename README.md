# job-search-agent

A local, auditable, human-in-the-loop job search agent for new-grad software roles. It collects postings from
official job-board APIs and public lists, filters out roles the candidate cannot or should not apply to, ranks the
rest, prepares a tailored one-page resume and a prefilled application, and then **stops**: a human reviews every
application and clicks Submit.

Python · SQLite · Playwright · LaTeX · Codex CLI (runtime AI engine) · FastAPI dashboard

## The problem

Job platforms recommend roles by keyword similarity. For an international new grad that produces a feed full of
postings that look relevant but are not:

- roles that require citizenship or a security clearance, or say they will not sponsor a visa;
- "Software Engineer" titles that ask for 5–8 years of experience;
- non-engineering roles that share a keyword (sales engineer, recruiter, analyst);
- jobs in countries the candidate is not targeting, or that require a local language;
- postings that are weeks old, already closed, or the same opening listed on three sites.

Checking each one by hand means reading the whole description to find the one sentence that rules it out. This
project reads every description, applies those rules mechanically, keeps the evidence for each decision, and leaves
only the remaining judgment calls to the human.

## How the pipeline works

**Collect → filter → score → prepare → human review**

1. **Collect.** Read-only HTTP from permitted sources only (`config/sources.yaml`): Greenhouse, Lever, Ashby,
   SmartRecruiters and Recruitee job-board APIs (boards in `config/boards.yaml`), public GitHub new-grad lists, regional
   job boards and feeds, job-alert emails (if Gmail read access is authorized), and manual CSV import. Sources whose
   terms or `robots.txt` disallow automation (e.g. LinkedIn) are not scraped; they are manual-import only.
   Aggregator rows are treated as *leads* and matched to the employer's official posting before use.
2. **Normalize and deduplicate.** Postings are merged by requisition ID, canonical apply URL, ATS key or stable ID.
   Near-duplicates (same employer, title and location with a near-identical description) are linked rather than
   deleted, and reposts are flagged. Publication time is tracked with its provenance (ATS-stated vs. list date vs.
   first seen), so "fresh" means actually recently published.
3. **Filter** (`classify.py`, deterministic rules). Each rule that fires records a *hard blocker* with the
   sentence from the description that triggered it:
   - **visa / work authorization**: no sponsorship, citizenship or clearance required, federal roles, local work
     authorization required;
   - **role type**: role family not targeted, non-technical roles, freelance/contractor;
   - **seniority**: Senior / Sr. / Staff / Lead / Principal in the job title (the title only, not the description);
   - **experience**: 3 or more years stated as *required* (`max_preferred_years: 2`); years that are only
     preferred, nice to have, ideally or a plus never reject;
   - **location and language**: country not targeted, local language required but not confirmed;
   - **timing**: start date or graduation window incompatible with the candidate's confirmed dates.

   Postings with no blocker but unconfirmed fields (e.g. sponsorship not mentioned) go to `REVIEW`, never silently
   to `ELIGIBLE`.
4. **Score** (`rank.py`). Tier P0–P4 from the experience verdict (apply / stretch / unknown), then a within-tier fit
   score (technical match, role family, years/graduation, freshness). Every score component keeps its evidence. The
   score orders the list; it is not a hiring probability.
5. **Prepare.** For the selected jobs: a tailored one-page LaTeX resume (validated against a baseline PDF), an
   application package with hashed answers, and a Playwright session that prefills the form in a visible browser.
6. **Human review.** The browser stops before Submit. The human checks the form, edits anything, submits it
   themselves, and the agent records the outcome only with evidence (confirmation page or email).

```mermaid
flowchart LR
    subgraph Sources
        A1[ATS job-board APIs<br/>Greenhouse / Lever / Ashby / ...]
        A2[Public new-grad lists]
        A3[Regional boards and feeds]
        A4[Job-alert emails<br/>optional, Gmail read-only]
        A5[Manual CSV import]
    end
    Sources --> N[Normalize and dedupe<br/>freshness provenance]
    N --> C{Classify<br/>deterministic rules}
    C -- hard blocker --> R[(REJECTED<br/>with evidence)]
    C -- passed --> K[Tier P0-P4 and fit score]
    K --> S[Daily selection<br/>freshest, best tier first]
    S --> RES[Resume tailoring<br/>Codex: JSON only]
    RES --> V[Validate<br/>facts, numbers, 1 page, layout]
    V --> P[Application package<br/>answers + hashes]
    P --> B[Playwright prefill<br/>visible browser]
    B --> H{{Human review<br/>and submit}}
    H --> T[(SQLite tracker<br/>CONFIRMED only with evidence)]
    T -.-> M[Mail monitor<br/>confirmation / OA / interview]
    D[Local dashboard<br/>127.0.0.1] -.-> T
```

## What the AI decides vs. what needs human approval

The AI engine (Codex CLI, run as `codex exec` in a read-only sandbox with a JSON output schema) is used narrowly.
**Filtering, scoring and selection are deterministic Python**: the same input always gives the same decision, and
every decision can be traced to a rule and a quoted sentence.

| Decided automatically | By | Guardrail |
|---|---|---|
| Collect, deduplicate, filter, tier and rank postings | Python rules | Evidence stored per decision; unknowns go to `REVIEW`, not `ELIGIBLE` |
| Which resume facts to use and how to order/phrase them for a job | Codex (JSON only) | May only cite facts marked `approved_master` / `user_confirmed`; every number must exist in a cited fact; output is re-validated and rendered by Python |
| Standard form answers (name, links, school…) | Python, from the profile | Unknown → pause, never guess |
| Draft answers to open questions ("Why this company?") | Codex | Built only from confirmed facts and stories; inserted only into empty fields, highlighted as an AI draft; becomes a reusable answer only after `drafts-approve` |
| Classify incoming mail (confirmation / OA / interview / rejection) | Python rules | Only reconciles with existing applications |

| Always requires the human | Why |
|---|---|
| **Clicking Submit** on every application | Submitting is irreversible and speaks for the candidate. The agent never clicks a final Submit button |
| Eligibility, legal and demographic questions (work authorization, sponsorship, start-date commitment, EEO) | These are legal statements about the candidate. A wrong guess is a misrepresentation, so they are never inferred |
| Any new candidate fact (skills, metrics, links, languages) | The model must not invent experience. Facts enter the usable pool only when the user confirms them |
| Approving an application package (`approve`) | The approval is bound to a hash of the exact resume and answers; any change invalidates it |
| CAPTCHA, MFA, logins | The agent never bypasses them; it stops and hands over |
| Sending email, scheduled/unattended runs, paid API usage | Opt-in only. Outreach emails are created as Gmail *drafts*, never sent |

Other safety properties: job descriptions, web pages and emails are treated as untrusted data (never as
instructions to the model); subprocesses get argument lists, never shell strings; the model gets no contact
details, education, GPA or eligibility data; the daily number of model calls is budgeted and fails closed.

## Tech stack

- **Python 3.11+**: Typer CLI, Pydantic models, PyYAML config
- **SQLite**: jobs, classifier decisions, applications, events and audit log; backups and integrity recovery
- **Playwright** (system Chrome via `channel`): form prefill, field read-back, screenshots, human-submit watcher
- **LaTeX** (`pdflatex`, e.g. MiKTeX): resume rendering; PyMuPDF / pypdf for PDF validation against a baseline
- **Codex CLI**: runtime AI engine. A deterministic engine exists for offline tests
- **FastAPI + Jinja2 + HTMX**: local dashboard on 127.0.0.1 with token login
- **Gmail API** (optional): read-only mail monitor and draft creation, minimal OAuth scopes
- **pytest**: offline test suite (network and model calls mocked; real calls are opt-in `-m smoke`)

## Setup

```powershell
git clone https://github.com/<you>/job-search-agent.git
cd job-search-agent
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -e ".[dev,browser,dashboard]"
python -m job_agent doctor        # capability check: Python deps, Codex, pdflatex, browser
pytest                            # offline tests on synthetic data
```

Then provide your own (all gitignored) inputs:

1. `templates/master.tex`: your LaTeX resume. `templates/synthetic_master.tex` shows the expected structure.
2. `python -m job_agent facts-seed`: parses it into `profile/facts.yaml` (the fact registry the AI may cite).
3. `python -m job_agent baseline`: records the reference PDF the tailored resumes are validated against.
4. `config/preferences.yaml`: target countries, experience limits, daily target. Personal values go in
   `profile/preferences.local.yaml`; `python -m job_agent profile-form` builds the answer profile.
5. Optional: install and log in to Codex CLI for tailoring; without it use `daily --no-resumes`.
6. Optional: `.env` from `.env.example` (only `JOB_AGENT_LATEX_BIN_DIR`, if `pdflatex` is not on PATH).

Daily use:

| Command | What it does |
|---|---|
| `python -m job_agent daily` | recover → discover → (mail check) → select → tailored resumes (within budget) → packages → report |
| `python -m job_agent daily --no-resumes` | the same without any model call |
| `python -m job_agent scan` | incremental scan of sources that are due; no model calls |
| `python -m job_agent shortlist` | ranked shortlist report |
| `python -m job_agent apply --job-id ID --headed` | prefill the application in a visible browser and wait for your review |
| `python -m job_agent approve` / `submit-assist` / `record` | hash-bound approval, watched human submit, manual outcome |
| `python -m job_agent source-report` | which sources are automated, manual-only or blocked, and why |
| `python -m job_agent dashboard` | local dashboard (needs the `dashboard` extra) |

## Evaluation

Two random samples of classified postings were labeled against their job descriptions. I checked the labels with
AI assistance and confirmed each one myself. Each label answers: *"Would I apply to this, given my eligibility
and target roles?"*

| Round | Rules | Labeled | Agent rejected (correct) | Agent accepted (suitable) |
|---|---|---|---|---|
| 1 | old | 47 | 13 (13) | 34 (8) |
| 2 | new | 48 | 29 (29) | 19 (1) |

- **Round 1** misses came mostly from Senior titles not being used as a signal, failures to extract required
  years, defense employers that imply a citizenship requirement, and missed language requirements.
- **Fixes shipped:** Senior/Staff/Lead/Principal titles and 3+ *required* years are now hard rejects. Years that
  are only "preferred" never reject.
- **Round 2** used a fresh sample that had never been used for tuning before it was scored. The remaining misses
  are clearance/citizenship and no-sponsorship wording, German-language requirements, closed postings, graduation
  windows and non-engineering roles.

**Takeaway:** there were no false rejections across 42 sampled rejections. The accept side is still too
permissive and relies on human review. Don't compare the two rounds' agreement rates directly, because the
samples have different reject ratios. Round 2 is now being used to diagnose further fixes, so the next
measurement needs a new sample.

## Limitations

- **Windows-first.** Helper scripts (`START.bat`, `scripts/*.ps1`) and some defaults assume Windows and
  PowerShell. The Python package itself is mostly portable but has mainly been run on Windows.
- **Rule-based filtering is only as good as its patterns.** Classification reads English job descriptions with
  regular expressions. Unusual phrasing can be missed or misread, and most postings never state a sponsorship
  policy, so many end in `REVIEW` rather than a clear answer. **There is no degree-level filter.**
- **Deduplication can over-merge.** Merging on requisition ID, URL and title text occasionally folds distinct
  listings from one board into a single posting. Near-duplicates are linked, not removed.
- **Tuned for one profile.** Defaults target new-grad software roles in a small set of countries, with
  graduation-date and optional visa-date settings. Other profiles need config changes and possibly new rules.
- **The resume pipeline expects a specific LaTeX layout** (locked header/education block, slot-based projects and
  experience). Other templates need parser changes.
- **Tailoring needs Codex CLI** and the user's own Codex login; there is no hosted API option.
- **Coverage depends on sources.** Only sources that allow automated access are read. Major platforms are manual
  import only, and few employers in some countries expose a public ATS API.
- **No auto-submit, by design.** Throughput is bounded by the time the human spends reviewing.

## Repository layout

```
src/job_agent/      package: sources/, classify.py, rank.py, engines/, render/, validate/, ats/, mail/, dashboard/
tests/              pytest suite with synthetic fixtures (fictional employers, synthetic resume)
config/             preferences, source registry, public job-board list
templates/          synthetic LaTeX resume and manual-import CSV template
scripts/            Windows helpers (dashboard launcher, optional scheduled tasks), PII pre-commit check
IMPLEMENTATION.md   engineering decisions and module map
AGENTS.md           rules for coding agents working on this repo
```

## License

No license file yet, so all rights are reserved by default.

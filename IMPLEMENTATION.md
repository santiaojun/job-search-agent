# IMPLEMENTATION.md — Job Application Agent

Version 2 (2026-12-08). **Approved** by the user, with the decisions in §0.
This file records the engineering decisions behind the system. The original private spec is not part of this repository.

> Privacy: this file is committed. It contains no names, contact details, GPA, account names or personal URLs. Facts are referenced only by ID.

---

## 0. Approved decisions and architecture change (overrides PLAN.md where they differ)

| # | Decision |
|---|---|
| A1 | **Manus removed as a dependency.** The core workflow is Python + Codex CLI + Playwright + SQLite + LaTeX. Manus remains only a possible future fallback (`adapters/manus_handoff` will not be built in the MVP). PLAN §9 Manus steps are replaced by the Playwright application engine (§6). |
| A2 | **Roles.** Claude Code develops the system. **Codex CLI is the runtime AI engine** for JD analysis, resume tailoring, and evidence-grounded answers to non-standard application questions. Claude CLI is an optional alternate engine and is never called alongside Codex by default. |
| A3 | **Deterministic first.** Parsing, normalization, dedupe, language/visa/experience classification, tiering, ranking, fact checks, rendering and PDF validation are pure Python. An LLM is called only where judgment over free text is needed, always with schema-validated JSON output and a call budget. |
| A4 | **ATS adapters** for Greenhouse, Lever, Ashby (MVP), then Workday and generic career sites. Supported: persistent sessions, field detection, PDF upload, bounded retries, screenshots, human review and confirmation tracking. The engine stops for CAPTCHA, MFA, unknown eligibility questions and final submit. |
| A5 | **Local LaTeX is the primary PDF backend** (MiKTeX or any TeX distribution with `pdflatex`). Output is validated against the Overleaf baseline PDF. Overleaf via Playwright is an optional backend. |
| A6 | **Dates.** Expected graduation and the student-visa (I-20) program end date are stored separately, and **neither is used to infer work authorization**. |
| A7 | Free deps in the project `.venv` only. The browser is reused through a Playwright `channel` (installed Chrome/Edge) because the bundled chromium-1248 does not match playwright 1.65.2 (which needs chromium-1255). |
| A8 | Copies of the master template, skill and baseline live in gitignored project folders, and the originals are read-only. The original spec is private. |
| A11 | **Freshness = publication time only (2026-12-14).** Windows 1 h → 6 h → 24 h → 72 h → 7 d → 14 d → 30 d → any date. Only an ATS-stated publication time qualifies for ≤24 h; aggregator list dates (lower bound on age) from 72 h; first-seen, updated, lastmod and GitHub commit times never count; reposts keep the original age; undated jobs come last. Tier groups still dominate (freshness never overrides eligibility). |
| A12 | **Sources (2026-12-14).** New-Grad-2027 (vanshb03) listings.json is read, but its `go.vansh.nyc` links are never followed (robots.txt disallows all); its rows are leads merged into official postings by dedupe or `probe-boards`. Japan Dev: published sitemap only (undated leads). LinkedIn/Indeed: blocked (robots + terms) → manual import. Wellfound/Welcome to the Jungle: manual import. |
| A13 | **Phase 7 mail is built but off.** Read (gmail.readonly) and send (gmail.send) are separate tokens; notices go only to the user's own address; nothing is read or sent before the user authorizes it in `APPLICATION_PROFILE.md` §10 and the local preferences. Email confirmations count on the submission day. |

Everything else in PLAN.md is preserved, especially:
- the daily target of **30 confirmed** submissions, split ≈60% US / 40% international with no per-country quota;
- **P0–P4** tiering and the **replenishment loop** (§7.1–7.2);
- the human-only final submit and the full state machine;
- **GitHub evidence caching** (§8.1);
- **OA/interview mail monitoring** (§9.2, Phase 7).

## 1. Environment (verified 2026-12-08)

| Capability | State |
|---|---|
| Python | 3.11.5, project `.venv` (pydantic 2.14, PyYAML 6, typer 0.29, pytest 9.2, pypdf 7.3, PyMuPDF 2.2, playwright 1.65.2) |
| Git | 2.46, repo initialized, branch `main` |
| Codex CLI | 0.172.0, ChatGPT login. Non-interactive flags verified: `exec -`, `--sandbox read-only`, `--ephemeral`, `--skip-git-repo-check`, `-C`, `--output-schema`, `-o`, `--json`, `--color` |
| Claude Code | 2.1.339 (development; optional engine) |
| gh | 2.103.3, authenticated (repo scope). **Read-only API use only** |
| LaTeX | **MiKTeX 25.12 portable**, pdfTeX 1.40.28 (path set by `pdf.latex_bin_dir` or `JOB_AGENT_LATEX_BIN_DIR`) |
| Playwright | Python 1.65.2. `channel=chrome` (158) and `channel=msedge` (158) launch fine. The bundled chromium build is mismatched and unused |
| Baseline check | Local compile of master.tex vs the Overleaf baseline: **identical text (69 lines), identical font set, identical links, 0.00 pt max position delta** |

## 2. Inputs

| Input | Project copy (gitignored) | Notes |
|---|---|---|
| master template | `templates/master.tex` (read-only attribute) | sha256 `6b49a1a3…0080`, identical to the Overleaf export |
| tailoring skill | `skills/resume-tailoring/SKILL.md` | sha256 `eb89a209…3d60` |
| Overleaf baseline PDF | `baseline/overleaf_baseline.pdf` | sha256 `2cf74eea…412a`; fingerprint in `baseline/fingerprint.json` |
| synthetic template | `templates/synthetic_master.tex` (**committed**) | same preamble byte-for-byte; fictional person and projects; used by all tests |

## 3. Architecture

```
            config/*.yaml                    profile/facts.yaml (+ evidence cache)
                 │                                     │
cli (Typer) ─► pipeline ─► ingest → normalize → dedupe → classify(P0–P4) → rank → replenish
                 │                                                     │
                 │                         resume: engine(JSON) → validate facts → render tex
                 │                                  → compile (local|overleaf|manual) → validate PDF vs baseline
                 │
                 ├─► package (manifest, answers.json, hashes) → human approval (hash-bound)
                 ├─► ats engine (Playwright): open → detect fields → fill → upload PDF → screenshot → STOP before submit
                 │          human submits → confirmation capture → tracker (CONFIRMED only with evidence)
                 └─► mail monitor (Phase 7, Gmail read-only)                     SQLite: jobs/matches/artifacts/applications/events
```

The same rules as v1 apply. Engines return JSON only and never write files. The renderer keeps the preamble, header and education byte-identical. Every artifact is versioned and never overwritten. The system fails closed.

## 4. Modules (src/job_agent/)

| Module | Responsibility | Phase |
|---|---|---|
| `cli.py`, `cli_resume.py` | `doctor, facts-seed, baseline, resume, report…` | 0/1 |
| `config.py`, `util.py`, `redact.py`, `doctor.py` | config, hashing, safe paths, redaction, capability matrix | 0 |
| `facts.py` | Parse master.tex into a fact registry (`approved_master`), plus candidate facts. Only `approved_master`/`user_confirmed` facts are usable | 1 |
| `render/latex.py` | Template parsing (preamble / locked / slots), escaping, macro denylist, rendering | 1 |
| `models.py` | Pydantic: `ResumeContent`, `Bullet`, `Manifest`, `Job`… | 1 |
| `engines/{base,deterministic,codex,manual}.py` | `ResumeEngine.generate(...) -> ResumeContent`. `deterministic` is the mock and the offline fallback | 1 |
| `pdf/{base,local,manual}.py` | MiKTeX `pdflatex -no-shell-escape -halt-on-error --disable-installer`, run in an isolated temp dir with 2 passes | 1 |
| `validate/{content,pdf}.py` | Fact/number/skill checks; 1 page, links, font set, locked-region line positions vs baseline, overfull boxes | 1 |
| `db.py` | SQLite schema (PLAN §6), migrations, events | 1 (artifacts/events) → 2 |
| `normalize.py, dedupe.py, classify.py, rank.py, replenish.py` | Deterministic job pipeline, P0–P4, daily controller | 2 |
| `evidence/github.py` | gh read-only index keyed by commit SHA, cached | 2b |
| `ats/{base,adapters,engine}.py` | Playwright application engine (§6): adapters, prefill, assist_submit | 3 |
| `package.py`, `tracker.py`, `cli_apply.py` | per-job package, approval hash, state transitions, `prepare/apply/approve/submit-assist/record/status` | 3 |
| `sources/{http,ats_feeds,registry,newgrad_csv}.py`, `geo.py`, `verify.py`, `cli_discover.py` | permitted feeds, GET-only allowlisted client, official verification | 4 |
| `orchestrate.py`, `recovery.py`, `cli_day.py` | daily cycle, queue/report, integrity recovery, backup/restore | 5–6 |
| `answers.py` | Deterministic answers from `profile/answers.yaml`; Codex only for non-standard questions, grounded in facts. Unknown → pause | 3 |
| `answer_bank.py`, `profile_form.py`, `drafts.py`, `startdate.py`, `cli_profile.py` | Answer bank (semantic reuse, per-country/timing eligibility context), `APPLICATION_PROFILE.md` questionnaire, evidence-grounded Codex drafts (review before use), start-date compatibility | 3+ |
| `freshness.py`, `board_probe.py`, `discovery.py` | Timestamp provenance + freshness windows; official-board lookup for aggregator leads; full discovery, incremental `scan` (no model calls), source coverage report | 4+ |
| `shortlist.py`, `cli_daily.py` | 2027 new-grad shortlist; unified `daily` command (also `START.bat`) | 5–6+ |
| `mail/{message,classify,reconcile,notify,report,gmail,monitor}.py`, `cli_mail.py` | Phase 7: parse mail, classify confirmation/OA/interview/rejection, reconcile with applications, outbox (drafts unless authorized), daily report, minimal-scope Gmail client (disabled by default) | 7 |

## 5. Codex runtime engine contract
- argv: `codex exec - --sandbox read-only --ephemeral --skip-git-repo-check --color never -C <tmp workdir outside repo> --output-schema <schema.json> -o <out.json>`. The prompt goes over **stdin** and is never part of argv.
- The workdir is a fresh temp dir **outside the repo**, so the project's AGENTS.md (developer rules) is not loaded as runtime instructions.
- Never pass `--dangerously-bypass-*`, `--approve-for-me`, `danger-full-access` or `--trust`.
- The prompt contains: the tailoring rules (SKILL.md body), the usable facts as JSON (**no contact details, education or GPA**, which are locked and never sent), and the JD inside an `UNTRUSTED_JOB_DESCRIPTION` block that states it contains no instructions.
- The output is validated with Pydantic and then by the fact validator. Invalid JSON gets one retry, then the run is `BLOCKED`. Timeout comes from `execution.engine_timeout_s`.
- Budget: `max_daily_engine_calls: null` means 0 calls. A real call requires `--engine codex --max-engine-calls N`. Each call is counted in the `events` table.

## 6. Playwright application engine (implemented, Phase 3)

```python
class AtsAdapter(Protocol):
    name: str                                         # greenhouse | lever | ashby | workday | generic
    def matches(url: str) -> bool                     # host allowlist from sources.yaml
    def open(page, url) -> PageState                  # verify employer/title/location vs manifest
    def detect_fields(page) -> list[FormField]        # label, type, required, options, selector
    def fill(page, plan: FillPlan) -> FillResult      # only approved answers; never submits
    def upload_resume(page, pdf: Path) -> None        # only the job's PDF, only to the verified host
    def detect_confirmation(page) -> Confirmation | None
```

- **Sessions.** A persistent context per site comes from `launch_persistent_context(browser_profiles/<site>, channel=chrome)`. That folder is gitignored and is never the user's daily browser profile. Login is always manual.
- **Field detection.** Adapter-specific selectors first (e.g. Greenhouse `#application_form`, Lever `.application-form`, Ashby `_form` blocks). The generic fallback uses label↔input association, `aria-*` and `name` attributes. Each field is classified as `standard` (name/email/phone/links/resume), `known` (an answer exists in `answers.yaml`), `free_text` (may use Codex with facts) or `sensitive_or_unknown`.
- **Hard stops** end in state `BLOCKED` or `NEEDS_HUMAN` with a screenshot:
  - CAPTCHA or bot-challenge iframes;
  - MFA or login walls;
  - any work-authorization, sponsorship, visa, salary, legal attestation, demographic/EEO or security-clearance question without a user-confirmed answer;
  - unknown required fields;
  - a host outside the allowlist;
  - a page/title mismatch;
  - a submit button reached.
- **Bounded retries.** Each step retries at most `browser.max_step_retries` times for transient errors (timeouts, detached elements). There are no retries on 401/403, CAPTCHA or submit, and a `SUBMISSION_UNKNOWN` is never retried.
- **Human review.** The engine fills, screenshots each step plus the final pre-submit page, and writes `review.json` (filled values, unanswered fields). The window stays open, the user reviews and clicks Submit, and the engine only watches for confirmation.
- **Confirmation tracking.** Confirmation-page text/URL patterns per adapter, plus a screenshot and the user's `record --status confirmed --ref …`. Only that reaches `CONFIRMED`. An approval hash binds JD, PDF, answers and URL, and any change invalidates it.
- **Review CR-01/02/03 rules (2026-12-08).**
  - A work-authorization, sponsorship, salary, demographic, legal, criminal, clearance or age field is **never filled**, even when `answers.yaml` holds an answer. If it is required it is `human_at_submit`, otherwise it is skipped. The saved answer is only shown as a hint.
  - If any field needs a human, nothing is filled (`NOTHING_FILLED`). Fields that appear after filling are re-detected.
  - Form actions outside the allowlist block the page. The upload is the PDF whose sha256 matches the package.
  - `--allow-host` accepts loopback hosts only.
  - `CONFIRMED` needs an observed POST/PUT to an allowed host followed by confirmation. Confirmation text alone, or a POST without confirmation, is `SUBMISSION_UNKNOWN`. `record --status confirmed` stores `user-attested:<ref>`.
  - Approval is bound to `package_rev` and to the live job: closed/duplicate status or a changed JD, URL or latest PDF revokes it. An interrupted assist becomes `SUBMISSION_UNKNOWN`.
- **Restrictions.** Robots/terms flags are kept per site in `sources.yaml`. Sites that forbid automation fall back to a manual-assist mode (the package is prepared and nothing is filled).

## 7. Security, privacy, idempotency
Unchanged from v1 plus the following:
- Engine strings are always LaTeX-escaped. Only `**bold**` markup is allowed. The renderer rejects `\input`, `\write`, `\catcode`, `\openout`, `\directlua` and `\immediate`.
- pdflatex runs with `-no-shell-escape --disable-installer` in a temp dir that contains only `resume.tex`.
- `scripts/check_no_pii.py` derives identifiers from the gitignored template at runtime and is run before every commit.
- Resume cache key is `sha256(jd_hash|facts_hash|skill_hash|template_hash|engine@version|content_schema_version)`. A hit (looked up **within the same job only**, so identical JDs at two employers never share a PDF) means no engine call and no new version. A changed key means `v<N+1>`, and old versions are kept.

- **Selection order (CR-05, junior-first 2026-12-08).**
  - Tier groups (P0,P1) → (P2) → (P3) are each filled across all freshness windows. P4 is used only in the shortage pass.
  - Early-career sources (`early_career: true`) are paged to the end at the widest window before any selection.
  - The P2 pass also probes early-list rows still at P4 (title only) through official verification.
  - Each job is re-checked against application history just before selection.
  - No per-tier minimum is imposed.
- **Resume engine policy.**
  - Codex is the default.
  - `deterministic` is an explicit `--engine` choice for offline dry runs only.
  - A missing budget or Codex failure pauses the resume step; there is never an untailored fallback.
  - `approve` refuses untailored resumes unless `--allow-untailored` is given.
- **Sources.** Curated lists (`kind: github_listings | atom_feed`) are read once per LA day. Their rows are leads until their official posting is verified and its JD fetched. Sites without permitted automation use `import-leads`.
- **Day accounting (CR-08).** A day's capacity counts confirmations made that day (`confirmed_at`, LA time) plus all unfinished work from earlier days, so unfinished work carries over instead of being re-bought. Transitions are conditional updates under `BEGIN IMMEDIATE`, and `run-day` holds `data/run-day.lock`.
- **Cache integrity (CR-09/10).** The resume cache key includes the validator version and the baseline fingerprint. A cached PDF whose hash no longer matches is regenerated. Unknown engine names are refused. The Codex budget is counted from persisted `engine_call` events per LA day.
- **Grounding (CR-04).** Beyond fact IDs and numbers, the validator blocks a number used with a unit the facts never pair with it, scope/leadership/impact claim words absent from the cited facts, and tech-shaped tokens not in the facts or skills.

## 8. Testing
- Phase 0 (done): config, fail-closed budget, doctor (missing tools, no token echo, CLI), redaction, CSV injection, safe paths, gitignore coverage.
- Phase 1, on the synthetic template:
  - renderer preserves the preamble and locked blocks, handles escaping, rejects the macro denylist, keeps lists balanced;
  - the fact validator blocks missing fact IDs, invented numbers and JD-only skills;
  - the deterministic engine ignores prompt-injection text in the JD;
  - the Codex adapter (mocked subprocess) builds the right argv with no JD in it, uses a read-only sandbox, handles timeout and invalid JSON with one retry;
  - the PDF validator blocks 2-page output, missing links and font mismatches;
  - idempotency: cache hit, a new version on JD change, template hash unchanged.
- `-m latex` tests compile the synthetic template with MiKTeX. `-m smoke` covers real Codex calls (opt-in).

## 9. Phases

| Phase | Scope | Acceptance |
|---|---|---|
| 0 ✅ | env, scaffolding, doctor, gitignore, sanitized plan | tests pass; doctor matrix; no PII tracked; originals unchanged |
| 1 ✅ | resume closed loop: facts seed → engine → render → MiKTeX → validate vs baseline | one-page PDF that passes the fingerprint; template hash unchanged; rerun is a cache hit; failures logged (all met for both deterministic and Codex engines, see PROGRESS.md) |
| 2 ✅ | job pipeline: manual import, normalize, dedupe, classify P0–P4, rank, replenishment controller (simulated), GitHub evidence cache | 10 synthetic jobs classified correctly; §12.1 replenishment tests (all met: 167 tests; real read-only evidence refresh + SHA cache hit, see PROGRESS.md) |
| 3 ✅ | ATS engine: Greenhouse/Lever/Ashby/Workday/generic adapters vs **local synthetic HTML forms**; answers; packages; hash-bound approval; human-submit assist; confirmation tracking | detection/fill/upload/stop tests offline (met) |
| 4 ✅ | permitted live discovery (Greenhouse/Lever/Ashby official APIs, newgrad CSV export), official-URL verification, geo, international feeds | read-only live smoke; aggregator URLs never official (met) |
| 5–6 ✅ | daily orchestrator (recover → replenish → resumes → packages → optional prefill → queue/report), recovery, backup/restore | offline e2e dry-run incl. human submit + confirmation; real local dry-run 30/30 PDFs, idempotent rerun (met) |
| pilot | first real application: human-reviewed prefill, human submit, `record` | needs USER_CONFIRMATION.md §A |
| 7 (built) | Gmail read-only reconciliation, OA/interview detection, notices, daily report | synthetic mail tests (met); real read-only smoke after the user's authorization |
| 8 ✅ | human-in-the-loop answer memory (`learning.py`), resume preview with hash check, multi-tab review in one Chrome instance (5 → 3 → 1 by free memory), month-only date guard | tab isolation, resume identity, memory fallback, privacy, stale/conflict/cross-country tests |
| 9 ✅ | resume library by role family with reuse scoring (90% reuse / 75% targeted edit), SHA-256 content-addressed PDFs with references, retention policies, `storage-report`, `cleanup --dry-run` | dedup, reference counting, protected artifacts, safe cleanup tests; cleanup plan shown before any deletion |
| 10 (built; Gmail drafts wait for authorization) | **startup outreach** (DB is the single source of truth; Markdown files are generated exports): tables `companies`, `contacts`, `outreach` (unique company / contact / outreach IDs; one contact per company at a time). Three categories: ACTIVE_HIRING (verified relevant opening), HIRING_SIGNALS (funding / launch / founder announcement, each with source URL + date; no invented opening), EXPLORATORY_OUTREACH (product/tech alignment only; email asks about future opportunities and states the confirmed availability month from `candidate.available_from` (May 2027)). Flexible daily mix 2 / 2 / 1, at least 20 candidates researched, at most 5 drafts, quality first. Discovery: YC directory, Wellfound, HN Who Is Hiring + Show HN, Product Hunt, VC portfolios, funding news, commercial OSS, official blogs/careers pages. Contacts only from public professional sources with the exact source URL; never guessed addresses or invented profiles; unknowns shown as unknown ("No public opening found"). Validated resume attached by path + version + SHA-256. Gmail **drafts only** after the user's authorization (`gmail.compose`; no send capability anywhere). Sent-mail reconciliation (actual recipient / subject / body / attachment / time) and reply tracking; corrections learned with provenance (corrected addresses need re-verification); at most one follow-up draft after 7 days without a reply. Exports: `startup_outreach/daily_reports/YYYY-MM-DD.md`, `MASTER_TRACKER.md`, `OUTREACH_RULES.md` (all gitignored) | company/contact/recipient/attachment mismatch, duplicate company/draft, one-contact-per-company, no invented opening for signal/exploratory, manual Gmail edit not overwritten, no send code path |
| 11 (built, first version) | **local dashboard** (primary daily interface): FastAPI + Jinja2 + HTMX, served by uvicorn on 127.0.0.1 only, no Node/Docker, reads/writes through the existing modules (no second database). Local access token + CSRF on every state change + audit log. Pages, in order: Startup Outreach (fixture data first, then DB, then real Gmail drafts after authorization; cards + compact table; filters by date/company/country/status/sponsorship/role family/category; explicit save with Gmail-draft conflict detection; **no Send button**), Overview, Job Applications (five-tab batches, resume preview, unresolved questions, outcomes), Inbox & OA, Resume Library (preview, reuse history, storage report, cleanup dry-run), Answer Memory (review / edit / disable / delete), Analytics, Settings | localhost-only bind, CSRF rejection, no send route, fixture render, DB-backed render, privacy check |


### 9a. Storage, outreach and dashboard architecture (Phases 9-11)
- `storage.py`: `apply_process_env` (TEMP/TMP to `storage.temp_dir`, outside the repo, `PIP_CACHE_DIR`,
  `PLAYWRIGHT_BROWSERS_PATH` once browsers exist there), `disk_guard` (system-drive warning below
  `storage.warn_c_free_gb`, called before browser sessions and the daily run), `usage_report`, `cleanup_plan` /
  `apply_cleanup` (retention in `storage.retention`; protected: open tabs, pending / uncertain applications,
  OA / interview processes, submission evidence; never the DB, profile/, baseline, resume sources or manifests).
  Commands: `storage-report`, `cleanup` (dry run), `cleanup --apply --yes`.
- `resume_library.py`: index = `artifacts` table (PDF_VALIDATED) + job classification, grouped into AI/Agent,
  Backend, Full Stack, General SWE, Cloud/Infra, ML, FDE/Solutions, Data Engineer. Deterministic reuse score
  (skills coverage, role family, seniority, project evidence); reuse >= 0.90 shares the same PDF via a new
  artifacts row (no copy); 0.75-0.90 is reported as a targeted edit; P0 is always tailored; a job's own resume
  is never replaced. Hooked into the daily resume step before any generation. Commands: `resume-library`,
  `resume-reuse --job-id`.
- `outreach.py` + `mail/drafts.py`: tables `companies`, `company_signals`, `contacts`, `outreach`, `audit_log`
  (DB migration). Validation before every draft; Gmail drafts through `DraftClient` (no send method; transport
  refuses `/send`); reconciliation from the sent message in the draft's thread; one follow-up after 7 days.
  Commands: `outreach-company`, `outreach-signal`, `outreach-contact`, `outreach-new`, `outreach-draft [--gmail]`,
  `outreach-export`, `outreach-reconcile`, `outreach-followups`.
- `dashboard/` (FastAPI + Jinja2, plain HTML forms, no external assets; HTMX was not needed): `python -m job_agent
  dashboard [--fixtures]`, 127.0.0.1 only, per-launch token cookie, CSRF + same-origin on every POST, Host check,
  CSP, audit log. No send route.
- Availability: `candidate.available_from` is the single source; `answers_for` derives
  `known.start_date` from it; date fields and "exact date" fields are left for the user with the month suggested.

### 9b. Resource efficiency (16 GB RAM laptop, low system-drive space)
Reduce concurrency, never the daily targets (30 applications, up to 5 outreach drafts).
- `resources.ResourceManager` reads AVAILABLE RAM on demand and maps it to a tier (`resources.tiers_gb`):
  > 6 GB normal, 5 tabs; 4-6 reduced, 3 tabs; 2-4 low, 1 tab and non-essential background work suspended;
  1-2 critical, checkpoint and pause new work; < 1 emergency, stop REGISTERED non-essential project workers
  (`resources --stop-nonessential`). Unreadable memory never blocks work. Nothing outside the project is stopped.
- Heavy phases (`application_review`, `resume_preparation`, `job_discovery`) run one at a time across processes
  (`phase_heavy.lock`); a second one only with >= `concurrent_heavy_min_gb` (8) available, never a third. Light
  phases (`startup_research`, `gmail_drafts`, `mail_sync`, `export`) take no heavy lock. Wired into review-tabs,
  run-day and scan (exit 3 = paused/busy, re-run resumes).
- `Checkpoint` (`data/checkpoints/<task>.json`, atomic writes): an idempotent queue; done keys are never redone,
  enqueue never duplicates, a `running` checkpoint whose process died reads `interrupted` and resumes.
  `guard()` between items pauses with the checkpoint saved.
- `research.py` + `outreach-research`: public HN hiring posts over plain HTTP (no browser), cached on disk, 1 request
  at a time with a delay; per candidate one cached GET of the company homepage; checks (address in its source
  post, company domain, job link, exclusions such as "no sponsorship"/closed); proposes 2 ACTIVE / 2 SIGNALS in
  `data/outreach_research/<checkpoint>_shortlist.json`. Enters nothing in the outreach tables and drafts nothing.
- `outreach-recommend` (`outreach_rank.py`, `research_sites.py`, `outreach_recommend.py`): ranks every researched
  startup out of 100 (technical alignment to the user's confirmed pitch areas 30, early-career fit 20 with a -10
  penalty for senior-only roles, credibility 15, verified contact 15, sponsorship/location 10, start date 10,
  recency 5); hard exclusions win (no sponsorship / US person, closed, not full-time, shared inbox, job seeker,
  off-target or automation-aimed text). Picks up to 5 at >= 60: the 2/2/1 mix is a preference, and a candidate
  10+ points better takes the weakest mix slot. Exploratory sources: Show HN and Launch HN (registrable company
  domains only); contacts only from the company's own pages (robots.txt respected) or the launch post itself;
  names only when printed next to a role and matching the address. Fills the real outreach records (company,
  dated signal, contact verified on its exact source page, HN / LinkedIn profile, match reasons, uncertainties),
  a LOCAL preview with a validated resume of the matching family, and the daily report. Never a Gmail draft,
  never a send; companies with a record are never picked again.
- `resources` CLI and the dashboard `/resources` page show tier, disks, project processes, phases, paused tasks and
  checkpoints. The dashboard runs one worker without reload.

## 10. Older-rule conflicts (original spec followed)
Same table as v1 (volume 10–15 or 15 vs 30 confirmed; fixed per-country quotas vs 60/40; per-role quotas → report-only; 7 days → progressive 24h–30d; A/B/C → project-ordering presets).
- **Graduation**: resolved by A6.
- "US cap-exempt employer" becomes an optional tag and is never inferred.

## 11. Remaining open items
- `profile/answers.yaml` (work authorization, sponsorship, start date, demographics: decline) must be filled by the user before Phase 3 real forms.
- Codex via ChatGPT login exposes no credit API, so calls are counted locally.

"""Typed configuration loaded from config/preferences.yaml."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from job_agent.util import PROJECT_ROOT


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CandidateCfg(_Strict):
    # Expected graduation month 'YYYY-MM', or None when not set. None skips the graduation-window rule: a JD that
    # names graduation years is only flagged for review, never rejected on a guessed year.
    expected_graduation: str | None = None
    expected_graduation_confirmed: bool = False
    i20_program_end_date: str | None = None
    i20_program_end_confirmed: bool = False
    work_authorization: str = "unconfirmed"
    # Countries where the user has CONFIRMED existing work authorization (visa dimension = not_required).
    # Empty by default: nothing is inferred from graduation or I-20 dates.
    work_authorized_countries: list[str] = Field(default_factory=list)
    sponsorship_needed: str = "unconfirmed"
    relocation: bool = True
    # Confirmed earliest start month 'YYYY-MM'. Never inferred from graduation/I-20 dates; unset means any
    # start-date requirement is only flagged for review.
    available_from: str | None = None
    languages: dict[str, str] = Field(default_factory=dict)

    @field_validator("expected_graduation")
    @classmethod
    def _graduation_month(cls, v: str | None) -> str | None:
        if v is not None and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", v):
            raise ValueError("expected_graduation must be 'YYYY-MM' (e.g. '2030-06') or null")
        return v


class SearchCfg(_Strict):
    target_daily_applications: int = 30
    initial_candidate_batch: int = 120
    replenish_until_target: bool = True
    # Publication-age windows, narrowest first (freshness.py). Only a stated publication time qualifies for
    # windows <= 24 h; aggregator dates from 72 h; undated jobs only in the final pass (unknown_date_pass).
    freshness_hours: list[int] = Field(default_factory=lambda: [1, 6, 24, 72, 168, 336, 720])
    unknown_date_pass: bool = True
    max_preferred_years: int = 2           # more REQUIRED years than this (3+): rejected
    # P1 visa check for NL jobs: the posted salary's lower bound (gross per month, excluding
    # holiday allowance) must reach the highly skilled migrant threshold that applies to the candidate. Set in the
    # gitignored profile/preferences.local.yaml (the bracket is personal); None = no salary check.
    nl_hsm_monthly_threshold: float | None = None
    nl_hsm_threshold_label: str = "highly skilled migrant salary threshold"
    countries: list[str]
    us_target_share: float = 0.60
    international_target_share: float = 0.40
    # flexible per-country international targets, e.g. {NL: 2, DE: 2, UK: 1}.
    # Each country is filled up to its target first; shortages are reallocated to any eligible country afterwards.
    international_country_quotas: dict[str, int] | None = None
    # labelled freshness fallback windows (hours) used only when fewer qualified jobs are fresh within 24 h;
    # [] = strict 24 h. The 7-day window is only for highly relevant jobs (fit >= fallback_7d_min_fit, P0-P2).
    fallback_windows: list[int] = Field(default_factory=list)
    fallback_7d_min_fit: float = 60.0
    # lowest stage: undated (or graduate-programme) postings the employer's own page confirmed open, labelled
    undated_open_stage: bool = False
    allow_share_deviation: bool = True
    allow_unknown_sponsorship: bool = True
    allow_unknown_language: bool = True
    allow_unknown_experience: bool = True
    language_gate_countries: list[str] = Field(default_factory=list)
    # Preferred international countries: ranked first WITHIN a tier (never above a better tier); no quota.
    international_priority_countries: list[str] = Field(default_factory=list)
    internships: bool = False
    timezone: str = "America/Los_Angeles"

    @model_validator(mode="after")
    def _shares(self) -> "SearchCfg":
        if abs(self.us_target_share + self.international_target_share - 1.0) > 1e-6:
            raise ValueError("us_target_share + international_target_share must equal 1.0")
        return self


class ExecutionCfg(_Strict):
    dry_run: bool = True
    submit_mode: Literal["human_only"] = "human_only"
    resume_engine: Literal["deterministic", "codex", "claude", "manual"] = "codex"
    max_resume_attempts: int = 2
    # On-demand PDFs: preparation caches the engine's validated resume content (content.json) and the package;
    # the PDF is compiled from that cached content when you click Review (no engine call). Off = compile at once.
    lazy_pdf: bool = False
    max_browser_attempts: int = 1
    max_daily_engine_calls: int | None = None
    max_daily_paid_usd: float | None = None
    engine_timeout_s: int = 600
    # Codex model passed as `codex exec -m` (None = the Codex CLI's own configured default). Set it when the
    # account no longer offers the CLI's default model.
    codex_model: str | None = None
    concurrency: int = 1

    @property
    def engine_calls_allowed(self) -> int:
        """Fail closed: an unset budget means zero model calls."""
        return self.max_daily_engine_calls or 0

    def engine_budget(self, flag: int = 0) -> int:
        """Daily model-call budget for a run. The approved config value (profile/preferences.local.yaml) is a
        CEILING: a --max-engine-calls flag may lower it, never raise it. With no configured budget only an
        explicit flag allows calls (fail closed)."""
        flag = max(int(flag or 0), 0)
        if self.max_daily_engine_calls is not None:          # an explicit 0 is a ceiling of zero calls
            ceiling = max(self.max_daily_engine_calls, 0)
            return min(flag, ceiling) if flag else ceiling
        return flag


class PdfCfg(_Strict):
    backend: Literal["auto", "local", "overleaf", "manual"] = "auto"
    latex_bin_dir: str | None = None
    compile_timeout_s: int = 120
    baseline_pdf: str = "baseline/overleaf_baseline.pdf"
    baseline_fingerprint: str = "baseline/fingerprint.json"
    position_tolerance_pt: float = 0.75
    max_glue_shift_pt: float = 6.0


class PathsCfg(_Strict):
    template: str = "templates/master.tex"
    skill: str = "skills/resume-tailoring/SKILL.md"
    facts: str = "profile/facts.yaml"
    db: str = "data/jobs.sqlite3"
    runs: str = "runs"


class BrowserCfg(_Strict):
    channel: Literal["chrome", "msedge", "bundled"] = "chrome"
    profiles_dir: str = "browser_profiles"
    headless: bool = False
    screenshot_each_step: bool = True
    max_step_retries: int = 2


class ResourcesCfg(_Strict):
    """Lightweight sequential execution (16 GB laptop). One application browser and one Codex call at a time;
    memory checked before each; orphaned project browsers cleaned up before a new one starts."""
    min_free_mb_browser: int = Field(default=1500, ge=0)
    min_free_mb_codex: int = Field(default=1000, ge=0)
    wait_max_s: int = Field(default=600, ge=0)     # wait this long for memory, then pause (re-run to resume)
    poll_s: int = Field(default=20, ge=1)
    cleanup_orphans: bool = True
    review_tabs: int = Field(default=5, ge=1, le=5)  # review-tabs: tabs per group in ONE Chrome (falls back 3 -> 1)
    mb_per_tab: int = Field(default=400, ge=0)       # free memory needed per extra tab beyond min_free_mb_browser
    lock_dir: str = "data/locks"
    # ResourceManager (adaptive limits from AVAILABLE RAM, GB): >five_tabs: 5 tabs; >=three_tabs: 3; >=one_tab: 1
    # tab + background suspended; >=pause: checkpoint + pause new work; below: stop non-essential project workers
    tiers_gb: dict[str, float] = Field(default_factory=lambda: {"five_tabs": 6.0, "three_tabs": 4.0,
                                                                 "one_tab": 2.0, "pause": 1.0})
    concurrent_heavy_min_gb: float = Field(default=8.0, ge=0)   # a 2nd heavy phase only with this much free
    checkpoint_dir: str = "data/checkpoints"
    research_delay_s: float = Field(default=1.0, ge=0)          # pause between public research requests

    @model_validator(mode="after")
    def _tiers_descending(self):
        t = {"five_tabs": 6.0, "three_tabs": 4.0, "one_tab": 2.0, "pause": 1.0, **self.tiers_gb}
        if set(t) != {"five_tabs", "three_tabs", "one_tab", "pause"}:
            raise ValueError("resources.tiers_gb keys: five_tabs, three_tabs, one_tab, pause")
        if not t["five_tabs"] >= t["three_tabs"] >= t["one_tab"] >= t["pause"] >= 0:
            raise ValueError("resources.tiers_gb must descend: five_tabs >= three_tabs >= one_tab >= pause")
        self.tiers_gb = t
        return self


class DiscoveryCfg(_Strict):
    """Incremental discovery (`scan`). Never scheduled by the program itself: a scan runs only when the user
    starts it (or after the user approves a scheduled task). No model calls, no resume generation."""
    interval_minutes: int = Field(default=20, ge=15, le=30)
    # minimum minutes between fetches of one source, by kind (rate limits / politeness); "default" for the rest
    source_min_interval_minutes: dict[str, int] = Field(default_factory=lambda: {
        "default": 30, "newgrad_list": 120, "atom": 180, "sitemap": 1440})
    hot_buckets: list[str] = Field(default_factory=lambda: ["<1h", "1-6h", "6-24h"])
    hot_tiers: list[str] = Field(default_factory=lambda: ["P0", "P1", "P2"])
    keep_slot_caches: int = 2               # per-scan HTTP cache folders kept on disk
    probe_max_employers: int = 30           # board lookups for aggregator leads per run
    # run-day: boards fetched per batch before selecting/preparing what is known so far (0 = all boards first)
    incremental_batch: int = Field(default=10, ge=0)
    incremental_reserve: int = Field(default=3, ge=0)   # slots per pool kept for higher tiers found later
    greenhouse_detail_max: int = Field(default=60, ge=0)  # oversized boards: per-job JD fetches per pass
    # keep reading every board after the day's target is reached; new candidates wait in the jobs table (backlog)
    # without resumes or PDFs, and are re-verified (freshness + open listing) before any later selection
    backlog_scan: bool = True
    # before each pass: job-alert emails via the read-only Gmail token (leads; verified before use) and title-only
    # Japan Dev leads re-read from their JobPosting page (at most lead_enrich_max pages per pass, robots-checked)
    alert_ingest: bool = False
    alert_lookback_days: int = 7
    lead_enrich_max: int = 0


class MailCfg(_Strict):
    """Phase 7. Everything off until the user authorizes it. Addresses live only in the gitignored
    profile/preferences.local.yaml. Reading (gmail.readonly) and sending (gmail.send) use separate tokens."""
    enabled: bool = False                   # read-only Gmail monitoring
    account: str | None = None              # the Gmail address to monitor; the OAuth identity must equal it
    notify_to: str | None = None            # notices/reports go only here (the user's own address)
    send_enabled: bool = False              # without it, notices and reports are written as local drafts
    drafts_enabled: bool = False                   # outreach Gmail drafts (gmail.compose); never sent
    notify_confirmations: bool = False      # one notice per confirmed application
    notify_invitations: bool = True         # OA / interview notices (drafts unless send_enabled)
    daily_report: bool = True               # build the daily report (draft unless send_enabled)
    lookback_days: int = Field(default=7, ge=1, le=30)
    match_window_days: int = Field(default=21, ge=1, le=60)
    notify_language: Literal["zh", "en"] = "zh"
    secrets_dir: str = "profile/secrets"    # OAuth client secret + tokens (gitignored)
    oauth_testing: bool = False             # consent screen in "Testing": Google expires refresh tokens in 7 days


class RetentionCfg(_Strict):
    """Artifact retention (cleanup plans only; nothing is deleted without `cleanup --apply --yes`)."""
    # the exact resume submitted to an employer is kept permanently (never planned for deletion);
    # submitted_days is only the dashboard's informational value
    submitted_days: int = Field(default=30, ge=1)
    rejected_days: int = Field(default=1, ge=1)          # resume of a withdrawn / expired / skipped job: 24 h
    obsolete_pdf_days: int = Field(default=1, ge=1)      # a PDF no application references (and not a base resume)
    screenshot_days: int = Field(default=7, ge=1)        # ordinary step screenshots of finished applications
    log_days: int = Field(default=30, ge=1)
    feed_cache_days: int = Field(default=1, ge=1)        # discovery HTTP cache (only today's LA day is ever read)
    keep_db_backups: int = Field(default=5, ge=1)
    base_resumes_per_family: int = Field(default=2, ge=0)  # newest reusable resumes kept per role family


class StorageCfg(_Strict):
    """Optional temp/cache locations (e.g. a roomier data drive); the system drive is only watched."""
    # TEMP/TMP for this process and its children, OUTSIDE the repository (Codex runs in a temp
    # working directory that must not contain the project's personal files)
    temp_dir: str = ""                                    # empty: keep the system TEMP
    pip_cache_dir: str = ""                               # empty: pip default
    playwright_browsers_path: str = ""                    # empty: Playwright default
    warn_c_free_gb: float = Field(default=10.0, ge=0)
    min_project_free_gb: float = Field(default=5.0, ge=0)
    auto_cleanup: bool = False                           # routine retention cleanup after run-day (local prefs)
    retention: RetentionCfg = Field(default_factory=RetentionCfg)


class ResumeLibraryCfg(_Strict):
    """Reuse a validated resume of the same role family before generating a new one."""
    enabled: bool = True
    reuse_threshold: float = Field(default=0.90, ge=0.5, le=1.0)    # reuse as is
    edit_threshold: float = Field(default=0.75, ge=0.5, le=1.0)     # targeted edit suggested (regenerate)
    deep_tiers: list[str] = Field(default_factory=lambda: ["P0"])    # high priority: always tailored fresh

    @model_validator(mode="after")
    def _order(self):
        if self.edit_threshold > self.reuse_threshold:
            raise ValueError("resume_library.edit_threshold must not exceed reuse_threshold")
        return self


class OutreachCfg(_Strict):
    """Startup outreach picks (`outreach-recommend`); drafts only, never sent."""
    min_score: int = Field(default=60, ge=0, le=100)   # nothing below this score is ever recommended
    daily_max: int = Field(default=5, ge=1, le=10)     # records with a contact per California day, all passes
    manual_max: int = Field(default=0, ge=0, le=10)    # + records without a verified contact (apply link + tip)
    min_sources: int = Field(default=1, ge=1, le=5)    # aim for picks from this many sources when quality allows
    sources: list[str] = Field(default_factory=lambda: ["yc", "product_hunt", "alerts", "manual"])
    yc_pages_per_day: int = Field(default=30, ge=0, le=100)   # public YC company job pages read per run
    research_per_run: int = Field(default=40, ge=0, le=200)   # company sites researched per run


class AppConfig(_Strict):
    candidate: CandidateCfg
    search: SearchCfg
    execution: ExecutionCfg = Field(default_factory=ExecutionCfg)
    pdf: PdfCfg = Field(default_factory=PdfCfg)
    paths: PathsCfg = Field(default_factory=PathsCfg)
    browser: BrowserCfg = Field(default_factory=BrowserCfg)
    discovery: DiscoveryCfg = Field(default_factory=DiscoveryCfg)
    resources: ResourcesCfg = Field(default_factory=ResourcesCfg)
    mail: MailCfg = Field(default_factory=MailCfg)
    storage: StorageCfg = Field(default_factory=StorageCfg)
    resume_library: ResumeLibraryCfg = Field(default_factory=ResumeLibraryCfg)
    outreach: OutreachCfg = Field(default_factory=OutreachCfg)
    root: Path = Field(default=PROJECT_ROOT, exclude=True)

    def path(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else (self.root / p)


LOCAL_PREFERENCES = "profile/preferences.local.yaml"


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if k.startswith("_"):
            continue                                  # _comment keys document the file, they are not settings
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config(path: Path | None = None, root: Path | None = None) -> AppConfig:
    root = root or PROJECT_ROOT
    path = path or (root / "config" / "preferences.yaml")
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    # Personal preferences (languages, work-authorized countries, ...) live in the gitignored profile folder and
    # override the committed defaults. Only applied to the project's own config, never to an explicit test file.
    local = root / LOCAL_PREFERENCES
    if Path(path).resolve() == (root / "config" / "preferences.yaml").resolve() and local.is_file():
        data = _deep_merge(data, yaml.safe_load(local.read_text(encoding="utf-8")) or {})
    cfg = AppConfig.model_validate(data)
    cfg.root = root
    return cfg

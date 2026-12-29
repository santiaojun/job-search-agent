"""Daily replenishment controller (PLAN §7.2).

Goal: 30 CONFIRMED applications per America/Los_Angeles day, ~18 US / ~12 international (no per-country quota).
Only CONFIRMED counts. Active pipeline items (SELECTED..SUBMITTED) and SUBMISSION_UNKNOWN (reserved, never
auto-retried) occupy slots; FAILED/CLOSED/BLOCKED free them and trigger replacement search.
Search widens 1h -> 6h -> 24h -> 72h -> 7d -> 14d -> 30d -> any date (incl. unknown) per pool, paginates every permitted source with a persisted cursor,
then fills across pools. When everything is exhausted it reports the real gap instead of padding.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from job_agent.config import AppConfig
from job_agent.db import Repo
from job_agent.facts import FactRegistry
from job_agent.freshness import (ANY_WINDOW, candidate_in_window, in_window, input_candidate,
                                 strict_windows, verdict_for)
from job_agent.jobstore import JobStore
from job_agent.models import JobInput
from job_agent.pipeline import process_batch, ranked
from job_agent.tracker import ACTIVE, RESERVED, Tracker
from job_agent.util import utc_now

POOLS = ("US", "INTL")
# PLAN §7.1: P0/P1 are searched across every freshness window before any P2 slot is committed, and P2 (0-2
# years) before any P3 (3-5 years); P4 only in the shortage pass. Windows widen progressively *inside* each
# group. Early-career sources are drained across the widest window before any selection, so junior postings
# are always known before a lower-priority candidate is chosen. No per-tier minimum is imposed.
TIER_GROUPS: tuple[tuple[str, ...], ...] = (("P0", "P1"), ("P2",), ("P3",))
ALL_BUT_P4 = ("P0", "P1", "P2", "P3")
TIER_ORDER = ("P0", "P1", "P2", "P3", "P4")


# ------------------------------------------------------------------ sources
@dataclass
class Page:
    jobs: list[JobInput]
    next_cursor: str | None


class SourceBlocked(RuntimeError):
    """401/403/CAPTCHA/login wall/terms: stop this source, never work around it."""


class SourceTransient(RuntimeError):
    """429/5xx: bounded backoff for permitted reads only."""


class JobSource(Protocol):
    id: str
    permitted: bool

    def fetch(self, window_hours: int, cursor: str | None, now: datetime) -> Page: ...


class StaticSource:
    """Pages over a fixed list (manual import / synthetic tests). Honors window by posted_at."""

    def __init__(self, source_id: str, jobs: list[JobInput], page_size: int = 10, permitted: bool = True):
        self.id, self.jobs, self.page_size, self.permitted = source_id, jobs, page_size, permitted
        self.calls = 0

    def all_jobs(self, now: datetime) -> list[JobInput]:
        return list(self.jobs)

    def fetch(self, window_hours: int, cursor: str | None, now: datetime) -> Page:
        self.calls += 1
        items = [j for j in self.jobs if input_candidate(j, window_hours, now)]
        start = int(cursor or 0)
        chunk = items[start:start + self.page_size]
        nxt = start + self.page_size
        return Page(chunk, str(nxt) if nxt < len(items) else None)


# ------------------------------------------------------------------ plan / report data
@dataclass
class DayPlan:
    day: str
    target: int
    pool_targets: dict[str, int]
    confirmed: dict[str, int] = field(default_factory=dict)
    reserved_unknown: dict[str, int] = field(default_factory=dict)
    active: dict[str, int] = field(default_factory=dict)
    selected_now: dict[str, list[str]] = field(default_factory=lambda: {"US": [], "INTL": []})
    cross_pool: list[str] = field(default_factory=list)
    replaced_closed: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    stale_skipped: list[str] = field(default_factory=list)      # failed the strict 24 h check after verification
    fallback: list[str] = field(default_factory=list)           # selected from a labelled 72 h / 7 d window
    tier_counts: dict[str, int] = field(default_factory=dict)
    intl_distribution: dict[str, int] = field(default_factory=dict)
    windows_used: list[int] = field(default_factory=list)
    rounds: int = 0
    exhausted: dict[str, str] = field(default_factory=dict)
    blockers: list[str] = field(default_factory=list)
    gap: dict[str, int] = field(default_factory=dict)
    next_steps: list[str] = field(default_factory=list)

    @property
    def confirmed_total(self) -> int:
        return sum(self.confirmed.values())

    @property
    def remaining(self) -> int:
        return max(0, self.target - self.confirmed_total)


def la_day(now: datetime, tz: str = "America/Los_Angeles") -> str:
    return now.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ controller
def _state_of(v: bool | str) -> str:
    if v is True:
        return "OPEN"
    if v is False:
        return "CLOSED"
    return str(v)


def _in_window(row: dict, window: int, now: datetime) -> bool:
    """Publication-time windows (freshness.py): first-seen, updated or aggregator dates never count as a
    publication. Undated or unverified jobs never enter the application queue (strict 24 h policy)."""
    return in_window(row, window, now)


class ReplenishmentController:
    def __init__(self, cfg: AppConfig, repo: Repo, reg: FactRegistry | None, sources: list[JobSource],
                 is_open: Callable[[dict], bool | str] | None = None, max_rounds: int | None = None, max_empty_pages: int = 2,
                 max_transient_retries: int = 2, max_pages_per_window: int = 50,
                 sleep: Callable[[float], None] = time.sleep, on_select: Callable[[str], None] | None = None):
        self.cfg, self.repo, self.reg, self.sources = cfg, repo, reg, sources
        self.is_open = is_open or (lambda row: True)
        self.on_select = on_select          # incremental preparation: called right after each selection
        self._skip: set[str] = set()                        # UNVERIFIED this run: kept for review, not selected
        # the loop guard must still let one pass read every configured board at least once (incremental mode reads
        # each board at 24 h first): never below 3 rounds per source plus headroom
        # (an explicit max_rounds is used as given)
        if max_rounds is None:
            max_rounds = max(200, 3 * len(sources) + 50) if cfg.discovery.incremental_batch > 0 else 200
        self.max_rounds = max_rounds
        self.max_empty_pages = max_empty_pages
        self.max_transient_retries, self.sleep = max_transient_retries, sleep
        self.max_pages_per_window = max_pages_per_window
        self._seen: dict[tuple[str, int], set[str]] = {}     # job ids returned per (source, window) this run
        self._country_caps = True             # per-country international targets first; lifted for reallocation
        self.tracker, self.store = Tracker(repo), JobStore(repo)
        self._early_ids = {s.id for s in sources if getattr(s, "early_career", False)}

    # ---- slot accounting
    def _slots(self, day: str) -> tuple[dict, dict, dict]:
        conf, res, act = {p: 0 for p in POOLS}, {p: 0 for p in POOLS}, {p: 0 for p in POOLS}
        for pool, by_status in self.tracker.counts(day, self.cfg.search.timezone).items():
            for st, n in by_status.items():
                if st == "CONFIRMED":
                    conf[pool] += n
                elif st in RESERVED:
                    res[pool] += n
                elif st in ACTIVE:
                    act[pool] += n
        return conf, res, act

    def _needs(self, day: str, plan: DayPlan) -> dict[str, int]:
        conf, res, act = self._slots(day)
        plan.confirmed, plan.reserved_unknown, plan.active = conf, res, act
        raw = {p: max(0, plan.pool_targets[p] - conf[p] - res[p] - act[p]) for p in POOLS}
        # Pool shares are flexible: never let the total exceed the daily target (e.g. after an earlier
        # cross-pool fill left one pool above its nominal share).
        free = max(0, plan.target - sum(conf.values()) - sum(res.values()) - sum(act.values()))
        out = {}
        for p in POOLS:
            out[p] = min(raw[p], free)
            free -= out[p]
        return out

    # ---- re-verification: active, not-yet-submitted jobs must still be open
    def _reverify(self, day: str, plan: DayPlan) -> None:
        rows = self.repo.conn.execute(
            "SELECT a.job_id, j.* FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.day<=? AND a.status IN "
            "('SELECTED','RESUME_READY','FORM_READY','APPROVED')", (day,)).fetchall()   # carried-over work too
        for r in rows:
            if _state_of(self.is_open(dict(r))) == "CLOSED":   # UNVERIFIED keeps an active application
                self.store.mark_closed(r["job_id"], "re-verification: listing closed")
                self.tracker.move(r["job_id"], "CLOSED", error_code="LISTING_CLOSED")
                plan.replaced_closed.append(r["job_id"])

    # ---- selection from already-known candidates
    def _country_left(self, day: str, country: str) -> int | None:
        """International target still open for `country` today (None = no per-country cap applies now)."""
        q = self.cfg.search.international_country_quotas
        if not q or not self._country_caps or country == "US":
            return None
        taken = self.repo.conn.execute(
            "SELECT COUNT(*) FROM applications a JOIN jobs j ON j.id=a.job_id WHERE j.country=? AND "
            "((a.day=? AND a.status IN ('SELECTED','RESUME_READY','FORM_READY','APPROVED','SUBMITTED',"
            "'SUBMISSION_UNKNOWN','CONFIRMED')) OR (a.status='CONFIRMED' AND a.confirmed_at>=?))",
            (country, day, day)).fetchone()[0]
        return max(0, int(q.get(country, 0)) - taken)

    def _duplicate_taken(self, row) -> str | None:
        """A near-identical posting (same employer, title, location, >= 85 % identical JD; flagged at ingest as
        possible_duplicate_of) that already has an application: the same opening is never applied to twice.
        Distinct openings (other location, level or team) are never flagged, so never merged."""
        r = dict(row)
        ids = [x for x in (r.get("possible_duplicate_of"),) if x]
        hit = self.repo.conn.execute(
            "SELECT a.job_id FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.job_id<>? AND "
            "a.status NOT IN ('WITHDRAWN','CLOSED','FAILED') AND (a.job_id IN (%s) OR j.possible_duplicate_of=? "
            "OR (j.possible_duplicate_of IS NOT NULL AND j.possible_duplicate_of IN (%s))) LIMIT 1"
            % (",".join("?" * len(ids)) or "''", ",".join("?" * len(ids)) or "''"),
            (r["id"], *ids, r["id"], *ids)).fetchone()
        return hit[0] if hit else None

    def _select(self, day: str, pool_from: str, pool_for: str, n: int, window: int, now: datetime,
                plan: DayPlan, allow_p4: bool = False, tiers: tuple[str, ...] | None = None) -> int:
        """Select up to n jobs of the given tiers inside the window, in (tier, -fit, age, id) order.
        P4 (experience unknown) is only taken in the shortage pass, after P0-P3 in every window."""
        if n <= 0:
            return 0
        tiers = tuple(tiers or ALL_BUT_P4) + (("P4",) if allow_p4 else ())
        # Rows from an early-career list whose title alone gives no experience level are P4 until their
        # official JD is read. The P2 pass probes them (after every real P2 row, by rank order) so a junior
        # posting is never left for the shortage pass; the official JD decides the tier.
        probe = "P2" in tiers and "P4" not in tiers
        picked = 0
        for row in ranked(self.repo, pool_from, now=now,
                          priority_countries=self.cfg.search.international_priority_countries):
            if picked >= n:
                break
            if row["tier"] not in tiers and not (probe and row["tier"] == "P4" and
                                                 row["source"] in self._early_ids):
                continue
            if not candidate_in_window(self.repo, row, window, now):
                continue
            if row["id"] in self._skip:
                continue
            if window > 72 and (row["fit_score"] or 0) < self.cfg.search.fallback_7d_min_fit:
                continue                              # the 7-day fallback is for highly relevant jobs only
            left = self._country_left(day, row["country"]) if pool_from == "INTL" else None
            if left is not None and left <= 0:
                continue                              # this country's target is met; others first
            dup = self._duplicate_taken(row)
            if dup:
                self.store.mark_duplicate(row["id"], f"near-identical posting of {dup} (same title, location, JD)")
                continue
            st = _state_of(self.is_open(row))
            if st == "CLOSED":
                self.store.mark_closed(row["id"], "pre-selection verification: listing closed")
                continue
            if st == "UNVERIFIED":
                self._skip.add(row["id"])
                plan.unverified.append(row["id"])
                continue
            fresh = self.repo.conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
            v = verdict_for(self.repo, fresh, now, max_age=max(window, 24))   # official API may restate the time
            if not v.eligible:
                plan.stale_skipped.append(row["id"])
                from job_agent.discovery_audit import is_grad_program
                from job_agent.freshness import OPEN_ANY_AGE
                later = self.cfg.search.undated_open_stage and window < OPEN_ANY_AGE and (
                    v.status in ("UNKNOWN_DATE", "UNVERIFIED_SOURCE") or
                    (v.status == "STALE" and is_grad_program(fresh["title"])))
                if not later:                            # undated / graduate rows wait for the lowest stage
                    self._skip.add(row["id"])            # verified once this run: not probed again
                continue
            worst = max(TIER_ORDER.index(x) for x in tiers)
            if fresh["status"] not in ("ELIGIBLE", "REVIEW") or fresh["tier"] not in TIER_ORDER or                     TIER_ORDER.index(fresh["tier"]) > worst:
                continue          # re-classified after official JD enrichment: demoted -> later; promoted -> take it
            if seniority_block(fresh):
                self._skip.add(row["id"])
                continue
            if self.store.already_applied_row(row["id"]):
                self.store.mark_duplicate(row["id"], "applied history imported after ingest")
                continue
            if self.tracker.select(row["id"], day, pool_for, fresh["tier"], cap=plan.target,
                                   tz=self.cfg.search.timezone):
                picked += 1
                if v.status != "VERIFIED_FRESH":      # labelled fallback: the application keeps its window
                    with self.repo.tx():
                        self.repo.conn.execute("UPDATE applications SET fresh_window=? WHERE job_id=?",
                                               (int(window), row["id"]))
                    self.repo.event("select", v.status, job_id=row["id"], message=v.reason)
                    plan.fallback.append(row["id"])
                plan.selected_now[pool_for].append(row["id"])
                if self.on_select is not None:
                    try:
                        self.on_select(row["id"])       # prepare now; never lose the selection on a failure
                    except Exception as exc:            # noqa: BLE001
                        self.repo.event("prepare", "error", job_id=row["id"], message=str(exc)[:300])
                if pool_from != pool_for:
                    plan.cross_pool.append(row["id"])
            elif self.tracker.occupied(day, self.cfg.search.timezone) >= plan.target:
                break                                 # another planner filled the day meanwhile: stop verifying
        return picked

    # ---- fetching more candidates
    def _slot_day(self, day: str, src: str) -> str:
        # an incremental scan slot (run-day --fresh-slot) is a new pass over freshly fetched boards
        s = next((x for x in self.sources if x.id == src), None)
        return day + (getattr(s, "cache_slot", "") or "")

    def _state(self, day: str, src: str, w: int) -> dict:
        row = self.repo.conn.execute("SELECT * FROM search_state WHERE day=? AND source_id=? AND window_hours=?",
                                     (self._slot_day(day, src), src, w)).fetchone()
        return dict(row) if row else {"cursor": None, "exhausted": 0, "pages": 0, "new_jobs": 0, "empty_rounds": 0,
                                      "reason": None}

    def _save_state(self, day: str, src: str, w: int, st: dict) -> None:
        with self.repo.tx():
            self.repo.conn.execute(
                "INSERT OR REPLACE INTO search_state(day, source_id, window_hours, cursor, exhausted, pages, new_jobs,"
                " empty_rounds, reason, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (self._slot_day(day, src), src, w, st["cursor"], st["exhausted"], st["pages"], st["new_jobs"], st["empty_rounds"],
                 st["reason"], utc_now()))

    def _buffer(self, window: int, now: datetime, tiers: tuple[str, ...] = ALL_BUT_P4) -> int:
        """Unselected candidates of the given tiers already known inside this window."""
        return sum(1 for r in ranked(self.repo, now=now) if r["tier"] in tiers and _in_window(r, window, now))

    def _blocked_today(self, day: str, src: str) -> bool:
        return self.repo.conn.execute("SELECT 1 FROM search_state WHERE (day=? OR day LIKE ?) AND source_id=? AND "
                                      "reason LIKE 'blocked:%' LIMIT 1", (day, day + "-s%", src)).fetchone() is not None

    def _fetch_page(self, day: str, src: JobSource, w: int, now: datetime, plan: DayPlan) -> bool:
        """Fetch one page; returns True if the source can still produce pages at this window."""
        st = self._state(day, src.id, w)
        if st["exhausted"]:
            return False
        if self._blocked_today(day, src.id):         # a blocked source stays stopped for the whole day
            st.update(exhausted=1, reason="blocked earlier today (not retried)")
            self._save_state(day, src.id, w, st)
            return False
        if not src.permitted:
            st.update(exhausted=1, reason="not_permitted (manual import only)")
            self._save_state(day, src.id, w, st)
            return False
        page = None
        for attempt in range(self.max_transient_retries + 1):
            try:
                page = src.fetch(w, st["cursor"], now)
                break
            except SourceBlocked as exc:
                st.update(exhausted=1, reason=f"blocked: {exc}")
                plan.blockers.append(f"{src.id}: {exc} (stopped; not bypassed)")
                self._save_state(day, src.id, w, st)
                return False
            except SourceTransient as exc:
                if attempt >= self.max_transient_retries:
                    st.update(exhausted=1, reason=f"transient_error_after_retries: {exc}")
                    plan.blockers.append(f"{src.id}: transient errors ({exc})")
                    self._save_state(day, src.id, w, st)
                    return False
                self.sleep(min(30.0, 2.0 ** attempt))
        res = process_batch(page.jobs, self.cfg, self.repo, self.reg, now)
        st["pages"] += 1
        st["new_jobs"] += len(res.new)
        st["cursor"] = page.next_cursor
        # A page of duplicates from a narrower window is expected overlap, not a stalled source. Only pages
        # that return nothing, or nothing this window has not already returned, count as empty.
        ids = set(res.new) | set(res.updated) | set(res.already_applied) | {j for _, j in res.duplicates}
        seen = self._seen.setdefault((src.id, w), set())
        stalled = not ids or ids <= seen
        seen |= ids
        st["empty_rounds"] = st["empty_rounds"] + 1 if stalled else 0
        if page.next_cursor is None:
            st.update(exhausted=1, reason="end_of_results")
        elif st["empty_rounds"] >= self.max_empty_pages:
            st.update(exhausted=1, reason=f"no_new_candidates_for_{self.max_empty_pages}_pages")
        elif st["pages"] >= self.max_pages_per_window:
            st.update(exhausted=1, reason=f"page_limit_{self.max_pages_per_window}")
        self._save_state(day, src.id, w, st)
        self.repo.event("replenish_fetch", "ok", message=f"{src.id} w={w}h new={len(res.new)} "
                                                         f"dup={len(res.duplicates)} next={page.next_cursor}")
        return not st["exhausted"]

    # ---- main loop
    def run(self, now: datetime | None = None) -> DayPlan:
        now = now or datetime.now(timezone.utc)
        s = self.cfg.search
        day = la_day(now, s.timezone)
        us_t = round(s.target_daily_applications * s.us_target_share)
        plan = DayPlan(day=day, target=s.target_daily_applications,
                       pool_targets={"US": us_t, "INTL": s.target_daily_applications - us_t})
        self._reverify(day, plan)
        plan.stale_skipped.extend(a["job_id"] for a in audit_queue(self.repo, now, apply=True)
                                  if a["action"] != "keep")      # strict 24 h: stale work leaves the queue
        self._drain_early_career(day, now, plan)
        self._early_select(day, now, plan)
        self._incremental_drain(day, now, plan)
        fb = self._fallback_windows()
        # quality first: P0/P1 then P2 within 24 h; then P0-P2 posted 24-72 h ago (labelled) before any P3
        # stretch role; then P3 within 24 h; then highly relevant P0-P2 up to 7 days (labelled)
        stages = [(("P0", "P1"), self._windows()), (("P2",), self._windows())]
        if 72 in fb:
            stages.append((("P0", "P1", "P2"), [72]))
        stages.append((("P3",), self._windows()))
        if 168 in fb:
            stages.append((("P0", "P1", "P2"), [168]))
        if self.cfg.search.undated_open_stage:
            from job_agent.freshness import OPEN_ANY_AGE
            stages.append((("P0", "P1", "P2"), [OPEN_ANY_AGE]))     # publication unknown, officially open
        for group, windows in stages:
            for w in windows:
                if w not in plan.windows_used:
                    plan.windows_used.append(w)
                if self._fill_window(day, w, now, plan, group):
                    break
            if sum(self._needs(day, plan).values()) == 0 or plan.rounds >= self.max_rounds:
                break
        # reallocation: international countries whose own target could not be met give their slots to any
        # other eligible international country, with the same tiers and windows
        if self.cfg.search.international_country_quotas and self._needs(day, plan)["INTL"] > 0:
            self._country_caps = False
            for group, windows in stages:
                for w in windows:
                    need = self._needs(day, plan)["INTL"]
                    if need <= 0:
                        break
                    self._select(day, "INTL", "INTL", need, w, now, plan, tiers=group)
        # ---- shortage passes, after every window/source is exhausted:
        # 1) cross-pool fill with P0-P3, 2) P4 in the own pool, 3) P4 across pools.
        self._country_caps = False
        last_w = self._windows()[-1]
        for allow_p4 in (False, True):
            if allow_p4:
                needs = self._needs(day, plan)
                for p in POOLS:
                    self._select(day, p, p, needs[p], last_w, now, plan, allow_p4=True)
            if not s.allow_share_deviation:
                continue
            for p, other in (("US", "INTL"), ("INTL", "US")):
                need = self._needs(day, plan)[p]
                if need > 0:
                    before = len(plan.selected_now[other])
                    got = self._select(day, other, other, need, last_w, now, plan, allow_p4=allow_p4)
                    if got:
                        # moved slots are counted in the pool they actually came from
                        plan.pool_targets[p] -= got
                        plan.pool_targets[other] += got
                        plan.cross_pool.extend(plan.selected_now[other][before:])
        self._finalize(day, plan)
        return plan

    def _windows(self) -> list[int]:
        """<1 h, then 1-6 h, then 6-24 h. Strict policy: never wider than 24 h, never an any-date pass,
        whatever the config says (freshness.MAX_POSTING_AGE_H). Wider windows only via _fallback_windows()."""
        return strict_windows(self.cfg.search.freshness_hours)

    def _fallback_windows(self) -> list[int]:
        """Labelled 72 h / 7 d fallback windows that are enabled (search.fallback_windows)."""
        from job_agent.freshness import FALLBACK_WINDOWS
        return [w for w in FALLBACK_WINDOWS if w in (self.cfg.search.fallback_windows or [])]

    def refresh(self, day: str, plan: DayPlan) -> DayPlan:
        """Re-derive gap/tier counts after resumes/prefills changed application states (review CR-14)."""
        self._finalize(day, plan)
        return plan

    def _drain_early_career(self, day: str, now: datetime, plan: DayPlan) -> None:
        """Page every early-career source to the end at the widest window (its rows cover every narrower
        window, which is then marked done for that source)."""
        windows = self._windows()
        last = windows[-1]
        for src in [x for x in self.sources if getattr(x, "early_career", False)]:
            pages = 0
            while self._fetch_page(day, src, last, now, plan):
                pages += 1
                if pages >= self.max_pages_per_window:
                    break
            for w in windows[:-1]:
                st = self._state(day, src.id, w)
                if not st["exhausted"]:
                    st.update(exhausted=1, reason=f"covered_by_early_career_drain@{last}h")
                    self._save_state(day, src.id, w, st)

    def _incremental_drain(self, day: str, now: datetime, plan: DayPlan) -> None:
        """Fetch the regular boards in small batches at the widest (24 h) window, persisting every page as it
        arrives, and select + prepare the best tiers after each batch, so new jobs are usable (and visible in
        the dashboard) long before the whole pass ends. The narrower windows of a drained board are covered by
        its 24 h rows; the main loop afterwards still selects window by window (<1 h first) and tier group by
        tier group. `discovery.incremental_batch: 0` restores the original all-boards-first order."""
        batch = self.cfg.discovery.incremental_batch
        if batch <= 0:
            return
        windows = self._windows() + self._fallback_windows()
        last = windows[-1]            # widest window: fallback and backlog candidates are stored as well
        regular = [x for x in self.sources if not getattr(x, "early_career", False)]
        for i in range(0, len(regular), batch):
            full = sum(self._needs(day, plan).values()) == 0
            if full and not self.cfg.discovery.backlog_scan:
                return                                   # the day is full: the main loop has nothing to do
            for src in regular[i:i + batch]:
                pages = 0
                while True:
                    if plan.rounds >= self.max_rounds:           # same loop guard as the window passes
                        if not any("loop guard" in b for b in plan.blockers):
                            plan.blockers.append(f"round limit {self.max_rounds} reached (loop guard)")
                        return
                    plan.rounds += 1
                    if not self._fetch_page(day, src, last, now, plan):
                        break
                    pages += 1
                    if pages >= self.max_pages_per_window:
                        break
                done = self._state(day, src.id, last)
                if not done["exhausted"]:
                    continue                  # stopped by the page limit mid-way: the window passes continue it
                for w in windows[:-1]:        # the widest rows cover the narrower windows: same end reason
                    st = self._state(day, src.id, w)
                    if not st["exhausted"]:
                        st.update(exhausted=1, reason=done["reason"])
                        self._save_state(day, src.id, w, st)
            if not full:
                self._early_select(day, now, plan)   # backlog scan: nothing selected, no resume generated

    def _early_select(self, day: str, now: datetime, plan: DayPlan) -> None:
        """Select from the candidates known so far, before every board is read: P0/P1, then P2, each window by
        window (<1 h first). `discovery.incremental_reserve` slots per pool stay free for higher tiers found
        later in the pass (P3 and the shortage passes wait for the complete pass, as before)."""
        if self.cfg.discovery.incremental_batch <= 0:
            return
        reserve = self.cfg.discovery.incremental_reserve
        needs = self._needs(day, plan)
        for group in TIER_GROUPS[:2]:
            for w in self._windows():
                for p in POOLS:
                    allow = needs[p] - reserve
                    if allow > 0:
                        needs[p] -= self._select(day, p, p, allow, w, now, plan, tiers=group)

    def _fill_window(self, day: str, w: int, now: datetime, plan: DayPlan, group: tuple[str, ...]) -> bool:
        """Page every open source at window w and select `group` tiers. True once nothing is needed."""
        s = self.cfg.search
        while True:
            if plan.rounds >= self.max_rounds:
                if not any("loop guard" in b for b in plan.blockers):
                    plan.blockers.append(f"round limit {self.max_rounds} reached (loop guard)")
                return True
            plan.rounds += 1
            needs = self._needs(day, plan)
            if sum(needs.values()) == 0:
                return True
            open_srcs = [x for x in self.sources if not self._state(day, x.id, w)["exhausted"]]
            # Select only once the window is fully paged (or enough candidates *of this tier group* are
            # known), so a lower tier on page 1 never takes a slot from a higher tier on page 3.
            if not open_srcs or self._buffer(w, now, group) >= s.initial_candidate_batch:
                for p in POOLS:
                    needs[p] -= self._select(day, p, p, needs[p], w, now, plan, tiers=group)
                if sum(needs.values()) == 0:
                    return True
                if not open_srcs:
                    return False                      # every source exhausted at w -> widen
            for src in open_srcs:                     # one page per source per round, cursor persisted
                self._fetch_page(day, src, w, now, plan)

    def _finalize(self, day: str, plan: DayPlan) -> None:
        """Recomputable from the DB alone, so the orchestrator can refresh it after later pipeline steps."""
        plan.tier_counts, plan.intl_distribution, plan.next_steps = {}, {}, []
        needs = self._needs(day, plan)
        plan.gap = {p: n for p, n in needs.items() if n > 0}
        for r in self.repo.conn.execute("SELECT search_state.source_id, window_hours, reason FROM search_state "
                                        "WHERE day=? AND exhausted=1", (day,)):
            plan.exhausted[f"{r['source_id']}@{r['window_hours']}h"] = r["reason"]
        for r in self.repo.conn.execute("SELECT a.tier, j.country FROM applications a JOIN jobs j ON j.id=a.job_id "
                                        "WHERE a.day<=? AND (a.status IN ('SELECTED','RESUME_READY','FORM_READY','APPROVED','SUBMITTED',"
                                        "'SUBMISSION_UNKNOWN') OR (a.status='CONFIRMED' AND a.day=?))", (day, day)):
            plan.tier_counts[r["tier"] or "?"] = plan.tier_counts.get(r["tier"] or "?", 0) + 1
            if r["country"] != "US":
                plan.intl_distribution[r["country"]] = plan.intl_distribution.get(r["country"], 0) + 1
        if plan.gap:
            guard = [b for b in plan.blockers if "loop guard" in b or "page_limit" in b]
            why = ("discovery was cut short by a guard (" + "; ".join(guard) + ")") if guard else                 "after exhausting all permitted sources and windows"
            plan.next_steps.append(f"Gap of {sum(plan.gap.values())} {why}; add sources or import more jobs "
                                   f"(no padding).")
        if sum(plan.reserved_unknown.values()):
            plan.next_steps.append(f"Verify {sum(plan.reserved_unknown.values())} SUBMISSION_UNKNOWN application(s) "
                                   "(check confirmation email/page); they hold slots and are never auto-retried.")
        if sum(plan.active.values()):
            plan.next_steps.append(f"{sum(plan.active.values())} application(s) in progress: generate resumes, "
                                   "prepare forms, human approval and human submit.")
        if plan.blockers:
            plan.next_steps.append("Resolve source blockers manually (login/CAPTCHA/terms are never bypassed).")


# ---------------------------------------------------------------- seniority (user rule 2026-12-16)
import json as _json
import re as _re
NEVER_TITLE_RX = _re.compile(r"\b(staff|principal|lead|leads|manager|director|head of|architect|distinguished|vp|"
                             r"vice president|fellow|chief)\b", _re.I)
SENIOR_RX = _re.compile(r"\b(senior|sr|snr)\b\.?", _re.I)
MAX_REQUIRED_YEARS = 2     # 3+ REQUIRED years never enter the queue (same rule as classify)


def seniority_block(row) -> str | None:
    """Why a job must not enter the queue on seniority grounds, else None. Same rule as classify, applied again
    at queue time so rows stored under older rules cannot slip in: Senior/Sr. and Staff/Principal/Lead/Manager-type
    titles never; a REQUIRED minimum of 3+ years never (preferred years are not stored as required)."""
    r = dict(row)
    title = r.get("title") or ""
    if NEVER_TITLE_RX.search(title):
        return "title is Staff/Principal/Lead/Manager-level"
    if SENIOR_RX.search(title):
        return "title is Senior-level"
    try:
        c = (_json.loads(r.get("evidence_json") or "{}").get("classification") or {})
    except ValueError:
        c = {}
    req = c.get("exp_min_required")
    if isinstance(req, (int, float)) and req > MAX_REQUIRED_YEARS:
        return f"requires {req}+ years (limit {MAX_REQUIRED_YEARS})"
    return None


PENDING_STATES = ("SELECTED", "RESUME_READY", "FORM_READY", "APPROVED")
STALE_CODES = {"STALE": "STALE_POSTING", "UNKNOWN_DATE": "POSTING_DATE_UNVERIFIED",
               "UNVERIFIED_SOURCE": "POSTING_DATE_UNVERIFIED", "FUTURE_DATE": "POSTING_DATE_UNVERIFIED",
               "REPOST_UNVERIFIED": "REPOST_NOT_NEW", "SENIORITY": "SENIORITY_EXCLUDED"}


def audit_queue(repo, now: datetime | None = None, apply: bool = False) -> list[dict]:
    """Strict 24 h audit of every not-yet-submitted application. With apply=True a failing job leaves the active
    queue (its row, resume, package and history are kept; submitted/confirmed rows are never touched):
    WITHDRAWN with a reason code, or BLOCKED when a review window on it was interrupted, so that a submission
    the user reports later can still be recorded (BLOCKED -> SUBMISSION_UNKNOWN -> CONFIRMED)."""
    now = now or datetime.now(timezone.utc)
    t = Tracker(repo)
    out = []
    q = ("SELECT a.status AS app_status, a.error_code AS app_error, j.* FROM applications a JOIN jobs j "
         "ON j.id=a.job_id WHERE a.status IN (%s)" % ",".join("?" * len(PENDING_STATES)))
    for r in repo.conn.execute(q, PENDING_STATES).fetchall():
        v = verdict_for(repo, r, now)
        item = {"job_id": r["id"], "employer": r["employer"], "title": r["title"], "status": r["app_status"],
                **v.as_dict(), "action": "keep"}
        senior = seniority_block(r)
        if v.eligible and senior:
            item.update(status_reason=senior)
            v = type(v)(False, "SENIORITY", v.age_hours, v.bucket, v.posted_at, v.source, senior)
            item.update(v.as_dict())
        if not v.eligible:
            interrupted = (r["app_error"] or "") == "ASSIST_INTERRUPTED_UNVERIFIED"
            item["action"] = "block (interrupted window: tell us if you submitted)" if interrupted else "withdraw"
            if apply:
                code = STALE_CODES.get(v.status, "POSTING_DATE_UNVERIFIED")
                t.move(r["id"], "BLOCKED" if interrupted else "WITHDRAWN", error_code=code, expect=r["app_status"])
                repo.event("freshness_audit", item["action"].split()[0], job_id=r["id"],
                           message=f"{v.status}: {v.reason}")
        out.append(item)
    return out

"""Playwright application engine: open -> verify -> detect -> fill -> upload -> screenshot -> STOP.

The engine never clicks a submit / next / apply button, never solves or hides a challenge, never types a
password and never answers a question without a confirmed answer. `assist_submit` only *watches* while the
human reviews and clicks Submit, then records what it saw (confirmation page, unknown outcome, or nothing).
"""
from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Literal
from urllib.parse import urlsplit

from job_agent.answers import Answers, FormField, Resolution, month_only, resolve, start_conflicts
from job_agent.ats.adapters import ADAPTERS, adapter_for
from job_agent.ats.base import AtsAdapter
from job_agent.ats.report import annotate, summarize
from job_agent.normalize import title_norm
from job_agent.util import sha256_file, sha256_json, sha256_text, utc_now

FORM_ACTIONS_JS = "() => Array.from(document.forms).map(f => f.action || '')"
# selected state of a custom option: role=radio/checkbox (aria-checked), toggle buttons (aria-pressed), or a
# selected-looking class that its sibling option does not have
OPTION_ON_JS = """e => {
  if (e.getAttribute('aria-checked') === 'true' || e.getAttribute('aria-pressed') === 'true' ||
      e.getAttribute('aria-selected') === 'true' || e.getAttribute('data-state') === 'checked') return true;
  const rx = /(^|[_\\s-])(active|selected|checked|pressed|isSelected)([_\\s-]|$)/i;
  return rx.test(e.className || '');
}"""


def loopback_only(hosts: list[str] | None) -> list[str]:
    """`--allow-host` exists for local synthetic fixtures only: anything but loopback is refused."""
    bad = [h for h in hosts or [] if h.lower() not in ("127.0.0.1", "localhost")]
    if bad:
        raise ValueError(f"--allow-host accepts only 127.0.0.1/localhost (test fixtures); refused: {bad}")
    return list(hosts or [])


def _field_sig(f: FormField) -> tuple:
    return (f.label, f.name, f.type, f.required)

PrefillStatus = Literal["FORM_READY", "NEEDS_HUMAN", "BLOCKED", "CLOSED"]


@dataclass
class JobContext:
    job_id: str
    url: str
    employer: str
    title: str
    country: str
    resume_pdf: Path | None
    allowed_hosts: list[str] = field(default_factory=list)   # verified employer domains (+ test hosts)
    adapter: str | None = None
    resume_sha256: str | None = None     # bytes are re-verified right before upload
    package_rev: str | None = None       # manifest revision the review/approval belongs to
    discovery_source: str | None = None  # recorded source of the job ("how did you hear about us")


@dataclass
class PrefillResult:
    status: PrefillStatus
    reasons: list[str]
    adapter: str
    url: str
    review_path: Path | None = None
    screenshots: list[str] = field(default_factory=list)
    plan_hash: str | None = None
    fields: list[dict] = field(default_factory=list)
    hold: "AssistResult | None" = None      # outcome of the headed review checkpoint (None = no hold)


@dataclass
class AssistResult:
    outcome: Literal["CONFIRMED", "SUBMISSION_UNKNOWN", "NOT_SUBMITTED", "BLOCKED"]
    evidence: str
    url: str = ""
    screenshot: str | None = None
    posts_seen: int = 0


# ------------------------------------------------------------------ browser sessions
# Memory on a 16 GB laptop: Chrome services the review never uses stay off, and renderers are capped (same-site
# frames share one). Nothing here changes sandboxing, site isolation, web security or automation signals.
LEAN_ARGS = ("--disable-background-networking", "--disable-component-extensions-with-background-pages",
             "--disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication",
             "--disable-sync", "--no-first-run", "--no-default-browser-check", "--renderer-process-limit=4")


class BrowserSession:
    """One persistent profile per site under browser_profiles/ (gitignored). Login is always manual."""

    def __init__(self, profiles_dir: Path, channel: str = "chrome", headless: bool = False, lock=None,
                 launcher: Callable | None = None):
        self.profiles_dir, self.channel, self.headless = profiles_dir, channel, headless
        self.lock = lock                               # resources.ProcessLock: one application browser at a time
        self._pw = None
        self._launcher = launcher

    def __enter__(self) -> "BrowserSession":
        if self.lock is not None and not self.lock.held:
            self.lock.acquire("the application browser")
        if self._launcher is None:
            try:
                from playwright.sync_api import sync_playwright
                self._pw = sync_playwright().start()
            except BaseException:
                if self.lock is not None:
                    self.lock.release()              # a failed start never keeps the browser lock
                raise
        return self

    def __exit__(self, *exc) -> None:
        try:
            if self._pw is not None:
                self._pw.stop()
        finally:
            if self.lock is not None:
                self.lock.release()

    @staticmethod
    def site_key(url: str, adapter: str) -> str:
        host = (urlsplit(url).hostname or "local").lower()
        return re.sub(r"[^a-z0-9_.-]+", "-", f"{adapter}__{host}")[:80]

    def context(self, site: str):
        d = self.profiles_dir / site
        d.mkdir(parents=True, exist_ok=True)
        if self._launcher is not None:
            return self._launcher(d)
        from job_agent import resources
        resources.mark_profile_clean(d)            # no "Restore pages?" bubble after a killed session
        kw = {"headless": self.headless, "accept_downloads": False,
              "chromium_sandbox": True,           # Playwright otherwise launches Chrome with --no-sandbox
              "args": ["--hide-crash-restore-bubble", *LEAN_ARGS]}
        if self.headless:
            kw["viewport"] = {"width": 1280, "height": 1000}
        else:
            # a person uses this window: the page must follow the REAL window size. A fixed 1280x1000 viewport
            # on a 1536x864 (125%) screen put the bottom of the page, with Ashby's Submit button, below the
            # monitor where no scrolling reaches it (live finding 2026-12-14).
            kw["no_viewport"] = True
            kw["args"].append("--start-maximized")
        if self.channel != "bundled":
            kw["channel"] = self.channel
        return self._pw.chromium.launch_persistent_context(str(d), **kw)


CANCEL_FILE = "review.cancel"           # written by `assist-cancel`; ends a review/assist window without submitting
FILL_FILE = "review.fill"               # written by `fill-open`: labels of user-approved answers to type now
FILL_RESULT = "review.fill_result.json" # what the open window did with that request
AUDIT_FILE = "review.audit"             # written by `review-audit`: read the open form back, change nothing
AUDIT_RESULT = "review.audit.json"      # field-by-field categories of that read-back
RESUME_FILE = "review.resume"           # written by `replace-resume`: attach the package's current PDF now
RESUME_RESULT = "review.resume_result.json"  # what the open window did with that request

# SHA-256 of the file an <input type=file> holds, computed inside the page (null if it holds none)
FILE_HELD_JS = """async e => { const f = e.files && e.files[0]; if (!f) return null;
  let sha = null;
  try { const d = await crypto.subtle.digest('SHA-256', await f.arrayBuffer());
        sha = Array.from(new Uint8Array(d)).map(x => x.toString(16).padStart(2, '0')).join(''); } catch (_) {}
  return {name: f.name, size: f.size, sha: sha}; }"""
MAX_HOLD_S = 6 * 3600                   # a review window never waits longer than this (it is then left as is)


# ------------------------------------------------------------------ helpers
class NoExactDay(Exception):
    """A month-level answer ("May 2027") would become an exact, unconfirmed day in this date field."""


EXACT_DAY_RX = re.compile(r"\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b|"
                          r"\b[a-z]{3,9}\.? \d{1,2}, \d{4}\b|\b\d{1,2} [a-z]{3,9}\.? \d{4}\b", re.I)
DATEISH_JS = """e => { const t = ((e.placeholder || '') + ' ' + (e.getAttribute('aria-label') || '') + ' ' +
  (e.getAttribute('data-testid') || '') + ' ' + (e.className || '')).toLowerCase();
  const pop = (e.getAttribute('aria-haspopup') || '').toLowerCase();
  return e.type === 'date' || /\\b(dd|mm)\\b|mm\\/|yyyy|select (a )?date|pick a date|datepicker|date-picker/.test(t) ||
         pop === 'dialog' || pop === 'grid'; }"""
CALENDAR_VISIBLE_JS = """() => [...document.querySelectorAll('[role=grid], [class*=datepicker i], [class*=date-picker i], ' +
  '[class*=calendar i], [class*=daypicker i]')].some(e => { const r = e.getBoundingClientRect();
  return r.width > 40 && r.height > 40 && getComputedStyle(e).visibility !== 'hidden'; })"""


def _safe_eval(target, js: str):
    try:
        return target.evaluate(js)
    except Exception:                                        # noqa: BLE001 - unknown: treated as "no"
        return None


def _norm_label(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().rstrip("*").strip()).lower()


def host_allowed(url: str, adapter: AtsAdapter, extra: list[str]) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if urlsplit(url).scheme not in ("https", "http"):
        return False
    if urlsplit(url).scheme == "http" and host not in ("127.0.0.1", "localhost"):
        return False
    if any(a.matches(url) for a in ADAPTERS):
        return True
    return any(host == h.lower() or host.endswith("." + h.lower()) for h in extra)


def page_matches_job(text: str, title: str, employer: str) -> tuple[bool, str]:
    t = title_norm(text[:20000])
    toks = [w for w in title_norm(title).split() if len(w) > 2 and w not in {"and", "the", "for", "new", "grad"}]
    hit = sum(1 for w in toks if re.search(rf"\b{re.escape(w)}\b", t))
    ok_title = not toks or hit / len(toks) >= 0.6
    emp = [w for w in re.findall(r"\w+", employer.lower()) if len(w) > 2 and w not in {"inc", "llc", "ltd"}]
    ok_emp = not emp or any(re.search(rf"\b{re.escape(w)}\b", t) for w in emp[:2])
    return ok_title and ok_emp, f"title tokens {hit}/{len(toks)}, employer {'found' if ok_emp else 'missing'}"


def plan_hash(resolutions: list[Resolution]) -> str:
    return sha256_json([(r.field.label, r.field.name, r.field.type, r.field.required, r.action,
                         r.option if r.option is not None else (sha256_text(str(r.value)) if r.value is not None
                                                                else None))
                        for r in resolutions])


def _retry(fn, attempts: int):
    from playwright.sync_api import Error as PwError
    last = None
    for _ in range(attempts + 1):
        try:
            return fn()
        except PwError as exc:          # transient: detached element, timeout
            last = exc
            time.sleep(0.2)
    raise last


# ------------------------------------------------------------------ engine
class ApplicationEngine:
    def __init__(self, session: BrowserSession, answers: Answers, out_dir: Path, max_step_retries: int = 2,
                 screenshot_each_step: bool = True, nav_timeout_ms: int = 30000,
                 answers_loader: Callable[[], Answers] | None = None,
                 on_heartbeat: Callable[[int], None] | None = None,
                 draft_provider: Callable[[list[str]], dict[str, str]] | None = None,
                 resume_loader: Callable[[], tuple[Path, str, str | None]] | None = None,
                 page_factory: Callable[[], Any] | None = None):
        self.session, self.answers, self.out_dir = session, answers, out_dir
        # several tabs in ONE browser: a new tab of the shared context per job (this engine owns only its tab)
        self.page_factory = page_factory
        self.last_snapshot: dict | None = None        # permitted form values at the human's Submit (learning)
        self._fields: list = []                       # fields detected at prefill (data-ja index -> question)
        # `replace-resume`: returns (pdf, sha256, package_rev) of the package's CURRENT validated PDF, re-verified
        # at the point of use; raises if the package is stale or the bytes differ
        self.resume_loader = resume_loader
        self.answers_loader = answers_loader          # re-reads approved answers for `fill-open` during a review
        self.on_heartbeat = on_heartbeat              # watcher alive + submit requests seen (for recovery)
        self.max_step_retries, self.shots = max_step_retries, screenshot_each_step
        self.nav_timeout_ms = nav_timeout_ms
        self._tool_values: dict[tuple, str] = {}     # (label, name) -> what the tool itself set in this window
        # open free-text questions -> AI-generated drafts (NOT confirmed): typed into empty fields for review,
        # outlined purple and reported as AI_DRAFT_FILLED, never as confirmed autofill
        self.draft_provider = draft_provider
        self._ai_drafts: set[tuple] = set()
        self._rows: list[dict] = []                  # last prefill rows (for audits of the open window)
        self._t0 = 0.0                                # this window's start: older request files are stale
        self._form_at: tuple[str, str] | None = None  # host + path of the form this window opened and checked

    @contextmanager
    def _page(self, job: JobContext, adapter: AtsAdapter) -> Iterator:
        if self.page_factory is not None:
            page = self.page_factory()                # a tab of the shared browser: never closes the others
            page.set_default_timeout(10000)
            yield page
            return
        ctx = self.session.context(BrowserSession.site_key(job.url, adapter.name))
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            for extra in list(ctx.pages):              # tabs restored from an earlier session: one tab per window
                if extra is not page:
                    try:
                        extra.close()
                    except Exception:
                        pass
            page.set_default_timeout(10000)
            yield page
        finally:
            try:
                ctx.close()
            except Exception:
                pass

    def _shot(self, page, name: str, store: list[str]) -> None:
        if not self.shots:
            return
        p = self.out_dir / "screenshots" / f"{len(store) + 1:02d}_{name}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            page.screenshot(path=str(p), full_page=True)
            store.append(str(p))
        except Exception:
            pass

    # ---- open + checks shared by prefill and assist
    def _open_and_check(self, page, job: JobContext, adapter: AtsAdapter, shots: list[str]) -> tuple[str | None, list]:
        url = adapter.application_url(job.url)
        if not host_allowed(url, adapter, job.allowed_hosts):
            return "BLOCKED", [f"HOST_NOT_ALLOWED: {urlsplit(url).hostname}"]
        if not getattr(self.session, "headless", True):
            self._front(page)                 # a window reopened minimized is shown before anything is measured
        _retry(lambda: page.goto(url, wait_until="domcontentloaded", timeout=self.nav_timeout_ms),
               self.max_step_retries)
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        self._shot(page, "loaded", shots)
        if not host_allowed(page.url, adapter, job.allowed_hosts):
            return "BLOCKED", [f"REDIRECTED_OFF_ALLOWLIST: {urlsplit(page.url).hostname}"]
        pr = adapter.probe(page)
        if pr.closed:
            return "CLOSED", ["LISTING_CLOSED: page says the job is closed/filled"]
        if pr.captcha_visible:
            return "BLOCKED", ["CAPTCHA: a challenge is visible; stopped (never solved or bypassed)"]
        if pr.login_wall:
            return "NEEDS_HUMAN", ["LOGIN_REQUIRED: sign in manually in this browser profile, then re-run"]
        # the official board's slug in the URL (jobs.lever.co/<board>/...) names the employer when the page
        # itself shows it only as a logo (live finding 2026-12-15, a Lever board)
        slug = (urlsplit(page.url).path.strip("/").split("/") or [""])[0].replace("-", " ")
        ok, why = page_matches_job(pr.text + " " + pr.title + " " + slug, job.title, job.employer)
        if not ok:
            return "BLOCKED", [f"PAGE_MISMATCH: {why}"]
        try:
            actions = page.evaluate(FORM_ACTIONS_JS) or []
        except Exception:                                    # noqa: BLE001 - treated as no forms
            actions = []
        off = sorted({urlsplit(a).hostname or "" for a in actions
                      if a and not a.startswith(("javascript:", "about:")) and not host_allowed(a, adapter,
                                                                                           job.allowed_hosts)})
        if off:
            return "BLOCKED", [f"FORM_ACTION_OFF_ALLOWLIST: {', '.join(off)}"]
        if job.resume_pdf is not None and job.resume_sha256 and (
                not Path(job.resume_pdf).is_file() or sha256_file(Path(job.resume_pdf)) != job.resume_sha256):
            return "BLOCKED", ["PDF_CHANGED: the resume on disk is not the validated, approved file"]
        notes = ["invisible CAPTCHA present: it may appear when YOU click Submit"] if pr.captcha_invisible else []
        if pr.viewport_exceeds_window and not getattr(self.session, "headless", True):   # a visible window only
            notes.append("VIEWPORT_EXCEEDS_WINDOW: the page area is taller than the window; the bottom of the page "
                         "(and its Submit button) may be unreachable - re-run apply with the current version")
        return None, notes

    def _fill(self, page, r: Resolution) -> bool:
        f, loc = r.field, page.locator(f'[data-ja="{r.field.idx}"]')
        if r.action == "upload":
            _retry(lambda: loc.set_input_files(r.value), self.max_step_retries)
            return True
        if f.widget == "custom":
            return self._fill_custom(page, loc, r)
        if f.tag == "select":
            _retry(lambda: loc.select_option(label=r.option), self.max_step_retries)
            got = loc.evaluate("e => e.options[e.selectedIndex] ? e.options[e.selectedIndex].text.trim() : ''")
            return got == r.option
        if f.tag in ("radio", "checkbox_group"):
            opt = next((o for o in f.options if o["label"] == r.option), None)
            if opt is None:
                return False
            ol = page.locator(f'[data-ja="{opt["idx"]}"]')
            if f.widget in ("aria", "buttons"):
                # custom radio (role=radio) or a Yes/No type="button" pair: click it, then read its state
                _retry(lambda: ol.click(), self.max_step_retries)
                return bool(ol.evaluate(OPTION_ON_JS))
            try:
                _retry(lambda: ol.check(), self.max_step_retries)
            except Exception:                                # noqa: BLE001 - styled input hidden behind its label
                lab = page.locator(f'label:has([data-ja="{opt["idx"]}"])')
                oid = ol.get_attribute("id")
                if oid:
                    lab = page.locator(f'label[for="{oid}"]')
                lab.first.click()
            return ol.is_checked()
        value = str(r.value)
        if f.type == "number":
            # a number input accepts only the number: "3.95/4.0" -> "3.95" (nothing else is changed)
            m = re.search(r"-?\d+(?:\.\d+)?", value)
            if not m:
                return False
            value = m.group(0)
        if month_only(value):
            # "May 2027" in a date field: a date picker turns it into an exact day the user never confirmed
            # (live finding 2026-12-15: an employer's start-date picker). Such fields are left to the human.
            if f.type == "date" or _safe_eval(loc, DATEISH_JS):
                raise NoExactDay(value)
            before = bool(_safe_eval(page, CALENDAR_VISIBLE_JS))
            _retry(lambda: loc.fill(value), self.max_step_retries)
            got = loc.input_value()
            if (not before and _safe_eval(page, CALENDAR_VISIBLE_JS)) or (got != value and EXACT_DAY_RX.search(got)):
                try:
                    loc.fill("")
                    page.keyboard.press("Escape")
                except Exception:                            # noqa: BLE001 - reported as left for the human
                    pass
                raise NoExactDay(value)
            return got == value
        _retry(lambda: loc.fill(value), self.max_step_retries)
        return loc.input_value() == value

    def _wait_for_fields(self, page, adapter, timeout_s: float = 15.0) -> list:
        """React forms (Ashby) render their questions after load: detect until the field count is non-zero and
        unchanged on two consecutive reads."""
        deadline, last, fields = time.monotonic() + timeout_s, -1, []
        while time.monotonic() < deadline:
            fields = adapter.detect_fields(page)
            if fields and len(fields) == last:
                return fields
            last = len(fields)
            page.wait_for_timeout(750)
        return fields

    @staticmethod
    def _current_value(page, r: Resolution) -> str:
        f = r.field
        try:
            if f.tag in ("radio", "checkbox_group"):
                on = []
                for o in f.options:
                    ol = page.locator(f'[data-ja="{o["idx"]}"]')
                    if not ol.count():
                        continue
                    if (ol.evaluate(OPTION_ON_JS) if f.widget in ("aria", "buttons") else ol.is_checked()):
                        on.append(o["label"] or "checked")
                return ", ".join(on)
            loc = page.locator(f'[data-ja="{f.idx}"]')
            if f.tag == "select":
                # the first option is a placeholder only when it has no value or reads like one ("Select...")
                return (loc.evaluate("e => { const o = e.options[e.selectedIndex]; if (!o) return ''; "
                                     "const t = o.text.trim(); if (e.selectedIndex === 0 && (o.value === '' || "
                                     "/^(-+|select|choose|please (select|choose)|none selected)\\b/i.test(t))) "
                                     "return ''; return t; }") or "").strip()
            if f.widget == "custom":
                return (loc.evaluate("e => e.tagName === 'INPUT' ? e.value : ''") or "").strip()
            return (loc.input_value() or "").strip()
        except Exception:                                    # noqa: BLE001 - unknown state: treat as empty
            return ""

    @staticmethod
    def _upload_shows(page, r: Resolution) -> bool:
        """The resume really is attached: the input holds the file, or the page shows its name (Ashby moves the
        file into its own widget and may clear the input)."""
        name = Path(str(r.value)).name
        loc = page.locator(f'[data-ja="{r.field.idx}"]')
        try:
            if loc.count() and loc.evaluate("(e, n) => !!(e.files && e.files[0] && e.files[0].name === n)", name):
                return True
        except Exception:                                    # noqa: BLE001
            pass
        try:
            page.wait_for_function("n => document.body && document.body.innerText.includes(n)", arg=name,
                                   timeout=10000)
            return True
        except Exception:                                    # noqa: BLE001
            return False

    def _fill_custom(self, page, loc, r: Resolution) -> bool:
        """Accessible custom dropdown / searchable combobox (role=combobox + role=option listbox, e.g.
        react-select). Open it, type the confirmed value when it is searchable, choose the ONE visible option
        that matches (same matcher as native selects), then verify the displayed selection. Anything else
        (no option, several plausible options, selection not shown) closes it untouched and returns False."""
        from job_agent.answers import match_option
        _retry(lambda: loc.click(), self.max_step_retries)
        editable = loc.evaluate("e => e.tagName === 'INPUT' || e.isContentEditable") or \
            loc.locator("input").count() > 0
        box = None
        if editable:
            box = loc if loc.evaluate("e => e.tagName === 'INPUT'") else loc.locator("input").first
        # school lists often use short names ("Riverside"): if the full name finds nothing, search by its
        # distinctive words and accept only the ONE option whose distinctive words are exactly the same
        queries = [str(r.value)]
        short = " ".join(_distinctive(str(r.value)))
        if r.key == "school" and editable and short and short.lower() != str(r.value).lower():
            queries.append(short)
        choice, opts, labels = None, [], []
        for q in queries:
            if box is not None:
                box.fill(q)
            lb_id = loc.get_attribute("aria-controls") or loc.get_attribute("aria-owns")
            scope = page.locator(f'[id="{lb_id}"]') if lb_id else page
            try:
                scope.locator('[role="option"]').first.wait_for(state="visible", timeout=3000)
            except Exception:                            # noqa: BLE001 - no options for this query
                continue
            opts = [o for o in scope.locator('[role="option"]').all() if o.is_visible()]
            labels = [{"label": (o.inner_text() or "").strip(), "idx": str(i)} for i, o in enumerate(opts)]
            choice = match_option(r.value, labels)
            if choice is None and q != queries[0]:
                same = [x["label"] for x in labels if _distinctive(x["label"]) == _distinctive(str(r.value))]
                choice = same[0] if len(same) == 1 else None
            if choice is not None:
                break
        if choice is None and not opts:
            page.keyboard.press("Escape")
            if box is not None:
                box.fill("")
            return False
        if choice is None:
            page.keyboard.press("Escape")
            if editable:
                box.fill("")
            return False
        opts[int(next(x["idx"] for x in labels if x["label"] == choice))].click()
        r.option = choice
        shown = (loc.evaluate("""e => { const v = e.value !== undefined && e.tagName === 'INPUT' ? e.value : '';
            const c = e.closest('[class*="container"], [class*="select"], div') || e;
            return (v + ' ' + (c.innerText || e.innerText || '')).trim(); }""") or "")
        return choice.strip().lower() in shown.lower()

    def prefill(self, job: JobContext, hold: bool = False, hold_timeout_s: float = 0, poll_s: float = 1.0,
                human: Callable | None = None) -> PrefillResult:
        """Fill confirmed answers. With hold=True (headed runs) the window then stays open at the review
        checkpoint until the human closes it, runs `assist-cancel`, or submits (which is recorded once)."""
        adapter = adapter_for(job.url, job.adapter)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._start()
        with self._page(job, adapter) as page:
            early: list[str] = []
            if hold:
                # the visible page is interactive while it is being prefilled: submit requests are observed from
                # the start, so a Submit clicked before the watcher begins is never lost
                rx = adapter.submit_request_rx
                page.on("request", lambda rq: early.append(rq.url) if rq.method in ("POST", "PUT") and
                        host_allowed(rq.url, adapter, job.allowed_hosts) and (rx is None or rx.search(rq.url))
                        else None)
            res = self._prefill_on(page, job, adapter)
            if hold and page.is_closed():
                res.hold = (AssistResult("SUBMISSION_UNKNOWN", f"{len(early)} request(s) to the employer's site "
                                         "while the form was being prefilled, then the window closed",
                                         posts_seen=len(early)) if early else
                            AssistResult("NOT_SUBMITTED", "no submission observed (window closed during prefill)"))
            elif hold:
                self._front(page)
                res.hold = self._watch(page, job, adapter, hold_timeout_s, None, poll_s, human, early=early)
            return res

    def _prefill_on(self, page, job: JobContext, adapter) -> PrefillResult:
        shots: list[str] = []
        stop, notes = self._open_and_check(page, job, adapter, shots)
        if stop:
            return self._write(job, adapter, stop, notes, shots, [], None)
        fields = self._wait_for_fields(page, adapter)
        self._fields = list(fields)
        self._form_at = _where(page.url)
        if not fields:
            return self._write(job, adapter, "BLOCKED", notes + ["NO_FORM_FIELDS: no application form found"],
                               shots, [], None)
        res = resolve(fields, self.answers, job.country, job.resume_pdf, job.discovery_source,
                      employer=job.employer)
        rows, reasons = [], list(notes)
        if (conflicts := start_conflicts(res)):
            # the employer's start date is before the user's confirmed availability: an eligibility mismatch,
            # reported before anything is typed or uploaded
            rows = [_row(r, None) for r in res]
            reasons += [f"START_CONFLICT: {lbl[:100]}" for lbl in conflicts]
            reasons.append("NOTHING_FILLED: eligibility mismatch on start date. Withdraw this job, or, if the "
                           "employer confirmed a later start, list the question under human_fields and re-run apply")
            return self._write(job, adapter, "NEEDS_HUMAN", reasons, shots, rows, plan_hash(res))
        # Questions without a confirmed answer do not stop the confirmed ones from being filled: they are left
        # empty, outlined on the page and listed in the review, and the status stays NEEDS_HUMAN. Nothing is
        # ever submitted; sensitive questions are never typed (they are human_at_submit / skip).
        third_party: set[str] = set()
        page.on("request", lambda rq: third_party.add(urlsplit(rq.url).hostname or "")
                if rq.method != "GET" and not host_allowed(rq.url, adapter, job.allowed_hosts) else None)
        for r in res:
            verified, result = None, None
            if r.action in ("fill", "upload"):
                current = self._current_value(page, r) if r.action == "fill" else ""
                if current:
                    # something is already there (typed by the human, or restored by the site): never overwrite
                    if _same_value(current, r.option if r.option else r.value):
                        verified, result = True, "already_correct"
                    else:
                        result = "kept_existing_value"
                        reasons.append(f"KEPT_EXISTING_VALUE (differs from your saved answer, review): "
                                       f"{r.field.label[:60]}")
                else:
                    try:
                        verified = self._fill(page, r)
                        if verified and r.action == "upload":
                            verified = self._upload_shows(page, r)
                    except NoExactDay:
                        r = Resolution(r.field, r.kind, r.key, "needs_human" if r.field.required else "skip",
                                       None, None, "date field: only the month is confirmed; no exact day is "
                                       "invented (pick the day yourself)", r.source, suggested=r.value)
                        rows.append(_row(r, None) | {"result": "left_for_you"})
                        continue
                    except Exception as exc:                 # noqa: BLE001 - recorded, run stops for human
                        verified = False
                        reasons.append(f"FILL_FAILED: {r.field.label[:60]}: {type(exc).__name__}")
                    result = "filled" if verified else ("unsupported" if r.field.widget == "custom"
                                                        else "fill_failed")
                if verified is False and r.field.required:
                    r = Resolution(r.field, r.kind, r.key, "needs_human", r.value, r.option,
                                   "value could not be set/verified")
            row = _row(r, verified)
            row["result"] = result or _result_of(r)
            if row["result"] == "filled" and verified and r.action == "fill":
                self._tool_values[(r.field.label, r.field.name)] = _typed_value(r)
            rows.append(row)
        self._prefill_drafts(page, res, rows, reasons)
        before = {_field_sig(f) for f in fields}
        try:
            appeared = [f for f in adapter.detect_fields(page) if _field_sig(f) not in before and f.required]
        except Exception:                                # noqa: BLE001
            appeared = []
        for f in appeared:                           # conditional questions revealed by our answers
            rows.append({"label": f.label, "name": f.name, "type": f.type, "required": True, "kind": "unknown",
                         "key": None, "action": "needs_human", "option": None, "source": "",
                         "reason": "appeared after filling", "verified": None, "value": None})
        annotate(rows)
        self._rows = rows
        self._highlight(page, rows, fields)
        self.resume_identity = self._resume_panel(page, job, res)
        self._shot(page, "filled", shots)
        if third_party:
            reasons.append(f"THIRD_PARTY_NON_GET_REQUESTS (not blocked, review): {', '.join(sorted(third_party))}")
        pending = [x for x in rows if x["action"] in ("needs_human", "ai_draft")]   # a draft is not an answer
        uploaded = any(x["action"] == "upload" and x["key"] == "resume" and x["verified"] for x in rows)
        if not uploaded:
            reasons.append("RESUME_NOT_UPLOADED")
        for x in pending:
            reasons.append(f"NEEDS_ANSWER: {x['label'][:80]} ({x['reason']})")
        for x in rows:
            if x["action"] == "human_at_submit":
                reasons.append(f"YOU_MUST_AT_SUBMIT: {x['label'][:80]}")
        probe = adapter.probe(page)
        status: PrefillStatus = "FORM_READY" if not pending and uploaded else "NEEDS_HUMAN"
        return self._write(job, adapter, status, reasons, shots, rows, plan_hash(res),
                           submit_buttons=probe.submit_buttons)

    def _prefill_drafts(self, page, res: list[Resolution], rows: list[dict], reasons: list[str]) -> None:
        """Type AI-generated drafts (from the job description and usable career facts) into still-empty open
        free-text questions so the user can review and edit them in place. Never sensitive questions, never over
        anything already typed; read back from the page."""
        if self.draft_provider is None:
            return
        open_rows = [(r, row) for r, row in zip(res, rows) if row["action"] in ("needs_human", "skip")
                     and r.kind in ("free_text", "unknown") and r.field.tag in ("textarea", "input")
                     and r.field.type in ("textarea", "text") and r.key in (None, "motivation_company")
                     and (r.field.tag == "textarea" or r.key == "motivation_company")   # essays, not short facts
                     and not self.answers.is_human_field(r.field)]   # a question you reserved is never drafted
        if not open_rows:
            return
        try:
            drafts = self.draft_provider([r.field.label for r, _ in open_rows]) or {}
        except Exception as exc:                             # noqa: BLE001 - drafting never breaks the prefill
            reasons.append(f"AI_DRAFTS_UNAVAILABLE: {type(exc).__name__}: {str(exc)[:100]}")
            return
        for r, row in open_rows:
            text = drafts.get(r.field.label)
            if not text or self._current_value(page, r):
                continue
            d = Resolution(r.field, r.kind, r.key, "fill", value=str(text), source="AI draft (Codex, not approved)")
            try:
                ok = self._fill(page, d)
            except Exception:                                # noqa: BLE001
                ok = False
            if ok:
                sig = (r.field.label, r.field.name)
                self._tool_values[sig] = str(text)
                self._ai_drafts.add(sig)
                row.update(action="ai_draft", result="ai_draft_filled", verified=True, source=d.source,
                           reason="AI-generated draft: review, edit or replace it before you submit")
                reasons.append(f"AI_DRAFT_TO_REVIEW: {r.field.label[:80]}")

    def _write(self, job, adapter, status, reasons, shots, rows, phash, submit_buttons=None) -> PrefillResult:
        review = {"job_id": job.job_id, "url": job.url, "adapter": adapter.name, "status": status,
                  "package_rev": job.package_rev,
                  "reasons": reasons, "fields": annotate(rows), "summary": summarize(rows), "plan_hash": phash, "screenshots": shots,
                  "submit_buttons_seen_not_clicked": submit_buttons or [], "created_at": utc_now(),
                  "note": "Nothing was submitted. Review every field; only you click Submit."}
        p = self.out_dir / "review.json"
        p.write_text(json.dumps(review, indent=1, ensure_ascii=False), encoding="utf-8")
        return PrefillResult(status, reasons, adapter.name, job.url, p, shots, phash, rows)

    # ---- human submit assist
    def assist_submit(self, job: JobContext, expected_plan_hash: str, timeout_s: float = 1200, poll_s: float = 1.0,
                      human: Callable | None = None, confirm_grace_s: float = 30.0) -> AssistResult:
        """Refill the approved plan, then watch while the human clicks Submit. `human` is a test hook that
        plays the user's part; production passes None and the real person acts in the visible window."""
        adapter = adapter_for(job.url, job.adapter)
        shots: list[str] = []
        self._start()
        with self._page(job, adapter) as page:
            early: list[str] = []
            rx = adapter.submit_request_rx
            page.on("request", lambda rq: early.append(rq.url) if rq.method in ("POST", "PUT") and
                    host_allowed(rq.url, adapter, job.allowed_hosts) and (rx is None or rx.search(rq.url)) else None)
            stop, _ = self._open_and_check(page, job, adapter, shots)
            if stop:
                return AssistResult("BLOCKED", f"{stop} before submit")
            res = resolve(adapter.detect_fields(page), self.answers, job.country, job.resume_pdf,
                          job.discovery_source, employer=job.employer)
            if plan_hash(res) != expected_plan_hash:
                return AssistResult("BLOCKED", "APPROVAL_INVALID: form/answers changed since approval; re-run apply "
                                               "and approve again")
            self._form_at = _where(page.url)
            failed = []
            for r in res:
                if r.action == "fill" and self._current_value(page, r):
                    continue                                 # a value already on the page is never overwritten
                if r.action in ("fill", "upload"):
                    try:
                        ok = self._fill(page, r) and (r.action != "upload" or self._upload_shows(page, r))
                    except Exception:                        # noqa: BLE001
                        ok = False
                    if not ok:
                        failed.append(r.field.label[:80])
            if failed:
                try:
                    gone = page.is_closed() or not adapter.form_present(page)
                except Exception:                            # noqa: BLE001
                    gone = True
                if early or gone:                            # the human may have submitted during the refill
                    return AssistResult("SUBMISSION_UNKNOWN", f"readback failed ({'; '.join(failed[:3])}) after "
                                        f"{len(early)} request(s) to the employer's site; verify by email or portal",
                                        posts_seen=len(early))
                return AssistResult("BLOCKED", "READBACK_FAILED: " + "; ".join(failed[:5]) + " (no request was "
                                    "sent; re-run apply)")
            self._shot(page, "ready_for_human_submit", shots)
            self._front(page)
            try:
                preexisting = bool(adapter.detect_confirmation(page))
            except Exception:                                # noqa: BLE001
                preexisting = False
            return self._watch(page, job, adapter, timeout_s, preexisting, poll_s, human, confirm_grace_s,
                               early=early)

    @staticmethod
    def _highlight(page, rows: list[dict], fields) -> None:
        """Outline the questions left for the human (red: required, orange: optional or sensitive). Visual only:
        an inline style on the question container; no value is changed and nothing is clicked."""
        by_name = {(f.label, f.name): f for f in fields}
        marks = []
        for x in rows:
            if x["action"] == "ai_draft":
                f = by_name.get((x["label"], x["name"]))
                if f:
                    marks.append([f.idx, "#8e24aa"])        # purple: an AI draft to review
                continue
            if x["action"] not in ("needs_human", "human_at_submit") and not (x["action"] == "skip" and x["required"]):
                if not (x["action"] == "skip" and x["kind"] in ("sensitive", "unknown", "free_text")):
                    continue
            f = by_name.get((x["label"], x["name"]))
            idx = f.idx if f and not f.options else (f.options[0]["idx"] if f and f.options else None)
            if idx:
                hint = x.get("saved_answer_hint")
                hint = None if hint in (None, "") else ("unknown (not confirmed)" if str(hint).lower() == "unknown"
                                                        else str(hint)[:200])
                marks.append([idx, "#d93025" if x["required"] or x["action"] == "needs_human" else "#f29900", hint])
        if not marks:
            return
        try:
            page.evaluate("""(marks) => {
              for (const [idx, color, hint] of marks) {
                const el = document.querySelector('[data-ja="' + idx + '"]');
                if (!el) continue;
                const box = el.closest('fieldset, [class*="fieldEntry"], [class*="field-entry"], .field, ' +
                                       '.application-question, li') || el;
                box.style.outline = '3px solid ' + color; box.style.outlineOffset = '4px';
                box.setAttribute('data-ja-todo', '1');
                // your saved answer as a visible note next to a question you answer yourself: plain text (never
                // HTML), outside every input, never typed or selected by the tool
                if (hint && !(box.nextElementSibling && box.nextElementSibling.hasAttribute('data-ja-hint'))) {
                  const note = document.createElement('div');
                  note.setAttribute('data-ja-hint', '1');
                  note.setAttribute('aria-hidden', 'true');
                  note.textContent = 'Your saved answer (check and select it yourself): ' + hint;
                  note.style.cssText = 'margin:6px 0 12px;padding:6px 10px;border-left:4px solid ' + color +
                                       ';background:#fff8e1;color:#202124;font:13px/1.4 sans-serif;';
                  box.insertAdjacentElement('afterend', note);
                }
              }
            }""", marks)
        except Exception:                                    # noqa: BLE001 - cosmetic
            pass

    def _resume_panel(self, page, job: JobContext, res: list[Resolution]) -> dict:
        """Show which resume this tab holds: path, version, job, validation status, and whether the file in the
        form's upload field is byte-identical (SHA-256) to the validated PDF. 'Open resume' opens the local PDF
        in the default viewer after re-checking its hash. Visual only: nothing in the form is changed."""
        info = resume_identity(job)
        held = None
        for r in res:
            if r.action == "upload" and r.key == "resume":
                held = self._file_held(page, r)
        if held is None:
            info["uploaded"] = "not checked (no resume field, or the site keeps the file elsewhere)"
        elif held.get("sha") and job.resume_sha256:
            info["uploaded"] = ("same file as the validated PDF (SHA-256 match)" if held["sha"] == job.resume_sha256
                                else "DIFFERENT file from the validated PDF: replace it before submitting")
        else:
            info["uploaded"] = "file present; hash not readable in this page"
        info["uploaded_matches"] = bool(held and held.get("sha") and held["sha"] == job.resume_sha256)
        try:
            page.expose_binding("jaOpenResume", lambda source: open_resume(job))
        except Exception:                                    # noqa: BLE001 - already exposed on this tab
            pass
        lines = [f"Job {job.job_id} · {job.employer} — {job.title}",
                 f"Resume {info['version']} · {info['status']} · sha256 {str(job.resume_sha256 or '')[:12]}",
                 str(info["path"]), f"Upload field: {info['uploaded']}"]
        try:
            page.evaluate(RESUME_PANEL_JS, {"lines": lines, "ok": info["uploaded_matches"]})
        except Exception:                                    # noqa: BLE001 - cosmetic
            pass
        return info

    @staticmethod
    def _front(page) -> None:
        """Show the review window: Chrome can reopen a profile minimized (its last window state), and a
        minimized window is a review window the user cannot see. Restore and maximize it (window manager only;
        nothing on the page is touched)."""
        try:
            page.bring_to_front()
        except Exception:                                    # noqa: BLE001 - cosmetic
            pass
        try:
            cdp = page.context.new_cdp_session(page)
            wid = cdp.send("Browser.getWindowForTarget")["windowId"]
            state = cdp.send("Browser.getWindowBounds", {"windowId": wid})["bounds"].get("windowState")
            if state == "minimized":
                cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
            if state != "maximized":
                cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "maximized"}})
            cdp.detach()
        except Exception:                                    # noqa: BLE001 - headless / no CDP: nothing to show
            pass

    def _start(self) -> None:
        """A new window: requests left over from an earlier window (cancel included) never act on this one."""
        self._t0 = time.time()
        (self.out_dir / CANCEL_FILE).unlink(missing_ok=True)

    def _fresh(self, p: Path) -> bool:
        """A request file written before this window started belongs to an earlier window: discard it."""
        try:
            if p.stat().st_mtime + 2 < self._t0:
                p.unlink(missing_ok=True)
                return False
            return True
        except OSError:
            return False

    def _same_form(self, page) -> bool:
        """The tab still shows the form this window opened and checked (not another page or job)."""
        return self._form_at is not None and _where(page.url) == self._form_at

    def _fill_requested(self) -> list[str] | None:
        p = self.out_dir / FILL_FILE
        if not p.is_file() or not self._fresh(p):
            return None
        try:
            labels = json.loads(p.read_text(encoding="utf-8")).get("labels") or []
        except (OSError, ValueError):
            labels = []
        p.unlink(missing_ok=True)
        return [str(x) for x in labels]

    def _fill_in_window(self, page, job: JobContext, adapter, labels: list[str]) -> None:
        """Type answers the user approved after the window opened (e.g. reviewed essay drafts) into the
        still-open form. Only the requested questions, only as per-job user overrides, only free text, and only
        into fields that are still empty: whatever the user already typed is never overwritten. Never clicks."""
        want = {_norm_label(x) for x in labels}
        out = []
        if not self._same_form(page):
            out = [{"label": x, "filled": False, "verified": None, "reason": "the window no longer shows this job's "
                    "form (navigated away): nothing typed"} for x in labels]
            (self.out_dir / FILL_RESULT).write_text(json.dumps({"at": utc_now(), "results": out}, indent=1,
                                                               ensure_ascii=False), encoding="utf-8")
            return
        try:
            answers = self.answers_loader() if self.answers_loader else self.answers
            fields = adapter.detect_fields(page)
            for r in resolve(fields, answers, job.country, None, job.discovery_source, employer=job.employer):
                if _norm_label(r.field.label) not in want:
                    continue
                item = {"label": r.field.label, "filled": False, "verified": None, "reason": ""}
                loc = page.locator(f'[data-ja="{r.field.idx}"]')
                if r.action != "fill" or r.source != "per-job override (user)":
                    item["reason"] = f"not an approved per-job answer ({r.action}: {r.reason[:80]})"
                elif r.field.tag not in ("textarea", "input") or r.field.type not in ("textarea", "text"):
                    item["reason"] = f"only free-text fields are filled here ({r.field.type})"
                elif (loc.input_value() or "").strip():
                    item["reason"] = "field already has text: left as you wrote it"
                else:
                    item["filled"] = True
                    try:
                        item["verified"] = self._fill(page, r)
                    except Exception as exc:                 # noqa: BLE001 - reported, window stays open
                        item["verified"], item["reason"] = False, f"FILL_FAILED: {type(exc).__name__}"
                    if item["verified"]:
                        self._tool_values[(r.field.label, r.field.name)] = str(r.value)
                        loc.evaluate("e => { const b = e.closest('fieldset, [class*=\"fieldEntry\"], "
                                     "[class*=\"field-entry\"], .field, .application-question, li') || e;"
                                     " b.style.outline = ''; b.removeAttribute('data-ja-todo'); }")
                out.append(item)
            found = {_norm_label(x["label"]) for x in out}
            out += [{"label": x, "filled": False, "verified": None, "reason": "question not found on the page"}
                    for x in labels if _norm_label(x) not in found]
        except Exception as exc:                             # noqa: BLE001 - the review window must survive
            out.append({"label": "", "filled": False, "verified": False, "reason": f"ERROR: {type(exc).__name__}"})
        (self.out_dir / FILL_RESULT).write_text(json.dumps({"at": utc_now(), "results": out}, indent=1,
                                                           ensure_ascii=False), encoding="utf-8")

    def _take(self, name: str) -> bool:
        p = self.out_dir / name
        if p.is_file() and self._fresh(p):
            p.unlink(missing_ok=True)
            return True
        return False

    def _take_json(self, name: str) -> dict | None:
        p = self.out_dir / name
        if not (p.is_file() and self._fresh(p)):
            return None
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {"_unreadable": True}
        p.unlink(missing_ok=True)
        return d if isinstance(d, dict) else {"_unreadable": True}

    def _audit_in_window(self, page, job: JobContext, adapter) -> None:
        """Read every field of the open form back from the page WITHOUT changing anything, and tell apart what
        the tool set (AUTO_FILLED_VERIFIED) from what the human entered (MANUAL_FILLED). Typed values are not
        stored: only whether a field holds a value."""
        out: list[dict] = []
        try:
            prev = {(x["label"], x["name"]): x for x in self._rows}
            answers = self.answers_loader() if self.answers_loader else self.answers
            for r in resolve(adapter.detect_fields(page), answers, job.country, job.resume_pdf,
                             job.discovery_source, employer=job.employer):
                sig = (r.field.label, r.field.name)
                old = prev.get(sig)
                row = _row(r, None)
                row.pop("value", None)
                row.pop("saved_answer_hint", None)
                if r.field.type == "file":
                    ok = bool(old and old.get("verified")) and (r.action != "upload" or self._upload_shows(page, r))
                    row.update(result="filled" if ok else _result_of(r), verified=ok or None)
                else:
                    cur = self._current_value(page, r)
                    tool = self._tool_values.get(sig)
                    if cur and tool is not None and sig in self._ai_drafts and cur.strip() == tool.strip():
                        row.update(result="ai_draft_filled", verified=True, action="ai_draft")
                    elif cur and tool is not None and _same_value(cur, tool):
                        row.update(result="already_correct_by_tool", verified=True)
                    elif cur:
                        row.update(result="manual", verified=None)
                    elif old is not None:
                        row.update(result=old.get("result"), action=old.get("action"), reason=old.get("reason"))
                        if tool is not None:
                            row.update(result="cleared", reason="the value the tool set is no longer on the page")
                    else:
                        row["result"] = _result_of(r)
                row["has_value"] = row["result"] in ("already_correct_by_tool", "manual") or \
                    (r.field.type == "file" and bool(row.get("verified")))
                out.append(row)
            annotate(out)
            data = {"at": utc_now(), "fields": out, "summary": summarize(out)}
        except Exception as exc:                             # noqa: BLE001 - the review window must survive
            data = {"at": utc_now(), "fields": out, "error": type(exc).__name__}
        (self.out_dir / AUDIT_RESULT).write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")

    @staticmethod
    def _file_held(page, r: Resolution) -> dict | None:
        try:
            loc = page.locator(f'[data-ja="{r.field.idx}"]')
            return loc.evaluate(FILE_HELD_JS) if loc.count() else None
        except Exception:                                    # noqa: BLE001 - input re-rendered or removed
            return None

    def _replace_resume_in_window(self, page, job: JobContext, adapter, expected_sha: str | None = None) -> None:
        """Swap the attached resume for the package's current validated PDF in the still-open form. Only the
        resume upload field is touched (no click, no other field); every other field is read before and after
        and any change is reported (values are compared in memory, never stored)."""
        out: dict = {"at": utc_now(), "replaced": False, "verified": None, "method": "", "changed_fields": [],
                     "previous_sha256": (job.resume_sha256 or "")[:16], "new_sha256": "", "reason": ""}
        try:
            if self.resume_loader is None:
                raise _Stop("this window was opened without resume replacement support")
            if not self._same_form(page):
                raise _Stop("BLOCKED: the window no longer shows this job's form (navigated away): nothing changed")
            try:
                pdf, sha, rev = self.resume_loader()
            except Exception as exc:                         # noqa: BLE001 - stale package / bytes differ
                raise _Stop(f"BLOCKED: {exc}")
            if expected_sha == "missing":
                raise _Stop("BLOCKED: the request did not name the prepared PDF; run `replace-resume` again")
            if expected_sha and sha != expected_sha:
                raise _Stop("BLOCKED: the package changed after `replace-resume` was requested; run it again")
            if not Path(pdf).is_file() or sha256_file(Path(pdf)) != sha:
                raise _Stop("BLOCKED: the PDF on disk differs from the validated artifact")
            out["new_sha256"] = sha[:16]
            answers = self.answers_loader() if self.answers_loader else self.answers
            res = resolve(adapter.detect_fields(page), answers, job.country, Path(pdf), job.discovery_source,
                          employer=job.employer)
            ups = [r for r in res if r.action == "upload" and r.key == "resume"]
            if len(ups) != 1:
                raise _Stop(f"expected one resume upload field, found {len(ups)}: nothing changed")
            up = ups[0]
            held = self._file_held(page, up)
            if (held and held.get("sha") == sha) or (not held and sha == job.resume_sha256):
                out.update(verified=bool(held), method="page file hash" if held else "",
                           reason="this PDF is already the one attached in the window: nothing changed (build and "
                                  "validate the new resume, then run `prepare`, before replacing)")
                raise _Stop("")
            others = [r for r in res if r.field.type != "file"]
            before = {(r.field.label, r.field.name): self._current_value(page, r) for r in others}
            _retry(lambda: page.locator(f'[data-ja="{up.field.idx}"]').set_input_files(str(pdf)),
                   self.max_step_retries)
            out["replaced"] = True
            page.wait_for_timeout(1500)                      # let the site take the file
            res2 = resolve(adapter.detect_fields(page), answers, job.country, Path(pdf), job.discovery_source,
                           employer=job.employer)
            up2 = next((r for r in res2 if r.action == "upload" and r.key == "resume"), None)
            held = self._file_held(page, up2) if up2 is not None else None
            if held and held.get("sha"):
                out.update(verified=held["sha"] == sha, method="page file hash")
            else:
                out.update(verified=self._upload_shows(page, up2 or up),
                           method="file name shown on the page (the page no longer exposes the file's bytes)")
            after = {(r.field.label, r.field.name): self._current_value(page, r)
                     for r in res2 if r.field.type != "file"}
            out["changed_fields"] = [k[0] for k, v in before.items() if k in after and after[k] != v]
            out["missing_fields"] = [k[0] for k in before if k not in after]
            if out["verified"]:
                job.resume_pdf, job.resume_sha256 = Path(pdf), sha
                job.package_rev = rev or job.package_rev
                for row in self._rows:
                    if row.get("action") == "upload":
                        row["value"] = str(pdf)
                self._note_resume_replaced(job, sha, out)
            else:
                out["reason"] = "the new PDF could not be confirmed as attached: check the resume in the window"
        except _Stop as stop:
            out["reason"] = out["reason"] or str(stop)
        except Exception as exc:                             # noqa: BLE001 - the review window must survive
            out["reason"] = f"ERROR: {type(exc).__name__}"
        (self.out_dir / RESUME_RESULT).write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")

    def _note_resume_replaced(self, job: JobContext, sha: str, out: dict) -> None:
        p = self.out_dir / "review.json"
        try:
            review = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        review.setdefault("resume_replacements", []).append(
            {"at": out["at"], "from": out["previous_sha256"], "to": sha[:16], "method": out["method"],
             "changed_fields": out["changed_fields"]})
        review["package_rev"] = job.package_rev
        p.write_text(json.dumps(review, indent=1, ensure_ascii=False), encoding="utf-8")

    def _cancel_requested(self) -> bool:
        p = self.out_dir / CANCEL_FILE
        if p.is_file():
            p.unlink(missing_ok=True)
            return True
        return False

    def _watch(self, page, job: JobContext, adapter, timeout_s: float, preexisting: bool | None,
               poll_s: float = 1.0, human: Callable | None = None, confirm_grace_s: float = 30.0,
               early: list[str] | None = None) -> AssistResult:
        """Keep the window open while the human works. Ends on: a recognized confirmation after a submission
        to an allowed host, the window being closed, `assist-cancel`, or the (long) timeout. Never clicks."""
        w = TabWatch(self, page, job, adapter, timeout_s, preexisting, poll_s, human, confirm_grace_s, early)
        while True:
            res = w.step()
            if res is not None:
                return res
            try:
                page.wait_for_timeout(int(poll_s * 1000))
            except Exception:                                # browser closed by the user mid-wait
                return w.finish()

    # ---------------------------------------------------------------- several tabs in ONE browser
    def open_for_review(self, job: JobContext) -> tuple:
        """Prefill this job in a new tab of the shared browser (page_factory) and leave it open for review.
        Returns (page, PrefillResult, adapter, early submit requests). The caller watches it with `watcher`."""
        if self.page_factory is None:
            raise RuntimeError("open_for_review needs a page_factory (shared browser)")
        adapter = adapter_for(job.url, job.adapter)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._start()
        page = self.page_factory()
        page.set_default_timeout(10000)
        early: list[str] = []
        rx = adapter.submit_request_rx
        page.on("request", lambda rq: early.append(rq.url) if rq.method in ("POST", "PUT") and
                host_allowed(rq.url, adapter, job.allowed_hosts) and (rx is None or rx.search(rq.url)) else None)
        res = self._prefill_on(page, job, adapter)
        if page.is_closed():
            res.hold = (AssistResult("SUBMISSION_UNKNOWN", f"{len(early)} request(s) to the employer's site "
                                     "while the form was being prefilled, then the tab closed",
                                     posts_seen=len(early)) if early else
                        AssistResult("NOT_SUBMITTED", "no submission observed (tab closed during prefill)"))
        return page, res, adapter, early

    def watcher(self, page, job: JobContext, adapter, early: list[str], timeout_s: float = 0,
                poll_s: float = 1.0) -> "TabWatch":
        return TabWatch(self, page, job, adapter, timeout_s, None, poll_s, None, 30.0, early)


RESUME_PANEL_JS = """({lines, ok}) => {
  let p = document.querySelector('[data-ja-resume-panel]'); if (p) p.remove();
  p = document.createElement('div'); p.setAttribute('data-ja-resume-panel', '1');
  p.style.cssText = 'position:fixed;right:12px;bottom:12px;z-index:2147483647;max-width:440px;padding:8px 10px;' +
    'background:#fff;border:2px solid ' + (ok ? '#188038' : '#d93025') + ';border-radius:6px;' +
    'box-shadow:0 2px 8px rgba(0,0,0,.25);font:12px/1.4 sans-serif;color:#202124;';
  for (const t of lines) { const d = document.createElement('div'); d.textContent = t;
    d.style.cssText = 'overflow-wrap:anywhere;'; p.appendChild(d); }
  const b = document.createElement('button'); b.type = 'button'; b.textContent = 'Open resume';
  b.style.cssText = 'margin-top:6px;padding:3px 10px;cursor:pointer;';
  b.addEventListener('click', ev => { ev.preventDefault(); ev.stopPropagation();
    if (window.jaOpenResume) window.jaOpenResume(); });
  const x = document.createElement('button'); x.type = 'button'; x.textContent = 'Hide';
  x.style.cssText = 'margin:6px 0 0 6px;padding:3px 10px;cursor:pointer;';
  x.addEventListener('click', ev => { ev.preventDefault(); ev.stopPropagation(); p.remove(); });
  p.appendChild(b); p.appendChild(x); document.body.appendChild(p); }"""


def resume_identity(job: JobContext) -> dict:
    """Path, version and validation status of the PDF this job's package binds (read from the run folder)."""
    p = Path(job.resume_pdf) if job.resume_pdf else None
    version = next((part for part in reversed(p.parts) if re.fullmatch(r"v\d+", part)), "v?") if p else "v?"
    status = "unknown"
    if p is not None and (p.parent / "pdf_validation.json").is_file():
        try:
            v = json.loads((p.parent / "pdf_validation.json").read_text(encoding="utf-8"))
            status = "PDF_VALIDATED" if v.get("ok") is True else \
                f"PDF_NOT_VALIDATED ({len(v.get('issues') or [])} issue(s))"
        except (OSError, ValueError, AttributeError):
            pass
    if p is not None and status == "unknown":
        for name in ("validation.json", "result.json", "report.json"):
            f = p.parent / name
            if f.is_file():
                try:
                    status = str(json.loads(f.read_text(encoding="utf-8")).get("status") or status)
                    break
                except (OSError, ValueError):
                    pass
    on_disk = sha256_file(p) if p is not None and p.is_file() else None
    if status == "unknown" and on_disk and on_disk == job.resume_sha256:
        status = "PDF_VALIDATED (bound by the package)"
    return {"path": str(p.resolve()) if p else "", "version": version, "status": status,
            "employer": job.employer, "title": job.title, "sha256": job.resume_sha256,
            "disk_matches_package": bool(on_disk and on_disk == job.resume_sha256)}


def open_resume(job: JobContext) -> str:
    """Open the job's validated PDF in the default viewer, only if its bytes still match the package."""
    p = Path(job.resume_pdf) if job.resume_pdf else None
    if p is None or not p.is_file():
        return "missing"
    if job.resume_sha256 and sha256_file(p) != job.resume_sha256:
        return "changed"                                     # never show a different file as "the" resume
    try:
        if os.name == "nt":
            os.startfile(str(p))                             # noqa: S606 - local file, user's default viewer
        else:
            import subprocess
            subprocess.run(["xdg-open", str(p)], check=False, shell=False)
    except OSError:
        return "error"
    return "opened"


class TabWatch:
    """The review checkpoint of ONE tab, advanced one poll at a time, so that several tabs of one browser are
    watched in turn. Same evidence rules as a single review window: only a submission request to an allowed
    host followed by a recognized confirmation counts; the tool never clicks anything."""

    SNAPSHOT_EVERY_S = 10.0

    def __init__(self, eng: "ApplicationEngine", page, job: JobContext, adapter, timeout_s: float,
                 preexisting: bool | None, poll_s: float = 1.0, human: Callable | None = None,
                 confirm_grace_s: float = 30.0, early: list[str] | None = None):
        self.eng, self.page, self.job, self.adapter = eng, page, job, adapter
        self.poll_s, self.confirm_grace_s = poll_s, confirm_grace_s
        # Only a submission to an allowed host is evidence (analytics beacons are not), and a confirmation
        # only counts if it appears *after* such a submission and was not already on the page.
        self.posts: list[str] = []
        rx = adapter.submit_request_rx
        page.on("request", lambda rq: self.posts.append(rq.url) if rq.method in ("POST", "PUT") and
                host_allowed(rq.url, adapter, job.allowed_hosts) and (rx is None or rx.search(rq.url)) else None)
        self.weak: list[str] = []
        if preexisting is None:
            # confirmation-like text already on the page before the human acted is never evidence by itself
            try:
                preexisting = bool(adapter.detect_confirmation(page))
            except Exception:                                # noqa: BLE001
                preexisting = False
        self.preexisting = preexisting
        if early:
            # requests seen while the form was prefilled: a recognized submit request counts; for sites without a
            # submit pattern they count only if the form is already gone (the tool's own uploads are not evidence)
            try:
                gone = not adapter.form_present(page)
            except Exception:                                # noqa: BLE001
                gone = True
            if rx is not None:
                self.posts.extend(early)
            elif gone:
                self.weak.extend(early)          # may be the tool's own upload: never enough for CONFIRMED
        if human is not None:
            human(page)
        limit = timeout_s if timeout_s and timeout_s > 0 else MAX_HOLD_S
        self.deadline = time.monotonic() + min(limit, MAX_HOLD_S)
        self.gone_since: float | None = None
        self.unsupported_hit: str | None = None
        self.cancelled = False
        self.beat_at, self.beat_n = 0.0, -1
        self.result: AssistResult | None = None
        # learning: the permitted values on the form right before the human's Submit click (kept in memory only;
        # the learning module filters them before anything is stored)
        self.snapshot: dict | None = None
        self._snap_at = 0.0
        install_snapshot_hook(page, self._on_snapshot)

    def _on_snapshot(self, payload) -> None:
        if isinstance(payload, dict) and isinstance(payload.get("fields"), dict) and not self.posts:
            self.snapshot = {"why": str(payload.get("why") or "submit"), "at": utc_now(),
                             "fields": payload["fields"]}

    def _periodic_snapshot(self) -> None:
        if self.posts or time.monotonic() - self._snap_at < self.SNAPSHOT_EVERY_S:
            return
        self._snap_at = time.monotonic()
        got = _safe_eval(self.page, SNAPSHOT_JS)
        if isinstance(got, dict) and got and not (self.snapshot or {}).get("why", "").startswith("submit"):
            self.snapshot = {"why": "periodic", "at": utc_now(), "fields": got}

    def step(self) -> AssistResult | None:
        """One poll. Returns the outcome when this tab's review is over, else None."""
        if self.result is not None:
            return self.result
        eng, page, job, adapter, posts = self.eng, self.page, self.job, self.adapter, self.posts
        if time.monotonic() >= self.deadline:
            return self.finish()
        if eng.on_heartbeat and (len(posts) != self.beat_n or time.monotonic() - self.beat_at >= 5):
            try:
                eng.on_heartbeat(len(posts))
            except Exception:                                # noqa: BLE001 - bookkeeping never ends the window
                pass
            self.beat_at, self.beat_n = time.monotonic(), len(posts)
        try:
            if page.is_closed():
                return self.finish()
            if eng._cancel_requested():
                self.cancelled = True
                return self.finish()
            req = eng._fill_requested()
            if req is not None:
                eng._fill_in_window(page, job, adapter, req)
            if eng._take(AUDIT_FILE):
                eng._audit_in_window(page, job, adapter)
            rq = eng._take_json(RESUME_FILE)
            if rq is not None:
                eng._replace_resume_in_window(page, job, adapter, rq.get("pdf_sha256") or "missing")
            self._periodic_snapshot()
            hit = adapter.detect_confirmation(page)
            # a confirmation counts only after a submit request, and only if it was not already on screen
            # before that request (unless the form itself is gone)
            if hit and posts and not ((self.preexisting or self.unsupported_hit) and adapter.form_present(page)):
                p = eng.out_dir / "screenshots" / "confirmation.png"
                try:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(p), full_page=True)
                except Exception:                    # noqa: BLE001 - outcome recorded without screenshot
                    p = None
                self.result = AssistResult("CONFIRMED", hit[:200], page.url, str(p) if p else None, len(posts))
                eng.last_snapshot = self.snapshot
                return self.result
            if hit and not posts and not self.preexisting:
                self.unsupported_hit = hit[:200]     # confirmation-like text without an observed submission
            if posts and not adapter.form_present(page):
                # a submission went out and the form is gone, but no recognizable confirmation (yet)
                self.gone_since = self.gone_since or time.monotonic()
                if time.monotonic() - self.gone_since >= self.confirm_grace_s:
                    return self.finish()
        except Exception:                                    # browser closed by the user mid-wait
            return self.finish()
        return None

    def finish(self) -> AssistResult:
        if self.result is not None:
            return self.result
        page = self.page
        self.eng.last_snapshot = self.snapshot
        try:
            closed = page.is_closed()
        except Exception:                                    # noqa: BLE001
            closed = True
        posts = self.posts or self.weak
        if posts:
            # A submission attempt was observed but not confirmed: reserve the slot, never retry blindly.
            try:
                present = not closed and self.adapter.form_present(page)
            except Exception:                                # noqa: BLE001
                present = False
            still = " (the form is still on screen)" if present else ""
            seen = ", ".join(sorted({urlsplit(u).path for u in posts}))[:300]   # never query strings
            self.result = AssistResult("SUBMISSION_UNKNOWN", f"{len(posts)} submission request(s) observed{still} "
                                       f"[{seen}], but no confirmation page was recognized", "" if closed else
                                       urlsplit(page.url)._replace(query="", fragment="").geturl(), None,
                                       len(posts))
        elif self.unsupported_hit:
            self.result = AssistResult("SUBMISSION_UNKNOWN", "confirmation-like text appeared without an observed "
                                       f"submission ({self.unsupported_hit!r}); verify by email/portal",
                                       "" if closed else page.url, None, 0)
        else:
            why = ("cancelled with assist-cancel" if self.cancelled else "window closed" if closed
                   else "review window timed out")
            self.result = AssistResult("NOT_SUBMITTED", f"no submission observed ({why})", posts_seen=0)
        return self.result


# permitted values of the detected fields (data-ja), read in the page. Never: passwords, hidden inputs, files,
# CAPTCHA / token / session fields. The learning module drops sensitive, legal and consent questions on top.
SNAPSHOT_FIELDS_JS = """() => { const out = {};
  for (const e of document.querySelectorAll('[data-ja]')) {
    const id = e.getAttribute('data-ja'); const t = (e.type || '').toLowerCase();
    const nm = ((e.name || '') + ' ' + (e.id || '') + ' ' + (e.getAttribute('autocomplete') || '')).toLowerCase();
    if (['password', 'hidden', 'file'].includes(t) || /captcha|recaptcha|hcaptcha|turnstile|token|csrf|session|otp|passw/.test(nm)) continue;
    if (t === 'checkbox' || t === 'radio' || e.getAttribute('role') === 'radio' || e.getAttribute('role') === 'checkbox') {
      out[id] = {checked: !!(e.checked || e.getAttribute('aria-checked') === 'true' || e.getAttribute('aria-pressed') === 'true')};
    } else if (e.tagName === 'SELECT') {
      const o = e.options[e.selectedIndex]; out[id] = {value: o ? o.text.trim().slice(0, 500) : ''};
    } else if ('value' in e) { out[id] = {value: String(e.value || '').slice(0, 6000)}; }
  }
  return out; }"""
SNAPSHOT_JS = "(" + SNAPSHOT_FIELDS_JS + ")()"
SNAPSHOT_HOOK_JS = """(() => { if (window.__jaSnapHook) return; window.__jaSnapHook = 1;
  const read = """ + SNAPSHOT_FIELDS_JS + """;
  const snap = (why) => { try { if (window.jaSnapshot) window.jaSnapshot({why: why, fields: read()}); } catch (_) {} };
  // passive, capture phase: observes the click, never prevents or changes it
  document.addEventListener('click', ev => { try {
    const b = ev.target && ev.target.closest && ev.target.closest('button, input[type=submit], [role=button]');
    if (!b) return; const txt = (b.innerText || b.value || '').toLowerCase();
    if (b.type === 'submit' || /submit|apply|send application/.test(txt)) snap('submit_click'); } catch (_) {} }, true);
  document.addEventListener('submit', () => snap('submit_event'), true);
})()"""


def install_snapshot_hook(page, callback) -> None:
    """Observe the human's Submit click to keep the form's permitted values (learning). Passive listener:
    never prevents, delays or changes the submission. Failures are ignored (learning is optional)."""
    try:
        page.expose_binding("jaSnapshot", lambda source, payload: callback(payload))
    except Exception:                                        # noqa: BLE001 - already exposed / closed page
        pass
    try:
        page.add_init_script(SNAPSHOT_HOOK_JS)
        page.evaluate(SNAPSHOT_HOOK_JS)
    except Exception:                                        # noqa: BLE001
        pass


def _where(url: str) -> tuple[str, str]:
    u = urlsplit(url or "")
    return ((u.hostname or "").lower(), u.path.rstrip("/"))


class _Stop(Exception):
    """Ends an in-window request early with a reason (the window itself stays open)."""


GENERIC_SCHOOL_WORDS = {"university", "college", "institute", "of", "the", "at", "school", "and", "&"}


def _distinctive(name: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return [w for w in words if w not in GENERIC_SCHOOL_WORDS]


def _typed_value(r: Resolution) -> str:
    """What the tool actually put on the page (a number input only gets the number: '3.95/4.0' -> '3.95')."""
    if r.option:
        return str(r.option)
    if r.field.type == "number" and (m := re.search(r"-?\d+(?:\.\d+)?", str(r.value))):
        return m.group(0)
    return str(r.value)


def _same_value(current: str, wanted) -> bool:
    norm = lambda s: re.sub(r"[\s\-().+]", "", str(s or "")).lower()   # noqa: E731 - phone/format tolerant
    return bool(current) and norm(current) == norm(wanted)


def _result_of(r: Resolution) -> str:
    if r.action in ("needs_human", "human_at_submit"):
        return "manual_review"
    if r.action == "skip" and "matches no single option" in (r.reason or ""):
        return "ambiguous"
    if r.action == "skip":
        return "manual_review" if r.kind in ("sensitive", "free_text") else "not_answered"
    return r.action


def _row(r: Resolution, verified) -> dict:
    d = {"label": r.field.label, "name": r.field.name, "type": r.field.type, "required": r.field.required,
         "kind": r.kind, "key": r.key, "action": r.action, "option": r.option, "source": r.source,
         "reason": r.reason, "verified": verified,
         "saved_answer_hint": r.suggested}            # private review aid; never typed into the form
    d["value"] = None if r.value is None else (Path(str(r.value)).name if r.action == "upload" else r.value)
    return d


__all__ = ["ApplicationEngine", "BrowserSession", "JobContext", "PrefillResult", "AssistResult", "host_allowed",
           "page_matches_job", "plan_hash", "FormField", "asdict"]

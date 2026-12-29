"""Local Job Search Dashboard (FastAPI + Jinja2; plain HTML forms, no external assets, no Node).

Security
    * bound to 127.0.0.1 only (``serve``); requests whose Host is not localhost/127.0.0.1 are refused (DNS
      rebinding);
    * a random access token per launch (``/login?token=...`` sets an HttpOnly, SameSite=Strict cookie);
    * CSRF: every POST carries a per-session token and must come from the same origin;
    * every state change is written to the ``audit_log`` table;
    * no Send button and no send route: email leaves only from Gmail, by the user.
The database is the single source of truth; this module only calls the existing modules.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from job_agent import outreach as O

HERE = Path(__file__).parent


def changes_token(repo) -> str:
    """A short fingerprint of what the dashboard lists (applications, resume artifacts, outreach). It changes
    when a job is prepared, an outcome is recorded or an outreach record/draft changes; not on every
    discovery fetch, so open pages are not refreshed needlessly."""
    parts = []
    for q in ("SELECT COUNT(*), MAX(updated_at) FROM applications", "SELECT COUNT(*), MAX(id) FROM artifacts",
              "SELECT COUNT(*), MAX(updated_at) FROM outreach"):
        try:
            parts.append(repr(tuple(repo.conn.execute(q).fetchone())))
        except Exception:                                  # noqa: BLE001 - a missing table never breaks a page
            parts.append("-")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]
COOKIE = "ja_dash"
NAV = [("/", "Overview"), ("/applications", "Job Applications"), ("/outreach", "Startup Outreach"), ("/discovery", "Discovery"),
       ("/inbox", "Inbox & OA"), ("/resumes", "Resume Library"), ("/memory", "Answer Memory"),
       ("/analytics", "Analytics"), ("/resources", "Resources"), ("/settings", "Settings")]
LOCAL_HOSTS = {"127.0.0.1", "localhost"}


def same_origin(request: Request) -> bool:
    """A state-changing request must come from this exact origin (scheme, host AND port), never just "some
    localhost page". Fetch metadata first: anything the browser labels cross-site/same-site is refused. Then the
    Origin (or, without one, the Referer) must equal this server's origin. `Origin: null` (a page served with a
    no-referrer policy, e.g. one still open from before the fix) is accepted only when the browser itself
    reports Sec-Fetch-Site: same-origin. A request with no origin evidence at all is left to the CSRF token
    and the SameSite=Strict cookie (non-browser clients)."""
    site = (request.headers.get("sec-fetch-site") or "").lower()
    if site and site not in ("same-origin", "none"):
        return False
    own = f"{request.url.scheme}://{(request.headers.get('host') or '').lower()}"
    origin = (request.headers.get("origin") or "").strip().lower()
    if origin == "null":
        return site == "same-origin"
    if origin:
        return origin == own
    referer = (request.headers.get("referer") or "").strip().lower()
    if referer:
        return referer == own or referer.startswith(own + "/")
    return True


def create_app(cfg, repo, token: str | None = None, launcher=None) -> FastAPI:
    token = token or secrets.token_urlsafe(24)
    csrf_key = secrets.token_bytes(32)
    repo = _PerThreadRepo(repo)                          # SQLite connections never cross threads
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.token, app.state.cfg, app.state.repo = token, cfg, repo
    tpl = Jinja2Templates(directory=str(HERE / "templates"))
    tpl.env.globals.update(NAV=NAV, NO_OPENING=O.NO_OPENING, CATEGORIES=O.CATEGORIES)
    launcher = launcher or _launch_review_tabs

    def csrf_for(session: str) -> str:
        return hmac.new(csrf_key, session.encode(), hashlib.sha256).hexdigest()

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in LOCAL_HOSTS:
            return PlainTextResponse("local access only", status_code=400)
        if request.url.path == "/login":
            return await call_next(request)
        if not hmac.compare_digest(request.cookies.get(COOKIE, ""), token):
            return PlainTextResponse("open the dashboard with the link printed by `python -m job_agent dashboard`",
                                     status_code=401)
        resp = await call_next(request)
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                   "img-src 'self' data:; frame-src 'self'; script-src 'self'")   # own static file only, never inline
        # "same-origin": our own form posts carry their real Origin/Referer; nothing leaks to other sites.
        # ("no-referrer" made Edge/Chrome send `Origin: null` on every same-origin POST, refusing all of them.)
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    async def checked(request: Request):
        """CSRF + same-origin check for every state-changing request; returns the form."""
        from fastapi import HTTPException
        if not same_origin(request):
            raise HTTPException(403, "cross-site request refused")
        form = await request.form()
        if not hmac.compare_digest(str(form.get("csrf") or ""), csrf_for(token)):
            raise HTTPException(403, "invalid or missing CSRF token")
        return form

    def page(request: Request, name: str, **ctx):
        ctx.setdefault("flash", request.query_params.get("msg", ""))
        ctx.setdefault("gmail_alerts", _gmail_alerts(cfg))
        ctx.setdefault("changes_token", changes_token(repo))
        return tpl.TemplateResponse(request, name, {"csrf": csrf_for(token), "path": request.url.path, **ctx})

    @app.get("/api/changes")
    def api_changes():
        """Read-only change marker for the auto-refresh script (behind the same login cookie)."""
        from fastapi.responses import JSONResponse
        return JSONResponse({"token": changes_token(repo)}, headers={"Cache-Control": "no-store"})

    def refresh_panels():
        from job_agent import refresh as RF
        try:
            return RF.panels(cfg, repo)
        except Exception as exc:                          # noqa: BLE001 - the panel never breaks a page
            return {"error": f"refresh status unavailable: {type(exc).__name__}"}

    @app.get("/partials/refresh", response_class=HTMLResponse)
    def refresh_partial(request: Request):
        """The refresh status panel alone; the auto-refresh script swaps it in place every 60 s."""
        return tpl.TemplateResponse(request, "refresh_panel.html",
                                    {"rp": refresh_panels(), "csrf": csrf_for(token),
                                     "back": _safe_back(request.query_params.get("back"))},
                                    headers={"Cache-Control": "no-store"})

    @app.post("/refresh/{mode}")
    async def refresh_now(mode: str, request: Request):
        """Start one discovery or outreach pass now, through the same script and guards as the scheduled pass
        (duplicate, memory, eligibility, lazy PDFs, daily outreach limit). Never submits, never sends."""
        from job_agent import refresh as RF
        form = await checked(request)
        back = _safe_back(str(form.get("back") or ""))
        if mode not in RF.MODES:
            return RedirectResponse(back + "?msg=unknown+refresh", status_code=303)
        ok, msg = RF.start(cfg, mode)
        O.audit(repo, "dashboard", f"refresh_{mode}", "automation", mode, ("started " if ok else "refused ") + msg[:150])
        return RedirectResponse(back + "?msg=" + _q(msg), status_code=303)

    @app.get("/static/autorefresh.js")
    def autorefresh_js():
        return FileResponse(HERE / "static" / "autorefresh.js", media_type="application/javascript",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/login")
    def login(request: Request):
        t = request.query_params.get("token", "")
        if not hmac.compare_digest(t, token):
            return PlainTextResponse("wrong or expired link", status_code=401)
        r = RedirectResponse("/", status_code=303)
        r.set_cookie(COOKIE, token, httponly=True, samesite="strict")
        return r

    # ---------------------------------------------------------------- overview
    @app.get("/", response_class=HTMLResponse)
    def overview(request: Request):
        from job_agent.resources import ResourceManager
        rm = ResourceManager(cfg)
        t = rm.tier()
        return page(request, "overview.html", s=overview_stats(cfg, repo), rp=refresh_panels(),
                    res={"tier": t.name, "message": t.message, "phases": rm.phases(), "paused": rm.paused()})

    # ---------------------------------------------------------------- applications
    @app.get("/applications", response_class=HTMLResponse)
    def applications(request: Request):
        from job_agent.dashboard import app_status as A
        from job_agent.replenish import la_day
        from job_agent.resources import ResourceManager
        qp = request.query_params
        today = la_day(datetime.now(timezone.utc), cfg.search.timezone)
        day = qp.get("day") or today
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            day = today
        f = {k: (qp.get(k) or "").strip()[:60] for k in ("status", "country", "company", "priority", "source")}
        allr = A.rows(cfg, repo)
        queue = A.order(A.apply_filters([r for r in allr if r["status"] in A.PENDING + ("SELECTED",)], f))
        uncertain = [r for r in allr if r["status"] == "SUBMISSION_UNKNOWN"]
        hist = sorted((r for r in allr if r["status"] in ("CONFIRMED", "SUBMITTED")
                       and (qp.get("history") == "all" or r["submitted_day"] == day)),
                      key=lambda r: r["confirmed_at"] or r["submitted_at"] or "", reverse=True)
        tier = ResourceManager(cfg).tier()
        n = 0 if not tier.new_work else min(5, tier.max_tabs)
        return page(request, "applications.html", s=A.summary(cfg, allr, day), day=day, today=today, f=f,
                    queue=queue, uncertain=uncertain, hist=A.apply_filters(hist, {**f, "status": ""}),
                    history_all=qp.get("history") == "all", next_n=n, next_ids=A.next_batch(allr, n),
                    mem=tier.message, labels=A.LABELS,
                    countries=sorted({r["country"] for r in allr if r["country"]}),
                    sources=sorted({r["src"]["platform"] for r in allr}),
                    tiers=sorted({r["tier"] for r in allr if r["tier"]}), rp=refresh_panels())

    @app.post("/applications/review-next")
    async def review_next(request: Request):
        """Opens the next eligible prepared applications (by priority) in ONE browser, as many tabs as memory
        allows now (5 / 3 / 1; none when memory is critical). You review and submit yourself."""
        from job_agent.dashboard import app_status as A
        from job_agent.resources import ResourceManager
        await checked(request)
        tier = ResourceManager(cfg).tier()
        if not tier.new_work:
            return RedirectResponse("/applications?msg=" + _q(f"Not started: {tier.message}. Close other "
                                                                  "programs and try again."), status_code=303)
        n = min(5, tier.max_tabs)
        ids = A.next_batch(A.rows(cfg, repo), n)
        if not ids:
            return RedirectResponse("/applications?msg=no+prepared+applications+to+review", status_code=303)
        launcher(cfg, ids, n)
        O.audit(repo, "dashboard", "review_next_launch", "applications", ",".join(ids), f"tabs={n}")
        return RedirectResponse("/applications?msg=" + _q(f"Opening {len(ids)} application(s) in one browser "
                                                              f"({n} tab(s) at a time). Submit each one yourself."),
                                status_code=303)

    @app.post("/applications/{job_id}/resolve")
    async def resolve(job_id: str, request: Request):
        """Your answer for an uncertain outcome. Moves the one existing application; never creates another."""
        from job_agent.package import record_manual
        from job_agent.tracker import TransitionError
        form = await checked(request)
        outcome = str(form.get("outcome") or "")
        ref = str(form.get("ref") or "").strip()
        st = {"confirmed": "CONFIRMED", "not_submitted": "NOT_SUBMITTED", "failed": "FAILED"}.get(outcome)
        row = repo.conn.execute("SELECT status FROM applications WHERE job_id=?", (job_id,)).fetchone()
        if st is None or row is None or row["status"] != "SUBMISSION_UNKNOWN":
            return RedirectResponse("/applications?msg=only+an+uncertain+outcome+can+be+resolved+here",
                                    status_code=303)
        from job_agent.package import acknowledge_interruptions, attempt_state, unacknowledged_interruptions
        if attempt_state(cfg, job_id) == "live":
            return RedirectResponse("/applications?msg=the+review+window+for+this+job+is+still+open%3B+close+it+first",
                                    status_code=303)
        try:                                   # same path as `record` (CLI); the tracker moves the ONE application
            record_manual(repo, job_id, st, ref=ref or None, interrupted=bool(unacknowledged_interruptions(cfg,
                                                                                                         job_id)))
            acknowledge_interruptions(cfg, job_id)
            repo.event("record", st, job_id=job_id, message=f"user-attested via dashboard: {ref[:200]}")
        except TransitionError as exc:
            return RedirectResponse("/applications?msg=" + _q(f"Not recorded: {exc}"), status_code=303)
        O.audit(repo, "dashboard", "outcome_resolved", "applications", job_id, f"{st} {ref[:100]}")
        return RedirectResponse("/applications?msg=" + _q(f"Recorded {job_id}: {st.lower().replace('_', ' ')}"),
                                status_code=303)

    @app.get("/evidence/{job_id}/confirmation.png")
    def evidence_shot(job_id: str):
        from fastapi.responses import FileResponse
        from job_agent.dashboard import app_status as A
        if not re.fullmatch(r"[0-9a-f]{16}", job_id):
            return PlainTextResponse("not found", status_code=404)
        p = A.screenshot_path(cfg, job_id)
        return FileResponse(p, media_type="image/png") if p.is_file() else PlainTextResponse("not found", 404)

    @app.post("/applications/review-tabs")
    async def review_tabs(request: Request):
        form = await checked(request)
        one = str(form.get("one") or "")
        ids = [one] if one else [str(x) for x in form.getlist("job_id")][:30]      # a row's own Review button
        tabs = max(1, min(5, int(form.get("tabs") or 5)))
        if not ids:
            return RedirectResponse("/applications?msg=select+at+least+one+job", status_code=303)
        from job_agent.dashboard import app_status as A
        ok = {r["job_id"] for r in A.rows(cfg, repo) if r["status"] in A.PENDING and r["fresh"]["eligible"]}
        dropped = [i for i in ids if i not in ok]          # strict 24 h policy, checked again at launch
        ids = [i for i in ids if i in ok]
        if not ids:
            return RedirectResponse("/applications?msg=not+opened:+posting+older+than+24h+or+date+unverified",
                                    status_code=303)
        launcher(cfg, ids, tabs)
        O.audit(repo, "dashboard", "review_tabs_launch", "applications", ",".join(ids), f"tabs={tabs}")
        extra = f";+{len(dropped)}+skipped+(not+fresh)" if dropped else ""
        return RedirectResponse(f"/applications?msg=review-tabs+started+for+{len(ids)}+job(s){extra}", status_code=303)

    # ---------------------------------------------------------------- outreach
    @app.get("/outreach", response_class=HTMLResponse)
    def outreach(request: Request):
        q = request.query_params
        f = {k: q.get(k) or None for k in ("company", "country", "category", "review_status", "sponsorship",
                                           "role_family", "source")}
        day = q.get("day") or None
        archived = q.get("archived") if q.get("archived") in ("all", "only") else "hide"   # default view: active
        rows = O.queue(repo, day, archived=archived, **f)
        days = [r[0] for r in repo.conn.execute("SELECT DISTINCT day FROM outreach ORDER BY day DESC")]
        prof = _style_profile_safe(cfg)
        sources = sorted({r["discovery_platform"] for r in O.queue(repo, day)})
        try:
            from job_agent.startup_sources import source_stats
            src_stats = source_stats(repo)
        except Exception:                                      # noqa: BLE001  (older DB without the table)
            src_stats = []
        return page(request, "outreach.html", rows=rows, f=f, day=day or "", days=days, sources=sources,
                    src_stats=src_stats,
                    prof=prof, view=q.get("view") or "cards", rp=refresh_panels(), archived=archived)

    @app.post("/outreach/{oid}/save")
    async def outreach_save(oid: str, request: Request):
        form = await checked(request)
        res = O.save_edit(repo, oid, int(form.get("version") or 0), cfg.candidate.available_from,
                          to=str(form.get("to") or "") or None, subject=str(form.get("subject") or ""),
                          body=str(form.get("body") or ""), client=_drafts_client(cfg))
        msg = "saved" if res.ok else ("CONFLICT: " if res.conflict else "not saved: ") + "; ".join(res.problems)
        return RedirectResponse(f"/outreach?msg={_q(msg)}#{oid}", status_code=303)

    @app.post("/outreach/{oid}/company")
    async def company_save(oid: str, request: Request):
        form = await checked(request)
        rec = repo.conn.execute("SELECT company_id FROM outreach WHERE id=?", (oid,)).fetchone()
        if rec is None:
            return RedirectResponse("/outreach?msg=unknown+record", status_code=303)
        fields = {k: str(form.get(k) or "").strip() for k in ("careers_url", "linkedin_url", "country", "location",
                                                              "size", "funding_stage", "product", "sponsorship")}
        sets = {k: v for k, v in fields.items() if v}
        if sets:
            repo.conn.execute(f"UPDATE companies SET {', '.join(f'{k}=?' for k in sets)}, updated_at=? WHERE id=?",
                              [*sets.values(), O.utc_now(), rec["company_id"]])
            O.audit(repo, "dashboard", "company_edit", "company", rec["company_id"], ",".join(sets))
        return RedirectResponse(f"/outreach?msg=company+saved#{oid}", status_code=303)

    @app.post("/outreach/export")
    async def outreach_export(request: Request):
        form = await checked(request)
        day = str(form.get("day") or datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        files = O.export_markdown(repo, cfg.root, day)
        O.audit(repo, "dashboard", "export_markdown", "outreach", day, ",".join(p.name for p in files))
        return RedirectResponse(f"/outreach?day={day}&msg=exported+{_q(str(files[0]))}", status_code=303)

    # ---------------------------------------------------------------- inbox / OA
    @app.get("/inbox", response_class=HTMLResponse)
    def inbox(request: Request):
        rows = [dict(r) for r in repo.conn.execute(
            "SELECT kind, company, role, platform, deadline_utc, deadline_note, job_id, status, received_at "
            "FROM mail_events ORDER BY COALESCE(deadline_utc, received_at) DESC LIMIT 300").fetchall()]
        return page(request, "inbox.html", rows=rows, mail_enabled=cfg.mail.enabled)

    # ---------------------------------------------------------------- resumes
    @app.get("/resumes", response_class=HTMLResponse)
    def resumes(request: Request):
        from job_agent import storage
        from job_agent.resume_library import build_index
        idx = build_index(repo)
        plan = storage.cleanup_plan(cfg, repo).as_dict() if request.query_params.get("dryrun") else None
        rep = storage.usage_report(cfg) if request.query_params.get("usage") else None
        return page(request, "resumes.html", idx=idx, plan=plan, rep=rep,
                    report_text=storage.format_report(rep) if rep else "")

    @app.get("/resume-file/{sha}")
    def resume_file(sha: str):
        from job_agent.util import sha256_file
        row = repo.conn.execute("SELECT pdf_path FROM artifacts WHERE pdf_hash=? AND validation_status="
                                "'PDF_VALIDATED' ORDER BY id DESC", (sha,)).fetchone()
        if row is None or not Path(row["pdf_path"]).is_file() or sha256_file(Path(row["pdf_path"])) != sha:
            return PlainTextResponse("not a validated resume (or changed on disk)", status_code=404)
        return FileResponse(row["pdf_path"], media_type="application/pdf")

    # ---------------------------------------------------------------- answer memory
    @app.get("/memory", response_class=HTMLResponse)
    def memory(request: Request):
        from job_agent.learning import Memory
        return page(request, "memory.html", entries=Memory.load(cfg.root).entries)

    @app.post("/memory/{eid}")
    async def memory_action(eid: str, request: Request):
        from datetime import date
        from job_agent.learning import Memory
        form = await checked(request)
        action = str(form.get("action") or "")
        m = Memory.load(cfg.root)
        e = m.get(eid)
        if e is None:
            return RedirectResponse("/memory?msg=unknown+entry", status_code=303)
        if action == "disable":
            e["status"] = "disabled"
        elif action == "confirm":
            e["status"] = "confirmed" if e["status"] in ("candidate", "disabled") else e["status"]
            e["last_verified"] = date.today().isoformat()
        elif action == "edit":
            e.setdefault("versions", []).append({"answer": e.get("answer"), "status": e.get("status"),
                                                 "until": O.utc_now()})
            e["answer"] = str(form.get("answer") or "")
            e["status"] = "example" if e["status"] == "example" else "confirmed"
            e["last_verified"] = date.today().isoformat()
        elif action == "delete":
            m.entries.remove(e)
        else:
            return RedirectResponse("/memory?msg=unknown+action", status_code=303)
        m.save()
        O.audit(repo, "dashboard", f"memory_{action}", "memory", eid, "")
        return RedirectResponse(f"/memory?msg={action}+done", status_code=303)

    # ---------------------------------------------------------------- analytics / settings
    @app.get("/analytics", response_class=HTMLResponse)
    def analytics(request: Request):
        q = lambda sql: [dict(r) for r in repo.conn.execute(sql).fetchall()]          # noqa: E731
        return page(request, "analytics.html",
                    apps=q("SELECT status, COUNT(*) n FROM applications GROUP BY status ORDER BY n DESC"),
                    outreach=q("SELECT category, sent_status, reply_status, COUNT(*) n FROM outreach "
                               "GROUP BY 1,2,3 ORDER BY 1"),
                    jobs=q("SELECT status, COUNT(*) n FROM jobs GROUP BY status ORDER BY n DESC"),
                    by_source=__import__("job_agent.attribution", fromlist=["by_source"]).by_source(repo))

    _funnel_cache: dict = {}

    @app.get("/discovery", response_class=HTMLResponse)
    def discovery_page(request: Request, days: int = 7):
        """Discovery diagnostics: funnel overall and per country, source health, graduate-programme backlog."""
        import time as _t
        from job_agent.discovery_audit import funnel, grad_backlog, REASON_GROUPS
        days = days if days in (1, 3, 7, 14) else 7
        hit = _funnel_cache.get(days)
        if not hit or _t.monotonic() - hit[0] > 120:          # the funnel reads a week of postings: cache 2 min
            hit = (_t.monotonic(), funnel(cfg, repo, since_hours=24.0 * days))
            _funnel_cache[days] = hit
        quotas = dict(cfg.search.international_country_quotas or {})
        return page(request, "discovery.html", f=hit[1], days=days, quotas=quotas, grad=grad_backlog(repo),
                    target=cfg.search.target_daily_applications, fallback=list(cfg.search.fallback_windows or []))

    @app.get("/resources", response_class=HTMLResponse)
    def resources_page(request: Request):
        from job_agent.resources import ResourceManager
        return page(request, "resources.html", r=ResourceManager(cfg).snapshot(),
                    tiers=cfg.resources.tiers_gb, target=cfg.search.target_daily_applications)

    @app.get("/settings", response_class=HTMLResponse)
    def settings(request: Request):
        safe = {"availability (candidate.available_from)": cfg.candidate.available_from,
                "daily application target": cfg.search.target_daily_applications,
                "review tabs": cfg.resources.review_tabs, "Gmail reading enabled": cfg.mail.enabled,
                "resume reuse thresholds": f"{cfg.resume_library.reuse_threshold} / "
                                           f"{cfg.resume_library.edit_threshold}",
                "retention": f"submitted resume kept permanently; withdrawn/expired "
                             f"{cfg.storage.retention.rejected_days} d; screenshots "
                             f"{cfg.storage.retention.screenshot_days} d; base resumes per family "
                             f"{cfg.storage.retention.base_resumes_per_family}",
                "automatic cleanup": cfg.storage.auto_cleanup, "temp folder": cfg.storage.temp_dir}
        audit = [dict(r) for r in repo.conn.execute(
            "SELECT ts, actor, action, entity, entity_id FROM audit_log ORDER BY id DESC LIMIT 50").fetchall()]
        return page(request, "settings.html", safe=safe, audit=audit)

    return app


# -------------------------------------------------------------------- helpers
class _PerThreadRepo:
    """The same database file, one connection per worker thread (the server runs handlers in a thread pool)."""

    def __init__(self, repo):
        import threading
        self._path = Path(repo.conn.execute("PRAGMA database_list").fetchone()[2])
        self._local = threading.local()
        self._local.repo = repo
        self._owner = threading.get_ident()

    def _repo(self):
        r = getattr(self._local, "repo", None)
        if r is None:
            from job_agent.db import Repo
            r = self._local.repo = Repo(self._path)
        return r

    def __getattr__(self, name):
        return getattr(self._repo(), name)


def _q(s: str) -> str:
    from urllib.parse import quote
    return quote(s[:300])


def _gmail_alerts(cfg) -> list[dict]:
    """Authorizations the user enabled that are missing, expiring, expired or refused (no token values)."""
    from job_agent.mail.gmail import token_status
    wanted = [p for p, on in (("drafts", cfg.mail.drafts_enabled), ("read", cfg.mail.enabled)) if on]
    out = []
    for p in wanted:
        s = token_status(cfg.path(cfg.mail.secrets_dir), p, testing=cfg.mail.oauth_testing)
        if s["state"] != "ok":
            out.append({**s, "command": f".venv/Scripts/python.exe -m job_agent mail-auth --purpose {p}"})
    return out


def _style_profile_safe(cfg):
    """The outreach style profile (signature links, attachment name), or None when the profile is unreadable."""
    try:
        from job_agent.cli_outreach import style_profile
        return style_profile(cfg)
    except Exception:                                    # noqa: BLE001 - the page still renders without it
        return None


def _confirmed_on(cfg, repo, day: str) -> int:
    from job_agent.dashboard import app_status as A
    return sum(1 for r in repo.conn.execute("SELECT confirmed_at, submitted_at FROM applications WHERE "
                                            "status='CONFIRMED'")
               if A.local_day(r["confirmed_at"] or r["submitted_at"], cfg.search.timezone) == day)


def overview_stats(cfg, repo) -> dict:
    from job_agent.replenish import la_day
    day = la_day(datetime.now(timezone.utc), cfg.search.timezone)
    one = lambda sql, *a: (repo.conn.execute(sql, a).fetchone() or [0])[0]           # noqa: E731
    try:
        left = cfg.execution.engine_budget() - repo.engine_calls_today("codex", cfg.search.timezone)
    except Exception:                                    # noqa: BLE001
        left = None
    return {
        "day": day, "target": cfg.search.target_daily_applications,
        "confirmed_today": _confirmed_on(cfg, repo, day),     # CONFIRMED with its time on `day` (LA), only
        "confirmed_total": one("SELECT COUNT(*) FROM applications WHERE status IN ('CONFIRMED','SUBMITTED')"),
        "pending_review": one("SELECT COUNT(*) FROM applications WHERE status IN ('RESUME_READY','FORM_READY',"
                              "'APPROVED')"),
        "uncertain": one("SELECT COUNT(*) FROM applications WHERE status='SUBMISSION_UNKNOWN'"),
        "startup_drafts": one("SELECT COUNT(*) FROM outreach WHERE review_status IN ('DRAFTED_LOCAL',"
                              "'DRAFTED_GMAIL') AND sent_status='NOT_SENT'"),
        "replies": one("SELECT COUNT(*) FROM outreach WHERE reply_status='REPLIED'"),
        "oa_deadlines": one("SELECT COUNT(*) FROM mail_events WHERE kind='OA' AND deadline_utc>=?",
                            datetime.now(timezone.utc).isoformat()),
        "interviews": one("SELECT COUNT(*) FROM mail_events WHERE kind='INTERVIEW'"),
        "codex_left": left, "availability": O.availability_text(cfg.candidate.available_from),
    }


def _safe_back(back: str | None) -> str:
    """Where to return after a refresh click: one of our own pages, never another site."""
    return back if back in {href for href, _ in NAV} else "/"


def _unresolved(cfg, job_id: str) -> list[str]:
    from job_agent.package import package_dir
    p = package_dir(cfg, job_id) / "review.json"
    try:
        rev = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [f.get("label") for f in rev.get("fields", []) if f.get("action") in ("needs_human", "human_at_submit")
            and f.get("label")][:12]


def _drafts_client(cfg):
    """The Gmail drafts client only when the user authorized drafts; otherwise edits stay local."""
    try:
        from job_agent.mail.drafts import DraftClient
        return DraftClient(cfg.path(cfg.mail.secrets_dir))
    except Exception:                                    # noqa: BLE001 - not authorized: local only
        return None


def _launch_review_tabs(cfg, ids: list[str], tabs: int) -> None:
    """Start `review-tabs` in its own console window (the browser it opens is used by the user)."""
    argv = [sys.executable, "-m", "job_agent", "review-tabs", "--tabs", str(tabs)]
    for j in ids:
        argv += ["--job-id", j]
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    subprocess.Popen(argv, cwd=str(cfg.root), shell=False, creationflags=flags)    # noqa: S603


def serve(cfg, repo, port: int = 8765, open_browser: bool = True) -> None:
    import threading
    import webbrowser
    import uvicorn
    token = secrets.token_urlsafe(24)
    app = create_app(cfg, repo, token)
    url = f"http://127.0.0.1:{port}/login?token={token}"
    print(f"Dashboard (local only): {url}\nStop with Ctrl+C.", flush=True)
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    # one process, one worker, no auto-reload, no file watcher (16 GB laptop)
    uvicorn.run(app, host="127.0.0.1", port=port, workers=1, reload=False, log_level="warning", access_log=False)

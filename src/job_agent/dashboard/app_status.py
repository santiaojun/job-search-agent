"""Job Applications dashboard data: daily progress from CONFIRMED submissions only, clear user-facing statuses,
the current review queue, submitted history with evidence, uncertain outcomes, and the "review next" pick.

Counting rules (never inferred from resumes, browser activity, CAPTCHA presence or preparation):
- submitted on day D = status CONFIRMED with its confirmation time (confirmed_at, else submitted_at) on D in the
  search timezone (America/Los_Angeles by default);
- "ready for your review" = prepared packages (RESUME_READY / FORM_READY / APPROVED) not yet submitted;
- "outcome uncertain" = SUBMISSION_UNKNOWN: only you can settle it (confirmed with a reference, or not submitted).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

LABELS = {
    "SELECTED": ("Preparing", "prep"),
    "RESUME_READY": ("Ready for your review", "ready"),
    "FORM_READY": ("Form pre-filled, ready for review", "ready"),
    "APPROVED": ("Approved, waiting for your submit", "ready"),
    "SUBMITTED": ("Submitted, confirmation pending", "sub"),
    "CONFIRMED": ("Submitted (confirmed)", "done"),
    "SUBMISSION_UNKNOWN": ("Outcome uncertain: your answer needed", "unk"),
    "BLOCKED": ("Blocked: needs attention", "blk"),
    "CLOSED": ("Posting closed", "off"),
    "FAILED": ("Not submitted (failed)", "off"),
    "WITHDRAWN": ("Withdrawn (not applying)", "off"),
}
PENDING = ("RESUME_READY", "FORM_READY", "APPROVED")
GROUPS = {"ready": PENDING, "prep": ("SELECTED",), "submitted": ("CONFIRMED", "SUBMITTED"),
          "uncertain": ("SUBMISSION_UNKNOWN",), "inactive": ("BLOCKED", "CLOSED", "FAILED", "WITHDRAWN")}
TIER_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def label(status: str) -> tuple[str, str]:
    return LABELS.get(status, (status.replace("_", " ").title(), "off"))


def local_day(ts: str | None, tz: str) -> str | None:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(ZoneInfo(tz)).date().isoformat()


def local_time(ts: str | None, tz: str) -> str:
    if not ts:
        return ""
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ts
    return t.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M %Z")


def careers_board(url: str | None) -> str | None:
    """The employer's official board on its ATS (e.g. job-boards.greenhouse.io/anthropic), from the apply URL."""
    if not url:
        return None
    u = urlsplit(url)
    seg = [s for s in u.path.split("/") if s]
    if any(h in u.netloc for h in ("greenhouse.io", "lever.co", "ashbyhq.com")) and seg:
        return f"{u.scheme}://{u.netloc}/{seg[0]}"
    return f"{u.scheme}://{u.netloc}/"


def evidence(cfg, job_id: str, ref: str | None) -> dict:
    """What backs a submission: the confirmation page the review window saw (with its screenshot), or your own
    attested reference (an email / confirmation number)."""
    from job_agent.package import package_dir
    shot = package_dir(cfg, job_id) / "screenshots" / "confirmation.png"
    r = ref or ""
    kind = ("Employer confirmation page seen in the review window" if r.startswith("confirmation-page:")
            else "Employer confirmation email (Gmail)" if r.startswith("email:")
            else "Confirmed by you (your statement; no email or employer confirmation recorded)"
            if r.startswith("user-attested:") else "")
    return {"kind": kind, "ref": ref or "", "screenshot": shot.is_file()}


def unresolved(cfg, job_id: str) -> list[str]:
    from job_agent.package import package_dir
    try:
        rev = json.loads((package_dir(cfg, job_id) / "review.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [f.get("label") for f in rev.get("fields", []) if f.get("action") in ("needs_human", "human_at_submit")
            and f.get("label")]


def rows(cfg, repo, now=None) -> list[dict]:
    tz = cfg.search.timezone
    from datetime import datetime as _dt, timezone as _tz
    from job_agent.freshness import verdict_for
    now_utc = now or _dt.now(_tz.utc)
    out = []
    q = ("SELECT a.job_id, a.day, a.pool, a.tier, a.status, a.submitted_at, a.confirmed_at, a.confirmation_ref, "
         "a.error_code, a.updated_at, j.employer, j.title, j.country, j.location, j.canonical_apply_url, "
         "j.source_url, j.posted_at, j.source, j.first_seen_at, j.last_seen_official_at, j.last_verified_at, j.last_seen_at "
         "FROM applications a JOIN jobs j ON j.id=a.job_id")
    for r in repo.conn.execute(q).fetchall():
        d = dict(r)
        d["label"], d["css"] = label(d["status"])
        d["job_url"] = d["canonical_apply_url"] or d["source_url"]
        d["board_url"] = careers_board(d["job_url"])
        from job_agent.attribution import job_sources
        d["src"] = job_sources(d)
        when = d["confirmed_at"] or d["submitted_at"]
        d["submitted_day"] = local_day(when, tz) if d["status"] in ("CONFIRMED", "SUBMITTED") else None
        d["submitted_local"] = local_time(when, tz) if when else ""
        d["region"] = "US" if d["pool"] == "US" else "International"
        art = repo.conn.execute("SELECT pdf_hash, version, validation_status FROM artifacts WHERE job_id=? AND "
                                "validation_status IN ('PDF_VALIDATED','CONTENT_READY') ORDER BY version DESC LIMIT 1",
                                (d["job_id"],)).fetchone()
        d["resume_pending"] = bool(art) and art["validation_status"] == "CONTENT_READY"   # PDF built on Review
        d["resume_sha"], d["resume_version"] = (art["pdf_hash"], art["version"]) if art and not \
            d["resume_pending"] else (None, art["version"] if art else None)
        d["questions"] = unresolved(cfg, d["job_id"]) if d["status"] in PENDING + ("SELECTED",) else []
        fr = repo.conn.execute("SELECT * FROM jobs WHERE id=?", (d["job_id"],)).fetchone()
        d["fresh"] = verdict_for(repo, fr, now_utc).as_dict()
        d["fresh"]["age"] = age_label(d["fresh"]["age_hours"])
        d["fresh"]["posted_local"] = local_time(d["fresh"]["posted_at"], tz) if d["fresh"]["posted_at"] else ""
        if d["status"] in ("CONFIRMED", "SUBMITTED", "SUBMISSION_UNKNOWN"):
            d["evidence"] = evidence(cfg, d["job_id"], d["confirmation_ref"])
        out.append(d)
    return out


def summary(cfg, all_rows: list[dict], day: str) -> dict:
    target = cfg.search.target_daily_applications
    us_t = round(target * cfg.search.us_target_share)
    by = {k: [r for r in all_rows if r["status"] in v] for k, v in GROUPS.items()}
    done = [r for r in by["submitted"] if r["status"] == "CONFIRMED" and r["submitted_day"] == day]
    split = {reg: {"target": t, "confirmed": sum(r["region"] == reg for r in done),
                   "ready": sum(r["region"] == reg for r in by["ready"]),
                   "uncertain": sum(r["region"] == reg for r in by["uncertain"])}
             for reg, t in (("US", us_t), ("International", target - us_t))}
    return {"day": day, "target": target, "confirmed": len(done), "remaining": max(0, target - len(done)),
            "ready": len(by["ready"]), "preparing": len(by["prep"]), "uncertain": len(by["uncertain"]),
            "pct": round(100 * len(done) / target) if target else 0, "split": split,
            "to_prepare": max(0, target - len(done) - len(by["ready"]) - len(by["prep"]) - len(by["uncertain"]))}


def apply_filters(items: list[dict], f: dict) -> list[dict]:
    out = items
    if f.get("status"):
        out = [r for r in out if r["status"] in GROUPS.get(f["status"], (f["status"],))]
    if f.get("country"):
        want = f["country"].upper()
        out = [r for r in out if (r["country"] or "").upper() == want or (want == "INTL" and r["pool"] != "US")]
    if f.get("company"):
        out = [r for r in out if f["company"].lower() in (r["employer"] or "").lower()]
    if f.get("source"):
        out = [r for r in out if f["source"].lower() in r["src"]["platform"].lower()]
    if f.get("priority"):
        out = [r for r in out if (r["tier"] or "") == f["priority"]]
    return out


def order(items: list[dict]) -> list[dict]:
    """Freshest bucket first (<1 h, then 1-6 h, then 6-24 h), then tier, US first, employer."""
    from job_agent.freshness import FRESH_RANK
    return sorted(items, key=lambda r: (FRESH_RANK.get((r.get("fresh") or {}).get("bucket"), 9),
                                        TIER_ORDER.get(r["tier"] or "", 9), r["pool"] != "US", r["employer"] or ""))


def next_batch(items: list[dict], n: int) -> list[str]:
    """The next eligible applications to review: prepared, with a validated resume, by priority."""
    return [r["job_id"] for r in order([r for r in items if r["status"] in PENDING and r["resume_sha"]
                                         and (r.get("fresh") or {}).get("eligible")])][:n]


def age_label(h: float | None) -> str:
    if h is None:
        return "unknown"
    if h < 1:
        return f"{max(1, round(h * 60))} min"
    return f"{h:.1f} h" if h < 48 else f"{h / 24:.0f} d"


def screenshot_path(cfg, job_id: str) -> Path:
    from job_agent.package import package_dir
    return package_dir(cfg, job_id) / "screenshots" / "confirmation.png"

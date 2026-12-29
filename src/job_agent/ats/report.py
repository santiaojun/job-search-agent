"""Field-by-field autofill report (what the tool did vs what the human did).

Categories:
  AUTO_FILLED_VERIFIED  typed/selected by the tool from a CONFIRMED answer and read back from the page
  AI_DRAFT_FILLED       an AI-generated draft (not confirmed) typed into an empty open question for your review
  MANUAL_FILLED         holds a value the tool did not set (typed by the human, or restored by the site)
  MISSING_PROFILE       a recognized question with no confirmed answer in the profile
  MATCH_FAILED          not recognized, or the confirmed answer matches no single option
  UNSUPPORTED_CONTROL   the control could not be set or read back
  POLICY_REVIEW         always the human's: eligibility, sponsorship, legal/consent, EEO, salary, essays to approve
  OPTIONAL_SKIPPED      optional and left empty

Coverage counts only AUTO_FILLED_VERIFIED; values the human entered never count as autofill.
"""
from __future__ import annotations

CATEGORIES = ("AUTO_FILLED_VERIFIED", "AI_DRAFT_FILLED", "MANUAL_FILLED", "MISSING_PROFILE", "MATCH_FAILED", "UNSUPPORTED_CONTROL",
              "POLICY_REVIEW", "OPTIONAL_SKIPPED")
POLICY_KEYS = {"motivation_company"}


def category(row: dict) -> str:
    res, action, kind = row.get("result"), row.get("action"), row.get("kind")
    reason, key, required = row.get("reason") or "", row.get("key"), bool(row.get("required"))
    if res == "ai_draft_filled":
        return "AI_DRAFT_FILLED"
    if res in ("filled", "already_correct_by_tool") and row.get("verified"):
        return "AUTO_FILLED_VERIFIED"
    if res in ("already_correct", "kept_existing_value", "manual"):
        return "MANUAL_FILLED"
    if kind == "sensitive" or key in POLICY_KEYS or "listed in this job's override file" in reason \
            or reason.startswith("START_CONFLICT"):
        return "POLICY_REVIEW"
    if res in ("unsupported", "fill_failed") or "could not be set" in reason:
        return "UNSUPPORTED_CONTROL"
    if not required and action in ("skip", None):
        return "OPTIONAL_SKIPPED"
    if "matches no single option" in reason:
        return "MATCH_FAILED"
    if key and str(key) not in ("None",) and "no confirmed answer" in reason:
        return "MISSING_PROFILE"
    if kind == "free_text":
        return "MISSING_PROFILE"            # recognized as an open question; no reusable answer is confirmed
    return "MATCH_FAILED"                   # the question was not recognized


def summarize(rows: list[dict]) -> dict:
    cats = [r.get("category") or category(r) for r in rows]
    counts = {c: cats.count(c) for c in CATEGORIES}
    total = len(rows)
    eligible = total - counts["POLICY_REVIEW"] - counts["OPTIONAL_SKIPPED"]
    auto = counts["AUTO_FILLED_VERIFIED"]
    return {"total_fields": total, "counts": counts,
            "auto_filled_verified": auto,
            "ai_drafts_filled": counts["AI_DRAFT_FILLED"],   # never counted as confirmed autofill
            "coverage_all_fields": round(auto / total, 3) if total else 0.0,
            # fields the tool may fill at all (policy questions and empty optional ones excluded)
            "coverage_fillable_fields": round(auto / eligible, 3) if eligible > 0 else 0.0,
            "note": "manual values are excluded from coverage"}


def annotate(rows: list[dict]) -> list[dict]:
    for r in rows:
        r["category"] = category(r)
    return rows


def format_table(rows: list[dict]) -> str:
    lines = []
    for r in rows:
        c = r.get("category") or category(r)
        why = "" if c == "AUTO_FILLED_VERIFIED" else f"  ({(r.get('reason') or r.get('result') or '')[:70]})"
        lines.append(f"{c:<21} {'*' if r.get('required') else ' '} {str(r.get('label'))[:70]}{why}")
    s = summarize(rows)
    lines.append(f"coverage: {s['auto_filled_verified']}/{s['total_fields']} fields auto-filled and verified "
                 f"({s['coverage_all_fields']:.0%}); {s['coverage_fillable_fields']:.0%} of fields the tool may fill; "
                 f"{s['ai_drafts_filled']} AI draft(s) typed for your review (not confirmed)")
    return "\n".join(lines)

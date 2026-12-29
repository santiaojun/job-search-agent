"""Browser-free preview of an application form from the employer's official ATS API (read-only GET).

Greenhouse publishes every application question of a posting at
``https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{id}?questions=true``. Reading it lets the tool tell the
user, the day BEFORE the review window opens, which questions will be filled from confirmed answers, which are
sensitive (they answer them themselves in the window), which need a file or answer they have not given yet, and
which company-specific free-text questions can get a reviewed AI draft (`draft-answers`).

Nothing is filled, uploaded or submitted, no browser is started, and no answer VALUE is written: the preview holds
labels, field types, the resolver's action and its reason only. Other ATSs return ``None`` (use the review window).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from job_agent.answers import Answers, FormField, resolve

GH_HOSTS = ("job-boards.greenhouse.io", "boards.greenhouse.io", "job-boards.eu.greenhouse.io")
GH_PATH = re.compile(r"^/([^/]+)/jobs/(\d+)")
# Greenhouse field type -> (tag, type) of the browser detector, so the normal resolver classifies it
GH_TYPES = {"input_text": ("input", "text"), "textarea": ("textarea", "textarea"), "input_file": ("input", "file"),
            "multi_value_single_select": ("select", "select-one"),
            "multi_value_multi_select": ("checkbox_group", "checkbox")}
PREVIEW_FILE = "form_preview.json"


@dataclass
class PreviewRow:
    label: str
    type: str
    required: bool
    kind: str
    key: str | None
    action: str
    reason: str
    group: str            # questions | location | compliance | demographic
    suggestion: bool = False   # a saved answer will be shown beside this field in the window (value not stored)


def greenhouse_api_url(official_url: str) -> str | None:
    p = urlsplit(official_url or "")
    m = GH_PATH.match(p.path)
    if (p.hostname or "").lower() not in GH_HOSTS or not m:
        return None
    return f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}?questions=true"


def _field(i: int, label: str, required: bool, f: dict) -> FormField | None:
    tag_type = GH_TYPES.get(f.get("type") or "")
    if tag_type is None:                                   # input_hidden etc.
        return None
    opts = [{"label": str(v.get("label") or ""), "idx": str(v.get("value") if v.get("value") is not None else j)}
            for j, v in enumerate(f.get("values") or [])]
    return FormField(idx=str(i), tag=tag_type[0], type=tag_type[1], label=label, name=str(f.get("name") or ""),
                     required=bool(required), options=opts)


def greenhouse_fields(d: dict) -> list[tuple[FormField, str]]:
    """One FormField per question (the first usable field: a file upload wins over its paste-text alternative)."""
    out: list[tuple[FormField, str]] = []
    groups = [("questions", d.get("questions") or []), ("location", d.get("location_questions") or [])]
    for c in d.get("compliance") or []:
        groups.append(("compliance", c.get("questions") or []))
    for group, qs in groups:
        for q in qs:
            label = re.sub(r"\s+", " ", str(q.get("label") or "")).strip()
            for f in q.get("fields") or []:
                ff = _field(len(out), label, bool(q.get("required")), f)
                if ff is not None:
                    out.append((ff, group))
                    break
    for q in (d.get("demographic_questions") or {}).get("questions") or []:
        opts = [{"label": str(a.get("label") or ""), "idx": str(a.get("id"))} for a in q.get("answer_options") or []]
        out.append((FormField(idx=str(len(out)), tag="checkbox_group", type="checkbox", label=str(q.get("label") or ""),
                              required=bool(q.get("required")), options=opts), "demographic"))
    return out


def build_preview(d: dict, answers: Answers, country: str, resume_pdf: Path | None, employer: str,
                  discovery_source: str | None = None) -> list[PreviewRow]:
    pairs = greenhouse_fields(d)
    res = resolve([f for f, _ in pairs], answers, country, resume_pdf, discovery_source=discovery_source,
                  employer=employer)
    rows = []
    for (f, group), r in zip(pairs, res):
        rows.append(PreviewRow(label=f.label, type=f.type, required=f.required, kind=r.kind, key=r.key,
                               action=r.action, reason=r.reason, group=group,
                               suggestion=r.suggested not in (None, "", "unknown")))
    return rows


def summarize(rows: list[PreviewRow]) -> dict:
    s = {"fill": 0, "upload": 0, "human_at_submit": 0, "needs_human": 0, "skip": 0}
    for r in rows:
        s[r.action] = s.get(r.action, 0) + 1
    s["required_open"] = [r.label for r in rows if r.required and r.action == "needs_human"]
    s["draftable"] = [r.label for r in rows if draftable(r.__dict__)]
    return s


def draftable(row: dict) -> bool:
    """A free-text question the drafter may answer (same rule as `draft-answers` on a review.json)."""
    return row.get("action") == "needs_human" and \
        (row.get("key") == "motivation_company" or row.get("type") == "textarea")


def save_preview(pkg_dir: Path, url: str, rows: list[PreviewRow], fetched_at: str) -> Path:
    p = pkg_dir / PREVIEW_FILE
    body = {"source": url, "fetched_at": fetched_at, "fields": [r.__dict__ for r in rows], "summary": summarize(rows)}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)
    return p


def open_questions(pkg_dir: Path) -> tuple[list[str], str]:
    """Draftable question labels from the last review window (review.json), else from the form preview."""
    for name in ("review.json", PREVIEW_FILE):
        p = pkg_dir / name
        if p.is_file():
            fields = json.loads(p.read_text(encoding="utf-8")).get("fields") or []
            return [f["label"] for f in fields if draftable(f)], name
    return [], ""

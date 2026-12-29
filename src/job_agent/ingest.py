"""Manual JSON/CSV ingestion. Input files are untrusted data: validated, size-limited, never executed."""
from __future__ import annotations

import csv
import json
from pathlib import Path

from pydantic import ValidationError

from job_agent.models import JobInput

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_JD_CHARS = 60_000
CSV_FIELDS = {"source", "source_id", "employer", "title", "country", "location", "requisition_id", "source_url",
              "jd_text", "apply_url", "posted_at", "remote_type", "listing_status"}


class IngestError(ValueError):
    pass


def _clean(rec: dict) -> dict:
    out = {}
    for k, v in rec.items():
        if k not in CSV_FIELDS:
            continue
        if isinstance(v, str):
            v = v.strip()
            if k != "jd_text" and v[:1] in ("=", "+", "@") and not v.startswith("+1"):
                v = v.lstrip("=+@")                 # spreadsheet formula residue
            if v == "":
                v = None
        out[k] = v
    if out.get("jd_text") and len(out["jd_text"]) > MAX_JD_CHARS:
        out["jd_text"] = out["jd_text"][:MAX_JD_CHARS]
    out.setdefault("source", "manual")
    return out


def load_jobs(path: Path) -> tuple[list[JobInput], list[str]]:
    """Returns (valid jobs, error messages). Invalid records are reported, not silently dropped."""
    if path.stat().st_size > MAX_FILE_BYTES:
        raise IngestError(f"{path} exceeds {MAX_FILE_BYTES} bytes")
    if path.suffix.lower() == ".json":
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise IngestError("JSON input must be a list of job objects")
    elif path.suffix.lower() == ".csv":
        with open(path, newline="", encoding="utf-8-sig") as fh:
            raw = list(csv.DictReader(fh))
    else:
        raise IngestError("supported formats: .json, .csv")
    jobs, errors = [], []
    for i, rec in enumerate(raw):
        if not isinstance(rec, dict):
            errors.append(f"record {i}: not an object")
            continue
        try:
            jobs.append(JobInput.model_validate(_clean(rec)))
        except ValidationError as exc:
            errors.append(f"record {i}: {exc.errors()[0]['loc']} {exc.errors()[0]['msg']}")
    return jobs, errors


def load_history_csv(path: Path) -> list[dict]:
    """Applied-history CSV: employer,title,requisition_id,url,applied_on."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return [{k: (v or "").strip() for k, v in r.items() if k} for r in csv.DictReader(fh)]

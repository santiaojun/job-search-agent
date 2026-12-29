"""Small shared helpers: hashing, safe paths, time."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
JOB_ID_RE = re.compile(r"^[a-f0-9]{16}$")


class PathEscapeError(ValueError):
    """Raised when a computed path would leave its allowed root."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_json(obj: Any) -> str:
    return sha256_text(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_join(root: Path, *parts: str) -> Path:
    """Join parts under root and refuse traversal / absolute components / symlink escape."""
    root_resolved = root.resolve()
    for p in parts:
        if not p or p in {".", ".."} or "/" in p or "\\" in p or ":" in p:
            raise PathEscapeError(f"illegal path component: {p!r}")
    candidate = root_resolved.joinpath(*parts).resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        raise PathEscapeError(f"path escapes {root_resolved}: {candidate}")
    return candidate


def validate_job_id(job_id: str) -> str:
    if not JOB_ID_RE.match(job_id or ""):
        raise PathEscapeError(f"invalid job_id {job_id!r}; expected 16 lowercase hex chars")
    return job_id


def make_job_id(employer: str, requisition_id: str | None, url: str | None, title: str = "") -> str:
    key = "|".join(
        [employer.strip().lower(), (requisition_id or "").strip().lower(), (url or "").strip(), title.strip().lower()]
    )
    return sha256_text(key)[:16]

"""Registered personal documents (currently: university transcripts) in the local, gitignored profile.

A transcript is registered once with `transcript-register`: the file must sit under profile/documents/, be a
readable PDF, and its kind (official / unofficial) must be stated by the user or printed on the document itself.
Only metadata is stored in profile/answers.yaml (path, kind, SHA-256, page count, dates); the document's text is
read in memory to check readability and kind and is never written anywhere or printed.
"""
from __future__ import annotations

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

import yaml

from job_agent.util import sha256_file

KINDS = ("official", "unofficial")


class DocumentError(ValueError):
    pass


def _stated_kind(text: str) -> str | None:
    """What the document says about itself: 'unofficial' wins (an unofficial copy often says it is "not an
    official transcript"); a plain 'official transcript' counts as official."""
    if re.search(r"\bunofficial\b", text, re.I):
        return "unofficial"
    if re.search(r"\bofficial (academic )?transcript\b", text, re.I):
        return "official"
    return None


def inspect_pdf(path: Path) -> tuple[int, str | None]:
    """(pages, stated kind). Raises DocumentError when the file is not a readable PDF."""
    try:
        if path.read_bytes()[:5] != b"%PDF-":
            raise ValueError("no PDF header")
        from pypdf import PdfReader
        r = PdfReader(str(path))
        if r.is_encrypted:
            raise ValueError("encrypted")
        text = " ".join((pg.extract_text() or "") for pg in r.pages)
        pages = len(r.pages)
    except Exception as exc:                       # noqa: BLE001 - any parse failure = not usable
        raise DocumentError(f"not a readable PDF ({type(exc).__name__})") from exc
    if pages < 1:
        raise DocumentError("not a readable PDF (no pages)")
    return pages, _stated_kind(text)


def register_transcript(root: Path, path: Path, kind: str = "auto", today: str | None = None,
                        doc_id: str | None = None, level: str | None = None, level_source: str = "stated by you") -> dict:
    """Register `path` as the user's current transcript in profile/answers.yaml (backup first). Returns the entry
    (metadata only)."""
    today = today or datetime.now(timezone.utc).date().isoformat()
    docs_dir = (root / "profile" / "documents").resolve()
    p = Path(path).resolve()
    if not p.is_relative_to(docs_dir):
        raise DocumentError("the transcript must be saved under profile/documents/ (gitignored)")
    if not p.is_file():
        raise DocumentError("file not found")
    pages, stated = inspect_pdf(p)
    if kind not in ("auto", *KINDS):
        raise DocumentError("kind must be auto, official or unofficial")
    if kind == "auto":
        if stated is None:
            raise DocumentError("the document does not say whether it is official: pass --kind official|unofficial")
        kind = stated
    elif stated and stated != kind:
        raise DocumentError(f"the document says it is {stated}; not registered as {kind}")
    if level not in (None, "graduate", "undergraduate"):
        raise DocumentError("level must be graduate or undergraduate")
    rel = p.relative_to(root.resolve()).as_posix()
    entry = {"id": doc_id or re.sub(r"[^a-z0-9]+", "-", p.stem.lower()).strip("-"), "path": rel, "kind": kind,
             "kind_source": "stated on the document" if stated else "stated by you", "current": True,
             **({"level": level, "level_source": level_source} if level else {}),
             "pages": pages, "bytes": p.stat().st_size, "sha256": sha256_file(p), "status": "user_confirmed",
             "registered": today, "last_verified": today, "provenance": f"transcript-register {today}"}
    ans = root / "profile" / "answers.yaml"
    data = (yaml.safe_load(ans.read_text(encoding="utf-8")) or {}) if ans.is_file() else {}
    if ans.is_file():
        bdir = root / "profile" / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ans, bdir / f"answers.{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}.yaml")
    docs = data.setdefault("documents", {}).setdefault("transcripts", [])
    for d in docs:                                  # one current transcript per kind
        if isinstance(d, dict) and d.get("kind") == kind and d.get("path") != rel:
            d["current"] = False
    docs[:] = [d for d in docs if not (isinstance(d, dict) and d.get("path") == rel)] + [entry]
    tmp = ans.with_suffix(".tmp")
    tmp.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=110), encoding="utf-8")
    tmp.replace(ans)
    return entry

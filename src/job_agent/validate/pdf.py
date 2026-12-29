"""PDF validation against the Overleaf baseline fingerprint (pypdf for structure, PyMuPDF for layout)."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

import pymupdf
from pypdf import PdfReader

from job_agent.models import Issue, ValidationReport

SECTIONS = ["Education", "Technical Skills", "Professional Experience", "Selected Projects"]
LOCKED_UNTIL = "Technical Skills"     # header + education must match the baseline line-for-line
UNDERFILL_PT = 24.0          # warn when the page ends this far above the master's last line
PLACEHOLDERS = re.compile(r"\?\?|TODO|XXX|lorem ipsum|\\[a-zA-Z]+|\*\*", re.I)


def _lines(page) -> list[dict]:
    out = []
    for b in page.get_text("dict")["blocks"]:
        for ln in b.get("lines", []):
            t = "".join(s["text"] for s in ln["spans"]).strip()
            if t:
                out.append({"x": round(ln["bbox"][0], 2), "y": round(ln["bbox"][1], 2), "text": t})
    return out


def _fonts(doc) -> list[str]:
    return sorted({f[3].split("+")[-1] for pg in doc for f in pg.get_fonts()})


def fingerprint(pdf: Path) -> dict:
    doc = pymupdf.open(pdf)
    page = doc[0]
    lines = _lines(page)
    locked = []
    for ln in lines:
        if ln["text"] == LOCKED_UNTIL:
            break
        locked.append(ln)
    return {
        "source": pdf.name,
        "producer": doc.metadata.get("producer", ""),
        "pages": doc.page_count,
        "page_size": [round(page.rect.width, 2), round(page.rect.height, 2)],
        "fonts": _fonts(doc),
        "locked_lines": locked,
        "header_links": [lk.get("uri") for lk in page.get_links() if lk.get("uri")][:3],
        "all_lines": lines,
    }


def save_fingerprint(pdf: Path, out: Path) -> dict:
    fp = fingerprint(pdf)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(fp, indent=1, ensure_ascii=False), encoding="utf-8")
    return fp


def validate_pdf(pdf: Path, base: dict, expected_links: list[str], expected_texts: list[str] = (),
                 overfull_pt: list[float] = (), tol: float = 0.75, compare_all_lines: bool = False,
                 max_glue_shift_pt: float = 6.0) -> ValidationReport:
    issues: list[Issue] = []
    err = lambda c, m: issues.append(Issue(code=c, message=m))  # noqa: E731
    warn = lambda c, m: issues.append(Issue(code=c, message=m, severity="warning"))  # noqa: E731

    reader = PdfReader(str(pdf))
    if len(reader.pages) != 1:
        err("PAGE_COUNT", f"expected 1 page, got {len(reader.pages)}")
    text = "\n".join((p.extract_text() or "") for p in reader.pages)
    if len(text) < 500:
        err("TEXT_EXTRACTION", f"only {len(text)} characters extractable")
    flat = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text))

    doc = pymupdf.open(pdf)
    page = doc[0]
    size = [round(page.rect.width, 2), round(page.rect.height, 2)]
    if size != base["page_size"]:
        err("PAGE_SIZE", f"page size {size} != baseline {base['page_size']}")
    fonts = set(_fonts(doc))
    extra, missing = fonts - set(base["fonts"]), set(base["fonts"]) - fonts
    if extra:
        err("FONT_MISMATCH", f"fonts not in baseline: {sorted(extra)}")
    if missing:
        warn("FONT_UNUSED", f"baseline fonts unused: {sorted(missing)}")

    lines = _lines(page)
    texts = [ln["text"] for ln in lines]
    pos = [texts.index(s) if s in texts else -1 for s in SECTIONS]
    if -1 in pos or pos != sorted(pos):
        err("SECTIONS", f"section headings missing or out of order: {dict(zip(SECTIONS, pos))}")

    ref = base["all_lines"] if compare_all_lines else base["locked_lines"]
    got = lines if compare_all_lines else lines[: len(ref)]
    if len(got) < len(ref):
        err("LOCKED_REGION", f"only {len(got)} lines vs {len(ref)} baseline lines")
    # Header lines (before the first section) must match exactly. From the first section on, TeX's page builder
    # may shrink/stretch the header glue (\topsep etc.) depending on how full the page is, which translates the
    # whole block rigidly. Accept a rigid vertical shift within [-tol, max_glue_shift_pt]; nothing else.
    max_dx, header_dy, block_dy = 0.0, 0.0, []
    in_header = True
    for a, b in zip(ref, got):
        if a["text"] != b["text"]:
            err("LOCKED_TEXT", f"line differs from baseline: {a['text'][:50]!r} vs {b['text'][:50]!r}")
            break
        if a["text"] == SECTIONS[0]:
            in_header = False
        max_dx = max(max_dx, abs(a["x"] - b["x"]))
        dy = b["y"] - a["y"]
        if in_header:
            header_dy = max(header_dy, abs(dy))
        else:
            block_dy.append(dy)
    spread = (max(block_dy) - min(block_dy)) if block_dy else 0.0
    shift = (sum(block_dy) / len(block_dy)) if block_dy else 0.0
    if compare_all_lines:
        spread, shift = max([spread, *map(abs, block_dy)] or [0.0]), 0.0
    if max_dx > tol or header_dy > tol:
        err("LOCKED_POSITION", f"header/x position delta {max(max_dx, header_dy):.2f}pt > {tol}pt")
    if spread > tol:
        err("LOCKED_POSITION", f"locked block is not a rigid translation (spread {spread:.2f}pt > {tol}pt)")
    if not (-tol <= shift <= max_glue_shift_pt):
        err("LOCKED_POSITION", f"locked block shift {shift:.2f}pt outside [-{tol}, {max_glue_shift_pt}]pt")
    max_delta = max(max_dx, header_dy, spread)

    uris = [lk.get("uri") for lk in page.get_links() if lk.get("uri")]
    for u in expected_links:
        if u not in uris:
            err("MISSING_LINK", f"expected link missing: {u}")
    for u in uris:
        if u not in expected_links:
            err("UNEXPECTED_LINK", f"unexpected link: {u}")
    for t in expected_texts:
        if re.sub(r"\s+", " ", unicodedata.normalize("NFKC", t)) not in flat:
            err("MISSING_TEXT", f"expected text missing: {t[:60]!r}")
    m = PLACEHOLDERS.search(flat)
    if m:
        err("PLACEHOLDER", f"placeholder/markup residue in PDF text: {m.group(0)!r}")
    over = [x for x in overfull_pt if x > 0.5]
    if over:
        err("OVERFULL_HBOX", f"{len(over)} overfull boxes (max {max(over):.1f}pt)")
    last_y = max((ln["y"] for ln in lines), default=0.0)
    base_last = max((ln["y"] for ln in base.get("all_lines", [])), default=0.0)
    gap = base_last - last_y
    if lines and base_last and gap > UNDERFILL_PT:
        warn("UNDERFILLED", f"last line ends {gap:.0f}pt ({gap / 72:.2f}in) above the master's: "
                            "relevant evidence may have been dropped")
    return ValidationReport.from_issues(issues, pages=len(reader.pages), max_locked_delta_pt=round(max_delta, 3),
                                        locked_block_shift_pt=round(shift, 3),
                                        last_line_y=last_y, links=len(uris))

"""Pre-commit guard: fail if staged (or given) files contain personal identifiers.

Identifiers are derived at runtime from the gitignored profile/template, so this script itself holds none.
Usage: python scripts/check_no_pii.py            # checks `git diff --cached` file list
       python scripts/check_no_pii.py FILE ...   # checks given files
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERIC = [
    re.compile(r"[\w.+-]+@(?:gmail|outlook|hotmail|yahoo|qq|163)\.com", re.I),
    re.compile(r"[\w.+-]+@[\w-]+\.edu\b", re.I),
]
ALLOWED_FILES = {"scripts/check_no_pii.py"}
# academic records: a transcript file (any format) or a personal-documents folder is never committed, and neither is
# text that reads like a transcript (a transcript heading together with course grades or a term/cumulative GPA)
RECORD_NAME = re.compile(r"(^|/)(documents/|[^/]*transcript[^/]*\.(pdf|txt|json|csv|md|png|jpe?g|docx?|html?)$)", re.I)
RECORD_TEXT = re.compile(r"\b(un)?official\s+(academic\s+)?transcript\b[\s\S]{0,4000}?"
                         r"\b((cumulative|term|semester)\s+gpa|grade\s+points|credits?\s+earned)\b", re.I)


def personal_tokens() -> list[str]:
    tokens: set[str] = set()
    tpl = ROOT / "templates" / "master.tex"
    if tpl.is_file():
        t = tpl.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"\\Huge\\bfseries\s+([^}]+)}", t)
        if m:
            tokens.add(m.group(1).strip())
        tokens.update(re.findall(r"mailto:([^}\s]+)", t))
        tokens.update(re.findall(r"\b\d{3}-\d{3}-\d{4}\b", t))
        tokens.update(re.findall(r"linkedin\.com/in/([\w-]+)", t))
        tokens.update(re.findall(r"github\.com/([\w-]+)\}", t))
        tokens.update(re.findall(r"GPA:\s*[\d.]+/[\d.]+", t))
    return sorted(x for x in tokens if len(x) >= 4)


def staged_files() -> list[str]:
    out = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout
    return [line for line in out.splitlines() if line]


PROTECTED_PREFIXES = ("profile/", "data/", "runs/", "reports/", "baseline/", "browser_profiles/", "evidence_cache/",
                      "jobhunters/", "skills/resume-tailoring/", "templates/master.tex", "PLAN.md",
                      "USER_CONFIRMATION.md", "APPLICATION_PROFILE.md", ".env")


def staged_blob(rel: str) -> str | None:
    """The content that would be committed (the index), not the working-tree copy."""
    cp = subprocess.run(["git", "show", f":{rel}"], cwd=ROOT, capture_output=True, check=False)
    return cp.stdout.decode("utf-8", errors="replace") if cp.returncode == 0 else None


def main(argv: list[str]) -> int:
    staged = not argv
    files = argv or staged_files()
    tokens = personal_tokens()
    bad: list[str] = []
    for rel in files:
        norm = rel.replace("\\", "/")
        if norm in ALLOWED_FILES:
            continue
        if any(norm == p or (p.endswith("/") and norm.startswith(p)) for p in PROTECTED_PREFIXES):
            bad.append(f"{rel}: protected personal-data path must never be committed")
            continue
        if RECORD_NAME.search(norm):
            bad.append(f"{rel}: transcript / personal document file must never be committed")
            continue
        p = ROOT / rel
        if p.suffix.lower() in {".pdf", ".sqlite3"}:
            bad.append(f"{rel}: binary personal-data file type")
            continue
        if staged:
            text = staged_blob(norm)
            if text is None:
                continue
        else:
            if not p.is_file():
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
        for tok in tokens:
            if tok.lower() in text.lower():
                bad.append(f"{rel}: contains a personal identifier from the private template")
                break
        if RECORD_TEXT.search(text):
            bad.append(f"{rel}: looks like academic-record content (transcript with grades/GPA)")
            continue
        for pat in GENERIC:
            if pat.search(text):
                bad.append(f"{rel}: contains a personal-looking email address")
                break
    if not tokens:
        print("warning: templates/master.tex not found; only generic checks ran", file=sys.stderr)
    for b in bad:
        print("PII CHECK FAILED:", b, file=sys.stderr)
    if not bad:
        print(f"PII check passed ({len(files)} files, {len(tokens)} identifiers)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

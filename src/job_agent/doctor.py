"""Capability matrix. Reports availability and versions only, never tokens or account details."""
from __future__ import annotations

import importlib.metadata as md
import os
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from job_agent.config import AppConfig
from job_agent.redact import redact


@dataclass
class Capability:
    name: str
    available: bool
    version: str = ""
    detail: str = ""
    required_for: str = ""


@dataclass
class CapabilityReport:
    items: list[Capability] = field(default_factory=list)

    def get(self, name: str) -> Capability | None:
        return next((c for c in self.items if c.name == name), None)

    def as_dict(self) -> dict:
        return {"capabilities": [asdict(c) for c in self.items]}


def _run(argv: list[str], timeout: int = 30) -> tuple[int, str]:
    try:
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
        return cp.returncode, (cp.stdout or "") + (cp.stderr or "")
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as exc:  # pragma: no cover - platform specific
        return 126, str(exc)


def _first_line(text: str, contains: str = "") -> str:
    for line in text.splitlines():
        line = line.strip()
        if line and (not contains or contains.lower() in line.lower()):
            return redact(line)[:120]
    return ""


def find_executable(name: str, extra_dirs: list[str | None] = ()) -> str | None:
    for d in extra_dirs:
        if d:
            for cand in (Path(d) / f"{name}.exe", Path(d) / name):
                if cand.is_file():
                    return str(cand)
    return shutil.which(name)


def _tool(name: str, argv_tail: list[str], required_for: str, extra_dirs=(), contains: str = "") -> Capability:
    exe = find_executable(name, list(extra_dirs))
    if not exe:
        return Capability(name, False, detail="not found", required_for=required_for)
    code, out = _run([exe, *argv_tail])
    return Capability(name, code == 0, _first_line(out, contains), detail=exe if code == 0 else f"exit {code}",
                      required_for=required_for)


def _pkg(name: str, required_for: str) -> Capability:
    try:
        return Capability(f"py:{name}", True, md.version(name), required_for=required_for)
    except md.PackageNotFoundError:
        return Capability(f"py:{name}", False, detail="not installed", required_for=required_for)


def _gh_auth() -> Capability:
    exe = shutil.which("gh")
    if not exe:
        return Capability("gh-auth", False, detail="gh not found", required_for="GitHub evidence index")
    code, _ = _run([exe, "auth", "status"])
    # Only a boolean is reported; account names and token scopes are deliberately not echoed.
    return Capability("gh-auth", code == 0, detail="authenticated" if code == 0 else "not authenticated",
                      required_for="GitHub evidence index")


def _codex_login() -> Capability:
    exe = shutil.which("codex")
    if not exe:
        return Capability("codex-login", False, detail="codex not found", required_for="runtime AI engine")
    code, out = _run([exe, "login", "status"])
    ok = code == 0 and "logged in" in out.lower()
    return Capability("codex-login", ok, detail="logged in" if ok else "not logged in", required_for="runtime AI engine")


def _playwright_browsers() -> Capability:
    base = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright")
    found = sorted(p.name for p in base.glob("chromium-*")) if base.is_dir() else []
    return Capability("playwright-chromium", bool(found), ",".join(found), detail=str(base),
                      required_for="ATS application engine / Overleaf backend")


def _file(cfg: AppConfig, label: str, rel: str, required_for: str) -> Capability:
    p = cfg.path(rel)
    return Capability(label, p.is_file(), detail=rel if p.is_file() else f"missing: {rel}", required_for=required_for)


def run_doctor(cfg: AppConfig) -> CapabilityReport:
    latex_dirs = [cfg.pdf.latex_bin_dir, os.environ.get("JOB_AGENT_LATEX_BIN_DIR")]
    rep = CapabilityReport()
    rep.items.append(Capability("python", sys.version_info >= (3, 11), sys.version.split()[0], sys.executable,
                                "core"))
    rep.items.append(_tool("git", ["--version"], "versioning"))
    rep.items.append(_tool("codex", ["--version"], "runtime AI engine"))
    rep.items.append(_codex_login())
    rep.items.append(_tool("claude", ["--version"], "optional alternate engine / development"))
    rep.items.append(_tool("gh", ["--version"], "GitHub evidence index", contains="gh version"))
    rep.items.append(_gh_auth())
    rep.items.append(_tool("pdflatex", ["--version"], "local PDF backend", latex_dirs, contains="pdftex"))
    rep.items.append(_tool("node", ["--version"], "optional"))
    for pkg, why in [("pydantic", "core"), ("PyYAML", "core"), ("typer", "CLI"), ("pypdf", "PDF validation"),
                     ("PyMuPDF", "PDF layout comparison"), ("pytest", "tests"), ("playwright", "ATS engine")]:
        rep.items.append(_pkg(pkg, why))
    rep.items.append(_playwright_browsers())
    rep.items.append(_file(cfg, "template", cfg.paths.template, "resume engine"))
    rep.items.append(_file(cfg, "skill", cfg.paths.skill, "resume engine"))
    rep.items.append(_file(cfg, "baseline-pdf", cfg.pdf.baseline_pdf, "PDF validation"))
    rep.items.append(_file(cfg, "facts", cfg.paths.facts, "resume engine"))
    rep.items.append(Capability("manus", False, detail="not used (optional future fallback)", required_for="none"))
    return rep


def format_report(rep: CapabilityReport) -> str:
    rows = [f"{'capability':22} {'ok':3} {'version':42} detail"]
    for c in rep.items:
        rows.append(f"{c.name:22} {'yes' if c.available else 'NO':3} {c.version[:42]:42} {c.detail}")
    return "\n".join(rows)

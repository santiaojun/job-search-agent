"""PDF backends: local MiKTeX pdflatex (primary), manual Overleaf (fallback). Overleaf-Playwright is optional/later."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from job_agent.doctor import find_executable

OVERFULL_RE = re.compile(r"Overfull \\hbox \((\d+(?:\.\d+)?)pt too wide\)")


@dataclass
class CompileResult:
    ok: bool
    backend: str
    pdf_path: Path | None = None
    log_path: Path | None = None
    error_code: str = ""
    message: str = ""
    overfull_pt: list[float] = field(default_factory=list)
    passes: int = 0


class LocalPdflatex:
    name = "local"

    def __init__(self, bin_dir: str | None = None, timeout_s: int = 120):
        self.exe = find_executable("pdflatex", [bin_dir, os.environ.get("JOB_AGENT_LATEX_BIN_DIR")])
        self.timeout_s = timeout_s

    @property
    def available(self) -> bool:
        return bool(self.exe)

    def version(self) -> str:
        if not self.exe:
            return "unavailable"
        cp = subprocess.run([self.exe, "--version"], capture_output=True, text=True, timeout=30, errors="replace")
        return (cp.stdout.splitlines() or ["unknown"])[0].strip()

    def compile(self, tex: str, out_dir: Path) -> CompileResult:
        if not self.exe:
            return CompileResult(False, self.name, error_code="LATEX_UNAVAILABLE", message="pdflatex not found")
        out_dir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, openout_any="p", openin_any="p")
        argv = [self.exe, "--disable-installer", "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error",
                "resume.tex"]
        with tempfile.TemporaryDirectory(prefix="jobagent_tex_") as td:
            work = Path(td)
            (work / "resume.tex").write_text(tex, encoding="utf-8")
            log = ""
            passes = 0
            for _ in range(2):
                passes += 1
                try:
                    cp = subprocess.run(argv, cwd=work, capture_output=True, text=True, errors="replace",
                                        timeout=self.timeout_s, env=env, shell=False)
                except subprocess.TimeoutExpired:
                    return CompileResult(False, self.name, error_code="COMPILE_TIMEOUT",
                                         message=f">{self.timeout_s}s", passes=passes)
                log_file = work / "resume.log"
                log = log_file.read_text(encoding="latin-1") if log_file.is_file() else cp.stdout
                if cp.returncode != 0:
                    (out_dir / "compile.log").write_text(log, encoding="utf-8")
                    err = next((ln for ln in log.splitlines() if ln.startswith("!")), f"exit {cp.returncode}")
                    return CompileResult(False, self.name, log_path=out_dir / "compile.log",
                                         error_code="COMPILE_FAILED", message=err, passes=passes)
                if "Rerun to get" not in log and "has changed" not in log:
                    break
            pdf = out_dir / "resume.pdf"
            shutil.copyfile(work / "resume.pdf", pdf)
            # success: the build folder (aux/log) goes with the temp dir; no compile.log is kept (only failures)
        return CompileResult(True, self.name, pdf_path=pdf, log_path=None,
                             overfull_pt=[float(x) for x in OVERFULL_RE.findall(log)], passes=passes)


class ManualOverleaf:
    """Writes the .tex only; the user compiles on Overleaf. Never reports PDF_READY."""
    name = "manual"
    available = True

    def version(self) -> str:
        return "manual"

    def compile(self, tex: str, out_dir: Path) -> CompileResult:
        return CompileResult(False, self.name, error_code="MANUAL_COMPILE_REQUIRED",
                             message="compile resume.tex on Overleaf and import the PDF")


def select_backend(kind: str, bin_dir: str | None, timeout_s: int):
    if kind in ("auto", "local"):
        local = LocalPdflatex(bin_dir, timeout_s)
        if local.available or kind == "local":
            return local
    return ManualOverleaf()

"""Phase 2 task 1: replace the resume inside an already-open review window, without closing the browser and without
losing what the human already entered. Synthetic pages on 127.0.0.1 only; nothing is ever submitted."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from job_agent.answers import Answers
from job_agent.ats.engine import (AUDIT_FILE, AUDIT_RESULT, CANCEL_FILE, RESUME_FILE, RESUME_RESULT,
                                  ApplicationEngine)
from job_agent.util import sha256_file
from test_phase3_ats import ANS, _job, pdf, server, session  # noqa: F401  (fixtures)

pytestmark = pytest.mark.browser


def _new_pdf(tmp_path: Path) -> Path:
    p = tmp_path / "v2" / "resume.pdf"                  # same file name as the old one, different bytes
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"%PDF-1.4\n% synthetic corrected resume v2\n%%EOF\n")
    return p


def _drive(eng: ApplicationEngine, steps: list[tuple[str, str]], pin: str | None = None) -> threading.Thread:
    """Play the CLI side: write each request file, wait for its result, then cancel the window. A resume request
    names the prepared PDF (`pin`), as `replace-resume` does."""
    def run():
        time.sleep(1.0)
        for req, result in steps:
            (eng.out_dir / result).unlink(missing_ok=True)
            body = json.dumps({"pdf_sha256": pin}) if req == RESUME_FILE and pin else "x"
            (eng.out_dir / req).write_text(body, encoding="utf-8")
            for _ in range(200):
                if (eng.out_dir / result).is_file():
                    break
                time.sleep(0.1)
        (eng.out_dir / CANCEL_FILE).write_text("x", encoding="utf-8")
    t = threading.Thread(target=run)
    t.start()
    return t


def _human(page):
    page.locator("#q1").fill("typed by the human")    # the user's own answer
    page.locator("input[name=q2][value=yes]").check()  # a legal-style answer the user gave by hand


def _window(server, session, pdf, tmp_path, loader, steps, pin=None):  # noqa: F811
    eng = ApplicationEngine(session, Answers(ANS), tmp_path / "pkg", answers_loader=lambda: Answers(ANS),
                            resume_loader=loader)
    job = _job(server, "ashby/example/uuid", pdf, "AI Application Engineer (New Grad)", "JP", adapter="ashby")
    job.resume_sha256 = sha256_file(pdf)
    before = len(server.posts)
    t = _drive(eng, steps, pin)
    res = eng.prefill(job, hold=True, hold_timeout_s=40, poll_s=0.2, human=_human)
    t.join()
    assert res.hold.outcome == "NOT_SUBMITTED"                         # the window was never submitted
    assert not any("submit" in p for p in server.posts[before:])
    return eng, job


def test_open_window_swaps_in_the_new_pdf_and_keeps_every_answer(server, session, pdf, tmp_path):  # noqa: F811
    new = _new_pdf(tmp_path)
    sha = sha256_file(new)
    eng, job = _window(server, session, pdf, tmp_path, lambda: (new, sha, "rev2"),
                       [(RESUME_FILE, RESUME_RESULT), (AUDIT_FILE, AUDIT_RESULT)], pin=sha)
    out = json.loads((eng.out_dir / RESUME_RESULT).read_text(encoding="utf-8"))
    assert out["replaced"] and out["verified"] and out["method"] == "page file hash", out
    assert out["new_sha256"] == sha[:16] and out["previous_sha256"] == sha256_file(pdf)[:16]
    assert out["changed_fields"] == [] and out["missing_fields"] == []
    assert job.resume_sha256 == sha and job.package_rev == "rev2"      # the window now tracks the new PDF
    audit = {r["label"]: r for r in json.loads((eng.out_dir / AUDIT_RESULT).read_text(encoding="utf-8"))["fields"]}
    assert audit["What is your earliest start date?"]["has_value"]     # the human's text survived
    review = json.loads((eng.out_dir / "review.json").read_text(encoding="utf-8"))
    assert review["resume_replacements"][0]["to"] == sha[:16] and review["package_rev"] == "rev2"
    assert "typed by the human" not in (eng.out_dir / RESUME_RESULT).read_text(encoding="utf-8")  # values not stored


def test_stale_package_blocks_the_replacement_and_changes_nothing(server, session, pdf, tmp_path):  # noqa: F811
    def stale():
        raise ValueError("PDF on disk is missing or differs from the validated artifact")
    eng, job = _window(server, session, pdf, tmp_path, stale, [(RESUME_FILE, RESUME_RESULT)], pin="a" * 64)
    out = json.loads((eng.out_dir / RESUME_RESULT).read_text(encoding="utf-8"))
    assert not out["replaced"] and out["reason"].startswith("BLOCKED")
    assert job.resume_sha256 == sha256_file(pdf)


def test_bytes_that_differ_from_the_artifact_are_never_uploaded(server, session, pdf, tmp_path):  # noqa: F811
    new = _new_pdf(tmp_path)
    eng, job = _window(server, session, pdf, tmp_path, lambda: (new, "0" * 64, "rev2"),
                       [(RESUME_FILE, RESUME_RESULT)], pin="0" * 64)
    out = json.loads((eng.out_dir / RESUME_RESULT).read_text(encoding="utf-8"))
    assert not out["replaced"] and "differs from the validated artifact" in out["reason"]


def test_same_pdf_is_not_uploaded_again(server, session, pdf, tmp_path):  # noqa: F811
    eng, _ = _window(server, session, pdf, tmp_path, lambda: (pdf, sha256_file(pdf), "rev1"),
                     [(RESUME_FILE, RESUME_RESULT)], pin=sha256_file(pdf))
    out = json.loads((eng.out_dir / RESUME_RESULT).read_text(encoding="utf-8"))
    assert not out["replaced"] and "already the one attached" in out["reason"]


def test_replace_resume_cli_needs_an_open_window_and_a_current_package(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from job_agent.cli import app
    import job_agent.cli_apply as ca

    class Cfg:
        paths = type("P", (), {"db": "db.sqlite3"})()

        def path(self, rel):
            return tmp_path / rel
    monkeypatch.setattr(ca, "_cfg", lambda c: Cfg())
    monkeypatch.setattr(ca, "package_dir", lambda cfg, j: tmp_path / "pkg")
    r = CliRunner().invoke(app, ["replace-resume", "--job-id", "j1"])
    assert r.exit_code == 1 and "no open review window" in r.output
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "assist_attempt.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(ca, "load_manifest", lambda cfg, j: {"job_id": j})

    def stale(repo, man):
        raise ca.PackageError("j1: a newer validated artifact exists; run `run-day` or `prepare` again")
    monkeypatch.setattr(ca, "resolved_pdf", stale)
    r = CliRunner().invoke(app, ["replace-resume", "--job-id", "j1"])
    assert r.exit_code == 1 and "BLOCKED" in r.output
    assert not (tmp_path / "pkg" / RESUME_FILE).exists()             # no request reaches the window


def test_request_without_the_pdf_pin_is_refused(server, session, pdf, tmp_path):  # noqa: F811
    new = _new_pdf(tmp_path)
    eng, job = _window(server, session, pdf, tmp_path, lambda: (new, sha256_file(new), "rev2"),
                       [(RESUME_FILE, RESUME_RESULT)])                  # body "x": unreadable, no pin
    out = json.loads((eng.out_dir / RESUME_RESULT).read_text(encoding="utf-8"))
    assert not out["replaced"] and "did not name the prepared PDF" in out["reason"]

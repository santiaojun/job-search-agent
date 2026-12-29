"""Phase 2: the user's registered transcript, attached only when a form explicitly requires one.

Official and unofficial requirements are told apart from the question wording; one is never substituted for the
other without the user's confirmation. The file must exist, be readable and match the SHA-256 recorded when it
was registered. Transcripts and their contents are never committed. Synthetic data only.
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

import job_agent.cli  # noqa: F401  (import order: cli before cli_apply)
from job_agent.answers import Answers, FormField, classify_field, resolve, transcript_requirement

ROOT = Path(__file__).resolve().parents[1]


def _pdf(path: Path, text: str = "Unofficial Transcript") -> Path:
    """A tiny valid one-page PDF holding `text` (synthetic)."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    w = PdfWriter()
    page = w.add_blank_page(200, 200)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject(
        {NameObject("/F1"): w._add_object(font)})})
    s = DecodedStreamObject()
    s.set_data(f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = w._add_object(s)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        w.write(fh)
    return path


def _answers(root: Path, docs: list[dict]) -> Answers:
    a = Answers({"documents": {"transcripts": docs}})
    a.root = root
    return a


def _doc(root: Path, kind: str, name: str = "T.pdf", text: str | None = None) -> dict:
    p = _pdf(root / "profile" / "documents" / name, text or ("Unofficial Transcript" if kind == "unofficial"
                                                                  else "Official Transcript"))
    return {"id": f"t-{kind}", "path": f"profile/documents/{name}", "kind": kind, "status": "user_confirmed",
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest(), "current": True}


def _file(label, required=True):
    return FormField("f", "input", "file", label, required=required)


@pytest.mark.parametrize("label,need", [
    ("Please provide a recent transcript", "any"),
    ("Upload your unofficial transcript", "unofficial"),
    ("Official transcript (sealed PDF from the registrar)", "official"),
    ("Transcript (official or unofficial accepted)", "any"),
    ("Official transcript required; unofficial transcripts will not be accepted", "official"),
])
def test_requirement_from_wording(label, need):
    assert transcript_requirement(label) == need


def test_transcript_upload_is_classified_apart_from_resume_and_cover():
    assert classify_field(_file("Please provide a recent transcript")) == ("file", "transcript")
    assert classify_field(_file("Resume/CV")) == ("file", "resume")


def test_required_generic_transcript_attaches_the_registered_one(tmp_path):
    a = _answers(tmp_path, [_doc(tmp_path, "unofficial")])
    (r,) = resolve([_file("Please provide a recent transcript")], a, "UK", None)
    assert r.action == "upload" and Path(r.value) == tmp_path / "profile" / "documents" / "T.pdf"
    assert "unofficial" in r.source


def test_official_requirement_never_takes_the_unofficial_one(tmp_path):
    a = _answers(tmp_path, [_doc(tmp_path, "unofficial")])
    (r,) = resolve([_file("Official transcript")], a, "US", None)
    assert r.action == "needs_human" and "not substituted" in r.reason


def test_unofficial_requirement_never_takes_the_official_one(tmp_path):
    a = _answers(tmp_path, [_doc(tmp_path, "official")])
    (r,) = resolve([_file("Unofficial transcript")], a, "US", None)
    assert r.action == "needs_human" and "not substituted" in r.reason


def test_matching_kind_is_chosen_when_both_exist(tmp_path):
    a = _answers(tmp_path, [_doc(tmp_path, "unofficial", "U.pdf"), _doc(tmp_path, "official", "O.pdf")])
    (r,) = resolve([_file("Official transcript")], a, "US", None)
    assert r.action == "upload" and r.value.endswith("O.pdf")
    (r,) = resolve([_file("Transcript")], a, "US", None)                 # generic + two current ones: you choose
    assert r.action == "needs_human"


def test_optional_transcript_is_not_attached(tmp_path):
    a = _answers(tmp_path, [_doc(tmp_path, "unofficial")])
    (r,) = resolve([_file("Transcript (optional)", required=False)], a, "US", None)
    assert r.action == "skip"


def test_changed_or_missing_file_is_never_uploaded(tmp_path):
    d = _doc(tmp_path, "unofficial")
    a = _answers(tmp_path, [d])
    (tmp_path / d["path"]).write_bytes(b"%PDF-1.4 changed")
    (r,) = resolve([_file("Transcript")], a, "US", None)
    assert r.action == "needs_human" and "changed" in r.reason
    (tmp_path / d["path"]).unlink()
    (r,) = resolve([_file("Transcript")], a, "US", None)
    assert r.action == "needs_human" and "missing" in r.reason


def test_file_outside_profile_documents_is_refused(tmp_path):
    d = _doc(tmp_path, "unofficial")
    outside = _pdf(tmp_path / "elsewhere" / "T.pdf")
    d.update(path=str(outside), sha256=hashlib.sha256(outside.read_bytes()).hexdigest())
    (r,) = resolve([_file("Transcript")], _answers(tmp_path, [d]), "US", None)
    assert r.action == "needs_human" and "profile/documents" in r.reason


def test_unconfirmed_transcript_is_never_used(tmp_path):
    d = _doc(tmp_path, "unofficial")
    d["status"] = "unconfirmed"
    (r,) = resolve([_file("Transcript")], _answers(tmp_path, [d]), "US", None)
    assert r.action == "needs_human"


def test_register_detects_kind_and_stores_no_content(tmp_path):
    import yaml

    from job_agent.documents import register_transcript
    root = tmp_path
    (root / "profile").mkdir()
    (root / "profile" / "answers.yaml").write_text("identity: {}\n", encoding="utf-8")
    p = _pdf(root / "profile" / "documents" / "T.pdf", "Unofficial Transcript Synthetic University")
    entry = register_transcript(root, p, kind="auto", today="2026-12-14")
    assert entry["kind"] == "unofficial" and entry["pages"] == 1 and entry["status"] == "user_confirmed"
    saved = yaml.safe_load((root / "profile" / "answers.yaml").read_text(encoding="utf-8"))
    assert saved["documents"]["transcripts"][0]["sha256"] == hashlib.sha256(p.read_bytes()).hexdigest()
    assert "Synthetic University" not in (root / "profile" / "answers.yaml").read_text(encoding="utf-8")
    assert list((root / "profile" / "backups").glob("answers.*.yaml"))       # backup before the change


def test_register_refuses_a_declared_kind_that_contradicts_the_document(tmp_path):
    from job_agent.documents import DocumentError, register_transcript
    (tmp_path / "profile").mkdir()
    p = _pdf(tmp_path / "profile" / "documents" / "T.pdf", "Unofficial Transcript")
    with pytest.raises(DocumentError, match="unofficial"):
        register_transcript(tmp_path, p, kind="official", today="2026-12-14")


def test_register_refuses_unreadable_or_outside_files(tmp_path):
    from job_agent.documents import DocumentError, register_transcript
    (tmp_path / "profile" / "documents").mkdir(parents=True)
    bad = tmp_path / "profile" / "documents" / "x.pdf"
    bad.write_bytes(b"not a pdf")
    with pytest.raises(DocumentError, match="readable PDF"):
        register_transcript(tmp_path, bad, kind="unofficial", today="2026-12-14")
    out = _pdf(tmp_path / "other" / "T.pdf")
    with pytest.raises(DocumentError, match="profile/documents"):
        register_transcript(tmp_path, out, kind="unofficial", today="2026-12-14")


def test_unknown_kind_needs_an_explicit_choice(tmp_path):
    from job_agent.documents import DocumentError, register_transcript
    (tmp_path / "profile").mkdir()
    p = _pdf(tmp_path / "profile" / "documents" / "T.pdf", "Academic Record")
    with pytest.raises(DocumentError, match="--kind"):
        register_transcript(tmp_path, p, kind="auto", today="2026-12-14")


# ------------------------------------------------------------------ never committed
@pytest.mark.parametrize("rel", ["profile/documents/NEU_Transcript.pdf", "profile/documents/notes.txt",
                                 "runs/x/transcript_text.txt", "exports/My_Transcript.txt"])
def test_transcripts_and_documents_are_gitignored(rel):
    cp = subprocess.run(["git", "check-ignore", "-q", "--no-index", rel], cwd=ROOT)
    assert cp.returncode == 0, f"{rel} is not ignored"


def test_pii_check_blocks_transcript_files_and_academic_record_text(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    import check_no_pii
    assert check_no_pii.main(["docs/My_Transcript.txt"]) == 1                 # by name, even if not on disk
    assert check_no_pii.main(["profile/documents/a.md"]) == 1
    f = tmp_path / "notes.md"
    heading = "UNOFFICIAL " + "TRANS" + "CRIPT"          # split so this test file itself never matches
    f.write_text(heading + "\nFall 2025\nCS 5800 Algorithms A\nCumulative " + "GPA 3.9", encoding="utf-8")
    assert check_no_pii.main([str(f)]) == 1
    ok = tmp_path / "ok.md"
    ok.write_text("Forms may ask for an official or unofficial transcript.", encoding="utf-8")
    assert check_no_pii.main([str(ok)]) == 0


# ------------------------------------------------------------------ degree level (live finding: ExampleCo, 2026-12-14)
@pytest.mark.parametrize("label,level", [("Undergraduate Transcript", "undergraduate"),
                                         ("Graduate Transcript", "graduate"),
                                         ("Bachelor's degree transcript", "undergraduate"),
                                         ("Please upload your current academic transcript", "current"),
                                         ("Please provide a recent transcript", None)])
def test_level_from_wording(label, level):
    from job_agent.answers import transcript_level
    assert transcript_level(label) == level


def test_graduate_transcript_never_answers_an_undergraduate_request(tmp_path):
    d = _doc(tmp_path, "unofficial")
    d["level"] = "graduate"
    a = _answers(tmp_path, [d])
    (r,) = resolve([_file("Undergraduate Transcript")], a, "US", None)
    assert r.action == "needs_human" and "undergraduate" in r.reason
    (r,) = resolve([_file("Graduate Transcript")], a, "US", None)
    assert r.action == "upload"
    (r,) = resolve([_file("Please upload your current academic transcript")], a, "US", None)
    assert r.action == "upload"


def test_transcript_without_a_level_never_answers_a_level_request(tmp_path):
    a = _answers(tmp_path, [_doc(tmp_path, "unofficial")])               # level not recorded
    (r,) = resolve([_file("Undergraduate Transcript")], a, "US", None)
    assert r.action == "needs_human"


def test_register_records_level(tmp_path):
    from job_agent.documents import DocumentError, register_transcript
    (tmp_path / "profile").mkdir()
    p = _pdf(tmp_path / "profile" / "documents" / "T.pdf", "Unofficial Transcript")
    assert register_transcript(tmp_path, p, level="graduate", today="2026-12-14")["level"] == "graduate"
    with pytest.raises(DocumentError, match="level"):
        register_transcript(tmp_path, p, level="phd-ish", today="2026-12-14")

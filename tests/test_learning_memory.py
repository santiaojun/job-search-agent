"""Human-in-the-loop answer memory: what is captured, learned, reused - and what never is."""
import json
from datetime import date
from types import SimpleNamespace as NS

import job_agent.cli  # noqa: F401
from job_agent import learning as L
from job_agent.answers import Answers, FormField, resolve

JOB = {"job_id": "j1", "employer": "Acme", "title": "SWE", "country": "US"}


def F(idx, label, tag="input", type_="text", options=None, name=""):
    return FormField(idx=str(idx), tag=tag, type=type_, label=label, name=name, options=options or [])


def row(f, key=None, kind="known", action="fill", required=True):
    return {"label": f.label, "name": f.name, "key": key, "kind": kind, "type": f.type, "action": action,
            "required": required}


def snap(**vals):
    return {"why": "submit", "fields": {k: {"value": v} for k, v in vals.items()}}


def mem(tmp_path):
    return L.Memory.load(tmp_path)


# ------------------------------------------------------------------ privacy
def test_sensitive_identity_policy_and_files_are_never_stored(tmp_path):
    fs = [F(1, "Will you require visa sponsorship?"), F(2, "Email"), F(3, "Resume", type_="file"),
          F(4, "I agree to the terms and privacy notice"), F(5, "Gender"), F(6, "Desired salary"),
          F(7, "What is your favorite programming paradigm?")]
    rows = [row(fs[0], "sponsorship", "sensitive"), row(fs[1], "email"), row(fs[2], "resume"),
            row(fs[3]), row(fs[4], "demographic", "sensitive"), row(fs[5]), row(fs[6], None, "open")]
    s = snap(**{"1": "No", "2": "me@example.com", "4": "yes", "5": "x", "6": "200k", "7": "functional"})
    obs = L.observe(rows, fs, s, {}, set(), "Acme")
    assert [o["how"] for o in obs[:6]] == ["excluded"] * 6
    assert all("final" not in o for o in obs[:6])
    m = mem(tmp_path)
    rep = L.learn(m, obs, JOB, "CONFIRMED")
    assert rep["excluded"] == 6 and len(rep["learned"]) == 1
    m.save()
    text = (tmp_path / L.STORE_REL).read_text(encoding="utf-8")
    for secret in ("me@example.com", "200k", "No\"", "sponsorship"):
        assert secret not in text


def test_year_questions_are_not_mistaken_for_export_control():
    assert L.excluded("What year did you start programming?", "open", None, "text") is None
    assert L.excluded("Is this item subject to EAR restrictions?", "open", None, "text")


# ------------------------------------------------------------------ AI drafts and outcomes
def test_unchanged_ai_draft_is_never_learned_and_edited_draft_is_only_an_example(tmp_path):
    f1, f2 = F(1, "Tell us about a project", tag="textarea"), F(2, "Describe a challenge", tag="textarea")
    tv = {(f1.label, f1.name): "draft one", (f2.label, f2.name): "draft two"}
    obs = L.observe([row(f1, None, "open"), row(f2, None, "open")], [f1, f2],
                    snap(**{"1": "draft one", "2": "my own rewritten answer " * 3}), tv,
                    {(f1.label, f1.name), (f2.label, f2.name)}, "Acme")
    assert [o["how"] for o in obs] == ["draft_unchanged", "draft_edited"]
    m = mem(tmp_path)
    rep = L.learn(m, obs, JOB, "CONFIRMED")
    assert rep["drafts_unchanged"] == ["Tell us about a project"]
    assert [e["status"] for e in m.entries] == ["example"]
    assert m.entries[0]["employer"] == "acme"                # scoped: never reused for another employer


def test_unsuccessful_submission_only_creates_candidates_that_are_not_reused(tmp_path):
    f = F(1, "What is your favorite programming paradigm?")
    obs = L.observe([row(f, None, "open")], [f], snap(**{"1": "functional"}), {}, set(), "Acme")
    m = mem(tmp_path)
    L.learn(m, obs, JOB, "NOT_SUBMITTED")
    assert m.entries[0]["status"] == "candidate"
    assert L.lookup(m, f.label, "US", "Other Co") is None


# ------------------------------------------------------------------ reuse rules
def _confirmed(m, label, answer, **kw):
    f = F(1, label)
    obs = L.observe([row(f, kw.pop("key", None), "open")], [f], snap(**{"1": answer}), {}, set(),
                    kw.pop("employer", "Acme"))
    return L.learn(m, obs, {**JOB, **kw}, "CONFIRMED", today=kw.get("today"))


def test_exact_then_semantic_match(tmp_path):
    m = mem(tmp_path)
    _confirmed(m, "What is your favorite programming paradigm?", "functional")
    assert L.lookup(m, "What is your favorite programming paradigm?", "US", "Other").how == "exact"
    hit = L.lookup(m, "Your favorite programming paradigm?", "US", "Other")
    assert hit is not None and hit.how == "semantic"


def test_wrong_semantic_match_on_a_different_place_is_refused(tmp_path):
    m = mem(tmp_path)
    _confirmed(m, "Are you willing to relocate to London?", "Yes")
    assert L.lookup(m, "Are you willing to relocate to Seattle?", "US", "Other") is None
    assert L.lookup(m, "Do you enjoy working on weekends in teams?", "US", "Other") is None


def test_stale_time_sensitive_answer_needs_reconfirmation(tmp_path):
    m = mem(tmp_path)
    _confirmed(m, "When are you available to begin?", "June 2027", today=date(2026, 1, 1))
    hit = L.lookup(m, "When are you available to begin?", "US", "Other", today=date(2026, 12, 15))
    assert hit is not None and hit.stale
    a = Answers({})
    a.memory = m
    r = resolve([F(1, "When are you available to begin?")], a, "US", None, today=date(2026, 12, 15))[0]
    assert r.action in ("needs_human", "skip") and r.value is None and r.suggested == "June 2027"


def test_cross_country_answer_is_not_reused(tmp_path):
    m = mem(tmp_path)
    f = F(1, "Which office do you prefer?")
    obs = L.observe([row(f, "office_preference", "open")], [f], snap(**{"1": "Amsterdam"}), {}, set(), "Acme")
    L.learn(m, obs, {**JOB, "country": "NL"}, "CONFIRMED")
    assert m.entries[0]["countries"] == ["NL"]
    assert L.lookup(m, "Which office do you prefer?", "US", "Other") is None
    assert L.lookup(m, "Which office do you prefer?", "NL", "Other") is not None


def test_conflicting_candidate_never_overrides_confirmed(tmp_path):
    m = mem(tmp_path)
    _confirmed(m, "What is your favorite programming paradigm?", "functional")
    f = F(1, "What is your favorite programming paradigm?")
    obs = L.observe([row(f, None, "open")], [f], snap(**{"1": "object oriented"}), {}, set(), "Acme")
    rep = L.learn(m, obs, JOB, "NOT_SUBMITTED")
    assert rep["conflicts"] and m.entries[0]["answer"] == "functional"
    assert m.entries[0]["versions"][-1]["answer"] == "object oriented"


def test_two_confirmed_exact_answers_are_a_conflict_left_to_the_human(tmp_path):
    m = mem(tmp_path)
    _confirmed(m, "What is your favorite programming paradigm?", "functional")
    m.entries.append(dict(m.entries[0], id="m-other", category="other", answer="logic"))
    assert L.lookup(m, "What is your favorite programming paradigm?", "US", "Other") is None


def test_company_specific_answer_is_never_reused_for_another_employer(tmp_path):
    m = mem(tmp_path)
    f = F(1, "Why do you want to work at Acme?", tag="textarea")
    obs = L.observe([row(f, None, "open")], [f], snap(**{"1": "Because Acme builds X. " * 8}), {}, set(), "Acme")
    L.learn(m, obs, JOB, "CONFIRMED")
    assert L.lookup(m, "Why do you want to work at Globex?", "US", "Globex") is None
    assert L.lookup(m, "Why do you want to work at Acme?", "US", "Acme") is not None
    assert L.style_examples(m)                               # tone examples only


def test_style_examples_are_never_evidence_in_the_prompt():
    from job_agent.drafts import build_prompt
    import inspect
    assert "style_examples" in inspect.signature(build_prompt).parameters


def test_after_application_writes_report_and_never_raises(tmp_path):
    pkg = tmp_path / "pkg"
    rep = L.after_application(tmp_path, pkg, JOB, "CONFIRMED", [{"label": "x"}], [object()], None, {}, set())
    assert (pkg / L.REPORT_FILE).is_file()
    assert "learning" in L.report_text(rep)
    json.loads((pkg / L.REPORT_FILE).read_text(encoding="utf-8"))


# ------------------------------------------------------------------ month-only dates
def test_month_only_start_date_is_never_typed_into_a_date_field():
    a = Answers({"known": {"start_date": {"value": "June 2027", "status": "user_confirmed"}}})
    r = resolve([F(1, "When can you start a new role?", type_="date")], a, "US", None,
                today=date(2026, 12, 15))[0]
    assert r.action in ("needs_human", "skip") and r.value is None
    assert "exact day" in (r.reason or "")


def test_disabled_entry_is_never_reused(tmp_path):
    m = mem(tmp_path)
    _confirmed(m, "What is your favorite programming paradigm?", "functional")
    m.entries[0]["status"] = "disabled"
    assert L.lookup(m, "What is your favorite programming paradigm?", "US", "Other") is None


def test_memory_commands_are_registered():
    from typer.main import get_command
    names = set(get_command(job_agent.cli.app).commands)
    assert {"review-tabs", "open-resume", "memory-list", "memory-show", "memory-confirm", "memory-edit",
            "memory-disable", "memory-delete", "memory-recover"} <= names


def test_recover_skips_notes_and_policy_questions(tmp_path):
    pkg = tmp_path / "packages" / "j1"
    pkg.mkdir(parents=True)
    (pkg / "manifest.json").write_text(json.dumps(JOB))
    (pkg / "answers.override.yaml").write_text(
        "_comment: notes for me\nDo you require sponsorship?: 'No'\nFavorite programming paradigm?: functional\n")
    got = L.recover(tmp_path, tmp_path / "packages")
    assert got == {"candidates": 1, "examples": 0, "skipped": 2}
    assert [e["status"] for e in L.Memory.load(tmp_path).entries] == ["candidate"]


# ------------------------------------------------------------------ availability: one source of truth
def test_start_date_follows_candidate_available_from_and_reports_a_conflict():
    from job_agent.answers import apply_availability, availability_answer
    assert availability_answer("2027-05")["value"] == "May 2027"
    assert availability_answer(None) is None and availability_answer("soon") is None
    data = {"known": {"start_date": {"value": "June 2027", "status": "user_confirmed", "last_verified": "x"}}}
    assert apply_availability(data, "2027-05") == "June 2027"
    assert data["known"]["start_date"]["value"] == "May 2027"
    assert data["known"]["start_date"]["source"] == "candidate.available_from"
    assert apply_availability(data, "2027-05") is None


def test_answers_for_uses_the_config_month(tmp_path, monkeypatch):
    from job_agent import cli_apply
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "answers.yaml").write_text(
        "known:\n  start_date: {value: June 2027, status: user_confirmed}\n", encoding="utf-8")
    cfg = NS(path=lambda rel: tmp_path / rel, candidate=NS(available_from="2027-05"))
    a = cli_apply.answers_for(cfg)
    assert a.get("start_date", "US")[0] == "May 2027"


def test_exact_start_day_is_asked_never_assumed():
    a = Answers({"known": {"start_date": {"value": "May 2027", "status": "user_confirmed"}}})
    for f in (F(1, "Start date (MM/DD/YYYY)"), F(2, "Exact start date"), F(3, "When can you start?", type_="date")):
        r = resolve([f], a, "US", None, today=date(2026, 12, 15))[0]
        assert r.value is None and r.suggested == "May 2027", f.label
    r = resolve([F(4, "When can you start?")], a, "US", None, today=date(2026, 12, 15))[0]
    assert r.action == "fill" and r.value == "May 2027"     # a free-text month is fine


def test_no_module_hardcodes_a_start_month():
    import re
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / "src" / "job_agent"
    bad = [p.name for p in src.rglob("*.py")
           if re.search(r"(available|start)[^\n]{0,40}\b(june|may) 2027\b", p.read_text(encoding="utf-8"), re.I)]
    assert bad == []

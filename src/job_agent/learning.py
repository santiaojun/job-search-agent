"""Human-in-the-loop answer memory: every reviewed application teaches the next one.

What is captured
    Right before the human's own Submit click, the review tab reports the values of the fields the detector
    found (``TabWatch`` snapshot, kept in memory only). Passwords, hidden inputs, files and CAPTCHA/token/session
    fields are never read in the page. Here, on top of that, every sensitive question (work authorization,
    sponsorship, citizenship/residency, export control, legal attestations, consent, EEO/demographics, salary)
    and every identity/contact field is dropped before anything is stored: those stay under the existing human
    confirmation rules and the confirmed profile (``profile/answers.yaml``).

How a field is judged (``observe``)
    added            the tool left it empty and the human filled it
    corrected        the tool filled it and the human changed it
    approved         the tool's value was submitted unchanged (already a confirmed answer: nothing new to learn)
    draft_edited     an AI draft the human rewrote (their text is learned, as a writing example)
    draft_unchanged  an AI draft submitted as is: NEVER promoted to a fact or reusable answer
    unanswered       still empty at Submit
    excluded         sensitive / identity / file: never stored

What is learned (``learn``)
    Only human-written answers. After a CONFIRMED submission they become ``confirmed`` memory entries (the human
    typed and submitted them); after any other outcome they stay ``candidate`` until confirmed with
    ``memory-confirm``. Company-specific answers ("Why X?") and long essays are kept as ``example`` entries
    scoped to that employer: reused verbatim only for the same employer and the same question, otherwise only as
    writing-style examples for new drafts (never as evidence: drafts still cite approved facts only).
    Time-sensitive answers (availability, notice period, offers, current employer, location) carry
    ``max_age_days`` and are not reused once stale. A different answer to the same question is a new version
    (history kept); a candidate never overrides a confirmed answer.

How it is used (``lookup``)
    Exact question match first, then deterministic semantic match (token overlap with a margin, and the
    distinguishing words - places, countries, languages, technologies - must agree), never a model call. Choice
    questions reuse an answer only when it names exactly one of the form's options.

Storage
    ``profile/memory/answer_memory.json`` (gitignored with the rest of ``profile/``), written atomically with a
    backup of the previous version. Per application: ``runs/packages/<job>/learning_report.json`` (questions,
    categories and decisions; values only for what was learned).
"""
from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from job_agent.answer_bank import (CANON, countries_in, employer_key, is_company_specific, normalize_question,
                                   tokens)

STORE_REL = "profile/memory/answer_memory.json"
REPORT_FILE = "learning_report.json"
SCHEMA = 1

# never learned: identity/contact (the profile owns them), files, and every policy question
IDENTITY_KEYS = {"first_name", "last_name", "preferred_name", "full_name", "preferred_full_name", "email", "phone",
                 "phone_country_code", "linkedin", "github", "website", "address", "postal_code", "city", "state",
                 "country_of_residence", "location", "school", "degree", "major", "graduation_date",
                 "graduation_year", "graduation_month", "graduation_season", "gpa", "name_pronunciation",
                 "referrer_name", "located_in"}
FILE_KEYS = {"resume", "cover_letter", "transcript"}
POLICY_RX = re.compile(r"sponsor|visa|work authori[sz]|authori[sz]ed to work|right to work|citizen|permanent resid|"
                       r"green card|export|sanction|\bitar\b|\bear\b|clearance|attest|certif(y|ication)|consent|agree|"
                       r"acknowledg|arbitration|terms|privacy|gender|race|ethnic|veteran|disabilit|pronoun|"
                       r"sexual|orientation|salary|compensation|pay expectation|criminal|background check|"
                       r"date of birth|\bage\b|religio|password|captcha|social security|ssn|national id", re.I)
TIME_SENSITIVE = {"start_date": 60, "notice_period": 60, "offers_deadlines": 14, "current_company": 60,
                  "relocation": 180, "location": 90, "availability": 60}
TIME_RX = re.compile(r"\b(start\w*|availab\w*|notice|offers?|deadlines?|currently|current (employer|company|role)|"
                     r"interview(ing)? (with|elsewhere)|timeline|when can you)\b", re.I)
LONG_TEXT_CHARS = 280
# words that make two similar questions different questions ("relocate to London" vs "relocate to Seattle")
_LANGS = ("python java javascript typescript go golang rust c++ cpp c# csharp ruby kotlin swift scala php sql "
          "react node").split()
_PLACES = ("london amsterdam dublin berlin munich hamburg toronto vancouver montreal tokyo seattle boston york nyc "
           "sf francisco bay area jose mountain view chicago austin denver remote hybrid onsite office").split()
DISCRIMINATORS = set(_LANGS) | set(_PLACES)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ store
@dataclass
class Memory:
    path: Path
    data: dict

    @classmethod
    def load(cls, root: Path) -> "Memory":
        p = Path(root) / STORE_REL
        try:
            data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        except (OSError, ValueError):
            data = {}
        data.setdefault("schema", SCHEMA)
        data.setdefault("entries", [])
        return cls(p, data)

    @property
    def entries(self) -> list[dict]:
        return self.data["entries"]

    def get(self, entry_id: str) -> dict | None:
        return next((e for e in self.entries if e.get("id") == entry_id), None)

    def save(self) -> Path:
        """Atomic write; the previous file is kept as ``answer_memory.prev.json``."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file():
            shutil.copy2(self.path, self.path.with_name("answer_memory.prev.json"))
        tmp = self.path.with_name(f".answer_memory.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)
        return self.path


def _norm(label: str, employer: str | None = None) -> str:
    return normalize_question(re.sub(r"\s*\*\s*$", "", label or ""), employer)


def _disc(norm: str) -> set[str]:
    words = set(norm.split())
    joined = f" {norm} "
    return {w for w in DISCRIMINATORS if (f" {w} " in joined if " " in w else w in words)}


def _fresh(e: dict, today: date) -> bool:
    age = e.get("max_age_days")
    if not age or not e.get("last_verified"):
        return True
    try:
        return (today - date.fromisoformat(str(e["last_verified"])[:10])).days <= int(age)
    except ValueError:
        return False


# ------------------------------------------------------------------ observe (what the human did)
def excluded(label: str, kind: str | None, key: str | None, ftype: str | None) -> str | None:
    """Why a field is never learned, or None."""
    if ftype == "file" or key in FILE_KEYS:
        return "file"
    if kind == "sensitive":
        return "sensitive (eligibility / legal / consent / demographic): stays under your manual confirmation"
    if key in IDENTITY_KEYS:
        return "identity/profile field: the confirmed profile owns it"
    if POLICY_RX.search(label or ""):
        return "policy wording (legal / eligibility / consent / pay / demographic): never learned"
    return None


def _final_value(f, snap: dict) -> Any:
    """The value a field holds in the snapshot: text, the chosen option label(s), or None."""
    if f.options:
        on = [o["label"] for o in f.options if (snap.get(str(o.get("idx"))) or {}).get("checked")]
        if f.tag == "select":
            v = (snap.get(str(f.idx)) or {}).get("value")
            return v or None
        return ", ".join(on) or None
    v = (snap.get(str(f.idx)) or {}).get("value")
    return v.strip() if isinstance(v, str) and v.strip() else None


def observe(rows: list[dict], fields: list, snapshot: dict | None, tool_values: dict, ai_drafts: set,
            employer: str | None) -> list[dict]:
    """One observation per prefilled question: what the tool set, what was on the form at Submit, and how the
    human changed it. Values are kept only for learnable (non-excluded) fields."""
    snap = (snapshot or {}).get("fields") or {}
    by_sig = {(f.label, f.name): f for f in fields}
    out = []
    for r in rows:
        sig = (r.get("label"), r.get("name"))
        f = by_sig.get(sig)
        label = r.get("label") or ""
        why = excluded(label, r.get("kind"), r.get("key"), r.get("type"))
        ob = {"label": label, "key": r.get("key"), "kind": r.get("kind"), "type": r.get("type"),
              "required": bool(r.get("required")), "tool_action": r.get("action")}
        if why:
            out.append(ob | {"how": "excluded", "why": why})
            continue
        if f is None or not snap:
            out.append(ob | {"how": "not_captured"})
            continue
        final = _final_value(f, snap)
        tool = tool_values.get(sig)
        drafted = sig in ai_drafts
        if final is None:
            how = "unanswered"
        elif drafted and tool is not None:
            how = "draft_unchanged" if final.strip() == str(tool).strip() else "draft_edited"
        elif tool is not None:
            how = "approved" if _same(final, tool) else "corrected"
        else:
            how = "added"
        ob |= {"how": how, "options": [o["label"] for o in f.options][:60],
               "company_specific": is_company_specific(label, employer),
               "long_text": f.tag == "textarea" or len(str(final or "")) > LONG_TEXT_CHARS}
        if how in ("added", "corrected", "draft_edited"):
            ob["final"] = final
            if how == "corrected":
                ob["original"] = tool
        out.append(ob)
    return out


def _same(a: Any, b: Any) -> bool:
    n = lambda s: re.sub(r"\s+", " ", str(s or "")).strip().lower()     # noqa: E731
    return n(a) == n(b)


# ------------------------------------------------------------------ learn
def learn(mem: Memory, obs: list[dict], job: dict, outcome: str, today: date | None = None) -> dict:
    """Update the memory from one application's observations. Returns the learning report."""
    today = today or date.today()
    confirmed = outcome == "CONFIRMED"
    rep = {"job_id": job.get("job_id"), "employer": job.get("employer"), "country": job.get("country"),
           "outcome": outcome, "at": utc_now(), "learned": [], "corrections": [], "reused": [],
           "drafts_unchanged": [], "unresolved": [], "conflicts": [], "excluded": 0, "not_captured": 0}
    ek = employer_key(job.get("employer"))
    for ob in obs:
        how = ob["how"]
        if how == "excluded":
            rep["excluded"] += 1
            continue
        if how == "not_captured":
            rep["not_captured"] += 1
            continue
        if how == "approved":
            rep["reused"].append(ob["label"])
            continue
        if how == "draft_unchanged":
            rep["drafts_unchanged"].append(ob["label"])      # a generated text is not a verified answer
            continue
        if how == "unanswered":
            if ob["required"]:
                rep["unresolved"].append(ob["label"])
            continue
        # added / corrected / draft_edited: the human's own words
        example = ob.get("company_specific") or ob.get("long_text") or how == "draft_edited"
        status = "example" if example else ("confirmed" if confirmed else "candidate")
        scope_emp = ek if (ob.get("company_specific") or example) else None
        countries = sorted(countries_in(ob["label"])) or (
            [job.get("country") or "ALL"] if ob.get("key") in ("location", "office_preference", "relocation")
            else ["ALL"])
        category = ob.get("key") or "q:" + " ".join(sorted(tokens(_norm(ob["label"], job.get("employer")))))[:120]
        entry, change = _upsert(mem, ob, job, category, status, countries, scope_emp, confirmed, today)
        item = {"id": entry["id"], "question": ob["label"], "status": entry["status"], "how": how}
        if change == "conflict":
            rep["conflicts"].append(item | {"note": "a confirmed answer exists; this one is kept as a candidate "
                                                    "version (confirm it with memory-confirm to switch)"})
        elif how == "corrected":
            rep["corrections"].append(item)
        else:
            rep["learned"].append(item)
    return rep


def _upsert(mem: Memory, ob: dict, job: dict, category: str, status: str, countries: list[str],
            scope_emp: str | None, confirmed: bool, today: date) -> tuple[dict, str]:
    norm_q = _norm(ob["label"], job.get("employer"))
    prov = {"job_id": job.get("job_id"), "employer": job.get("employer"), "country": job.get("country"),
            "at": utc_now(), "outcome": "CONFIRMED" if confirmed else "not confirmed", "how": ob["how"]}
    for e in mem.entries:
        if e.get("category") != category or e.get("employer") != scope_emp or e.get("countries") != countries:
            continue
        if ob["label"] not in e["questions"]:
            e["questions"].append(ob["label"])
            e.setdefault("norm_questions", []).append(norm_q)
        e["provenance"].append(prov)
        if _same(e.get("answer"), ob["final"]):
            if confirmed and e["status"] == "candidate":
                e["status"] = "confirmed"
            e["last_verified"] = today.isoformat()
            e["confidence"] = min(0.99, round(float(e.get("confidence", 0.5)) + 0.1, 2))
            e["updated"] = utc_now()
            return e, "same"
        # a different answer to the same question: a new version, history kept
        e.setdefault("versions", []).append({"answer": e.get("answer"), "status": e.get("status"),
                                             "until": utc_now()})
        if e["status"] == "confirmed" and not confirmed:
            e["versions"].append({"answer": ob["final"], "status": "candidate", "from_job": job.get("job_id"),
                                  "at": utc_now()})
            e["versions"].pop(-2)                            # the confirmed answer stays current
            return e, "conflict"
        e.update(answer=ob["final"], status="example" if e["status"] == "example" else status,
                 last_verified=today.isoformat(), updated=utc_now(), confidence=0.9 if confirmed else 0.5)
        return e, "changed"
    eid = "m-" + re.sub(r"[^a-z0-9]+", "-", norm_q)[:40].strip("-") + "-" + format(len(mem.entries) + 1, "03d")
    age = TIME_SENSITIVE.get(ob.get("key") or "") or (60 if TIME_RX.search(ob["label"]) else None)
    e = {"id": eid, "category": category, "questions": [ob["label"]], "norm_questions": [norm_q],
         "answer": ob["final"], "answer_type": "choice" if ob.get("options") else (
             "long_text" if ob.get("long_text") else "text"),
         "countries": countries, "employer": scope_emp, "company_specific": bool(ob.get("company_specific")),
         "status": status, "confidence": 0.9 if confirmed else 0.5, "time_sensitive": bool(age),
         "max_age_days": age, "last_verified": today.isoformat(), "created": utc_now(), "updated": utc_now(),
         "provenance": [prov], "versions": []}
    mem.entries.append(e)
    return e, "new"


# ------------------------------------------------------------------ lookup (reuse)
@dataclass
class MemoryHit:
    entry: dict
    how: str                    # exact | semantic
    stale: bool = False


MIN_SCORE, MIN_MARGIN = 0.6, 0.15


def lookup(mem: Memory | None, label: str, country: str, employer: str | None,
           today: date | None = None) -> MemoryHit | None:
    """The single memory answer for this question: exact wording first, then a deterministic semantic match.
    Company-specific answers and essays: only the same employer and the same question. None on any doubt."""
    if mem is None or not mem.entries:
        return None
    today = today or date.today()
    ek = employer_key(employer)
    norm_q = _norm(label, employer)
    company_q = is_company_specific(label, employer)

    def usable(e: dict) -> bool:
        if e.get("status") not in ("confirmed", "example") or e.get("answer") in (None, ""):
            return False
        if "ALL" not in e.get("countries", ["ALL"]) and country.upper() not in e["countries"]:
            return False                                     # never another country's answer
        if e.get("employer") and e["employer"] != ek:
            return False                                     # never another employer's specific answer
        if (company_q or e.get("company_specific")) and not (e.get("employer") and e["employer"] == ek):
            return False
        return True

    cands = [e for e in mem.entries if usable(e)]
    exact = [e for e in cands if norm_q in [_norm(q, employer) for q in e["questions"]]]
    if len(exact) == 1:
        return MemoryHit(exact[0], "exact", not _fresh(exact[0], today))
    if len(exact) > 1:
        return None                                          # conflicting answers: the human decides
    if company_q:
        return None
    q = tokens(norm_q)
    if not q:
        return None
    dq = _disc(norm_q)
    scored = []
    for e in cands:
        if e.get("status") != "confirmed" or e.get("employer"):
            continue                                         # essays are examples, never semantic answers
        best = 0.0
        for ex in e["questions"]:
            nx = _norm(ex, employer)
            if _disc(nx) != dq:
                continue                                     # a different place / language / technology
            t = tokens(nx)
            if t:
                best = max(best, len(q & t) / len(q | t))
        scored.append((best, e))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < MIN_SCORE:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < MIN_MARGIN:
        return None
    return MemoryHit(scored[0][1], "semantic", not _fresh(scored[0][1], today))


def style_examples(mem: Memory | None, limit: int = 3, max_chars: int = 1200) -> list[str]:
    """The human's own reviewed essays (newest first), as writing-style examples for new drafts."""
    if mem is None:
        return []
    ex = [e for e in mem.entries if e.get("status") == "example" and isinstance(e.get("answer"), str)
          and len(e["answer"]) >= 120]
    ex.sort(key=lambda e: e.get("updated") or "", reverse=True)
    return [e["answer"][:max_chars] for e in ex[:limit]]


# ------------------------------------------------------------------ after one application
def after_application(root: Path, pkg_dir: Path, job: dict, outcome: str, rows: list[dict], fields: list,
                      snapshot: dict | None, tool_values: dict, ai_drafts: set) -> dict:
    """Observe + learn + write the per-application learning report. Never raises (learning is optional)."""
    try:
        obs = observe(rows, fields, snapshot, tool_values, ai_drafts, job.get("employer"))
        mem = Memory.load(root)
        rep = learn(mem, obs, job, outcome)
        rep["snapshot"] = (snapshot or {}).get("why") or "none"
        if rep["learned"] or rep["corrections"] or rep["conflicts"]:
            mem.save()
    except Exception as exc:                                 # noqa: BLE001
        rep = {"job_id": job.get("job_id"), "outcome": outcome, "error": type(exc).__name__}
    try:
        Path(pkg_dir).mkdir(parents=True, exist_ok=True)
        (Path(pkg_dir) / REPORT_FILE).write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return rep


def report_text(rep: dict) -> str:
    if rep.get("error"):
        return f"learning: skipped ({rep['error']})"
    if rep.get("snapshot") == "none":
        return ("learning: no form snapshot was captured before Submit (nothing learned; "
                f"{len(rep.get('unresolved', []))} question(s) were left open)")
    L = [f"learning ({rep['outcome']}, snapshot: {rep.get('snapshot')}): {len(rep['learned'])} new, "
         f"{len(rep['corrections'])} corrected, {len(rep['reused'])} reused unchanged, "
         f"{len(rep['drafts_unchanged'])} AI draft(s) submitted unchanged (not learned), "
         f"{len(rep['conflicts'])} conflict(s), {len(rep['unresolved'])} unresolved, {rep['excluded']} excluded"]
    for k, title in (("learned", "new"), ("corrections", "corrected"), ("conflicts", "conflict")):
        for x in rep[k]:
            L.append(f"  {title}: [{x['status']}] {x['question'][:90]} ({x['id']})")
    for q in rep["unresolved"]:
        L.append(f"  unresolved: {q[:90]}")
    if any(x["status"] == "candidate" for x in rep["learned"] + rep["corrections"]):
        L.append("  candidates are reused only after `memory-confirm --id <id>` (the application was not confirmed)")
    return "\n".join(L)


# ------------------------------------------------------------------ recovery from existing packages
def recover(root: Path, packages_dir: Path) -> dict:
    """Recover permitted, human-authored answers from earlier packages: per-job override answers the user wrote
    (answers.override.yaml). Overrides that are approved AI drafts become writing examples only; nothing is
    invented for questions with no stored answer. Recovered answers are candidates until confirmed."""
    import yaml
    mem = Memory.load(root)
    found = {"candidates": 0, "examples": 0, "skipped": 0}
    for pkg in sorted(Path(packages_dir).glob("*")):
        ov = pkg / "answers.override.yaml"
        man = pkg / "manifest.json"
        if not ov.is_file() or not man.is_file():
            continue
        try:
            overrides = yaml.safe_load(ov.read_text(encoding="utf-8")) or {}
            m = json.loads(man.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            continue
        drafts = {}
        dp = pkg / "drafts.json"
        if dp.is_file():
            try:
                drafts = {d.get("question"): d for d in json.loads(dp.read_text(encoding="utf-8"))}
            except (OSError, ValueError):
                drafts = {}
        items = overrides.get("answers") if isinstance(overrides.get("answers"), dict) else overrides
        job = {"job_id": m.get("job_id"), "employer": m.get("employer"), "country": m.get("country")}
        for q, v in (items or {}).items():
            if not isinstance(q, str) or q.startswith("_") or not isinstance(v, (str, int, float)) or \
                    str(v).strip() == "":                 # "_comment" etc. are notes, not questions
                found["skipped"] += 1
                continue
            if excluded(q, None, None, None):
                found["skipped"] += 1
                continue
            d = drafts.get(q)
            ob = {"label": q, "key": None, "kind": "free_text", "type": "text", "required": False,
                  "how": "draft_edited" if d else "added", "final": str(v),
                  "company_specific": is_company_specific(q, m.get("employer")),
                  "long_text": len(str(v)) > LONG_TEXT_CHARS, "options": []}
            rep = learn(mem, [ob], job, "RECOVERED")
            found["examples" if any(x["status"] == "example" for x in rep["learned"]) else "candidates"] += 1
    if found["candidates"] or found["examples"]:
        mem.save()
    return found


__all__ = ["Memory", "observe", "learn", "lookup", "style_examples", "after_application", "report_text",
           "recover", "excluded", "STORE_REL", "CANON"]

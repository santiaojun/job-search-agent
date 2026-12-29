"""APPLICATION_PROFILE.md: one questionnaire to confirm everything an application may ask, in one session.

``build()`` writes the questionnaire from ``profile/answers.yaml`` (+ education read from the master résumé):
every item shows its current value and whether it is confirmed. The user edits values inside the YAML
blocks and sets ``confirm: true`` on each item they confirm. ``import_profile()`` reads the blocks back:

* ``confirm: true`` + a value → ``user_confirmed`` with provenance and ``last_verified`` (today);
  a master-derived value left unchanged keeps ``from_master``;
* ``confirm: false`` or an empty value → ``unconfirmed`` (never used). Unknown is never turned into "no";
* YAML booleans (``yes``/``no`` unquoted) are read back as the words "yes"/"no".

The file is personal data: it lives at the project root, is gitignored and is blocked by the PII check.
Demographic values are never written into it (only the decline policy), so it can be opened safely.
"""
from __future__ import annotations

import copy
import re
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from job_agent.answers import ANSWER_COUNTRIES, TEMPLATE, USABLE

FILE_NAME = "APPLICATION_PROFILE.md"
ELIG_VALUES = "yes | no | unknown | depends"

COMMON_QUESTIONS = [
    ("next-role", ["What are you looking for in your next role?", "What do you want in your next position?"],
     "long_text"),
    ("proud-project", ["Tell us about a project you are proud of.", "Describe your most impactful project."],
     "long_text"),
    ("strength", ["What is your greatest professional strength?", "What are your strengths?"], "long_text"),
    ("challenge", ["Describe a technical challenge you overcame.", "Tell us about a difficult bug you fixed."],
     "long_text"),
    ("teamwork-conflict", ["Tell us about a time you disagreed with a teammate.", "How do you handle conflict?"],
     "long_text"),
    ("ai-tools", ["How do you use AI tools in your engineering work?", "Describe your experience with LLMs."],
     "long_text"),
    ("career-goals", ["What are your career goals for the next few years?", "Where do you see yourself in 3 years?"],
     "long_text"),
    ("learning", ["How do you learn a new technology quickly?", "Describe how you approach learning."],
     "long_text"),
    ("work-style", ["Describe your ideal work environment.", "What kind of team do you work best in?"],
     "long_text"),
    ("overtime-travel", ["Are you willing to travel for work?", "What percentage of travel are you open to?"], "text"),
    ("portfolio-note", ["Is there anything else you would like us to know?", "Additional information"],
     "long_text"),
]
STAR_TEMPLATE = [("star-1", "Debugging / reliability (e.g. the CI false-positive work)"),
                 ("star-2", "Building end to end (e.g. ProjectX)"),
                 ("star-3", "Teamwork / disagreement (e.g. the four-person E-Commerce team)"),
                 ("star-4", "Learning fast / ambiguity")]

HELP = {
    "identity": "Personal and contact fields used on almost every form.",
    "eligibility": ("Per country. These are NEVER typed into a form by the tool: you answer them yourself each time,"
                    " and the confirmed answer for exactly that country and timing is shown to you as a reminder."
                    f" Values: {ELIG_VALUES}. work_authorization.current = today; at_start = at the proposed start;"
                    " sponsorship.immediate = to start the job; future = later (e.g. after OPT)."),
    "salary": ("Per country, as a range in the local currency. Never auto-filled: shown to you as a reminder when a"
               " form asks. Leave empty to decide case by case."),
    "availability": "Start date, notice period and work modes. These ARE auto-filled once confirmed.",
    "languages": "Your level per language: native | professional | conversational | basic | none.",
    "education": "Copied from your master resume (from_master). Confirm or correct; previous GPAs are unchanged.",
    "bank": ("Reusable answers to recurring questions. Write the answer in `value` and set confirm: true. Similar"
             " wordings will reuse it. Company-specific 'Why us?' questions are drafted per job instead."),
    "star_stories": ("Behavioral stories (Situation, Task, Action, Result) from your real experience. Cite the fact"
                     " IDs they come from (see profile/facts.yaml). Only confirmed stories are used for drafts."),
}


def _entry(section: dict, key: str) -> dict:
    e = section.get(key) if isinstance(section, dict) else None
    return e if isinstance(e, dict) else {"value": None, "status": "unconfirmed"}


def _item(e: dict, suggestion: Any = None) -> dict:
    confirmed = e.get("status") in USABLE and e.get("value") not in (None, "")
    v = e.get("value") if e.get("value") not in (None, "") else suggestion
    return {"value": v, "confirm": confirmed}


def _comment(e: dict, suggestion: Any = None) -> str:
    st = e.get("status", "unconfirmed")
    if st in USABLE and e.get("value") not in (None, ""):
        return f"CONFIRMED ({st}{', ' + e['last_verified'] if e.get('last_verified') else ''})"
    if suggestion is not None:
        return "SUGGESTED from a confirmed answer: check it, then confirm: true"
    return "UNKNOWN: fill in, or leave empty"


def education_from_master(tex: str) -> list[dict]:
    m = re.search(r"\\section\{Education\}(.*?)\\section\{", tex, re.S)
    if not m:
        return []
    out = []
    for g in re.finditer(r"\\resumeSubheading\s*\{(.*?)\}\s*\{(.*?)\}\s*\{(.*?)\}\s*\{(.*?)\}", m.group(1), re.S):
        school, loc, deg, dates = (re.sub(r"\s+", " ", x).strip() for x in g.groups())
        parts = [p.strip() for p in re.split(r"\$\|\$", deg)]
        gpa = next((p.split(":", 1)[1].strip() for p in parts if p.lower().startswith("gpa")), None)
        out.append({"school": school, "location": loc, "degree": parts[0], "gpa": gpa,
                    "dates": dates.replace("--", "-"), "status": "from_master"})
    return out


def _dump(obj: Any) -> str:
    return yaml.safe_dump(obj, allow_unicode=True, sort_keys=False, width=110, default_flow_style=False)


def _block(lines: list[str]) -> str:
    return "```yaml\n" + "\n".join(lines).rstrip() + "\n```\n"


AUTHORIZATIONS = {
    "gmail_read_monitoring": "undecided",          # yes/no: read-only Gmail (gmail.readonly) for confirmations/OA
    "monitored_gmail_account": "",                 # the address to monitor (stays in this local file)
    "send_notices_to_myself": "undecided",         # yes/no: gmail.send, only to your own address
    "notify_address": "",                          # your own address for notices and the daily report
    "per_confirmation_notice": "undecided",        # yes/no
    "daily_email_report": "undecided",             # yes/no (a local draft is always written)
    "notification_language": "zh",                 # zh | en
    "scheduled_scan_minutes": "undecided",         # 15-30 = Windows scheduled scan task; no = manual only
    "scheduled_daily_run_time": "undecided",       # e.g. "08:00"; no = run START.bat yourself
    "next_pilot_job_id": "",                       # pick from reports/<day>/shortlist.md
}


def _open_questions_section(extras: dict | None) -> list[str]:
    extras = extras or {}
    auth = {**AUTHORIZATIONS, **(extras.get("authorizations") or {})}
    qs = extras.get("open_questions") or []
    out = ["## 10. Authorizations and remaining decisions\n",
           "Nothing here is switched on until you answer `yes` **and** tell me to proceed. `profile-import` ignores "
           "this section; I read it when you say it is filled in.\n",
           _block(["authorizations:"] + ["  " + ln for ln in _dump(auth).splitlines()])]
    if qs:
        out += ["### Other open questions (resume facts, sources)\n",
                "Answer in the `answer:` field. Unanswered items stay as they are; nothing is assumed.\n",
                _block(["open_questions:"] + ["  " + ln for ln in _dump(qs).splitlines()])]
    return out


def build(data: dict, master_tex: str | None = None, today: date | None = None,
          extras: dict | None = None) -> str:
    today = today or date.today()
    ident, known = data.get("identity") or {}, data.get("known") or {}
    out = [f"# APPLICATION_PROFILE.md: confirm once, reuse on every application\n",
           f"Generated {today.isoformat()} from `profile/answers.yaml`. **Local and gitignored: never committed or "
           "uploaded.**\n",
           "How to use it: edit values **inside the YAML blocks only**. Set `confirm: true` on each item you confirm."
           " Leave unknown items empty. Then run:\n",
           "```powershell\n.venv\\Scripts\\python.exe -m job_agent profile-import\n```\n",
           "Rules: unconfirmed items are never used. Eligibility, salary, legal and demographic questions are "
           "always answered by you in the browser (the tool only shows your saved answer as a reminder). Nothing "
           "is submitted automatically. Demographic details are not stored here; your EEO policy is below.\n"]

    # 1 identity
    sugg = {}
    city = (ident.get("city") or {}).get("value") if (ident.get("city") or {}).get("status") in USABLE else None
    if city and "," in str(city):
        sugg["state"] = str(city).split(",")[-1].strip()
    phone = (ident.get("phone") or {}).get("value")
    if phone and re.fullmatch(r"\d{3}-\d{3}-\d{4}", str(phone)) and \
            str((ident.get("country_of_residence") or {}).get("value", "")).lower() == "united states":
        sugg["phone_country_code"] = "+1 (United States)"
    deg = (ident.get("degree") or {})
    if deg.get("status") in USABLE and (m := re.search(r"\bin (.+)$", str(deg.get("value") or ""))):
        sugg["major"] = m.group(1).strip()
    lines = ["identity:"]
    for k in TEMPLATE["identity"]:
        if k in ("graduation_year", "graduation_month"):
            continue                                        # derived from graduation_date
        e = _entry(ident, k)
        lines.append(f"  {k}: {_flow(_item(e, sugg.get(k)))}   # {_comment(e, sugg.get(k))}")
    out += ["## 1. Personal and contact\n", HELP["identity"] + "\n", _block(lines)]

    # 2 eligibility
    lines = ["eligibility:"]
    for c in ANSWER_COUNTRIES:
        wa, sp = _entry(data.get("work_authorization") or {}, c), _entry(data.get("sponsorship") or {}, c)
        wd, sd = wa.get("detail") or {}, sp.get("detail") or {}
        ci = _entry(data.get("citizenship") or {}, c)
        pr = _entry(data.get("permanent_residency") or {}, c)
        rs = _entry(data.get("residency") or {}, c)
        im = _entry(data.get("immigration_status") or {}, c)
        wcur = wd.get("current", wa.get("value") if wa.get("status") in USABLE else None)
        if not sd and sp.get("status") in USABLE and sp.get("value") not in (None, ""):
            sd = {"immediate": sp["value"], "future": sp["value"]}   # one confirmed answer for now and later
        lines += [f"  {c}:",
                  f"    work_authorization: {_flow({'current': wcur, 'at_start': wd.get('at_start'), 'confirm': wa.get('status') in USABLE or bool(wd)})}"
                  f"   # {'CONFIRMED' if wa.get('status') in USABLE or wd else 'UNKNOWN'}",
                  f"    sponsorship: {_flow({'immediate': sd.get('immediate'), 'future': sd.get('future'), 'confirm': sp.get('status') in USABLE})}"
                  f"   # {'CONFIRMED (value ' + str(sp.get('value')) + ')' if sp.get('status') in USABLE else 'UNKNOWN'}",
                  f"    citizenship: {_flow(_item(ci))}   # {_comment(ci)}",
                  f"    permanent_residency: {_flow(_item(pr))}   # {_comment(pr)}",
                  f"    residency: {_flow(_item(rs))}   # {_comment(rs)} (do you live there now?)",
                  f"    immigration_status: {_flow(_item(im))}   # {_comment(im)} (e.g. F-1; stored only, never typed)"]
    out += ["## 2. Work authorization, sponsorship, citizenship, residency (per country)\n", HELP["eligibility"] + "\n",
            _block(lines)]

    # 3 salary
    by = ((data.get("salary") or {}).get("by_country") or {})
    cur = {"US": "USD", "NL": "EUR", "DE": "EUR", "JP": "JPY", "IE": "EUR", "UK": "GBP", "CA": "CAD", "AU": "AUD",
           "NZ": "NZD", "CN": "CNY"}
    lines = ["salary:"]
    for c in ANSWER_COUNTRIES:
        e = _entry(by, c)
        lines.append(f"  {c}: {_flow({'value': e.get('value'), 'currency': e.get('currency', cur[c]), 'period': e.get('period', 'year'), 'confirm': e.get('status') in USABLE})}"
                     f"   # {_comment(e)} e.g. value: 120000-140000")
    out += ["## 3. Salary expectations (reminder only)\n", HELP["salary"] + "\n", _block(lines)]

    # 4 availability + work modes
    lines = ["availability:"]
    for k in ("start_date", "notice_period", "relocation", "travel", "onsite", "hybrid", "remote",
              "preferred_locations", "open_to_other_locations", "how_heard", "previously_employed", "gpa",
              "competing_offers", "offer_deadlines"):
        e = _entry(known, k)
        if e.get("last_verified") and e.get("max_age_days"):
            e = {**e, "_note": f"last confirmed {e['last_verified']}, reused for {e['max_age_days']} days"}
        note = {"previously_employed": "company-specific default (e.g. 'no' = never worked for the employer "
                                       "asking); not used for general employment/internship questions or for an "
                                       "employer in your history",
                "competing_offers": "change it whenever your situation changes; reused only while recent",
                "offer_deadlines": "change it whenever your situation changes; reused only while recent",
                "preferred_locations": "comma-separated, e.g. California, Boston, Seattle; picks an office only "
                                       "when exactly one option is in these places",
                "how_heard": "discovery_source = say where the job was actually found",
                "gpa": "current degree GPA as shown on forms"}.get(k, "")
        lines.append(f"  {k}: {_flow(_item(e))}   # {_comment(e)}{'; ' + note if note else ''}"
                     f"{'; ' + e['_note'] if e.get('_note') else ''}")
    out += ["## 4. Availability, relocation and work modes\n", HELP["availability"] + "\n", _block(lines)]

    # 4b legal declarations (suggestions only) + registered documents (read-only here)
    legal = data.get("legal") or {}
    e = _entry(legal, "export_control_restricted")
    out += ["## 4b. Legal declarations (you always answer these yourself)\n",
            "Used only to show a suggested option beside sanctions / export-control questions, from your confirmed "
            "citizenship and residence and the exact wording. Nothing here is ever selected for you.\n",
            _block(["legal:", f"  export_control_restricted: {_flow(_item(e))}   # {_comment(e)} (no = you know "
                              "of no export-control or sanctions restriction that applies to you)"])]
    docs = (data.get("documents") or {}).get("transcripts") or []
    rows = [f"- `{d.get('path')}`: {d.get('kind')} transcript, {d.get('pages')} pages, registered "
            f"{d.get('registered')}{' (current)' if d.get('current', True) else ' (replaced)'}"
            for d in docs if isinstance(d, dict)]
    out += ["## 4c. Registered documents (read-only here)\n",
            "Attached only where a form REQUIRES a transcript of the matching kind (official vs unofficial are never "
            "swapped). Register or replace one with `transcript-register --path profile/documents/<file>.pdf`. "
            "Files stay in the gitignored profile/documents/.\n",
            "\n".join(rows or ["- none registered"]) + "\n"]

    # 5 languages
    langs = data.get("languages") or {}
    lines = ["languages:"]
    for k in ("english", "chinese", "japanese", "german", "dutch", "french", "spanish", "korean"):
        e = _entry(langs, k)
        lines.append(f"  {k}: {_flow(_item(e))}   # {_comment(e)}")
    out += ["## 5. Languages\n", HELP["languages"] + "\n", _block(lines)]

    # 6 education
    edu = data.get("education") or education_from_master(master_tex or "")
    lines = ["education:"] + ["  " + ln for ln in _dump(
        [{**{k: v for k, v in e.items() if k != "status"}, "confirm": e.get("status") in ("user_confirmed",)}
         for e in edu]).splitlines()]
    out += ["## 6. Education\n", HELP["education"] + "\n", _block(lines)]

    # 7 demographics policy (no values)
    pol = _entry(data.get("demographics") or {}, "policy")
    out += ["## 7. Voluntary EEO / demographic questions\n",
            "Only the policy is stored. With `decline`, the tool shows you the decline option; you still click it "
            "yourself. If a form has no decline option, it stops for you.\n",
            _block([f"demographics:", f"  policy: {_flow(_item(pol))}   # {_comment(pol)} (decline | ask_me)"])]

    # 8 bank
    existing = {b.get("id"): b for b in data.get("bank") or [] if isinstance(b, dict)}
    bank = []
    for bid, qs, kind in COMMON_QUESTIONS:
        b = existing.pop(bid, None) or {"id": bid, "questions": qs, "value": None, "status": "unconfirmed",
                                         "answer_type": kind, "countries": ["ALL"], "context": "general"}
        bank.append(b)
    bank += list(existing.values())
    lines = ["bank:"] + ["  " + ln for ln in _dump(
        [{"id": b["id"], "questions": b.get("questions", []), "value": b.get("value"),
          "countries": b.get("countries", ["ALL"]), "context": b.get("context", "general"),
          "confirm": b.get("status") in USABLE} for b in bank]).splitlines()]
    out += ["## 8. Recurring open-ended questions (answer bank)\n", HELP["bank"] + "\n", _block(lines)]

    # 9 STAR
    stories = {s.get("id"): s for s in data.get("star_stories") or [] if isinstance(s, dict)}
    st = []
    for sid, hint in STAR_TEMPLATE:
        s = stories.pop(sid, None) or {"id": sid, "title": hint, "situation": None, "task": None, "action": None,
                                        "result": None, "fact_ids": [], "status": "unconfirmed"}
        st.append(s)
    st += list(stories.values())
    lines = ["star_stories:"] + ["  " + ln for ln in _dump(
        [{k: s.get(k) for k in ("id", "title", "situation", "task", "action", "result", "fact_ids")}
         | {"confirm": s.get("status") in USABLE} for s in st]).splitlines()]
    out += ["## 9. Behavioral stories (STAR)\n", HELP["star_stories"] + "\n", _block(lines)]
    out += _open_questions_section(extras)
    return "\n".join(out)


def _flow(d: dict) -> str:
    def v(x):
        if x is None:
            return "null"
        if isinstance(x, bool):
            return "true" if x else "false"
        s = str(x)
        return "'" + s.replace("'", "''") + "'"
    return "{" + ", ".join(f"{k}: {v(x)}" for k, x in d.items()) + "}"


# ------------------------------------------------------------------ import
def parse(md: str) -> dict:
    merged: dict = {}
    for block in re.findall(r"```yaml\n(.*?)```", md, re.S):
        merged.update(yaml.safe_load(block) or {})
    return merged


def _word(v: Any) -> Any:
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


KEEP_KEYS = ("detail", "max_age_days", "history_employers", "scope")   # settings that survive an edit of the value


def _set(section: dict, key: str, item: dict, today: str, changes: list[str], label: str) -> None:
    old = section.get(key) if isinstance(section.get(key), dict) else {}
    val, ok = _word(item.get("value")), bool(item.get("confirm"))
    if not old and not ok:
        return                                  # an untouched suggestion/unknown is not stored
    if ok and old.get("status") in ("user_confirmed", "from_master") and old.get("value") == val:
        if old.get("max_age_days") and old.get("last_verified") != today:
            old["last_verified"] = today        # time-sensitive answer re-confirmed: reuse window starts again
            changes.append(f"{label}.{key}: re-confirmed {today}")
        return                                  # unchanged confirmed answer keeps its provenance and date
    new = {k: v for k, v in old.items() if k.startswith("_") or k in KEEP_KEYS}
    if ok and val is not None:
        status = "from_master" if old.get("status") == "from_master" and old.get("value") == val else "user_confirmed"
        new.update(value=val, status=status)
        if status == "user_confirmed":
            new.update(provenance=f"{FILE_NAME} {today}", last_verified=today)
    else:
        new.update(value=val, status="unconfirmed")
    if (old.get("value"), old.get("status", "unconfirmed")) != (new.get("value"), new.get("status")):
        changes.append(f"{label}.{key}: {old.get('status', 'missing')} -> {new['status']}")
    section[key] = new


def _same(old: dict, val, det: dict, value_keys: tuple[str, ...]) -> bool:
    """The form repeats what is already stored (a value stored without detail counts as that detail)."""
    od = dict(old.get("detail") or {})
    if not od and old.get("status") in USABLE and old.get("value") not in (None, ""):
        od = {k: old["value"] for k in value_keys}
    ov = old.get("value") if old.get("status") in USABLE else None
    return od == det and (ov == val or val is None and ov is None)


def import_profile(data: dict, md: str, today: date | None = None) -> tuple[dict, list[str]]:
    t = (today or date.today()).isoformat()
    form = parse(md)
    d = copy.deepcopy(data)
    ch: list[str] = []
    for sec, target in (("identity", "identity"), ("availability", "known"), ("languages", "languages"),
                        ("legal", "legal")):
        for k, item in (form.get(sec) or {}).items():
            if isinstance(item, dict):
                _set(d.setdefault(target, {}), k, item, t, ch, target)
    for c, e in (form.get("eligibility") or {}).items():
        c = str(c).upper()
        if not isinstance(e, dict):
            continue
        wa = e.get("work_authorization") or {}
        det = None
        cur, at = _word(wa.get("current")), _word(wa.get("at_start"))
        wsec = d.setdefault("work_authorization", {})
        old = wsec.get(c) if isinstance(wsec.get(c), dict) else {}
        if wa.get("confirm") and (cur or at):
            det = {k: v for k, v in (("current", cur), ("at_start", at)) if v}
            val = cur if cur in ("yes", "no") else None
            if _same(old, val, det, ("current",)):
                det = None
        if wa.get("confirm") and (cur or at) and det is not None:
            wsec[c] = {**{k: v for k, v in old.items() if k.startswith("_")}, "value": val,
                       "status": "user_confirmed" if val else old.get("status", "unconfirmed"), "detail": det,
                       "provenance": f"{FILE_NAME} {t}", "last_verified": t}
            ch.append(f"work_authorization.{c}: detail {det}")
        sp = e.get("sponsorship") or {}
        im, fu = _word(sp.get("immediate")), _word(sp.get("future"))
        ssec = d.setdefault("sponsorship", {})
        old = ssec.get(c) if isinstance(ssec.get(c), dict) else {}
        det = None
        if sp.get("confirm") and (im or fu):
            det = {k: v for k, v in (("immediate", im), ("future", fu)) if v}
            val = "yes" if "yes" in (im, fu) else "no" if (im, fu) == ("no", "no") else None
            if _same(old, val, det, ("immediate", "future")):
                det = None
        if det is not None:
            ssec[c] = {**{k: v for k, v in old.items() if k.startswith("_")}, "value": val,
                       "status": "user_confirmed" if val else "unconfirmed", "detail": det,
                       "provenance": f"{FILE_NAME} {t}", "last_verified": t}
            ch.append(f"sponsorship.{c}: detail {det}")
        for k in ("citizenship", "permanent_residency", "residency", "immigration_status"):
            if isinstance(e.get(k), dict):
                _set(d.setdefault(k, {}), c, e[k], t, ch, k)
    for c, e in (form.get("salary") or {}).items():
        if isinstance(e, dict):
            by = d.setdefault("salary", {}).setdefault("by_country", {})
            _set(by, str(c).upper(), e, t, ch, "salary")
            if str(c).upper() in by:
                by[str(c).upper()].update(currency=e.get("currency"), period=e.get("period", "year"))
    if isinstance((form.get("demographics") or {}).get("policy"), dict):
        _set(d.setdefault("demographics", {}), "policy", form["demographics"]["policy"], t, ch, "demographics")
    if isinstance(form.get("education"), list):
        old_edu = {(e.get("school"), e.get("degree")): e for e in d.get("education") or []}
        d["education"] = []
        for e in form["education"]:
            if not isinstance(e, dict):
                continue
            row = {k: _word(v) for k, v in e.items() if k != "confirm"}
            prev = old_edu.get((row.get("school"), row.get("degree")), {})
            row["status"] = "user_confirmed" if e.get("confirm") else prev.get("status", "from_master")
            d["education"].append(row)
    for sec, keys in (("bank", ("questions", "value", "countries", "context")),
                      ("star_stories", ("title", "situation", "task", "action", "result", "fact_ids"))):
        if not isinstance(form.get(sec), list):
            continue
        cur_list = {x.get("id"): x for x in d.get(sec) or [] if isinstance(x, dict)}
        for e in form[sec]:
            if not isinstance(e, dict) or not e.get("id"):
                continue
            row = cur_list.get(e["id"], {"id": e["id"]})
            row.update({k: _word(e.get(k)) if not isinstance(e.get(k), list) else e.get(k) for k in keys})
            filled = row.get("value") if sec == "bank" else all(row.get(k) for k in ("situation", "action", "result"))
            if e.get("confirm") and filled:
                if row.get("status") != "user_confirmed":
                    ch.append(f"{sec}.{e['id']}: -> user_confirmed")
                row.update(status="user_confirmed", provenance=f"{FILE_NAME} {t}", last_verified=t)
            else:
                row["status"] = "unconfirmed"
            if sec == "bank":
                row.setdefault("answer_type", "long_text")
            cur_list[e["id"]] = row
        d[sec] = list(cur_list.values())
    return d, ch


OPEN_QUESTIONS_FILE = "profile/open_questions.yaml"


def load_extras(root: Path, existing_md: str | None = None) -> dict:
    """Open questions (gitignored profile/open_questions.yaml) and any authorizations/answers already written in
    the current APPLICATION_PROFILE.md, so regenerating the form never loses them."""
    p = root / OPEN_QUESTIONS_FILE
    extras = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}) if p.is_file() else {}
    if existing_md:
        cur = parse(existing_md)
        if isinstance(cur.get("authorizations"), dict):
            extras["authorizations"] = {**(extras.get("authorizations") or {}), **cur["authorizations"]}
        answered = {q.get("id"): q.get("answer") for q in cur.get("open_questions") or [] if isinstance(q, dict)}
        for q in extras.get("open_questions") or []:
            if answered.get(q.get("id")):
                q["answer"] = answered[q["id"]]
    return extras


def write(root: Path, data: dict, master_tex: str | None) -> Path:
    p = root / FILE_NAME
    existing = p.read_text(encoding="utf-8") if p.is_file() else None
    p.write_text(build(data, master_tex, extras=load_extras(root, existing)), encoding="utf-8")
    return p

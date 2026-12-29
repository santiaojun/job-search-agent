"""Deterministic checks of engine output against the fact registry (no LLM involved)."""
from __future__ import annotations

import re

from job_agent.facts import FactRegistry, numbers_in, plain_of
from job_agent.models import Issue, ResumeContent, ValidationReport
from job_agent.render.latex import TemplateError, render_markup

# Technologies that must never appear in a bullet unless a cited fact (or verified skill) mentions them.
TECH_LEXICON = [
    "Kubernetes", "K8s", "Helm", "Kafka", "Spark", "Hadoop", "Airflow", "Snowflake", "Databricks", "BigQuery",
    "GCP", "Azure", "AWS", "Lambda", "DynamoDB", "S3", "ECS", "EKS", "Fargate", "Terraform", "Ansible", "Docker",
    "RabbitMQ", "Redis", "PostgreSQL", "MySQL", "MongoDB", "Cassandra", "Elasticsearch", "GraphQL", "gRPC",
    "React", "Angular", "AngularJS", "Vue", "Vue.js", "Svelte", "Next.js", "Node.js", "Django", "Flask", "FastAPI",
    "Spring Boot", "Spring Framework", "Rails", "Ruby", "Golang", "Rust", "Scala", "Kotlin", "Swift", "C#", ".NET",
    "PHP", "Java", "Python", "TypeScript", "JavaScript", "C++", "SQL", "PyTorch", "TensorFlow", "JAX", "Keras",
    "Scikit-learn", "LangChain", "LlamaIndex", "pgvector", "Pinecone", "OpenAI", "Gemini", "Claude", "Codex",
    "MCP", "RAG", "Jenkins", "GitHub Actions", "GitLab", "CircleCI", "Prometheus", "Grafana", "Datadog", "Splunk",
    "Linux", "Selenium", "Playwright", "Cypress", "Jest", "pytest", "JUnit", "Tableau", "Power BI",
]
_LEX = [(t, re.compile(r"(?<![\w.+#-])" + re.escape(t) + r"(?![\w+#]|\.\w)", re.I)) for t in TECH_LEXICON]
_YEARS = re.compile(r"\b\d+\+?\s*(?:years?|yrs?)\b", re.I)
_TEAM_CTX = re.compile(r"\b(?:[\w-]+-person team|team of \w+|in an? (?:\w+ )?team|as part of an? (?:\w+ )?team)\b",
                       re.I)
# Spelled-out quantities must be backed by the same word or its digit value in the cited facts.
NUMBER_WORDS = {
    "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "twenty": "20", "fifty": "50", "hundred": "100",
    "hundreds": "100", "thousand": "1000", "thousands": "1000", "million": "1000000", "millions": "1000000",
    "double": "2", "doubled": "2", "doubling": "2", "twice": "2", "twofold": "2",
    "triple": "3", "tripled": "3", "tripling": "3", "threefold": "3", "thrice": "3",
    "quadruple": "4", "quadrupled": "4", "fourfold": "4", "tenfold": "10",
}
# ---- metric association (CODEX_REVIEW_2 R2-11): a number must describe the same metric as in its source.
# Text is split into clauses; the content words of the bullet clause holding a number must overlap those of a
# source clause holding the same number ("latency by 20%" never supports "memory usage by 20%").
_CLAUSE_SPLIT = re.compile(r"[;:,()\[\]]|\.\s|\s(?:and|while|whereas|plus|with|versus|vs\.?)\s|\s[-–—]\s", re.I)
_METRIC_STOP = set("""a an the and or of in on at to for from by with without via per than then over under into onto
across about around approximately approx nearly almost roughly up down more less fewer most least total overall while
using use used reduced reduce reduces reducing reduction improved improve improves improving improvement increased
increase increases increasing decreased decrease decreasing cut cuts cutting achieved achieve achieving boosted boost
lowered lower raised raise grew grow growing saved save saving delivered deliver built build implemented implement
designed design developed develop created create added add enabled enable ran run running reached reach handled
handle handling supported support supporting processed process processing measured measure gave give giving
yielded yield resulting result results from within each every average avg peak only just also which that this these
those its their our his her new old end percent percentage times seconds second minutes minute hours hour days day
weeks week months month ms sec secs min mins hrs""".split())


def _stem(w: str) -> str:
    return w[:5]


def _metric_contexts(text: str, n: str) -> list[set[str]]:
    """Content-word sets of every clause of `text` that contains the number `n`."""
    out = []
    for clause in _CLAUSE_SPLIT.split(text or ""):
        if clause and n in numbers_in(clause):
            words = {_stem(w) for w in re.findall(r"[a-z][a-z0-9+#-]*", clause.lower())
                     if len(w) > 2 and w not in _METRIC_STOP}
            out.append(words)
    return out


def metric_mismatches(bullet: str, source: str, allowed: set[str]) -> list[str]:
    """Numbers in `bullet` whose metric words never co-occur with that number in `source`."""
    bad = []
    for n in numbers_in(bullet):
        if n not in allowed or re.fullmatch(r"(19|20)\d\d", n):
            continue
        src = _metric_contexts(source, n)
        if not src or any(not s for s in src):
            continue                                  # the source states the number without a metric: nothing to compare
        for words in _metric_contexts(bullet, n):
            if words and not any(words & s for s in src):
                bad.append(n)
                break
    return bad


_NUM_WORD_RE = re.compile(r"\b(" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + r")\b", re.I)


# Claim-bearing words (scope, leadership, impact) that a bullet may only use if the cited facts do.
CLAIM_WORDS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(led|lead|leading|leads)\b", re.I), r"\b(led|lead)"),
    (re.compile(r"\bmanag(e|ed|es|ing)\b", re.I), r"\bmanag"),
    (re.compile(r"\bmentor(ed|ing|s)?\b", re.I), r"\bmentor"),
    (re.compile(r"\bsupervis\w*", re.I), r"\bsupervis"),
    (re.compile(r"\bspearhead\w*", re.I), r"\bspearhead"),
    (re.compile(r"\bteam of\b", re.I), r"\bteam"),
    (re.compile(r"\bengineers\b", re.I), r"\bengineers\b"),
    (re.compile(r"\busers?\b", re.I), r"\buser"),
    (re.compile(r"\bcustomers?\b", re.I), r"\bcustomer"),
    (re.compile(r"\bclients?\b", re.I), r"\bclient"),
    (re.compile(r"\bin production\b|\bproduction (traffic|users|system|deployment)", re.I), r"\bproduction"),
    (re.compile(r"\brevenue\b", re.I), r"\brevenue"),
    (re.compile(r"\baward\w*", re.I), r"\baward"),
    (re.compile(r"\bpatent\w*", re.I), r"\bpatent"),
    (re.compile(r"\bpromot(ed|ion)\b", re.I), r"\bpromot"),
    (re.compile(r"\b(million|billion)s?\b", re.I), r"\b(million|billion)"),
]
# Generic acronyms that are not technology claims on their own.
GENERIC_ACRONYMS = {"API", "APIS", "UI", "UX", "AI", "ML", "LLM", "LLMS", "CI", "CD", "REST", "HTTP", "HTTPS",
                    "JSON", "URL", "URLS", "CRUD", "MVP", "QA", "E2E", "PR", "PRS", "I", "A"}
# Tech-shaped tokens: CamelCase (FastAPI, PyTorch), dotted (Next.js), digits (S3, K8s), ALLCAPS (gRPC handled too).
_TECH_SHAPE = re.compile(r"(?<![\w.])(?:[A-Za-z]+[A-Z][A-Za-z0-9]*|[A-Za-z]+\.(?:js|ts|py|io|net)|"
                         r"[A-Za-z]+[0-9]+[A-Za-z0-9]*|[A-Z]{2,8}s?)(?![\w])")
UNIT_SYNONYMS = {"percent": "%", "pct": "%", "milliseconds": "ms", "millisecond": "ms", "seconds": "s",
                 "second": "s", "sec": "s", "secs": "s", "times": "x", "hours": "h", "hour": "h", "hrs": "h",
                 "minutes": "min", "minute": "min", "mins": "min"}
_NUM_UNIT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(%|[A-Za-z]+)?")


def _unit_stem(u: str | None) -> str | None:
    if not u:
        return None
    u = UNIT_SYNONYMS.get(u.lower(), u.lower())
    if u in ("%", "ms", "s", "x", "h", "min", "k", "m"):
        return u
    u = re.sub(r"(ies|es|s|ed|ing)$", "", u)
    return u[:5] or None


def _num_units(text: str) -> set[tuple[str, str | None]]:
    out = set()
    for m in _NUM_UNIT.finditer(text.replace("*", "")):
        out.add((m.group(1).replace(",", ""), _unit_stem(m.group(2))))
    return out


def tech_terms(text: str) -> set[str]:
    return {t.lower() for t, rx in _LEX if rx.search(text)}


def validate_content(content: ResumeContent, reg: FactRegistry, expected_experience: list[str],
                     jd_text: str = "") -> ValidationReport:
    issues: list[Issue] = []
    err = lambda code, msg: issues.append(Issue(code=code, message=msg))  # noqa: E731

    verified_items = {i.lower() for i in reg.verified_skill_items()}
    verified_text_terms = set()
    for f in reg.usable():
        verified_text_terms |= tech_terms(plain_of(f)) | {i.lower() for i in f.items}

    # ---- skills: fixed categories in master order, items must be verified
    cats = reg.skill_categories()
    got = [s.category for s in content.skills]
    want = [c.text for c in cats]
    if got != want:
        err("SKILL_CATEGORIES", f"skill categories must be exactly {want} in order, got {got}")
    by_cat = {c.text: c for c in cats}
    for s in content.skills:
        allowed = {i.lower() for i in by_cat[s.category].items} if s.category in by_cat else set()
        for item in s.items:
            if item.lower() not in allowed:
                err("UNVERIFIED_SKILL", f"skill {item!r} is not a verified item of {s.category!r}")
        if len({i.lower() for i in s.items}) != len(s.items):
            err("DUPLICATE_SKILL", f"duplicate items in {s.category!r}")

    # ---- experience: every master entry kept, in order
    got_exp = [e.entry_id for e in content.experience]
    if got_exp != expected_experience:
        err("EXPERIENCE_ENTRIES", f"experience entries must be {expected_experience} in order, got {got_exp}")

    blocks = [(e.entry_id, e.bullets, None) for e in content.experience] + \
             [(p.project_id, p.bullets, p.stack) for p in content.projects]
    seen_projects = set()
    for p in content.projects:
        if p.project_id in seen_projects:
            err("DUPLICATE_PROJECT", p.project_id)
        seen_projects.add(p.project_id)

    for block_id, bullets, stack in blocks:
        block = reg.get(block_id)
        if block is None or not block.usable or block.kind not in ("experience", "project"):
            err("UNKNOWN_BLOCK", f"{block_id} is not a usable experience/project fact")
            continue
        if stack is not None:
            allowed = {i.lower() for i in block.items}
            for item in stack:
                if item.lower() not in allowed:
                    err("UNVERIFIED_STACK", f"{block_id}: stack item {item!r} not in verified stack")
        for b in bullets:
            cited = []
            for fid in b.fact_ids:
                f = reg.get(fid)
                if f is None:
                    err("UNKNOWN_FACT", f"{block_id}: fact {fid} does not exist")
                elif not f.usable:
                    err("UNVERIFIED_FACT", f"{block_id}: fact {fid} has status {f.status}")
                elif fid in getattr(reg, "disputed", {}):
                    err("DISPUTED_FACT", f"{block_id}: fact {fid} is on hold ({reg.disputed[fid][:80]})")
                elif f.id != block_id and f.parent != block_id:
                    err("FOREIGN_FACT", f"{block_id}: fact {fid} belongs to {f.parent or f.id}")
                else:
                    cited.append(f)
            if not cited:
                continue
            source_text = " ".join(plain_of(f) for f in cited + [block])
            allowed_nums = set(numbers_in(source_text)) | set(numbers_in(block.fields.get("dates", "")))
            for n in numbers_in(b.text):
                if n not in allowed_nums:
                    err("INVENTED_NUMBER", f"{block_id}: number {n!r} not present in cited facts")
            # a number must also keep its meaning: "20 ms" in a fact does not support "20 engineers"
            src_units = _num_units(source_text)
            src_low = source_text.lower()
            for n, u in _num_units(b.text):
                if u is None or n not in allowed_nums or (n, u) in src_units:
                    continue
                if not re.search(r"\b" + re.escape(u), src_low):
                    err("NUMBER_UNIT_MISMATCH", f"{block_id}: {n!r} is used with {u!r}, which the cited facts "
                        "never pair with it")
            plain = b.text.replace("*", "")
            for n in metric_mismatches(plain, source_text, allowed_nums):
                err("METRIC_MISMATCH", f"{block_id}: {n!r} describes a different metric than in the cited facts; keep "
                    "each number with the metric, scope and direction it has in its source")
            for rx, stem in CLAIM_WORDS:
                m = rx.search(plain)
                if m and not re.search(stem, source_text, re.I):
                    err("UNSUPPORTED_CLAIM", f"{block_id}: {m.group(0)!r} (scope/leadership/impact) is not stated "
                        "in the cited facts")
            # a team result must stay a team result: dropping "in a four-person team" turns it into a solo claim
            if any(_TEAM_CTX.search(plain_of(f)) for f in cited) and not re.search(r"\bteam\b", plain, re.I):
                err("TEAM_CONTEXT_DROPPED", f"{block_id}: the cited fact describes team work; keep the team "
                    "context (e.g. 'in a four-person team') so it does not read as a solo contribution")
            for tok in {m.group(0) for m in _TECH_SHAPE.finditer(plain)}:
                if tok.upper() in GENERIC_ACRONYMS or tok.lower() in src_low or \
                        tok.lower() in {i.lower() for i in block.items}:
                    continue
                err("UNSUPPORTED_TECH", f"{block_id}: {tok!r} looks like a technology/product name that the cited "
                    "facts do not mention")
            for w in {m.group(1).lower() for m in _NUM_WORD_RE.finditer(b.text)}:
                if not re.search(r"\b" + w + r"\b", source_text, re.I) and NUMBER_WORDS[w] not in allowed_nums:
                    err("INVENTED_NUMBER", f"{block_id}: quantity word {w!r} not supported by cited facts")
            if _YEARS.search(b.text) and not _YEARS.search(source_text):
                err("INVENTED_YEARS", f"{block_id}: years-of-experience claim not in cited facts")
            src_terms = tech_terms(source_text) | {i.lower() for i in block.items}
            for t in tech_terms(b.text) - src_terms:
                err("UNSUPPORTED_TECH", f"{block_id}: technology {t!r} not supported by cited facts")
            try:
                render_markup(b.text)
            except TemplateError as exc:
                err("BAD_MARKUP", f"{block_id}: {exc}")

    # ---- JD-only technologies must not leak anywhere
    if jd_text:
        jd_only = tech_terms(jd_text) - verified_items - verified_text_terms
        all_text = " ".join(b.text for _, bl, _ in blocks for b in bl)
        for t in jd_only & tech_terms(all_text):
            err("JD_ONLY_TECH", f"technology {t!r} appears only in the JD")
    return ValidationReport.from_issues(issues, bullets=sum(len(bl) for _, bl, _ in blocks),
                                        projects=len(content.projects))

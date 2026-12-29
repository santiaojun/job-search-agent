"""Trusted LaTeX layer: parse the master template into locked regions and editable slots,
escape untrusted text, and render a complete document in the master's own style.

Only the regions after the education section are regenerated (skills, experience bullets, projects).
The preamble, header and education are copied byte-for-byte from the master.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

SKILLS_HEADING = r"\section{Technical Skills}"
EXPERIENCE_HEADING = r"\section{Professional Experience}"
PROJECTS_HEADING = r"\section{Selected Projects}"
END_DOCUMENT = r"\end{document}"

FORBIDDEN_MACROS = re.compile(
    r"\\(input|include|write|immediate|catcode|openout|openin|read|directlua|luaexec|csname|def|edef|gdef|xdef|let"
    r"|newcommand|renewcommand|providecommand|usepackage|RequirePackage|special|pdfobj|ShellEscape|loop|expandafter)\b"
)


class TemplateError(ValueError):
    pass


# --------------------------------------------------------------- parsing
def read_group(s: str, i: int) -> tuple[str, int]:
    """s[i] must be '{'. Returns (inner text, index after closing brace). Honors backslash escapes."""
    if i >= len(s) or s[i] != "{":
        raise TemplateError(f"expected '{{' at {i}")
    depth, j = 0, i
    while j < len(s):
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return s[i + 1 : j], j + 1
        j += 1
    raise TemplateError("unbalanced braces")


def _skip_ws_comments(s: str, i: int) -> int:
    while i < len(s):
        if s[i].isspace():
            i += 1
        elif s[i] == "%":
            nl = s.find("\n", i)
            i = len(s) if nl < 0 else nl + 1
        else:
            break
    return i


def macro_calls(s: str, name: str, nargs: int) -> list[tuple[int, list[str]]]:
    """Find \\name{..}{..}... calls; returns (start offset, args)."""
    out = []
    for m in re.finditer(re.escape("\\" + name) + r"(?![A-Za-z])", s):
        j, args = m.end(), []
        for _ in range(nargs):
            j = _skip_ws_comments(s, j)
            arg, j = read_group(s, j)
            args.append(arg)
        out.append((m.start(), args))
    return out


def norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


_PLAIN_SUBS = [
    (r"\$\\times\$", "×"), (r"\$\|\$", "|"), (r"\\%", "%"), (r"\\&", "&"), (r"\\\$", "$"), (r"\\#", "#"),
    (r"\\_", "_"), (r"---", "—"), (r"--", "–"), (r"\\textbackslash\{\}", "\\"),
]


def latex_to_markup(latex: str) -> str:
    """Convert approved-master LaTeX bullet text to plain text with **bold** markup."""
    t = norm_ws(latex)
    t = re.sub(r"\\textbf\{([^{}]*)\}", r"**\1**", t)
    for a, b in _PLAIN_SUBS:
        t = re.sub(a, lambda _m, _b=b: _b, t)
    if "\\" in t or "{" in t or "}" in t:
        raise TemplateError(f"unsupported LaTeX in bullet: {t[:80]!r}")
    return t


def markup_to_plain(markup: str) -> str:
    return markup.replace("**", "")


def latex_to_plain(latex: str) -> str:
    return markup_to_plain(latex_to_markup(latex))


@dataclass
class SubEntry:
    args: list[str]                          # raw LaTeX macro arguments
    bullets_latex: list[str] = field(default_factory=list)


@dataclass
class ParsedTemplate:
    source: str
    preamble: str
    locked_prefix: str                       # everything up to (not incl.) the skills heading
    skills: list[tuple[str, list[str]]]      # (category LaTeX, items LaTeX)
    experience: list[SubEntry]
    projects: list[SubEntry]
    header_links: list[str]


def _entries(section: str, heading_macro: str, nargs: int) -> list[SubEntry]:
    calls = macro_calls(section, heading_macro, nargs)
    items = macro_calls(section, "resumeItem", 1)
    entries = []
    for k, (start, args) in enumerate(calls):
        end = calls[k + 1][0] if k + 1 < len(calls) else len(section)
        entries.append(SubEntry(args=[a.strip() for a in args],
                                bullets_latex=[norm_ws(a[0]) for (p, a) in items if start < p < end]))
    return entries


def parse_template(tex: str) -> ParsedTemplate:
    for marker in (r"\begin{document}", SKILLS_HEADING, EXPERIENCE_HEADING, PROJECTS_HEADING, END_DOCUMENT):
        if tex.count(marker) != 1:
            raise TemplateError(f"template must contain exactly one {marker}")
    i_doc, i_sk = tex.index(r"\begin{document}"), tex.index(SKILLS_HEADING)
    i_ex, i_pr, i_end = tex.index(EXPERIENCE_HEADING), tex.index(PROJECTS_HEADING), tex.index(END_DOCUMENT)
    if not (i_doc < i_sk < i_ex < i_pr < i_end):
        raise TemplateError("unexpected section order")
    skills_sec = tex[i_sk:i_ex]
    body_start = skills_sec.find("{\\small")
    if body_start < 0:
        raise TemplateError("skills block {\\small ...} not found")
    body, _ = read_group(skills_sec, body_start)
    skills = []
    for m in re.finditer(r"\\textbf\{((?:[^{}]|\\[&%])*?):\}\s*(.*?)(?=\\textbf\{|\Z)", body, re.S):
        items_raw = re.sub(r"\\\\\s*$", "", m.group(2).strip()).strip()
        skills.append((m.group(1).strip(), [norm_ws(x) for x in items_raw.split(",") if x.strip()]))
    if not skills:
        raise TemplateError("no skill categories parsed")
    locked = tex[:i_sk]
    return ParsedTemplate(
        source=tex,
        preamble=tex[:i_doc],
        locked_prefix=locked,
        skills=skills,
        experience=_entries(tex[i_ex:i_pr], "resumeSubheading", 4),
        projects=_entries(tex[i_pr:i_end], "resumeProjectHeading", 4),
        header_links=re.findall(r"\\href\{([^}]*)\}", locked[i_doc:]),   # skip \href{#2} in macro defs
    )


# -------------------------------------------------------------- escaping
_ESCAPES = {
    "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "$": r"\$", "&": r"\&", "#": r"\#",
    "^": r"\^{}", "_": r"\_", "%": r"\%", "~": r"\~{}", "<": r"\textless{}", ">": r"\textgreater{}",
    "×": r"$\times$", "–": "--", "—": "---", "|": r"$|$", "’": "'", "‘": "`", "“": "``", "”": "''",
}


def latex_escape(text: str) -> str:
    out = []
    for ch in text:
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ch == "\n" or ch == "\t":
            out.append(" ")
        elif 32 <= ord(ch) < 127:
            out.append(ch)
        else:
            raise TemplateError(f"unsupported character {ch!r} (U+{ord(ch):04X})")
    return "".join(out)


def render_markup(markup: str) -> str:
    """Render plain text with **bold** spans to safe LaTeX."""
    parts = markup.split("**")
    if len(parts) % 2 == 0:
        raise TemplateError("unbalanced ** bold markup")
    return "".join(latex_escape(p) if k % 2 == 0 else r"\textbf{" + latex_escape(p) + "}" for k, p in enumerate(parts)
                   if p or k % 2 == 0)


# -------------------------------------------------------------- rendering
@dataclass
class RenderSkill:
    category_latex: str
    items: list[str]          # plain


@dataclass
class RenderEntry:
    args_latex: list[str]     # 4 trusted macro args from the fact registry
    bullets_markup: list[str]


@dataclass
class RenderPlan:
    skills: list[RenderSkill]
    experience: list[RenderEntry]
    projects: list[RenderEntry]    # args: name, url, date, stack (stack already escaped/joined)


def _item(markup: str) -> str:
    return "\\resumeItem{\n  " + render_markup(markup) + "\n}\n"


def _items(bullets: list[str]) -> str:
    return "\\resumeItemListStart\n\n" + "\n".join(_item(b) for b in bullets) + "\n\\resumeItemListEnd\n"


def render_document(tpl: ParsedTemplate, plan: RenderPlan) -> str:
    out = [tpl.locked_prefix, SKILLS_HEADING, "\n\n{\\small\n\n"]
    lines = []
    for sk in plan.skills:
        lines.append("\\textbf{" + sk.category_latex + ":}\n" + ", ".join(latex_escape(i) for i in sk.items))
    out.append(" \\\\\n\n".join(lines) + "\n\n}\n\n")
    out.append("% =========================================\n%           PROFESSIONAL EXPERIENCE\n"
               "% =========================================\n\n")
    out.append(EXPERIENCE_HEADING + "\n\n\\resumeSubHeadingListStart\n\n")
    for e in plan.experience:
        out.append("\\resumeSubheading\n" + "".join(f"  {{{a}}}\n" for a in e.args_latex) + "\n")
        if e.bullets_markup:
            out.append(_items(e.bullets_markup) + "\n")
    out.append("\\resumeSubHeadingListEnd\n\n")
    out.append("% =========================================\n%              SELECTED PROJECTS\n"
               "% =========================================\n\n")
    out.append(PROJECTS_HEADING + "\n\n\\resumeSubHeadingListStart\n\n")
    for p in plan.projects:
        out.append("\\resumeProjectHeading\n" + "".join(f"  {{{a}}}\n" for a in p.args_latex) + "\n")
        out.append(_items(p.bullets_markup) + "\n")
    out.append("\\resumeSubHeadingListEnd\n\n" + END_DOCUMENT + "\n")
    doc = "".join(out)
    check_rendered(tpl, doc)
    return doc


def check_rendered(tpl: ParsedTemplate, doc: str) -> None:
    if not doc.startswith(tpl.locked_prefix):
        raise TemplateError("locked prefix (preamble/header/education) was modified")
    tail = doc[len(tpl.locked_prefix):]
    m = FORBIDDEN_MACROS.search(tail)
    if m:
        raise TemplateError(f"forbidden macro in generated region: {m.group(0)}")
    if doc.count(END_DOCUMENT) != 1 or doc.count(r"\begin{document}") != 1:
        raise TemplateError("document must have exactly one begin/end document")
    for a, b in (("\\resumeItemListStart", "\\resumeItemListEnd"),
                 ("\\resumeSubHeadingListStart", "\\resumeSubHeadingListEnd")):
        if doc.count(a) != doc.count(b):
            raise TemplateError(f"unbalanced {a}/{b}")
    depth = 0
    i = 0
    while i < len(tail):
        c = tail[i]
        if c == "\\":
            i += 2
            continue
        if c == "%":
            nl = tail.find("\n", i)
            i = len(tail) if nl < 0 else nl + 1
            continue
        depth += (c == "{") - (c == "}")
        if depth < 0:
            raise TemplateError("unbalanced braces in generated region")
        i += 1
    if depth != 0:
        raise TemplateError("unbalanced braces in generated region")

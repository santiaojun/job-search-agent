"""Mail message model and parsers (RFC 822 .eml files, Gmail API ``format=full`` payloads, JSON fixtures)."""
from __future__ import annotations

import base64
import email
import email.policy
import html
import json
import re
from dataclasses import dataclass, field
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from pathlib import Path

from job_agent.freshness import iso

MAX_BODY_CHARS = 60000


@dataclass
class MailMessage:
    message_id: str                      # Gmail message id (or Message-ID header for .eml fixtures)
    from_addr: str
    from_name: str
    to_addrs: list[str]
    subject: str
    received_at: str | None              # ISO UTC
    body: str
    thread_id: str = ""
    links: list[str] = field(default_factory=list)
    # (url, anchor text, text right after the link): job-alert emails put title / company / location there
    anchors: list[tuple[str, str, str]] = field(default_factory=list)

    @property
    def from_domain(self) -> str:
        return self.from_addr.rpartition("@")[2].lower()


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s)
    s = re.sub(r"(?i)<\s*(br|/p|/li|/h\d|/div|/tr)\b[^>]*>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"[ \t\r\f\v]+", " ", s).strip()


LINK_RX = re.compile(r"https?://[^\s<>\"')\]]+", re.I)


def _links(raw_html: str, text: str) -> list[str]:
    found = re.findall(r'href=["\'](https?://[^"\']+)', raw_html or "", re.I) + LINK_RX.findall(text or "")
    out, seen = [], set()
    for u in found:
        u = u.rstrip(".,;")
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out[:50]


ANCHOR_RX = re.compile(r"<a\b[^>]*?href=[\"'](https?://[^\"']+)[\"'][^>]*>(.*?)</a>", re.I | re.S)


def _anchors(raw_html: str) -> list[tuple[str, str, str]]:
    out = []
    for m in ANCHOR_RX.finditer(raw_html or ""):
        text = html_to_text(m.group(2))[:200]
        after = html_to_text((raw_html or "")[m.end():m.end() + 1500])[:300]
        out.append((html.unescape(m.group(1)), text, after))
        if len(out) >= 150:
            break
    return out


def from_eml(raw: bytes, message_id: str | None = None) -> MailMessage:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    texts, htmls = [], []
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except (LookupError, ValueError):
            continue
        if ctype == "text/plain":
            texts.append(content)
        elif ctype == "text/html":
            htmls.append(content)
    raw_html = "\n".join(htmls)
    body = "\n".join(texts) or html_to_text(raw_html)
    name, addr = parseaddr(str(msg.get("From", "")))
    try:
        received = iso(parsedate_to_datetime(str(msg.get("Date"))).isoformat()) if msg.get("Date") else None
    except (TypeError, ValueError):
        received = None
    mid = message_id or str(msg.get("Message-ID", "")).strip("<> ") or ""
    return MailMessage(mid, addr.lower(), name, [a.lower() for _, a in getaddresses([str(msg.get("To", ""))]) if a],
                       str(msg.get("Subject", "")), received, body[:MAX_BODY_CHARS],
                       links=_links(raw_html, body), anchors=_anchors(raw_html))


def from_gmail(payload: dict) -> MailMessage:
    """A Gmail API users.messages.get (format=full) resource."""
    headers = {h["name"].lower(): h["value"] for h in (payload.get("payload") or {}).get("headers", [])}
    texts, htmls = [], []

    def walk(p):
        mt = p.get("mimeType", "")
        data = (p.get("body") or {}).get("data")
        if data and not (p.get("filename") or ""):
            txt = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
            (texts if mt == "text/plain" else htmls if mt == "text/html" else []).append(txt)
        for c in p.get("parts") or []:
            walk(c)
    walk(payload.get("payload") or {})
    raw_html = "\n".join(htmls)
    body = "\n".join(texts) or html_to_text(raw_html)
    name, addr = parseaddr(headers.get("from", ""))
    ms = payload.get("internalDate")
    received = iso(int(ms)) if ms and str(ms).isdigit() else None
    return MailMessage(payload.get("id", ""), addr.lower(), name,
                       [a.lower() for _, a in getaddresses([headers.get("to", "")]) if a],
                       headers.get("subject", ""), received, body[:MAX_BODY_CHARS], payload.get("threadId", ""),
                       _links(raw_html, body), _anchors(raw_html))


def from_fixture(d: dict) -> MailMessage:
    """Synthetic JSON fixture: {id, from, to, subject, date, body, [html]}."""
    name, addr = parseaddr(d.get("from", ""))
    body = d.get("body") or html_to_text(d.get("html", ""))
    return MailMessage(d["id"], addr.lower(), name, [a.lower() for _, a in getaddresses([d.get("to", "")]) if a],
                       d.get("subject", ""), iso(d.get("date")), body[:MAX_BODY_CHARS], d.get("thread_id", ""),
                       _links(d.get("html", ""), body), _anchors(d.get("html", "")))


def load_fixture_dir(path: Path) -> list[MailMessage]:
    out = []
    for p in sorted(path.iterdir()):
        if p.suffix == ".json":
            data = json.loads(p.read_text(encoding="utf-8"))
            out += [from_fixture(d) for d in (data if isinstance(data, list) else [data])]
        elif p.suffix == ".eml":
            out.append(from_eml(p.read_bytes(), message_id=p.stem))
    return out

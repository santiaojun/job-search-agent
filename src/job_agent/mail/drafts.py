"""Gmail DRAFTS for startup outreach. Creating and updating drafts only: this module never sends.

``gmail.compose`` (the only Gmail scope that can write drafts) would technically permit sending, so:
- ``DraftClient`` has no send method;
- its transport refuses any request whose path ends in ``/send`` (drafts.send, messages.send), raising
  ``SendForbidden`` before anything leaves the machine;
- the attachment is re-hashed right before it is attached and must match the validated resume's SHA-256.
The user opens each draft in Gmail, may edit anything, and clicks Send personally.
"""
from __future__ import annotations

import base64
import hashlib
import json
import urllib.parse
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path

from job_agent.mail.gmail import API, GmailClient, MailAuthError, Transport, urllib_transport

DRAFT_LINK = "https://mail.google.com/mail/u/0/#drafts?compose={message_id}"


class SendForbidden(RuntimeError):
    """The outreach integration never sends email."""


def no_send(transport: Transport) -> Transport:
    def guarded(method: str, url: str, headers: dict, body: bytes | None):
        path = urllib.parse.urlsplit(url).path.rstrip("/")
        if path.endswith("/send"):
            raise SendForbidden("sending is never done by the tool: open the draft in Gmail and click Send yourself")
        return transport(method, url, headers, body)
    return guarded


def body_hash(text: str) -> str:
    return hashlib.sha256(" ".join((text or "").split()).encode("utf-8")).hexdigest()


def build_mime(to: str, subject: str, body: str, attachment: Path | None, attachment_sha256: str | None,
               outreach_id: str, attachment_name: str | None = None) -> bytes:
    """One message with exactly one PDF attachment: the resume's own bytes (re-hashed here), sent under
    ``attachment_name`` (the external name, e.g. First_Last_Resume.pdf); the file on disk keeps its name."""
    m = EmailMessage()
    m["To"], m["Subject"] = to, subject
    m["X-JA-Outreach-Id"] = outreach_id           # lets reconciliation tie the sent message to its record
    m.set_content(body)
    if attachment is not None:
        data = Path(attachment).read_bytes()
        if not attachment_sha256 or hashlib.sha256(data).hexdigest() != attachment_sha256:
            raise ValueError("attachment changed on disk since validation (or has no approved hash); not attached")
        if not data.startswith(b"%PDF-"):
            raise ValueError("the resume file is not a PDF; not attached")
        m.add_attachment(data, maintype="application", subtype="pdf",
                         filename=attachment_name or Path(attachment).name)
    return bytes(m)


def parse_raw(raw_b64: str) -> dict:
    msg = message_from_bytes(base64.urlsafe_b64decode(raw_b64 + "=" * (-len(raw_b64) % 4)), policy=policy.default)
    body = msg.get_body(preferencelist=("plain",))
    atts = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True) or b""
        atts.append({"filename": part.get_filename(), "sha256": hashlib.sha256(payload).hexdigest(),
                     "bytes": len(payload)})
    return {"to": str(msg.get("To") or ""), "subject": str(msg.get("Subject") or ""),
            "body": body.get_content() if body is not None else "", "attachments": atts,
            "outreach_id": str(msg.get("X-JA-Outreach-Id") or "")}


class DraftClient(GmailClient):
    def __init__(self, secrets_dir: Path, transport: Transport | None = None, **kw):
        super().__init__(secrets_dir, "drafts", no_send(transport or urllib_transport), **kw)

    def _call(self, method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
        st, raw = self.transport(method, url, {"Authorization": f"Bearer {self._access()}",
                                               "Content-Type": "application/json"},
                                 json.dumps(payload).encode() if payload is not None else None)
        if st in (401, 403):
            raise MailAuthError(f"Gmail refused the request (HTTP {st}); re-authorize drafts")
        return st, (json.loads(raw) if raw else {})

    def create(self, raw: bytes) -> dict:
        st, d = self._call("POST", f"{API}/drafts", {"message": {"raw": base64.urlsafe_b64encode(raw).decode()}})
        if st != 200:
            raise RuntimeError(f"draft create failed HTTP {st}")
        msg = d.get("message") or {}
        return {"draft_id": d.get("id"), "message_id": msg.get("id"), "thread_id": msg.get("threadId"),
                "link": DRAFT_LINK.format(message_id=msg.get("id") or "")}

    def get(self, draft_id: str) -> dict | None:
        """The draft as it is in Gmail now (the user may have edited it), or None when it no longer exists
        (sent or deleted - reconciliation decides which)."""
        st, d = self._call("GET", f"{API}/drafts/{urllib.parse.quote(draft_id)}?format=raw")
        if st == 404:
            return None
        if st != 200:
            raise RuntimeError(f"draft read failed HTTP {st}")
        msg = d.get("message") or {}
        out = parse_raw(msg.get("raw") or "")
        out.update(message_id=msg.get("id"), thread_id=msg.get("threadId"))
        return out

    def update(self, draft_id: str, raw: bytes) -> dict:
        st, d = self._call("PUT", f"{API}/drafts/{urllib.parse.quote(draft_id)}",
                           {"id": draft_id, "message": {"raw": base64.urlsafe_b64encode(raw).decode()}})
        if st != 200:
            raise RuntimeError(f"draft update failed HTTP {st}")
        msg = d.get("message") or {}
        return {"draft_id": d.get("id"), "message_id": msg.get("id"), "thread_id": msg.get("threadId"),
                "link": DRAFT_LINK.format(message_id=msg.get("id") or "")}

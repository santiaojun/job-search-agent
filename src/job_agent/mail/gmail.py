"""Gmail API access with minimal scopes (stdlib HTTP; no extra dependencies). NOT used until authorized.

- Reading uses only ``gmail.readonly``; sending uses only ``gmail.send``, with a separate token file, so read
  monitoring never carries permission to send.
- Authorization is the installed-app OAuth flow with PKCE on a 127.0.0.1 loopback port, started by the user
  (`mail-auth --purpose read|send`). The client secret and tokens live in ``profile/secrets/`` (gitignored).
  Tokens are never printed or logged.
- Before reading, the authorized identity (users/me/profile) must equal ``mail.account``; otherwise stop.
- The mailbox query is narrowed to job-application mail; messages are only read, never modified.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from typing import Callable

from job_agent.mail.message import MailMessage, from_gmail

SCOPES = {"read": "https://www.googleapis.com/auth/gmail.readonly",
          "send": "https://www.googleapis.com/auth/gmail.send",
          # outreach drafts (mail/drafts.py). Google offers no drafts-only scope: gmail.compose would also allow
          # sending, so the drafts client has no send method and its transport refuses every send endpoint.
          "drafts": "https://www.googleapis.com/auth/gmail.compose"}
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
ALLOWED_HOSTS = {"accounts.google.com", "oauth2.googleapis.com", "gmail.googleapis.com"}
JOB_QUERY = ("(application OR applying OR applied OR assessment OR interview OR hackerrank OR codesignal OR codility "
             "OR hirevue OR karat OR \"coding challenge\" OR \"take-home\" OR 笔试 OR 面试)")

Transport = Callable[[str, str, dict, bytes | None], tuple[int, bytes]]


class MailAuthError(RuntimeError):
    """Missing/expired/invalid authorization or wrong account: visible failure, never 'no new mail'."""


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
    host = urllib.parse.urlsplit(url).hostname or ""
    if host not in ALLOWED_HOSTS:
        raise MailAuthError(f"host not allowed: {host}")
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read(5 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        return e.code, e.read(65536)


TESTING_REFRESH_TTL_S = 7 * 24 * 3600         # Google: "Testing" consent screen -> refresh tokens live 7 days
WARN_BEFORE_S = 24 * 3600


def token_status(secrets_dir: Path, purpose: str, *, testing: bool, now: float | None = None) -> dict:
    """Whether a stored authorization still works, without contacting Google and without exposing the token:
    missing / ok / expiring (within a day) / expired (7 days in Testing mode) / failed (last refresh refused)."""
    now = time.time() if now is None else now
    p = token_path(secrets_dir, purpose)
    if not p.is_file():
        return {"purpose": purpose, "state": "missing", "message": f"not authorized ({purpose})"}
    try:
        t = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"purpose": purpose, "state": "failed", "message": "token file unreadable: re-authorize"}
    if t.get("refresh_failed_at"):
        return {"purpose": purpose, "state": "failed", "message": "Google refused the last token refresh: re-authorize"}
    if not t.get("refresh_token"):
        return {"purpose": purpose, "state": "failed", "message": "no refresh token stored: re-authorize"}
    at = t.get("authorized_at") or p.stat().st_mtime
    out = {"purpose": purpose, "authorized_at": at}
    if testing:
        exp = at + TESTING_REFRESH_TTL_S
        out["expires_at"] = exp
        if now >= exp:
            return {**out, "state": "expired", "message": "expired (7-day Testing limit): re-authorize"}
        if now >= exp - WARN_BEFORE_S:
            return {**out, "state": "expiring", "message": f"expires in {int((exp - now) // 3600)} h: re-authorize soon"}
    return {**out, "state": "ok", "message": "authorized"}


def token_path(secrets_dir: Path, purpose: str) -> Path:
    if purpose not in SCOPES:
        raise ValueError("purpose must be read, send or drafts")
    return secrets_dir / f"gmail_{purpose}_token.json"


class GmailClient:
    def __init__(self, secrets_dir: Path, purpose: str, transport: Transport | None = None,
                 clock: Callable[[], float] = time.time):
        self.secrets_dir, self.purpose = secrets_dir, purpose
        self.transport = transport or urllib_transport
        self.clock = clock
        self.path = token_path(secrets_dir, purpose)
        if not self.path.is_file():
            raise MailAuthError(f"not authorized for {purpose}: run `mail-auth --purpose {purpose}` first")
        self.token = json.loads(self.path.read_text(encoding="utf-8"))
        if self.token.get("scope") and SCOPES[purpose] not in self.token["scope"].split():
            raise MailAuthError(f"token does not carry the {purpose} scope")

    # ---- token handling
    def _client(self) -> dict:
        p = self.secrets_dir / "gmail_client_secret.json"
        if not p.is_file():
            raise MailAuthError("OAuth client secret missing (profile/secrets/gmail_client_secret.json)")
        d = json.loads(p.read_text(encoding="utf-8"))
        return d.get("installed") or d.get("web") or d

    def _access(self) -> str:
        if self.token.get("access_token") and self.token.get("expires_at", 0) > self.clock() + 60:
            return self.token["access_token"]
        if not self.token.get("refresh_token"):
            raise MailAuthError("authorization expired; run `mail-auth` again")
        c = self._client()
        body = urllib.parse.urlencode({"client_id": c["client_id"], "client_secret": c.get("client_secret", ""),
                                       "refresh_token": self.token["refresh_token"],
                                       "grant_type": "refresh_token"}).encode()
        st, raw = self.transport("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, body)
        if st != 200:
            self.token["refresh_failed_at"] = self.clock()            # shown as "re-authorize" in the dashboard
            _write_secret(self.path, self.token)
            raise MailAuthError(f"token refresh failed (HTTP {st}); run `mail-auth` again")
        self.token.pop("refresh_failed_at", None)
        d = json.loads(raw)
        self.token.update(access_token=d["access_token"], expires_at=self.clock() + int(d.get("expires_in", 3600)))
        _write_secret(self.path, self.token)
        return self.token["access_token"]

    def _get(self, url: str) -> dict:
        st, raw = self.transport("GET", url, {"Authorization": f"Bearer {self._access()}"}, None)
        if st in (401, 403):
            raise MailAuthError(f"Gmail refused the request (HTTP {st}); re-authorize")
        if st != 200:
            raise MailAuthError(f"Gmail API error HTTP {st}")
        return json.loads(raw)

    # ---- read (gmail.readonly)
    def identity(self) -> str:
        return (self._get(f"{API}/profile").get("emailAddress") or "").lower()

    def list_ids(self, query: str, max_results: int = 200) -> list[str]:
        ids, page = [], None
        while len(ids) < max_results:
            q = {"q": query, "maxResults": min(100, max_results - len(ids))}
            if page:
                q["pageToken"] = page
            d = self._get(f"{API}/messages?{urllib.parse.urlencode(q)}")
            ids += [m["id"] for m in d.get("messages", [])]
            page = d.get("nextPageToken")
            if not page:
                break
        return ids

    def thread_messages(self, thread_id: str) -> list[dict]:
        """Messages of one thread (read-only): labels, time, and the parsed message (to, subject, body,
        attachment hashes) - used to reconcile what the user actually sent and to detect replies."""
        from datetime import datetime, timezone
        from job_agent.mail.drafts import parse_raw
        t = self._get(f"{API}/threads/{urllib.parse.quote(thread_id)}?format=minimal")
        out = []
        for m in t.get("messages", []):
            full = self._get(f"{API}/messages/{urllib.parse.quote(m['id'])}?format=raw")
            ts = int(full.get("internalDate") or 0) / 1000
            out.append({"id": m["id"], "labelIds": full.get("labelIds") or [],
                        "internal_date": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "parsed": parse_raw(full.get("raw") or "")})
        return out

    def get(self, message_id: str) -> MailMessage:
        return from_gmail(self._get(f"{API}/messages/{urllib.parse.quote(message_id)}?format=full"))

    # ---- send (gmail.send), only to the user's own address (checked by notify.deliver)
    def send(self, to: str, subject: str, body: str) -> str:
        if self.purpose != "send":
            raise MailAuthError("this client is read-only")
        m = EmailMessage()
        m["To"], m["Subject"] = to, subject
        m.set_content(body)
        raw = base64.urlsafe_b64encode(bytes(m)).decode()
        st, resp = self.transport("POST", f"{API}/messages/send", {"Authorization": f"Bearer {self._access()}",
                                                                   "Content-Type": "application/json"},
                                  json.dumps({"raw": raw}).encode())
        if st != 200:
            raise RuntimeError(f"send failed HTTP {st}")
        return json.loads(resp).get("id", "")


def _write_secret(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # a unique temporary name per write (concurrent refreshes never share one), readable by the owner only
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data))
    os.replace(tmp, path)


def authorize(secrets_dir: Path, purpose: str, open_browser: Callable[[str], object] | None = None,
              transport: Transport | None = None, timeout_s: int = 300) -> str:
    """Installed-app OAuth (PKCE, loopback). Interactive: the user signs in and consents in their browser.
    Returns the authorized account address (also stored with the token)."""
    import http.server
    import threading
    import webbrowser
    transport = transport or urllib_transport
    cs = secrets_dir / "gmail_client_secret.json"
    if not cs.is_file():
        raise MailAuthError("put your OAuth client (Desktop app) JSON at profile/secrets/gmail_client_secret.json")
    c = json.loads(cs.read_text(encoding="utf-8"))
    c = c.get("installed") or c
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(16)
    got: dict = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):                              # noqa: N802
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
            if q.get("state") == state:
                got.update(q)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Authorization received. You can close this tab.")

        def log_message(self, *a):                     # never log the code
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    redirect = f"http://127.0.0.1:{srv.server_port}/"
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPES[purpose],
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state, "access_type": "offline",
        "prompt": "consent"})
    t = threading.Thread(target=srv.handle_request, daemon=True)
    t.start()
    (open_browser or webbrowser.open)(url)
    t.join(timeout_s)
    srv.server_close()
    if "code" not in got:
        raise MailAuthError("no authorization code received (cancelled or timed out)")
    body = urllib.parse.urlencode({"client_id": c["client_id"], "client_secret": c.get("client_secret", ""),
                                   "code": got["code"], "code_verifier": verifier, "redirect_uri": redirect,
                                   "grant_type": "authorization_code"}).encode()
    st, raw = transport("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, body)
    if st != 200:
        raise MailAuthError(f"token exchange failed (HTTP {st})")
    d = json.loads(raw)
    tok = {"access_token": d["access_token"], "refresh_token": d.get("refresh_token"),
           "expires_at": time.time() + int(d.get("expires_in", 3600)), "scope": d.get("scope", SCOPES[purpose]),
           "authorized_at": time.time()}
    _write_secret(token_path(secrets_dir, purpose), tok)
    if purpose == "read":
        return GmailClient(secrets_dir, "read", transport).identity()
    return ""


def fetch_job_mail(client: GmailClient, expected_account: str, lookback_days: int,
                   max_results: int = 200) -> list[MailMessage]:
    who = client.identity()
    if not expected_account or who != expected_account.lower():
        raise MailAuthError("authorized Gmail account does not match mail.account; stopped (no mail read)")
    ids = client.list_ids(f"newer_than:{lookback_days}d {JOB_QUERY}", max_results)
    return [client.get(i) for i in ids]

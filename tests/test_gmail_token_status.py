"""Token-expiration detection (no Google calls, no token values shown) and the dashboard reminder."""
from __future__ import annotations

import json
import time

import pytest

from job_agent.mail import gmail as G

DAY = 24 * 3600


def _tok(d, purpose, **kw):
    d.mkdir(parents=True, exist_ok=True)
    G.token_path(d, purpose).write_text(json.dumps({"access_token": "a", "refresh_token": "r", **kw}),
                                        encoding="utf-8")


def test_missing_ok_expiring_expired_in_testing_mode(tmp_path):
    now = 1_000_000_000.0
    assert G.token_status(tmp_path, "drafts", testing=True, now=now)["state"] == "missing"
    _tok(tmp_path, "drafts", authorized_at=now - 2 * DAY)
    assert G.token_status(tmp_path, "drafts", testing=True, now=now)["state"] == "ok"
    _tok(tmp_path, "drafts", authorized_at=now - 6.5 * DAY)
    s = G.token_status(tmp_path, "drafts", testing=True, now=now)
    assert s["state"] == "expiring" and "re-authorize" in s["message"]
    _tok(tmp_path, "drafts", authorized_at=now - 8 * DAY)
    assert G.token_status(tmp_path, "drafts", testing=True, now=now)["state"] == "expired"
    assert G.token_status(tmp_path, "drafts", testing=False, now=now)["state"] == "ok"      # production: no 7 days


def test_refused_refresh_is_remembered_and_cleared(tmp_path):
    _tok(tmp_path, "read", authorized_at=time.time(), expires_at=0)
    c = G.GmailClient(tmp_path, "read", transport=lambda *a: (400, b'{"error":"invalid_grant"}'))
    (tmp_path / "gmail_client_secret.json").write_text(json.dumps({"installed": {"client_id": "x"}}),
                                                       encoding="utf-8")
    with pytest.raises(G.MailAuthError):
        c._access()
    assert G.token_status(tmp_path, "read", testing=True)["state"] == "failed"
    ok = G.GmailClient(tmp_path, "read", transport=lambda *a: (200, b'{"access_token":"n","expires_in":3600}'))
    ok._access()
    assert G.token_status(tmp_path, "read", testing=True)["state"] == "ok"


def test_status_never_contains_token_values(tmp_path):
    _tok(tmp_path, "drafts", authorized_at=time.time())
    s = json.dumps(G.token_status(tmp_path, "drafts", testing=True))
    assert '"access_token"' not in s and '"refresh_token"' not in s


def test_dashboard_shows_reauthorization_reminder(synthetic_cfg):
    from fastapi.testclient import TestClient

    from job_agent.dashboard.app import create_app
    from job_agent.db import Repo
    cfg = synthetic_cfg.model_copy(update={"mail": synthetic_cfg.mail.model_copy(
        update={"drafts_enabled": True, "oauth_testing": True})})
    d = cfg.path(cfg.mail.secrets_dir)
    c = TestClient(create_app(cfg, Repo(cfg.path(cfg.paths.db)), "t", lambda *a: None), base_url="http://127.0.0.1")
    c.get("/login?token=t")
    assert "Gmail drafts: not authorized" in c.get("/").text and "mail-auth --purpose drafts" in c.get("/").text
    _tok(d, "drafts", authorized_at=time.time() - 8 * DAY)
    assert "expired (7-day Testing limit)" in c.get("/outreach").text
    _tok(d, "drafts", authorized_at=time.time())
    assert "Gmail drafts:" not in c.get("/").text

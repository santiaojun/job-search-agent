"""Dashboard: localhost only, access token, CSRF, no send route, pages render from the DB, edits validated."""
import re

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import job_agent.cli  # noqa: E402,F401
from job_agent.dashboard.app import create_app  # noqa: E402
from job_agent.dashboard.fixtures import seed  # noqa: E402
from job_agent.db import Repo  # noqa: E402

TOKEN = "t0k3n"


@pytest.fixture
def client(synthetic_cfg, tmp_path):
    synthetic_cfg.candidate.available_from = "2027-05"
    repo = Repo(tmp_path / "dash.sqlite3")
    seed(repo, tmp_path / "fx", synthetic_cfg.candidate.available_from)
    launched = []
    app = create_app(synthetic_cfg, repo, TOKEN, launcher=lambda cfg, ids, tabs: launched.append((ids, tabs)))
    c = TestClient(app, base_url="http://127.0.0.1:8765")
    c.launched, c.repo = launched, repo
    return c


def _login(c):
    r = c.get(f"/login?token={TOKEN}", follow_redirects=False)
    assert r.status_code == 303
    return c


def _csrf(html):
    return re.search(r'name="csrf" value="([0-9a-f]+)"', html).group(1)


def test_requires_the_launch_token(client):
    assert client.get("/").status_code == 401
    assert client.get("/login?token=wrong").status_code == 401
    assert _login(client).get("/").status_code == 200


def test_refuses_non_local_host_headers(client):
    _login(client)
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400


def test_post_without_csrf_or_cross_site_is_refused(client):
    _login(client)
    assert client.post("/outreach/export", data={"day": "2026-12-15"}).status_code == 403
    html = client.get("/outreach").text
    r = client.post("/outreach/export", data={"csrf": _csrf(html), "day": "2026-12-15"},
                    headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_all_pages_render(client):
    _login(client)
    for p in ("/", "/applications", "/outreach", "/outreach?view=table", "/inbox", "/resumes", "/resumes?dryrun=1",
              "/memory", "/analytics", "/settings"):
        r = client.get(p)
        assert r.status_code == 200, p
        assert "Send</button>" not in r.text and "/send" not in r.text


def test_outreach_page_shows_categories_unknowns_and_no_opening(client):
    _login(client)
    html = client.get("/outreach").text
    for s in ("Orbit Agents", "ACTIVE_HIRING", "HIRING_SIGNALS", "EXPLORATORY_OUTREACH", "No public opening found",
              "Unknown", "May 2027", "verified"):
        assert s in html, s
    assert "Nameless Robotics" in html and "Gmail drafts wait for your authorization" in html          # research candidate, no contact
    f = client.get("/outreach?category=EXPLORATORY_OUTREACH").text
    assert "Quiet Systems" in f and "Orbit Agents" not in f


def test_edit_is_validated_and_audited(client):
    _login(client)
    html = client.get("/outreach").text
    rec = client.repo.conn.execute("SELECT id, version, body FROM outreach WHERE category='EXPLORATORY_OUTREACH'"
                                   ).fetchone()
    bad = rec["body"].replace("May 2027", "June 2027")
    r = client.post(f"/outreach/{rec['id']}/save", data={"csrf": _csrf(html), "version": rec["version"],
                                                         "subject": "Hi", "body": bad}, follow_redirects=False)
    assert r.status_code == 303 and "not+saved" in r.headers["location"].replace("%20", "+")
    r = client.post(f"/outreach/{rec['id']}/save", data={"csrf": _csrf(html), "version": rec["version"],
                                                         "subject": "Hello", "body": rec["body"] + "\nThanks."},
                    follow_redirects=False)
    assert "saved" in r.headers["location"]
    assert client.repo.conn.execute("SELECT COUNT(*) FROM audit_log WHERE action='outreach_edit'").fetchone()[0] == 1


def test_review_tabs_launch_is_explicit_and_capped(client):
    _login(client)
    html = client.get("/applications").text
    from p2util import add_queue_rows
    a, b, stale = "a" * 16, "b" * 16, "c" * 16
    add_queue_rows(client.repo, [a, b])
    add_queue_rows(client.repo, [stale], hours=30)
    r = client.post("/applications/review-tabs", data={"csrf": _csrf(html), "job_id": [a, b, stale, "zz"], "tabs": "9"},
                    follow_redirects=False)
    assert client.launched == [([a, b], 5)]                  # capped at 5 tabs; stale and unknown ids not opened
    assert "2+skipped+(not+fresh)" in r.headers["location"]
    r = client.post("/applications/review-tabs", data={"csrf": _csrf(html), "one": stale}, follow_redirects=False)
    assert "older+than+24h" in r.headers["location"] and len(client.launched) == 1


def test_resume_preview_serves_only_validated_hash_matching_files(client):
    _login(client)
    sha = client.repo.conn.execute("SELECT pdf_hash FROM artifacts").fetchone()[0]
    assert client.get(f"/resume-file/{sha}").headers["content-type"] == "application/pdf"
    assert client.get("/resume-file/" + "0" * 64).status_code == 404


def test_markdown_export_from_dashboard(client, synthetic_cfg):
    _login(client)
    html = client.get("/outreach").text
    client.post("/outreach/export", data={"csrf": _csrf(html), "day": "2026-12-15"})
    assert (synthetic_cfg.root / "startup_outreach" / "daily_reports" / "2026-12-15.md").is_file()


def test_server_binds_localhost_only():
    import inspect
    from job_agent.dashboard import app as A
    src = inspect.getsource(A.serve)
    assert 'host="127.0.0.1"' in src and "0.0.0.0" not in src


def test_discovery_diagnostics_page(client):
    _login(client)
    r = client.get("/discovery?days=7")
    assert r.status_code == 200
    for text in ("Discovery diagnostics", "By country", "Failed or blocked sources", "graduate / 2027 programmes"):
        assert text in r.text
    assert client.get("/discovery?days=99").status_code == 200      # unknown window falls back to 7 days

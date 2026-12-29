"""Same-origin check for dashboard POSTs: what real Edge/Chrome send must pass, everything cross-origin must not.
Regression: `Referrer-Policy: no-referrer` made Chromium send `Origin: null`, so every Review click was refused."""
import re

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import job_agent.cli  # noqa: E402,F401
from job_agent.dashboard.app import create_app  # noqa: E402
from job_agent.dashboard.fixtures import seed  # noqa: E402
from job_agent.db import Repo  # noqa: E402

TOKEN = "t0k3n"
OWN = "http://127.0.0.1:8765"


@pytest.fixture
def c(synthetic_cfg, tmp_path):
    synthetic_cfg.candidate.available_from = "2027-05"
    repo = Repo(tmp_path / "dash.sqlite3")
    seed(repo, tmp_path / "fx", synthetic_cfg.candidate.available_from)
    launched = []
    app = create_app(synthetic_cfg, repo, TOKEN, launcher=lambda cfg, ids, tabs: launched.append((ids, tabs)))
    cl = TestClient(app, base_url=OWN)
    cl.launched = launched
    from p2util import add_queue_rows
    add_queue_rows(repo, ["0123456789abcdef", "fedcba9876543210"])
    assert cl.get(f"/login?token={TOKEN}", follow_redirects=False).status_code == 303
    return cl


def _form(c):
    html = c.get("/applications").text
    csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', html).group(1)
    return csrf, ["0123456789abcdef", "fedcba9876543210"]


def _post(c, data, headers):
    return c.post("/applications/review-tabs", data=data, headers=headers, follow_redirects=False)


def test_pages_use_a_same_origin_referrer_policy(c):
    assert c.get("/applications").headers["referrer-policy"] == "same-origin"


@pytest.mark.parametrize("headers", [
    {"origin": OWN, "referer": OWN + "/applications", "sec-fetch-site": "same-origin"},   # Edge/Chrome after the fix
    {"origin": "null", "sec-fetch-site": "same-origin"},          # a tab still open from before the fix (exact repro)
    {"referer": OWN + "/applications"},                             # no Origin, same-origin Referer
])
def test_row_and_batch_review_from_the_dashboard_launch(c, headers):
    csrf, ids = _form(c)
    r = _post(c, {"csrf": csrf, "one": ids[0], "tabs": "5"}, headers)
    assert r.status_code == 303 and "review-tabs+started+for+1" in r.headers["location"]
    r = _post(c, {"csrf": csrf, "job_id": ids[:2], "tabs": "3"}, headers)
    assert r.status_code == 303 and "started+for+2" in r.headers["location"]
    assert c.launched == [([ids[0]], 5), (ids[:2], 3)]


@pytest.mark.parametrize("headers", [
    {"origin": "https://evil.example", "sec-fetch-site": "cross-site"},
    {"origin": "https://evil.example"},                                 # no fetch metadata (old browser)
    {"origin": "http://127.0.0.1:9999", "sec-fetch-site": "same-site"},  # another local port = another origin
    {"origin": "http://127.0.0.1:9999"},
    {"origin": "http://localhost:8765"},                                # different host spelling = different origin
    {"origin": "null"},                                                 # opaque origin without same-origin metadata
    {"origin": "null", "sec-fetch-site": "cross-site"},                 # e.g. a sandboxed iframe elsewhere
    {"referer": "http://127.0.0.1:9999/x"},
    {"referer": "http://127.0.0.1:8765.evil.example/"},
    {"sec-fetch-site": "same-site"},
])
def test_cross_origin_review_is_refused_and_nothing_launches(c, headers):
    csrf, ids = _form(c)
    r = _post(c, {"csrf": csrf, "one": ids[0]}, headers)
    assert r.status_code == 403 and "cross-site" in r.text
    assert c.launched == []


def test_same_origin_without_csrf_is_still_refused(c):
    _, ids = _form(c)
    r = _post(c, {"one": ids[0]}, {"origin": OWN, "sec-fetch-site": "same-origin"})
    assert r.status_code == 403 and "CSRF" in r.text
    r = _post(c, {"csrf": "0" * 64, "one": ids[0]}, {"origin": "null", "sec-fetch-site": "same-origin"})
    assert r.status_code == 403
    assert c.launched == []

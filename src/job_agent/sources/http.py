"""GET-only HTTP client for permitted job feeds and official-page verification.

- Only GET. Only https (http only for 127.0.0.1/localhost test servers). Only hosts on an allowlist.
- 401/403/451 or a bot-challenge page => SourceBlocked (stop; never worked around).
- 429/5xx/timeouts => SourceTransient (the caller retries with bounded backoff).
- Per-host politeness delay, response size cap, and a per-day disk cache so a re-run or crash recovery does
  not refetch the same feed.
- The User-Agent names no person and carries no contact details.
"""
from __future__ import annotations

import fnmatch
import gzip
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from job_agent.replenish import SourceBlocked, SourceTransient
from job_agent.util import sha256_text

USER_AGENT = "job-agent/0.4 (personal job search; low volume; respects robots and terms)"
MAX_BYTES = 15 * 1024 * 1024
MAX_RETRY_AFTER_S = 60          # a longer server-requested wait stops the source for the day (no hammering)
CHALLENGE_RX = re.compile(r"cf-chl|challenge-platform|captcha|attention required|access denied|are you a robot",
                          re.I)


class NotFound(RuntimeError):
    pass


@dataclass
class Response:
    status: int
    url: str
    body: bytes
    headers: dict

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.body.decode("utf-8", errors="replace"))


Transport = Callable[[str, dict, float], Response]


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse a redirect *before* following it when the next hop is off the allowlist."""

    def __init__(self, allow: Callable[[str], bool] | None):
        super().__init__()
        self.allow = allow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.allow is not None and not self.allow(newurl):
            raise SourceBlocked(f"redirect to a host off the allowlist refused: {urlsplit(newurl).hostname}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def urllib_transport(url: str, headers: dict, timeout: float, allow: Callable[[str], bool] | None = None) -> Response:
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_CheckedRedirects(allow))
    try:
        with opener.open(req, timeout=timeout) as r:                      # noqa: S310 - scheme checked by caller
            body = r.read(MAX_BYTES + 1)
            return Response(r.status, r.geturl(), body, dict(r.headers))
    except urllib.error.HTTPError as e:
        return Response(e.code, url, e.read(65536) if e.fp else b"", dict(e.headers or {}))
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise SourceTransient(f"network error: {type(e).__name__}") from e


class HttpClient:
    def __init__(self, allowed_hosts: list[str], transport: Transport | None = None,
                 cache_dir: Path | None = None, min_interval_s: float = 1.0, timeout_s: float = 30.0,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 host_intervals: dict[str, float] | None = None):
        self.allowed = [h.lower() for h in allowed_hosts]
        self.transport = transport or (lambda u, h, t: urllib_transport(u, h, t, allow=self.host_ok))
        self.cache_dir, self.min_interval_s, self.timeout_s = cache_dir, min_interval_s, timeout_s
        self.sleep, self.clock = sleep, clock
        self._last: dict[str, float] = {}
        self.host_intervals = {k.lower(): v for k, v in (host_intervals or {}).items()}   # robots crawl-delay
        self.requests = 0

    def host_ok(self, url: str) -> bool:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        if p.scheme == "http" and host in ("127.0.0.1", "localhost"):
            pass
        elif p.scheme != "https":
            return False
        return any(fnmatch.fnmatch(host, h) or host == h for h in self.allowed)

    def _cache_path(self, url: str, day: str | None) -> Path | None:
        if not (self.cache_dir and day):
            return None
        return self.cache_dir / day / f"{sha256_text(url)[:24]}.json.gz"

    def get(self, url: str, day: str | None = None, accept: str = "application/json") -> Response:
        if not self.host_ok(url):
            raise SourceBlocked(f"host not allowed for automated GET: {urlsplit(url).hostname}")
        cp = self._cache_path(url, day)
        legacy = cp.with_name(cp.name[:-3]) if cp else None          # uncompressed cache of older versions
        if cp and (cp.is_file() or legacy.is_file()):
            raw = gzip.decompress(cp.read_bytes()) if cp.is_file() else legacy.read_bytes()
            d = json.loads(raw.decode("utf-8"))
            return Response(d["status"], d["url"], d["body"].encode("utf-8"), {})
        host = urlsplit(url).hostname or ""
        wait = max(self.min_interval_s, self.host_intervals.get(host.lower(), 0)) - (self.clock() - self._last.get(host, -1e9))
        if wait > 0:
            self.sleep(wait)
        self._last[host] = self.clock()
        self.requests += 1
        r = self.transport(url, {"User-Agent": USER_AGENT, "Accept": accept}, self.timeout_s)
        if len(r.body) > MAX_BYTES:
            raise SourceBlocked("response exceeds size cap")
        if r.status in (401, 403, 407, 451):
            raise SourceBlocked(f"HTTP {r.status} (login/permission wall); stopped")
        if r.status in (404, 410):
            raise NotFound(f"HTTP {r.status}")
        if r.status == 429:
            ra = (r.headers or {}).get("Retry-After") or (r.headers or {}).get("retry-after") or ""
            if ra.strip().isdigit() and int(ra) > MAX_RETRY_AFTER_S:
                raise SourceBlocked(f"HTTP 429 rate limited (Retry-After {ra}s); source stopped for today")
            raise SourceTransient("HTTP 429 (bounded backoff, PLAN §6)")
        if r.status >= 500:
            raise SourceTransient(f"HTTP {r.status}")
        if r.status != 200:
            raise SourceTransient(f"unexpected HTTP {r.status}")
        if not self.host_ok(r.url):
            raise SourceBlocked(f"redirected off the allowlist to {urlsplit(r.url).hostname}")
        if accept.startswith("text/html") and CHALLENGE_RX.search(r.text()[:5000]) and \
                re.search(r"<form|challenge|captcha", r.text()[:20000], re.I) and len(r.body) < 60000:
            raise SourceBlocked("bot challenge page; stopped (not bypassed)")
        if cp:
            cp.parent.mkdir(parents=True, exist_ok=True)
            # gzip: board JSON compresses ~10x (a full day of boards was ~400 MB uncompressed)
            cp.write_bytes(gzip.compress(json.dumps({"status": r.status, "url": r.url, "body": r.text()})
                                         .encode("utf-8"), compresslevel=6))
        return r

    def get_json(self, url: str, day: str | None = None):
        r = self.get(url, day)
        try:
            return r.json()
        except json.JSONDecodeError as exc:
            raise SourceTransient("non-JSON response") from exc

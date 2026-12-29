"""Local HTTP server for synthetic ATS fixtures (127.0.0.1 only, random port). Records POSTs."""
from __future__ import annotations

import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent / "fixtures" / "ats"


class _Handler(SimpleHTTPRequestHandler):
    posts: list[str] = []

    def log_message(self, *a):          # keep pytest output quiet
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        type(self).posts.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def do_GET(self):
        if self.path.startswith("/redirect-away"):
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_port}/greenhouse.html")
            self.end_headers()
            return
        if self.path.startswith("/recaptcha/"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>synthetic challenge</body></html>")
            return
        # route "/<adapter>/<anything>" style paths to the fixture file
        p = self.path.split("?")[0]
        for name in ("ashby_dynamic", "coverage", "greenhouse", "lever", "ashby", "generic", "workday_login", "workday", "captcha", "closed",
                     "special", "widgets"):
            if p.startswith(f"/{name}/") or p == f"/{name}":
                self.path = f"/{name}.html" + (self.path[len(p):] if "?" in self.path else "")
                break
        super().do_GET()


class FixtureServer:
    def __init__(self):
        _Handler.posts = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Handler, directory=str(ROOT)))
        self.port = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def posts(self) -> list[str]:
        return _Handler.posts

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}/{path.lstrip('/')}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

"""Phase 2: lean application browser on a 16 GB laptop, and exactly one tab per application window.

The persistent per-site profile can restore tabs from an earlier, killed session; each of them is a renderer
process holding memory. Each window now starts with one tab, and Chrome runs without background services the
review does not use. No flag touches site checks, sandboxing or automation detection.
"""
from __future__ import annotations

from job_agent.answers import Answers
from job_agent.ats.engine import LEAN_ARGS, BrowserSession


def _session(tmp_path, headless):
    seen = {}

    class _Chromium:
        def launch_persistent_context(self, path, **kw):
            seen.update(kw)
            return "ctx"
    s = BrowserSession(tmp_path, "chrome", headless=headless)
    s._pw = type("PW", (), {"chromium": _Chromium()})()
    s.context("site")
    return seen


def test_lean_flags_in_both_modes(tmp_path):
    for headless in (True, False):
        args = _session(tmp_path, headless)["args"]
        assert all(a in args for a in LEAN_ARGS)
        assert "--hide-crash-restore-bubble" in args and "--no-sandbox" not in args


def test_lean_flags_never_touch_security_or_detection():
    banned = ("sandbox", "automation", "web-security", "site-per-process", "isolation", "blink-features",
              "user-agent", "certificate")
    assert not [a for a in LEAN_ARGS if any(b in a.lower() for b in banned)]


class _Page:
    def __init__(self, ctx):
        self.ctx, self.closed = ctx, False

    def close(self):
        self.closed = True
        self.ctx.pages.remove(self)

    def set_default_timeout(self, ms):
        pass


class _Ctx:
    def __init__(self, n):
        self.pages = []
        for _ in range(n):
            self.pages.append(_Page(self))
        self.closed = False

    def close(self):
        self.closed = True


def test_window_starts_with_exactly_one_tab(tmp_path):
    from job_agent.ats.adapters import adapter_for
    from job_agent.ats.engine import ApplicationEngine, JobContext
    ctx = _Ctx(3)                                               # two tabs restored from a killed session
    sess = BrowserSession(tmp_path, "chrome", headless=True, launcher=lambda d: ctx)
    eng = ApplicationEngine(sess, Answers({}), out_dir=tmp_path)
    job = JobContext(job_id="j", url="https://job-boards.greenhouse.io/acme/jobs/1", employer="Acme", title="T",
                     country="US", resume_pdf=None)
    first = ctx.pages[0]
    with eng._page(job, adapter_for(job.url)) as page:
        assert page is first and ctx.pages == [first]
    assert ctx.closed

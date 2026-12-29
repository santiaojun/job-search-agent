"""Measure the real peak memory of a command: this process plus every child (codex, pdflatex, browsers it started).

A daemon thread samples resident memory (RSS / Windows working set) every ``interval`` seconds. Cheap: one
psutil call per process per sample. Used by run-day / scan so every report states its measured peak.
"""
from __future__ import annotations

import threading

try:
    import psutil
except ImportError:            # optional: without psutil the report says peak 0 / samples 0
    psutil = None


def tree_rss(pid: int | None = None) -> tuple[int, int]:
    """(bytes, process count) of a process and all its descendants."""
    if psutil is None:
        return 0, 0
    try:
        root = psutil.Process(pid)
        procs = [root] + root.children(recursive=True)
    except psutil.Error:
        return 0, 0
    total = n = 0
    for p in procs:
        try:
            total += p.memory_info().rss
            n += 1
        except psutil.Error:
            pass
    return total, n


class PeakSampler:
    def __init__(self, interval: float = 1.0, pid: int | None = None):
        self.interval, self.pid = interval, pid
        self.peak = self.peak_self = 0
        self.peak_procs = self.samples = 0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, name="memwatch", daemon=True)

    def sample(self) -> None:
        if psutil is None:
            return
        total, n = tree_rss(self.pid)
        try:
            own = psutil.Process(self.pid).memory_info().rss
        except psutil.Error:
            own = 0
        self.samples += 1
        self.peak_self = max(self.peak_self, own)
        if total > self.peak:
            self.peak, self.peak_procs = total, n

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.sample()
            self._stop.wait(self.interval)

    def __enter__(self):
        self.sample()
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join(timeout=5)
        self.sample()
        return False

    def as_dict(self) -> dict:
        mb = 1024 * 1024
        return {"peak_tree_mb": round(self.peak / mb, 1), "peak_self_mb": round(self.peak_self / mb, 1),
                "peak_tree_processes": self.peak_procs, "samples": self.samples}

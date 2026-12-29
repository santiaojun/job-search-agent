"""Bound the parsed board lists that feed sources keep in memory.

Each feed source caches its parsed day list so the 1 h / 6 h / 24 h windows do not re-parse it. With ~300 boards
that is the largest in-memory structure of a run (~130 MB peak measured). Only the most recently used
``MAX_CACHED_SOURCES`` lists stay in memory; an evicted source re-reads its list from the on-disk day cache
(``data/feed_cache/<day>``), which costs a little CPU and no HTTP request.
"""
from __future__ import annotations

from collections import OrderedDict

MAX_CACHED_SOURCES = 24
_live: "OrderedDict[int, object]" = OrderedDict()


def cached(src, day: str):
    c = getattr(src, "_cache", None)
    if c and c[0] == day:
        if id(src) in _live:
            _live.move_to_end(id(src))
        return c[1]
    return None


def remember(src, day: str, jobs: list) -> list:
    src._cache = (day, jobs)
    if not getattr(getattr(src, "http", None), "cache_dir", None):
        return jobs                     # no disk day cache to fall back on: keep it (eviction would mean a re-fetch)
    _live[id(src)] = src
    _live.move_to_end(id(src))
    while len(_live) > MAX_CACHED_SOURCES:
        _, old = _live.popitem(last=False)
        old._cache = None
    return jobs


def size() -> int:
    return len(_live)


def clear() -> None:
    for s in _live.values():
        s._cache = None
    _live.clear()

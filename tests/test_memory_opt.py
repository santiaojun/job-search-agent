"""Memory optimizations: bounded parsed-feed cache, peak sampler, project process audit."""
from types import SimpleNamespace

from job_agent import memwatch
from job_agent.resources import clean_stale, proc_audit
from job_agent.sources import memcache


def _src(disk=True):
    return SimpleNamespace(_cache=None, http=SimpleNamespace(cache_dir="x" if disk else None))


def test_feed_cache_keeps_only_the_most_recent_sources():
    memcache.clear()
    srcs = [_src() for _ in range(memcache.MAX_CACHED_SOURCES + 5)]
    for s in srcs:
        memcache.remember(s, "d", [1])
    assert memcache.size() == memcache.MAX_CACHED_SOURCES
    assert all(s._cache is None for s in srcs[:5])           # evicted: re-read from the disk day cache
    assert memcache.cached(srcs[-1], "d") == [1]
    assert memcache.cached(srcs[-1], "other-day") is None
    memcache.clear()


def test_recently_used_source_survives_eviction():
    memcache.clear()
    srcs = [_src() for _ in range(memcache.MAX_CACHED_SOURCES)]
    for s in srcs:
        memcache.remember(s, "d", [1])
    memcache.cached(srcs[0], "d")                            # touch the oldest
    memcache.remember(_src(), "d", [2])
    assert srcs[0]._cache is not None and srcs[1]._cache is None
    memcache.clear()


def test_source_without_disk_cache_is_never_evicted():
    memcache.clear()
    s = _src(disk=False)
    memcache.remember(s, "d", [1])
    for _ in range(memcache.MAX_CACHED_SOURCES + 2):
        memcache.remember(_src(), "d", [0])
    assert s._cache == ("d", [1])                            # eviction would have meant a second HTTP fetch
    memcache.clear()


def test_peak_sampler_measures_this_process():
    with memwatch.PeakSampler(interval=0.05) as m:
        pass
    d = m.as_dict()
    assert d["samples"] >= 2 and d["peak_tree_mb"] >= d["peak_self_mb"] > 0


def _p(pid, ppid, kind="tool", cmd="-m job_agent dashboard", mb=50):
    return {"pid": pid, "ppid": ppid, "kind": kind, "name": "python.exe", "mb": mb, "cmd": cmd}


def test_launcher_and_child_are_not_duplicates(tmp_path):
    a = proc_audit(tmp_path, alive=lambda p: True, procs=[_p(1, 100, mb=3), _p(2, 1)])
    assert a["duplicates"] == {} and a["total_mb"] == 53


def test_two_dashboards_are_duplicates_and_orphan_browser_reported(tmp_path):
    procs = [_p(1, 100), _p(2, 200), _p(3, 300, cmd="-m job_agent run-day"),
             _p(9, 777, kind="project browser", cmd="browser (project profile)")]
    a = proc_audit(tmp_path, alive=lambda p: True, procs=procs)
    assert a["duplicates"] == {"dashboard": [1, 2]}
    assert [p["pid"] for p in a["orphan_browsers"]] == [9]


def test_clean_removes_only_dead_owner_files_and_never_stops_processes(tmp_path):
    (tmp_path / "data" / "locks" / "workers").mkdir(parents=True)
    (tmp_path / "data" / "run-day.lock").write_text("pid=111 started=x\n")
    (tmp_path / "data" / "locks" / "workers" / "111.json").write_text("{}")
    (tmp_path / "data" / "locks" / "workers" / "222.json").write_text("{}")
    a = proc_audit(tmp_path, alive=lambda p: p == 222, procs=[])
    assert len(a["stale_files"]) == 2
    clean_stale(a)
    assert not (tmp_path / "data" / "run-day.lock").exists()
    assert (tmp_path / "data" / "locks" / "workers" / "222.json").exists()


def test_live_lock_is_kept(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "run-day.lock").write_text("pid=111 started=x\n")
    assert proc_audit(tmp_path, alive=lambda p: True, procs=[])["stale_files"] == []


def test_feed_cache_is_gzipped_and_legacy_json_still_reads(tmp_path):
    import gzip
    import json
    from job_agent.sources.http import HttpClient, Response
    calls = []

    def transport(url, headers, timeout, allow=None):
        calls.append(url)
        return Response(200, url, b'{"jobs": [1]}', {})
    http = HttpClient(["boards.example.com"], transport=transport, cache_dir=tmp_path, min_interval_s=0)
    url = "https://boards.example.com/a"
    assert http.get_json(url, day="d") == {"jobs": [1]}
    [f] = list((tmp_path / "d").iterdir())
    assert f.name.endswith(".json.gz") and json.loads(gzip.decompress(f.read_bytes()))["body"] == '{"jobs": [1]}'
    assert http.get_json(url, day="d") == {"jobs": [1]} and len(calls) == 1
    legacy = tmp_path / "e" / f.name[:-3]                    # uncompressed cache written by an older version
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({"status": 200, "url": url, "body": '{"jobs": [2]}'}), encoding="utf-8")
    assert http.get_json(url, day="e") == {"jobs": [2]} and len(calls) == 1

"""Builds the permitted job sources from config/sources.yaml + config/boards.yaml + profile/boards.yaml."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from job_agent.config import AppConfig
from urllib.parse import urlsplit

from job_agent.sources.ats_feeds import FEED_API_HOSTS, FEEDS
from job_agent.sources.curated_lists import LIST_KINDS as _CURATED
from job_agent.sources.regional_boards import HOST_INTERVALS, REGIONAL_KINDS

LIST_KINDS = {**_CURATED, **REGIONAL_KINDS}
from job_agent.sources.http import HttpClient, Transport

FEED_SOURCE_IDS = {"greenhouse": "greenhouse_api", "lever": "lever_api", "ashby": "ashby_api",
                   "smartrecruiters": "smartrecruiters_api", "recruitee": "recruitee_api"}


@dataclass
class Board:
    ats: str
    board: str
    employer: str
    eu: bool = False
    domains: tuple[str, ...] = ()


def load_sources_cfg(cfg: AppConfig) -> dict:
    p = cfg.path("config/sources.yaml")
    return yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else {"sources": []}


def permitted_ids(src_cfg: dict) -> set[str]:
    return {s["id"] for s in src_cfg.get("sources", []) if s.get("permitted") in (True, "yes")}


def load_boards(cfg: AppConfig) -> list[Board]:
    out: dict[tuple, Board] = {}
    for rel in ("config/boards.yaml", "profile/boards.yaml"):
        p = cfg.path(rel)
        if not p.is_file():
            continue
        for b in (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("boards", []) or []:
            if b.get("ats") not in FEEDS or not b.get("board"):
                continue
            out[(b["ats"], b["board"].lower())] = Board(b["ats"], b["board"], b.get("employer") or b["board"],
                                                        bool(b.get("eu")), tuple(b.get("domains") or ()))
    return list(out.values())


def list_source_cfgs(cfg: AppConfig) -> list[dict]:
    """Permitted curated lists/feeds from sources.yaml (kind github_listings | atom_feed, permitted: yes)."""
    return [s for s in load_sources_cfg(cfg).get("sources", [])
            if s.get("kind") in LIST_KINDS and s.get("permitted") in (True, "yes") and s.get("url")]


def make_http(cfg: AppConfig, transport: Transport | None = None, extra_hosts: list[str] | None = None,
              min_interval_s: float = 1.0) -> HttpClient:
    hosts = list(FEED_API_HOSTS) + [d for b in load_boards(cfg) for d in b.domains] + list(extra_hosts or [])
    hosts += [urlsplit(s["url"]).hostname for s in list_source_cfgs(cfg)]
    return HttpClient(hosts, transport=transport, cache_dir=cfg.path("data/feed_cache"),
                      min_interval_s=min_interval_s, host_intervals=HOST_INTERVALS)


def build_feed_sources(cfg: AppConfig, http: HttpClient, only: set[str] | None = None) -> tuple[list, list[str]]:
    """Returns (sources, skipped-with-reason)."""
    allowed = permitted_ids(load_sources_cfg(cfg))
    sources, skipped = [], []
    # curated early-career lists first: they are drained before any lower-priority selection
    for s in sorted(list_source_cfgs(cfg), key=lambda s: not s.get("early_career")):
        src = LIST_KINDS[s["kind"]](s["id"], s["url"], http, countries=cfg.search.countries,
                                    tz=cfg.search.timezone, internships=cfg.search.internships)
        if only and src.id not in only and s["id"] not in only:
            continue
        sources.append(src)
    for b in load_boards(cfg):
        sid = FEED_SOURCE_IDS[b.ats]
        if sid not in allowed:
            skipped.append(f"{b.ats}:{b.board} ({sid} not permitted in sources.yaml)")
            continue
        if only and f"{b.ats}:{b.board}" not in only:
            continue
        kw = {"eu": b.eu} if b.ats == "lever" else {}
        src = FEEDS[b.ats](b.board, b.employer, http, countries=cfg.search.countries,
                           tz=cfg.search.timezone, internships=cfg.search.internships, **kw)
        if b.ats == "greenhouse":
            src.detail_max = cfg.discovery.greenhouse_detail_max
            src.max_age_h = max([24] + list(cfg.search.fallback_windows or []))
        sources.append(src)
    return sources, skipped


def aggregator_hosts(cfg: AppConfig) -> list[str]:
    return list(load_sources_cfg(cfg).get("aggregator_hosts") or [])


def employer_domains(cfg: AppConfig) -> dict[str, list[str]]:
    from job_agent.normalize import employer_norm
    return {employer_norm(b.employer): list(b.domains) for b in load_boards(cfg) if b.domains}


__all__ = ["Board", "load_boards", "build_feed_sources", "make_http", "aggregator_hosts", "employer_domains",
           "Path"]

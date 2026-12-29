"""Deterministic location -> country (codes used in config: US, UK, DE, NL, JP, CN, IE, CA, SG, AU, NZ).

Returns None when the location is ambiguous ("Remote - EMEA", "Remote - CA", "Europe"), so the job is reported
instead of being guessed into a pool.
"""
from __future__ import annotations

import re

from job_agent.normalize import COUNTRY_ALIASES

US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
    "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR",
    "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY"}
STATE_COUNTRY_CLASH = {"CA", "DE"}            # California/Canada, Delaware/Germany: need context
US_STATE_NAMES = {"california", "new york", "texas", "washington", "massachusetts", "illinois", "colorado",
                  "georgia", "virginia", "north carolina", "pennsylvania", "new jersey", "florida", "oregon",
                  "arizona", "utah", "michigan", "ohio", "minnesota", "maryland", "tennessee", "district of columbia"}
CA_PROVINCES = {"ON", "BC", "QC", "AB", "MB", "NS", "SK", "NB", "PE"}
CITIES = {
    "san francisco": "US", "new york": "US", "new york city": "US", "nyc": "US", "seattle": "US", "boston": "US",
    "austin": "US", "chicago": "US", "los angeles": "US", "mountain view": "US", "palo alto": "US",
    "menlo park": "US", "sunnyvale": "US", "san jose": "US", "san mateo": "US", "redwood city": "US",
    "denver": "US", "atlanta": "US", "washington dc": "US", "miami": "US", "sf bay area": "US", "bay area": "US",
    "san diego": "US", "pittsburgh": "US",
    "amsterdam": "NL", "rotterdam": "NL", "utrecht": "NL", "eindhoven": "NL", "the hague": "NL", "delft": "NL",
    "berlin": "DE", "munich": "DE", "münchen": "DE", "hamburg": "DE", "frankfurt": "DE", "cologne": "DE",
    "köln": "DE", "stuttgart": "DE", "düsseldorf": "DE", "dusseldorf": "DE", "leipzig": "DE",
    "tokyo": "JP", "osaka": "JP", "kyoto": "JP", "fukuoka": "JP", "yokohama": "JP", "nagoya": "JP", "sapporo": "JP",
    "東京": "JP", "東京都": "JP", "大阪": "JP", "大阪府": "JP", "京都": "JP", "福岡": "JP", "横浜": "JP", "名古屋": "JP",
    "札幌": "JP", "北海道": "JP", "神奈川": "JP", "愛知": "JP", "仙台": "JP", "神戸": "JP", "沖縄": "JP", "渋谷": "JP",
    "kobe": "JP", "sendai": "JP", "shibuya": "JP",
    "london": "UK", "manchester": "UK", "edinburgh": "UK", "dublin": "IE", "cork": "IE", "galway": "IE",
    "toronto": "CA", "vancouver": "CA", "montreal": "CA", "montréal": "CA", "waterloo": "CA", "ottawa": "CA",
    "singapore": "SG", "sydney": "AU", "melbourne": "AU", "auckland": "NZ", "wellington": "NZ",
    "shanghai": "CN", "beijing": "CN", "shenzhen": "CN", "hangzhou": "CN", "guangzhou": "CN",
}
NAMES = {"united states": "US", "usa": "US", "u.s.": "US", "u.s.a.": "US", "america": "US", "u.k.": "UK",
         "britain": "UK", "nederland": "NL", "japan": "JP", "日本": "JP", "deutschland": "DE", "ireland": "IE"}
FILLER = {"remote", "hybrid", "onsite", "on-site", "in office", "office", "hq", "headquarters", "or", "and"}
WORKMODE_EDGE = re.compile(r"^(?:fully\s+)?(?:remote|hybrid|on-?site|in office)\s+(?=\S)|(?<=\S)\s+(?:remote|hybrid|"
                           r"on-?site)$", re.I)
AMBIGUOUS = re.compile(r"\b(emea|apac|latam|europe|worldwide|global|anywhere|multiple locations|americas)\b", re.I)
CODES = {"US", "UK", "DE", "NL", "JP", "CN", "IE", "CA", "SG", "AU", "NZ"}


def _token_country(tok: str, others: list[str], low: str) -> str | None:
    raw, pl = tok.strip(), tok.strip().lower().strip(". ")
    if len(raw) == 2 and raw.isalpha():
        up = raw.upper()
        city = next((CITIES[o.lower()] for o in others if o.lower() in CITIES), None)
        if city:
            return city
        if up in CA_PROVINCES or (up == "NL" and "canada" in low):
            return "CA"
        if up in US_STATES:
            if up in STATE_COUNTRY_CLASH and not others:
                return None                        # "Remote - CA" / "DE" alone: can't tell
            return "US" if others or up not in CODES else None
        if up == "GB":
            return "UK"
        return COUNTRY_ALIASES.get(pl) or (up if up in CODES else None)
    return NAMES.get(pl) or COUNTRY_ALIASES.get(pl) or ("US" if pl in US_STATE_NAMES else None) or CITIES.get(pl)


def country_of(location: str, hint: str | None = None) -> str | None:
    if hint and hint.strip():
        h = hint.strip()
        c = {"GB": "UK"}.get(h.upper()) or COUNTRY_ALIASES.get(h.lower()) or NAMES.get(h.lower()) or (
            h.upper() if h.upper() in CODES else None)
        if c:
            return c
    s = (location or "").strip()
    if not s:
        return None
    low = s.lower()
    parts = [p.strip() for p in re.split(r"[,;/|·()]+|\s[-–]\s", s) if p.strip()]
    # "Remote US" / "US Remote" / "Hybrid Berlin": drop a leading/trailing work-mode word inside a part
    parts = [WORKMODE_EDGE.sub("", p).strip() or p for p in parts]
    meaningful = [p for p in parts if p.lower() not in FILLER]
    found: list[str] = []
    for i, p in enumerate(reversed(meaningful)):
        others = [q for q in meaningful if q is not p]
        c = _token_country(p, others, low)
        if c:
            found.append(c)
    if not found and "-" in s:                    # "US-Remote", "Remote-Germany"
        for p in s.split("-"):
            c = _token_country(p, [], low) if p.strip().lower() not in FILLER else None
            if c:
                found.append(c)
    if not found:
        for city, c in {**CITIES, **NAMES}.items():
            # \b never fires inside CJK text ("東京都千代田区"), so non-ASCII names match as substrings
            pat = rf"\b{re.escape(city)}\b" if city.isascii() else re.escape(city)
            if re.search(pat, low):
                found.append(c)
    if not found:
        return None
    uniq = set(found)
    if len(uniq) == 1:
        return found[0]
    return found[-1]                            # multi-country listing: first named location

from __future__ import annotations

import logging
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

from backend.utils.env_config import env_int
from backend.utils.quote import safe_int

from .http import _http_get

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT = env_int("MACRO_OFFICIAL_TIMEOUT", 12, minimum=1)
_MAX_SOURCES = env_int("MACRO_OFFICIAL_MAX_SOURCES", 5, minimum=1)
_USER_AGENT = os.getenv("MACRO_OFFICIAL_USER_AGENT", "FinSight/1.0")

_OFFICIAL_FEEDS: tuple[tuple[str, str, str], ...] = (
    ("federal_reserve", "Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("federal_reserve", "Federal Reserve", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
    ("bls", "BLS", "https://www.bls.gov/feed/bls_latest.rss"),
    ("bls", "BLS", "https://www.bls.gov/feed/bls_news_release.rss"),
    ("bea", "BEA", "https://www.bea.gov/rss/bea_latest.xml"),
)

_OFFICIAL_DOMAINS = frozenset(
    {
        "federalreserve.gov",
        "bls.gov",
        "bea.gov",
    }
)

_DEFAULT_QUERY_HINT = "federal reserve bls bea inflation cpi payroll gdp rates"


def _safe_iso8601(value: str) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return raw


def _normalize_domain(url: str) -> str:
    try:
        return (urlparse(str(url or "").strip()).hostname or "").lower().removeprefix("www.")
    except Exception as exc:
        logger.debug("official domain normalization failed: %s", type(exc).__name__)
        return ""


def _is_official_domain(domain: str) -> bool:
    host = str(domain or "").strip().lower().removeprefix("www.")
    if not host:
        return False
    return any(host == allowed or host.endswith(f".{allowed}") for allowed in _OFFICIAL_DOMAINS)


def _query_tokens(query: str) -> list[str]:
    text = str(query or "").strip().lower()
    if not text:
        text = _DEFAULT_QUERY_HINT
    tokens = re.findall(r"[a-z0-9\.\-]{3,}", text)
    stopwords = {
        "latest",
        "report",
        "analysis",
        "today",
        "update",
        "impact",
        "macro",
        "economy",
    }
    deduped: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if token in stopwords or token in seen:
            continue
        seen.add(token)
        deduped.append(token)
    return deduped[:10]


def _matches_query(item: dict[str, Any], tokens: list[str]) -> bool:
    if not tokens:
        return True
    haystack = " ".join(
        [
            str(item.get("title") or ""),
            str(item.get("snippet") or ""),
            str(item.get("url") or ""),
        ]
    ).lower()
    for token in tokens:
        # ≤3 字符 ASCII token（war/day/aid/sec…）裸 substring 会在 forward/said/Monday
        # 等无关词里幻影命中——相关性过滤退化成 pass-all。边界匹配；4+ 字符 token
        # 保持 substring 语义（"payroll" 仍命中 "Payrolls"）。
        if len(token) <= 3 and token.isascii():
            pattern = r"(?<![a-zA-Z0-9])" + re.escape(token) + r"(?![a-zA-Z0-9])"
            if re.search(pattern, haystack):
                return True
        elif token in haystack:
            return True
    return False


def _fetch_feed(url: str) -> str:
    try:
        resp = _http_get(
            url,
            timeout=_REQUEST_TIMEOUT,
            headers={"User-Agent": _USER_AGENT},
        )
        if getattr(resp, "status_code", 0) != 200:
            return ""
        return str(getattr(resp, "text", "") or "")
    except Exception as exc:
        logger.debug("official feed request failed: %s", type(exc).__name__)
        return ""


def _parse_rss_items(feed_key: str, source_name: str, xml_text: str) -> list[dict[str, Any]] | None:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.debug("official feed XML parse failed: %s", type(exc).__name__)
        return None
    if root.tag.rsplit("}", 1)[-1] not in {"rss", "feed"}:
        return None

    rows: list[dict[str, Any]] = []

    for item in root.iter("item"):
        link = str(item.findtext("link") or "").strip()
        if not link:
            continue
        domain = _normalize_domain(link)
        rows.append(
            {
                "title": str(item.findtext("title") or "").strip(),
                "url": link,
                "snippet": str(item.findtext("description") or "").strip(),
                "published_date": _safe_iso8601(item.findtext("pubDate") or ""),
                "source": source_name,
                "source_key": feed_key,
                "domain": domain,
                "is_official": _is_official_domain(domain),
                "type": "macro_release",
            }
        )

    for entry in root.findall(".//{*}entry"):
        title = str(entry.findtext("{*}title") or "").strip()
        updated = str(entry.findtext("{*}updated") or entry.findtext("{*}published") or "").strip()
        summary = str(entry.findtext("{*}summary") or entry.findtext("{*}content") or "").strip()
        link = ""
        for link_node in entry.findall("{*}link"):
            href = str(link_node.attrib.get("href") or "").strip()
            if href:
                link = href
                break
        if not link:
            continue
        domain = _normalize_domain(link)
        rows.append(
            {
                "title": title,
                "url": link,
                "snippet": summary,
                "published_date": _safe_iso8601(updated),
                "source": source_name,
                "source_key": feed_key,
                "domain": domain,
                "is_official": _is_official_domain(domain),
                "type": "macro_release",
            }
        )

    return rows


def search_official_macro_releases(query: str, *, max_results: int = 10) -> list[dict[str, Any]]:
    """Best-effort official macro release discovery from BLS/BEA/FED feeds."""
    limit = max(1, min(safe_int(max_results, 10) or 10, 30))
    rows, _ = _collect_official_macro_releases(query, limit)
    return rows


def _collect_official_macro_releases(query: str, limit: int) -> tuple[list[dict[str, Any]], bool]:
    tokens = _query_tokens(query)
    rows: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    has_valid_feed = False

    for feed_key, source_name, feed_url in _OFFICIAL_FEEDS[: max(1, _MAX_SOURCES)]:
        xml_text = _fetch_feed(feed_url)
        if not xml_text:
            continue
        items = _parse_rss_items(feed_key, source_name, xml_text)
        if items is None:
            continue
        has_valid_feed = True
        for item in items:
            url = str(item.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            if not bool(item.get("is_official")):
                continue
            if not _matches_query(item, tokens):
                continue
            rows.append(item)
            if len(rows) >= limit:
                return rows, True
    return rows, has_valid_feed


def get_official_macro_releases(query: str = "", max_results: int = 10) -> dict[str, Any]:
    """Structured wrapper for macro official source collection. Never raises."""
    query_text = str(query or "").strip()
    limit = max(1, min(safe_int(max_results, 10) or 10, 30))
    try:
        rows, has_valid_feed = _collect_official_macro_releases(query_text, limit)
        sources = sorted({str(row.get("source") or "").strip() for row in rows if row.get("source")})
        return {
            "query": query_text,
            "source": "macro_official_feeds",
            "releases": rows,
            "count": len(rows),
            "sources": sources,
            "error": None if has_valid_feed else "macro_official_feed_unavailable",
        }
    except Exception as exc:
        logger.info("[MacroOfficial] fetch failed: %s", type(exc).__name__)
        return {
            "query": query_text,
            "source": "macro_official_feeds",
            "releases": [],
            "count": 0,
            "sources": [],
            "error": f"fetch_failed:{exc.__class__.__name__}",
        }


__all__ = ["search_official_macro_releases", "get_official_macro_releases"]

"""Keyless source retrieval: Google News RSS + Wikipedia.

No search-API keys by design (ADR 0010): RSS gives real, linkable,
dated articles; Wikipedia gives background. Everything fails open —
network errors return fewer or zero sources and the brief still generates
from market data. A real User-Agent is mandatory; the default python UA
gets 403s.
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urljoin, urlsplit

import httpx
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

log = logging.getLogger("meridian.intel.retrieval")

UA = "Meridian/1.0 (prediction-market research; local dev)"
TIMEOUT = 6.0
# external bodies are parsed as XML/JSON but bounded — an oversized feed
# (or a source that turns hostile) must not be read, let alone parsed, whole
MAX_BODY_BYTES = 2_000_000
# redirects are followed by hand: https only, to the two known hosts, a few hops
MAX_REDIRECTS = 3
ALLOWED_HOSTS = frozenset({"news.google.com", "en.wikipedia.org"})
# wall-clock budget for one source family (news, or Wikipedia's search plus
# summaries); past it the brief generates from whatever arrived
RETRIEVAL_BUDGET_S = 12.0
MAX_TITLE = 300
MAX_PUBLISHER = 100
MAX_URL = 2048


@dataclass
class RawSource:
    title: str
    url: str
    publisher: str
    published_at: datetime | None
    snippet: str = ""


class RetrievalError(Exception):
    pass


def _clean(title: str) -> str:
    # Google News titles append " - Publisher"; the <source> tag already
    # carries the publisher separately
    return re.sub(r"\s+-\s+[^-]{2,40}$", "", title).strip()


def _safe_link(url: str) -> str:
    """Only plain http(s) links of sane length survive into a brief."""
    url = url.strip()
    if len(url) > MAX_URL or urlsplit(url).scheme not in ("http", "https"):
        return ""
    return url


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=TIMEOUT,
        headers={"User-Agent": UA},
        follow_redirects=False,
        limits=httpx.Limits(max_connections=4),
    )


async def fetch_bounded(
    client: httpx.AsyncClient, url: str, params: dict[str, str] | None = None
) -> bytes:
    """GET with an allow-listed host, a redirect cap and a body-size cap
    enforced while streaming (Content-Length can lie or be absent)."""
    for _ in range(MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS:
            raise RetrievalError(f"refusing to fetch {parts.scheme}://{parts.hostname}")
        async with client.stream("GET", url, params=params) as resp:
            if resp.is_redirect:
                url = urljoin(str(resp.url), resp.headers.get("location", ""))
                params = None
                continue
            resp.raise_for_status()
            declared = resp.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
                raise RetrievalError("declared body too large")
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                if len(body) + len(chunk) > MAX_BODY_BYTES:
                    raise RetrievalError("body too large")
                body += chunk
            return bytes(body)
    raise RetrievalError("too many redirects")


def parse_feed(body: bytes, limit: int) -> list[RawSource]:
    try:
        root = ET.fromstring(body, forbid_dtd=True)
    except DefusedXmlException as err:
        raise RetrievalError("Unsafe feed declaration") from err
    out: list[RawSource] = []
    for item in root.iter("item"):
        if len(out) >= limit:
            break
        title = (item.findtext("title") or "").strip()
        link = _safe_link(item.findtext("link") or "")
        if not title or not link:
            continue
        source = item.find("source")
        publisher = (source.text or "").strip() if source is not None else "news"
        pub = None
        if raw_date := item.findtext("pubDate"):
            try:
                pub = parsedate_to_datetime(raw_date).astimezone(UTC)
            except (TypeError, ValueError):
                pub = None
        out.append(RawSource(title=_clean(title)[:MAX_TITLE], url=link,
                             publisher=publisher[:MAX_PUBLISHER] or "news",
                             published_at=pub))
    return out


async def news_search(query: str, limit: int = 8) -> list[RawSource]:
    try:
        async with _client() as client:
            body = await fetch_bounded(
                client,
                "https://news.google.com/rss/search",
                {"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"},
            )
        return parse_feed(body, limit)
    except Exception:
        log.warning("news search failed for %r", query, exc_info=True)
        return []


async def wiki_background(query: str, limit: int = 2) -> list[RawSource]:
    async with _client() as client:
        try:
            body = await fetch_bounded(client, "https://en.wikipedia.org/w/api.php", {
                "action": "query", "list": "search", "srlimit": str(limit),
                "srsearch": query, "format": "json",
            })
            hits = json.loads(body).get("query", {}).get("search", [])
            titles = [h["title"] for h in hits if isinstance(h.get("title"), str)]
        except Exception:
            log.warning("wiki search failed for %r", query, exc_info=True)
            return []
        out: list[RawSource] = []
        for title in titles[:limit]:
            # a title is a path segment: "/" or "?" in it must not reshape the URL
            page = quote(title.replace(" ", "_"), safe="")
            try:
                data = json.loads(await fetch_bounded(
                    client, f"https://en.wikipedia.org/api/rest_v1/page/summary/{page}"))
                link = data.get("content_urls", {}).get("desktop", {}).get("page", "")
            except Exception:
                continue
            out.append(RawSource(
                title=f"Wikipedia: {title}"[:MAX_TITLE],
                url=_safe_link(link if isinstance(link, str) else ""),
                publisher="Wikipedia",
                published_at=None,
                snippet=str(data.get("extract") or "")[:400],
            ))
    return out


async def _within_budget(coro, name: str) -> list[RawSource]:
    try:
        async with asyncio.timeout(RETRIEVAL_BUDGET_S):
            return await coro
    except TimeoutError:
        log.warning("%s retrieval exceeded %.0fs; continuing without it", name, RETRIEVAL_BUDGET_S)
        return []


async def gather_sources(
    query: str, *, limit: int = 8, since: datetime | None = None
) -> list[RawSource]:
    """News first (dated, citable), Wikipedia for background; deduped.

    With `since`, only news published from then until now: the search itself
    is narrowed (its default ranking favours older, popular stories), and
    undated background is left out because it can't be placed in time."""
    if since is None:
        news, wiki = await asyncio.gather(
            _within_budget(news_search(query, limit), "news"),
            _within_budget(wiki_background(query, 2), "wikipedia"),
        )
    else:
        # `after:` has day resolution; the exact cut is made below
        found = await _within_budget(
            news_search(f"{query} after:{since:%Y-%m-%d}", limit * 3), "news")
        now = datetime.now(UTC)
        news = [s for s in found if s.published_at and since <= s.published_at <= now][:limit]
        wiki = []
    seen: set[str] = set()
    out: list[RawSource] = []
    for src in [*news, *wiki]:
        # the same story syndicated by two outlets is one piece of evidence
        keys = {src.url.rsplit("?", 1)[0], re.sub(r"\W+", " ", src.title.lower()).strip()}
        if not src.url or keys & seen:
            continue
        seen |= keys
        out.append(src)
    return out

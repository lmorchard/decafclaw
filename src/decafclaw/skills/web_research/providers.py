"""Pluggable web search providers with fan-out, retries, and RRF merging (#2617).

Backends:
- **SearXNG** — self-hosted metasearch JSON API (``SEARXNG_URL``).
- **Brave Search** — ``BRAVE_SEARCH_API_KEY`` (web, news, and LLM-context endpoints).
- **Exa** — ``EXA_API_KEY`` (tiered retrieval with optional inline content).

The ``web_search`` tool fans queries out concurrently across the configured
provider order, merges the per-query result lists with Reciprocal Rank
Fusion, and caps results per domain for source diversity. Providers that
fail every query raise :class:`SearchProviderError`, which lets the tool
fall through to the next configured provider.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Protocol
from urllib.parse import urlparse

import httpx

log = logging.getLogger(__name__)

# Standard RRF constant (Cormack et al.): score += 1 / (k + rank).
RRF_K = 60

# Relative time_range values -> freshness hours (Exa) and Brave freshness codes.
_RELATIVE_RANGE_HOURS = {"day": 24, "week": 168, "month": 720, "year": 8760}
_BRAVE_FRESHNESS = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}

# search_depth -> Exa retrieval tier.
_EXA_TIER = {"lite": "lite", "balanced": "auto", "deep": "deep"}

BRAVE_API_BASE = "https://api.search.brave.com"
EXA_API_BASE = "https://api.exa.ai"

# Transient HTTP failures worth retrying per query.
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


class SearchProviderError(RuntimeError):
    """A provider failed to serve any of its queries (triggers fallback)."""


@dataclass
class SearchResult:
    """One search hit, normalized across providers."""

    url: str
    title: str = ""
    snippet: str = ""
    # Pre-extracted inline content (Brave LLM context passages, Exa text).
    passages: list[str] = field(default_factory=list)
    provider: str = ""
    # RRF score, assigned during merging.
    score: float = 0.0


@dataclass
class SearchOptions:
    """Per-call search parameters, mapped cleanly per provider."""

    include_domains: list[str] = field(default_factory=list)
    exclude_domains: list[str] = field(default_factory=list)
    # "day" | "week" | "month" | "year" or "YYYY-MM-DD..YYYY-MM-DD".
    time_range: str | None = None
    # "lite" | "balanced" | "deep".
    search_depth: str = "balanced"
    # "web" | "news" (news routes Brave to its news endpoint).
    search_type: str = "web"
    max_results: int = 10
    max_per_domain: int = 3
    retries: int = 2
    retry_backoff_sec: float = 0.5
    timeout_sec: float = 30.0


class SearchProvider(Protocol):
    """Async search backend: fan ``queries`` out and return ranked results."""

    name: str

    async def search(self, queries: list[str], options: SearchOptions) -> list[SearchResult]: ...


def _new_client(timeout: float) -> httpx.AsyncClient:
    """Create the HTTP client used by providers.

    Tests replace this with ``httpx.AsyncClient(transport=httpx.MockTransport(...))``.
    """
    return httpx.AsyncClient(timeout=timeout)


def parse_time_range(value: str | None) -> tuple[str | None, tuple[str, str] | None]:
    """Parse a time_range into ``(relative_key, (start, end))``.

    Accepts ``day``/``week``/``month``/``year`` or a ``YYYY-MM-DD..YYYY-MM-DD``
    date range. Unrecognized values warn and yield ``(None, None)``.
    """
    if not value:
        return None, None
    v = value.strip().lower()
    if v in _RELATIVE_RANGE_HOURS:
        return v, None
    if ".." in v:
        start, _, end = v.partition("..")
        start, end = start.strip(), end.strip()
        if start and end:
            return None, (start, end)
    log.warning("web_search: unrecognized time_range %r; ignoring freshness", value)
    return None, None


def _host_of(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _domain_matches(url: str, domain: str) -> bool:
    host = _host_of(url)
    d = domain.lower().strip().lstrip(".")
    return bool(host) and bool(d) and (host == d or host.endswith("." + d))


def _url_key(url: str) -> str:
    """Normalize a URL for dedupe: lowercased host, no fragment or trailing slash."""
    url = url.strip().split("#", 1)[0]
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme}://{host}{path}{query}"


def rrf_merge(result_lists: list[list[SearchResult]], k: int = RRF_K) -> list[SearchResult]:
    """Merge per-query ranked lists with Reciprocal Rank Fusion.

    Each result contributes ``1 / (k + rank)`` per list it appears in; the
    fused order is descending score. The first-seen copy of each URL wins —
    later duplicates only add score.
    """
    scores: dict[str, float] = {}
    canonical: dict[str, SearchResult] = {}
    for results in result_lists:
        for rank, result in enumerate(results, start=1):
            if not result.url:
                continue
            key = _url_key(result.url)
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            canonical.setdefault(key, result)
    merged: list[SearchResult] = []
    for key, score in scores.items():
        result = canonical[key]
        result.score = score
        merged.append(result)
    merged.sort(key=lambda r: r.score, reverse=True)
    return merged


def cap_per_domain(results: list[SearchResult], max_per_domain: int) -> list[SearchResult]:
    """Keep at most ``max_per_domain`` results per host, best-ranked first.

    ``results`` must be score-ordered. ``max_per_domain <= 0`` disables the cap.
    """
    if max_per_domain <= 0:
        return list(results)
    counts: dict[str, int] = {}
    kept: list[SearchResult] = []
    for result in results:
        host = _host_of(result.url) or result.url
        if counts.get(host, 0) >= max_per_domain:
            continue
        counts[host] = counts.get(host, 0) + 1
        kept.append(result)
    return kept


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS
    return isinstance(exc, httpx.TransportError)


class _FanOutProvider:
    """Shared concurrent fan-out with per-query retries.

    Subclasses implement :meth:`_search_one` for a single query. ``search``
    runs all queries concurrently (each retried up to ``options.retries``
    times on transient errors) and fuses the lists with RRF. It raises
    :class:`SearchProviderError` only when *every* query failed, which lets
    the tool fall through to the next configured provider.
    """

    name = "base"

    async def search(self, queries: list[str], options: SearchOptions) -> list[SearchResult]:
        lists = await asyncio.gather(*(self._search_with_retries(q, options) for q in queries))
        good = [lst for lst in lists if lst is not None]
        if not good:
            raise SearchProviderError(f"{self.name}: all {len(lists)} queries failed")
        failed = len(lists) - len(good)
        if failed:
            log.warning(
                "%s: %d/%d queries failed; merging %d successful lists",
                self.name,
                failed,
                len(lists),
                len(good),
            )
        return rrf_merge(good)

    async def _search_with_retries(self, query: str, options: SearchOptions) -> list[SearchResult] | None:
        attempt = 0
        while True:
            try:
                return await self._search_one(query, options)
            except Exception as exc:
                attempt += 1
                if attempt > options.retries or not _is_retryable(exc):
                    log.warning("%s: query %r failed: %s", self.name, query, exc)
                    return None
                delay = options.retry_backoff_sec * (2 ** (attempt - 1))
                if delay > 0:
                    await asyncio.sleep(delay)
                log.debug(
                    "%s: retrying query %r (%d/%d) after %s",
                    self.name,
                    query,
                    attempt,
                    options.retries,
                    exc,
                )

    async def _search_one(self, query: str, options: SearchOptions) -> list[SearchResult]:
        raise NotImplementedError


class SearXNGProvider(_FanOutProvider):
    """Self-hosted SearXNG metasearch JSON API."""

    name = "searxng"

    def __init__(
        self,
        base_url: str,
        engines: list[str] | None = None,
        categories: list[str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.engines = [e.strip() for e in (engines or []) if e.strip()]
        self.categories = [c.strip() for c in (categories or []) if c.strip()]

    async def _search_one(self, query: str, options: SearchOptions) -> list[SearchResult]:
        params: dict[str, str] = {"q": query, "format": "json"}
        # SearXNG ignores `engines` when `categories` is set, so omit
        # categories whenever engines are configured — that keeps vertical
        # engines (github, hackernews, arxiv, mdn) honored cleanly.
        if self.engines:
            params["engines"] = ",".join(self.engines)
        elif self.categories:
            params["categories"] = ",".join(self.categories)
        relative, _date_range = parse_time_range(options.time_range)
        if relative:
            params["time_range"] = relative

        async with _new_client(options.timeout_sec) as client:
            resp = await client.get(f"{self.base_url}/search", params=params)
            resp.raise_for_status()
            data = resp.json()

        results: list[SearchResult] = []
        items = data.get("results", []) if isinstance(data, dict) else []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")
            if not url or not _domain_ok(url, options):
                continue
            results.append(
                SearchResult(
                    url=url,
                    title=str(item.get("title") or ""),
                    snippet=str(item.get("content") or ""),
                    provider=self.name,
                )
            )
        return results


def _domain_ok(url: str, options: SearchOptions) -> bool:
    """Client-side domain allow/block filter (used by providers without native support)."""
    for domain in options.exclude_domains:
        if _domain_matches(url, domain):
            return False
    if options.include_domains:
        return any(_domain_matches(url, domain) for domain in options.include_domains)
    return True


def _goggles_param(include: list[str], exclude: list[str]) -> str | None:
    """Build an inline Brave goggles filter with real newline rule separators."""
    rules = [f"-{d.strip()}" for d in exclude if d.strip()]
    rules += [f"+{d.strip()}" for d in include if d.strip()]
    return "\n".join(rules) if rules else None


class BraveProvider(_FanOutProvider):
    """Brave Search API: web, news, and LLM-context endpoints."""

    name = "brave"

    def __init__(
        self,
        api_key: str,
        context_max_tokens: int = 1000,
        context_threshold_mode: str = "balanced",
    ) -> None:
        self.api_key = api_key
        self.context_max_tokens = context_max_tokens
        self.context_threshold_mode = context_threshold_mode

    def _headers(self) -> dict[str, str]:
        return {"X-Subscription-Token": self.api_key, "Accept": "application/json"}

    async def _search_one(self, query: str, options: SearchOptions) -> list[SearchResult]:
        if options.search_type == "news":
            return await self._search_news(query, options)
        if options.search_depth == "deep":
            return await self._search_context(query, options)
        return await self._search_web(query, options)

    async def _get_json(self, path: str, params: dict[str, str], timeout_sec: float) -> object:
        async with _new_client(timeout_sec) as client:
            resp = await client.get(f"{BRAVE_API_BASE}{path}", params=params, headers=self._headers())
            resp.raise_for_status()
            return resp.json()

    async def _search_web(self, query: str, options: SearchOptions) -> list[SearchResult]:
        params: dict[str, str] = {
            "q": query,
            "text_decorations": "false",
            "operators_fallback": "true",
        }
        self._add_freshness(params, options)
        goggles = _goggles_param(options.include_domains, options.exclude_domains)
        if goggles:
            params["goggles"] = goggles
        data = await self._get_json("/res/v1/web/search", params, options.timeout_sec)
        return self._parse_web_results(data)

    async def _search_news(self, query: str, options: SearchOptions) -> list[SearchResult]:
        params: dict[str, str] = {"q": query}
        self._add_freshness(params, options)
        data = await self._get_json("/res/v1/news/search", params, options.timeout_sec)
        return self._parse_web_results(data)

    def _add_freshness(self, params: dict[str, str], options: SearchOptions) -> None:
        relative, date_range = parse_time_range(options.time_range)
        if relative:
            params["freshness"] = _BRAVE_FRESHNESS[relative]
        elif date_range:
            params["freshness"] = f"{date_range[0]}to{date_range[1]}"

    @staticmethod
    def _parse_web_results(data: object) -> list[SearchResult]:
        results: list[SearchResult] = []
        if not isinstance(data, dict):
            return results
        web = data.get("web")
        container = web if isinstance(web, dict) else data
        items = container.get("results", [])
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")
            if not url:
                continue
            results.append(
                SearchResult(
                    url=url,
                    title=str(item.get("title") or ""),
                    snippet=str(item.get("description") or ""),
                    provider="brave",
                )
            )
        return results

    async def _search_context(self, query: str, options: SearchOptions) -> list[SearchResult]:
        body = {
            "q": query,
            "maximum_number_of_tokens": self.context_max_tokens,
            "context_threshold_mode": self.context_threshold_mode,
        }
        async with _new_client(options.timeout_sec) as client:
            resp = await client.post(f"{BRAVE_API_BASE}/res/v1/llm/context", json=body, headers=self._headers())
            resp.raise_for_status()
            data = resp.json()
        results: list[SearchResult] = []
        items = data.get("context_results", []) if isinstance(data, dict) else []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")
            if not url:
                continue
            passages: list[str] = []
            pages = item.get("page")
            for page in pages if isinstance(pages, list) else []:
                if isinstance(page, dict) and page.get("text"):
                    passages.append(str(page["text"]))
            results.append(
                SearchResult(
                    url=url,
                    title=str(item.get("title") or ""),
                    snippet=str(item.get("description") or ""),
                    passages=passages,
                    provider=self.name,
                )
            )
        return results


class ExaProvider(_FanOutProvider):
    """Exa search API with tiered retrieval and optional inline content."""

    name = "exa"

    def __init__(
        self,
        api_key: str,
        highlight_max_characters: int = 2000,
        text_max_characters: int = 4000,
        text_verbosity: str = "",
        text_exclude_sections: list[str] | None = None,
    ) -> None:
        self.api_key = api_key
        self.highlight_max_characters = highlight_max_characters
        self.text_max_characters = text_max_characters
        self.text_verbosity = text_verbosity
        self.text_exclude_sections = list(text_exclude_sections or [])

    async def _search_one(self, query: str, options: SearchOptions) -> list[SearchResult]:
        tier = _EXA_TIER.get(options.search_depth, "auto")
        body: dict = {"query": query, "type": tier}
        if options.include_domains:
            body["includeDomains"] = list(options.include_domains)
        if options.exclude_domains:
            body["excludeDomains"] = list(options.exclude_domains)

        contents: dict = {"highlights": {"maxCharacters": self.highlight_max_characters}}
        relative, date_range = parse_time_range(options.time_range)
        if date_range:
            body["startPublishedDate"], body["endPublishedDate"] = date_range
        elif relative:
            if tier == "lite":
                # Exa returns HTTP 400 for contents.maxAgeHours on the lite
                # tier; express relative freshness via a published-date start.
                start = datetime.now(timezone.utc) - timedelta(hours=_RELATIVE_RANGE_HOURS[relative])
                body["startPublishedDate"] = start.date().isoformat()
            else:
                contents["maxAgeHours"] = _RELATIVE_RANGE_HOURS[relative]
        if options.search_depth == "deep":
            text: dict = {"maxCharacters": self.text_max_characters}
            if self.text_verbosity:
                text["verbosity"] = self.text_verbosity
            if self.text_exclude_sections:
                text["excludeSections"] = list(self.text_exclude_sections)
            contents["text"] = text
        body["contents"] = contents

        async with _new_client(options.timeout_sec) as client:
            resp = await client.post(
                f"{EXA_API_BASE}/search",
                json=body,
                headers={"x-api-key": self.api_key, "Content-Type": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()

        results: list[SearchResult] = []
        items = data.get("results", []) if isinstance(data, dict) else []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")
            if not url:
                continue
            passages: list[str] = []
            inline_text = item.get("text")
            if isinstance(inline_text, str) and inline_text:
                passages.append(inline_text)
            results.append(
                SearchResult(
                    url=url,
                    title=str(item.get("title") or ""),
                    snippet=_join_highlights(item.get("highlights")),
                    passages=passages,
                    provider=self.name,
                )
            )
        return results


def _join_highlights(highlights: object) -> str:
    """Join Exa highlight entries (strings or dicts) into one snippet."""
    if isinstance(highlights, str):
        return highlights
    if not isinstance(highlights, list):
        return ""
    parts: list[str] = []
    for entry in highlights:
        if isinstance(entry, str) and entry:
            parts.append(entry)
        elif isinstance(entry, dict):
            for key in ("highlight", "text", "snippet"):
                value = entry.get(key)
                if isinstance(value, str) and value:
                    parts.append(value)
                    break
    return " ... ".join(parts)

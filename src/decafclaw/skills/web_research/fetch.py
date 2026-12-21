"""Three-tier fetch pipeline for the web_research skill (#2618).

Tier 1 — direct async HTTP (``httpx``) with timeout, redirect following, and a
byte cap.
Tier 2 — Exa ``/contents`` fallback (``POST {exa_api_url}/contents``) when an
API key is configured. Per-URL ``statuses[]`` entries are inspected because an
HTTP 200 can still carry per-URL crawl errors.
Tier 3 — optional remote-browser fallback: an external CDP / WebDriver BiDi /
extraction endpoint URL in SkillConfig. Browser execution stays off this host.

A tier is attempted only when configured. Any tier that yields a usable page
wins; when every configured tier fails (or none is configured),
:class:`FetchError` lists each tier's failure reason.
"""

import logging
from dataclasses import dataclass, field

import httpx

from decafclaw.skills.web_research.convert import extract_visible_text, is_pdf, looks_like_js_shell

log = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; DecafClaw web_research/1.0)"

# Keys of a JSON browser-endpoint response, most-preferred first.
_BROWSER_JSON_KEYS = ("markdown", "text", "html", "content", "body")

# Cap on the Exa error-body snippet carried into FetchError messages (#2773).
_EXA_ERROR_BODY_CHARS = 300


class FetchError(Exception):
    """Every configured fetch tier failed (or none is available) for a URL."""


@dataclass
class FetchConfig:
    """Resolved fetch settings. Built from the skill's SkillConfig by tools.py."""

    timeout_sec: float = 30.0
    max_bytes: int = 5_000_000
    user_agent: str = DEFAULT_USER_AGENT
    # Tier 2: Exa /contents.
    exa_api_key: str = ""
    exa_api_url: str = "https://api.exa.ai"
    exa_max_age_hours: int = 24
    exa_livecrawl_timeout_sec: float = 20.0
    exa_include_links: bool = True
    # Integer link count sent as ``extras.links`` when exa_include_links is on
    # (Exa /contents rejects a boolean there, #2773).
    exa_max_links: int = 10
    exa_subpages: int = 0
    exa_subpage_target: str = ""
    # Tier 3: remote browser / extraction endpoint.
    browser_endpoint_url: str = ""
    # Test injection: when set, every httpx client in this module uses it.
    http_transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)


@dataclass
class FetchedPage:
    """A page's raw body plus provenance metadata."""

    url: str  # final URL (after redirects) when known
    body: bytes
    content_type: str  # lowercased MIME type, "" when unknown
    source: str  # "direct" | "exa" | "browser"
    status: int = 200
    title: str = ""
    # Links supplied by the fetch tier itself (Exa), pre-normalized; HTML
    # pages leave this None and tools.py harvests links from the markup.
    links: list[dict] | None = None


def _client(cfg: FetchConfig, timeout: float | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=True,
        timeout=timeout if timeout is not None else cfg.timeout_sec,
        headers={"User-Agent": cfg.user_agent},
        transport=cfg.http_transport,
    )


def _shell_check(body: bytes, content_type: str) -> bool:
    """True when the body looks like a JS shell / bot interstitial (HTML only)."""
    if is_pdf(body, content_type):
        return False
    if "html" not in content_type and content_type not in ("", "text/plain", "application/xhtml+xml"):
        return False
    text = body.decode("utf-8", errors="replace")
    if "html" in content_type or content_type == "":
        text = extract_visible_text(text)
    return looks_like_js_shell(text)


async def _fetch_direct(url: str, cfg: FetchConfig) -> FetchedPage | None:
    """Tier 1: direct HTTP GET. Returns None when the page is empty or a JS shell."""
    async with _client(cfg) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            final_url = str(resp.url)
            status_code = resp.status_code
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > cfg.max_bytes:
                    raise FetchError(f"response exceeded the {cfg.max_bytes}-byte limit")
                chunks.append(chunk)
            body = b"".join(chunks)
    if not body.strip():
        return None
    if _shell_check(body, content_type):
        log.info("web_research: direct fetch of %s returned a JS shell / interstitial", url)
        return None
    return FetchedPage(url=final_url, body=body, content_type=content_type, source="direct", status=status_code)


def _exa_link_entries(result: dict) -> list[dict] | None:
    """Normalize an Exa result's links into {url, anchor_text, context} dicts."""
    raw = result.get("links")
    if raw is None:
        extras = result.get("extras")
        if isinstance(extras, dict):
            raw = extras.get("links")
    if not isinstance(raw, list):
        return None
    entries: list[dict] = []
    for item in raw:
        if isinstance(item, str):
            entries.append({"url": item, "anchor_text": "", "context": ""})
        elif isinstance(item, dict):
            url = item.get("url") or item.get("href")
            if not url:
                continue
            entries.append(
                {
                    "url": str(url),
                    "anchor_text": str(item.get("title") or item.get("anchor_text") or ""),
                    "context": str(item.get("description") or item.get("context") or ""),
                }
            )
    return entries or None


def _build_exa_payload(url: str, cfg: FetchConfig) -> dict:
    payload: dict = {
        "urls": [url],
        "text": True,  # /contents only returns Markdown text when asked (#2773)
        "maxAgeHours": cfg.exa_max_age_hours,
        "livecrawlTimeout": int(cfg.exa_livecrawl_timeout_sec * 1000),
    }
    if cfg.exa_include_links:
        # Exa /contents expects an integer link count here; a boolean 400s (#2773).
        payload["extras"] = {"links": cfg.exa_max_links}
    if cfg.exa_subpages:
        payload["subpages"] = cfg.exa_subpages
        if cfg.exa_subpage_target:
            payload["subpageTarget"] = cfg.exa_subpage_target
    return payload


def _exa_status_error(url: str, data: dict) -> str | None:
    """Return the per-URL error text for ``url``, or None when it succeeded.

    HTTP 200 can still carry per-URL crawl errors, so ``statuses[]`` entries
    for the requested URL are inspected rather than trusting the status code.
    """
    for entry in data.get("statuses") or []:
        if not isinstance(entry, dict):
            continue
        entry_url = str(entry.get("id") or "")
        if entry_url and entry_url != url and not url.startswith(entry_url):
            continue
        if entry.get("status") != "success":
            return str(entry.get("error") or entry.get("status") or "unknown error")
    return None


def _match_exa_result(results: list, url: str) -> dict | None:
    """Prefer the result whose URL matches the request; else the first dict."""
    for result in results:
        if isinstance(result, dict) and str(result.get("url") or "") == url:
            return result
    first = results[0] if results else None
    return first if isinstance(first, dict) else None


async def _fetch_exa(url: str, cfg: FetchConfig) -> FetchedPage | None:
    """Tier 2: Exa /contents. Raises FetchError on per-URL crawl errors."""
    timeout = max(cfg.timeout_sec, cfg.exa_livecrawl_timeout_sec + 10.0)
    async with _client(cfg, timeout=timeout) as client:
        resp = await client.post(
            f"{cfg.exa_api_url.rstrip('/')}/contents",
            json=_build_exa_payload(url, cfg),
            headers={"x-api-key": cfg.exa_api_key, "Content-Type": "application/json"},
        )
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        # Surface the API's error body (e.g. schema complaints) instead of
        # httpx's generic message, which drops it (#2773).
        detail = resp.text.strip()
        if len(detail) > _EXA_ERROR_BODY_CHARS:
            detail = detail[:_EXA_ERROR_BODY_CHARS] + "..."
        raise FetchError(f"exa /contents returned HTTP {resp.status_code}: {detail or '(empty body)'}") from exc
    data = resp.json()
    if not isinstance(data, dict):
        raise FetchError("exa /contents returned a non-object JSON body")
    status_error = _exa_status_error(url, data)
    if status_error is not None:
        raise FetchError(f"exa per-URL status for {url}: {status_error}")
    results = data.get("results") or []
    if not isinstance(results, list) or not results:
        return None
    result = _match_exa_result(results, url)
    if result is None:
        return None
    text = result.get("text") or result.get("rawText") or ""
    if not isinstance(text, str) or not text.strip():
        return None
    return FetchedPage(
        url=str(result.get("url") or url),
        body=text.encode("utf-8"),
        content_type="text/markdown",
        source="exa",
        status=200,
        title=str(result.get("title") or ""),
        links=_exa_link_entries(result),
    )


async def _fetch_browser(url: str, cfg: FetchConfig) -> FetchedPage | None:
    """Tier 3: remote browser / extraction endpoint.

    POSTs ``{"url": ...}`` and accepts either a JSON object carrying the
    rendered page under one of :data:`_BROWSER_JSON_KEYS` or a raw HTML/text
    body. Returns None when the endpoint yields nothing usable.
    """
    async with _client(cfg) as client:
        resp = await client.post(cfg.browser_endpoint_url, json={"url": url})
    resp.raise_for_status()
    content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
    body = resp.content
    if not body.strip():
        return None
    stripped = body.lstrip()
    if content_type == "application/json" or stripped[:1] in (b"{", b"["):
        try:
            data = resp.json()
        except ValueError:
            data = None
        if isinstance(data, dict):
            for key in _BROWSER_JSON_KEYS:
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    if key == "html":
                        value_type = "text/html"
                    elif key in ("markdown", "text"):
                        value_type = "text/markdown"
                    else:
                        value_type = content_type or "text/html"
                    if _shell_check(value.encode("utf-8"), value_type):
                        return None
                    return FetchedPage(
                        url=url,
                        body=value.encode("utf-8"),
                        content_type=value_type,
                        source="browser",
                        status=resp.status_code,
                        title=str(data.get("title") or ""),
                    )
            return None
    if _shell_check(body, content_type):
        log.info("web_research: browser endpoint returned a JS shell / interstitial for %s", url)
        return None
    return FetchedPage(url=url, body=body, content_type=content_type, source="browser", status=resp.status_code)


async def fetch_page(url: str, cfg: FetchConfig, *, use_browser: bool = False) -> FetchedPage:
    """Fetch ``url`` through the configured tiers.

    Order with ``use_browser=False``: direct -> exa (when configured) ->
    browser (when configured). ``use_browser=True`` prefers the browser tier
    when an endpoint is configured, then falls back to direct -> exa. Tiers
    that are not configured are skipped; each failure reason is recorded and
    surfaced in the final :class:`FetchError`.
    """
    if use_browser and cfg.browser_endpoint_url:
        order = ["browser", "direct", "exa"]
    else:
        order = ["direct", "exa", "browser"]

    attempts: list[str] = []
    for tier in order:
        if tier == "exa" and not cfg.exa_api_key:
            continue
        if tier == "browser" and not cfg.browser_endpoint_url:
            continue
        try:
            if tier == "direct":
                page = await _fetch_direct(url, cfg)
            elif tier == "exa":
                page = await _fetch_exa(url, cfg)
            else:
                page = await _fetch_browser(url, cfg)
        except FetchError as exc:
            attempts.append(f"{tier}: {exc}")
            log.warning("web_research fetch tier %s failed for %s: %s", tier, url, exc)
            continue
        except Exception as exc:
            attempts.append(f"{tier}: {type(exc).__name__}: {exc}")
            log.warning("web_research fetch tier %s failed for %s: %s", tier, url, exc)
            continue
        if page is not None:
            return page
        attempts.append(f"{tier}: page was empty or a JS shell / bot interstitial")

    if not attempts:
        raise FetchError(
            f"no fetch tier available for {url} (set EXA_API_KEY or WEB_RESEARCH_BROWSER_URL for fallbacks)"
        )
    raise FetchError(f"all fetch tiers failed for {url}: " + "; ".join(attempts))

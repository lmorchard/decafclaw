"""web_research skill — pluggable search, page/PDF reading, and LLM-backed JSON tools.

Search (#2617): ``web_search`` backed by SearXNG, Brave Search, and/or Exa. The
tool fans queries out concurrently, merges per-query results with Reciprocal
Rank Fusion, caps results per domain for source diversity, and falls through a
configurable provider order when a backend fails.

Deep research (#2619): ``web_research(query, mode)`` runs the iterative
multi-phase pipeline in ``research.py`` — URL prefetch, LLM planning, a
search/fetch/analyze loop with allowlisted link following and gap refinement,
and a citation-grounded report (short-ID citations rewritten to numbered
``[1]``/``[2]`` + ``## Sources``), with a verification judge in ``deep`` mode.

Reading and extraction (#2618):

- ``web_extract_markdown(url, use_browser=False)`` — clean Markdown + title +
  normalized outgoing links (structured ``ToolResult.data`` for multi-hop
  research).
- ``web_extract_json(url, json_schema)`` — Markdown/text through DecafClaw's
  LLM layer with schema validation; inline ``json_view`` widget.
- ``web_generate(url, json_schema, instructions)`` — instruction-driven
  transformation of the page content into schema-shaped JSON.

Fetch tiers (see ``fetch.py``): direct httpx -> optional Exa ``/contents``
(``EXA_API_KEY``) -> optional remote-browser endpoint: either an HTTP
wrapper (``WEB_RESEARCH_BROWSER_URL``) or a native Chrome DevTools Protocol
endpoint (``WEB_RESEARCH_BROWSER_CDP_URL``, #2775). No API key is required
for the direct tier.
"""

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from decafclaw.media import ToolResult, WidgetRequest
from decafclaw.skill_state import skill_state
from decafclaw.skills.web_research import research
from decafclaw.skills.web_research.convert import html_to_markdown, is_pdf, pdf_to_text
from decafclaw.skills.web_research.fetch import FetchConfig, FetchedPage, FetchError, fetch_page
from decafclaw.skills.web_research.llm_extract import ExtractionError, llm_extract_json
from decafclaw.skills.web_research.providers import (
    BraveProvider,
    ExaProvider,
    SearchOptions,
    SearchProvider,
    SearchProviderError,
    SearXNGProvider,
    cap_per_domain,
)

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Fan-out is capped so a runaway query list cannot multiply provider load.
MAX_QUERIES = 8
_MAX_SNIPPET_CHARS = 400
_MAX_PASSAGE_CHARS = 600
_MAX_PASSAGES_PER_RESULT = 2

# Cap on model-visible Markdown text (payload-size guard; the fetch byte cap
# still bounds what is downloaded).
MAX_MARKDOWN_CHARS = 200_000


@dataclass
class SkillConfig:
    """Configuration for the web_research skill."""

    # SearXNG (self-hosted metasearch JSON API).
    searxng_url: str = field(default="", metadata={"env_alias": "SEARXNG_URL"})
    searxng_engines: list[str] = field(default_factory=list, metadata={"env_alias": "SEARXNG_ENGINES"})
    searxng_categories: list[str] = field(default_factory=list, metadata={"env_alias": "SEARXNG_CATEGORIES"})
    # Brave Search.
    brave_search_api_key: str = field(default="", metadata={"secret": True, "env_alias": "BRAVE_SEARCH_API_KEY"})
    brave_context_max_tokens: int = 1000
    brave_context_threshold_mode: str = "balanced"
    # Exa.
    exa_api_key: str = field(default="", metadata={"secret": True, "env_alias": "EXA_API_KEY"})
    exa_highlight_max_characters: int = 2000
    exa_text_max_characters: int = 4000
    exa_text_verbosity: str = ""
    exa_text_exclude_sections: list[str] = field(default_factory=list)
    exa_api_url: str = field(default="https://api.exa.ai", metadata={"env_alias": "WEB_RESEARCH_EXA_API_URL"})
    exa_max_age_hours: int = field(default=24, metadata={"env_alias": "WEB_RESEARCH_EXA_MAX_AGE_HOURS"})
    exa_livecrawl_timeout_sec: float = field(
        default=20.0, metadata={"env_alias": "WEB_RESEARCH_EXA_LIVECRAWL_TIMEOUT_SEC"}
    )
    exa_include_links: bool = field(default=True, metadata={"env_alias": "WEB_RESEARCH_EXA_INCLUDE_LINKS"})
    exa_max_links: int = field(default=10, metadata={"env_alias": "WEB_RESEARCH_EXA_MAX_LINKS"})
    exa_subpages: int = field(default=0, metadata={"env_alias": "WEB_RESEARCH_EXA_SUBPAGES"})
    exa_subpage_target: str = field(default="", metadata={"env_alias": "WEB_RESEARCH_EXA_SUBPAGE_TARGET"})
    # Provider order: the first entry is primary; the rest are fallbacks.
    # Configured providers missing from this order are auto-appended.
    primary_provider: str = ""
    fallback_providers: list[str] = field(default_factory=list)
    # Result shaping.
    max_per_domain: int = 3
    max_results: int = 10
    # Transport.
    request_timeout_sec: float = 30.0
    max_retries: int = 2
    retry_backoff_sec: float = 0.5
    # Page/PDF fetching.
    browser_endpoint_url: str = field(default="", metadata={"env_alias": "WEB_RESEARCH_BROWSER_URL"})
    # Tier-3 native CDP endpoint (#2775), e.g. http://mandelbrot3:9222 or
    # ws://host:9222/devtools/browser/<id>. Takes precedence over
    # browser_endpoint_url (the HTTP wrapper) when both are set.
    browser_cdp_url: str = field(default="", metadata={"env_alias": "WEB_RESEARCH_BROWSER_CDP_URL"})
    model_name: str = field(default="", metadata={"env_alias": "WEB_RESEARCH_MODEL"})
    fetch_timeout_sec: float = field(default=30.0, metadata={"env_alias": "WEB_RESEARCH_FETCH_TIMEOUT_SEC"})
    max_bytes: int = field(default=5_000_000, metadata={"env_alias": "WEB_RESEARCH_MAX_BYTES"})
    # Deep research pipeline (#2619): per-role model overrides resolve through
    # config.model_configs — a fast/local model for per-page claim extraction,
    # a default/stronger model for planning, synthesis, and judging.
    analyst_model_name: str = field(default="", metadata={"env_alias": "WEB_RESEARCH_ANALYST_MODEL"})
    synth_model_name: str = field(default="", metadata={"env_alias": "WEB_RESEARCH_SYNTH_MODEL"})
    research_prefetch_max_urls: int = 3
    research_inline_min_chars: int = 400
    research_failfast_search_rate: float = 0.5
    research_failfast_analyze_rate: float = 0.5
    research_outline_budget_chars: int = 20_000


_skill_config = skill_state(SkillConfig())


def init(config: Any, skill_config: SkillConfig) -> None:
    """Store the resolved skill config. Called by the skill loader on activation."""
    _skill_config.init(skill_config)
    log.info(
        "web_research configured (providers: %s; exa=%s, browser_endpoint=%s, browser_cdp=%s, model=%s)",
        ", ".join(p.name for p in _build_providers(skill_config)) or "none",
        bool(skill_config.exa_api_key),
        skill_config.browser_endpoint_url or "(none)",
        skill_config.browser_cdp_url or "(none)",
        skill_config.model_name or "(default)",
    )


def _build_providers(cfg: SkillConfig) -> list[SearchProvider]:
    """Resolve the configured provider order, auto-appending configured providers.

    Order: ``primary_provider``, then ``fallback_providers``, then any
    configured provider not already listed. Requested-but-unconfigured names
    are skipped with a warning.
    """
    ordered: list[str] = []
    if cfg.primary_provider:
        ordered.append(cfg.primary_provider.strip().lower())
    for name in cfg.fallback_providers:
        n = str(name).strip().lower()
        if n and n not in ordered:
            ordered.append(n)
    for name, available in (
        ("searxng", bool(cfg.searxng_url)),
        ("brave", bool(cfg.brave_search_api_key)),
        ("exa", bool(cfg.exa_api_key)),
    ):
        if available and name not in ordered:
            ordered.append(name)

    providers: list[SearchProvider] = []
    for name in ordered:
        if name == "searxng" and cfg.searxng_url:
            providers.append(
                SearXNGProvider(
                    cfg.searxng_url,
                    engines=cfg.searxng_engines,
                    categories=cfg.searxng_categories,
                )
            )
        elif name == "brave" and cfg.brave_search_api_key:
            providers.append(
                BraveProvider(
                    cfg.brave_search_api_key,
                    context_max_tokens=cfg.brave_context_max_tokens,
                    context_threshold_mode=cfg.brave_context_threshold_mode,
                )
            )
        elif name == "exa" and cfg.exa_api_key:
            providers.append(
                ExaProvider(
                    cfg.exa_api_key,
                    highlight_max_characters=cfg.exa_highlight_max_characters,
                    text_max_characters=cfg.exa_text_max_characters,
                    text_verbosity=cfg.exa_text_verbosity,
                    text_exclude_sections=cfg.exa_text_exclude_sections,
                )
            )
        else:
            log.warning("web_search: provider %r requested but not configured; skipping", name)
    return providers


def _render(results: list) -> str:
    lines: list[str] = []
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r.title or r.url}\n   {r.url}")
        if r.snippet:
            lines.append(f"   {r.snippet[:_MAX_SNIPPET_CHARS]}")
        for passage in r.passages[:_MAX_PASSAGES_PER_RESULT]:
            lines.append(f"   > {passage[:_MAX_PASSAGE_CHARS]}")
    return "\n".join(lines)


def _normalize_queries(queries: list[str] | None) -> list[str]:
    query_list = [q.strip() for q in (queries or []) if isinstance(q, str) and q.strip()]
    if len(query_list) > MAX_QUERIES:
        log.info("web_search: %d queries given; using the first %d", len(query_list), MAX_QUERIES)
        query_list = query_list[:MAX_QUERIES]
    return query_list


def _clean_domain_list(domains: list[str] | None) -> list[str]:
    return [str(d).strip() for d in (domains or []) if str(d).strip()]


def _build_options(
    cfg: SkillConfig,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    time_range: str | None = None,
    search_depth: str = "balanced",
    search_type: str = "web",
    max_results: int | None = None,
) -> SearchOptions:
    depth = search_depth if search_depth in ("lite", "balanced", "deep") else "balanced"
    kind = search_type if search_type in ("web", "news") else "web"
    limit = max_results if max_results and max_results > 0 else cfg.max_results
    return SearchOptions(
        include_domains=_clean_domain_list(include_domains),
        exclude_domains=_clean_domain_list(exclude_domains),
        time_range=time_range,
        search_depth=depth,
        search_type=kind,
        max_results=limit,
        max_per_domain=cfg.max_per_domain,
        retries=cfg.max_retries,
        retry_backoff_sec=cfg.retry_backoff_sec,
        timeout_sec=cfg.request_timeout_sec,
    )


async def _search_via_providers(
    ctx: "Context",
    providers: list[SearchProvider],
    query_list: list[str],
    options: SearchOptions,
) -> tuple[list, str, SearchProviderError | None]:
    """Try providers in order; return ``(results, provider_name, last_error)``."""
    last_error: SearchProviderError | None = None
    for provider in providers:
        try:
            await ctx.publish(
                "tool_status",
                tool="web_search",
                message=f"searching via {provider.name} ({len(query_list)} queries)",
            )
            results = await provider.search(query_list, options)
            return results, provider.name, None
        except SearchProviderError as exc:
            last_error = exc
            log.warning("web_search: %s", exc)
    return [], "", last_error


async def tool_web_search(
    ctx: "Context",
    queries: list[str],
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    time_range: str | None = None,
    search_depth: str = "balanced",
    search_type: str = "web",
    max_results: int | None = None,
) -> ToolResult:
    """Search the web across configured providers with RRF-merged fan-out."""
    cfg = _skill_config.get()
    query_list = _normalize_queries(queries)
    if not query_list:
        return ToolResult(text="[error: web_search requires at least one non-empty query]")

    providers = _build_providers(cfg)
    if not providers:
        return ToolResult(
            text=(
                "[error: no search provider configured — set SEARXNG_URL, "
                "BRAVE_SEARCH_API_KEY, or EXA_API_KEY (or config.skills.web_research)]"
            )
        )

    options = _build_options(
        cfg,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        time_range=time_range,
        search_depth=search_depth,
        search_type=search_type,
        max_results=max_results,
    )
    results, used, last_error = await _search_via_providers(ctx, providers, query_list, options)
    if not used and last_error is not None:
        return ToolResult(text=f"[error: all search providers failed: {last_error}]")

    final = cap_per_domain(results, options.max_per_domain)[: options.max_results]
    if not final:
        return ToolResult(
            text=f"No results from {used or 'search'} for {len(query_list)} queries.",
            data={"provider": used, "queries": query_list, "result_count": 0},
        )
    header = f"{len(final)} results ({used}, {len(query_list)} queries, RRF-merged):"
    return ToolResult(
        text=f"{header}\n{_render(final)}",
        data={"provider": used, "queries": query_list, "result_count": len(final)},
    )


def _fetch_config() -> FetchConfig:
    sc = _skill_config.get()
    return FetchConfig(
        timeout_sec=sc.fetch_timeout_sec,
        max_bytes=sc.max_bytes,
        exa_api_key=sc.exa_api_key,
        exa_api_url=sc.exa_api_url,
        exa_max_age_hours=sc.exa_max_age_hours,
        exa_livecrawl_timeout_sec=sc.exa_livecrawl_timeout_sec,
        exa_include_links=sc.exa_include_links,
        exa_max_links=sc.exa_max_links,
        exa_subpages=sc.exa_subpages,
        exa_subpage_target=sc.exa_subpage_target,
        browser_endpoint_url=sc.browser_endpoint_url,
        browser_cdp_url=sc.browser_cdp_url,
    )


@dataclass
class _PageContent:
    """Fetched page converted to model-facing text plus link metadata."""

    page: FetchedPage
    text: str
    title: str
    links: list[dict]
    kind: str  # "pdf" | "html"


async def _fetch_content(url: str, *, use_browser: bool = False) -> _PageContent:
    """Fetch ``url`` and convert it to Markdown (HTML) or plain text (PDF)."""
    page = await fetch_page(url, _fetch_config(), use_browser=use_browser)
    if is_pdf(page.body, page.content_type):
        text = pdf_to_text(page.body)
        if not text.strip():
            raise FetchError("the PDF contained no extractable text")
        return _PageContent(page=page, text=text, title=page.title, links=[], kind="pdf")
    markdown, title, links = html_to_markdown(page.body.decode("utf-8", errors="replace"), page.url)
    if page.links is not None:
        # Exa supplied links with the text; prefer them over re-harvesting.
        links = page.links
    return _PageContent(page=page, text=markdown, title=title or page.title, links=links, kind="html")


def _error_result(exc: Exception) -> ToolResult:
    return ToolResult(text=f"[error: {exc}]")


async def tool_web_extract_markdown(ctx: "Context", url: str, use_browser: bool = False) -> ToolResult:
    """Read a web page or PDF as clean Markdown, with title and outgoing links."""
    log.info("[tool:web_extract_markdown] url=%s use_browser=%s", url, use_browser)
    try:
        content = await _fetch_content(url, use_browser=use_browser)
    except FetchError as exc:
        return _error_result(exc)
    except Exception as exc:
        log.exception("web_extract_markdown failed for %s", url)
        return _error_result(exc)

    text = content.text
    truncated = len(text) > MAX_MARKDOWN_CHARS
    if truncated:
        text = text[:MAX_MARKDOWN_CHARS] + f"\n\n[truncated at {MAX_MARKDOWN_CHARS} chars]"
    links = content.links
    return ToolResult(
        text=text,
        data={
            "url": content.page.url,
            "source": content.page.source,
            "content_kind": content.kind,
            "title": content.title or None,
            "markdown_chars": len(content.text),
            "links": links[:100],
            "links_truncated": len(links) > 100,
            "markdown_truncated": truncated,
        },
    )


async def _llm_tool(ctx: "Context", url: str, json_schema: dict, instructions: str | None) -> ToolResult:
    """Shared body of web_extract_json / web_generate."""
    try:
        content = await _fetch_content(url)
    except FetchError as exc:
        return _error_result(exc)
    except Exception as exc:
        log.exception("web research LLM tool fetch failed for %s", url)
        return _error_result(exc)

    sc = _skill_config.get()
    try:
        result = await llm_extract_json(
            ctx.config,
            content.text,
            json_schema,
            instructions=instructions,
            model_name=sc.model_name,
        )
    except ExtractionError as exc:
        return _error_result(exc)
    except Exception as exc:
        log.exception("LLM extraction failed for %s", url)
        return _error_result(exc)

    return ToolResult(
        text=json.dumps(result, indent=2),
        data={
            "url": content.page.url,
            "source": content.page.source,
            "content_kind": content.kind,
            "title": content.title or None,
            "result": result,
        },
    )


async def tool_web_extract_json(ctx: "Context", url: str, json_schema: dict) -> ToolResult:
    """Extract schema-constrained JSON from a web page or PDF via the LLM layer."""
    log.info("[tool:web_extract_json] url=%s schema_keys=%s", url, sorted((json_schema or {}).keys()))
    result = await _llm_tool(ctx, url, json_schema, instructions=None)
    if result.widget is None and not result.text.startswith("[error"):
        # Surface the extracted object as an inline collapsible JSON tree.
        value = (result.data or {}).get("result")
        if isinstance(value, (dict, list)):
            result.widget = WidgetRequest(
                widget_type="json_view",
                data={"value": value, "expand_depth": 1},
                target="inline",
            )
    return result


async def tool_web_generate(ctx: "Context", url: str, json_schema: dict, instructions: str) -> ToolResult:
    """Transform web/PDF content into schema-shaped JSON using LLM instructions."""
    log.info("[tool:web_generate] url=%s instructions=%.80s", url, instructions)
    return await _llm_tool(ctx, url, json_schema, instructions=instructions)


async def tool_web_research(ctx: "Context", query: str, mode: str = "balanced") -> ToolResult:
    """Iterative multi-phase deep research producing a cited Markdown report (#2619)."""
    log.info("[tool:web_research] mode=%s query=%.120s", mode, query or "")
    cfg = _skill_config.get()
    providers = _build_providers(cfg)
    return await research.run_research(
        ctx,
        query or "",
        mode=mode,
        cfg=cfg,
        providers=providers,
        fetch_config=_fetch_config(),
    )


# -- Registration --------------------------------------------------------------

TOOLS = {
    "web_search": tool_web_search,
    "web_research": tool_web_research,
    "web_extract_markdown": tool_web_extract_markdown,
    "web_extract_json": tool_web_extract_json,
    "web_generate": tool_web_generate,
}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "writes": False,
        "function": {
            "name": "web_search",
            "description": (
                "Search the web using the configured search backend(s) (SearXNG, Brave, or Exa). "
                "Pass one or more query variants: they run concurrently and their results are "
                "fused with Reciprocal Rank Fusion, so diverse phrasings improve coverage. "
                "Returns ranked results with URL, title, and snippet (plus inline passages at "
                "search_depth='deep'), capped per domain for source diversity. Prefer this for "
                "fact-finding and research lookups; use web_fetch or tabstack tools to read a "
                "specific URL."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "One or more query variants (max 8). Use 2-4 diverse phrasings for "
                            "research questions; a single query for quick lookups."
                        ),
                    },
                    "include_domains": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional domain allowlist, e.g. ['docs.python.org', 'github.com'].",
                    },
                    "exclude_domains": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional domain blocklist.",
                    },
                    "time_range": {
                        "type": "string",
                        "description": (
                            "Optional freshness window: 'day', 'week', 'month', or 'year', or a "
                            "date range 'YYYY-MM-DD..YYYY-MM-DD'."
                        ),
                    },
                    "search_depth": {
                        "type": "string",
                        "enum": ["lite", "balanced", "deep"],
                        "description": (
                            "lite = fastest tier, snippets only; balanced (default) = snippets; "
                            "deep = also fetch inline passages/content where the provider supports it."
                        ),
                    },
                    "search_type": {
                        "type": "string",
                        "enum": ["web", "news"],
                        "description": "web (default) or news (routes Brave to its news endpoint with freshness).",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Optional cap on the final result count (default from skill config).",
                    },
                },
                "required": ["queries"],
            },
        },
    },
    {
        "type": "function",
        "writes": False,
        # Multi-phase pipeline: planning + up to 5 iterations of
        # search/fetch/analyze + outline/writing (+ judge revisions in deep
        # mode). Several LLM round-trips — no wall-clock cap.
        "timeout": None,
        "function": {
            "name": "web_research",
            "description": (
                "Run an iterative multi-phase deep-research pipeline and return a cited "
                "Markdown report: it plans sub-questions, searches across the configured "
                "providers, fetches and analyzes pages, follows high-value links, checks "
                "coverage gaps, and writes a report whose claims cite numbered sources "
                "(deep mode adds a verification-judge pass). Prefer this for thorough "
                "multi-source investigations ('deep dive on X', 'research X with a cited "
                "report'); use web_search for a quick single-shot lookup and "
                "web_extract_markdown to read one known URL. URLs included in the query "
                "are prefetched and analyzed up front. mode: fast (1 iteration), balanced "
                "(up to 3), deep (up to 5 + judge review)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "The research question in natural language. Any http(s) URLs in "
                            "it are fetched and analyzed first and removed from the search "
                            "queries."
                        ),
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["fast", "balanced", "deep"],
                        "description": (
                            "Work budget: fast = 1 iteration, no link following; balanced = "
                            "up to 3 iterations with aggregated second-hop links (default); "
                            "deep = up to 5 iterations plus a verification-judge revision "
                            "pass. Report length is bounded by the planner's inferred query "
                            "complexity, not the mode."
                        ),
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "writes": False,
        "function": {
            "name": "web_extract_markdown",
            "description": (
                "Read a web page or PDF and return its content as clean Markdown, plus the page "
                "title and normalized outgoing links (url, anchor_text, context) in structured "
                "data for follow-up research. Local-first: fetches directly, with optional Exa "
                "and remote-browser fallbacks when configured. Prefer this over web_fetch for "
                "readable articles, documentation, and PDFs; use the links in the structured "
                "data to hop to related pages without re-fetching."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "URL of the web page or PDF to read.",
                    },
                    "use_browser": {
                        "type": "boolean",
                        "description": (
                            "Prefer the configured remote-browser endpoint over a direct fetch "
                            "(for JS-heavy sites). Falls back to direct fetch when no endpoint "
                            "is configured. Default false."
                        ),
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "writes": False,
        # Fetch (<= ~90s across tiers) + an LLM completion can exceed the
        # 180s default tool timeout on slow models.
        "timeout": 600,
        "function": {
            "name": "web_extract_json",
            "description": (
                "Extract structured data from a web page or PDF as JSON conforming to the given "
                "JSON Schema, using the local LLM layer. The result is validated against the "
                "schema and shown inline as a collapsible JSON tree. Best for prices, product "
                "details, tables, invoices, and lists."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "URL of the page or PDF to extract from.",
                    },
                    "json_schema": {
                        "type": "object",
                        "description": "JSON Schema defining the structure of data to extract.",
                    },
                },
                "required": ["url", "json_schema"],
            },
        },
    },
    {
        "type": "function",
        "writes": False,
        "timeout": 600,
        "function": {
            "name": "web_generate",
            "description": (
                "Transform web page or PDF content into JSON with a custom shape using "
                "natural-language instructions (summaries, categorization, sentiment, "
                "reformatting). Unlike web_extract_json, which pulls existing data, this "
                "creates new content from the page. Slower due to LLM processing."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "URL of the page or PDF to transform.",
                    },
                    "json_schema": {
                        "type": "object",
                        "description": "JSON Schema defining the output structure.",
                    },
                    "instructions": {
                        "type": "string",
                        "description": "Natural-language instructions for transforming the content.",
                    },
                },
                "required": ["url", "json_schema", "instructions"],
            },
        },
    },
]

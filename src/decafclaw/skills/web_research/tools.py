"""web_research skill — pluggable web search with RRF merging (#2617).

Exposes ``web_search`` backed by SearXNG, Brave Search, and/or Exa. The tool
fans queries out concurrently, merges per-query results with Reciprocal Rank
Fusion, caps results per domain for source diversity, and falls through a
configurable provider order when a backend fails.
"""

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from decafclaw.media import ToolResult
from decafclaw.skill_state import skill_state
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


_skill_config = skill_state(SkillConfig())


def init(config: Any, skill_config: SkillConfig) -> None:
    """Store the resolved skill config. Called by the skill loader on activation."""
    _skill_config.init(skill_config)
    log.info(
        "web_research configured (providers: %s)",
        ", ".join(p.name for p in _build_providers(skill_config)) or "none",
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


# -- Registration --------------------------------------------------------------

TOOLS = {"web_search": tool_web_search}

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
    }
]

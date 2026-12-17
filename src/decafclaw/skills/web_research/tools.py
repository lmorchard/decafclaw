"""web_research skill — local-first web/PDF reading and LLM-backed JSON tools (#2618).

Three tools:
- ``web_extract_markdown(url, use_browser=False)`` — clean Markdown + title +
  normalized outgoing links (structured ``ToolResult.data`` for multi-hop
  research).
- ``web_extract_json(url, json_schema)`` — Markdown/text through DecafClaw's
  LLM layer with schema validation; inline ``json_view`` widget.
- ``web_generate(url, json_schema, instructions)`` — instruction-driven
  transformation of the page content into schema-shaped JSON.

Fetch tiers (see ``fetch.py``): direct httpx -> optional Exa ``/contents``
(``EXA_API_KEY``) -> optional remote-browser endpoint. No API key is required
for the direct tier.
"""

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from decafclaw.media import ToolResult, WidgetRequest
from decafclaw.skills.web_research.convert import html_to_markdown, is_pdf, pdf_to_text
from decafclaw.skills.web_research.fetch import FetchConfig, FetchError, FetchedPage, fetch_page
from decafclaw.skills.web_research.llm_extract import ExtractionError, llm_extract_json

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Cap on model-visible Markdown text (payload-size guard; the fetch byte cap
# still bounds what is downloaded).
MAX_MARKDOWN_CHARS = 200_000

_skill_config: "SkillConfig | None" = None


@dataclass
class SkillConfig:
    exa_api_key: str = field(default="", metadata={"secret": True, "env_alias": "EXA_API_KEY"})
    exa_api_url: str = field(default="https://api.exa.ai", metadata={"env_alias": "WEB_RESEARCH_EXA_API_URL"})
    exa_max_age_hours: int = field(default=24, metadata={"env_alias": "WEB_RESEARCH_EXA_MAX_AGE_HOURS"})
    exa_livecrawl_timeout_sec: float = field(
        default=20.0, metadata={"env_alias": "WEB_RESEARCH_EXA_LIVECRAWL_TIMEOUT_SEC"}
    )
    exa_include_links: bool = field(default=True, metadata={"env_alias": "WEB_RESEARCH_EXA_INCLUDE_LINKS"})
    exa_subpages: int = field(default=0, metadata={"env_alias": "WEB_RESEARCH_EXA_SUBPAGES"})
    exa_subpage_target: str = field(default="", metadata={"env_alias": "WEB_RESEARCH_EXA_SUBPAGE_TARGET"})
    browser_endpoint_url: str = field(default="", metadata={"env_alias": "WEB_RESEARCH_BROWSER_URL"})
    model_name: str = field(default="", metadata={"env_alias": "WEB_RESEARCH_MODEL"})
    fetch_timeout_sec: float = field(default=30.0, metadata={"env_alias": "WEB_RESEARCH_FETCH_TIMEOUT_SEC"})
    max_bytes: int = field(default=5_000_000, metadata={"env_alias": "WEB_RESEARCH_MAX_BYTES"})


def init(config, skill_config: SkillConfig) -> None:
    """Store the resolved SkillConfig. Called by the skill loader on activation."""
    global _skill_config
    _skill_config = skill_config
    log.info(
        "web_research initialized (exa=%s, browser_endpoint=%s, model=%s)",
        bool(skill_config.exa_api_key),
        skill_config.browser_endpoint_url or "(none)",
        skill_config.model_name or "(default)",
    )


def _fetch_config() -> FetchConfig:
    sc = _skill_config if _skill_config is not None else SkillConfig()
    return FetchConfig(
        timeout_sec=sc.fetch_timeout_sec,
        max_bytes=sc.max_bytes,
        exa_api_key=sc.exa_api_key,
        exa_api_url=sc.exa_api_url,
        exa_max_age_hours=sc.exa_max_age_hours,
        exa_livecrawl_timeout_sec=sc.exa_livecrawl_timeout_sec,
        exa_include_links=sc.exa_include_links,
        exa_subpages=sc.exa_subpages,
        exa_subpage_target=sc.exa_subpage_target,
        browser_endpoint_url=sc.browser_endpoint_url,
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

    sc = _skill_config if _skill_config is not None else SkillConfig()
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


TOOLS = {
    "web_extract_markdown": tool_web_extract_markdown,
    "web_extract_json": tool_web_extract_json,
    "web_generate": tool_web_generate,
}

TOOL_DEFINITIONS = [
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

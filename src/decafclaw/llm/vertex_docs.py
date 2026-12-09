"""Vertex model capability metadata derived from Google's official .md.txt docs (#2320).

Vertex's ``aiplatform`` metadata endpoint reports only ``name``/``versionId``/
``launchStage`` — no token limits, thinking levels, or modalities — and
``generativelanguage.googleapis.com`` refuses service-account credentials.
Google's docs sites publish Markdown alternates (``.md.txt``) over plain
HTTP GET that carry the capability tables instead:

- ``https://docs.cloud.google.com/gemini/platform/models/capabilities/thinking.md.txt``
  — the canonical thinking-support index: model-page links, supported
  ``thinking_level`` values, and defaults.
- ``https://docs.cloud.google.com/gemini/platform/models/gemini/<slug>.md.txt``
  — per-model pages declaring ``Model ID``, context window, maximum output
  tokens, modalities, and capability rows.

This module scrapes those pages, validates the result, and persists it to
``data/{agent_id}/vertex_models_cache.json`` (a TTL-gated sibling of
``model_catalog.json``). Everything fails open: a fetch error, an HTTP 404,
or a doc layout change that parses to nothing keeps the previous cache,
and with no cache on disk the provider falls back to its curated static
list. Parsing is pure string-in/string-out so tests run entirely against
committed fixture snapshots (``tests/fixtures/vertex_docs/``).
"""

import asyncio
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

log = logging.getLogger(__name__)

THINKING_INDEX_URL = "https://docs.cloud.google.com/gemini/platform/models/capabilities/thinking.md.txt"
MODEL_PAGE_URL_PREFIX = "https://docs.cloud.google.com/gemini/platform/models/gemini/"
CACHE_FILENAME = "vertex_models_cache.json"
# Repeated catalog refreshes reuse a cached scrape for this long; an
# explicit refresh past the TTL (or deleting the cache file) updates it.
CACHE_TTL_SEC = 24 * 3600
# Bounded fan-out for the per-model page fetches (~30 pages per refresh).
_MAX_PARALLEL_FETCHES = 6

_MULTILINE = re.MULTILINE
_MODEL_PAGE_LINK_RE = re.compile(
    r"\[([^\]]+)\]\((https://docs\.cloud\.google\.com/gemini/platform/models/gemini/[^)\s#]+)(#[^)\s]*)?\)"
)
_BACKTICKED_LEVEL_RE = re.compile(r"`([A-Z][A-Z0-9_]*)`")
_LEVEL_SHAPE_RE = re.compile(r"[A-Z][A-Z0-9_]*")
_MODEL_ID_ROW_RE = re.compile(r"^\|\s*Model ID\s*\|(.*)$", _MULTILINE)
_CONTEXT_WINDOW_RE = re.compile(r"^\|\s*Token limits\s*\|\s*Context window\s*\|\s*([\d][\d,]*)\s*\|", _MULTILINE)
_MAX_OUTPUT_RE = re.compile(r"^\|\s*Token limits\s*\|\s*Maximum output tokens\s*\|\s*([\d][\d,]*)\s*\|", _MULTILINE)
_MODALITIES_ROW_RE = re.compile(r"^\|\s*Modalities\s*\|([^|]*)\|", _MULTILINE)
_MODALITY_TOKEN_RE = re.compile(r"([A-Za-z]+) Input (and output|only)")


@dataclass
class ThinkingTableRow:
    """One model's thinking support as declared by the index page."""

    page_url: str
    display_name: str
    levels: tuple[str, ...]
    default_level: str


@dataclass
class ParsedModelPage:
    """Capability facts extracted from one per-model ``.md.txt`` page."""

    id: str
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_modalities: tuple[str, ...] = ()
    output_modalities: tuple[str, ...] = ()
    supports_thinking: bool | None = None
    supports_function_calling: bool | None = None


@dataclass
class CachedVertexModel:
    """One model's persisted capability metadata (cache entry)."""

    id: str
    page_url: str = ""
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_modalities: tuple[str, ...] = ()
    output_modalities: tuple[str, ...] = ()
    thinking_levels: tuple[str, ...] = ()
    default_thinking_level: str = ""
    supports_thinking: bool = False
    supports_function_calling: bool | None = None


@dataclass
class VertexModelsCache:
    """Root cache document: when it was fetched, from where, and what."""

    fetched_at: str = ""
    sources: list[str] = field(default_factory=list)
    models: dict[str, CachedVertexModel] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Pure parsing (testable against fixture snapshots; no I/O here)
# ---------------------------------------------------------------------------


def parse_thinking_index(text: str) -> dict[str, ThinkingTableRow]:
    """Parse the thinking.md.txt index into rows keyed by model-page URL.

    Two link collections feed the result: the "Supported models" bullet
    list (every thinking-capable model, including the ``thinking_budget``
    era Gemini 2.5 models that have no ``thinking_level`` values) and the
    canonical table (levels + default per model). A page linked only from
    the list yields empty ``levels``/``default_level``.

    URL fragments (``#cyber`` variants that share a page) are stripped;
    when the same page is linked more than once, the richest row wins:
    levels beat no levels, and a canonical (fragment-less) link beats a
    fragment variant at equal richness.
    """
    found: dict[str, tuple[tuple[int, int], ThinkingTableRow]] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") and not stripped.startswith("-"):
            continue
        link = _MODEL_PAGE_LINK_RE.search(stripped)
        if not link:
            continue
        display_name = link.group(1)
        url = link.group(2)
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        levels_cell = cells[1] if len(cells) > 1 else ""
        default_cell = cells[2] if len(cells) > 2 else ""
        levels = tuple(_BACKTICKED_LEVEL_RE.findall(levels_cell))
        defaults = _BACKTICKED_LEVEL_RE.findall(default_cell)
        row = ThinkingTableRow(
            page_url=url,
            display_name=display_name,
            levels=levels,
            default_level=defaults[0] if defaults else "",
        )
        # Richer rows win: levels over none, canonical over "#cyber"-style
        # fragment variants. Ties keep the first occurrence.
        score = (1 if levels else 0, 0 if link.group(3) else 1)
        prev = found.get(url)
        if prev is None or score > prev[0]:
            found[url] = (score, row)
    return {url: row for url, (_, row) in found.items()}


def _capability_status(text: str, capability: str) -> bool | None:
    """Read a ``- [Name](link) Supported`` capability cell as True/False."""
    match = re.search(
        rf"\[{re.escape(capability)}\]\([^)]*\)\s*(?:Preview feature\s+)?(Not supported|Supported)",
        text,
    )
    if not match:
        return None
    return match.group(1) == "Supported"


def parse_model_page(text: str) -> ParsedModelPage | None:
    """Parse one per-model ``.md.txt`` page, or None when the layout changed.

    Extracts the backticked ``Model ID`` from the first ``Model ID`` row,
    the ``Context window`` and ``Maximum output tokens`` cells, the
    ``Modalities`` row (``Text Input and output`` vs ``Image Input only``
    shapes), and the Thinking / Function calling capability cells. A page
    with no ``Model ID`` row parses to None — the caller skips it rather
    than guessing.
    """
    id_row = _MODEL_ID_ROW_RE.search(text)
    if not id_row:
        return None
    ids = re.findall(r"`([^`]+)`", id_row.group(1))
    if not ids or not ids[0].strip():
        return None

    page = ParsedModelPage(id=ids[0].strip())

    context = _CONTEXT_WINDOW_RE.search(text)
    if context:
        page.context_window = int(context.group(1).replace(",", ""))
    output = _MAX_OUTPUT_RE.search(text)
    if output:
        page.max_output_tokens = int(output.group(1).replace(",", ""))

    modalities = _MODALITIES_ROW_RE.search(text)
    if modalities:
        inputs: list[str] = []
        outputs: list[str] = []
        for name, kind in _MODALITY_TOKEN_RE.findall(modalities.group(1)):
            lowered = name.lower()
            if lowered not in inputs:
                inputs.append(lowered)
            if kind == "and output" and lowered not in outputs:
                outputs.append(lowered)
        page.input_modalities = tuple(inputs)
        page.output_modalities = tuple(outputs)

    page.supports_thinking = _capability_status(text, "Thinking")
    page.supports_function_calling = _capability_status(text, "Function calling")
    return page


# ---------------------------------------------------------------------------
# Cache persistence (fail-open: never raises)
# ---------------------------------------------------------------------------


def cache_file_path(data_dir: Path | str) -> Path:
    """Cache location: ``{data_dir}/vertex_models_cache.json``."""
    return Path(data_dir) / CACHE_FILENAME


def _positive_int(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def _level_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    levels = []
    for item in raw:
        if isinstance(item, str) and _LEVEL_SHAPE_RE.fullmatch(item):
            levels.append(item)
    return tuple(levels)


def _string_tuple(raw: Any) -> tuple[str, ...]:
    """Coerce a serialized list back to a tuple of non-empty strings."""
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in raw if isinstance(item, str) and item)


def _model_from_entry(raw: Any) -> CachedVertexModel | None:
    """Validate one serialized cache entry; None when it is not usable."""
    if not isinstance(raw, dict):
        return None
    model_id = raw.get("id")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    default_level = raw.get("default_thinking_level")
    levels = _level_tuple(raw.get("thinking_levels"))
    if isinstance(default_level, str) and not _LEVEL_SHAPE_RE.fullmatch(default_level):
        default_level = ""
    supports_thinking = raw.get("supports_thinking")
    supports_function_calling = raw.get("supports_function_calling")
    page_url = raw.get("page_url")
    return CachedVertexModel(
        id=model_id.strip(),
        page_url=page_url if isinstance(page_url, str) else "",
        context_window=_positive_int(raw.get("context_window")),
        max_output_tokens=_positive_int(raw.get("max_output_tokens")),
        input_modalities=_string_tuple(raw.get("input_modalities")),
        output_modalities=_string_tuple(raw.get("output_modalities")),
        thinking_levels=levels,
        default_thinking_level=default_level if isinstance(default_level, str) else "",
        supports_thinking=supports_thinking is True,
        supports_function_calling=supports_function_calling if isinstance(supports_function_calling, bool) else None,
    )


def load_vertex_cache(path: Path | str) -> VertexModelsCache | None:
    """Load the cache file, or None when missing/unreadable/malformed.

    Individual invalid entries are dropped; the rest survive. A cache
    that loads with zero models is treated as unusable by callers.
    """
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:
        log.warning("Vertex docs cache unreadable (%s): %s", path, exc)
        return None
    if not isinstance(raw, dict):
        log.warning("Vertex docs cache %s is not a JSON object; ignoring", path)
        return None
    models: dict[str, CachedVertexModel] = {}
    raw_models = raw.get("models")
    if isinstance(raw_models, dict):
        for entry in raw_models.values():
            model = _model_from_entry(entry)
            if model is not None:
                models[model.id] = model
    fetched_at = raw.get("fetched_at")
    sources = raw.get("sources")
    return VertexModelsCache(
        fetched_at=fetched_at if isinstance(fetched_at, str) else "",
        sources=[source for source in sources if isinstance(source, str)] if isinstance(sources, list) else [],
        models=models,
    )


def save_vertex_cache(path: Path | str, cache: VertexModelsCache) -> bool:
    """Write the cache atomically. Failures log a warning; never raise."""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "fetched_at": cache.fetched_at,
            "sources": cache.sources,
            "models": {model_id: asdict(model) for model_id, model in cache.models.items()},
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception as exc:
        log.warning("Failed to save Vertex docs cache %s: %s", path, exc)
        return False


def cache_is_fresh(cache: VertexModelsCache, *, ttl_sec: int, now: datetime | None = None) -> bool:
    """True when ``cache`` was fetched within ``ttl_sec`` of ``now``.

    A missing, unparseable, or empty ``fetched_at`` is stale.
    """
    if not cache.fetched_at or not cache.models:
        return False
    try:
        fetched = datetime.fromisoformat(cache.fetched_at)
    except ValueError:
        return False
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    return (current - fetched).total_seconds() < ttl_sec


# ---------------------------------------------------------------------------
# Refresh orchestration (fail-open)
# ---------------------------------------------------------------------------


async def _http_fetch(url: str, timeout: float) -> str | None:
    """GET one docs URL; None on any transport/HTTP failure."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url)
    except Exception as exc:
        log.warning("Vertex docs fetch failed for %s: %s", url, exc)
        return None
    if resp.status_code != 200:
        log.warning("Vertex docs fetch for %s returned HTTP %d", url, resp.status_code)
        return None
    return resp.text


async def refresh_vertex_models_cache(
    data_dir: Path | str,
    *,
    ttl_sec: int = CACHE_TTL_SEC,
    timeout: float = 30.0,
    fetch: Callable[[str], Awaitable[str | None]] | None = None,
    now: datetime | None = None,
) -> VertexModelsCache | None:
    """Return a usable cache, or None. Never raises (#2320 fail-open).

    A fresh cache short-circuits the network. Otherwise the index and its
    model pages are fetched (bounded concurrency), parsed, and validated:
    a fetch failure, an empty parse, or an all-invalid result logs a
    warning and keeps the previous cache — even a stale one, so an outage
    degrades to old metadata instead of the static fallback. Only when no
    usable cache exists at all does the caller fall through to the static
    list. ``fetch`` injects the transport for tests.
    """
    path = cache_file_path(data_dir)
    existing = load_vertex_cache(path)
    current = now or datetime.now(timezone.utc)
    if existing is not None and cache_is_fresh(existing, ttl_sec=ttl_sec, now=current):
        return existing

    # Read _http_fetch through the module global at call time so tests can
    # monkeypatch it (same pattern as the registry's function-level imports).
    if fetch is not None:

        async def do_fetch(url: str) -> str | None:
            return await fetch(url)

    else:

        async def do_fetch(url: str) -> str | None:
            return await _http_fetch(url, timeout)

    def keep_previous() -> VertexModelsCache | None:
        if existing is not None and existing.models:
            return existing
        return None

    index_text = await do_fetch(THINKING_INDEX_URL)
    if index_text is None:
        log.warning(
            "Vertex docs index unavailable; %s",
            "keeping previous cache" if existing and existing.models else "no usable cache",
        )
        return keep_previous()
    rows = parse_thinking_index(index_text)
    if not rows:
        log.warning("Vertex docs index parsed to zero model rows (layout change?); keeping previous cache")
        return keep_previous()

    urls = sorted(rows)
    semaphore = asyncio.Semaphore(_MAX_PARALLEL_FETCHES)

    async def fetch_one(url: str) -> str | None:
        async with semaphore:
            return await do_fetch(url)

    pages = await asyncio.gather(*(fetch_one(url) for url in urls))

    models: dict[str, CachedVertexModel] = {}
    sources = [THINKING_INDEX_URL]
    for url, text in zip(urls, pages):
        if text is None:
            continue
        page = parse_model_page(text)
        if page is None:
            log.warning("Vertex model page %s did not parse (layout change?); skipping", url)
            continue
        row = rows[url]
        sources.append(url)
        models[page.id] = CachedVertexModel(
            id=page.id,
            page_url=url,
            context_window=page.context_window,
            max_output_tokens=page.max_output_tokens,
            input_modalities=page.input_modalities,
            output_modalities=page.output_modalities,
            thinking_levels=row.levels,
            default_thinking_level=row.default_level,
            # The index only lists thinking-capable models; the page's
            # capability cell covers list-only entries (thinking_budget era).
            supports_thinking=bool(row.levels) or bool(page.supports_thinking),
            supports_function_calling=page.supports_function_calling,
        )
    if not models:
        log.warning("Vertex docs scrape produced zero valid models; keeping previous cache")
        return keep_previous()

    cache = VertexModelsCache(fetched_at=current.isoformat(), sources=sources, models=models)
    save_vertex_cache(path, cache)
    return cache

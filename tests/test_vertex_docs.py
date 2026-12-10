"""Vertex .md.txt docs scraper/cache tests (#2320).

Parsing is verified against committed fixture snapshots of Google's
official docs (``tests/fixtures/vertex_docs/``), so no test here touches
the network. The refresh orchestration and provider integration are
covered with an injected fetch callable.
"""

import dataclasses
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from decafclaw.llm.providers.vertex import VertexProvider
from decafclaw.llm.types import DiscoveredModel
from decafclaw.llm.vertex_docs import (
    CACHE_FILENAME,
    THINKING_INDEX_URL,
    CachedVertexModel,
    VertexModelsCache,
    cache_is_fresh,
    load_vertex_cache,
    parse_model_page,
    parse_thinking_index,
    refresh_vertex_models_cache,
    save_vertex_cache,
)
from decafclaw.model_catalog import ModelCatalog, _merge_discovered

FIXTURES = Path(__file__).parent / "fixtures" / "vertex_docs"
NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
MODEL_PAGE = "https://docs.cloud.google.com/gemini/platform/models/gemini/"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def write_cache(data_dir: Path, cache: VertexModelsCache) -> None:
    save_vertex_cache(data_dir / CACHE_FILENAME, cache)


def seed_cache(**overrides) -> VertexModelsCache:
    models = {
        "gemini-4-hydrogen": CachedVertexModel(
            id="gemini-4-hydrogen",
            page_url=f"{MODEL_PAGE}4-hydrogen.md.txt",
            context_window=1_048_576,
            max_output_tokens=1_048_576,
            input_modalities=("text", "image"),
            output_modalities=("text",),
            thinking_levels=("LOW", "MEDIUM", "HIGH", "XHIGH"),
            default_thinking_level="HIGH",
            supports_thinking=True,
        )
    }
    return VertexModelsCache(fetched_at=NOW.isoformat(), sources=[THINKING_INDEX_URL], models=models, **overrides)


# ---------------------------------------------------------------------------
# Parsing: thinking.md.txt index
# ---------------------------------------------------------------------------


def test_parse_thinking_index_extracts_levels_and_defaults():
    rows = parse_thinking_index(fixture("thinking.md.txt"))
    hydrogen = rows[f"{MODEL_PAGE}4-hydrogen.md.txt"]
    assert hydrogen.display_name == "Gemini 4 Hydrogen"
    assert hydrogen.levels == ("LOW", "MEDIUM", "HIGH", "XHIGH")
    assert hydrogen.default_level == "HIGH"
    lite = rows[f"{MODEL_PAGE}3-5-flash-lite.md.txt"]
    assert lite.levels == ("MINIMAL", "LOW", "MEDIUM", "HIGH")
    assert lite.default_level == "MINIMAL"


def test_parse_thinking_index_canonical_row_wins_over_fragment_variant():
    # 4-argon.md.txt is linked twice: the canonical row and a "#cyber"
    # variant with a different default. Both normalize to one key; the
    # fragment-less (canonical) row must win.
    rows = parse_thinking_index(fixture("thinking.md.txt"))
    argon = rows[f"{MODEL_PAGE}4-argon.md.txt"]
    assert argon.display_name == "Gemini 4 Argon"
    assert argon.default_level == "MEDIUM"
    assert argon.levels == ("LOW", "MEDIUM", "HIGH")


def test_parse_thinking_index_covers_list_and_table():
    rows = parse_thinking_index(fixture("thinking.md.txt"))
    # Every key is a models/gemini page URL; headers and separators never appear.
    assert all(url.startswith(MODEL_PAGE) for url in rows)
    # Table rows carry levels + default.
    hydrogen = rows[f"{MODEL_PAGE}4-hydrogen.md.txt"]
    assert hydrogen.levels
    assert hydrogen.default_level
    # The "Supported models" bullet list also covers the thinking_budget
    # era (Gemini 2.5), which has no thinking_level values.
    flash_25 = rows[f"{MODEL_PAGE}2-5-flash.md.txt"]
    assert flash_25.levels == ()
    assert flash_25.default_level == ""


# ---------------------------------------------------------------------------
# Parsing: per-model pages
# ---------------------------------------------------------------------------


def test_parse_model_page_4_hydrogen():
    page = parse_model_page(fixture("4-hydrogen.md.txt"))
    assert page is not None
    assert page.id == "gemini-4-hydrogen"
    assert page.context_window == 1_048_576
    assert page.max_output_tokens == 1_048_576
    assert page.input_modalities == ("text", "image", "audio", "video")
    assert page.output_modalities == ("text",)
    assert page.supports_thinking is True
    assert page.supports_function_calling is True


def test_parse_model_page_3_8_flash():
    page = parse_model_page(fixture("3-8-flash.md.txt"))
    assert page is not None
    assert page.id == "gemini-3.8-flash"
    assert page.context_window == 1_048_576
    assert page.max_output_tokens == 65_536
    assert page.supports_thinking is True


def test_parse_model_page_2_5_flash():
    # 2.5 models think via thinking_budget, not thinking_level, but the
    # page still reports Thinking support.
    page = parse_model_page(fixture("2-5-flash.md.txt"))
    assert page is not None
    assert page.id == "gemini-2.5-flash"
    assert page.max_output_tokens == 65_536
    assert page.supports_thinking is True


def test_parse_model_page_changed_format_returns_none():
    assert parse_model_page("") is None
    assert parse_model_page("# Docs moved\n\nThe page is prose now.\n") is None


# ---------------------------------------------------------------------------
# Cache persistence
# ---------------------------------------------------------------------------


def test_cache_roundtrip(tmp_path):
    path = tmp_path / CACHE_FILENAME
    cache = seed_cache()
    assert save_vertex_cache(path, cache) is True
    loaded = load_vertex_cache(path)
    assert loaded == cache


def test_load_vertex_cache_missing_returns_none(tmp_path):
    assert load_vertex_cache(tmp_path / "nope.json") is None


def test_load_vertex_cache_corrupt_returns_none(tmp_path):
    path = tmp_path / CACHE_FILENAME
    path.write_text("{not json", encoding="utf-8")
    assert load_vertex_cache(path) is None


def test_load_vertex_cache_drops_invalid_entries(tmp_path):
    path = tmp_path / CACHE_FILENAME
    path.write_text(
        json.dumps(
            {
                "fetched_at": NOW.isoformat(),
                "sources": [],
                "models": {
                    "gemini-4-hydrogen": {"id": "gemini-4-hydrogen", "context_window": 1048576},
                    "broken": {"id": "", "context_window": "lots"},
                    "not-a-dict": "gemini-4-hydrogen",
                    # Invalid level strings are dropped field-wise; the rest
                    # of the entry survives.
                    "partly-invalid": {"id": "gemini-3.8-flash", "thinking_levels": ["LOW", "lowercase", 42]},
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_vertex_cache(path)
    assert loaded is not None
    assert set(loaded.models) == {"gemini-4-hydrogen", "gemini-3.8-flash"}
    assert loaded.models["gemini-3.8-flash"].thinking_levels == ("LOW",)


def test_cache_is_fresh_respects_ttl():
    from datetime import timedelta

    cache = seed_cache()
    assert cache_is_fresh(cache, ttl_sec=3600, now=NOW) is True
    older = VertexModelsCache(fetched_at=(NOW - timedelta(hours=2)).isoformat(), models=cache.models)
    assert cache_is_fresh(older, ttl_sec=3 * 3600, now=NOW) is True
    assert cache_is_fresh(older, ttl_sec=1800, now=NOW) is False
    assert cache_is_fresh(VertexModelsCache(fetched_at=""), ttl_sec=3600, now=NOW) is False
    assert cache_is_fresh(VertexModelsCache(fetched_at="not-a-date"), ttl_sec=3600, now=NOW) is False


# ---------------------------------------------------------------------------
# Refresh orchestration (fail-open)
# ---------------------------------------------------------------------------


async def test_refresh_uses_fresh_cache_without_network(tmp_path):
    write_cache(tmp_path, seed_cache())

    async def no_network(url):
        raise AssertionError("fresh cache must not hit the network")

    cache = await refresh_vertex_models_cache(tmp_path, ttl_sec=3600, fetch=no_network, now=NOW)
    assert cache is not None
    assert "gemini-4-hydrogen" in cache.models


async def test_refresh_fetches_and_saves(tmp_path):
    pages = {
        THINKING_INDEX_URL: fixture("thinking.md.txt"),
        f"{MODEL_PAGE}4-hydrogen.md.txt": fixture("4-hydrogen.md.txt"),
        f"{MODEL_PAGE}3-8-flash.md.txt": fixture("3-8-flash.md.txt"),
    }

    async def fetch(url):
        return pages.get(url)

    cache = await refresh_vertex_models_cache(tmp_path, fetch=fetch, now=NOW)
    assert cache is not None
    assert cache.fetched_at == NOW.isoformat()
    assert THINKING_INDEX_URL in cache.sources
    hydrogen = cache.models["gemini-4-hydrogen"]
    assert hydrogen.context_window == 1_048_576
    assert hydrogen.max_output_tokens == 1_048_576
    assert hydrogen.thinking_levels == ("LOW", "MEDIUM", "HIGH", "XHIGH")
    assert hydrogen.default_thinking_level == "HIGH"
    assert hydrogen.supports_thinking is True
    assert "gemini-3.8-flash" in cache.models
    # The cache landed on disk next to the catalog sidecar.
    assert (tmp_path / CACHE_FILENAME).exists()


async def test_refresh_fail_open_on_http_errors(tmp_path):
    async def failing(url):
        return None

    # No cache at all: nothing to preserve, so None (static fallback).
    assert await refresh_vertex_models_cache(tmp_path, fetch=failing, now=NOW) is None

    # A previous cache survives the outage.
    write_cache(tmp_path, seed_cache())
    cache = await refresh_vertex_models_cache(tmp_path, fetch=failing, now=NOW)
    assert cache is not None
    assert set(cache.models) == {"gemini-4-hydrogen"}


async def test_refresh_keeps_cache_on_garbage_parse(tmp_path):
    write_cache(tmp_path, seed_cache())
    before = (tmp_path / CACHE_FILENAME).read_text(encoding="utf-8")

    async def garbage(url):
        return "<html><body>404: Not Found</body></html>"

    cache = await refresh_vertex_models_cache(tmp_path, fetch=garbage, now=NOW)
    assert cache is not None
    assert set(cache.models) == {"gemini-4-hydrogen"}
    # The good cache on disk is not replaced by the garbage parse.
    assert (tmp_path / CACHE_FILENAME).read_text(encoding="utf-8") == before


async def test_refresh_stale_cache_served_when_fetch_fails(tmp_path):
    stale = VertexModelsCache(fetched_at="2020-01-01T00:00:00+00:00", models=seed_cache().models)
    write_cache(tmp_path, stale)

    async def failing(url):
        return None

    cache = await refresh_vertex_models_cache(tmp_path, ttl_sec=3600, fetch=failing, now=NOW)
    assert cache is not None
    assert set(cache.models) == {"gemini-4-hydrogen"}


# ---------------------------------------------------------------------------
# Provider integration
# ---------------------------------------------------------------------------


def test_discover_models_uses_cached_metadata(tmp_path):
    # discover_models() reads the real clock (no `now` injection), so the
    # seeded cache must be fresh relative to now — a fixed timestamp would
    # age past the 24h TTL and turn this into a live-network test.
    fresh = dataclasses.replace(seed_cache(), fetched_at=datetime.now(timezone.utc).isoformat())
    write_cache(tmp_path, fresh)
    provider = VertexProvider(project="p", docs_cache_dir=tmp_path)

    import asyncio

    models = asyncio.run(provider.discover_models())
    by_id = {m.id: m for m in models}
    # Static-list ids keep their live-confirmed status and gain cached metadata.
    hydrogen = by_id["gemini-4-hydrogen"]
    assert hydrogen.confirmed is True
    assert hydrogen.context_window_size == 1_048_576
    assert hydrogen.input_modalities == ("text", "image")
    assert hydrogen.reasoning is True
    assert hydrogen.thinking_levels == ("LOW", "MEDIUM", "HIGH", "XHIGH")
    # Docs-only models join the list but land unconfirmed (never auto-enabled).
    # The seeded cache has no docs-only model, so the static lineup is complete.
    assert len(models) == 7


def test_discover_models_static_fallback_when_cache_unusable(tmp_path, monkeypatch):
    provider = VertexProvider(project="p", docs_cache_dir=tmp_path)

    async def failing(url, timeout=30.0):
        return None

    monkeypatch.setattr("decafclaw.llm.vertex_docs._http_fetch", failing)

    import asyncio

    models = asyncio.run(provider.discover_models())
    assert {m.id for m in models} == {
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
        "gemini-3.8-flash",
        "gemini-4-hydrogen",
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-4-argon",
    }
    for m in models:
        assert m.confirmed is True
        assert m.context_window_size == 1_048_576


def test_discover_models_without_data_dir_stays_static():
    provider = VertexProvider(project="p")

    import asyncio

    models = asyncio.run(provider.discover_models())
    assert models
    for m in models:
        assert m.context_window_size == 1_048_576


# ---------------------------------------------------------------------------
# Catalog carry-through
# ---------------------------------------------------------------------------


def test_merge_discovered_preserves_thinking_metadata():
    catalog = ModelCatalog()
    _merge_discovered(
        catalog,
        "vertex",
        [
            DiscoveredModel(
                id="gemini-4-hydrogen",
                chat=True,
                tools=True,
                context_window_size=1_048_576,
                input_modalities=("text", "image"),
                reasoning=True,
                thinking_levels=("LOW", "HIGH"),
            )
        ],
        "",
    )
    entry = catalog.providers["vertex"].models[0]
    assert entry.reasoning is True
    assert entry.thinking_levels == ("LOW", "HIGH")
    assert entry.input_modalities == ("text", "image")


def test_catalog_coercion_roundtrips_thinking_levels():
    from decafclaw.model_catalog import catalog_from_dict

    catalog = catalog_from_dict(
        {
            "providers": {
                "vertex": {
                    "models": [
                        {
                            "id": "gemini-4-hydrogen",
                            "thinking_levels": ["LOW", "HIGH"],
                            "input_modalities": "text",
                            "reasoning": True,
                        }
                    ]
                }
            }
        }
    )
    entry = catalog.providers["vertex"].models[0]
    assert entry.thinking_levels == ("LOW", "HIGH")
    assert entry.input_modalities == ("text",)
    assert entry.reasoning is True


@pytest.mark.parametrize(
    "name", ["thinking.md.txt", "4-hydrogen.md.txt", "3-8-flash.md.txt", "2-5-flash.md.txt", "4-argon.md.txt"]
)
def test_fixture_snapshots_are_committed(name):
    # Guard against a fixture file being deleted or emptied in a rebase.
    assert len(fixture(name)) > 1000

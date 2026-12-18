"""Tests for the web_research TTL cache (issue #2620).

Proves the acceptance criterion: empty search/fetch responses bypass cache
writes while valid results serve cache hits within TTL. Also covers the
backend/mode key namespacing that keeps snippet results from colliding with
full-page extractions.
"""

import json

import pytest

from decafclaw.media import ToolResult
from decafclaw.web_research import TTLCache, default_cache_path, is_cacheable


@pytest.fixture
def cache(tmp_path):
    return TTLCache(tmp_path / "cache.sqlite3", default_ttl=60)


# -- Acceptance criterion: empty/error responses are never cached ------------


@pytest.mark.parametrize("value", ["", "   ", "\n\t", None])
def test_empty_values_bypass_cache_write(cache, value):
    key = cache.make_key("searxng", "snippet", "query")
    assert cache.set(key, value) is False
    assert cache.get(key) is None


def test_error_string_bypasses_cache_write(cache):
    key = cache.make_key("searxng", "full", "query")
    assert cache.set(key, "[error: rate limited]") is False
    assert cache.get(key) is None


def test_error_mapping_bypasses_cache_write(cache):
    key = cache.make_key("brave", "snippet", "query")
    assert cache.set(key, {"error": "boom", "results": []}) is False
    assert cache.get(key) is None


def test_empty_tool_result_bypasses_cache_write(cache):
    key = cache.make_key("exa", "full", "query")
    assert cache.set(key, ToolResult(text="[error: nope]")) is False
    assert cache.get(key) is None


# -- Acceptance criterion: valid results serve cache hits within TTL ---------


def test_valid_result_is_cached_and_served(cache):
    key = cache.make_key("searxng", "snippet", "query")
    assert cache.set(key, "10 organic results...") is True
    assert cache.get(key) == "10 organic results..."


def test_cache_hit_within_ttl_then_expiry(cache):
    now = [1000.0]
    ttl_cache = TTLCache(cache._db_path, default_ttl=60, clock=lambda: now[0])
    key = ttl_cache.make_key("searxng", "snippet", "query")
    ttl_cache.set(key, "results")
    assert ttl_cache.get(key) == "results"  # hit within TTL
    now[0] += 61
    assert ttl_cache.get(key) is None  # expired


def test_custom_ttl_overrides_default(cache):
    now = [1000.0]
    ttl_cache = TTLCache(cache._db_path, default_ttl=3600, clock=lambda: now[0])
    key = ttl_cache.make_key("k")
    ttl_cache.set(key, "v", ttl=10)
    now[0] += 11
    assert ttl_cache.get(key) is None  # the short per-entry ttl won


# -- Key namespacing by backend/mode ----------------------------------------


def test_make_key_is_deterministic():
    assert TTLCache.make_key("searxng", "snippet", "q") == TTLCache.make_key("searxng", "snippet", "q")


def test_make_key_differs_by_backend_and_mode():
    base = TTLCache.make_key("searxng", "snippet", "query")
    assert TTLCache.make_key("brave", "snippet", "query") != base
    assert TTLCache.make_key("searxng", "full", "query") != base
    assert TTLCache.make_key("searxng", "snippet", "other query") != base


def test_snippet_and_full_page_do_not_collide(cache):
    snippet_key = cache.make_key("searxng", "snippet", "query")
    full_key = cache.make_key("searxng", "full", "query")
    cache.set(snippet_key, "snippet-only")
    # The full-page entry is a different key; the snippet is not served for it.
    assert cache.get(full_key) is None
    cache.set(full_key, "full-page-markdown")
    assert cache.get(snippet_key) == "snippet-only"
    assert cache.get(full_key) == "full-page-markdown"


# -- Structured values, persistence, maintenance ----------------------------


def test_non_string_value_round_trips_as_json(cache):
    key = cache.make_key("exa", "full", "query")
    assert cache.set(key, {"results": [{"url": "https://x/", "score": 0.9}]}) is True
    raw = cache.get(key)
    assert raw is not None
    assert json.loads(raw)["results"][0]["url"] == "https://x/"


def test_cache_persists_across_instances(tmp_path):
    db = tmp_path / "cache.sqlite3"
    first = TTLCache(db, default_ttl=60)
    key = first.make_key("searxng", "snippet", "query")
    first.set(key, "results")
    # A brand-new instance over the same file sees the entry (crash-recoverable).
    second = TTLCache(db, default_ttl=60)
    assert second.get(key) == "results"


def test_purge_expired_removes_only_stale_entries(tmp_path):
    now = [1000.0]
    c = TTLCache(tmp_path / "cache.sqlite3", default_ttl=60, clock=lambda: now[0])
    c.set(c.make_key("a"), "stale", ttl=10)
    c.set(c.make_key("b"), "fresh", ttl=100)
    now[0] += 20
    assert c.purge_expired() == 1
    assert c.get(c.make_key("a")) is None
    assert c.get(c.make_key("b")) == "fresh"


def test_delete_and_clear(cache):
    key = cache.make_key("k")
    cache.set(key, "v")
    cache.delete(key)
    assert cache.get(key) is None
    cache.set(key, "v2")
    cache.clear()
    assert cache.get(key) is None


def test_default_cache_path():
    from pathlib import Path

    assert default_cache_path("/data/agent") == Path("/data/agent/web_research_cache.sqlite3")


# -- is_cacheable contract ---------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, False),
        ("", False),
        ("  ", False),
        ("[error: x]", False),
        ({"error": "boom"}, False),
        ({"error": "", "results": [1]}, True),  # empty error key is not an error
        ("real content", True),
        ({"results": [1, 2]}, True),
        ([{"url": "https://x/"}], True),
        (0, True),  # non-string, non-container values are cacheable
    ],
)
def test_is_cacheable(value, expected):
    assert is_cacheable(value) is expected

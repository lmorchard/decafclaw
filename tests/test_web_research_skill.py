"""Tests for the web_research skill (#2617).

Covers the pluggable search providers (SearXNG, Brave, Exa) with mocked HTTP
(``httpx.MockTransport``): query fan-out with per-query retries, Reciprocal
Rank Fusion merging, per-domain diversity caps, domain allow/block filters,
provider fallback order, and error handling.
"""

import asyncio
import json

import httpx
import pytest

from decafclaw.media import ToolResult
from decafclaw.skills import validate_skill_md
from decafclaw.skills.web_research import providers, tools
from decafclaw.skills.web_research.providers import (
    BraveProvider,
    ExaProvider,
    SearchOptions,
    SearchProviderError,
    SearchResult,
    SearXNGProvider,
    cap_per_domain,
    rrf_merge,
)

# -- HTTP mocking --------------------------------------------------------------


@pytest.fixture
def mock_http(monkeypatch):
    """Replace the provider client factory with a MockTransport-backed client."""

    def _install(handler):
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            providers,
            "_new_client",
            lambda timeout: httpx.AsyncClient(transport=transport),
        )
        return transport

    return _install


@pytest.fixture
def configure():
    """Apply a SkillConfig for the duration of one test."""

    def _apply(**kwargs):
        tools._skill_config.init(tools.SkillConfig(**kwargs))

    return _apply


def _options(**kwargs) -> SearchOptions:
    kwargs.setdefault("retry_backoff_sec", 0.0)
    return SearchOptions(**kwargs)


def _body_text(request: httpx.Request) -> str:
    try:
        return request.content.decode()
    except Exception:
        return ""


def _searxng_results(items):
    return httpx.Response(200, json={"results": items})


def _brave_web_results(items):
    return httpx.Response(200, json={"web": {"results": items}})


def _result(url, title="", provider="p"):
    return SearchResult(url=url, title=title, provider=provider)


# -- RRF merging ---------------------------------------------------------------


def test_rrf_merge_fuses_ranks_across_queries():
    a = [_result("https://x.test/1"), _result("https://x.test/2")]
    b = [_result("https://x.test/2"), _result("https://x.test/3")]
    merged = rrf_merge([a, b])
    urls = [r.url for r in merged]
    # /2 appears in both lists, so it must outrank single-list results.
    assert urls[0] == "https://x.test/2"
    assert set(urls) == {"https://x.test/1", "https://x.test/2", "https://x.test/3"}
    assert merged[0].score > merged[1].score
    # Scores follow the RRF formula 1/(k+rank).
    assert merged[0].score == pytest.approx(1 / 61 + 1 / 62)


def test_rrf_merge_dedupes_same_url():
    a = [_result("https://x.test/1/")]
    b = [_result("https://x.test/1#section")]
    merged = rrf_merge([a, b])
    assert len(merged) == 1
    # Both lists carry the URL at rank 1: 1/(60+1) each.
    assert merged[0].score == pytest.approx(2 / 61)


def test_cap_per_domain_keeps_best_ranked():
    results = [
        _result("https://a.test/1"),
        _result("https://a.test/2"),
        _result("https://a.test/3"),
        _result("https://b.test/1"),
    ]
    kept = cap_per_domain(results, 2)
    assert [r.url for r in kept] == ["https://a.test/1", "https://a.test/2", "https://b.test/1"]


def test_cap_per_domain_disabled_when_non_positive():
    results = [_result("https://a.test/1"), _result("https://a.test/2")]
    assert cap_per_domain(results, 0) == results


# -- Fan-out, concurrency, retries ---------------------------------------------


async def test_fanout_runs_queries_concurrently(mock_http):
    in_flight = 0
    max_in_flight = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0)  # yield so gathered tasks overlap
        in_flight -= 1
        q = request.url.params["q"]
        return _searxng_results([{"url": f"https://x.test/{q}", "title": "t"}])

    mock_http(handler)
    provider = SearXNGProvider("http://searx.test")
    results = await provider.search(["q1", "q2", "q3"], _options())
    assert max_in_flight >= 2  # serial execution would observe exactly 1
    assert len(results) == 3


async def test_per_query_retry_then_success(mock_http):
    calls = {"flaky": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params["q"]
        if q == "flaky":
            calls["flaky"] += 1
            if calls["flaky"] == 1:
                return httpx.Response(503)
        return _searxng_results([{"url": f"https://x.test/{q}", "title": q}])

    mock_http(handler)
    provider = SearXNGProvider("http://searx.test")
    results = await provider.search(["flaky", "steady"], _options(retries=2))
    assert calls["flaky"] == 2
    assert sorted(r.url for r in results) == ["https://x.test/flaky", "https://x.test/steady"]


async def test_non_retryable_status_fails_without_retry(mock_http):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401)

    mock_http(handler)
    provider = SearXNGProvider("http://searx.test")
    with pytest.raises(SearchProviderError):
        await provider.search(["q"], _options(retries=3))
    assert calls["n"] == 1


# -- SearXNG provider -----------------------------------------------------------


async def test_searxng_omits_categories_when_engines_set(mock_http):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return _searxng_results([])

    mock_http(handler)
    provider = SearXNGProvider("http://searx.test", engines=["github", "hackernews"], categories=["general"])
    await provider.search(["query"], _options())
    assert captured["params"]["engines"] == "github,hackernews"
    # SearXNG ignores `engines` when `categories` is set; categories must be
    # omitted so vertical engines are honored.
    assert "categories" not in captured["params"]
    assert captured["params"]["format"] == "json"


async def test_searxng_sends_categories_without_engines(mock_http):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return _searxng_results([])

    mock_http(handler)
    provider = SearXNGProvider("http://searx.test", categories=["images"])
    await provider.search(["query"], _options())
    assert captured["params"]["categories"] == "images"


async def test_searxng_domain_filters_are_client_side(mock_http):
    def handler(request: httpx.Request) -> httpx.Response:
        return _searxng_results(
            [
                {"url": "https://docs.python.org/3/", "title": "docs"},
                {"url": "https://spam.test/x", "title": "spam"},
                {"url": "https://other.test/y", "title": "other"},
            ]
        )

    mock_http(handler)
    provider = SearXNGProvider("http://searx.test")
    results = await provider.search(["q"], _options(include_domains=["python.org"], exclude_domains=["spam.test"]))
    assert [r.url for r in results] == ["https://docs.python.org/3/"]


async def test_searxng_time_range_passthrough(mock_http):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return _searxng_results([])

    mock_http(handler)
    provider = SearXNGProvider("http://searx.test")
    await provider.search(["q"], _options(time_range="week"))
    assert captured["params"]["time_range"] == "week"


async def test_searxng_parses_results(mock_http):
    def handler(request: httpx.Request) -> httpx.Response:
        return _searxng_results([{"url": "https://x.test/1", "title": "T", "content": "snip"}])

    mock_http(handler)
    provider = SearXNGProvider("http://searx.test")
    results = await provider.search(["q"], _options())
    assert results[0].url == "https://x.test/1"
    assert results[0].title == "T"
    assert results[0].snippet == "snip"
    assert results[0].provider == "searxng"


# -- Brave provider --------------------------------------------------------------


async def test_brave_web_search_request_and_parsing(mock_http):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["params"] = dict(request.url.params)
        captured["token"] = request.headers.get("X-Subscription-Token")
        return _brave_web_results([{"url": "https://x.test/1", "title": "T", "description": "d"}])

    mock_http(handler)
    provider = BraveProvider("KEY")
    results = await provider.search(["q"], _options())
    assert captured["path"] == "/res/v1/web/search"
    assert captured["params"]["text_decorations"] == "false"
    assert captured["params"]["operators_fallback"] == "true"
    assert captured["token"] == "KEY"
    assert results[0].url == "https://x.test/1"
    assert results[0].snippet == "d"


async def test_brave_news_endpoint_with_relative_freshness(mock_http):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["params"] = dict(request.url.params)
        return httpx.Response(200, json={"results": []})

    mock_http(handler)
    provider = BraveProvider("KEY")
    await provider.search(["q"], _options(search_type="news", time_range="day"))
    assert captured["path"] == "/res/v1/news/search"
    assert captured["params"]["freshness"] == "pd"


@pytest.mark.parametrize(("time_range", "expected"), [("week", "pw"), ("month", "pm"), ("year", "py")])
async def test_brave_freshness_codes(mock_http, time_range, expected):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return httpx.Response(200, json={"results": []})

    mock_http(handler)
    provider = BraveProvider("KEY")
    await provider.search(["q"], _options(search_type="news", time_range=time_range))
    assert captured["params"]["freshness"] == expected


async def test_brave_news_date_range_freshness(mock_http):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return httpx.Response(200, json={"results": []})

    mock_http(handler)
    provider = BraveProvider("KEY")
    await provider.search(["q"], _options(search_type="news", time_range="2024-01-01..2024-06-01"))
    assert captured["params"]["freshness"] == "2024-01-01to2024-06-01"


async def test_brave_goggles_inline_domain_filtering(mock_http):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return _brave_web_results([])

    mock_http(handler)
    provider = BraveProvider("KEY")
    await provider.search(["q"], _options(include_domains=["good.test"], exclude_domains=["bad.test"]))
    goggles = captured["params"]["goggles"]
    # Real newline separators, not literal backslash-n.
    assert "\n" in goggles
    assert "\\n" not in goggles
    lines = goggles.split("\n")
    assert "-bad.test" in lines
    assert "+good.test" in lines


async def test_brave_llm_context_passages(mock_http):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["method"] = request.method
        captured["body"] = json.loads(_body_text(request))
        return httpx.Response(
            200,
            json={
                "context_results": [
                    {
                        "url": "https://x.test/1",
                        "title": "T",
                        "description": "d",
                        "page": [{"text": "passage one"}, {"text": "passage two"}],
                    }
                ]
            },
        )

    mock_http(handler)
    provider = BraveProvider("KEY", context_max_tokens=1234, context_threshold_mode="strict")
    results = await provider.search(["q"], _options(search_depth="deep"))
    assert captured["method"] == "POST"
    assert captured["path"] == "/res/v1/llm/context"
    assert captured["body"]["maximum_number_of_tokens"] == 1234
    assert captured["body"]["context_threshold_mode"] == "strict"
    assert results[0].passages == ["passage one", "passage two"]


async def test_brave_all_queries_fail_raises(mock_http):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    mock_http(handler)
    provider = BraveProvider("KEY")
    with pytest.raises(SearchProviderError):
        await provider.search(["q1", "q2"], _options(retries=0))


# -- Exa provider -----------------------------------------------------------------


async def _exa_capture(mock_http, provider_kwargs=None, **option_kwargs):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["method"] = request.method
        captured["key"] = request.headers.get("x-api-key")
        captured["body"] = json.loads(_body_text(request))
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://x.test/1",
                        "title": "T",
                        "highlights": ["hl one"],
                        "text": "full text",
                    }
                ]
            },
        )

    mock_http(handler)
    provider = ExaProvider("EXA-KEY", **(provider_kwargs or {}))
    results = await provider.search(["q"], _options(**option_kwargs))
    return captured, results


_EXA_PROVIDER_KWARGS = {
    "highlight_max_characters": 1500,
    "text_max_characters": 3000,
    "text_verbosity": "high",
    "text_exclude_sections": ["comments"],
}


async def test_exa_request_shape_and_tiers(mock_http):
    captured, _ = await _exa_capture(mock_http, provider_kwargs=_EXA_PROVIDER_KWARGS, search_depth="balanced")
    assert captured["path"] == "/search"
    assert captured["method"] == "POST"
    assert captured["key"] == "EXA-KEY"
    body = captured["body"]
    assert body["type"] == "auto"
    assert body["contents"]["highlights"]["maxCharacters"] == 1500
    # Deprecated Exa knobs must never be sent.
    dumped = json.dumps(body)
    for deprecated in ("tokensNum", "livecrawl", "useAutoprompt"):
        assert deprecated not in dumped


async def test_exa_content_text_on_deep(mock_http):
    captured, results = await _exa_capture(mock_http, provider_kwargs=_EXA_PROVIDER_KWARGS, search_depth="deep")
    body = captured["body"]
    assert body["type"] == "deep"
    text = body["contents"]["text"]
    assert text["maxCharacters"] == 3000
    assert text["verbosity"] == "high"
    assert text["excludeSections"] == ["comments"]
    assert results[0].passages == ["full text"]


async def test_exa_lite_tier_omits_max_age_hours(mock_http):
    captured, _ = await _exa_capture(
        mock_http, provider_kwargs=_EXA_PROVIDER_KWARGS, search_depth="lite", time_range="week"
    )
    body = captured["body"]
    assert body["type"] == "lite"
    # Exa returns HTTP 400 for contents.maxAgeHours on the lite tier.
    assert "maxAgeHours" not in body["contents"]
    # Freshness is still expressed, via a published-date start.
    assert "startPublishedDate" in body


async def test_exa_relative_freshness_uses_max_age_hours(mock_http):
    captured, _ = await _exa_capture(mock_http, provider_kwargs=_EXA_PROVIDER_KWARGS, time_range="month")
    assert captured["body"]["contents"]["maxAgeHours"] == 720


async def test_exa_date_range_maps_to_published_dates(mock_http):
    captured, _ = await _exa_capture(
        mock_http, provider_kwargs=_EXA_PROVIDER_KWARGS, time_range="2024-01-01..2024-06-01"
    )
    body = captured["body"]
    assert body["startPublishedDate"] == "2024-01-01"
    assert body["endPublishedDate"] == "2024-06-01"


async def test_exa_domain_filters(mock_http):
    captured, _ = await _exa_capture(
        mock_http,
        provider_kwargs=_EXA_PROVIDER_KWARGS,
        include_domains=["good.test"],
        exclude_domains=["bad.test"],
    )
    body = captured["body"]
    assert body["includeDomains"] == ["good.test"]
    assert body["excludeDomains"] == ["bad.test"]


async def test_exa_parses_highlights_and_text(mock_http):
    _, results = await _exa_capture(mock_http, provider_kwargs=_EXA_PROVIDER_KWARGS)
    assert results[0].url == "https://x.test/1"
    assert results[0].snippet == "hl one"
    assert results[0].provider == "exa"


# -- Tool-level behavior ----------------------------------------------------------


async def test_tool_web_search_end_to_end(ctx, configure, mock_http):
    configure(searxng_url="http://searx.test")

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params["q"]
        return _searxng_results([{"url": f"https://x.test/{q}", "title": f"R {q}"}])

    mock_http(handler)
    result = await tools.tool_web_search(ctx, ["alpha", "beta"])
    assert result.text.startswith("2 results")
    assert "https://x.test/alpha" in result.text
    assert "https://x.test/beta" in result.text
    assert result.data["provider"] == "searxng"
    assert result.data["queries"] == ["alpha", "beta"]


async def test_tool_web_search_requires_queries(ctx, configure, mock_http):
    configure(searxng_url="http://searx.test")
    result = await tools.tool_web_search(ctx, [])
    assert isinstance(result, ToolResult)
    assert result.text.startswith("[error:")


async def test_tool_web_search_no_provider_configured(ctx, configure, mock_http):
    configure()
    result = await tools.tool_web_search(ctx, ["q"])
    assert result.text.startswith("[error:")
    assert "provider" in result.text


async def test_tool_web_search_falls_back_to_secondary_provider(ctx, configure, mock_http):
    configure(
        searxng_url="http://searx.test",
        brave_search_api_key="KEY",
        primary_provider="searxng",
        fallback_providers=["brave"],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "searx.test" in str(request.url):
            return httpx.Response(500)
        return _brave_web_results([{"url": "https://x.test/1", "title": "T"}])

    mock_http(handler)
    result = await tools.tool_web_search(ctx, ["q"])
    assert result.data["provider"] == "brave"
    assert "https://x.test/1" in result.text


async def test_tool_web_search_all_providers_fail(ctx, configure, mock_http):
    configure(searxng_url="http://searx.test", brave_search_api_key="KEY")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    mock_http(handler)
    result = await tools.tool_web_search(ctx, ["q"])
    assert result.text.startswith("[error:")


async def test_tool_web_search_applies_domain_cap_and_max_results(ctx, configure, mock_http):
    configure(searxng_url="http://searx.test", max_per_domain=2)

    def handler(request: httpx.Request) -> httpx.Response:
        return _searxng_results(
            [
                {"url": "https://a.test/1", "title": "1"},
                {"url": "https://a.test/2", "title": "2"},
                {"url": "https://a.test/3", "title": "3"},
                {"url": "https://b.test/1", "title": "4"},
            ]
        )

    mock_http(handler)
    result = await tools.tool_web_search(ctx, ["q"], max_results=3)
    assert "https://a.test/3" not in result.text
    assert "https://b.test/1" in result.text
    assert result.data["result_count"] == 3


def test_skill_md_is_valid():
    from pathlib import Path

    import decafclaw

    skill_md = Path(decafclaw.__file__).parent / "skills" / "web_research" / "SKILL.md"
    validation = validate_skill_md(skill_md)
    assert validation.ok, validation.first_failure()


def test_skill_loads_through_native_tools_loader():
    """The bundled tools.py must load via the real loader (exec'd outside sys.modules)."""
    from pathlib import Path

    import decafclaw
    from decafclaw.skills import SkillInfo
    from decafclaw.tools.native_tools import _load_native_tools

    root = Path(decafclaw.__file__).parent / "skills" / "web_research"
    info = SkillInfo(
        name="web_research",
        description="pluggable web search",
        location=root,
        has_native_tools=True,
        tools_location=root,
        trust_tier="bundled",
    )
    loaded, definitions, _module = _load_native_tools(info)
    assert "web_search" in loaded
    assert definitions and definitions[0]["function"]["name"] == "web_search"


def test_skill_is_discovered(ctx):
    names = {s.name for s in ctx.config.discovered_skills}
    assert "web_research" in names


def test_provider_selection_order_and_auto_detection():
    cfg = tools.SkillConfig(
        primary_provider="exa",
        fallback_providers=["searxng"],
        exa_api_key="E",
        searxng_url="http://searx.test",
    )
    names = [p.name for p in tools._build_providers(cfg)]
    assert names == ["exa", "searxng"]

    # Configured-but-unordered providers are auto-appended.
    cfg2 = tools.SkillConfig(brave_search_api_key="K", exa_api_key="E")
    names2 = [p.name for p in tools._build_providers(cfg2)]
    assert names2 == ["brave", "exa"]

    # Requested but unconfigured providers are skipped, not fatal.
    cfg3 = tools.SkillConfig(primary_provider="nope", exa_api_key="E")
    names3 = [p.name for p in tools._build_providers(cfg3)]
    assert names3 == ["exa"]

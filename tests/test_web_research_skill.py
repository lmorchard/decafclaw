"""Tests for the web_research skill (#2617, #2618).

Covers the pluggable search providers (SearXNG, Brave, Exa) with mocked HTTP
(``httpx.MockTransport``): query fan-out with per-query retries, Reciprocal
Rank Fusion merging, per-domain diversity caps, domain allow/block filters,
provider fallback order, and error handling.

Also covers page/PDF Markdown conversion, the fetch tiers, and the
LLM-backed JSON extract/generate tools. No external API keys or network:
every HTTP tier is served by ``httpx.MockTransport`` and the LLM layer by a
monkeypatched ``call_llm``.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

import httpx
import pytest

from decafclaw.media import ToolResult
from decafclaw.skill_state import skill_state
from decafclaw.skills import validate_skill_md
from decafclaw.skills.web_research import convert, fetch, llm_extract, providers, tools
from decafclaw.skills.web_research.fetch import FetchConfig, FetchError, fetch_page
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

ARTICLE_HTML = """
<html>
<head><title>Test Article</title><script>var x = "captcha bypass discussion";</script></head>
<body>
<nav><a href="/home">Home</a><a href="https://other.example.com/x">Other</a></nav>
<article>
<h1>Heading One</h1>
<p>First paragraph with a <a href="/relative/page">relative link</a> and <strong>bold</strong>.</p>
<ul><li>item one</li><li>item two<ul><li>nested</li></ul></li></ul>
<pre><code>print("hi")</code></pre>
<a href="javascript:void(0)">bad</a><a href="mailto:x@y.z">mail</a><a href="#frag">frag</a>
<p>Second paragraph mentioning <a href="/relative/page">the same link again</a>.</p>
</article>
</body>
</html>
"""

JS_SHELL_HTML = (
    "<html><head><title>Hold on</title></head><body><div>Just a moment... checking your browser</div></body></html>"
)


def build_pdf(text: str) -> bytes:
    """Build a minimal valid one-page PDF carrying ``text`` (Helvetica 12pt)."""
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF".encode()
    return bytes(out)


def make_transport(handler):
    return httpx.MockTransport(handler)


def html_response(body: str = ARTICLE_HTML, content_type: str = "text/html; charset=utf-8") -> httpx.Response:
    return httpx.Response(200, text=body, headers={"content-type": content_type})


def ctx_for(config=None) -> MagicMock:
    ctx = MagicMock()
    ctx.config = config if config is not None else SimpleNamespace()
    return ctx


@pytest.fixture
def fresh_skill_config(monkeypatch):
    """Reset the module-level skill config holder and let each test install its own."""
    monkeypatch.setattr(tools, "_skill_config", skill_state(tools.SkillConfig()))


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


# ---------------------------------------------------------------------------
# convert.py — Markdown conversion, links, PDF, shell detection
# ---------------------------------------------------------------------------


class TestHtmlToMarkdown:
    def test_headings_paragraphs_lists_and_code(self):
        md, title, _ = convert.html_to_markdown(ARTICLE_HTML, "https://example.com/blog/post")
        assert title == "Test Article"
        assert "# Heading One" in md
        assert "**bold**" in md
        assert "- item one" in md
        assert "  - nested" in md  # nested list indented
        assert '```\nprint("hi")\n```' in md

    def test_relative_links_resolved_against_base(self):
        md, _, links = convert.html_to_markdown(ARTICLE_HTML, "https://example.com/blog/post")
        assert "[relative link](https://example.com/relative/page)" in md
        urls = [link["url"] for link in links]
        assert "https://example.com/relative/page" in urls
        # Deduplicated: the same href appears twice in the article.
        assert urls.count("https://example.com/relative/page") == 1

    def test_link_metadata_shape(self):
        _, _, links = convert.html_to_markdown(ARTICLE_HTML, "https://example.com/blog/post")
        by_url = {link["url"]: link for link in links}
        assert by_url["https://example.com/relative/page"]["anchor_text"] == "relative link"
        assert "First paragraph" in by_url["https://example.com/relative/page"]["context"]
        assert by_url["https://other.example.com/x"]["anchor_text"] == "Other"

    def test_non_http_schemes_dropped(self):
        _, _, links = convert.html_to_markdown(ARTICLE_HTML, "https://example.com/")
        urls = [link["url"] for link in links]
        assert not any(u.startswith("javascript:") for u in urls)
        assert not any(u.startswith("mailto:") for u in urls)
        assert not any(u.endswith("#frag") for u in urls)

    def test_script_marker_does_not_trigger_shell_detection(self):
        # The <script> block mentions "captcha"; visible-text extraction must
        # ignore it so a real article is not mistaken for an interstitial.
        text = convert.extract_visible_text(ARTICLE_HTML)
        assert not convert.looks_like_js_shell(text)

    def test_links_capped(self):
        many = (
            "<html><body>"
            + "".join(f'<a href="/page/{i}">p{i}</a>' for i in range(convert.MAX_LINKS + 20))
            + "</body></html>"
        )
        _, _, links = convert.html_to_markdown(many, "https://example.com/")
        assert len(links) == convert.MAX_LINKS

    def test_article_preferred_over_body(self):
        html = (
            "<html><body><p>sidebar junk that is long enough to matter</p>"
            "<article><h1>Real</h1><p>The actual article content lives here and is substantial.</p></article>"
            "</body></html>"
        )
        md, _, _ = convert.html_to_markdown(html)
        assert "The actual article content" in md


class TestPdf:
    def test_pdf_to_text(self):
        text = convert.pdf_to_text(build_pdf("Hello PDF world 123"))
        assert "Hello PDF world 123" in text

    def test_is_pdf_detection(self):
        assert convert.is_pdf(build_pdf("x"))
        assert convert.is_pdf(b"", "application/pdf")
        assert not convert.is_pdf(b"<html><body>hi</body></html>")
        assert not convert.is_pdf(b"not a pdf at all")

    def test_broken_pdf_raises(self):
        with pytest.raises(Exception):
            convert.pdf_to_text(b"%PDF-1.4 garbage that is not parseable at all")


class TestJsShellDetection:
    def test_marker_phrase(self):
        assert convert.looks_like_js_shell("Please enable JavaScript to view this page")
        assert convert.looks_like_js_shell("Checking your browser before accessing example.com")

    def test_empty_shell(self):
        assert convert.looks_like_js_shell("   ")

    def test_real_content_passes(self):
        assert not convert.looks_like_js_shell("This is a normal article with plenty of readable text in it.")


# ---------------------------------------------------------------------------
# fetch.py — three-tier pipeline
# ---------------------------------------------------------------------------


class TestDirectFetch:
    async def test_success(self):
        cfg = FetchConfig(http_transport=make_transport(lambda request: html_response()))
        page = await fetch_page("https://example.com/article", cfg)
        assert page.source == "direct"
        assert page.status == 200
        assert b"First paragraph" in page.body

    async def test_byte_limit_exceeded(self):
        cfg = FetchConfig(max_bytes=50, http_transport=make_transport(lambda request: html_response()))
        with pytest.raises(FetchError, match="byte limit"):
            await fetch_page("https://example.com/article", cfg)

    async def test_empty_body_falls_through(self):
        calls = []

        def handler(request):
            calls.append(str(request.url))
            if "exa.ai" in str(request.url):
                return httpx.Response(
                    200, json={"results": [{"url": "https://example.com/article", "text": "# Fallback content here"}]}
                )
            return httpx.Response(200, text="  ")

        cfg = FetchConfig(exa_api_key="k", http_transport=make_transport(handler))
        page = await fetch_page("https://example.com/article", cfg)
        assert page.source == "exa"
        assert calls  # direct was attempted first

    async def test_js_shell_falls_through_to_browser(self):
        calls = []

        def handler(request):
            calls.append(str(request.url))
            url = str(request.url)
            if "exa.ai" in url:
                raise AssertionError("exa should be skipped: no key configured")
            if "browser.example" in url:
                return httpx.Response(
                    200, text="<html><body>Rendered via remote browser, with real content.</body></html>"
                )
            return html_response(JS_SHELL_HTML)

        cfg = FetchConfig(browser_endpoint_url="https://browser.example/render", http_transport=make_transport(handler))
        page = await fetch_page("https://example.com/article", cfg)
        assert page.source == "browser"
        assert b"Rendered via remote browser" in page.body

    async def test_no_tier_configured(self):
        # Direct tier always runs; with no fallback keys configured its
        # failure is the only thing reported.
        cfg = FetchConfig(http_transport=make_transport(lambda request: httpx.Response(404)))
        with pytest.raises(FetchError, match="all fetch tiers failed"):
            await fetch_page("https://example.com/article", cfg)

    async def test_http_error_is_reported(self):
        cfg = FetchConfig(http_transport=make_transport(lambda request: httpx.Response(404)))
        with pytest.raises(FetchError, match="404"):
            await fetch_page("https://example.com/missing", cfg)


class TestExaFallback:
    async def test_payload_and_headers(self):
        captured = {}

        def handler(request):
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "results": [{"url": "https://example.com/x", "title": "T", "text": "# content"}],
                    "statuses": [{"id": "https://example.com/x", "status": "success"}],
                },
            )

        cfg = FetchConfig(
            exa_api_key="secret-key",
            exa_max_age_hours=48,
            exa_livecrawl_timeout_sec=15.0,
            exa_subpages=3,
            exa_subpage_target="/docs",
            http_transport=make_transport(handler),
        )
        page = await fetch_page("https://example.com/x", cfg)
        assert page.source == "exa"
        assert page.title == "T"
        assert captured["url"] == "https://api.exa.ai/contents"
        assert captured["headers"]["x-api-key"] == "secret-key"
        body = captured["body"]
        assert body["urls"] == ["https://example.com/x"]
        assert body["text"] is True  # /contents needs text to return Markdown (#2773)
        assert body["maxAgeHours"] == 48
        assert body["livecrawlTimeout"] == 15000
        assert body["extras"] == {"links": 10}  # integer count, not a boolean (#2773)
        assert body["subpages"] == 3
        assert body["subpageTarget"] == "/docs"

    async def test_exa_max_links_configurable(self):
        captured = {}

        def handler(request):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={"results": [{"url": "https://example.com/x", "text": "# content"}]},
            )

        cfg = FetchConfig(exa_api_key="k", exa_max_links=5, http_transport=make_transport(handler))
        page = await fetch_page("https://example.com/x", cfg)
        assert page.source == "exa"
        assert captured["body"]["extras"] == {"links": 5}

    async def test_exa_include_links_false_omits_extras(self):
        captured = {}

        def handler(request):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={"results": [{"url": "https://example.com/x", "text": "# content"}]},
            )

        cfg = FetchConfig(exa_api_key="k", exa_include_links=False, http_transport=make_transport(handler))
        page = await fetch_page("https://example.com/x", cfg)
        assert page.source == "exa"
        assert "extras" not in captured["body"]
        assert captured["body"]["text"] is True

    async def test_exa_http_error_body_surfaced(self):
        def handler(request):
            if "exa.ai" not in str(request.url):
                return httpx.Response(404)  # force fallthrough to the exa tier
            return httpx.Response(
                400,
                json={"error": "extras.links must be an integer, not a boolean"},
            )

        cfg = FetchConfig(exa_api_key="k", http_transport=make_transport(handler))
        with pytest.raises(FetchError, match=r"HTTP 400.*integer"):
            await fetch_page("https://example.com/x", cfg)

    async def test_per_url_status_error_raises(self):
        def handler(request):
            if "exa.ai" not in str(request.url):
                return httpx.Response(404)  # force fallthrough to the exa tier
            return httpx.Response(
                200,
                json={
                    "results": [],
                    "statuses": [{"id": "https://example.com/x", "status": "error", "error": "timeout"}],
                },
            )

        cfg = FetchConfig(exa_api_key="k", http_transport=make_transport(handler))
        with pytest.raises(FetchError, match="timeout"):
            await fetch_page("https://example.com/x", cfg)

    async def test_exa_links_normalized(self):
        def handler(request):
            if "exa.ai" not in str(request.url):
                return httpx.Response(404)  # force fallthrough to the exa tier
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "url": "https://example.com/x",
                            "text": "content here",
                            "links": [
                                {"url": "https://a.example/", "title": "A"},
                                "https://b.example/",
                                {"no_url": 1},
                            ],
                        }
                    ]
                },
            )

        cfg = FetchConfig(exa_api_key="k", http_transport=make_transport(handler))
        page = await fetch_page("https://example.com/x", cfg)
        assert page.links is not None
        assert {"url": "https://a.example/", "anchor_text": "A", "context": ""} in page.links
        assert {"url": "https://b.example/", "anchor_text": "", "context": ""} in page.links
        assert len(page.links) == 2

    async def test_empty_results_returns_none_and_falls_through(self):
        def handler(request):
            url = str(request.url)
            if "exa.ai" in url:
                return httpx.Response(200, json={"results": []})
            if "browser.example" in url:
                return httpx.Response(
                    200, text="<html><body>Fallback page with enough visible text to pass.</body></html>"
                )
            return httpx.Response(200, text="  ")  # direct tier yields nothing

        cfg = FetchConfig(
            exa_api_key="k", browser_endpoint_url="https://browser.example/r", http_transport=make_transport(handler)
        )
        page = await fetch_page("https://example.com/x", cfg)
        assert page.source == "browser"


class TestBrowserFallback:
    async def test_json_response_shape(self):
        def handler(request):
            if "browser.example" not in str(request.url):
                return httpx.Response(404)  # force fallthrough to the browser tier
            return httpx.Response(200, json={"title": "BT", "markdown": "# Rendered markdown content here"})

        cfg = FetchConfig(browser_endpoint_url="https://browser.example/r", http_transport=make_transport(handler))
        page = await fetch_page("https://example.com/x", cfg)
        assert page.source == "browser"
        assert page.content_type == "text/markdown"
        assert page.title == "BT"

    async def test_use_browser_prefers_browser_tier(self):
        calls = []

        def handler(request):
            calls.append(str(request.url))
            if "browser.example" in str(request.url):
                return httpx.Response(200, text="<html><body>Browser-first content with enough text.</body></html>")
            return html_response()

        cfg = FetchConfig(browser_endpoint_url="https://browser.example/r", http_transport=make_transport(handler))
        page = await fetch_page("https://example.com/x", cfg, use_browser=True)
        assert page.source == "browser"
        assert "browser.example" in calls[0]

    async def test_raw_html_body(self):
        def handler(request):
            if "browser.example" not in str(request.url):
                return httpx.Response(404)  # force fallthrough to the browser tier
            return httpx.Response(200, text="<html><body>Raw html from the endpoint, long enough.</body></html>")

        cfg = FetchConfig(browser_endpoint_url="https://browser.example/r", http_transport=make_transport(handler))
        page = await fetch_page("https://example.com/x", cfg)
        assert page.source == "browser"
        assert b"Raw html" in page.body


# ---------------------------------------------------------------------------
# llm_extract.py — parsing, repair, validation
# ---------------------------------------------------------------------------


class TestParseLlmJson:
    def test_plain_json(self):
        assert llm_extract.parse_llm_json('{"a": 1}') == {"a": 1}

    def test_fenced_json(self):
        assert llm_extract.parse_llm_json('```json\n{"a": 1}\n```') == {"a": 1}

    def test_json_embedded_in_prose(self):
        text = 'Sure! Here is the result:\n{"a": [1, 2]}\nHope that helps.'
        assert llm_extract.parse_llm_json(text) == {"a": [1, 2]}

    def test_trailing_comma_repaired(self):
        assert llm_extract.parse_llm_json('{"a": 1,}') == {"a": 1}

    def test_no_json_raises(self):
        with pytest.raises(llm_extract.ExtractionError, match="no JSON"):
            llm_extract.parse_llm_json("I could not find any data.")

    def test_unbalanced_json_raises(self):
        with pytest.raises(llm_extract.ExtractionError):
            llm_extract.parse_llm_json('{"a": 1')


class TestLlmExtractJson:
    async def test_valid_result(self, monkeypatch):
        async def fake_call_llm(config, messages, **kwargs):
            return {"content": '{"title": "T", "count": 2}'}

        monkeypatch.setattr(llm_extract, "call_llm", fake_call_llm)
        schema = {"type": "object", "properties": {"title": {"type": "string"}, "count": {"type": "integer"}}}
        result = await llm_extract.llm_extract_json(SimpleNamespace(), "page content", schema)
        assert result == {"title": "T", "count": 2}

    async def test_model_name_forwarded(self, monkeypatch):
        seen = {}

        async def fake_call_llm(config, messages, **kwargs):
            seen.update(kwargs)
            return {"content": "{}"}

        monkeypatch.setattr(llm_extract, "call_llm", fake_call_llm)
        await llm_extract.llm_extract_json(SimpleNamespace(), "c", {"type": "object"}, model_name="cheap-model")
        assert seen == {"model_name": "cheap-model"}

    async def test_schema_violation_raises(self, monkeypatch):
        async def fake_call_llm(config, messages, **kwargs):
            return {"content": '{"count": "not an integer"}'}

        monkeypatch.setattr(llm_extract, "call_llm", fake_call_llm)
        schema = {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}
        with pytest.raises(llm_extract.ExtractionError, match="schema"):
            await llm_extract.llm_extract_json(SimpleNamespace(), "c", schema)

    async def test_empty_content_raises(self, monkeypatch):
        async def fake_call_llm(config, messages, **kwargs):
            return {"content": ""}

        monkeypatch.setattr(llm_extract, "call_llm", fake_call_llm)
        with pytest.raises(llm_extract.ExtractionError, match="no content"):
            await llm_extract.llm_extract_json(SimpleNamespace(), "c", {"type": "object"})

    async def test_instructions_reach_prompt(self, monkeypatch):
        seen = {}

        async def fake_call_llm(config, messages, **kwargs):
            seen["messages"] = messages
            return {"content": "{}"}

        monkeypatch.setattr(llm_extract, "call_llm", fake_call_llm)
        await llm_extract.llm_extract_json(
            SimpleNamespace(), "the page text", {"type": "object"}, instructions="Summarize in one word"
        )
        user = seen["messages"][1]["content"]
        assert "Summarize in one word" in user
        assert "the page text" in user


# ---------------------------------------------------------------------------
# tools.py — end-to-end tool behavior
# ---------------------------------------------------------------------------


class TestWebExtractMarkdown:
    async def test_direct_fetch_returns_markdown_and_links(self, fresh_skill_config):
        transport = make_transport(lambda request: html_response())
        with mock.patch.object(tools, "_fetch_config", return_value=FetchConfig(http_transport=transport)):
            result = await tools.tool_web_extract_markdown(ctx_for(), "https://example.com/article")
        assert not result.text.startswith("[error")
        assert "# Heading One" in result.text
        data = result.data
        assert data["source"] == "direct"
        assert data["title"] == "Test Article"
        assert data["content_kind"] == "html"
        urls = [link["url"] for link in data["links"]]
        assert "https://example.com/relative/page" in urls
        assert data["links_truncated"] is False

    async def test_pdf_fetch(self, fresh_skill_config):
        transport = make_transport(
            lambda request: httpx.Response(
                200, content=build_pdf("PDF body text"), headers={"content-type": "application/pdf"}
            )
        )
        with mock.patch.object(tools, "_fetch_config", return_value=FetchConfig(http_transport=transport)):
            result = await tools.tool_web_extract_markdown(ctx_for(), "https://example.com/doc.pdf")
        assert "PDF body text" in result.text
        assert result.data["content_kind"] == "pdf"

    async def test_exa_fallback_end_to_end(self, fresh_skill_config):
        def handler(request):
            if "exa.ai" in str(request.url):
                return httpx.Response(
                    200, json={"results": [{"url": "https://example.com/x", "text": "# Exa markdown content"}]}
                )
            return html_response(JS_SHELL_HTML)

        cfg = FetchConfig(exa_api_key="k", http_transport=make_transport(handler))
        with mock.patch.object(tools, "_fetch_config", return_value=cfg):
            result = await tools.tool_web_extract_markdown(ctx_for(), "https://example.com/x")
        assert "Exa markdown content" in result.text
        assert result.data["source"] == "exa"

    async def test_all_tiers_fail_returns_error(self, fresh_skill_config):
        transport = make_transport(lambda request: httpx.Response(500))
        with mock.patch.object(tools, "_fetch_config", return_value=FetchConfig(http_transport=transport)):
            result = await tools.tool_web_extract_markdown(ctx_for(), "https://example.com/x")
        assert result.text.startswith("[error:")
        assert "500" in result.text


class TestWebExtractJson:
    async def test_widget_and_result(self, fresh_skill_config, monkeypatch):
        async def fake_call_llm(config, messages, **kwargs):
            return {"content": '{"title": "T"}'}

        monkeypatch.setattr(llm_extract, "call_llm", fake_call_llm)
        transport = make_transport(lambda request: html_response())
        with mock.patch.object(tools, "_fetch_config", return_value=FetchConfig(http_transport=transport)):
            result = await tools.tool_web_extract_json(ctx_for(), "https://example.com/x", {"type": "object"})
        assert json.loads(result.text) == {"title": "T"}
        assert result.widget is not None
        assert result.widget.widget_type == "json_view"
        assert result.widget.data["value"] == {"title": "T"}
        assert result.widget.target == "inline"
        assert result.data["result"] == {"title": "T"}

    async def test_schema_violation_is_error(self, fresh_skill_config, monkeypatch):
        async def fake_call_llm(config, messages, **kwargs):
            return {"content": '{"n": "bad"}'}

        monkeypatch.setattr(llm_extract, "call_llm", fake_call_llm)
        transport = make_transport(lambda request: html_response())
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
        with mock.patch.object(tools, "_fetch_config", return_value=FetchConfig(http_transport=transport)):
            result = await tools.tool_web_extract_json(ctx_for(), "https://example.com/x", schema)
        assert result.text.startswith("[error:")
        assert "schema" in result.text
        assert result.widget is None

    async def test_fetch_failure_is_error(self, fresh_skill_config):
        transport = make_transport(lambda request: httpx.Response(503))
        with mock.patch.object(tools, "_fetch_config", return_value=FetchConfig(http_transport=transport)):
            result = await tools.tool_web_extract_json(ctx_for(), "https://example.com/x", {"type": "object"})
        assert result.text.startswith("[error:")


class TestWebGenerate:
    async def test_instructions_transform(self, fresh_skill_config, monkeypatch):
        seen = {}

        async def fake_call_llm(config, messages, **kwargs):
            seen["user"] = messages[1]["content"]
            return {"content": '{"summary": "short"}'}

        monkeypatch.setattr(llm_extract, "call_llm", fake_call_llm)
        transport = make_transport(lambda request: html_response())
        with mock.patch.object(tools, "_fetch_config", return_value=FetchConfig(http_transport=transport)):
            result = await tools.tool_web_generate(
                ctx_for(), "https://example.com/x", {"type": "object"}, "Summarize the article in one sentence"
            )
        assert json.loads(result.text) == {"summary": "short"}
        assert "Summarize the article in one sentence" in seen["user"]
        assert result.widget is None  # generate returns text + data only


class TestSkillConfigDefaults:
    def test_defaults_need_no_keys(self):
        cfg = tools.SkillConfig()
        assert cfg.exa_api_key == ""
        assert cfg.browser_endpoint_url == ""
        assert cfg.searxng_url == ""

    def test_init_stores_config(self, monkeypatch):
        monkeypatch.setattr(tools, "_skill_config", skill_state(tools.SkillConfig()))
        sc = tools.SkillConfig(exa_api_key="k")
        tools.init(None, sc)
        assert tools._skill_config.get() is sc

    def test_tool_definitions_names(self):
        names = [d["function"]["name"] for d in tools.TOOL_DEFINITIONS]
        assert names == ["web_search", "web_research", "web_extract_markdown", "web_extract_json", "web_generate"]
        assert set(tools.TOOLS) == set(names)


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

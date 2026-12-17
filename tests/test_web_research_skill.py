"""Tests for the web_research skill (#2618).

No external API keys or network: every HTTP tier is served by
``httpx.MockTransport`` and the LLM layer by a monkeypatched ``call_llm``.
"""

import json
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

import httpx
import pytest

from decafclaw.skills.web_research import convert, fetch, llm_extract, tools
from decafclaw.skills.web_research.fetch import FetchConfig, FetchError, fetch_page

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
    """Reset the module-level skill config and let each test install its own."""
    monkeypatch.setattr(tools, "_skill_config", None)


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
        assert body["maxAgeHours"] == 48
        assert body["livecrawlTimeout"] == 15000
        assert body["extras"] == {"links": True}
        assert body["subpages"] == 3
        assert body["subpageTarget"] == "/docs"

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

    def test_init_stores_config(self, monkeypatch):
        monkeypatch.setattr(tools, "_skill_config", None)
        sc = tools.SkillConfig(exa_api_key="k")
        tools.init(None, sc)
        assert tools._skill_config is sc

    def test_tool_definitions_names(self):
        names = [d["function"]["name"] for d in tools.TOOL_DEFINITIONS]
        assert names == ["web_extract_markdown", "web_extract_json", "web_generate"]
        assert set(tools.TOOLS) == set(names)

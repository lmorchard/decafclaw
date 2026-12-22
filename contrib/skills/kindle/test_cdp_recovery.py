"""Tests for single-session CDP cookie handoff and browser restart recovery (#2731)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import playwright.async_api
import pytest

_THIS_DIR = Path(__file__).parent
_tools_spec = importlib.util.spec_from_file_location("decafclaw_contrib_kindle_tools_cdp", _THIS_DIR / "tools.py")
assert _tools_spec is not None and _tools_spec.loader is not None
kindle_tools = importlib.util.module_from_spec(_tools_spec)
sys.modules["decafclaw_contrib_kindle_tools_cdp"] = kindle_tools
_tools_spec.loader.exec_module(kindle_tools)

SkillConfig = kindle_tools.SkillConfig
init = kindle_tools.init


def _make_multi_book_list_html(books: list[tuple[str, str, str]]) -> str:
    entries = []
    for asin, title, author in books:
        entries.append(
            f'<div class="kp-notebook-library-each-book" id="{asin}">'
            f'<h2 class="kp-notebook-searchable">{title}</h2>'
            f'<p class="kp-notebook-searchable">By: {author}</p>'
            f'<img class="kp-notebook-cover-image-border" src="https://example.com/{asin}.jpg" />'
            f"</div>"
        )
    return f"<html><body>{''.join(entries)}</body></html>"


def _make_single_highlight_html(asin: str, title: str, author: str) -> str:
    return f"""<html><body>
<div class="kp-notebook-library-each-book" id="{asin}">
  <h2 class="kp-notebook-searchable">{title}</h2>
  <p class="kp-notebook-searchable">By: {author}</p>
</div>
<div id="kp-notebook-annotations">
  <div id="ANN_ONLY_001">
    <span id="annotationHighlightHeader" class="kp-notebook-highlight-yellow">Yellow highlight | Location: 10</span>
    <input id="kp-annotation-location" type="hidden" value="10" />
    <span id="highlight">First surviving highlight.</span>
    <span id="note"></span>
  </div>
</div>
</body></html>"""


def test_jar_from_playwright_cookies():
    """Playwright context.cookies() dicts convert into a populated MozillaCookieJar."""
    jar = kindle_tools._jar_from_playwright_cookies(
        [
            {
                "name": "at-main",
                "value": "Atza|token",
                "domain": ".amazon.com",
                "path": "/",
                "expires": 1893456000.0,
                "httpOnly": True,
                "secure": True,
            },
            {
                "name": "session-id",
                "value": "123-456",
                "domain": "read.amazon.com",
                "path": "/notebook",
                "expires": -1,
                "httpOnly": False,
                "secure": False,
            },
            {"name": "", "value": "ignored", "domain": ".amazon.com"},
        ]
    )
    cookies = {c.name: c for c in jar}
    assert set(cookies.keys()) == {"at-main", "session-id"}
    assert cookies["at-main"].value == "Atza|token"
    assert cookies["at-main"].domain == ".amazon.com"
    assert cookies["at-main"].secure is True
    assert cookies["at-main"].expires == 1893456000
    assert cookies["session-id"].discard is True
    assert cookies["session-id"].expires is None


@pytest.mark.asyncio
async def test_kindle_sync_all_cdp_single_session_cookie_handoff(ctx, monkeypatch):
    """kindle_sync_all connects over CDP once, hands cookies to curl_cffi, and falls back on per-book error."""
    books_info = [
        ("B001CDP1", "CDP Book One", "Author A"),
        ("B001CDP2", "CDP Book Two", "Author B"),
    ]
    skill_config = SkillConfig(
        cdp_url="http://test-cdp:9222",
        sync_min_interval_seconds=0,
    )
    init(ctx.config, skill_config)

    list_html = _make_multi_book_list_html(books_info)
    jar = kindle_tools._jar_from_playwright_cookies(
        [{"name": "at-main", "value": "tok", "domain": ".amazon.com", "path": "/", "expires": 1893456000}]
    )

    cdp_cookie_calls = 0

    async def _mock_cdp_list_and_cookies(cdp_url, url, wait_selector, **kwargs):
        nonlocal cdp_cookie_calls
        cdp_cookie_calls += 1
        return list_html, jar

    monkeypatch.setattr(kindle_tools, "_fetch_cdp_html_and_cookies", _mock_cdp_list_and_cookies)

    # First book succeeds via curl_cffi; second book fails on curl_cffi and falls back to CDP.
    resp_1 = MagicMock()
    resp_1.url = "https://read.amazon.com/notebook?asin=B001CDP1"
    resp_1.text = _make_single_highlight_html("B001CDP1", "CDP Book One", "Author A")
    resp_1.raise_for_status = MagicMock()

    resp_2 = MagicMock()
    resp_2.url = "https://www.amazon.com/ap/signin"
    resp_2.text = "<html>Sign in</html>"
    resp_2.raise_for_status = MagicMock()

    session_get_urls: list[str] = []

    async def _mock_get(url):
        session_get_urls.append(url)
        return resp_1 if "B001CDP1" in url else resp_2

    mock_session = MagicMock()
    mock_session.get = AsyncMock(side_effect=_mock_get)
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_cm.__aexit__ = AsyncMock(return_value=None)

    make_session_calls = 0

    def _mock_make_session(passed_jar, ua):
        nonlocal make_session_calls
        make_session_calls += 1
        assert passed_jar is jar
        return mock_cm

    monkeypatch.setattr(kindle_tools, "_make_session", _mock_make_session)

    cdp_fallback_urls: list[str] = []

    async def _mock_cdp_fallback(cdp_url, url, wait_selector, **kwargs):
        cdp_fallback_urls.append(url)
        return _make_single_highlight_html("B001CDP2", "CDP Book Two", "Author B")

    monkeypatch.setattr(kindle_tools, "_fetch_cdp_html", _mock_cdp_fallback)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    result = await kindle_tools.kindle_sync_all(ctx)

    assert not result.text.startswith("[error:"), f"Unexpected error: {result.text}"
    assert result.data["books_synced"] == 2
    assert cdp_cookie_calls == 1
    assert make_session_calls == 1
    assert len(session_get_urls) == 2
    assert len(cdp_fallback_urls) == 1
    assert "B001CDP2" in cdp_fallback_urls[0]


@pytest.mark.asyncio
async def test_fetch_cdp_html_restarts_browser_once_on_connect_error(monkeypatch):
    """_fetch_cdp_html triggers browser_restart_cmd once on connect timeout and succeeds on retry."""
    mock_browser = AsyncMock()
    mock_context = AsyncMock()
    mock_page = AsyncMock()
    mock_page.content = AsyncMock(
        return_value="<html><body><div class='kp-notebook-library-each-book'>ok</div></body></html>"
    )
    mock_page.url = "https://read.amazon.com/notebook"
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_browser.contexts = [mock_context]
    mock_browser.close = AsyncMock()

    connect_attempts = 0

    async def _connect_side_effect(cdp_url, timeout=45000):
        nonlocal connect_attempts
        connect_attempts += 1
        if connect_attempts == 1:
            raise TimeoutError("BrowserType.connect_over_cdp: Timeout 45000ms exceeded")
        return mock_browser

    mock_chromium = AsyncMock()
    mock_chromium.connect_over_cdp = AsyncMock(side_effect=_connect_side_effect)
    mock_playwright = MagicMock()
    mock_playwright.chromium = mock_chromium
    mock_pw_cm = AsyncMock()
    mock_pw_cm.__aenter__.return_value = mock_playwright
    mock_pw_cm.__aexit__.return_value = None

    monkeypatch.setattr(playwright.async_api, "async_playwright", lambda: mock_pw_cm)

    restart_mock = AsyncMock()
    monkeypatch.setattr(kindle_tools, "_restart_cdp_browser", restart_mock)

    html = await kindle_tools._fetch_cdp_html(
        "http://test-cdp:9222",
        "https://read.amazon.com/notebook",
        wait_selector=".kp-notebook-library-each-book",
        max_retries=2,
        browser_restart_cmd="ssh mandelbrot3 'podman restart agent-browser'",
        browser_restart_wait_seconds=5,
    )

    assert "ok" in html
    assert connect_attempts == 2
    assert restart_mock.await_count == 1
    assert restart_mock.await_args is not None
    assert restart_mock.await_args.args == (
        "http://test-cdp:9222",
        "ssh mandelbrot3 'podman restart agent-browser'",
        5,
    )


@pytest.mark.asyncio
async def test_fetch_cdp_html_never_restarts_on_auth_redirect(monkeypatch):
    """Amazon sign-in redirect raises KindleAuthError immediately without restarting the browser."""
    mock_browser = AsyncMock()
    mock_context = AsyncMock()
    mock_page = AsyncMock()
    mock_page.url = "https://www.amazon.com/ap/signin?openid.assoc_handle=amzn"
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_browser.contexts = [mock_context]
    mock_browser.close = AsyncMock()

    mock_chromium = AsyncMock()
    mock_chromium.connect_over_cdp = AsyncMock(return_value=mock_browser)
    mock_playwright = MagicMock()
    mock_playwright.chromium = mock_chromium
    mock_pw_cm = AsyncMock()
    mock_pw_cm.__aenter__.return_value = mock_playwright
    mock_pw_cm.__aexit__.return_value = None

    monkeypatch.setattr(playwright.async_api, "async_playwright", lambda: mock_pw_cm)

    restart_mock = AsyncMock()
    monkeypatch.setattr(kindle_tools, "_restart_cdp_browser", restart_mock)

    with pytest.raises(kindle_tools.KindleAuthError, match="sign-in"):
        await kindle_tools._fetch_cdp_html(
            "http://test-cdp:9222",
            "https://read.amazon.com/notebook",
            wait_selector=".kp-notebook-library-each-book",
            browser_restart_cmd="ssh mandelbrot3 'podman restart agent-browser'",
        )

    assert restart_mock.await_count == 0


@pytest.mark.asyncio
async def test_restart_cdp_browser_polls_ready_and_checks_exit(monkeypatch):
    """_restart_cdp_browser runs command, polls /json/version, and raises on non-zero exit."""
    ok_proc = MagicMock()
    ok_proc.returncode = 0
    ok_proc.communicate = AsyncMock(return_value=(b"agent-browser\n", b""))

    monkeypatch.setattr(asyncio, "create_subprocess_shell", AsyncMock(return_value=ok_proc))

    ready_resp = MagicMock()
    ready_resp.status_code = 200
    ready_resp.text = '{"webSocketDebuggerUrl": "ws://test-cdp:9222/devtools/browser/1"}'

    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=ready_resp)
    mock_client_cm = MagicMock()
    mock_client_cm.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client_cm.__aexit__ = AsyncMock(return_value=None)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: mock_client_cm)

    await kindle_tools._restart_cdp_browser("http://test-cdp:9222", "podman restart agent-browser", wait_seconds=5)
    mock_client.get.assert_awaited_once_with("http://test-cdp:9222/json/version")

    fail_proc = MagicMock()
    fail_proc.returncode = 255
    fail_proc.communicate = AsyncMock(return_value=(b"", b"ssh failed"))
    monkeypatch.setattr(asyncio, "create_subprocess_shell", AsyncMock(return_value=fail_proc))

    with pytest.raises(RuntimeError, match="exit 255"):
        await kindle_tools._restart_cdp_browser("http://test-cdp:9222", "podman restart agent-browser", wait_seconds=5)

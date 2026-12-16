"""Shared machinery for Playwright browser scenario tests.

Extracted from tests/test_web_browser_scenarios.py (#2514) so new browser
scenario files can reuse the shared Chromium process, the request-recording
server fixture, and the seed helpers without growing the (ratcheted)
scenarios file. Declared as a pytest plugin from the root conftest.py
(``pytest_plugins``), so its fixtures are visible to every test module;
seed helpers are plain functions that scenario modules import directly.
"""

import asyncio
import collections
import contextlib
import dataclasses
import json
import os
import pathlib
import re
import socket
import threading

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, sync_playwright
from starlette.staticfiles import StaticFiles

from decafclaw import notifications as notifs  # noqa: F401 — re-exported for scenario modules
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.web.auth import create_token
from decafclaw.web.conversations import ConversationIndex
from decafclaw.widgets import init_widgets

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC_REL = pathlib.Path("src/decafclaw/web/static")

_chromium_launches = 0
_server_starts = collections.Counter()


@pytest.fixture(scope="session")
def built_static():
    """Static assets served directly from the repository static directory."""
    return REPO_ROOT / STATIC_REL


@pytest.fixture(scope="session")
def chromium_process():
    """One Chromium process for every browser scenario in this worker.

    Playwright's sync API marks its own event loop as running in this thread
    after every call and does not clear the mark. While this session fixture
    stays open, every later async test in the worker would then fail with
    'Runner.run() cannot be called from a running event loop' (#941). So the
    mark is cleared here, and the ``chromium`` fixture sets it only for the
    duration of each browser test.
    """
    global _chromium_launches
    _chromium_launches += 1
    assert _chromium_launches == 1, "Chromium launched more than once in this worker"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        playwright_loop = asyncio._get_running_loop()
        asyncio._set_running_loop(None)
        try:
            yield browser, playwright_loop
        finally:
            asyncio._set_running_loop(playwright_loop)
            browser.close()


@pytest.fixture
def chromium(chromium_process):
    """The worker's shared browser, with Playwright's loop marked running only during the test."""
    browser, playwright_loop = chromium_process
    asyncio._set_running_loop(playwright_loop)
    try:
        yield browser
    finally:
        asyncio._set_running_loop(None)


@dataclasses.dataclass
class RecordedRequest:
    method: str
    url_path: str
    path: str
    raw_path: str
    query: list
    body: bytes
    content_type: str | None
    authenticated: bool

    def json(self):
        return json.loads(self.body) if self.body else None


@dataclasses.dataclass
class BrowserScenario:
    page: Page
    base: str
    static: pathlib.Path
    requests: list[RecordedRequest]
    errors: list[str]
    failed_requests: list[str]


@contextlib.contextmanager
def browser_scenario(static, browser: Browser, config, viewport: dict | None = None, manager=None):
    """Serve the real app from ``static`` and log a fresh browser context in.

    ``manager`` (a ``ConversationManager``) wires the live turn machinery into
    the served app; without it the app answers SEND frames with "Chat service
    unavailable" and scenarios can only exercise non-turn UI.
    """
    test = os.environ["PYTEST_CURRENT_TEST"].rsplit(" (", 1)[0]
    _server_starts[test] += 1
    assert _server_starts[test] == 1, f"{test} started more than one application server"
    config.http.secret = "isolated-browser-test-secret"
    config.agent_path.mkdir(parents=True, exist_ok=True)
    token = create_token(config, "browser-user")
    init_widgets(config)
    app = create_app(config, manager.event_bus if manager else EventBus(), manager=manager)
    for route in app.routes:
        if getattr(route, "path", None) == "/static":
            route.app = StaticFiles(directory=static)
    requests = []

    @app.middleware("http")
    async def record_request(request, call_next):
        if request.url.path.startswith("/api/"):
            requests.append(
                RecordedRequest(
                    method=request.method,
                    url_path=request.url.path,
                    path=request.scope["path"],
                    raw_path=request.scope["raw_path"].decode(),
                    query=list(request.query_params.multi_items()),
                    body=await request.body(),
                    content_type=request.headers.get("content-type"),
                    authenticated=bool(request.cookies),
                )
            )
        return await call_next(request)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    ready = threading.Event()

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            ready.set()

    # Default WebSocket support: the app treats a dead chat socket as a
    # blocking state (full-screen reconnect overlay, #1683), so scenarios that
    # drive the live UI need a socket that connects.
    server = Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        assert ready.wait(15), "test server failed to start"
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        assert not browser.contexts, f"browser contexts left by an earlier scenario: {browser.contexts}"
        context = browser.new_context(viewport=viewport)
        try:
            page = context.new_page()
            errors = []
            failed_requests = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("requestfailed", lambda request: failed_requests.append(request.url))
            page.on(
                "response", lambda response: failed_requests.append(response.url) if response.status >= 400 else None
            )
            page.goto(base + "/static/lib/auth-client.js")
            result = page.evaluate(
                """async (token) => {
                const { AuthClient } = await import('/static/lib/auth-client.js');
                const client = new AuthClient();
                await client.login(token);
                return { username: await client.checkSession(), currentUser: client.currentUser };
            }""",
                token,
            )
            assert result == {"username": "browser-user", "currentUser": "browser-user"}
            index = (static / "index.html").read_text()
            import_map = re.search(r'<script type="importmap">(.*?)</script>', index, re.DOTALL)
            assert import_map, "index.html has no import map"
            page.add_script_tag(type="importmap", content=import_map.group(1))
            requests.clear()
            yield BrowserScenario(page, base, static, requests, errors, failed_requests)
            assert not errors, errors
            assert not failed_requests, failed_requests
            assert browser.contexts == [context], browser.contexts
            assert context.pages == [page], context.pages
        finally:
            context.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        sock.close()
        assert not thread.is_alive(), "test server did not stop"


VAULT_PAGE_NAME = "agent/pages/Browser & 日本語"
VAULT_PAGE_URL_PATH = "/vault/agent/pages/Browser%20%26%20%E6%97%A5%E6%9C%AC%E8%AA%9E"


def seed_conversation(config, title):
    config.agent_path.mkdir(parents=True, exist_ok=True)
    return ConversationIndex(config).create("browser-user", title=title).conv_id


def seed_vault_page(config):
    vault_page_path = config.vault_root / f"{VAULT_PAGE_NAME}.md"
    vault_page_path.parent.mkdir(parents=True, exist_ok=True)
    vault_page_path.write_text(
        "---\nsummary: Browser summary\ntags: [BrowserTag]\n"
        "nested:\n  rows: [1, true, null]\n---\n# Browser vault body\n",
    )
    return vault_page_path


def open_vault_page(scenario):
    """Load the real standalone vault page and wait for its guard and page load."""
    page = scenario.page
    page.evaluate("localStorage.setItem('wiki-edit-mode', 'false')")
    with page.expect_response("**/api/auth/me") as guard_response:
        page.goto(scenario.base + VAULT_PAGE_URL_PATH)
    assert guard_response.value.status == 200
    page.wait_for_function("document.querySelector('wiki-page')._loaded")


def expect_window_event(page, name, flag):
    """Arm a one-shot window listener; wait on ``window[flag] === true`` later."""
    page.evaluate(
        """([name, flag]) => {
        window[flag] = false;
        window.addEventListener(name, () => { window[flag] = true; }, { once: true });
    }""",
        [name, flag],
    )


def seed_schedule_models(config):
    from decafclaw.config_types import ModelConfig

    config.model_configs = {
        "browser-model": ModelConfig(provider="browser", model="browser-model"),
    }
    config.default_model = "browser-model"


@pytest.fixture
def fake_schedule_runs(monkeypatch):
    async def fake_run_schedule_task(*_args, **_kwargs):
        return {"is_ok": True}

    monkeypatch.setattr("decafclaw.web.schedule_routes.run_schedule_task", fake_run_schedule_task)

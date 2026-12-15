"""Playwright browser integration scenarios for the web UI.

Exercises live DOM interactions, authentication, forms, navigation,
and API client integration in real headless Chromium instances.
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
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, sync_playwright
from starlette.staticfiles import StaticFiles

from decafclaw import notifications as notifs
from decafclaw.archive import append_message, archive_path
from decafclaw.calendar_events import CalendarEvent, save_calendar_events
from decafclaw.config_types import ModelConfig
from decafclaw.context_sidecars import write_context_sidecar
from decafclaw.conversation_paths import conversation_dir
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.sticky import write_sticky_state
from decafclaw.web.auth import create_token
from decafclaw.web.conversations import ConversationIndex
from decafclaw.widgets import init_widgets

pytestmark = pytest.mark.browser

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
def browser_scenario(static, browser: Browser, config, viewport: dict | None = None):
    """Serve the real app from ``static`` and log a fresh browser context in."""
    test = os.environ["PYTEST_CURRENT_TEST"].rsplit(" (", 1)[0]
    _server_starts[test] += 1
    assert _server_starts[test] == 1, f"{test} started more than one application server"
    config.http.secret = "isolated-browser-test-secret"
    config.agent_path.mkdir(parents=True, exist_ok=True)
    token = create_token(config, "browser-user")
    init_widgets(config)
    app = create_app(config, EventBus())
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
    config.model_configs = {
        "browser-model": ModelConfig(provider="browser", model="browser-model"),
    }
    config.default_model = "browser-model"


@pytest.fixture
def fake_schedule_runs(monkeypatch):
    async def fake_run_schedule_task(*_args, **_kwargs):
        return {"is_ok": True}

    monkeypatch.setattr("decafclaw.web.schedule_routes.run_schedule_task", fake_run_schedule_task)


def test_browser_workspace_reads(built_static, chromium, config):
    workspace_folder = "Browser files/日本語 #?"
    workspace_rel_path = f"{workspace_folder}/Browser note #?.md"
    workspace_path = config.workspace_path / workspace_rel_path
    workspace_path.parent.mkdir(parents=True, exist_ok=True)
    workspace_path.write_text("first browser content")
    config.vault_root.mkdir(parents=True, exist_ok=True)
    (config.vault_root / "Browser Vault.md").write_text("# Browser Vault")
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate(
            """async ({ folder, path }) => {
            await Promise.all([
                import('/static/components/files-sidebar.js'),
                import('/static/components/file-page.js'),
                import('/static/components/chat-input.js'),
            ]);
            const sidebar = document.createElement('files-sidebar');
            sidebar.id = 'browser-files';
            sidebar._currentFolder = folder;
            document.body.append(sidebar);
            await sidebar.updateComplete;
            sidebar.active = true;

            const filePage = document.createElement('file-page');
            filePage.id = 'browser-file-page';
            filePage.kind = 'text';
            filePage.readonly = false;
            filePage.path = path;
            document.body.append(filePage);

            const chat = document.createElement('chat-input');
            chat.id = 'browser-chat-input';
            document.body.append(chat);
            await chat.updateComplete;
            const textarea = chat.querySelector('textarea');
            textarea.value = '@Browser';
            textarea.selectionStart = textarea.selectionEnd = textarea.value.length;
            textarea.dispatchEvent(new Event('input', { bubbles: true }));
        }""",
            {"folder": workspace_folder, "path": workspace_rel_path},
        )
        page.wait_for_function("""() => {
            const sidebar = document.querySelector('#browser-files');
            const filePage = document.querySelector('#browser-file-page');
            const chat = document.querySelector('#browser-chat-input');
            return sidebar?._files?.length === 1 && !sidebar._loading
                && filePage?._content === 'first browser content' && !filePage._loading
                && chat?._mentionMatches?.some(item => item.type === 'vault'
                    && item.id === 'Browser Vault');
        }""")
        assert page.evaluate("document.querySelector('#browser-files')._files[0].path") == workspace_rel_path
        assert page.evaluate("document.querySelector('#browser-file-page')._modified > 0")
        assert (
            page.evaluate("""document.querySelector('#browser-chat-input')
            ._mentionMatches.find(item => item.id === 'Browser Vault').label""")
            == "Browser Vault"
        )
        workspace_path.write_text("second browser content")
        page.evaluate("document.querySelector('#browser-file-page').reload()")
        page.wait_for_function("""() => {
            const filePage = document.querySelector('#browser-file-page');
            return filePage._content === 'second browser content' && !filePage._loading;
        }""")
        assert [(request.path, request.query, request.authenticated) for request in scenario.requests] == [
            ("/api/bookmarks", [], True),
            ("/api/workspace", [("folder", workspace_folder)], True),
            (f"/api/workspace-file/{workspace_rel_path}", [], True),
            ("/api/autocomplete", [("q", "Browser")], True),
            (f"/api/workspace-file/{workspace_rel_path}", [], True),
        ]


def test_browser_workspace_file_writes(built_static, chromium, config):
    workspace_folder = "Browser files/日本語 #?"
    workspace_rel_path = f"{workspace_folder}/Browser note #?.md"
    renamed_workspace_rel_path = f"{workspace_folder}/Renamed 日本語 & #?.md"
    workspace_path = config.workspace_path / workspace_rel_path
    renamed_workspace_path = config.workspace_path / renamed_workspace_rel_path
    workspace_path.parent.mkdir(parents=True, exist_ok=True)
    workspace_path.write_text("first browser content")
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate(
            """async ({ folder, path }) => {
            await Promise.all([
                import('/static/components/files-sidebar.js'),
                import('/static/components/file-page.js'),
            ]);
            const sidebar = document.createElement('files-sidebar');
            sidebar.id = 'browser-files';
            sidebar._currentFolder = folder;
            document.body.append(sidebar);
            await sidebar.updateComplete;
            sidebar.active = true;

            const filePage = document.createElement('file-page');
            filePage.id = 'browser-file-page';
            filePage.kind = 'text';
            filePage.readonly = false;
            filePage.path = path;
            document.body.append(filePage);
        }""",
            {"folder": workspace_folder, "path": workspace_rel_path},
        )
        page.wait_for_function("""() => {
            const sidebar = document.querySelector('#browser-files');
            const filePage = document.querySelector('#browser-file-page');
            return sidebar?._files?.length === 1 && !sidebar._loading
                && filePage?._content === 'first browser content' && !filePage._loading;
        }""")

        page.locator("#browser-file-page .cm-content").fill("saved browser content")
        page.evaluate("document.querySelector('#browser-file-page file-editor').flushSave()")
        page.wait_for_function("document.querySelector('#browser-file-page')._saveStatus === 'saved'")
        assert workspace_path.read_text() == "saved browser content"

        stale_mtime = workspace_path.stat().st_mtime
        workspace_path.write_text("server conflict content")
        os.utime(workspace_path, (stale_mtime + 100, stale_mtime + 100))
        page.locator("#browser-file-page .cm-content").fill("stale browser content")
        page.evaluate("document.querySelector('#browser-file-page file-editor').flushSave()")
        page.wait_for_function("document.querySelector('#browser-file-page')._conflict === true")
        assert workspace_path.read_text() == "server conflict content"
        assert len(scenario.failed_requests) == 1
        assert scenario.failed_requests[0].endswith(
            "/api/workspace/Browser%20files/%E6%97%A5%E6%9C%AC%E8%AA%9E%20%23%3F/Browser%20note%20%23%3F.md"
        )
        scenario.failed_requests.clear()
        page.locator("#browser-file-page .file-editor-conflict button").click()
        page.wait_for_function("""() => {
            const filePage = document.querySelector('#browser-file-page');
            return filePage._content === 'server conflict content' && !filePage._loading;
        }""")

        page.evaluate("""() => {
            window.workspaceFileOpen = null;
            document.querySelector('#browser-file-page').addEventListener(
                'file-open', event => window.workspaceFileOpen = event.detail.path,
                {once: true});
        }""")
        page.locator("#browser-file-page .file-rename-btn").click()
        page.locator("#browser-file-page .file-rename-input").fill(renamed_workspace_rel_path)
        page.locator("#browser-file-page .file-rename-ok").click()
        page.wait_for_function("window.workspaceFileOpen !== null")
        assert page.evaluate("window.workspaceFileOpen") == renamed_workspace_rel_path
        assert renamed_workspace_path.read_text() == "server conflict content"
        assert not workspace_path.exists()

        page.evaluate(
            """path => {
            const filePage = document.querySelector('#browser-file-page');
            filePage.kind = 'binary';
            filePage.path = path;
        }""",
            renamed_workspace_rel_path,
        )
        page.wait_for_function("document.querySelector('#browser-file-page .file-delete-btn') !== null")
        expect_window_event(page, "workspace-file-deleted", "workspaceFileDeleted")
        page.locator("#browser-file-page .file-delete-btn").click()
        # The branded confirm replaces the native one (#1417).
        message = page.wait_for_selector(".dc-confirm-dialog .dc-confirm-message")
        assert message is not None and message.inner_text() == f'Delete "{renamed_workspace_rel_path}"?'
        page.click(".dc-confirm-dialog .dc-confirm-ok")
        page.wait_for_function("window.workspaceFileDeleted === true")
        # The standalone test page has no app-level close handler; route
        # completion and the sidebar's refresh are the observable results.
        # Deleting the folder's last file prunes the folder, so the refresh
        # gets a 404 and the sidebar falls back to the workspace root.
        page.wait_for_function("""() => {
            const sidebar = document.querySelector('#browser-files');
            return sidebar._currentFolder === '' && sidebar._files.length === 0
                && !sidebar._loading;
        }""")
        assert not renamed_workspace_path.exists()
        assert not renamed_workspace_path.parent.exists()
        assert len(scenario.failed_requests) == 1
        assert scenario.failed_requests[0].endswith(
            "/api/workspace?folder=Browser%20files%2F%E6%97%A5%E6%9C%AC%E8%AA%9E%20%23%3F"
        )
        scenario.failed_requests.clear()
        assert [
            (request.path, request.query, request.authenticated)
            for request in scenario.requests
            if request.method == "GET"
        ] == [
            ("/api/bookmarks", [], True),
            ("/api/workspace", [("folder", workspace_folder)], True),
            (f"/api/workspace-file/{workspace_rel_path}", [], True),
            (f"/api/workspace-file/{workspace_rel_path}", [], True),
            ("/api/workspace", [("folder", workspace_folder)], True),
        ]
        workspace_mutation_requests = [request for request in scenario.requests if request.method in {"PUT", "DELETE"}]
        assert [
            (request.method, request.path, request.query, request.content_type, request.authenticated)
            for request in workspace_mutation_requests
        ] == [
            ("PUT", f"/api/workspace/{workspace_rel_path}", [], "application/json", True),
            ("PUT", f"/api/workspace/{workspace_rel_path}", [], "application/json", True),
            ("PUT", f"/api/workspace/{workspace_rel_path}", [("rename_to", renamed_workspace_rel_path)], None, True),
            ("DELETE", f"/api/workspace/{renamed_workspace_rel_path}", [], None, True),
        ]
        first_save = workspace_mutation_requests[0].json()
        conflict_save = workspace_mutation_requests[1].json()
        assert first_save["content"] == "saved browser content"
        assert isinstance(first_save["modified"], float)
        assert conflict_save["content"] == "stale browser content"
        assert isinstance(conflict_save["modified"], float)
        assert workspace_mutation_requests[2].body == b""
        assert workspace_mutation_requests[3].body == b""


def test_browser_notification_inbox(built_static, chromium, config):
    conv_id = seed_conversation(config, "Notification test")
    notification_id = "record ?#%é"
    notification = notifs.NotificationRecord(
        id=notification_id,
        timestamp="2026-10-01T00:00:00Z",
        category="background",
        title="Browser notification",
        body="Finished work",
        conv_id=conv_id,
    )
    inbox = config.workspace_path / "notifications" / "inbox.jsonl"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    inbox.write_text(json.dumps(notification.to_dict()) + "\n")
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate("""async () => {
            await import('/static/components/notification-inbox.js');
            document.body.append(document.createElement('notification-inbox'));
        }""")
        page.wait_for_function("document.querySelector('notification-inbox')._count === 1")
        page.locator(".notification-bell").click()
        page.locator(".notification-row").wait_for()
        assert "Browser notification" in page.locator(".notification-panel").inner_text()
        page.evaluate("""() => {
            window.notificationNavigation = null;
            document.querySelector('notification-inbox').addEventListener('navigate-conversation',
                e => window.notificationNavigation = e.detail.convId);
        }""")
        # The row awaits its mark-read request before it navigates.
        page.locator(".notification-row").click()
        page.wait_for_function("window.notificationNavigation !== null")
        assert page.evaluate("window.notificationNavigation") == conv_id
        assert notification_id in notifs.get_read_ids(config)
        # A pushed count enables mark-all; its caller still reaches the real route.
        page.evaluate("window.dispatchEvent(new CustomEvent('notification-created', {detail: {unread_count: 1}}))")
        page.locator(".notification-bell").click()
        page.locator(".notification-row").wait_for()
        page.locator(".notification-mark-all").click()
        page.wait_for_function("document.querySelector('notification-inbox')._count === 0")
        assert [
            (request.method, request.path, request.query, request.body, request.authenticated)
            for request in scenario.requests
        ] == [
            ("GET", "/api/notifications/unread-count", [], b"", True),
            ("GET", "/api/notifications", [("limit", "20")], b"", True),
            ("POST", f"/api/notifications/{notification_id}/read", [], b"", True),
            ("GET", "/api/notifications", [("limit", "20")], b"", True),
            ("POST", "/api/notifications/read-all", [], b"", True),
        ]


def test_browser_mise_talk_to_moka_dispatch(built_static, chromium, config):
    """The inspector's Talk to Moka buttons hand a structured payload to the
    agent in the Home/Lobby conversation (#2515): section-level sends every
    row + pointer, row-level sends just that fault's row. The client switches
    to Home (resolved through the real endpoint, once) and sends there."""
    from datetime import datetime, timezone

    from decafclaw import mise as mise_mod

    now = datetime.now(timezone.utc).isoformat()
    snapshot = {
        "schema_version": 1,
        "generated_at": now,
        "attention_count": 1,
        "sections": [
            {
                "name": "schedules",
                "status": "fault",
                "attention_count": 1,
                "summary": "1 enabled · 0 due · 1 fault runs/24h",
                "pointers": [],
                "data": {
                    "recent_faults": [
                        {
                            "schedule": "dream",
                            "conv_id": "conv-42",
                            "errors": ["TimeoutError: probe timed out after 5s"],
                        },
                    ],
                },
                "error": None,
                "duration_ms": 10,
                "collected_at": now,
            },
        ],
    }
    path = mise_mod.mise_json_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot), encoding="utf-8")

    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_function("document.querySelector('mise-inspector')?._snapshot")
        page.locator("mise-inspector .mise-btn").click()
        page.locator(".mise-panel").wait_for()
        # Every section header and every fault row carries a dispatch button.
        assert page.locator(".mise-section-header .mise-talk-btn").count() == 1
        assert page.locator(".mise-detail-actionable .mise-talk-btn").count() == 1

        # Record the dispatched payloads and the fetch URLs the app hits, so
        # the assertions below observe the real wiring, not a component stub.
        page.evaluate(
            """() => {
            window.__talkPayloads = [];
            window.__fetchedUrls = [];
            document.addEventListener('talk-to-moka', (e) => window.__talkPayloads.push(e.detail.text));
            const origFetch = window.fetch;
            window.fetch = (...args) => {
                const target = args[0];
                window.__fetchedUrls.push(typeof target === 'string' ? target : target?.url || String(target));
                return origFetch(...args);
            };
        }"""
        )

        # Section-level dispatch: the whole section payload, rows included.
        page.locator(".mise-section-header .mise-talk-btn").click()
        page.wait_for_function("window.__talkPayloads.length === 1")
        payload = page.evaluate("window.__talkPayloads[0]")
        assert "mise-check: schedules" in payload
        assert "status: fault" in payload
        assert "attention 1" in payload
        assert "dream" in payload
        assert "pointer: conv://conv-42" in payload
        # Handing off closes the panel, like the pointer links.
        page.wait_for_selector(".mise-panel", state="detached")

        # The switch resolves Home through the real endpoint …
        page.wait_for_function("() => window.__fetchedUrls.some((u) => u.includes('/api/conversations/home'))")

        # Row-level dispatch: just that fault's row + pointer, and Home stays
        # cached — no second resolution.
        page.locator("mise-inspector .mise-btn").click()
        page.locator(".mise-detail-actionable .mise-talk-btn").wait_for()
        page.locator(".mise-detail-actionable .mise-talk-btn").click()
        page.wait_for_function("window.__talkPayloads.length === 2")
        row_payload = page.evaluate("window.__talkPayloads[1]")
        assert "row: dream" in row_payload
        assert "pointer: conv://conv-42" in row_payload
        assert "rows:" not in row_payload
        assert (
            page.evaluate("() => window.__fetchedUrls.filter((u) => u.includes('/api/conversations/home')).length") == 1
        )


def test_browser_context_inspector(built_static, chromium, config):
    conv_id = seed_conversation(config, "Context test")
    diagnostics_payload = {
        "total_tokens_estimated": 123,
        "context_window_size": 1000,
        "sources": [
            {
                "source": "memory",
                "tokens_estimated": 123,
                "items_included": 1,
                "details": {"top_score": 0.9, "budget_source": "dynamic"},
            }
        ],
    }
    write_context_sidecar(config, conv_id, diagnostics_payload)
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate(
            """async (convId) => {
            await import('/static/components/context-inspector.js');
            const el = document.createElement('context-inspector');
            el.convId = convId; el.open = true; document.body.append(el);
        }""",
            conv_id,
        )
        page.wait_for_function("document.querySelector('context-inspector')._data !== null")
        assert page.locator(".context-inspector-mount .inspector").inner_text().find("dynamic budget") >= 0
        assert page.evaluate("document.querySelector('context-inspector')._data") == diagnostics_payload
        assert [
            (request.method, request.path, request.query, request.body, request.authenticated)
            for request in scenario.requests
        ] == [
            ("GET", f"/api/conversations/{conv_id}/context", [], b"", True),
        ]


def test_browser_context_inspector_mobile(built_static, chromium, config):
    """#1037: the panel must escape the transformed sidebar's containing block."""
    conv_id = seed_conversation(config, "Mobile context")
    write_context_sidecar(
        config,
        conv_id,
        {
            "total_tokens_estimated": 123,
            "context_window_size": 1000,
            "sources": [{"source": "memory", "tokens_estimated": 123, "items_included": 1}],
        },
    )
    with browser_scenario(built_static, chromium, config, viewport={"width": 390, "height": 844}) as scenario:
        page = scenario.page
        page.evaluate(
            """async (convId) => {
            await Promise.all(['/static/vendor/bundle/pico.min.css', '/static/style.css'].map(href => new Promise((resolve, reject) => {
                const link = document.createElement('link');
                link.rel = 'stylesheet'; link.href = href;
                link.addEventListener('load', resolve, { once: true });
                link.addEventListener('error', reject, { once: true });
                document.head.append(link);
            })));
            await import('/static/components/context-inspector.js');
            // Un-upgraded element: mobile.css/sidebar.css target the tag name,
            // which is exactly the production trap (transform + overflow:hidden).
            const sidebar = document.createElement('conversation-sidebar');
            sidebar.setAttribute('mobile-open', '');
            const el = document.createElement('context-inspector');
            el.convId = convId; el.open = true;
            sidebar.append(el);
            document.body.append(sidebar);
        }""",
            conv_id,
        )
        page.wait_for_function("document.querySelector('.context-inspector-mount .inspector') !== null")
        # Portaled: the mount is a direct child of body, not inside the sidebar.
        assert page.evaluate("document.querySelector('.context-inspector-mount').parentElement === document.body")
        # Panel box sits at viewport coordinates: 0.5rem gutters top/left/right.
        # The collapsed panel is max-height-capped, so the bottom gutter is at
        # least 4.5rem — the chat input stays visible below it.
        geom = page.evaluate("""() => {
            const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
            const r = document.querySelector('.context-inspector-mount .inspector').getBoundingClientRect();
            return {left: r.left / rem, top: r.top / rem,
                    right: (innerWidth - r.right) / rem, bottom: (innerHeight - r.bottom) / rem};
        }""")
        assert geom["left"] == pytest.approx(0.5, abs=0.1)
        assert geom["top"] == pytest.approx(0.5, abs=0.1)
        assert geom["right"] == pytest.approx(0.5, abs=0.1)
        assert geom["bottom"] >= 4.5 - 0.1
        # The right edge is actually visible — pre-fix, the sidebar's
        # overflow:hidden clips the panel at 90vw and this point hits nothing.
        assert page.evaluate("""() => {
            const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
            return document.elementFromPoint(innerWidth - rem - 4, innerHeight / 2)
                   ?.closest('.inspector') !== null;
        }""")


def test_browser_conversation_export(built_static, chromium, config):
    conv_id = seed_conversation(config, "Export test")
    append_message(config, conv_id, {"role": "user", "content": "Export 日本語"})
    append_message(config, conv_id, {"role": "assistant", "content": "Second line"})
    with browser_scenario(built_static, chromium, config) as scenario:
        copied = scenario.page.evaluate(
            """async (convId) => {
            await import('/static/components/copy-conversation-menu.js');
            const copies = [];
            Object.defineProperty(navigator, 'clipboard', {
                configurable: true, value: { writeText: async text => copies.push(text) },
            });
            const el = document.createElement('copy-conversation-menu');
            el.convId = convId;
            await el._copy('jsonl');
            await el._copy('markdown');
            return copies;
        }""",
            conv_id,
        )
        assert copied[0] == archive_path(config, conv_id).read_text()
        assert "## User\n\nExport 日本語" in copied[1]
        assert "## Assistant\n\nSecond line" in copied[1]
        assert [
            (request.method, request.path, request.query, request.body, request.authenticated)
            for request in scenario.requests
        ] == [
            ("GET", f"/api/conversations/{conv_id}/export", [("format", "jsonl")], b"", True),
            ("GET", f"/api/conversations/{conv_id}/export", [("format", "markdown")], b"", True),
        ]


def test_browser_sticky_state(built_static, chromium, config):
    conv_id = seed_conversation(config, "Sticky test")
    payload = {"content": "# Doc", "extra": {"rows": [1, True, None, {"label": "nested"}]}}
    assert write_sticky_state(
        config,
        conv_id,
        {
            "schema_version": 1,
            "widget_type": "markdown_document",
            "data": payload,
        },
    )
    with browser_scenario(built_static, chromium, config) as scenario:
        snapshot = scenario.page.evaluate(
            """async (convId) => {
            const sticky = await import('/static/lib/sticky-state.js');
            await sticky.setActiveConv(convId);
            return sticky.currentSnapshot();
        }""",
            conv_id,
        )
        assert snapshot == {
            "widgetType": "markdown_document",
            "data": payload,
            "collapsed": False,
            "visible": True,
        }
        assert [(request.method, request.path, request.authenticated) for request in scenario.requests] == [
            ("GET", f"/api/sticky/{conv_id}", True)
        ]


NESTED_CONV_FOLDER = "Work space/日本語 & plus+ #hash"


def test_browser_conversation_listings(built_static, chromium, config):
    nested = NESTED_CONV_FOLDER
    with browser_scenario(built_static, chromium, config) as scenario:
        page, base = scenario.page, scenario.base
        assert page.request.post(base + "/api/conversations/folders", data={"path": nested}).status == 200
        active = page.request.post(base + "/api/conversations", data={"title": "Nested", "folder": nested}).json()
        archived = page.request.post(base + "/api/conversations", data={"title": "Archived", "folder": nested}).json()
        assert page.request.post(base + f"/api/conversations/{archived['conv_id']}/archive").status == 200
        scenario.requests.clear()
        listings = page.evaluate(
            """async (folder) => {
            const { DefaultService } = await import('/static/lib/api-client/index.js');
            const result = [];
            for (const method of ['listConversationsApiConversationsGet',
                'listArchivedConversationsApiConversationsArchivedGet']) {
                for (const arg of [undefined, '', folder]) result.push(await DefaultService[method](arg));
            }
            for (const arg of [undefined, '', 'schedule', 'delegated']) {
                result.push(await DefaultService.listSystemConversationsApiConversationsSystemGet(arg));
            }
            return result;
        }""",
            nested,
        )
        assert listings[0] == listings[1]
        assert listings[3] == listings[4]
        assert listings[2]["conversations"][0]["conv_id"] == active["conv_id"]
        assert listings[5]["conversations"][0]["conv_id"] == archived["conv_id"]
        assert listings[2]["folder"] == listings[5]["folder"] == nested
        assert listings[6] == listings[7]
        expected_requests = []
        for route_path in ["/api/conversations", "/api/conversations/archived"]:
            expected_requests.extend(
                [(route_path, [], True), (route_path, [], True), (route_path, [("folder", nested)], True)]
            )
        for folder in [None, "", "schedule", "delegated"]:
            expected_requests.append(("/api/conversations/system", [] if not folder else [("folder", folder)], True))
        assert [
            (request.url_path, request.query, request.authenticated)
            for request in scenario.requests
            if request.method == "GET"
        ] == expected_requests


def test_browser_conversation_listing_error_state(built_static, chromium, config):
    """A 500 on the conversation listing shows an error node in the sidebar (#1415).

    Before the shared REST error policy, a failed listConversations left the
    sidebar silently empty ("No conversations"). The scenario stubs 500s on
    both listings — the first Chats render ensures a Home conversation and
    refreshes the session list (#2519), so only a total failure leaves
    nothing to render — and asserts the sidebar renders the failure instead.
    """
    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page

        def stub_listing_500(route):
            if route.request.url.split("?", 1)[0].endswith(("/api/conversations", "/api/sessions")):
                route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"detail": "Internal Server Error"}),
                )
            else:
                route.continue_()

        page.route("**/api/conversations*", stub_listing_500)
        page.route("**/api/sessions*", stub_listing_500)
        page.goto(scenario.base + "/")
        page.wait_for_selector("conversation-sidebar", timeout=15000)
        # The error node replaces the "No conversations" placeholder; wait on
        # the rendered failure rather than a fixed sleep.
        page.wait_for_function(
            """() => {
                const sidebar = document.querySelector('conversation-sidebar');
                return !!sidebar?.querySelector('.conv-list-error[role="alert"]');
            }"""
        )
        error = page.evaluate(
            """() => {
                const node = document.querySelector('conversation-sidebar .conv-list-error');
                return { text: node.textContent, role: node.getAttribute('role') };
            }"""
        )
        # The custom transport adapter discards the listing's error body, so
        # the message is status-based rather than a server-provided one.
        assert error == {"text": "Request failed (HTTP 500)", "role": "alert"}
        # The failure surfaced through the store's error state, not a silent empty list.
        assert page.evaluate(
            """() => !Array.from(document.querySelectorAll('conversation-sidebar p'))
                .some(p => p.textContent.trim() === 'No conversations')"""
        )
        assert scenario.failed_requests, "the stubbed 500 was never requested"
        assert all(
            url.split("?", 1)[0].endswith(("/api/conversations", "/api/sessions")) for url in scenario.failed_requests
        )
        scenario.failed_requests.clear()  # the scenario teardown asserts none remain


def test_browser_conversation_patch(built_static, chromium, config):
    nested = NESTED_CONV_FOLDER
    conv_id = seed_conversation(config, "Patch test")
    with browser_scenario(built_static, chromium, config) as scenario:
        page, base = scenario.page, scenario.base
        assert page.request.post(base + "/api/conversations/folders", data={"path": nested}).status == 200
        scenario.requests.clear()
        patch_title = "Title 日本語 & plus+ #hash"
        patched = page.evaluate(
            """async ({ id, title, folder }) => {
            const { DefaultService } = await import('/static/lib/api-client/index.js');
            const renamed = await DefaultService.renameConversationApiConversationsIdPatch(id, { title });
            const moved = await DefaultService.renameConversationApiConversationsIdPatch(id, { folder }, true);
            return { renamed, ignored: moved === undefined };
        }""",
            {"id": conv_id, "title": patch_title, "folder": "  " + nested + "  "},
        )
        assert patched["renamed"]["conv_id"] == conv_id
        assert patched["renamed"]["title"] == patch_title
        assert set(patched["renamed"]) == {"conv_id", "title", "created_at", "updated_at"}
        assert patched["ignored"] is True
        assert [
            (request.method, request.url_path, request.json(), request.content_type, request.authenticated)
            for request in scenario.requests
        ] == [
            ("PATCH", f"/api/conversations/{conv_id}", {"title": patch_title}, "application/json", True),
            ("PATCH", f"/api/conversations/{conv_id}", {"folder": "  " + nested + "  "}, "application/json", True),
        ]
        saved = page.request.get(base + "/api/conversations", params={"folder": nested}).json()
        assert any(c["conv_id"] == conv_id and c["title"] == patch_title for c in saved["conversations"])


def test_browser_conversation_folders(built_static, chromium, config):
    folder_path = "Folder space/日本語 & plus+ #hash%?"
    renamed_path = "Folder space/new + %?"
    with browser_scenario(built_static, chromium, config) as scenario:
        folders = scenario.page.evaluate(
            """async ({ path, renamed }) => {
            const { DefaultService } = await import('/static/lib/api-client/index.js');
            return [
                await DefaultService.createConvFolderApiConversationsFoldersPost({ path }),
                await DefaultService.renameConvFolderApiConversationsFoldersPathPut(path, { path: renamed }),
                await DefaultService.deleteConvFolderApiConversationsFoldersPathDelete(renamed),
            ];
        }""",
            {"path": folder_path, "renamed": renamed_path},
        )
        assert folders == [{"ok": True, "path": folder_path}, {"ok": True}, {"ok": True}]
        assert [
            (request.method, request.path, request.json(), request.authenticated) for request in scenario.requests
        ] == [
            ("POST", "/api/conversations/folders", {"path": folder_path}, True),
            ("PUT", "/api/conversations/folders/" + folder_path, {"path": renamed_path}, True),
            ("DELETE", "/api/conversations/folders/" + renamed_path, None, True),
        ]


def folder_row_sel(title):
    """Row locator for a real (non-virtual) folder row, selected by its path."""
    return f"conversation-list .wiki-folder-item[title='{title}']"


def test_browser_folder_rename_branded_dialogs(built_static, chromium, config):
    """#1417: folder create/rename/delete drive the branded prompt/confirm dialogs.

    Native ``prompt()``/``confirm()`` block the page and are invisible to
    Playwright, so a scenario that can drive these flows proves the replacement.
    """
    folder_name = "Browser 日本語 & #?"
    renamed_name = "Renamed browser + %?"
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.locator("#chat-layout:not(.hidden)").wait_for()

        # Create the folder through the branded prompt.
        page.click("conversation-list .wiki-new-folder-btn")
        message = page.wait_for_selector(".dc-confirm-dialog .dc-confirm-message")
        assert message is not None and message.inner_text() == "New folder name:"
        page.fill(".dc-confirm-input", folder_name)
        page.click(".dc-confirm-dialog .dc-confirm-ok")
        page.locator(".dc-confirm-backdrop").wait_for(state="detached")
        # The virtual `_archived`/`_system` rows are always present, so select
        # the real folder by its `title` (its path).
        row = page.wait_for_selector(f"conversation-list .wiki-folder-item[title='{folder_name}']")
        assert row is not None and folder_name in row.inner_text()

        # Rename through the branded prompt opened from the row's kebab menu
        # (#2469: double-click never fired in real browsers because the first
        # click navigates into the folder).
        page.hover(folder_row_sel(folder_name))
        page.click(f"{folder_row_sel(folder_name)} .conv-menu > summary")
        page.locator(folder_row_sel(folder_name)).get_by_role("menuitem", name="Rename").click()
        message = page.wait_for_selector(".dc-confirm-dialog .dc-confirm-message")
        assert message is not None and message.inner_text() == "Rename folder:"
        input_el = page.wait_for_selector(".dc-confirm-input")
        assert input_el is not None and input_el.input_value() == folder_name
        page.fill(".dc-confirm-input", renamed_name)
        page.click(".dc-confirm-dialog .dc-confirm-ok")
        page.locator(".dc-confirm-backdrop").wait_for(state="detached")
        renamed_row = page.wait_for_selector(f"conversation-list .wiki-folder-item[title='{renamed_name}']")
        assert renamed_row is not None

        # Delete through the branded confirm, also from the kebab menu. The
        # menu only appears on row hover (hover-capable devices), so hover
        # first like a user would.
        folder_row = folder_row_sel(renamed_name)
        page.hover(folder_row)
        page.click(f"{folder_row} .conv-menu > summary")
        page.locator(folder_row).get_by_role("menuitem", name="Delete folder").click()
        message = page.wait_for_selector(".dc-confirm-dialog .dc-confirm-message")
        assert message is not None and message.inner_text() == f'Delete folder "{renamed_name}"? It must be empty.'
        page.click(".dc-confirm-dialog .dc-confirm-ok")
        # The virtual rows remain, so wait for this specific row to detach.
        page.locator(folder_row).wait_for(state="detached")


def test_browser_conversation_lifecycle(built_static, chromium, config):
    nested = NESTED_CONV_FOLDER
    with browser_scenario(built_static, chromium, config) as scenario:
        page, base = scenario.page, scenario.base
        assert page.request.post(base + "/api/conversations/folders", data={"path": nested}).status == 200
        scenario.requests.clear()
        lifecycle = page.evaluate(
            """async (folder) => {
            const { ConversationStore } = await import('/static/lib/conversation-store.js');
            const ws = new EventTarget();
            ws.send = () => {};
            const store = new ConversationStore(ws);
            await store.createConversation('Lifecycle 日本語 & + #', '', folder);
            const created = store.conversations[0];
            await store.archiveConversation(created.conv_id);
            const deselected = store.currentConvId === null;
            await store.unarchiveConversation(created.conv_id);
            await store.deleteConversation(created.conv_id);
            return { created, deselected };
        }""",
            nested,
        )
        created = lifecycle["created"]
        assert created["title"] == "Lifecycle 日本語 & + #"
        assert created["folder"] == nested
        assert lifecycle["deselected"] is True
        assert [
            (
                request.method,
                request.path,
                request.json() if request.url_path == "/api/conversations" else None,
                request.authenticated,
            )
            for request in scenario.requests
            if request.method in {"POST", "DELETE"}
        ] == [
            ("POST", "/api/conversations", {"title": created["title"], "folder": nested}, True),
            ("POST", f"/api/conversations/{created['conv_id']}/archive", None, True),
            ("POST", f"/api/conversations/{created['conv_id']}/unarchive", None, True),
            ("DELETE", f"/api/conversations/{created['conv_id']}", None, True),
        ]
        assert ConversationIndex(config).get(created["conv_id"]) is None


def test_browser_diff_view_row_spacing(built_static, chromium, config):
    """Source whitespace survives without template whitespace creating blank rows."""
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        page.evaluate(
            """async () => {
            await import('/static/widgets/diff_view/widget.js');
            document.body.replaceChildren();
            for (const mode of ['inline', 'canvas']) {
                const widget = document.createElement('dc-widget-diff-view');
                widget.id = `diff-${mode}`;
                widget.mode = mode;
                widget.style.cssText = 'display: block; width: 700px; height: 400px';
                widget.data = {
                    before: 'def demo():\\n    return  1\\n\\nprint(demo())\\n',
                    after: 'def demo():\\n    return  2\\n    # added\\n\\nprint(demo())\\n',
                    language: 'python', filename: 'demo.py',
                };
                document.body.append(widget);
                await widget.updateComplete;
            }
        }"""
        )
        expected = [
            ["unchanged", " ", "def demo():"],
            ["removed", "-", "    return  1"],
            ["added", "+", "    return  2"],
            ["added", "+", "    # added"],
            ["unchanged", " ", " "],
            ["unchanged", " ", "print(demo())"],
        ]

        def read_rows(selector):
            return page.locator(selector).evaluate_all(
                """rows => rows.map(row => ({
                    content: [row.classList[1], row.querySelector('.diff-marker').textContent,
                              row.querySelector('.diff-content')?.textContent ?? null],
                    top: row.getBoundingClientRect().top,
                    bottom: row.getBoundingClientRect().bottom,
                }))"""
            )

        def assert_contiguous(rows):
            assert len(rows) == len(expected)
            heights = [row["bottom"] - row["top"] for row in rows]
            assert max(heights) - min(heights) <= 1, heights
            for previous, current in zip(rows, rows[1:]):
                assert abs(current["top"] - previous["bottom"]) <= 1, rows

        for mode in ("inline", "canvas"):
            widget = page.locator(f"#diff-{mode}")
            unified = read_rows(f"#diff-{mode} .diff-unified .diff-line")
            assert [row["content"] for row in unified] == expected
            assert_contiguous(unified)
            assert widget.locator(".hljs-keyword").first.text_content() == "def"
            colors = widget.locator(".diff-line.added, .diff-line.removed").evaluate_all(
                "rows => rows.map(row => getComputedStyle(row).backgroundColor)"
            )
            assert all(color != "rgba(0, 0, 0, 0)" for color in colors)
            assert colors[0] != colors[1]
            widget.get_by_role("button", name="Split View", exact=True).click()
            for side in ("left", "right"):
                rows = read_rows(f"#diff-{mode} .{side}-pane .diff-line")
                assert_contiguous(rows)
                expected_side = [
                    ["empty", " ", None] if row[0] == ("added" if side == "left" else "removed") else row
                    for row in expected
                ]
                assert [row["content"] for row in rows] == expected_side
            left = read_rows(f"#diff-{mode} .left-pane .diff-line")
            right = read_rows(f"#diff-{mode} .right-pane .diff-line")
            assert all(abs(a["top"] - b["top"]) <= 1 for a, b in zip(left, right))
            widget.get_by_role("button", name="Unified View", exact=True).click()
            rows = read_rows(f"#diff-{mode} .diff-unified .diff-line")
            assert [row["content"] for row in rows] == expected
            assert_contiguous(rows)

            # Long content keeps wrapping, with horizontal overflow available on pre/panes.
            long_line = "    # " + "long source text  " * 40
            widget.evaluate(
                """async (widget, line) => {
                widget.data = {...widget.data, before: line + '\\n', after: line + '\\n'};
                await widget.updateComplete;
            }""",
                long_line,
            )
            for view in ("unified", "split"):
                contents = widget.locator(".diff-content")
                assert all(text == long_line for text in contents.all_text_contents())
                assert contents.first.bounding_box()["height"] > unified[0]["bottom"] - unified[0]["top"]
                assert contents.first.evaluate("node => getComputedStyle(node.parentElement).whiteSpace") == "pre-wrap"
                scroller = widget.locator(".diff-unified pre" if view == "unified" else ".diff-pane").first
                assert scroller.evaluate("node => getComputedStyle(node).overflowX") == "auto"
                if view == "unified":
                    widget.get_by_role("button", name="Split View", exact=True).click()


def test_browser_canvas_tabs_and_standalone_page(built_static, chromium, config):
    conv_id = seed_conversation(config, "Canvas test")
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        canvas_result = page.evaluate(
            """async (convId) => {
            const canvas = await import('/static/lib/canvas-state.js');
            const catalog = await import('/static/lib/widget-catalog.js');
            await canvas.setActiveConv(convId);
            const descriptors = await catalog.getCatalog();
            const modules = [
                ['/static/widgets/code_block/widget.js', 'dc-widget-code-block',
                 {code: 'print(1)', language: 'python', filename: 'demo.py'}],
                ['/static/widgets/diff_view/widget.js', 'dc-widget-diff-view',
                 {before: 'a', after: 'b', filename: 'demo.txt'}],
                ['/static/widgets/json_view/widget.js', 'dc-widget-json-view',
                 {value: {nested: [1, true, null]}}],
                ['/static/widgets/markdown_document/widget.js', 'dc-widget-markdown-document',
                 {content: '# Browser doc\\n\\nBody'}],
            ];
            for (const [url, tag, data] of modules) {
                await import(url);
                const widget = document.createElement(tag);
                widget.data = data;
                await widget._openInCanvas();
            }
            await canvas.switchToTab('canvas_1');
            await canvas.closeTabById(convId, 'canvas_4');
            const descriptor = descriptors.get('code_block');
            return {
                snapshot: canvas.currentSnapshot(),
                descriptor: {name: descriptor.name, js_url: descriptor.js_url,
                             schemaType: descriptor.data_schema.type},
            };
        }""",
            conv_id,
        )
        assert canvas_result["descriptor"]["name"] == "code_block"
        assert canvas_result["descriptor"]["schemaType"] == "object"
        assert canvas_result["descriptor"]["js_url"].startswith("/widgets/bundled/code_block/widget.js?v=")
        assert canvas_result["snapshot"]["activeTabId"] == "canvas_1"
        assert canvas_result["snapshot"]["tabs"] == []

        def widget_catalog_requests():
            return [request.authenticated for request in scenario.requests if request.url_path == "/api/widgets"]

        def canvas_requests():
            return [
                (
                    request.method,
                    request.path,
                    request.json() if request.method == "POST" else None,
                    request.content_type,
                    request.authenticated,
                )
                for request in scenario.requests
                if request.url_path.startswith(f"/api/canvas/{conv_id}")
            ]

        assert widget_catalog_requests() == [True]
        assert canvas_requests() == [
            ("GET", f"/api/canvas/{conv_id}", None, None, True),
            (
                "POST",
                f"/api/canvas/{conv_id}/new_tab",
                {
                    "widget_type": "code_block",
                    "data": {"code": "print(1)", "language": "python", "filename": "demo.py"},
                    "label": "demo.py",
                },
                "application/json",
                True,
            ),
            (
                "POST",
                f"/api/canvas/{conv_id}/new_tab",
                {
                    "widget_type": "diff_view",
                    "data": {"before": "a", "after": "b", "filename": "demo.txt", "view": "unified"},
                    "label": "demo.txt",
                },
                "application/json",
                True,
            ),
            (
                "POST",
                f"/api/canvas/{conv_id}/new_tab",
                {
                    "widget_type": "json_view",
                    "data": {"value": {"nested": [1, True, None]}},
                    "label": "JSON View",
                },
                "application/json",
                True,
            ),
            (
                "POST",
                f"/api/canvas/{conv_id}/new_tab",
                {
                    "widget_type": "markdown_document",
                    "data": {"content": "# Browser doc\n\nBody"},
                    "label": "Browser doc",
                },
                "application/json",
                True,
            ),
            ("POST", f"/api/canvas/{conv_id}/active_tab", {"tab_id": "canvas_1"}, "application/json", True),
            ("POST", f"/api/canvas/{conv_id}/close_tab", {"tab_id": "canvas_4"}, "application/json", True),
        ]
        page.goto(scenario.base + f"/canvas/{conv_id}/canvas_1")
        page.wait_for_function("document.querySelector('dc-widget-code-block') !== null")
        assert page.locator("dc-widget-code-block").inner_text().find("print(1)") >= 0
        assert page.title() == "Canvas — demo.py"
        assert canvas_requests()[-1] == (
            "GET",
            f"/api/canvas/{conv_id}",
            None,
            None,
            True,
        )
        assert widget_catalog_requests() == [True, True]


def test_browser_canvas_background_creation_keeps_current_view(built_static, chromium, config):
    """Background tab creation leaves the reader's tab and dismissal state alone (#1024)."""
    conv_id = seed_conversation(config, "Canvas background")
    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page
        page.goto(scenario.base + f"/?conv={conv_id}")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        page.evaluate(
            """async (convId) => {
            const canvas = await import('/static/lib/canvas-state.js');
            await canvas.setActiveConv(convId);
            window.__canvasReload = async (id) => {
              await canvas.setActiveConv(id);
              return canvas.currentSnapshot();
            };
        }""",
            conv_id,
        )

        def create_tab(label, background):
            return page.evaluate(
                """async ([convId, label, background]) => {
                const response = await fetch(`/api/canvas/${convId}/new_tab`, {
                  method: 'POST',
                  headers: {'Content-Type': 'application/json'},
                  body: JSON.stringify({
                    widget_type: 'markdown_document',
                    data: {content: `# ${label}`},
                    label,
                    background,
                  }),
                });
                if (!response.ok) throw new Error(`new_tab failed: ${response.status}`);
                return (await response.json()).tab_id;
            }""",
                [conv_id, label, background],
            )

        reading_tab = create_tab("Reading", False)
        snap = page.evaluate("(convId) => window.__canvasReload(convId)", conv_id)
        assert snap["activeTabId"] == reading_tab
        assert snap["visible"] is True
        page.wait_for_function("() => document.querySelectorAll('.canvas-tab').length === 1")

        # Background creation while the user reads another tab.
        prepared_tab = create_tab("Prepared", True)
        snap = page.evaluate("(convId) => window.__canvasReload(convId)", conv_id)
        assert [t["id"] for t in snap["tabs"]] == [reading_tab, prepared_tab]
        assert snap["activeTabId"] == reading_tab, "background creation must not change the view"
        assert snap["visible"] is True
        page.wait_for_function("() => document.querySelectorAll('.canvas-tab').length === 2")

        # A dismissed panel stays dismissed through background creation and reload.
        page.evaluate("async () => { (await import('/static/lib/canvas-state.js')).dismiss(); }")
        hidden_tab = create_tab("While hidden", True)
        snap = page.evaluate("(convId) => window.__canvasReload(convId)", conv_id)
        assert [t["id"] for t in snap["tabs"]] == [reading_tab, prepared_tab, hidden_tab]
        assert snap["activeTabId"] == reading_tab
        assert snap["visible"] is False, "background creation must keep the panel dismissed"
        assert page.evaluate("(convId) => localStorage.getItem('canvas-dismissed.' + convId)", conv_id) == "true"

        # The user can still open the panel and find the background tabs.
        snap = page.evaluate(
            """async (convId) => {
            const canvas = await import('/static/lib/canvas-state.js');
            canvas.resummon();
            return canvas.currentSnapshot();
        }""",
            conv_id,
        )
        assert snap["visible"] is True
        assert snap["activeTabId"] == reading_tab
        page.wait_for_function("() => document.querySelectorAll('.canvas-tab').length === 3")


def test_browser_canvas_tab_close_uses_branded_dialog(built_static, chromium, config):
    """Closing a canvas tab from the UI confirms through the branded dialog (#1417).

    The tab [×] routes through ``closeTabFromUi``; the confirmation must be
    the DOM-assertable branded dialog, not native ``window.confirm``.
    """
    conv_id = seed_conversation(config, "Canvas tab close")
    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page
        page.goto(scenario.base + f"/?conv={conv_id}")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        # The test app has no ConversationManager, so REST mutations do not
        # broadcast canvas_update over the socket; refetch to render the strip,
        # as the other canvas scenarios do.
        page.evaluate(
            """async (convId) => {
            const canvas = await import('/static/lib/canvas-state.js');
            window.__canvasReload = async (id) => {
              await canvas.setActiveConv(id);
              return canvas.currentSnapshot();
            };
        }""",
            conv_id,
        )

        def create_tab(label):
            return page.evaluate(
                """async ([convId, label]) => {
                const response = await fetch(`/api/canvas/${convId}/new_tab`, {
                  method: 'POST',
                  headers: {'Content-Type': 'application/json'},
                  body: JSON.stringify({
                    widget_type: 'markdown_document',
                    data: {content: `# ${label}`},
                    label,
                  }),
                });
                if (!response.ok) throw new Error(`new_tab failed: ${response.status}`);
                return (await response.json()).tab_id;
            }""",
                [conv_id, label],
            )

        create_tab("Keep")
        closing = create_tab("Close me")
        page.evaluate("(convId) => window.__canvasReload(convId)", conv_id)
        page.wait_for_function("() => document.querySelectorAll('.canvas-tab').length === 2")

        # Click [×] on the tab → branded dialog with the generic prompt.
        page.get_by_role("button", name="Close tab Close me").click()
        message = page.wait_for_selector(".dc-confirm-dialog .dc-confirm-message")
        assert message.inner_text() == 'Close tab "Close me"?'

        # Approve → the tab closes (optimistic local update).
        page.click(".dc-confirm-dialog .dc-confirm-ok")
        page.wait_for_function("() => document.querySelectorAll('.canvas-tab').length === 1")

        # Click [×] again → cancel → the tab remains.
        page.get_by_role("button", name="Close tab Keep").click()
        message = page.wait_for_selector(".dc-confirm-dialog .dc-confirm-message")
        assert message.inner_text() == 'Close tab "Keep"?'
        page.click(".dc-confirm-dialog .dc-confirm-cancel")
        page.wait_for_function("() => document.querySelectorAll('.dc-confirm-backdrop').length === 0")
        assert page.evaluate("() => document.querySelectorAll('.canvas-tab').length") == 1

        close_posts = [
            request
            for request in scenario.requests
            if request.method == "POST" and request.url_path == f"/api/canvas/{conv_id}/close_tab"
        ]
        assert len(close_posts) == 1
        assert close_posts[0].json() == {"tab_id": closing}


def test_browser_canvas_resize_drag_survives_iframe(built_static, chromium, config):
    """The canvas divider keeps tracking after the pointer enters an iframe (#1577).

    ``#canvas-main`` animates its width, so a fast rightward drag leaves the
    rendered left edge behind the pointer: the pointer ends up over the widget
    iframe. Mouse events over an iframe go to the iframe document, so the
    parent used to miss every later ``mousemove`` and the final ``mouseup``.
    The drag froze and the width was never saved.
    """
    conv_id = seed_conversation(config, "Canvas resize test")
    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        page.evaluate(
            """async (convId) => {
            const response = await fetch(`/api/canvas/${convId}/new_tab`, {
              method: 'POST',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({
                widget_type: 'iframe_sandbox',
                data: {body: '<p>iframe target</p>', title: 'Frame'},
                label: 'Frame',
              }),
            });
            if (!response.ok) throw new Error(`new_tab failed: ${response.status}`);
            const canvas = await import('/static/lib/canvas-state.js');
            await canvas.setActiveConv(convId);
        }""",
            conv_id,
        )
        page.wait_for_selector("#canvas-main dc-widget-iframe-sandbox iframe", timeout=15000)
        # Let the panel's own open transition finish before measuring.
        page.evaluate(
            """async () => {
            const main = document.getElementById('canvas-main');
            await Promise.all(main.getAnimations({subtree: true}).map(a => a.finished));
            await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
        }"""
        )

        handle = page.locator("#canvas-resize-handle").bounding_box()
        assert handle is not None
        x = handle["x"] + handle["width"] / 2
        y = handle["y"] + handle["height"] / 2
        initial = page.evaluate("() => document.getElementById('canvas-main').getBoundingClientRect().width")
        target = "() => parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--canvas-width'))"

        page.mouse.move(x, y)
        page.mouse.down()
        # Nudge the handle so the drag starts, then jump into the widget iframe.
        # A single large jump never reaches the parent at all: the first event
        # is already delivered to the iframe document.
        page.mouse.move(x + 2, y)
        first = page.evaluate(target)
        assert abs(initial - first) <= 3

        page.mouse.move(x + 120, y)
        second = page.evaluate(target)
        assert first - second > 50, "drag stopped while the pointer was over the iframe"

        page.mouse.up()
        assert page.locator("#canvas-resize-handle").evaluate("h => h.classList.contains('dragging')") is False
        saved = page.evaluate("() => localStorage.getItem('canvas-width')")
        assert saved is not None
        assert abs(float(saved) - second) <= 1


def test_browser_vault_standalone_page(built_static, chromium, config):
    seed_vault_page(config)
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        open_vault_page(scenario)
        assert page.locator("wiki-page").evaluate("node => node._body") == "# Browser vault body\n"
        assert page.locator("wiki-page").evaluate("node => node._frontmatter.nested.rows") == [1, True, None]
        # #2264: the tab title names the loaded page from the URL path on
        # load, not the static shell title.
        assert page.title() == "Browser & 日本語 — DecafClaw Vault"
        # The title follows the rendered breadcrumb (.wiki-bc-page). The old
        # observer queried .wiki-page-title, which the breadcrumb rewrite
        # removed, so the tab title never updated in real use.
        page.locator("wiki-page").evaluate("""node => {
            node.querySelector('.wiki-bc-page').textContent = 'Breadcrumb Renamed';
        }""")
        page.wait_for_function("document.title === 'Breadcrumb Renamed — DecafClaw Vault'")
        assert page.locator("wiki-page").evaluate("node => node.page") == VAULT_PAGE_NAME
        assert page.url == scenario.base + VAULT_PAGE_URL_PATH
        assert [
            (request.path, request.query, request.authenticated)
            for request in scenario.requests
            if request.url_path.startswith("/api/vault")
        ] == [(f"/api/vault/{VAULT_PAGE_NAME}", [], True)]


def test_browser_vault_standalone_page_shell_allows_scroll(built_static, chromium, config):
    """#2208: the standalone vault page must scroll with its content.

    ``styles/variables.css`` locks the body to the viewport for the SPA chat
    layout (``height: var(--vh, 100vh); overflow: hidden``). The standalone
    ``/vault/{page}`` shell loads that stylesheet, so its inline body rule
    must override the lock — otherwise a long page clips instead of scrolling.
    """
    seed_vault_page(config)
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        open_vault_page(scenario)
        result = page.evaluate(
            """() => {
            // Grow the document past the viewport the way a long page would.
            const spacer = document.createElement('div');
            spacer.style.height = (window.innerHeight * 2) + 'px';
            document.body.append(spacer);
            const style = getComputedStyle(document.body);
            return {
                overflowY: style.overflowY,
                bodyHeight: document.body.getBoundingClientRect().height,
                innerHeight: window.innerHeight,
            };
        }"""
        )
        # The SPA lock keeps the body at viewport height with overflow
        # hidden, clipping everything past the fold.
        assert result["overflowY"] != "hidden", result
        assert result["bodyHeight"] > result["innerHeight"], result


def test_browser_vault_page_auto_refresh(built_static, chromium, config):
    vault_page_path = seed_vault_page(config)
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        open_vault_page(scenario)
        assert page.locator("wiki-page").evaluate("node => node._body") == "# Browser vault body\n"

        # An agent/tool write lands on disk; app.js fans the WebSocket
        # vault_changed message out as this window event.
        vault_page_path.write_text("---\nsummary: Browser summary\n---\n# Refreshed body\n")
        page.evaluate(
            """path => window.dispatchEvent(new CustomEvent('vault-changed', {
                detail: { type: 'vault_changed', path, kind: 'update' },
            }))""",
            f"{VAULT_PAGE_NAME}.md",
        )
        page.wait_for_function(
            "document.querySelector('wiki-page')._body.includes('Refreshed body')",
        )
        assert page.locator("wiki-page .wiki-page-body").inner_text().strip() == "Refreshed body"


def test_browser_vault_standalone_editor_navigation(built_static, chromium, config):
    page_a_name = "agent/pages/Standalone-Nav-A"
    page_b_name = "agent/pages/Standalone-Nav-B"
    page_a_path = config.vault_root / f"{page_a_name}.md"
    page_b_path = config.vault_root / f"{page_b_name}.md"
    page_a_path.parent.mkdir(parents=True, exist_ok=True)
    page_a_path.write_text(f"# Page A Body\n\nLink to [[{page_b_name}]]\n")
    page_b_path.write_text(f"# Page B Body\n\nLink to [[{page_a_name}]]\n")

    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate("localStorage.setItem('wiki-edit-mode', 'true')")
        url_a = f"{scenario.base}/vault/{page_a_name}"
        url_b = f"{scenario.base}/vault/{page_b_name}"

        with page.expect_response("**/api/auth/me"):
            page.goto(url_a)
        page.wait_for_function("document.querySelector('wiki-page')._loaded")
        page.wait_for_selector("wiki-page wiki-editor .milkdown .ProseMirror")
        # #2264: the tab title names the loaded page.
        page.wait_for_function("document.title === 'Standalone-Nav-A — DecafClaw Vault'")

        # Edit heading in Page A so there is a pending save
        page.locator("wiki-page wiki-editor .milkdown .ProseMirror h1").click()
        page.keyboard.type(" Edited")
        page.wait_for_function("document.querySelector('wiki-page wiki-editor')._status === 'editing'")

        # 1. Plain click on wiki-link to Page B navigates and preserves pending save
        link_to_b = page.locator("wiki-page wiki-editor a.wiki-link")
        link_to_b.click()

        page.wait_for_url(url_b)
        page.wait_for_function(
            f"document.querySelector('wiki-page').page === '{page_b_name}' && document.querySelector('wiki-page')._loaded"
        )
        assert page.url == url_b
        # #2264: navigating updates the tab title to the active page.
        page.wait_for_function("document.title === 'Standalone-Nav-B — DecafClaw Vault'")
        assert page_a_path.read_text().startswith("# Page A Body Edited\n")

        # 2. On Page B, Alt+click opens the popover, then the Open button navigates back to Page A
        page.wait_for_selector("wiki-page wiki-editor a.wiki-link")
        link_to_a = page.locator("wiki-page wiki-editor a.wiki-link")
        link_to_a.click(modifiers=["Alt"])
        page.wait_for_selector(".wiki-link-popover")
        page.locator(".wiki-link-popover button.wiki-link-popover-goto").click()

        page.wait_for_url(url_a)
        page.wait_for_function(
            f"document.querySelector('wiki-page').page === '{page_a_name}' && document.querySelector('wiki-page')._loaded"
        )
        assert page.url == url_a
        page.wait_for_function("document.title === 'Standalone-Nav-A — DecafClaw Vault'")

        # 3. Browser back button navigates back to Page B via popstate
        page.go_back()
        page.wait_for_url(url_b)
        page.wait_for_function(
            f"document.querySelector('wiki-page').page === '{page_b_name}' && document.querySelector('wiki-page')._loaded"
        )
        assert page.url == url_b
        page.wait_for_function("document.title === 'Standalone-Nav-B — DecafClaw Vault'")


def test_browser_vault_sidebars(built_static, chromium, config):
    seed_vault_page(config)
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate("""async () => {
            await Promise.all([
                import('/static/components/vault-sidebar.js'),
                import('/static/components/tags-sidebar.js'),
            ]);
            const sidebar = document.createElement('vault-sidebar');
            sidebar.id = 'browser-vault-sidebar';
            sidebar._vaultFolder = 'agent/pages';
            document.body.append(sidebar);
            await sidebar.updateComplete;
            sidebar.active = true;

            const tags = document.createElement('tags-sidebar');
            tags.id = 'browser-tags-sidebar';
            document.body.append(tags);
            await tags.updateComplete;
            tags.active = true;
        }""")
        page.wait_for_function("""() =>
            document.querySelector('#browser-vault-sidebar')._wikiPages.length === 1
            && !document.querySelector('#browser-vault-sidebar')._loading
            && document.querySelector('#browser-tags-sidebar')._tags.length === 1
            && !document.querySelector('#browser-tags-sidebar')._loading
        """)
        assert page.locator("#browser-vault-sidebar").evaluate("node => node._wikiPages[0].path") == VAULT_PAGE_NAME
        assert page.locator("#browser-tags-sidebar").evaluate("node => node._tags[0].pages") == [
            f"{VAULT_PAGE_NAME}.md"
        ]
        page.locator("#browser-vault-sidebar button", has_text="Recent").click()
        page.wait_for_function("""() => {
            const sidebar = document.querySelector('#browser-vault-sidebar');
            return sidebar._recentPages.length === 1 && !sidebar._loading;
        }""")
        assert [
            (request.path, request.query, request.authenticated)
            for request in scenario.requests
            if request.method == "GET"
        ] == [
            ("/api/bookmarks", [], True),
            ("/api/vault", [("folder", "agent/pages")], True),
            ("/api/vault/tags", [], True),
            ("/api/vault/recent", [], True),
        ]

        page.locator("#browser-vault-sidebar button", has_text="Browse").click()
        page.wait_for_function("""() => {
            const sidebar = document.querySelector('#browser-vault-sidebar');
            return sidebar.querySelector('.wiki-new-page-btn') !== null && !sidebar._loading;
        }""")
        page.locator("#browser-vault-sidebar .wiki-new-page-btn").click()
        # The branded prompt replaces the native one (#1417).
        message = page.wait_for_selector(".dc-confirm-dialog .dc-confirm-message")
        assert message is not None and message.inner_text() == "New page name:"
        page.fill(".dc-confirm-input", "Created #1")
        page.click(".dc-confirm-dialog .dc-confirm-ok")
        created_vault_page = config.vault_root / "agent/pages/Created #1.md"
        page.wait_for_function("""() => {
            const sidebar = document.querySelector('#browser-vault-sidebar');
            return sidebar._wikiPages.some(item => item.path === 'agent/pages/Created #1')
                && !sidebar._loading;
        }""")
        assert created_vault_page.exists()

        page.locator("#browser-vault-sidebar .wiki-new-folder-btn").click()
        message = page.wait_for_selector(".dc-confirm-dialog .dc-confirm-message")
        assert message is not None and message.inner_text() == "New folder name:"
        page.fill(".dc-confirm-input", "Folder #1")
        page.click(".dc-confirm-dialog .dc-confirm-ok")
        page.wait_for_function("""() => {
            const sidebar = document.querySelector('#browser-vault-sidebar');
            return sidebar._vaultFolder === 'agent/pages/Folder #1' && !sidebar._loading;
        }""")
        assert (config.vault_root / "agent/pages/Folder #1").is_dir()
        assert [
            (request.method, request.path, request.json(), request.content_type, request.authenticated)
            for request in scenario.requests
            if request.method in {"POST", "PUT", "DELETE"}
        ] == [
            ("POST", "/api/vault", {"name": "agent/pages/Created #1"}, "application/json", True),
            (
                "POST",
                "/api/vault/folders",
                {"folder": "agent/pages/Folder #1"},
                "application/json",
                True,
            ),
        ]


def test_browser_vault_editor_conflicts(built_static, chromium, config):
    vault_page_path = seed_vault_page(config)
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate(
            """async (pageName) => {
            await import('/static/components/wiki-editor.js');
            const editor = document.createElement('wiki-editor');
            editor.id = 'browser-vault-editor';
            editor.page = pageName;
            editor.content = 'stale editor body';
            editor.modified = 0;
            document.body.append(editor);
            await editor.updateComplete;
            editor._status = 'conflict';
            await editor.updateComplete;
        }""",
            VAULT_PAGE_NAME,
        )
        page.locator("#browser-vault-editor .wiki-editor-conflict button", has_text="Reload").click()
        page.wait_for_function("""() => {
            const editor = document.querySelector('#browser-vault-editor');
            return editor.content === '# Browser vault body\\n' && editor._status === 'saved';
        }""")
        assert [
            (request.path, request.query, request.authenticated)
            for request in scenario.requests
            if request.method == "GET"
        ] == [(f"/api/vault/{VAULT_PAGE_NAME}", [], True)]

        vault_editor = page.locator("#browser-vault-editor .milkdown .ProseMirror")
        initial_vault_mtime = page.evaluate("document.querySelector('#browser-vault-editor').modified")
        vault_editor.fill("Saved through generated client")
        page.wait_for_function("document.querySelector('#browser-vault-editor')._status === 'editing'")
        page.evaluate("document.querySelector('#browser-vault-editor').flushSave()")
        page.wait_for_function("document.querySelector('#browser-vault-editor')._status === 'saved'")
        assert vault_page_path.read_text().endswith("# Saved through generated client\n")

        stale_vault_mtime = vault_page_path.stat().st_mtime
        vault_page_path.write_text("# Server conflict")
        os.utime(vault_page_path, (stale_vault_mtime + 100, stale_vault_mtime + 100))
        vault_editor.fill("Forced through generated client")
        page.wait_for_function("document.querySelector('#browser-vault-editor')._status === 'editing'")
        page.evaluate("document.querySelector('#browser-vault-editor').flushSave()")
        page.wait_for_function("document.querySelector('#browser-vault-editor')._status === 'conflict'")
        page.locator("#browser-vault-editor .wiki-editor-conflict button", has_text="Overwrite").click()
        page.wait_for_function("document.querySelector('#browser-vault-editor')._status === 'saved'")
        assert vault_page_path.read_text().endswith("# Forced through generated client\n")
        assert [
            (request.method, request.path, request.json(), request.content_type, request.authenticated)
            for request in scenario.requests
            if request.method in {"POST", "PUT", "DELETE"}
        ] == [
            (
                "PUT",
                f"/api/vault/{VAULT_PAGE_NAME}",
                {
                    "content": "# Saved through generated client\n",
                    "modified": initial_vault_mtime,
                },
                "application/json",
                True,
            ),
            (
                "PUT",
                f"/api/vault/{VAULT_PAGE_NAME}",
                {
                    "content": "# Forced through generated client\n",
                    "modified": stale_vault_mtime,
                },
                "application/json",
                True,
            ),
            (
                "PUT",
                f"/api/vault/{VAULT_PAGE_NAME}",
                {
                    "content": "# Forced through generated client\n",
                },
                "application/json",
                True,
            ),
        ]
        assert len(scenario.failed_requests) == 1
        assert scenario.failed_requests[0].endswith(
            "/api/vault/agent/pages/Browser%20%26%20%E6%97%A5%E6%9C%AC%E8%AA%9E"
        )
        scenario.failed_requests.clear()


def test_browser_vault_page_metadata_rename_delete(built_static, chromium, config):
    vault_page_path = seed_vault_page(config)
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        open_vault_page(scenario)
        vault_page_path.write_text("---\nsummary: External summary\n---\n# Externally changed body\n")
        page.evaluate("document.querySelector('wiki-page')._onMetadataReload()")
        page.wait_for_function("""() => {
            const wikiPage = document.querySelector('wiki-page');
            return wikiPage._loaded && wikiPage._body === '# Externally changed body\\n';
        }""")
        metadata_modified = page.evaluate("document.querySelector('wiki-page')._modified")
        page.evaluate("""() => document.querySelector('wiki-page')._onMetadataRawSave(
            new CustomEvent('metadata-raw-save', {
                detail: {raw: 'summary: Generated write\\nnested: [1, true, null]'},
            }))""")
        page.wait_for_function("""() => document.querySelector('wiki-page')
            ._frontmatter.summary === 'Generated write'""")
        assert "nested: [1, true, null]" in vault_page_path.read_text()

        renamed_vault_name = "agent/archive/Renamed 日本語 #1"
        renamed_vault_path = config.vault_root / f"{renamed_vault_name}.md"
        page.locator("wiki-page .wiki-rename-btn").click()
        page.locator("wiki-page .wiki-rename-input").fill(renamed_vault_name)
        expect_window_event(page, "wiki-open", "vaultPageRenamed")
        with page.expect_response("**/api/vault/agent/pages/Browser**") as rename_response:
            page.locator("wiki-page .wiki-rename-ok").click()
        assert rename_response.value.status == 200
        page.wait_for_function("window.vaultPageRenamed === true")
        assert renamed_vault_path.exists()
        assert not vault_page_path.exists()

        page.evaluate(
            """name => { document.querySelector('wiki-page').page = name; }""",
            renamed_vault_name,
        )
        page.wait_for_function("""() => document.querySelector('wiki-page')._loaded
            && document.querySelector('wiki-page').page
                === 'agent/archive/Renamed 日本語 #1'""")
        expect_window_event(page, "wiki-close", "vaultPageClosed")
        page.locator("wiki-page .wiki-delete-btn").click()
        # The branded confirm replaces the native one (#1417).
        message = page.wait_for_selector(".dc-confirm-dialog .dc-confirm-message")
        assert message is not None and message.inner_text() == f'Delete "{renamed_vault_name}"?'
        with page.expect_response("**/api/vault/agent/archive/Renamed**") as delete_response:
            page.click(".dc-confirm-dialog .dc-confirm-ok")
        assert delete_response.value.status == 200
        page.wait_for_function("window.vaultPageClosed === true")
        assert not renamed_vault_path.exists()

        assert [
            (request.method, request.path, request.json(), request.content_type, request.authenticated)
            for request in scenario.requests
            if request.method in {"POST", "PUT", "DELETE"}
        ] == [
            (
                "PUT",
                f"/api/vault/{VAULT_PAGE_NAME}",
                {
                    "frontmatter_raw": "summary: Generated write\nnested: [1, true, null]",
                    "modified": metadata_modified,
                },
                "application/json",
                True,
            ),
            (
                "PUT",
                f"/api/vault/{VAULT_PAGE_NAME}",
                {
                    "rename_to": renamed_vault_name,
                },
                "application/json",
                True,
            ),
            ("DELETE", f"/api/vault/{renamed_vault_name}", None, None, True),
        ]


def test_browser_config_files(built_static, chromium, config):
    config_file_path = config.workspace_path / "schedules" / "Config Browser #1.md"
    config_file_path.parent.mkdir(parents=True, exist_ok=True)
    config_file_path.write_text("# Initial config\n")
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate("""async () => {
            await import('/static/components/config-panel.js');
            const panel = document.createElement('config-panel');
            panel.id = 'browser-config-panel';
            document.body.append(panel);
        }""")
        page.wait_for_function("""() => {
            const panel = document.querySelector('#browser-config-panel');
            return panel._files.some(file => file.path === 'workspace/schedules/Config Browser #1.md')
                && !panel._loading;
        }""")

        page.locator(
            "#browser-config-panel .config-file-item",
            has_text="AGENT.md",
        ).click()
        page.wait_for_function("""() => document.querySelector('#browser-config-panel')
            ._selectedFile?.path === 'AGENT.md'""")
        assert (
            page.evaluate("""document.querySelector(
            '#browser-config-panel wiki-editor').content.length > 0""")
            is True
        )
        assert (
            page.evaluate("""document.querySelector(
            '#browser-config-panel wiki-editor').modified""")
            == 0
        )

        page.locator("#browser-config-panel .config-back-btn").click()
        page.wait_for_function("""() => {
            const panel = document.querySelector('#browser-config-panel');
            return panel._selectedFile === null && !panel._loading;
        }""")
        page.locator(
            "#browser-config-panel .config-file-item",
            has_text="Config Browser #1.md",
        ).click()
        page.wait_for_function("""() => document.querySelector('#browser-config-panel')
            ._selectedFile?.path === 'workspace/schedules/Config Browser #1.md'""")
        config_editor = page.locator("#browser-config-panel wiki-editor .milkdown .ProseMirror")
        initial_config_mtime = page.evaluate("""document.querySelector(
            '#browser-config-panel wiki-editor').modified""")
        config_editor.fill("Saved through generated config")
        page.wait_for_function("""document.querySelector(
            '#browser-config-panel wiki-editor')._status === 'editing'""")
        page.evaluate("""document.querySelector(
            '#browser-config-panel wiki-editor').flushSave()""")
        page.wait_for_function("""document.querySelector(
            '#browser-config-panel wiki-editor')._status === 'saved'""")
        assert config_file_path.read_text() == "# Saved through generated config\n"

        saved_config_mtime = config_file_path.stat().st_mtime
        config_file_path.write_text("# First external config change\n")
        os.utime(config_file_path, (saved_config_mtime + 100, saved_config_mtime + 100))
        config_editor.fill("First stale config edit")
        page.wait_for_function("""document.querySelector(
            '#browser-config-panel wiki-editor')._status === 'editing'""")
        page.evaluate("""document.querySelector(
            '#browser-config-panel wiki-editor').flushSave()""")
        page.wait_for_function("""document.querySelector(
            '#browser-config-panel wiki-editor')._status === 'conflict'""")
        page.locator(
            "#browser-config-panel .wiki-editor-conflict button",
            has_text="Reload",
        ).click()
        page.wait_for_function("""() => {
            const editor = document.querySelector('#browser-config-panel wiki-editor');
            return editor.content === '# First external config change\\n'
                && editor._status === 'saved';
        }""")

        reloaded_config_mtime = config_file_path.stat().st_mtime
        config_file_path.write_text("# Second external config change\n")
        os.utime(config_file_path, (reloaded_config_mtime + 100, reloaded_config_mtime + 100))
        config_editor.fill("Forced through generated config")
        page.wait_for_function("""document.querySelector(
            '#browser-config-panel wiki-editor')._status === 'editing'""")
        page.evaluate("""document.querySelector(
            '#browser-config-panel wiki-editor').flushSave()""")
        page.wait_for_function("""document.querySelector(
            '#browser-config-panel wiki-editor')._status === 'conflict'""")
        page.locator(
            "#browser-config-panel .wiki-editor-conflict button",
            has_text="Overwrite",
        ).click()
        page.wait_for_function("""document.querySelector(
            '#browser-config-panel wiki-editor')._status === 'saved'""")
        assert config_file_path.read_text() == "# Forced through generated config\n"

        config_path = "/api/config/files/workspace/schedules/Config Browser #1.md"
        assert [
            (
                request.method,
                request.path,
                request.json() if request.method == "PUT" else None,
                request.content_type,
                request.authenticated,
            )
            for request in scenario.requests
        ] == [
            ("GET", "/api/config/files", None, None, True),
            ("GET", "/api/config/files/AGENT.md", None, None, True),
            ("GET", "/api/config/files", None, None, True),
            ("GET", config_path, None, None, True),
            (
                "PUT",
                config_path,
                {
                    "content": "# Saved through generated config\n",
                    "modified": initial_config_mtime,
                },
                "application/json",
                True,
            ),
            (
                "PUT",
                config_path,
                {
                    "content": "# First stale config edit\n",
                    "modified": saved_config_mtime,
                },
                "application/json",
                True,
            ),
            ("GET", config_path, None, None, True),
            (
                "PUT",
                config_path,
                {
                    "content": "# Forced through generated config\n",
                    "modified": reloaded_config_mtime,
                },
                "application/json",
                True,
            ),
            (
                "PUT",
                config_path,
                {
                    "content": "# Forced through generated config\n",
                },
                "application/json",
                True,
            ),
        ]
        assert len(scenario.failed_requests) == 2
        assert all(
            request.endswith(
                "/api/config/files/workspace/schedules/Config%20Browser%20%231.md",
            )
            for request in scenario.failed_requests
        )
        scenario.failed_requests.clear()


SCHEDULE_NAME = "Browser_Schedule-1"
ENCODED_SCHEDULE = "/api/schedules/Browser_Schedule-1"


def seed_schedule(config):
    schedule_path = config.agent_path / "schedules" / f"{SCHEDULE_NAME}.md"
    schedule_path.parent.mkdir(parents=True, exist_ok=True)
    schedule_path.write_text(
        "---\nschedule: '0 3 * * *'\nenabled: true\nmodel: browser-model\n---\n# Initial schedule\n",
    )
    return schedule_path


def schedule_requests(scenario):
    return [
        (request.method, request.raw_path, request.json(), request.content_type, request.authenticated)
        for request in scenario.requests
        if request.url_path in {"/api/models", "/api/schedules"} or request.url_path.startswith("/api/schedules/")
    ]


def test_browser_schedule_sidebar(built_static, chromium, config, fake_schedule_runs):
    seed_schedule_models(config)
    schedule_path = seed_schedule(config)
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate("""async () => {
            await import('/static/components/schedules-sidebar.js');
            const sidebar = document.createElement('schedules-sidebar');
            sidebar.id = 'browser-schedules-sidebar';
            document.body.append(sidebar);
            await sidebar.updateComplete;
            sidebar.active = true;
        }""")
        page.wait_for_function(
            """name => {
            const sidebar = document.querySelector('#browser-schedules-sidebar');
            return sidebar?._schedules?.some(item => item.name === name) && !sidebar._loading;
        }""",
            arg=SCHEDULE_NAME,
        )

        schedule_row = page.locator(
            "#browser-schedules-sidebar .schedule-row",
            has_text=SCHEDULE_NAME,
        )
        with page.expect_response("**/api/schedules/Browser_Schedule-1") as toggle_response:
            schedule_row.locator(".schedule-enabled-toggle").uncheck()
        assert toggle_response.value.status == 200
        page.wait_for_function(
            """name => {
            const sidebar = document.querySelector('#browser-schedules-sidebar');
            return sidebar._schedules.find(item => item.name === name)?.enabled === false
                && !sidebar._loading;
        }""",
            arg=SCHEDULE_NAME,
        )
        assert "enabled: false" in schedule_path.read_text()

        with page.expect_response("**/api/schedules/*/run") as sidebar_run_response:
            schedule_row.locator(".schedule-row-run").click()
        assert sidebar_run_response.value.status == 202
        page.wait_for_function(
            """name => document.querySelector(
            '#browser-schedules-sidebar')._runStatus[name] === 'started'""",
            arg=SCHEDULE_NAME,
        )
        assert schedule_requests(scenario) == [
            ("GET", "/api/schedules", None, None, True),
            ("PUT", ENCODED_SCHEDULE, {"enabled": False}, "application/json", True),
            ("GET", "/api/schedules", None, None, True),
            ("POST", ENCODED_SCHEDULE + "/run", None, None, True),
        ]


def test_browser_schedule_page_edits(built_static, chromium, config, fake_schedule_runs):
    seed_schedule_models(config)
    schedule_path = seed_schedule(config)
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate(
            """async (name) => {
            await import('/static/components/schedule-page.js');
            const schedulePage = document.createElement('schedule-page');
            schedulePage.id = 'browser-schedule-page';
            schedulePage.name = name;
            document.body.append(schedulePage);
        }""",
            SCHEDULE_NAME,
        )
        page.wait_for_function(
            """name => {
            const schedulePage = document.querySelector('#browser-schedule-page');
            return schedulePage?._data?.name === name && !schedulePage._loading
                && schedulePage._modelsLoaded
                && schedulePage._models.includes('browser-model');
        }""",
            arg=SCHEDULE_NAME,
        )
        assert page.evaluate("""document.querySelector(
            '#browser-schedule-page schedule-metadata').models""") == ["browser-model"]

        with page.expect_response("**/api/schedules/*/run") as page_run_response:
            page.locator("#browser-schedule-page .schedule-run-btn").click()
        assert page_run_response.value.status == 202
        page.wait_for_function("""() => document.querySelector(
            '#browser-schedule-page')._runStatus === 'started'""")

        expect_window_event(page, "schedule-saved", "scheduleSaved")
        channel = page.locator("#browser-schedule-page .sched-md-channel")
        channel.fill("browser-channel")
        channel.dispatch_event("change")
        page.wait_for_function("""() => window.scheduleSaved === true && document.querySelector(
            '#browser-schedule-page')._data.channel === 'browser-channel'""")
        assert "channel: browser-channel" in schedule_path.read_text()

        schedule_editor = page.locator("#browser-schedule-page wiki-editor .milkdown .ProseMirror")
        schedule_editor.fill("Saved through generated schedule")
        page.wait_for_function("""document.querySelector(
            '#browser-schedule-page wiki-editor')._status === 'editing'""")
        expect_window_event(page, "schedule-saved", "scheduleSaved")
        page.evaluate("""document.querySelector(
            '#browser-schedule-page wiki-editor').flushSave()""")
        page.wait_for_function("""() => window.scheduleSaved === true && document.querySelector(
            '#browser-schedule-page wiki-editor')._status === 'saved'""")
        assert "# Saved through generated schedule\n" in schedule_path.read_text()

        schedule_path.write_text(
            schedule_path.read_text().replace("# Saved through generated schedule\n\n", "# Server schedule\n")
        )
        page.evaluate(
            """node => { node._status = 'conflict'; }""",
            page.locator("#browser-schedule-page wiki-editor").element_handle(),
        )
        page.locator(
            "#browser-schedule-page .wiki-editor-conflict button",
            has_text="Reload",
        ).click()
        page.wait_for_function("""() => {
            const editor = document.querySelector('#browser-schedule-page wiki-editor');
            return editor.content.includes('Server schedule') && editor._status === 'saved';
        }""")

        schedule_editor.fill("Forced through generated schedule")
        page.wait_for_function("""document.querySelector(
            '#browser-schedule-page wiki-editor')._status === 'editing'""")
        page.evaluate(
            """node => { node._status = 'conflict'; }""",
            page.locator("#browser-schedule-page wiki-editor").element_handle(),
        )
        expect_window_event(page, "schedule-saved", "scheduleSaved")
        page.locator(
            "#browser-schedule-page .wiki-editor-conflict button",
            has_text="Overwrite",
        ).click()
        page.wait_for_function("""() => window.scheduleSaved === true && document.querySelector(
            '#browser-schedule-page wiki-editor')._status === 'saved'""")
        assert "# Forced through generated schedule\n" in schedule_path.read_text()

        requests = schedule_requests(scenario)
        assert all(request[4] for request in requests)
        assert ("GET", "/api/models", None, None, True) in requests
        assert ("GET", ENCODED_SCHEDULE, None, None, True) in requests
        assert ("PUT", ENCODED_SCHEDULE, {"channel": "browser-channel"}, "application/json", True) in requests
        saved_schedule_requests = [
            request
            for request in requests
            if request[0] == "PUT"
            and request[1] == ENCODED_SCHEDULE
            and request[2].get("content") == "# Saved through generated schedule\n"
        ]
        assert len(saved_schedule_requests) == 1
        assert isinstance(saved_schedule_requests[0][2].get("modified"), float)
        assert saved_schedule_requests[0][3:] == ("application/json", True)
        assert (
            "PUT",
            ENCODED_SCHEDULE,
            {
                "content": "# Forced through generated schedule\n",
            },
            "application/json",
            True,
        ) in requests
        assert sum(request[0] == "POST" and request[1] == ENCODED_SCHEDULE + "/run" for request in requests) == 1


def test_browser_schedule_overlay_reset(built_static, chromium, config):
    seed_schedule_models(config)
    dream_overlay = config.agent_path / "schedules" / "dream.md"
    dream_overlay.parent.mkdir(parents=True, exist_ok=True)
    dream_overlay.write_text(
        "---\nschedule: '0 4 * * *'\nenabled: true\n---\n# Browser dream overlay\n",
    )
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate("""async () => {
            await import('/static/components/schedule-page.js');
            const schedulePage = document.createElement('schedule-page');
            schedulePage.id = 'browser-schedule-page';
            schedulePage.name = 'dream';
            document.body.append(schedulePage);
        }""")
        page.wait_for_function("""() => {
            const schedulePage = document.querySelector('#browser-schedule-page');
            return schedulePage?._data?.name === 'dream' && schedulePage._data.has_overlay
                && !schedulePage._loading && schedulePage._modelsLoaded;
        }""")
        page.evaluate("""() => {
            document.querySelector('#browser-schedule-page wiki-editor')
                .dataset.beforeReset = 'true';
        }""")
        page.locator("#browser-schedule-page .schedule-reset-btn").click()
        # The branded confirm replaces the native one (#1417).
        message = page.wait_for_selector(".dc-confirm-dialog .dc-confirm-message")
        assert message is not None and message.inner_text() == 'Reset "dream" to its skill default?'
        page.click(".dc-confirm-dialog .dc-confirm-ok")
        page.wait_for_function("""() => {
            const schedulePage = document.querySelector('#browser-schedule-page');
            const editor = schedulePage.querySelector('wiki-editor');
            return schedulePage._data?.name === 'dream'
                && !schedulePage._data?.has_overlay && !schedulePage._loading
                && editor?.dataset.beforeReset !== 'true';
        }""")
        assert not dream_overlay.exists()
        requests = schedule_requests(scenario)
        assert all(request[4] for request in requests)
        assert ("DELETE", "/api/schedules/dream/overlay", None, None, True) in requests


def test_browser_auth_me_without_body_decoding(built_static, chromium, config):
    seed_vault_page(config)
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        vault_url = scenario.base + VAULT_PAGE_URL_PATH
        page.route("**/api/auth/me", lambda route: route.fulfill(status=200, body="not JSON"))
        with page.expect_response("**/api/auth/me"):
            page.goto(vault_url)
        page.wait_for_function("document.querySelector('wiki-page')._loaded")
        assert page.url == vault_url


def test_browser_auth_logout_redirects_guard(built_static, chromium, config):
    seed_vault_page(config)
    with browser_scenario(built_static, chromium, config) as scenario:
        page, base = scenario.page, scenario.base
        vault_url = base + VAULT_PAGE_URL_PATH
        page.evaluate("""async () => {
            const { AuthClient } = await import('/static/lib/auth-client.js');
            await new AuthClient().logout();
        }""")
        assert not any(cookie["name"] == "decafclaw_session" for cookie in page.context.cookies())
        assert [(request.method, request.path) for request in scenario.requests] == [
            ("POST", "/api/auth/logout"),
        ]
        page.route(base + "/", lambda route: route.fulfill(body="Login destination"))
        page.route(
            vault_url,
            lambda route: route.fulfill(
                content_type="text/html",
                body=(scenario.static / "vault.html").read_text(),
            ),
        )
        with page.expect_response("**/api/auth/me") as guard_response:
            page.goto(vault_url)
        assert guard_response.value.status == 401
        page.wait_for_url(base + "/")
        assert base + "/api/auth/me" in scenario.failed_requests
        assert set(scenario.failed_requests) <= {
            base + "/api/auth/me",
            base + "/api/bookmarks",
            base + "/api/vault/agent/pages/Browser%20%26%20%E6%97%A5%E6%9C%AC%E8%AA%9E",
        }, scenario.failed_requests
        scenario.failed_requests.clear()


def test_browser_shell_command_and_result(built_static, chromium, config):
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate("""async () => {
            const { MessageStore } = await import('/static/lib/message-store.js');
            const { MESSAGE_TYPES } = await import('/static/lib/message-types.js');
            await import('/static/components/chat-view.js');
            const store = new MessageStore(() => {});
            store.handleMessage({ type: MESSAGE_TYPES.CONV_HISTORY, conv_id: '1', messages: [
                { role: 'assistant', tool_calls: [{ id: 'tc1', function: { name: 'shell', arguments: JSON.stringify({command: 'echo <hello>'}) } }], timestamp: 't1' },
                { role: 'tool', tool_call_id: 'tc1', content: '<hello>', timestamp: 't2' },
            ] }, '1');
            const view = document.createElement('chat-view');
            view.id = 'shell-test-view';
            view._convId = '1';
            view._messages = store.currentMessages;
            document.body.append(view);
            await view.updateComplete;
        }""")
        page.locator("#shell-test-view .tool-result-header").click()
        page.wait_for_function("""() => document.querySelector('#shell-test-view')
            .textContent.includes('echo <hello>')""")
        details = page.locator("#shell-test-view .tool-result-detail pre").all_text_contents()
        assert details == ["echo <hello>", "<hello>"]
        assert page.locator("#shell-test-view hello").count() == 0


def test_browser_thinking_survives_history_reload(built_static, chromium, config):
    """A thinking-only tool-call iteration keeps its thought row after reload (#1627)."""
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate("""async () => {
            const { MessageStore } = await import('/static/lib/message-store.js');
            const { MESSAGE_TYPES } = await import('/static/lib/message-types.js');
            await import('/static/components/chat-view.js');
            window.__thinkingStore = new MessageStore(() => {});
            window.__mountThinkingView = async () => {
                document.querySelector('#thinking-test-view')?.remove();
                const view = document.createElement('chat-view');
                view.id = 'thinking-test-view';
                view._convId = '1';
                view._messages = window.__thinkingStore.currentMessages;
                document.body.append(view);
                await view.updateComplete;
            };
            window.__loadThinkingHistory = () => {
                window.__thinkingStore.handleMessage({ type: MESSAGE_TYPES.CONV_HISTORY, conv_id: '1', messages: [
                    { role: 'user', content: 'List the files.' },
                    { role: 'assistant', content: '', thinking: 'I should inspect the directory first.', tool_calls: [
                        { id: 'tc1', function: { name: 'workspace_list', arguments: '{}' } },
                    ], timestamp: 't1' },
                    { role: 'tool', tool_call_id: 'tc1', content: 'a.txt', timestamp: 't2' },
                    { role: 'assistant', content: 'One file: a.txt.', timestamp: 't3' },
                ] }, '1');
            };
            window.__loadThinkingHistory();
            await window.__mountThinkingView();
        }""")
        view = page.locator("#thinking-test-view")
        view.locator("thinking-message .thought-block summary").wait_for()
        assert "I should inspect the directory first." in (
            view.locator("thinking-message .thought-body").text_content() or ""
        )

        # Simulate switching away and back: clear the store, reload history, remount.
        page.evaluate("""async () => {
            window.__thinkingStore.clear();
            window.__loadThinkingHistory();
            await window.__mountThinkingView();
        }""")
        view = page.locator("#thinking-test-view")
        view.locator("thinking-message .thought-block summary").wait_for()
        assert view.locator("thinking-message").count() == 1
        assert "I should inspect the directory first." in (
            view.locator("thinking-message .thought-body").text_content() or ""
        )
        assert view.locator("assistant-message").count() == 1


def test_browser_streaming_provenance_waits_for_content(built_static, chromium, config):
    """Capsules ride the assistant message once it streams, not an empty bubble (#1539 follow-up)."""
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate("""async () => {
            await import('/static/components/chat-view.js');
            const store = Object.assign(new EventTarget(), {
                currentConvId: '1',
                currentMessages: [{ role: 'user', content: 'What should I drink?' }],
                streamingText: '',
                streamingThinking: '',
                streamingProvenance: { facts: [{ fact: 'User prefers espresso.' }] },
                isBusy: true,
                toolStatus: null,
                pendingConfirms: [],
                hasMore: false,
            });
            const view = document.createElement('chat-view');
            view.id = 'streaming-provenance-view';
            view.store = store;
            document.body.append(view);
            await view.updateComplete;
            window.__streamingStore = store;
        }""")
        view = page.locator("#streaming-provenance-view")
        view.locator(".thinking-indicator").wait_for(state="attached")
        assert view.locator("chat-message").count() == 1
        assert view.locator("turn-provenance-row button.turn-provenance-capsule").count() == 0

        page.evaluate("""async () => {
            window.__streamingStore.streamingText = 'Espresso.';
            window.__streamingStore.dispatchEvent(new Event('change'));
            const view = document.querySelector('#streaming-provenance-view');
            await view.updateComplete;
            await view.updateComplete;
        }""")
        capsule = view.locator("chat-message turn-provenance-row button.turn-provenance-capsule")
        capsule.wait_for(state="attached")
        assert "1 fact" in (capsule.text_content() or "")


def test_browser_turn_provenance_capsules(built_static, chromium, config):
    """The assistant turn renders provenance capsules and expands one at a time (#1563)."""
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate("""async () => {
            const { MessageStore } = await import('/static/lib/message-store.js');
            const { MESSAGE_TYPES } = await import('/static/lib/message-types.js');
            await import('/static/components/chat-view.js');
            const store = new MessageStore(() => {});
            store.handleMessage({ type: MESSAGE_TYPES.CONV_HISTORY, conv_id: '1', messages: [
                { role: 'user', content: 'What should I drink?' },
                {
                    role: 'assistant',
                    content: 'Espresso.',
                    timestamp: 't1',
                    provenance: {
                        facts: [{ fact: 'User prefers espresso.' }],
                        journals: [{ timestamp: '2026-11-19 09:00', text: 'Thinking about provenance.' }],
                        vault: [{ page: 'agent/pages/decafclaw.md', score: 0.82, excerpt: 'Agent testbed.' }],
                        scratchpad: [{ timestamp: '2026-11-19T10:00:00Z', text: 'Ship capsules.' }],
                    },
                },
            ] }, '1');
            const view = document.createElement('chat-view');
            view.id = 'provenance-test-view';
            view._convId = '1';
            view._messages = store.currentMessages;
            document.body.append(view);
            await view.updateComplete;
        }""")
        view = page.locator("#provenance-test-view")
        view.locator("button.turn-provenance-capsule").first.wait_for()
        caps = view.locator("button.turn-provenance-capsule")
        assert [caps.nth(i).inner_text().replace("\\n", " ").split() for i in range(4)] == [
            ["🧠", "1", "fact", "▾"],
            ["📖", "1", "journal", "entry", "▾"],
            ["🏛️", "1", "vault", "page", "▾"],
            ["📝", "1", "note", "▾"],
        ]
        # No passive context row leaks into the transcript as a tool message.
        assert view.locator("tool-message").count() == 0

        caps.nth(0).click()
        view.locator(".turn-provenance-panel").wait_for()
        assert "User prefers espresso." in view.locator(".turn-provenance-panel").inner_text()

        caps.nth(2).click()
        page.wait_for_function("""() => {
            const panels = document.querySelectorAll('#provenance-test-view .turn-provenance-panel');
            return panels.length === 1 && panels[0].textContent.includes('agent/pages/decafclaw.md');
        }""")
        assert "Thinking about provenance." not in view.locator(".turn-provenance-panel").inner_text()


def test_browser_chat_input_height_alignment(built_static, chromium, config):
    """The textarea and its flanking buttons share one border-box height (#1073).

    The row is a flex container with `align-items: stretch`, which equalizes
    the textarea and the buttons while the textarea's height is auto. The
    auto-resize handler sets an explicit height on every input, which opts
    the textarea out of stretch — so the heights must be re-checked after
    typing and after clearing the text (the state the user left it in).
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_selector("chat-input textarea", timeout=15000)

        def input_row_heights():
            return page.evaluate(
                """() => {
                const ci = document.querySelector('chat-input');
                const row = ci.querySelector('.input-row');
                const ta = ci.querySelector('textarea');
                // Skip buttons hidden via CSS (e.g. the conversation-actions
                // toggle, which is mobile-only and display:none at desktop
                // widths) — a display:none button has no box to align.
                const btns = [...ci.querySelectorAll('.input-row > button')]
                    .filter((b) => getComputedStyle(b).display !== 'none');
                const heights = (el) => el.getBoundingClientRect().height;
                return {row: heights(row), textarea: heights(ta), buttons: btns.map(heights)};
            }"""
            )

        def assert_aligned(label):
            heights = input_row_heights()
            all_heights = [heights["row"], heights["textarea"], *heights["buttons"]]
            spread = max(all_heights) - min(all_heights)
            assert spread < 0.5, f"{label}: row/textarea/buttons disagree: {heights}"

        assert_aligned("initial render")
        page.locator("chat-input textarea").focus()
        page.keyboard.type("hello")
        assert_aligned("after single-line input")
        page.locator("chat-input textarea").fill("")
        assert_aligned("after clearing the text")


def test_browser_mobile_composer_maximizes_textarea(built_static, chromium, config):
    """#1540: on mobile the textarea owns the composer row.

    Icons replace words, attach moves into the ``⋮`` menu, and send/stop share
    one primary button. The row's other controls keep their 44px tap-target
    floor while the textarea takes the remaining width.
    """
    with browser_scenario(built_static, chromium, config, viewport={"width": 390, "height": 844}) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_selector("chat-input textarea", timeout=15000)

        layout = page.evaluate(
            """() => {
            const ci = document.querySelector('chat-input');
            const row = ci.querySelector('.input-row');
            const ta = ci.querySelector('textarea');
            const attach = ci.querySelector('.attach-btn');
            const primary = ci.querySelector('.composer-primary-btn');
            const actions = ci.querySelector('.conversation-actions-btn');
            const label = primary.querySelector('.composer-primary-label');
            const box = (el) => el.getBoundingClientRect();
            return {
                rowWidth: box(row).width,
                textareaWidth: box(ta).width,
                attachDisplay: getComputedStyle(attach).display,
                labelDisplay: getComputedStyle(label).display,
                primary: {
                    width: box(primary).width,
                    height: box(primary).height,
                    aria: primary.getAttribute('aria-label'),
                },
                actions: {width: box(actions).width, height: box(actions).height},
            };
        }"""
        )
        assert layout["attachDisplay"] == "none"
        assert layout["labelDisplay"] == "none"
        assert layout["primary"]["aria"] == "Send message"
        assert layout["primary"]["width"] >= 44 - 0.5
        assert layout["primary"]["height"] >= 44 - 0.5
        assert layout["actions"]["width"] >= 44 - 0.5
        assert layout["actions"]["height"] >= 44 - 0.5
        # 390px viewport minus composer padding leaves a ~374px row; the two
        # icon controls and gaps take ~96px. Pre-#1540 four row buttons left
        # the textarea below a third of the row.
        assert layout["textareaWidth"] >= 0.65 * layout["rowWidth"]

        busy = page.evaluate(
            """async () => {
            const ci = document.querySelector('chat-input');
            ci.busy = true;
            await ci.updateComplete;
            const primary = ci.querySelector('.composer-primary-btn');
            return {
                count: ci.querySelectorAll('.composer-primary-btn').length,
                aria: primary.getAttribute('aria-label'),
                label: primary.querySelector('.composer-primary-label').textContent.trim(),
                labelDisplay: getComputedStyle(primary.querySelector('.composer-primary-label')).display,
                isStop: primary.classList.contains('stop-btn'),
            };
        }"""
        )
        assert busy == {
            "count": 1,
            "aria": "Stop generation",
            "label": "Stop",
            "labelDisplay": "none",
            "isStop": True,
        }
        page.evaluate("document.querySelector('chat-input').busy = false")

        attach = page.evaluate(
            """async () => {
            window.__attachClicked = false;
            document.querySelector('#file-input').addEventListener('click', (e) => {
                e.preventDefault();
                window.__attachClicked = true;
            }, { once: true });
            const ci = document.querySelector('chat-input');
            ci.querySelector('.conversation-actions-btn').click();
            await ci.updateComplete;
            const item = [...ci.querySelectorAll('.conversation-menu-item')]
                .find((b) => b.querySelector('.conversation-menu-label')?.textContent.trim() === 'Attach file');
            if (!item) return {found: false};
            item.click();
            await ci.updateComplete;
            return {
                found: true,
                clicked: window.__attachClicked,
                menuClosed: !ci.querySelector('.conversation-menu'),
            };
        }"""
        )
        assert attach == {"found": True, "clicked": True, "menuClosed": True}


def test_browser_sidebar_collapse_button_visible_when_narrow(built_static, chromium, config):
    """The sidebar hide (collapse) button must stay inside the sidebar bounds (#1189).

    The sidebar header is a nowrap flex row whose tab strip has an automatic
    content-based minimum. Once the sidebar is narrowed below the emergent clip
    threshold (~300px), the strip refuses to shrink and pushes the collapse
    button past the sidebar's right edge, where the sidebar's overflow:hidden
    clips it away. The drag-resize floor (160px) lets users get well into that
    range, so the button has to stay put on its own.
    """
    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_selector("conversation-sidebar", timeout=15000)

        def collapse_geometry():
            return page.evaluate(
                """() => {
                const sidebar = document.querySelector('conversation-sidebar');
                const btn = sidebar.querySelector('.collapse-btn');
                const s = sidebar.getBoundingClientRect();
                const r = btn.getBoundingClientRect();
                const style = getComputedStyle(btn);
                return {
                    display: style.display,
                    backgroundColor: style.backgroundColor,
                    left: r.left,
                    right: r.right,
                    width: r.width,
                    top: r.top,
                    height: r.height,
                    sidebarLeft: s.left,
                    sidebarRight: s.right,
                };
            }"""
            )

        def assert_collapse_button_visible(label):
            geom = collapse_geometry()
            assert geom["display"] != "none", f"{label}: collapse button is display:none: {geom}"
            assert geom["width"] > 0, f"{label}: collapse button has no width: {geom}"
            # Opaque surface: the shared .dc-icon-btn primitive is borderless and
            # transparent, and the toggle must read as a button rather than blend
            # into whatever sits behind it (#1189 follow-up from the visual peek).
            assert geom["backgroundColor"] not in ("rgba(0, 0, 0, 0)", "transparent", "none"), (
                f"{label}: collapse button has no opaque background: {geom}"
            )
            # Fully inside the sidebar box — not pushed past the right edge
            # (clipped by the sidebar's overflow:hidden) nor outside its left.
            assert geom["right"] <= geom["sidebarRight"] + 0.5, (
                f"{label}: collapse button clipped by sidebar overflow: {geom}"
            )
            assert geom["left"] >= geom["sidebarLeft"] - 0.5, f"{label}: collapse button outside sidebar: {geom}"
            # Hit-test the button's center point: it must resolve to the button.
            hit = page.evaluate(
                """() => {
                const btn = document.querySelector('conversation-sidebar .collapse-btn');
                const r = btn.getBoundingClientRect();
                const el = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                return el === btn || btn.contains(el);
            }"""
            )
            assert hit, f"{label}: collapse button not hit-testable at its center: {geom}"

        # Baseline at the default width.
        assert_collapse_button_visible("default sidebar width")

        # Narrow below the emergent clip threshold — the reported bug shape. Wait
        # on the actual layout signal (button inside the sidebar bounds) rather
        # than a fixed sleep.
        page.evaluate("document.documentElement.style.setProperty('--sidebar-width', '180px')")
        page.wait_for_function(
            """() => {
            const sidebar = document.querySelector('conversation-sidebar');
            const btn = sidebar.querySelector('.collapse-btn');
            if (!btn) return false;
            const s = sidebar.getBoundingClientRect();
            const r = btn.getBoundingClientRect();
            const style = getComputedStyle(btn);
            if (style.display === 'none' || r.width === 0) return false;
            return r.right <= s.right + 0.5 && r.left >= s.left - 0.5;
        }"""
        )
        assert_collapse_button_visible("narrow sidebar (180px)")

        # Narrow at the drag-resize floor.
        page.evaluate("document.documentElement.style.setProperty('--sidebar-width', '160px')")
        page.wait_for_function(
            """() => {
            const sidebar = document.querySelector('conversation-sidebar');
            const btn = sidebar.querySelector('.collapse-btn');
            if (!btn) return false;
            const s = sidebar.getBoundingClientRect();
            const r = btn.getBoundingClientRect();
            const style = getComputedStyle(btn);
            if (style.display === 'none' || r.width === 0) return false;
            return r.right <= s.right + 0.5 && r.left >= s.left - 0.5;
        }"""
        )
        assert_collapse_button_visible("narrow sidebar (160px drag-resize floor)")


def test_browser_sidebar_toggle_matches_section_select(built_static, chromium, config):
    """The sidebar collapse toggle is square at the selector's height (#2034).

    The section dropdown sets the header row's control height; the icon-only
    toggle rendered shorter than it after the tab-to-dropdown rework. Both the
    expanded and collapsed headers should show the same square toggle.
    """
    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_selector("conversation-sidebar .sidebar-section-select", timeout=15000)

        def geometry():
            return page.evaluate(
                """() => {
                const sidebar = document.querySelector('conversation-sidebar');
                const select = sidebar.querySelector('.sidebar-section-select');
                const btn = sidebar.querySelector('.collapse-btn');
                const box = (el) => {
                    const r = el.getBoundingClientRect();
                    return {width: r.width, height: r.height, left: r.left, right: r.right};
                };
                return {
                    select: select ? box(select) : null,
                    button: box(btn),
                    sidebar: box(sidebar),
                    collapsed: sidebar.hasAttribute('collapsed'),
                };
            }"""
            )

        expanded = geometry()
        assert not expanded["collapsed"], expanded
        assert abs(expanded["button"]["height"] - expanded["select"]["height"]) < 0.5, (
            f"toggle height should match the section selector: {expanded}"
        )
        assert abs(expanded["button"]["width"] - expanded["button"]["height"]) < 0.5, (
            f"toggle should be square: {expanded}"
        )

        page.locator("conversation-sidebar .collapse-btn").click()
        page.wait_for_function(
            """() => document.querySelector('conversation-sidebar')?.hasAttribute('collapsed')""",
            timeout=5000,
        )
        collapsed = geometry()
        assert collapsed["collapsed"], collapsed
        assert abs(collapsed["button"]["width"] - collapsed["button"]["height"]) < 0.5, (
            f"collapsed toggle should stay square: {collapsed}"
        )
        # The collapsed header has no selector to size against, so the toggle
        # deliberately fills the narrow rail's width rather than shrinking to
        # the glyph's intrinsic box.
        assert collapsed["button"]["width"] >= 28, f"collapsed toggle shrank again: {collapsed}"
        assert collapsed["button"]["right"] <= collapsed["sidebar"]["right"] + 0.5, (
            f"collapsed toggle must fit inside the collapsed sidebar: {collapsed}"
        )


def test_browser_sidebar_kebab_vertically_centered(built_static, chromium, config):
    """The row kebab shares the title's vertical center (#1940).

    Pico gives every <details> a bottom margin, and its summary more when
    open. As a flex item in the row, that margin makes the menu's margin box
    taller than its content, so centering pushes the kebab above the title.
    Measure the rendered boxes so the check fails if the margin returns.
    """
    seed_conversation(config, "Kebab alignment")
    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_selector("conversation-sidebar .conv-item .conv-menu > summary", timeout=15000)
        geometry = page.evaluate(
            """() => {
            const menu = document.querySelector('conversation-sidebar .conv-item .conv-menu');
            const title = menu.closest('.conv-item').querySelector('.conv-title');
            const summary = menu.querySelector('summary');
            const center = (el) => {
                const r = el.getBoundingClientRect();
                return r.top + r.height / 2;
            };
            return {
                titleCenter: center(title),
                summaryCenter: center(summary),
                titleHeight: title.getBoundingClientRect().height,
                summaryHeight: summary.getBoundingClientRect().height,
                menuMarginBottom: getComputedStyle(menu).marginBottom,
            };
        }"""
        )
        assert geometry["titleHeight"] > 0, geometry
        assert geometry["summaryHeight"] > 0, geometry
        assert abs(geometry["summaryCenter"] - geometry["titleCenter"]) <= 1, geometry


def test_browser_calendar_tab(built_static, chromium, config):
    """Calendar tab: list, view switching, create for the current conversation, cancel."""
    conv_id = seed_conversation(config, "Browser calendar")
    conversation_dir(config, conv_id).mkdir(parents=True, exist_ok=True)
    when = datetime.now(timezone.utc) + timedelta(hours=2)
    save_calendar_events(
        config,
        conv_id,
        [
            CalendarEvent(
                event_id="cal_browser",
                conv_id=conv_id,
                target_conv_id=conv_id,
                session_mode="current",
                title="Seeded event",
                reason="Seeded for the browser test",
                fire_at=when.isoformat(),
                fire_at_ts=when.timestamp(),
                created_at=when.isoformat(),
                updated_at=when.isoformat(),
                user_id="browser-user",
            )
        ],
    )

    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.evaluate(
            """async ({ convId }) => {
                await import('/static/components/calendar-sidebar.js');
                await import('/static/components/calendar-page.js');
                const host = document.createElement('conversation-sidebar');
                host.store = { currentConvId: convId };
                document.body.append(host);
                const sidebar = document.createElement('calendar-sidebar');
                sidebar.id = 'browser-calendar-sidebar';
                sidebar.active = true;
                document.body.append(sidebar);
                await sidebar.updateComplete;
            }""",
            {"convId": conv_id},
        )
        page.wait_for_selector("#browser-calendar-sidebar .calendar-row")
        page.wait_for_selector("#browser-calendar-sidebar .calendar-view-select")
        assert page.evaluate(
            "document.querySelector('#browser-calendar-sidebar .calendar-row-title').textContent"
        ).startswith("Seeded event")

        page.select_option("#browser-calendar-sidebar .calendar-view-select", "week")
        page.wait_for_function("new URL(window.location.href).searchParams.get('calendar_view') === 'week'")

        page.select_option("#browser-calendar-sidebar .calendar-view-select", "month")
        page.wait_for_selector("#browser-calendar-sidebar .calendar-month-grid")

        page.evaluate("""() => {
            const pageEl = document.createElement('calendar-page');
            pageEl.id = 'browser-calendar-page';
            document.body.append(pageEl);
        }""")
        page.wait_for_selector("#browser-calendar-page form")
        page.fill("#browser-calendar-page input[name=title]", "Browser event")
        page.fill("#browser-calendar-page textarea[name=reason]", "Created in browser")
        page.fill("#browser-calendar-page input[name=fire_at]", "2027-01-01T09:00")
        page.click("#browser-calendar-page form button[type=submit]")
        page.wait_for_function("document.querySelector('#browser-calendar-page')?._event?.event_id")
        assert any(request.method == "POST" and request.path == "/api/calendar/events" for request in scenario.requests)

        page.wait_for_selector("#browser-calendar-page .calendar-cancel")
        page.click("#browser-calendar-page .calendar-cancel")
        page.wait_for_function("document.querySelector('#browser-calendar-page')?._message === 'Cancelled.'")
        assert any(
            request.method == "DELETE" and "/api/calendar/events/" in request.path for request in scenario.requests
        )


def test_browser_host_gauges_vertically_centered(built_static, chromium, config):
    """Host gauges share their siblings' vertical center (#1942).

    The gauge block uses role="group" for its accessible grouping, and Pico
    gives [role=group] a bottom margin. That margin inflates the host element
    and pushes the visible block to the top of the control strip even though
    the strip centers its items. Measure the rendered boxes so the test fails
    if the margin returns.
    """
    seed_conversation(config, "Gauge alignment")
    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_selector("chat-controls host-gauges .host-gauges", timeout=15000)
        page.wait_for_function(
            "() => document.querySelectorAll('chat-controls host-gauges .gauge').length >= 4",
            timeout=15000,
        )
        geometry = page.evaluate(
            """() => {
            const strip = document.querySelector('chat-controls');
            const block = strip.querySelector('host-gauges .host-gauges');
            const sibling = strip.querySelector('.control');
            const center = (el) => {
                const r = el.getBoundingClientRect();
                return r.top + r.height / 2;
            };
            return {
                blockCenter: center(block),
                siblingCenter: center(sibling),
                blockMarginBottom: getComputedStyle(block).marginBottom,
                siblingHeight: sibling.getBoundingClientRect().height,
            };
        }"""
        )
        assert geometry["siblingHeight"] > 0, geometry
        assert geometry["blockMarginBottom"] == "0px", geometry
        assert abs(geometry["blockCenter"] - geometry["siblingCenter"]) <= 1, geometry


def test_browser_ws_outbound_queue(built_static, chromium, config):
    """#1416: a send issued before the socket opens is queued and delivered on open.

    The client sends while the WebSocket does not exist yet (pre-fix this
    console.warn'd and dropped the frame), then connects. The scenario asserts
    the full round trip: the queued frame is flushed to the raw socket on open,
    and the server answers it — never a silent drop.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        result = scenario.page.evaluate(
            """async () => {
              const { WebSocketClient } = await import('/static/lib/websocket-client.js');
              const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
              const url = `${proto}//${location.host}/ws/chat`;

              // Capture every frame the raw socket writes, to prove delivery.
              const frames = [];
              const originalSend = WebSocket.prototype.send;
              WebSocket.prototype.send = function (data) {
                frames.push(data);
                return originalSend.call(this, data);
              };

              const client = new WebSocketClient(url);
              // Send before connect(): the socket does not exist yet, so a
              // pre-fix client would console.warn and drop the frame.
              const queued = client.send({ type: 'send', conv_id: 'no-such-conv', text: 'queued before open' });
              const pendingBefore = client.pendingCount;

              const opened = new Promise((resolve) => {
                client.addEventListener('open', () => resolve(true), { once: true });
                client.addEventListener('close', () => resolve(false), { once: true });
              });
              const error = new Promise((resolve) => {
                client.addEventListener('message', (e) => {
                  if (e.detail?.type === 'error') resolve(e.detail);
                });
              });

              client.connect();
              const didOpen = await opened;
              const pendingAfter = client.pendingCount;
              const flushed = frames.length > 0 && JSON.parse(frames[frames.length - 1]).text === 'queued before open';
              const response = didOpen ? await Promise.race([error, new Promise((r) => setTimeout(() => r(null), 5000))]) : null;

              client.disconnect();
              WebSocket.prototype.send = originalSend;
              return { queued, pendingBefore, pendingAfter, didOpen, flushed, response };
            }"""
        )
        assert result["queued"] is True, "a send before connect must be queued, not dropped"
        assert result["pendingBefore"] == 1
        assert result["didOpen"] is True, "the test socket failed to open (auth?)"
        assert result["flushed"] is True, "the queued frame was not flushed on open"
        assert result["pendingAfter"] == 0
        # The server received the frame and answered it: a full round trip.
        assert result["response"] is not None, "the server never answered the flushed frame"
        assert result["response"]["message"] == "Conversation not found"


def test_browser_right_column_client_tabs(built_static, chromium, config):
    """Vault pages and workspace files open as tabs in the canvas right column (#2514).

    The right-hand column is one tabbed surface: canvas artifact tabs plus
    client-owned Vault and File tabs. Opening a page or file must never show
    a separate ``#wiki-main`` view; every tab stays mounted when inactive so
    scroll position, editor state, and in-flight fetches survive tab,
    conversation, and sidebar-section switches.
    """
    seed_vault_page(config)
    conv_id = seed_conversation(config, "Right column")
    workspace_rel_path = "Browser files/right note.md"
    workspace_file = config.workspace_path / workspace_rel_path
    workspace_file.parent.mkdir(parents=True, exist_ok=True)
    workspace_file.write_text("right column content")

    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page
        page.goto(scenario.base + f"/?conv={conv_id}")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)

        # No vault/file rows remain in #wiki-main — it hosts config/schedule/
        # calendar only now.
        assert (
            page.evaluate("() => document.querySelectorAll('#wiki-main wiki-page, #wiki-main file-page').length") == 0
        )

        # 1. Opening a vault page creates a tab in the right column, not a
        #    separate #wiki-main view.
        page.evaluate(
            """(pageName) => document.dispatchEvent(new CustomEvent('wiki-open', {detail: {page: pageName}}))""",
            VAULT_PAGE_NAME,
        )
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        assert page.evaluate("() => document.getElementById('wiki-main').classList.contains('hidden')")
        assert page.evaluate("() => document.querySelectorAll('#canvas-main .canvas-tab').length") == 1
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page').page") == VAULT_PAGE_NAME

        # 2. Opening a workspace file creates a second right-column tab.
        page.evaluate(
            """(path) => document.dispatchEvent(new CustomEvent('file-open', {detail: {path, kind: 'text'}}))""",
            workspace_rel_path,
        )
        page.wait_for_function(
            "() => document.querySelector('canvas-panel file-page')?._content === 'right column content'"
        )
        assert page.evaluate("() => document.querySelectorAll('#canvas-main .canvas-tab').length") == 2

        # 3. Switching the left sidebar to Chats never closes a right-column
        #    tab: both stay mounted and visible.
        page.evaluate(
            "() => document.dispatchEvent(new CustomEvent('sidebar-section-change', {detail: {section: 'conversations'}}))"
        )
        page.wait_for_function(
            """() => document.querySelector('canvas-panel wiki-page')?._loaded === true
                && document.querySelector('canvas-panel file-page')?._content === 'right column content'
                && !document.getElementById('canvas-main').classList.contains('hidden')"""
        )
        page.evaluate(
            "() => document.dispatchEvent(new CustomEvent('sidebar-section-change', {detail: {section: 'wiki'}}))"
        )

        # 4. Switching tabs does not refetch or reset content: the vault tab
        #    was fetched exactly once when it opened.
        vault_fetches = lambda: [
            request
            for request in scenario.requests
            if request.method == "GET" and request.url_path == f"/api/vault/{VAULT_PAGE_NAME}"
        ]
        assert len(vault_fetches()) == 1
        page.get_by_role("tab", name="right note.md").click()
        page.get_by_role("tab", name=VAULT_PAGE_NAME.split("/")[-1]).click()
        assert len(vault_fetches()) == 1, "switching tabs must not refetch the vault page"
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page').page") == VAULT_PAGE_NAME

        # 5. Re-opening the same page focuses the one existing tab and
        #    refreshes it — no duplicate tab.
        page.evaluate(
            """(pageName) => document.dispatchEvent(new CustomEvent('wiki-open', {detail: {page: pageName}}))""",
            VAULT_PAGE_NAME,
        )
        page.wait_for_function(
            """() => document.querySelectorAll('#canvas-main .canvas-tab').length === 2
                && [...document.querySelectorAll('#canvas-main .canvas-tab-label')]
                    .filter(label => label.textContent.includes('日本語')).length === 1"""
        )
        assert len(vault_fetches()) == 2, "re-opening an open page must refresh it"

        # 6. Closing a tab removes only that tab; the others stay mounted.
        page.get_by_role("button", name="Close tab right note.md").click()
        page.wait_for_function(
            """() => document.querySelectorAll('#canvas-main .canvas-tab').length === 1
                && document.querySelector('canvas-panel wiki-page')?._loaded === true"""
        )
        assert page.evaluate("() => document.querySelector('canvas-panel file-page') === null"), (
            "the closed file tab must be unmounted"
        )

        # 7. A ?vault= deep link opens the matching tab.
        page.goto(scenario.base + f"/?conv={conv_id}&vault={quote(VAULT_PAGE_NAME)}")
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        assert page.evaluate("() => document.querySelectorAll('#canvas-main .canvas-tab').length") == 1

        # 8. Collapse shrinks the column to a readable rail; expanding
        #    restores the width and keeps the active tab.
        page.click("#canvas-main .canvas-collapse-btn")
        page.wait_for_function(
            """() => {
                const main = document.getElementById('canvas-main');
                const rail = main.querySelector('.canvas-rail');
                return main.classList.contains('canvas-collapsed')
                    && main.getBoundingClientRect().width <= 40
                    && rail !== null && getComputedStyle(rail).display !== 'none';
            }"""
        )
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page')?._loaded === true"), (
            "collapse must not unmount the active tab"
        )
        page.click("#canvas-main .canvas-rail-expand")
        page.wait_for_function(
            """() => !document.getElementById('canvas-main').classList.contains('canvas-collapsed')
                && document.getElementById('canvas-main').getBoundingClientRect().width > 400""",
            timeout=5000,
        )
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page').page") == VAULT_PAGE_NAME

        # 9. Reload restores the client tab list from client storage, even
        #    when the URL carries no panel param.
        page.evaluate("(convId) => history.replaceState(null, '', '/?conv=' + convId)", conv_id)
        page.reload()
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        assert page.evaluate("() => document.querySelectorAll('#canvas-main .canvas-tab').length") == 1


def test_browser_right_column_mobile_rail(built_static, chromium, config):
    """Mobile keeps the slide-over presentation; the rail is the collapsed handle (#2514)."""
    seed_vault_page(config)
    conv_id = seed_conversation(config, "Mobile rail")
    with browser_scenario(built_static, chromium, config, viewport={"width": 390, "height": 844}) as scenario:
        page = scenario.page
        page.goto(scenario.base + f"/?conv={conv_id}")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)

        page.evaluate(
            """(pageName) => document.dispatchEvent(new CustomEvent('wiki-open', {detail: {page: pageName}}))""",
            VAULT_PAGE_NAME,
        )
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        # Slide-over: the column covers most of the mobile viewport.
        width = page.evaluate("() => document.getElementById('canvas-main').getBoundingClientRect().width")
        assert width > 300, f"mobile slide-over should be near-full-width, got {width}"

        # Collapse → thin rail with the active tab's label. On mobile the
        # collapse control is the header's × (the desktop strip is hidden).
        page.click("#canvas-main .canvas-header-mobile .canvas-close")
        page.wait_for_function(
            """() => {
                const main = document.getElementById('canvas-main');
                return main.classList.contains('canvas-collapsed')
                    && main.getBoundingClientRect().width <= 40
                    && main.querySelector('.canvas-rail-label') !== null;
            }"""
        )
        # The rail is the handle: tapping it expands back to the slide-over.
        page.click("#canvas-main .canvas-rail")
        page.wait_for_function(
            """() => !document.getElementById('canvas-main').classList.contains('canvas-collapsed')
                && document.getElementById('canvas-main').getBoundingClientRect().width > 300""",
            timeout=5000,
        )
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page').page") == VAULT_PAGE_NAME

"""Browser scenarios for the Temporary chat entry in the + New menu (#2799).

The Chats sidepanel's `+ New` popup gained a third entry — Chat, then
Temporary chat, then the Specialist flyout row (#2622) — and an ephemeral
conversation is marked in the sidebar header while it is active. These
scenarios verify the two acceptance behaviours that need a real browser:

* the header marker appears for the active temporary chat, and the create
  request carries the ``ephemeral`` flag on the wire;
* the sidebar lists the temporary chat while the tab is open and drops it
  after a reload — with the server listings stubbed empty, which is the
  backend lifecycle the sibling child (#2798) implements.

Kept in its own file so the (ratcheted) tests/test_web_browser_scenarios.py
does not grow; the shared Chromium/server machinery lives in
tests/browser_support.py.
"""

import pytest

from tests.browser_support import browser_scenario

pytestmark = pytest.mark.browser


def _menu_item_names(page):
    return page.evaluate(
        """() => [...document.querySelectorAll(
            '.new-session-menu-mount .new-session-menu:not(.new-session-submenu) .new-session-menu-item-name'
        )].map((el) => el.textContent.trim())"""
    )


def test_browser_temporary_chat_marker_and_flag(built_static, chromium, config):
    """#2799: choosing Temporary chat creates the conversation with the
    ephemeral flag on the wire, marks the active conversation in the sidebar
    header, and lists it in the sidebar's Temporary group while the tab is
    open. The menu order is Chat, Temporary chat (Specialist only when
    profiles exist, and never before Temporary chat).
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        page.wait_for_selector("conversation-list .new-session-menu-btn")
        page.locator("conversation-list .new-session-menu-btn").click()
        page.wait_for_selector(".new-session-menu-mount .new-session-menu")
        names = _menu_item_names(page)
        assert names[:2] == ["Chat", "Temporary chat"], names
        page.locator(".new-session-menu-mount .new-session-menu:not(.new-session-submenu) .new-session-menu-item").nth(
            1
        ).click()
        # The header carries the persistent marker while the chat is active.
        page.wait_for_selector(".sidebar-header .ephemeral-badge", timeout=15000)
        # text_content(): inner_text() would reflect the badge's CSS
        # text-transform, not the DOM text.
        assert page.locator(".sidebar-header .ephemeral-badge").text_content().strip() == "Temporary"
        # The create request set the ephemeral flag on the existing path.
        posts = [r for r in scenario.requests if r.method == "POST" and r.url_path == "/api/conversations"]
        assert posts, "no POST /api/conversations recorded"
        assert posts[0].json().get("ephemeral") is True
        # The sidebar lists the temporary chat while the tab is open.
        page.wait_for_selector(".conv-ephemeral .conv-item", timeout=15000)
        assert page.locator(".conv-ephemeral .conv-item").count() == 1


def test_browser_temporary_chat_dropped_after_reload(built_static, chromium, config):
    """#2799: the temporary chat survives only while the tab is open. With
    the server listings stubbed empty — the backend lifecycle the sibling
    child (#2798) implements — the row the client tracks in memory vanishes
    after a reload, and nothing re-adds it.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page

        def stub_listing(route):
            # The listings answer as if the backend never persisted the
            # ephemeral conversation; other methods (the create POST) pass
            # through to the real app.
            if route.request.method == "GET":
                body = (
                    '{"folder": "", "folders": [], "conversations": []}'
                    if route.request.url.split("?")[0].endswith("/api/conversations")
                    else '{"folder": "", "sessions": []}'
                )
                route.fulfill(status=200, content_type="application/json", body=body)
            else:
                route.continue_()

        page.route("**/api/conversations*", stub_listing)
        page.route("**/api/sessions*", stub_listing)
        # Probe the page's fetch layer so the post-reload listing fetch can be
        # awaited deterministically (a request event races the reload).
        page.add_init_script(
            """
            window.__tempChatProbe = { sessions: 0 };
            const origFetch = window.fetch;
            window.fetch = function (...args) {
              try {
                const u = String(typeof args[0] === 'string' ? args[0] : args[0]?.url || '');
                if (u.includes('/api/sessions')) window.__tempChatProbe.sessions++;
              } catch (e) { /* counting is best-effort */ }
              return origFetch.apply(this, args);
            };
            """
        )
        page.goto(scenario.base + "/")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        page.wait_for_selector("conversation-list .new-session-menu-btn")
        page.locator("conversation-list .new-session-menu-btn").click()
        page.wait_for_selector(".new-session-menu-mount .new-session-menu")
        page.locator(".new-session-menu-mount .new-session-menu:not(.new-session-submenu) .new-session-menu-item").nth(
            1
        ).click()
        # While the tab is open, the client-tracked row lists…
        page.wait_for_selector(".conv-ephemeral .conv-item", timeout=15000)
        assert page.locator(".conv-ephemeral .conv-item").count() == 1
        # …and a reload drops it: the in-memory set is gone and the stubbed
        # listings carry nothing.
        page.reload()
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        page.wait_for_selector("conversation-list .new-session-menu-btn")
        # Await the post-reload listing fetch (the init-script probe reset on
        # the fresh window), then let the stubbed response settle into the
        # render before asserting absence.
        page.wait_for_function("() => window.__tempChatProbe?.sessions >= 1", timeout=15000)
        page.wait_for_timeout(250)
        assert page.locator(".conv-ephemeral").count() == 0
        assert page.locator(".conv-item").count() == 0
        assert page.locator(".sidebar-header .ephemeral-badge").count() == 0

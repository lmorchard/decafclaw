"""Browser scenarios for the tabbed right-hand column (#2514).

Vault pages and workspace files live as tabs in the canvas right column
alongside canvas artifact tabs, collapsed to a sidebar-style rail. Kept in
its own file so the (ratcheted) tests/test_web_browser_scenarios.py does not
grow; the shared Chromium/server machinery lives in tests/browser_support.py.
"""

from urllib.parse import quote

import pytest

from tests.browser_support import (
    VAULT_PAGE_NAME,
    browser_scenario,
    seed_conversation,
    seed_vault_page,
)

pytestmark = pytest.mark.browser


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
        def vault_fetches():
            return [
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

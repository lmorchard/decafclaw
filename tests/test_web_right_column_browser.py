"""Browser scenarios for the tabbed right-hand column (#2514).

Vault pages and workspace files live as tabs in the canvas right column
alongside canvas artifact tabs. Kept in its own file so the (ratcheted)
tests/test_web_browser_scenarios.py does not grow; the shared
Chromium/server machinery lives in tests/browser_support.py.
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

# Seeds one canvas artifact tab through the real flow the existing canvas
# browser tests use: setActiveConv, then the code_block widget's
# _openInCanvas(), which POSTs /new_tab so the server knows the tab (a
# client-side-only tab would 404 on the first active_tab POST). The
# scenario's sockets do not receive canvas_update broadcasts — the existing
# canvas browser test asserts the same limitation — so the seed mirrors the
# server's tab list back into local state.
_SEED_CANVAS_TAB = """async (convId) => {
    const canvas = await import('/static/lib/canvas-state.js');
    await canvas.setActiveConv(convId);
    await import('/static/widgets/code_block/widget.js');
    const widget = document.createElement('dc-widget-code-block');
    widget.data = {code: 'print(1)', language: 'python', filename: 'demo.py'};
    await widget._openInCanvas();
    const res = await fetch('/api/canvas/' + convId, {credentials: 'same-origin'});
    const data = await res.json();
    for (const tab of data.tabs || []) {
        canvas.applyEvent({conv_id: convId, kind: 'new_tab', active_tab: data.active_tab || tab.id, tab});
    }
}"""


def _tab_labels(page):
    return page.evaluate(
        "() => [...document.querySelectorAll('#canvas-main .canvas-tab-label')].map(label => label.textContent)"
    )


def _wait_column_width(page, expected, tol=2):
    """Wait for #canvas-main's rendered width to settle at `expected` px.

    The collapse/expand width transition is 0.25s, so assertions on width
    must wait for the animation instead of racing it.
    """
    page.wait_for_function(
        """([expected, tol]) => {
            const w = document.getElementById('canvas-main').getBoundingClientRect().width;
            return Math.abs(w - expected) <= tol;
        }""",
        arg=[expected, tol],
    )


def _rail_label(page):
    return page.evaluate("() => document.querySelector('button.canvas-rail .canvas-rail-label')?.textContent")


def _dismiss_column(page):
    page.evaluate("async () => { (await import('/static/lib/canvas-state.js')).dismiss(); }")
    page.wait_for_selector("button.canvas-rail", state="visible")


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

        # Count settled vault fetches client-side so later assertions wait
        # for the request deterministically. A fetch whose response resolved
        # has necessarily arrived at the recording middleware, so once the
        # settled count reaches N, the server has seen all N.
        page.evaluate("""() => {
            window.__vaultFetches = 0;
            const orig = window.fetch;
            window.fetch = function(input, init) {
                const url = typeof input === 'string' ? input : (input && input.url) || String(input);
                const p = orig.apply(this, arguments);
                if (url.includes('/api/vault/')) {
                    p.then(() => { window.__vaultFetches++; }, () => { window.__vaultFetches++; });
                }
                return p;
            };
        }""")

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

        # 3. A canvas artifact tab coexists with the client tabs and is
        #    listed first in the strip (canvas tabs, then Vault, then File).
        page.evaluate(_SEED_CANVAS_TAB, conv_id)
        page.wait_for_function("() => document.querySelectorAll('#canvas-main .canvas-tab').length === 3")
        assert _tab_labels(page) == ["demo.py", VAULT_PAGE_NAME.split("/")[-1], "right note.md"]

        # 4. Switching the left sidebar to Chats never closes a right-column
        #    tab: all three stay mounted and visible.
        page.evaluate(
            "() => document.dispatchEvent(new CustomEvent('sidebar-section-change', {detail: {section: 'conversations'}}))"
        )
        page.wait_for_function(
            """() => document.querySelector('canvas-panel wiki-page')?._loaded === true
                && document.querySelector('canvas-panel file-page')?._content === 'right column content'
                && !document.getElementById('canvas-main').classList.contains('hidden')"""
        )
        assert _tab_labels(page) == ["demo.py", VAULT_PAGE_NAME.split("/")[-1], "right note.md"]
        page.evaluate(
            "() => document.dispatchEvent(new CustomEvent('sidebar-section-change', {detail: {section: 'wiki'}}))"
        )

        # 5. Switching tabs does not refetch or reset content: the vault tab
        #    was fetched exactly once when it opened, and cycling through the
        #    canvas tab and the file tab must not change that.
        def vault_fetches():
            return [
                request
                for request in scenario.requests
                if request.method == "GET" and request.url_path == f"/api/vault/{VAULT_PAGE_NAME}"
            ]

        assert len(vault_fetches()) == 1
        page.get_by_role("tab", name="demo.py").click()
        page.get_by_role("tab", name="right note.md").click()
        page.get_by_role("tab", name=VAULT_PAGE_NAME.split("/")[-1]).click()
        assert len(vault_fetches()) == 1, "switching tabs must not refetch the vault page"
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page').page") == VAULT_PAGE_NAME
        assert page.evaluate("() => document.querySelector('canvas-panel file-page')._content") == (
            "right column content"
        )

        # 6. Re-opening the same page focuses the one existing tab and
        #    refreshes it — no duplicate tab.
        page.evaluate(
            """(pageName) => document.dispatchEvent(new CustomEvent('wiki-open', {detail: {page: pageName}}))""",
            VAULT_PAGE_NAME,
        )
        page.wait_for_function(
            """() => document.querySelectorAll('#canvas-main .canvas-tab').length === 3
                && [...document.querySelectorAll('#canvas-main .canvas-tab-label')]
                    .filter(label => label.textContent.includes('日本語')).length === 1"""
        )
        # First fetch happened when the page opened (step 1); the re-open
        # must add exactly one more — the refresh — and no duplicate tab.
        page.wait_for_function("() => window.__vaultFetches >= 2")
        assert len(vault_fetches()) == 2, "re-opening an open page must refresh it"

        # 7. Closing a tab removes only that tab; the others stay mounted.
        page.get_by_role("button", name="Close tab right note.md").click()
        page.wait_for_function(
            """() => document.querySelectorAll('#canvas-main .canvas-tab').length === 2
                && document.querySelector('canvas-panel wiki-page')?._loaded === true"""
        )
        assert page.evaluate("() => document.querySelector('canvas-panel file-page') === null"), (
            "the closed file tab must be unmounted"
        )

        # 8. A ?file= deep link opens the matching file tab. Fresh
        #    conversations keep the server-side canvas state (which still
        #    holds the step-3 tab) out of the deep-link assertions.
        conv_file = seed_conversation(config, "Deep link file")
        page.goto(scenario.base + f"/?conv={conv_file}&file={quote(workspace_rel_path)}")
        page.wait_for_function(
            "() => document.querySelector('canvas-panel file-page')?._content === 'right column content'"
        )
        assert page.evaluate("() => document.querySelectorAll('#canvas-main .canvas-tab').length") == 1

        # 9. A ?vault= deep link opens the matching vault tab.
        conv_vault = seed_conversation(config, "Deep link vault")
        page.goto(scenario.base + f"/?conv={conv_vault}&vault={quote(VAULT_PAGE_NAME)}")
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        assert page.evaluate("() => document.querySelectorAll('#canvas-main .canvas-tab').length") == 1


def test_browser_right_column_mobile(built_static, chromium, config):
    """Mobile keeps the slide-over presentation with all three tab kinds open (#2514)."""
    seed_vault_page(config)
    conv_id = seed_conversation(config, "Mobile right column")
    workspace_rel_path = "Browser files/mobile note.md"
    workspace_file = config.workspace_path / workspace_rel_path
    workspace_file.parent.mkdir(parents=True, exist_ok=True)
    workspace_file.write_text("mobile column content")

    with browser_scenario(built_static, chromium, config, viewport={"width": 390, "height": 844}) as scenario:
        page = scenario.page
        page.goto(scenario.base + f"/?conv={conv_id}")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)

        # Open a vault page, a file, and a canvas artifact together.
        page.evaluate(
            """(pageName) => document.dispatchEvent(new CustomEvent('wiki-open', {detail: {page: pageName}}))""",
            VAULT_PAGE_NAME,
        )
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        page.evaluate(
            """(path) => document.dispatchEvent(new CustomEvent('file-open', {detail: {path, kind: 'text'}}))""",
            workspace_rel_path,
        )
        page.wait_for_function(
            "() => document.querySelector('canvas-panel file-page')?._content === 'mobile column content'"
        )
        page.evaluate(_SEED_CANVAS_TAB, conv_id)
        page.wait_for_function("() => document.querySelectorAll('#canvas-main .canvas-tab').length === 3")

        # #2610: with no top-left button to avoid, the open column spans
        # the full mobile viewport width (was a 90% slide-over).
        width = page.evaluate("() => document.getElementById('canvas-main').getBoundingClientRect().width")
        viewport_width = page.evaluate("() => innerWidth")
        assert abs(width - viewport_width) <= 1, f"mobile canvas should be 100% width, got {width} of {viewport_width}"

        # The mobile header exposes the tab count and a close control.
        assert page.evaluate(
            """() => {
            const btn = document.querySelector('#canvas-main .canvas-mobile-disclosure');
            const close = document.querySelector('#canvas-main .canvas-close');
            return btn !== null && getComputedStyle(btn).display !== 'none'
                && btn.textContent.includes('Tabs (3)')
                && close !== null && getComputedStyle(close).display !== 'none';
        }"""
        )

        # Switching the sidebar keeps all three tabs: the column is still
        # open, every host still mounted, and the mobile tab list shows all
        # three.
        page.evaluate(
            "() => document.dispatchEvent(new CustomEvent('sidebar-section-change', {detail: {section: 'conversations'}}))"
        )
        page.wait_for_function(
            """() => document.querySelector('canvas-panel wiki-page')?._loaded === true
                && document.querySelector('canvas-panel file-page')?._content === 'mobile column content'
                && !document.getElementById('canvas-main').classList.contains('hidden')"""
        )
        page.click("#canvas-main .canvas-mobile-disclosure")
        page.wait_for_selector(".canvas-mobile-list")
        assert page.evaluate("() => document.querySelectorAll('.canvas-mobile-tab').length") == 3
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page').page") == VAULT_PAGE_NAME

        # #2571: collapsed keeps the column on-screen as the ~2rem rail —
        # the slide-over's collapsed handle (the off-screen translate and
        # the chat-controls resummon pill are retired). Tapping the rail
        # expands the slide-over back (asserted in
        # test_browser_right_column_mobile_rail_handle below).
        page.click("#canvas-main .canvas-close")
        page.wait_for_selector("button.canvas-rail", state="visible")
        collapsed_width = page.evaluate("() => document.getElementById('canvas-main').getBoundingClientRect().width")
        assert 24 <= collapsed_width <= 40, f"collapsed mobile canvas should be the ~2rem rail, got {collapsed_width}"


def test_browser_right_column_collapse_rail(built_static, chromium, config):
    """Collapse shrinks the column to a ~2rem rail; the rail expands it back (#2571).

    The zero-width collapse and its chat-controls resummon pill are retired:
    the collapsed column shows the active tab's label rotated vertically plus
    a status dot carrying the unread indicator. Expanding restores the width
    persisted in client storage, and opening a Vault page or file expands a
    collapsed column.
    """
    seed_vault_page(config)
    conv_id = seed_conversation(config, "Collapse rail")
    workspace_rel_path = "Browser files/rail note.md"
    workspace_file = config.workspace_path / workspace_rel_path
    workspace_file.parent.mkdir(parents=True, exist_ok=True)
    workspace_file.write_text("rail content")

    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page
        # A user-resized width persisted in client storage: expanding must
        # restore it, not the 45% default.
        page.evaluate("() => localStorage.setItem('canvas-width', '520')")
        page.goto(scenario.base + f"/?conv={conv_id}")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)

        # 1. Opening a vault page shows the column at the persisted width.
        page.evaluate(
            """(pageName) => document.dispatchEvent(new CustomEvent('wiki-open', {detail: {page: pageName}}))""",
            VAULT_PAGE_NAME,
        )
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        _wait_column_width(page, 520)
        assert page.evaluate("() => document.querySelector('.canvas-resummon-pill') === null")

        # 2. The collapse button shrinks the column to a ~2rem rail showing
        #    the active tab's label; the tab content stays mounted (hidden).
        page.click(".canvas-close-panel")
        page.wait_for_selector("button.canvas-rail", state="visible")
        _wait_column_width(page, 32)
        assert _rail_label(page) == VAULT_PAGE_NAME.split("/")[-1]
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page') !== null"), (
            "collapsing must keep the tab content mounted"
        )
        assert page.evaluate("() => document.querySelector('.canvas-resummon-pill') === null"), (
            "the resummon pill must not remain"
        )

        # 3. The rail's status dot carries the unread indicator: a canvas
        #    update while collapsed lights it.
        assert page.evaluate("() => document.querySelector('button.canvas-rail').dataset.unread") == "false"
        page.evaluate(
            """async (convId) => {
                const canvas = await import('/static/lib/canvas-state.js');
                canvas.applyEvent({conv_id: convId, kind: 'update'});
            }""",
            conv_id,
        )
        page.wait_for_function("() => document.querySelector('button.canvas-rail').dataset.unread === 'true'")

        # 4. Clicking the rail expands the column back to the persisted
        #    width and clears the unread flag.
        page.click("button.canvas-rail")
        _wait_column_width(page, 520)
        assert page.evaluate("() => document.querySelector('button.canvas-rail') === null")
        assert (
            page.evaluate(
                """async (convId) => {
                const canvas = await import('/static/lib/canvas-state.js');
                return canvas.currentSnapshot().unreadDot;
            }""",
                conv_id,
            )
            is False
        )

        # 5. The rail label works for canvas artifact tabs too. Clicking the
        #    canvas tab hands the column to the canvas pane (clearActive),
        #    so it becomes the active tab the rail labels.
        page.evaluate(_SEED_CANVAS_TAB, conv_id)
        page.wait_for_function("() => document.querySelectorAll('#canvas-main .canvas-tab').length === 2")
        page.get_by_role("tab", name="demo.py").click()
        _dismiss_column(page)
        assert _rail_label(page) == "demo.py"
        page.click("button.canvas-rail")
        _wait_column_width(page, 520)

        # 6. Opening a Vault page expands a collapsed column.
        _dismiss_column(page)
        page.evaluate(
            """(pageName) => document.dispatchEvent(new CustomEvent('wiki-open', {detail: {page: pageName}}))""",
            VAULT_PAGE_NAME,
        )
        _wait_column_width(page, 520)
        assert page.evaluate("() => document.querySelector('button.canvas-rail') === null")

        # 7. Opening a workspace file expands a collapsed column as well.
        _dismiss_column(page)
        page.evaluate(
            """(path) => document.dispatchEvent(new CustomEvent('file-open', {detail: {path, kind: 'text'}}))""",
            workspace_rel_path,
        )
        _wait_column_width(page, 520)
        assert page.evaluate("() => document.querySelector('button.canvas-rail') === null")


def test_browser_right_column_mobile_rail_handle(built_static, chromium, config):
    """Mobile keeps the slide-over presentation with the rail as its collapsed handle (#2571).

    Collapsed, the mobile column stays on-screen as a ~2rem rail at the
    right edge — tappable, with no resummon pill anywhere. Tapping the rail
    expands the slide-over back.
    """
    seed_vault_page(config)
    conv_id = seed_conversation(config, "Mobile rail handle")

    with browser_scenario(built_static, chromium, config, viewport={"width": 390, "height": 844}) as scenario:
        page = scenario.page
        page.goto(scenario.base + f"/?conv={conv_id}")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)

        page.evaluate(
            """(pageName) => document.dispatchEvent(new CustomEvent('wiki-open', {detail: {page: pageName}}))""",
            VAULT_PAGE_NAME,
        )
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        # Expanded slide-over: the column covers most of the mobile viewport.
        _wait_column_width(page, 390, tol=2)  # full viewport width (#2610)

        # Collapse: the column stays on-screen as the rail handle.
        _dismiss_column(page)
        rect = page.evaluate(
            """() => {
                const r = document.getElementById('canvas-main').getBoundingClientRect();
                return {left: r.left, right: r.right, width: r.width};
            }"""
        )
        assert 24 <= rect["width"] <= 40, f"collapsed mobile column should be a ~2rem rail, got {rect}"
        assert rect["right"] <= 391, f"the rail must stay on-screen at the right edge, got {rect}"
        assert page.evaluate("() => document.querySelector('.canvas-resummon-pill') === null")

        # The rail is the tap target: the topmost element at its center is
        # the rail itself (or a descendant of it).
        assert page.evaluate(
            """() => {
                const rail = document.querySelector('button.canvas-rail');
                const r = rail.getBoundingClientRect();
                const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                return rail === hit || rail.contains(hit);
            }"""
        ), "the collapsed rail must be tappable"

        # Tapping the rail expands the slide-over back.
        page.click("button.canvas-rail")
        _wait_column_width(page, 390, tol=2)
        assert page.evaluate("() => document.querySelector('button.canvas-rail') === null")
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")

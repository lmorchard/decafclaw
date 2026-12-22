"""Browser scenarios for the tabbed right-hand column (#2514).

Vault pages and workspace files live as tabs in the canvas right column
alongside canvas artifact tabs. Kept in its own file so the (ratcheted)
tests/test_web_browser_scenarios.py does not grow; the shared
Chromium/server machinery lives in tests/browser_support.py.
"""

import json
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


def _active_tab_key(page):
    """``data-tab-key`` of the active tab in the canvas strip, or None when no
    tab is active (the canvas pane shows with no artifact tab)."""
    return page.evaluate("() => document.querySelector('#canvas-main .canvas-tab.active')?.dataset.tabKey ?? null")


def _client_tab_keys(page):
    """data-tab-keys of the client (Vault/File) tabs, in strip order."""
    return page.evaluate(
        """() => [...document.querySelectorAll('#canvas-main .canvas-tab')]
            .map(tab => tab.dataset.tabKey)
            .filter(key => key.startsWith('vault:') || key.startsWith('file:'))"""
    )


def _wait_active_tab(page, key):
    page.wait_for_function(
        "(key) => document.querySelector('#canvas-main .canvas-tab.active')?.dataset.tabKey === key",
        arg=key,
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


def _clear_client_tab_storage(page):
    """Drop every client-tab persistence key: the retired workspace-wide
    ``right-panel-tabs`` blob and each conversation's ``right-panel-tabs.<convId>``
    key, so the navigation starts from the clean state a first-ever visit
    would have."""
    page.evaluate(
        """() => {
            for (const key of Object.keys(localStorage)) {
                if (key === 'right-panel-tabs' || key.startsWith('right-panel-tabs.')) {
                    localStorage.removeItem(key);
                }
            }
        }"""
    )


def _store_active_conv(page):
    """The conversation the right-tabs store currently scopes to (#2743)."""
    return page.evaluate(
        """async () => {
            const rt = await import('/static/lib/right-tabs.js');
            return rt.currentSnapshot().convKey;
        }"""
    )


def _wait_store_conv(page, conv_id):
    """Wait until the right-tabs store has scoped to `conv_id` (#2743).

    Client tabs are per conversation, so tabs opened before the selected
    conversation arrives would land in the no-conversation state; tests that
    open tabs programmatically wait for the scoping first. The module is
    preloaded via evaluate (which awaits) so the wait itself stays a plain
    synchronous expression — wait_for_function does not pass `arg` to async
    expressions.
    """
    page.evaluate("async () => { if (!window.__rt) window.__rt = await import('/static/lib/right-tabs.js'); }")
    page.wait_for_function(
        "(convId) => !!(window.__rt && window.__rt.currentSnapshot().convKey === convId)",
        arg=conv_id,
    )


def _dismiss_column(page):
    page.evaluate("async () => { (await import('/static/lib/canvas-state.js')).dismiss(); }")
    page.wait_for_selector("button.canvas-rail", state="visible")


def _dismiss_column_offscreen(page):
    """Collapse the column and wait until it has slid fully off-screen (#2807).

    Mobile collapse keeps the full width and hides the column behind
    ``transform: translateX(100%)`` over 0.25s. The rail renders the instant
    the collapsed class lands, so a rail-visibility wait observes the
    pre-slide geometry under parallel browser-test load — and a
    two-identical-readings stability check can settle on it too when the
    first animation frame lags. Waiting on the same condition the assertion
    checks (``left >= innerWidth``) is race-free: the slide is monotonic, so
    once it holds the geometry is settled at its final position. A tolerance
    here would let the rect be read mid-slide (the final width is ~390.00003px,
    so the exact condition still fires at completion).
    """
    page.evaluate("async () => { (await import('/static/lib/canvas-state.js')).dismiss(); }")
    page.wait_for_function("() => document.getElementById('canvas-main').getBoundingClientRect().left >= innerWidth")


def test_browser_right_column_client_tabs(built_static, chromium, config):
    """Vault pages and workspace files open as tabs in the canvas right column (#2514).

    The right-hand column is one tabbed surface: canvas artifact tabs plus
    client-owned Vault and File tabs. Opening a page or file must never show
    a separate ``#wiki-main`` view; every tab stays mounted when inactive so
    scroll position, editor state, and in-flight fetches survive tab and
    sidebar-section switches. The tabs are per conversation (#2743): the
    deep-link tests below verify a ``?vault=`` / ``?file=`` tab lands in the
    selected conversation's tab list.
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

        # Client tabs are per conversation (#2743): wait until the store has
        # scoped to the selected conversation before opening tabs, so the
        # opens land in that conversation's list instead of the
        # no-conversation state.
        _wait_store_conv(page, conv_id)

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
        #    holds the step-3 tab) out of the deep-link assertions, and the
        #    stored client-tab list is cleared so the navigation starts from
        #    the clean state a first-ever visit would have (#2572 persists
        #    the tabs; the restore interaction has its own test below). The
        #    tab belongs to the selected conversation (#2743): the store
        #    scopes to it, not to the previous conversation or the
        #    no-conversation state.
        conv_file = seed_conversation(config, "Deep link file")
        _clear_client_tab_storage(page)
        page.goto(scenario.base + f"/?conv={conv_file}&file={quote(workspace_rel_path)}")
        page.wait_for_function(
            "() => document.querySelector('canvas-panel file-page')?._content === 'right column content'"
        )
        assert page.evaluate("() => document.querySelectorAll('#canvas-main .canvas-tab').length") == 1
        assert _store_active_conv(page) == conv_file

        # 9. A ?vault= deep link opens the matching vault tab, scoped to the
        #    selected conversation just like the file deep link.
        conv_vault = seed_conversation(config, "Deep link vault")
        _clear_client_tab_storage(page)
        page.goto(scenario.base + f"/?conv={conv_vault}&vault={quote(VAULT_PAGE_NAME)}")
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        assert page.evaluate("() => document.querySelectorAll('#canvas-main .canvas-tab').length") == 1
        assert _store_active_conv(page) == conv_vault


def test_browser_right_column_persistence(built_static, chromium, config):
    """Open Vault/File tabs and the active tab survive reload and history (#2572).

    Each conversation's client tab list persists in localStorage under
    ``right-panel-tabs.<convId>``: a reload restores every open tab plus the
    active one; ``?vault=`` / ``?file=`` deep links win over the stored
    active tab; back/forward focus the tab named by the URL param; a history
    entry without either param leaves the tab list mounted; corrupt storage
    starts clean; and the tabs are per conversation (#2743): switching
    conversations swaps in the new conversation's (empty) list, and switching
    back restores the previous conversation's tabs.
    """
    seed_vault_page(config)
    conv_a = seed_conversation(config, "Persist A")
    # The second conversation is reached through the real sidebar UI in the
    # last step; its title ("Persist B") is what the row and the page title
    # show, so no id variable is needed here.
    seed_conversation(config, "Persist B")
    workspace_rel_path = "Browser files/persist note.md"
    workspace_file = config.workspace_path / workspace_rel_path
    workspace_file.parent.mkdir(parents=True, exist_ok=True)
    workspace_file.write_text("persist column content")

    vault_key = f"vault:{VAULT_PAGE_NAME}"
    file_key = f"file:{workspace_rel_path}"
    # Conversation A's per-conversation persistence key (#2743).
    stored_key = f"right-panel-tabs.{conv_a}"

    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page

        # 1. A bare start (no stored tabs) opens clean: no client tabs.
        page.goto(scenario.base + f"/?conv={conv_a}")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        assert _client_tab_keys(page) == []
        assert _active_tab_key(page) is None
        # Per-conversation client tabs (#2743): open tabs only after the
        # store has scoped to the selected conversation.
        _wait_store_conv(page, conv_a)

        # 2. Opening a vault tab then a file tab makes the file tab active and
        #    writes the list + active tab to localStorage.
        page.evaluate(
            """(pageName) => document.dispatchEvent(new CustomEvent('wiki-open', {detail: {page: pageName}}))""",
            VAULT_PAGE_NAME,
        )
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        _wait_active_tab(page, vault_key)
        page.evaluate(
            """(path) => document.dispatchEvent(new CustomEvent('file-open', {detail: {path, kind: 'text'}}))""",
            workspace_rel_path,
        )
        page.wait_for_function(
            "() => document.querySelector('canvas-panel file-page')?._content === 'persist column content'"
        )
        _wait_active_tab(page, file_key)
        stored = json.loads(page.evaluate("(key) => localStorage.getItem(key)", arg=stored_key))
        assert stored["vaultTabs"] == [VAULT_PAGE_NAME]
        assert stored["fileTabs"] == [{"path": workspace_rel_path, "kind": "text", "readonly": False}]
        assert stored["active"] == {"kind": "file", "id": workspace_rel_path}

        # 3. Back focuses the tab named by ?vault=, forward the one named by
        #    ?file= — each history entry switches the active tab.
        page.go_back()
        _wait_active_tab(page, vault_key)
        page.go_forward()
        _wait_active_tab(page, file_key)

        # 4. Going back again to the bare entry (no panel param) leaves the
        #    client tab list intact and only dismisses the schedule page.
        page.go_back()
        _wait_active_tab(page, vault_key)
        page.go_back()
        page.wait_for_function("() => !new URLSearchParams(location.search).get('vault')")
        assert _client_tab_keys(page) == [vault_key, file_key]
        assert _active_tab_key(page) == vault_key

        # 5. A reload restores both tabs and the stored active tab (the bare
        #    URL carries no panel param to override it).
        page.reload()
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        page.wait_for_function(
            """() => document.querySelector('canvas-panel wiki-page')?._loaded === true
                && document.querySelector('canvas-panel file-page')?._content === 'persist column content'"""
        )
        assert _client_tab_keys(page) == [vault_key, file_key]
        assert _active_tab_key(page) == vault_key

        # 6. A ?vault= deep link wins over the stored active tab: first store
        #    the file tab as active, then deep-link the vault tab.
        page.get_by_role("tab", name="persist note.md").click()
        _wait_active_tab(page, file_key)
        page.goto(scenario.base + f"/?conv={conv_a}&vault={quote(VAULT_PAGE_NAME)}")
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        _wait_active_tab(page, vault_key)
        # Both tabs are still restored — the deep link only changes which is
        # active, and the file tab stays mounted (hidden) beside it.
        assert _client_tab_keys(page) == [vault_key, file_key]
        assert page.evaluate("() => document.querySelector('canvas-panel file-page') === null") is False

        # 7. Corrupt storage starts clean: navigating to a bare URL with the
        #    corrupt value stored under the conversation's key restores no
        #    tabs, the app still works, and the next persist heals the stored
        #    value.
        page.evaluate("(key) => localStorage.setItem(key, '{{{ not json')", arg=stored_key)
        page.goto(scenario.base + f"/?conv={conv_a}")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        page.wait_for_function(
            """(key) => { try { JSON.parse(localStorage.getItem(key)); return true; } catch { return false; } }""",
            arg=stored_key,
        )
        assert _client_tab_keys(page) == []
        assert _active_tab_key(page) is None
        # Tabs opened below must land in conversation A's list, so wait for
        # the store to scope to A after this navigation (#2743).
        _wait_store_conv(page, conv_a)

        # 8. Client tabs are per-conversation (#2743): a conversation switch
        #    made through the real sidebar UI swaps in the new conversation's
        #    (empty) tab list — the previous conversation's tabs do not leak
        #    into it — and switching back restores them.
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
            "() => document.querySelector('canvas-panel file-page')?._content === 'persist column content'"
        )
        # Opening the vault page switched the sidebar to the Vault section;
        # switch it back to Chats through the real section dropdown, then pick
        # the other conversation by its row.
        page.locator("conversation-sidebar .sidebar-section-select").select_option("conversations")
        page.locator("conversation-sidebar .conv-item", has_text="Persist B").first.click()
        page.wait_for_function("() => document.title.includes('Persist B')", timeout=15000)
        # Conversation B shows no client tabs: A's tabs do not leak into it,
        # and the store scopes to B, not A.
        page.wait_for_function(
            """() => ![...document.querySelectorAll('#canvas-main .canvas-tab')]
                .some(tab => ['vault:', 'file:'].some(
                    prefix => (tab.dataset.tabKey || '').startsWith(prefix)))"""
        )
        assert _client_tab_keys(page) == []
        assert _active_tab_key(page) is None
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page') === null")
        assert _store_active_conv(page) != conv_a
        # Switching back to A restores A's tabs and the active tab.
        page.locator("conversation-sidebar .conv-item", has_text="Persist A").first.click()
        page.wait_for_function("() => document.title.includes('Persist A')", timeout=15000)
        assert _store_active_conv(page) == conv_a
        page.wait_for_function(
            """() => document.querySelector('canvas-panel wiki-page')?._loaded === true
                && document.querySelector('canvas-panel file-page')?._content === 'persist column content'"""
        )
        assert _client_tab_keys(page) == [vault_key, file_key]
        assert _active_tab_key(page) == file_key
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page').page") == VAULT_PAGE_NAME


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
        # Per-conversation client tabs (#2743): open tabs only after the
        # store has scoped to the selected conversation.
        _wait_store_conv(page, conv_id)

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

        # #2807: collapsed slides the mobile column fully off-screen — the
        # old on-screen 2rem rail covered the send button. The thumb deck
        # owns the mobile reopen path (asserted in
        # test_browser_right_column_mobile_collapsed_offscreen below).
        page.click("#canvas-main .canvas-close")
        page.wait_for_function(
            "() => document.getElementById('canvas-main').getBoundingClientRect().left >= innerWidth - 1"
        )
        assert page.evaluate("() => document.querySelector('.canvas-resummon-pill') === null")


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
        # Per-conversation client tabs (#2743): open tabs only after the
        # store has scoped to the selected conversation.
        _wait_store_conv(page, conv_id)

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


def test_browser_right_column_mobile_collapsed_offscreen(built_static, chromium, config):
    """Collapsed on mobile slides the column off-screen, clear of the composer (#2807).

    Desktop keeps the ~2rem collapse rail (#2571), but on mobile the thumb
    deck already offers the Canvas entry: an on-screen collapsed rail
    (fixed, z-index 100) covered the send button's right side. Collapsed on
    mobile, the column keeps its full width and translates fully
    off-screen; the deck's Canvas tile reopens it.
    """
    seed_vault_page(config)
    conv_id = seed_conversation(config, "Mobile collapsed offscreen")

    with browser_scenario(built_static, chromium, config, viewport={"width": 390, "height": 844}) as scenario:
        page = scenario.page
        page.goto(scenario.base + f"/?conv={conv_id}")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        # Per-conversation client tabs (#2743): open tabs only after the
        # store has scoped to the selected conversation.
        _wait_store_conv(page, conv_id)

        page.evaluate(
            """(pageName) => document.dispatchEvent(new CustomEvent('wiki-open', {detail: {page: pageName}}))""",
            VAULT_PAGE_NAME,
        )
        page.wait_for_function("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")
        # Expanded slide-over: the column covers the full mobile viewport (#2610).
        _wait_column_width(page, 390, tol=2)

        # Collapse: the column slides fully off-screen instead of staying as
        # an on-screen rail (#2807).
        _dismiss_column_offscreen(page)
        rect = page.evaluate(
            """() => {
                const r = document.getElementById('canvas-main').getBoundingClientRect();
                return {left: r.left, right: r.right, width: r.width};
            }"""
        )
        viewport_width = page.evaluate("() => innerWidth")
        assert rect["left"] >= viewport_width, (
            f"collapsed mobile column must slide off-screen, got {rect} in a {viewport_width}px viewport"
        )

        # The send button is topmost where the old on-screen rail used to
        # sit: the rail covered the button's right edge (8px from the
        # viewport edge), so probe a point 4px inside that edge.
        assert page.evaluate(
            """() => {
                const btn = document.querySelector('chat-input .composer-primary-btn');
                const r = btn.getBoundingClientRect();
                const hit = document.elementFromPoint(r.right - 4, r.top + r.height / 2);
                return btn === hit || btn.contains(hit);
            }"""
        ), "the collapsed column must not cover the send button"

        # The thumb deck reopens the column: the composer's conversation
        # actions trigger opens the sheet, and the Canvas deck tile fires
        # the same conversation-action the rail tap used to own.
        page.evaluate("() => document.querySelector('chat-input .conversation-actions-btn').click()")
        page.wait_for_function("() => document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")
        page.evaluate(
            """() => {
                const tile = [...document.querySelectorAll('conversation-sidebar .deck-tile')]
                    .find((b) => b.textContent.includes('Canvas'));
                tile.click();
            }"""
        )
        page.wait_for_function(
            """() => {
                const r = document.getElementById('canvas-main').getBoundingClientRect();
                return r.left <= 1 && r.width >= 388;
            }"""
        )
        assert page.evaluate("() => !document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")
        assert page.evaluate("() => document.querySelector('canvas-panel wiki-page')?._loaded === true")

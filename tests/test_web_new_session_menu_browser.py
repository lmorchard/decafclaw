"""Browser scenarios for the Specialist flyout in the + New menu (#2622).

The Chats sidepanel's `+ New` popup keeps its top level to two entries —
Chat and Specialist — and the Specialist row opens a nested flyout listing
the standalone specialist profiles. Kept in its own file so the (ratcheted)
tests/test_web_browser_scenarios.py does not grow; the shared Chromium/
server machinery lives in tests/browser_support.py.
"""

import pytest

from tests.browser_support import browser_scenario

pytestmark = pytest.mark.browser

# Mount a dedicated conversation-list on a fake store whose agents carry
# exactly two profiles, so the flyout geometry and focus traversal are
# deterministic regardless of the bundled agent profiles. `css` positions
# the list; the flyout's flip depends on where its trigger sits. The list
# portals its menu to a body-level mount, so only the trigger's position
# matters here.
_SEED_LIST = """(css) => {
    const store = Object.assign(new EventTarget(), {
        currentConvId: '',
        conversations: [],
        sessions: [],
        pinnedSessions: [],
        folders: [],
        archivedConversations: [],
        archivedFolders: [],
        systemConversations: [],
        systemFolders: [],
        contextUsage: 0,
        contextLimit: 0,
        activeModel: '',
        availableModels: [],
        defaultModel: '',
        activeMode: 'default',
        availableModes: [],
        commands: [],
        agents: [
            { name: 'worker', description: 'generic worker' },
            { name: 'auditor', description: 'audit specialist' },
        ],
        getConversationStatus: () => 'idle',
        selectConversation: () => {},
        cancelSubagent: () => {},
        listConversations: () => {},
        listSessions: () => {},
        navigateToFolder: () => {},
    });
    const list = document.createElement('conversation-list');
    list.id = 'flyout-test-list';
    list.style.cssText = css;
    document.body.append(list);
    list.store = store;
    list.active = true;
    return list.updateComplete.then(() => list.updateComplete);
}"""


def test_browser_specialist_flyout_flips_left_at_viewport_edge(built_static, chromium, config):
    """#2622: the Specialist flyout flips to the popup's left side when its
    default right-side placement would clip the viewport edge, and never
    extends past the viewport.

    A 700px viewport forces the flip: the popup clamps against the right
    edge, so the flyout's right edge lands at or left of the popup's left
    edge, fully inside the viewport.
    """
    with browser_scenario(built_static, chromium, config, viewport={"width": 700, "height": 800}) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        page.evaluate(_SEED_LIST, "position: fixed; top: 30vh; right: 8px; width: 300px; z-index: 600;")
        page.wait_for_selector("#flyout-test-list .new-session-menu-btn")
        page.locator("#flyout-test-list .new-session-menu-btn").click()
        page.wait_for_selector("#new-session-specialist-row")
        page.locator("#new-session-specialist-row").click()
        page.wait_for_selector(".new-session-submenu", state="visible")
        boxes = page.evaluate(
            """() => {
                const popup = document.querySelector('.new-session-menu-mount .new-session-menu:not(.new-session-submenu)');
                const flyout = document.querySelector('.new-session-submenu');
                const p = popup.getBoundingClientRect();
                const f = flyout.getBoundingClientRect();
                return {
                    popup: { left: p.left, right: p.right },
                    flyout: { left: f.left, right: f.right, top: f.top, bottom: f.bottom,
                              width: f.width, height: f.height },
                    viewport: { width: innerWidth, height: innerHeight },
                };
            }"""
        )
        # The narrow viewport forces the flip: the flyout's right edge sits
        # at or left of the popup's left edge…
        assert boxes["flyout"]["right"] <= boxes["popup"]["left"] + 0.5
        # …with a non-zero box fully inside the viewport.
        assert boxes["flyout"]["width"] > 0 and boxes["flyout"]["height"] > 0
        assert boxes["flyout"]["left"] >= 0
        assert boxes["flyout"]["right"] <= boxes["viewport"]["width"]
        assert boxes["flyout"]["top"] >= 0
        assert boxes["flyout"]["bottom"] <= boxes["viewport"]["height"]


def test_browser_specialist_flyout_keyboard_focus_traversal(built_static, chromium, config):
    """#2622: ArrowRight on the Specialist row opens the flyout and focuses
    its first specialist row; Escape closes only the flyout and returns focus
    to the Specialist row while the top-level popup stays open.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.goto(scenario.base + "/")
        page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)
        page.evaluate(_SEED_LIST, "position: fixed; top: 20vh; left: 8px; width: 300px; z-index: 600;")
        page.wait_for_selector("#flyout-test-list .new-session-menu-btn")
        page.locator("#flyout-test-list .new-session-menu-btn").click()
        page.wait_for_selector("#new-session-specialist-row")
        page.evaluate("() => document.querySelector('#new-session-specialist-row').focus()")
        page.keyboard.press("ArrowRight")
        page.wait_for_selector(".new-session-submenu", state="visible")
        focused = page.evaluate("() => document.activeElement?.textContent?.trim() ?? ''")
        assert focused.startswith("worker")
        page.keyboard.press("Escape")
        page.wait_for_selector(".new-session-submenu", state="detached")
        assert page.evaluate("() => document.activeElement?.id") == "new-session-specialist-row"
        # The top-level popup stays open (#2622).
        assert page.locator(".new-session-menu-mount .new-session-menu:not(.new-session-submenu)").count() == 1

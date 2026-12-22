"""Browser scenario for #2774: bottom follow must reach the true bottom.

The windowed transcript stands in for unmounted rows at
ESTIMATED_ROW_HEIGHT (96px), but real rows — assistant answers, tool
results — are often much taller. Pinning ``scrollTop`` to that
under-reported ``scrollHeight`` landed the view partway up the history
("scrolling keeps resetting back"), and the "New messages" button
couldn't reach the newest message either. The fix mounts the tail rows,
measures them, and re-pins until the geometry settles; this scenario
proves that with real Chromium layout.
"""

import pytest

from tests.browser_support import browser_scenario

pytestmark = pytest.mark.browser

# Paragraph blocks stand in for a tall code-block answer: the row ends up
# far taller than the 96px estimate the window math uses while the row is
# unmounted — the exact geometry that broke the single-pass pin.
TALL = "\n\n".join(f"Paragraph {i} of the long answer." for i in range(40))


def test_browser_chat_view_bottom_follow_reaches_true_bottom(built_static, chromium, config):
    """A completed turn leaves a bottom-following view at the document bottom."""
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        # The fixture lands on a bare page; load the real app CSS so the
        # chat-view scroll container and block rows lay out as they do live.
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        page.evaluate(
            """async ({ tall }) => {
            await import('/static/components/chat-view.js');
            const store = Object.assign(new EventTarget(), {
                currentConvId: 'conv-bottom-follow',
                currentMessages: Array.from({ length: 30 }, (_, i) => ({
                    role: i % 2 === 0 ? 'user' : 'assistant',
                    content: i === 24 ? tall : `Short message ${i}.`,
                    timestamp: `t${i}`,
                })),
                streamingText: '',
                streamingThinking: '',
                streamingProvenance: {},
                isBusy: false,
                toolStatus: null,
                pendingConfirms: [],
                hasMore: false,
                historyLoadCount: 0,
                loadMoreHistory() {},
            });
            const view = document.createElement('chat-view');
            view.id = 'bottom-follow';
            view.style.height = '600px';
            view.store = store;
            window.__bottomFollowStore = store;
            document.body.append(view);
            await view.updateComplete;
        }""",
            {"tall": TALL},
        )
        # The initial conversation-switch follow must land at the true
        # bottom even though most rows are unmounted and only estimated.
        page.wait_for_function(
            """() => {
            const el = document.querySelector('#bottom-follow');
            return el && el.scrollHeight > el.clientHeight
                && el.scrollHeight - el.scrollTop - el.clientHeight <= 1;
        }"""
        )
        # A completed turn appends a tall answer while the view follows:
        # the view must stay at the bottom, with the newest row mounted.
        page.evaluate(
            """(tall) => {
            const store = window.__bottomFollowStore;
            store.currentMessages = [...store.currentMessages, {
                role: 'assistant', content: tall, timestamp: 't-new',
            }];
            store.dispatchEvent(new Event('change'));
        }""",
            TALL,
        )
        page.wait_for_function(
            """() => {
            const el = document.querySelector('#bottom-follow');
            const rows = [...el.querySelectorAll('chat-message[data-row-key]')];
            const last = rows[rows.length - 1];
            return rows.length > 0
                && last?.getAttribute('data-row-key')?.startsWith('t-new|')
                && el.scrollHeight - el.scrollTop - el.clientHeight <= 1;
        }"""
        )
        # Geometry must stay converged after settling (no late drift once
        # the appended row's markdown finishes rendering).
        page.wait_for_timeout(300)
        distance = page.evaluate(
            """() => {
            const el = document.querySelector('#bottom-follow');
            return el.scrollHeight - el.scrollTop - el.clientHeight;
        }"""
        )
        assert distance <= 1, f"view drifted {distance}px from the bottom after settling"

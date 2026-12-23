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
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests.browser_support import browser_scenario

# A cold hosted runner renders the first frames far slower than a laptop. The
# assertion is unchanged; only the budget before reporting a failure grows, so a
# slow runner reports the measured geometry instead of a bare timeout.
SETTLE_TIMEOUT_MS = 30000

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


def _mount_follow_store(page, conv_id, view_id):
    """Mount a real chat-view over a 30-row store in a 600px box and wait
    for the initial conversation-switch follow to reach the bottom."""
    page.evaluate(
        """async ({ convId, viewId }) => {
        await import('/static/components/chat-view.js');
        const store = Object.assign(new EventTarget(), {
            currentConvId: convId,
            currentMessages: Array.from({ length: 30 }, (_, i) => ({
                role: i % 2 === 0 ? 'user' : 'assistant',
                content: `Short message ${i}.`,
                timestamp: `t${i}`,
            })),
            streamingText: '',
            streamingThinking: '',
            streamingProvenance: {},
            isBusy: true,
            toolStatus: null,
            pendingConfirms: [],
            hasMore: false,
            historyLoadCount: 0,
            loadMoreHistory() {},
        });
        const view = document.createElement('chat-view');
        view.id = viewId;
        view.style.height = '600px';
        view.store = store;
        window.__followStore = store;
        document.body.append(view);
        await view.updateComplete;
    }""",
        {"convId": conv_id, "viewId": view_id},
    )
    page.wait_for_function(
        """(viewId) => {
        const el = document.querySelector('#' + viewId);
        return el && el.scrollHeight > el.clientHeight
            && el.scrollHeight - el.scrollTop - el.clientHeight <= 1;
    }""",
        arg=view_id,
    )


def _burst_round(page, chunks=10):
    """Deliver one round of the streaming burst: `chunks` store changes in a
    single synchronous block (one animation frame), each appending a tall
    paragraph to the streaming answer."""
    page.evaluate(
        """(chunks) => {
        const store = window.__followStore;
        for (let i = 0; i < chunks; i++) {
            store.streamingText += '\\n\\n' + Array.from({ length: 4 }, (_, j) =>
                `Streamed paragraph ${j} of burst chunk ${i}, tall enough to `
                + 'outgrow the estimated row height the window math uses.').join(' ');
            store.dispatchEvent(new Event('change'));
        }
    }""",
        chunks,
    )


def _assert_pinned(page, view_id):
    """The view sits at the true bottom with no New messages button."""
    try:
        page.wait_for_function(
            """(viewId) => {
            const el = document.querySelector('#' + viewId);
            return el && el.scrollHeight > el.clientHeight
                && el.scrollHeight - el.scrollTop - el.clientHeight <= 1
                && !el.querySelector('.scroll-to-bottom');
        }""",
            arg=view_id,
            timeout=SETTLE_TIMEOUT_MS,
        )
    except PlaywrightTimeoutError:
        observed = page.evaluate(
            """(viewId) => {
            const el = document.querySelector('#' + viewId);
            if (!el) return {missing: true};
            return {
                distance: el.scrollHeight - el.scrollTop - el.clientHeight,
                scrollHeight: el.scrollHeight,
                clientHeight: el.clientHeight,
                button: Boolean(el.querySelector('.scroll-to-bottom')),
            };
        }""",
            view_id,
        )
        pytest.fail(f"{view_id} never settled at the bottom after {SETTLE_TIMEOUT_MS}ms: {observed}")


def _burst_flow(page):
    _mount_follow_store(page, "conv-burst", "burst-follow")

    # Several rounds of 10 changes per frame, each round of tall text:
    # the view must stay at the bottom at the end of every round.
    for _round in range(5):
        _burst_round(page)
        _assert_pinned(page, "burst-follow")

    # Turn end: the streamed text becomes a row; the view stays pinned
    # with the newest row mounted.
    page.evaluate(
        """() => {
        const store = window.__followStore;
        store.currentMessages = [...store.currentMessages, {
            role: 'assistant', content: store.streamingText, timestamp: 't-burst',
        }];
        store.streamingText = '';
        store.isBusy = false;
        store.dispatchEvent(new Event('change'));
    }"""
    )
    try:
        page.wait_for_function(
            """() => {
            const el = document.querySelector('#burst-follow');
            const rows = [...el.querySelectorAll('chat-message[data-row-key]')];
            const last = rows[rows.length - 1];
            return rows.length > 0
                && last?.getAttribute('data-row-key')?.startsWith('t-burst|')
                && el.scrollHeight - el.scrollTop - el.clientHeight <= 1;
        }""",
            timeout=SETTLE_TIMEOUT_MS,
        )
    except PlaywrightTimeoutError:
        observed = page.evaluate(
            """() => {
            const el = document.querySelector('#burst-follow');
            const rows = [...el.querySelectorAll('chat-message[data-row-key]')];
            return {
                rows: rows.length,
                lastKey: rows[rows.length - 1]?.getAttribute('data-row-key') ?? null,
                distance: el.scrollHeight - el.scrollTop - el.clientHeight,
            };
        }"""
        )
        pytest.fail(f"the turn never settled with its newest row mounted: {observed}")
    # Geometry must stay converged after settling.
    page.wait_for_timeout(300)
    distance = page.evaluate(
        """() => {
        const el = document.querySelector('#burst-follow');
        return el.scrollHeight - el.scrollTop - el.clientHeight;
    }"""
    )
    assert distance <= 1, f"view drifted {distance}px from the bottom after settling"


def test_browser_chat_view_bottom_follow_survives_streaming_burst(built_static, chromium, config):
    """A following view keeps the tail through a burst of streamed chunks (#2809).

    Ten store changes per animation frame outgrew the pin chain's shared
    state: sibling chains stood each other down or declared convergence
    against geometry a pending chunk had already outgrown, the view fell
    behind, and the distance-sampled follow latched off for the rest of the
    turn. Each round here must end with the view at the true bottom.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        # The fixture lands on a bare page; load the real app CSS so the
        # chat-view scroll container and block rows lay out as they do live.
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        _burst_flow(page)


def test_browser_chat_view_bottom_follow_honors_scrolled_up_user_during_burst(built_static, chromium, config):
    """A user who scrolled up before the burst keeps their position (#2809).

    The follow intent must not become a forced pin: the burst arrives, the
    view stays where the user left it, and the New messages button is
    available for the ride back down.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        _mount_follow_store(page, "conv-burst-up", "burst-up-follow")

        # The user scrolls up to read history; the view must stop following.
        page.evaluate(
            """() => {
            const el = document.querySelector('#burst-up-follow');
            el.scrollTop = 200;
            el.dispatchEvent(new Event('scroll'));
        }"""
        )
        page.wait_for_function(
            """() => {
            const el = document.querySelector('#burst-up-follow');
            return el && Boolean(el.querySelector('.scroll-to-bottom'));
        }"""
        )

        for _round in range(3):
            _burst_round(page)
            page.wait_for_timeout(150)

        distance = page.evaluate(
            """() => {
            const el = document.querySelector('#burst-up-follow');
            return el.scrollHeight - el.scrollTop - el.clientHeight;
        }"""
        )
        button = page.evaluate(
            """() => {
            const el = document.querySelector('#burst-up-follow');
            return Boolean(el.querySelector('.scroll-to-bottom'));
        }"""
        )
        assert button, "New messages button disappeared for a scrolled-up user"
        assert distance > 100, f"scrolled-up user was pulled to the bottom (distance {distance}px)"


def test_browser_chat_view_bottom_follow_survives_anchor_move_before_pin(built_static, chromium, config):
    """A layout move between the change and the pin is not a user scroll (#2809).

    On a slow frame the browser adjusts scrollTop by a few pixels to keep its
    scroll anchor before the frame-coalesced pin has set ``#pinning``. That
    move left the offset off the pinned position, the follow logic sampled a
    distance the pending chunk had already outgrown, and following latched off
    for the rest of the turn. Hosted CI hit it, reporting the view 1122px from
    the tail with the New messages button showing; a laptop frame was too fast.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        _mount_follow_store(page, "conv-anchor", "anchor-follow")

        # Grow the transcript the way a burst does and, in the same
        # synchronous block before any frame runs, move the offset the way a
        # scroll anchor correction does: a few pixels back up. Growth must
        # exceed the 100px near-bottom threshold and the shift must stay small;
        # that pair is what the pre-fix stand-down read as a user scrolling up.
        page.evaluate(
            """() => {
            const el = document.querySelector('#anchor-follow');
            const store = window.__followStore;
            const before = el.scrollTop;
            for (let i = 0; i < 10; i++) {
                store.streamingText += '\\n\\n' + Array.from({ length: 4 }, (_, j) =>
                    `Anchored paragraph ${j} of burst chunk ${i}, tall enough to `
                    + 'outgrow the estimated row height the window math uses.').join(' ');
                store.dispatchEvent(new Event('change'));
            }
            el.scrollTop = before - 10;
            el.dispatchEvent(new Event('scroll'));
        }"""
        )

        _assert_pinned(page, "anchor-follow")


def test_browser_chat_view_bottom_follow_rearms_when_user_returns_to_tail(built_static, chromium, config):
    """A touch that ends at the tail must re-arm the follow (#2809).

    The reported behaviour is the transcript no longer keeping up with the
    tail while a turn streams, with the New messages button up and no
    deliberate scroll by the user. Once a drag stands the follow down, only
    a move the guard reads as *away* re-evaluated the position, so the flick
    back down never restored it and the rest of the turn arrived behind: the
    distance grew by a chunk every frame (635 -> 1194 -> 1535px in the
    reproduction). This drives that touch — up 250px, then a flick back down
    to the tail across frames, as momentum ends there — and requires the
    follow to take the rest of the stream.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.set_viewport_size({"width": 393, "height": 877})
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        _mount_follow_store(page, "conv-rearm", "rearm-follow")
        observed = page.evaluate(
            """async () => {
            const el = document.querySelector('#rearm-follow');
            const store = window.__followStore;
            const frame = () => new Promise((r) => requestAnimationFrame(() => r()));
            const state = () => ({
                dist: Math.round(el.scrollHeight - el.scrollTop - el.clientHeight),
                btn: Boolean(el.querySelector('.scroll-to-bottom')),
            });
            const out = [];
            for (let i = 0; i < 40; i++) {
                store.streamingText += '\\n\\n' + ('Chunk ' + i + ' text long enough '
                    + 'to outgrow the estimated row height. ').repeat(4);
                store.dispatchEvent(new Event('change'));
                if (i === 10) el.scrollTop = el.scrollTop - 250;
                if (i >= 14 && i <= 18) {
                    // Momentum down to the clamped end, a few frames after lift.
                    el.scrollTop = el.scrollHeight;
                }
                await frame();
                out.push(state());
            }
            return out;
        }"""
        )
        tail = observed[20:]
        stuck = [s for s in tail if s["btn"] or s["dist"] > 1]
        assert not stuck, (
            f"the follow never re-armed after the touch ended at the tail: "
            f"{len(stuck)}/{len(tail)} frames behind, first {stuck[:3]}"
        )

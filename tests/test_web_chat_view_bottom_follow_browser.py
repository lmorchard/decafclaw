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


def _assert_pinned(page, view_id, label=""):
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
        pytest.fail(f"{view_id} never settled at the bottom ({label}) after {SETTLE_TIMEOUT_MS}ms: {observed}")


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
        # Follow intent comes from input (#2825), so the scenario delivers a
        # real wheel over the transcript first — a bare scrollTop assignment is
        # the browser moving the offset, which must not count.
        page.evaluate(
            """() => {
            const el = document.querySelector('#burst-up-follow');
            el.dispatchEvent(new WheelEvent('wheel', { deltaY: -600 }));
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


def _think_round(page, chunks=4):
    """Append a round of streamed thinking: `chunks` store changes in one
    frame, each growing the open Thought process block."""
    page.evaluate(
        """(chunks) => {
        const store = window.__followStore;
        for (let i = 0; i < chunks; i++) {
            store.streamingThinking += '\\n\\n' + Array.from({ length: 4 }, (_, j) =>
                `Thinking paragraph ${j} of chunk ${i}, long enough to make the `
                + 'open Thought process block grow far past the viewport.').join(' ');
            store.dispatchEvent(new Event('change'));
        }
    }""",
        chunks,
    )


def test_browser_chat_view_bottom_follow_survives_thinking_collapse(built_static, chromium, config):
    """A thinking block that streams open then collapses keeps the tail (#2809).

    Reported live: a Thought process block streams in tall and open, the first
    answer text collapses it, and the assistant message that follows renders
    partly off-screen with the view no longer following. Every step — the open
    block growing, its collapse, the answer streaming under it, and the
    turn-end swap of the widgets for archived rows — must leave a following
    view at the true bottom.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        _mount_follow_store(page, "conv-thinking", "thinking-follow")

        # The Thought process block streams open, growing past the viewport.
        for _round in range(3):
            _think_round(page)
            _assert_pinned(page, "thinking-follow", "thinking burst")

        # The first answer text arrives: the thought block collapses to its
        # summary, the answer starts below it in the same change.
        page.evaluate(
            """() => {
            const store = window.__followStore;
            store.streamingText = Array.from({ length: 4 }, (_, j) =>
                `Answer paragraph ${j}, long enough to outgrow the estimated `
                + 'row height the window math uses.').join(' ');
            store.dispatchEvent(new Event('change'));
        }"""
        )
        _assert_pinned(page, "thinking-follow", "thought block collapsed")

        # The answer keeps streaming under the collapsed thought block.
        for _round in range(3):
            _burst_round(page)
            _assert_pinned(page, "thinking-follow", "answer streaming")

        # Turn end: the streamed widgets become archived rows (a collapsed
        # thinking row and the assistant row), and both must land on screen.
        page.evaluate(
            """() => {
            const store = window.__followStore;
            const thinking = store.streamingThinking;
            const text = store.streamingText;
            store.currentMessages = [...store.currentMessages,
                { role: 'thinking', content: thinking, timestamp: 't-thinking' },
                { role: 'assistant', content: text, timestamp: 't-answer' },
            ];
            store.streamingThinking = '';
            store.streamingText = '';
            store.isBusy = false;
            store.dispatchEvent(new Event('change'));
        }"""
        )
        _assert_pinned(page, "thinking-follow", "turn end")
        last_key = page.evaluate(
            """() => {
            const el = document.querySelector('#thinking-follow');
            const rows = [...el.querySelectorAll('chat-message[data-row-key]')];
            return rows[rows.length - 1]?.getAttribute('data-row-key') ?? null;
        }"""
        )
        assert last_key and last_key.startswith("t-answer|"), f"the newest assistant row is not mounted: {last_key}"
        page.wait_for_timeout(300)
        distance = page.evaluate(
            """() => {
            const el = document.querySelector('#thinking-follow');
            return el.scrollHeight - el.scrollTop - el.clientHeight;
        }"""
        )
        assert distance <= 1, f"view drifted {distance}px from the bottom after settling"


def test_browser_chat_view_bottom_follow_survives_collapse_clamp(built_static, chromium, config):
    """A clamp move the browser makes on its own is not a user scroll (#2809).

    The open Thought process block collapses while the view is following, the
    browser clamps scrollTop to the shrunken content end, and the answer
    regrows before the move is observed — so the offset sits far from the
    tail with no gesture behind it. Reading that as a person scrolling away
    is the reported state: the next assistant message partly off-screen with
    the follow given up for the rest of the turn.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        _mount_follow_store(page, "conv-clamp", "clamp-follow")
        for _round in range(3):
            _think_round(page)
        _assert_pinned(page, "clamp-follow")

        observed = page.evaluate(
            """async () => {
            const el = document.querySelector('#clamp-follow');
            const store = window.__followStore;
            // The answer starts and the thought block collapses (a real DOM
            // shrink: the streaming Thinking widget's <details> closes).
            store.streamingText = 'Yes.';
            store.dispatchEvent(new Event('change'));
            await el.updateComplete;
            // The answer regrows before the clamp's scroll event is seen.
            store.streamingText += '\\n\\n' + Array.from({ length: 20 }, (_, j) =>
                `Answer paragraph ${j}, long enough to outgrow the estimated `
                + 'row height the window math uses.').join(' ');
            store.dispatchEvent(new Event('change'));
            await el.updateComplete;
            // Where a clamp leaves the offset: above the end of the regrown
            // content, not at it, with no gesture behind the move.
            el.scrollTop = el.scrollHeight - el.clientHeight - 300;
            el.dispatchEvent(new Event('scroll'));
            return {
                sh: el.scrollHeight,
                dist: el.scrollHeight - el.scrollTop - el.clientHeight,
            };
        }"""
        )
        assert observed["dist"] > 100, f"the clamp scenario did not strand the view: {observed}"
        _assert_pinned(page, "clamp-follow")


def test_browser_chat_view_bottom_follow_ends_on_real_wheel_gesture(built_static, chromium, config):
    """A real wheel gesture still ends the follow mid-stream (#2809).

    Browser-made moves must not end the follow, but the person's own gesture
    must: wheel up over a streaming transcript, and the position holds while
    later chunks arrive.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.set_viewport_size({"width": 900, "height": 700})
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        _mount_follow_store(page, "conv-wheel", "wheel-follow")

        box = page.evaluate(
            """() => {
            // The view mounts below any page content; bring it into the
            // viewport so the wheel lands on it.
            const el = document.querySelector('#wheel-follow');
            el.scrollIntoView({block: 'start'});
            const r = el.getBoundingClientRect();
            return {x: r.x + r.width / 2, y: r.y + r.height / 2};
        }"""
        )
        page.mouse.move(box["x"], box["y"])
        page.mouse.wheel(0, -800)
        page.wait_for_function(
            """() => {
            const el = document.querySelector('#wheel-follow');
            return el && Boolean(el.querySelector('.scroll-to-bottom'));
        }""",
            timeout=SETTLE_TIMEOUT_MS,
        )
        held = page.evaluate(
            """() => {
            const el = document.querySelector('#wheel-follow');
            return Math.round(el.scrollTop);
        }"""
        )
        _burst_round(page, chunks=4)
        page.wait_for_timeout(300)
        after = page.evaluate(
            """() => {
            const el = document.querySelector('#wheel-follow');
            return {
                st: Math.round(el.scrollTop),
                dist: el.scrollHeight - el.scrollTop - el.clientHeight,
                btn: Boolean(el.querySelector('.scroll-to-bottom')),
            };
        }"""
        )
        assert after["st"] == held, f"the view chased a scrolled-up user: {held} -> {after}"
        assert after["btn"] and after["dist"] > 100, after


def test_browser_chat_view_bottom_follow_no_oscillation_on_tall_row(built_static, chromium, config):
    """A tall approval-sized row must not make the view oscillate (#2825).

    The reopened report: with a shell approval prompt appearing, the view
    scrolled between two positions rapidly enough that rendering flickered.
    That is a feedback loop — the old code chose the window from ``scrollTop``
    and the pin from ``scrollHeight``, and mounting the tall row changed the
    second, which changed the first. This samples ``scrollTop`` every frame
    while a 700px row arrives; while following, the offset may only move
    toward the tail.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        _mount_follow_store(page, "conv-oscillate", "oscillate-follow")

        observed = page.evaluate(
            """async () => {
            const el = document.querySelector('#oscillate-follow');
            const store = window.__followStore;
            const frame = () => new Promise((r) => requestAnimationFrame(() => r()));
            const tall = Array.from({ length: 30 }, (_, j) =>
                `Approval paragraph ${j}: a long command rendering far taller `
                + 'than the 96px estimate the window math uses.').join('\\n\\n');
            const out = [{ t: el.scrollTop }];
            store.currentMessages = [
                ...store.currentMessages,
                { role: 'assistant', content: tall, timestamp: 'tall-approval' },
            ];
            store.dispatchEvent(new Event('change'));
            for (let i = 0; i < 8; i++) {
                await frame();
                out.push({ t: el.scrollTop });
            }
            // The reported trigger: a shell approval prompt appears inside the
            // scroll container, growing it by another few hundred pixels.
            store.pendingConfirms = [{ confirmation_id: 'c1', message: tall }];
            store.dispatchEvent(new Event('change'));
            for (let i = 0; i < 8; i++) {
                await frame();
                out.push({ t: el.scrollTop });
            }
            return out;
        }"""
        )

        offsets = [s["t"] for s in observed]
        backward = [i for i in range(1, len(offsets)) if offsets[i] < offsets[i - 1]]
        assert not backward, f"scrollTop moved backward while following: {offsets}"
        _assert_pinned(page, "oscillate-follow")


def _distance(page, view_id):
    """Distance in px between the view's bottom edge and the content end."""
    return page.evaluate(
        """(viewId) => {
        const el = document.querySelector('#' + viewId);
        return el ? el.scrollHeight - el.scrollTop - el.clientHeight : null;
    }""",
        view_id,
    )


def test_browser_chat_view_bottom_follow_rests_within_the_last_page(built_static, chromium, config):
    """The three scroll positions near the end of the transcript (#2845).

    Reported live: at the end of a conversation the view jumped sharply over
    the last page, with no position in between — it snapped either to the
    bottom or to a full page above. The cause was the re-arm threshold: a
    downward gesture resumed following from anywhere within a *screenful* of
    the tail, so the last page had no resting position. Passing a screenful
    then stood the follow down, and the reading pass restored the anchor row at
    the viewport's top edge, which is a page up.

    A slop instead of a screenful gives the last page resting positions: only a
    gesture that actually ends at the tail resumes following. The three
    positions below are the whole contract, so each is asserted in order —
    partway up, at the tail, and more than a screenful up.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        _mount_follow_store(page, "conv-rest", "rest-follow")

        geometry = page.evaluate(
            """() => {
            const el = document.querySelector('#rest-follow');
            return { scrollHeight: el.scrollHeight, clientHeight: el.clientHeight };
        }"""
        )
        vh = geometry["clientHeight"]
        assert geometry["scrollHeight"] > vh * 2, (
            f"the transcript must be taller than two viewports for the last-page positions to exist: {geometry}"
        )

        # 1. A drag that ends partway through the last page rests there. The
        #    downward gesture in the same block is what used to snap it to the
        #    bottom.
        page.evaluate(
            """() => {
            const el = document.querySelector('#rest-follow');
            el.dispatchEvent(new WheelEvent('wheel', { deltaY: -120 }));
            el.scrollTop = el.scrollHeight - el.clientHeight - 200;
            el.dispatchEvent(new Event('scroll'));
            el.dispatchEvent(new WheelEvent('wheel', { deltaY: 30 }));
            el.dispatchEvent(new Event('scroll'));
        }"""
        )
        page.wait_for_timeout(400)
        partway = _distance(page, "rest-follow")
        assert 24 < partway < vh, (
            f"a position {partway}px from the tail did not hold: a downward "
            f"gesture partway up the last page must not resume following"
        )

        # 2. A gesture that ends at the tail resumes following and pins there.
        page.evaluate(
            """() => {
            const el = document.querySelector('#rest-follow');
            el.scrollTop = el.scrollHeight;
            el.dispatchEvent(new Event('scroll'));
            el.dispatchEvent(new WheelEvent('wheel', { deltaY: 12 }));
        }"""
        )
        _assert_pinned(page, "rest-follow", "gesture at the tail")

        # 3. More than a screenful up, the view holds its position and offers
        #    the ride back down. A chunk arriving must not drag it to the tail.
        page.evaluate(
            """() => {
            const el = document.querySelector('#rest-follow');
            el.dispatchEvent(new WheelEvent('wheel', { deltaY: -1200 }));
            el.scrollTop = 150;
            el.dispatchEvent(new Event('scroll'));
            el.dispatchEvent(new WheelEvent('wheel', { deltaY: -20 }));
        }"""
        )
        page.wait_for_function(
            """() => {
            const el = document.querySelector('#rest-follow');
            return el && Boolean(el.querySelector('.scroll-to-bottom'));
        }"""
        )
        _burst_round(page)
        page.wait_for_timeout(400)
        held = page.evaluate(
            """() => {
            const el = document.querySelector('#rest-follow');
            return { scrollTop: el.scrollTop, distance: el.scrollHeight - el.scrollTop - el.clientHeight };
        }"""
        )
        assert abs(held["scrollTop"] - 150) <= 40, (
            f"a reader 150px down the history was moved to {held['scrollTop']}px when a chunk arrived: {held}"
        )
        assert held["distance"] > vh, f"a reader more than a screenful up was pulled toward the tail: {held}"


def test_browser_chat_view_bottom_follow_no_jump_when_leaving_the_tail(built_static, chromium, config):
    """One wheel detent up from the bottom moves the view one detent (#2845).

    Leaving the tail swaps a window built from measured rows for one built
    from estimates for rows that were never mounted. Restoring the offset from
    those estimates yanked the view several screens up the first time a reader
    scrolled up from the bottom. The correction now moves by a mounted row's
    own displacement, so the view moves by what the wheel asked for.
    """
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        # A tall row, like a long assistant answer: its real height is far more
        # than the 96px estimate used while it is unmounted. With only short
        # rows the estimates happen to be close and the defect does not appear;
        # this is the geometry that made it visible live.
        page.evaluate(
            """async () => {
            await import('/static/components/chat-view.js');
            const tall = Array.from({ length: 40 }, (_, i) =>
                `Paragraph ${i} of the long answer.`).join('\\n\\n');
            const store = Object.assign(new EventTarget(), {
                currentConvId: 'conv-leave-tail',
                currentMessages: Array.from({ length: 30 }, (_, i) => ({
                    role: i % 2 === 0 ? 'user' : 'assistant',
                    content: i === 24 ? tall : `Short message ${i}.`,
                    timestamp: `t${i}`,
                })),
                streamingText: '', streamingThinking: '', streamingProvenance: {},
                isBusy: true, toolStatus: null, pendingConfirms: [],
                hasMore: false, historyLoadCount: 0, loadMoreHistory() {},
            });
            const view = document.createElement('chat-view');
            view.id = 'leave-tail';
            view.style.height = '600px';
            view.store = store;
            window.__followStore = store;
            document.body.append(view);
            await view.updateComplete;
        }"""
        )
        page.wait_for_function(
            """() => {
            const el = document.querySelector('#leave-tail');
            return el && el.scrollHeight > el.clientHeight
                && el.scrollHeight - el.scrollTop - el.clientHeight <= 1;
        }"""
        )

        def visible_row():
            return page.evaluate(
                """() => {
                const el = document.querySelector('#leave-tail');
                const box = el.getBoundingClientRect();
                for (const row of el.querySelectorAll('chat-message[data-row-key]')) {
                    const rect = row.getBoundingClientRect();
                    if (rect.bottom > box.top + 1) {
                        return { key: row.getAttribute('data-row-key'), top: rect.top - box.top };
                    }
                }
                return null;
            }"""
            )

        anchor = visible_row()
        assert anchor, "no row was visible at the tail"

        # One detent: the wheel says what the person did, then the browser
        # moves the offset the way a real wheel does.
        before = page.evaluate(
            """() => {
            const el = document.querySelector('#leave-tail');
            const start = el.scrollTop;
            el.dispatchEvent(new WheelEvent('wheel', { deltaY: -120 }));
            el.scrollTop = start - 120;
            el.dispatchEvent(new Event('scroll'));
            return start;
        }"""
        )
        page.wait_for_timeout(400)
        settled = page.evaluate("() => document.querySelector('#leave-tail').scrollTop")
        moved = before - settled
        assert 0 < moved <= 260, (
            f"one detent moved the view {moved}px up the history "
            f"(from {before} to {settled}); the wheel asked for 120px"
        )

        after = visible_row()
        if after and after["key"] == anchor["key"]:
            # Scrolling up by `moved` carries rows down the screen by the same
            # amount, so the row must land `moved` below where it started.
            drift = abs(after["top"] - (anchor["top"] + moved))
            assert drift <= 40, f"the row under the reader moved {drift}px beyond the wheel's {moved}px"

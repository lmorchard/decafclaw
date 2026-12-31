"""Browser scenario for #2845: leaving the bottom of the transcript.

The reported bug: pinned to the bottom, one wheel notch up jumped the view
several screenfuls into the history — landing on row 3 of a 50-row
conversation. The cause was that every pass re-derived the window (and the
stand-in spacer above it) from cached row heights, and rows that were never
mounted contribute only an estimate: 96px against real tool dumps of
thousands. Re-deriving moved the spacer by tens of thousands of pixels while
the browser's offset stayed put, so the content under the reader moved.

This drives the real Chromium input pipeline (``page.mouse.wheel``), not a
synthetic ``WheelEvent``, because the jump depended on the browser's own
scroll landing between the gesture and the layout pass.
"""

import pytest

from tests.browser_support import browser_scenario

pytestmark = pytest.mark.browser

# One notch on a typical mouse wheel.
NOTCH_PX = 120

# Real transcripts mix one-line replies with tool dumps thousands of pixels
# tall. That spread is what made the estimates absurd; uniformly short rows
# never reproduced the jump.
HEIGHTS = [40, 3000, 50, 2500, 60, 4000, 45, 2200, 55, 3500]


def _mount(page, specs, box_height="600px"):
    page.add_style_tag(url="/static/vendor/bundle/pico.min.css")
    page.add_style_tag(url="/static/style.css")
    page.evaluate(
        """async ({ specs }) => {
        await import('/static/components/chat-view.js');
        const store = Object.assign(new EventTarget(), {
            currentConvId: 'conv-leave-tail',
            currentMessages: specs.map((px, i) => ({
                role: i % 2 === 0 ? 'user' : 'assistant',
                content: px <= 60
                    ? `Line ${i}.`
                    : Array.from({ length: Math.ceil(px / 22) }, (_, k) => `Row ${i}.${k}`).join('\\n\\n'),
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
        view.id = 'leave-tail';
        view.style.height = '600px';
        view.style.position = 'fixed';
        view.style.top = '0px';
        view.style.left = '0px';
        view.style.width = '100%';
        view.store = store;
        document.body.append(view);
        await view.updateComplete;
    }""",
        {"specs": specs},
    )
    page.wait_for_function(
        """() => {
        const el = document.querySelector('#leave-tail');
        return el && el.scrollHeight > el.clientHeight
            && el.scrollHeight - el.scrollTop - el.clientHeight <= 1;
    }""",
        timeout=30000,
    )
    # Let late markdown and row measurement settle before measuring a gesture.
    page.wait_for_timeout(400)


def _state(page):
    return page.evaluate(
        """() => {
        const el = document.querySelector('#leave-tail');
        const rows = [...el.querySelectorAll('chat-message[data-row-key]')];
        const box = el.getBoundingClientRect();
        const first = rows.find((r) => r.getBoundingClientRect().bottom > box.top);
        return {
            top: Math.round(el.scrollTop),
            gap: Math.round(el.scrollHeight - el.scrollTop - el.clientHeight),
            firstKey: first?.getAttribute('data-row-key') ?? null,
        };
    }"""
    )


def _wheel(page, delta_y):
    box = page.evaluate(
        """() => {
        const r = document.querySelector('#leave-tail').getBoundingClientRect();
        return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    }"""
    )
    page.mouse.move(box["x"], box["y"])
    page.mouse.wheel(0, delta_y)
    page.wait_for_timeout(250)


def test_browser_transcript_does_not_jump_when_leaving_the_bottom(built_static, chromium, config):
    """One wheel notch from the bottom moves one notch, not several screens."""
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        _mount(page, HEIGHTS * 5)
        start = _state(page)
        assert start["gap"] <= 1, f"mount did not land at the bottom: {start}"

        after = None
        for i in range(6):
            before = after or start
            _wheel(page, -NOTCH_PX)
            after = _state(page)
            moved = before["top"] - after["top"]
            # Content that finishes rendering during the gesture can move the
            # gap by a little; a re-derived spacer moved it by thousands.
            assert abs(moved - NOTCH_PX) <= 40, (
                f"notch {i + 1} moved {moved}px instead of {NOTCH_PX}: {before} -> {after}"
            )
            assert after["firstKey"] is not None
            assert after["gap"] >= NOTCH_PX - 40, f"notch {i + 1} did not leave the bottom: {after}"

        # The row under the reader must be the row they were reading: the
        # reported bug moved it from the last row to the third.
        assert after["firstKey"].startswith(
            ("t39|", "t40|", "t41|", "t42|", "t43|", "t44|", "t45|", "t46|", "t47|", "t48|", "t49|")
        ), f"the view left the tail entirely: {after}"

        # Scrolling back down resumes following and stays there.
        for _ in range(10):
            _wheel(page, NOTCH_PX)
        end = _state(page)
        assert end["gap"] <= 1, f"following did not resume at the bottom: {end}"
        page.wait_for_timeout(300)
        assert _state(page)["gap"] <= 1, "the view drifted off the bottom after resuming"


PHONE = {"width": 390, "height": 844}


def test_browser_transcript_does_not_jump_when_leaving_the_bottom_on_a_phone(built_static, chromium, config):
    """The same guarantee at a phone viewport, where the report originated."""
    with browser_scenario(built_static, chromium, config, viewport=PHONE) as scenario:
        page = scenario.page
        _mount(page, HEIGHTS * 5)
        start = _state(page)
        assert start["gap"] <= 1, f"mount did not land at the bottom: {start}"
        _wheel(page, -NOTCH_PX)
        after = _state(page)
        moved = start["top"] - after["top"]
        assert abs(moved - NOTCH_PX) <= 40, f"one notch moved {moved}px on a phone viewport: {start} -> {after}"
        assert after["firstKey"] is not None and not after["firstKey"].startswith(
            ("t0|", "t1|", "t2|", "t3|", "t4|")
        ), after

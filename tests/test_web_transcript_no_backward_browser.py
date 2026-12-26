"""Browser scenario for #2825: what a bottom-following transcript guarantees.

Samples the gap between the view and the bottom **after paint** on every
animation frame across a realistic hostile sequence — a tall streaming
answer, an approval prompt appearing and being answered, and a finished turn.

The sample is taken in a `setTimeout(0)` scheduled from the frame callback,
because everything that runs inside that callback happens before paint. An
earlier version sampled at callback entry and measured 2173px in one version
and 1317px in the next; both were the sampler reading before the layout pass
wrote, in the same frame, so neither was ever painted (#2827).

The guarantee is therefore the strong one: a following transcript is never
painted behind the bottom, not even for a single frame.
"""

import pytest

from tests.browser_support import browser_scenario

pytestmark = pytest.mark.browser

TALL = "\n\n".join(f"Paragraph {i} of the long answer." for i in range(40))
SETTLE_TIMEOUT_MS = 30000


def _start_trace(page, view_id):
    page.evaluate(
        """(viewId) => {
        const el = document.querySelector('#' + viewId);
        window.__trace = [];
        window.__stopTrace = false;
        // Everything in a frame callback runs before paint, so read in a
        // timer: that observes the frame the person actually saw (#2827).
        const sample = () => {
            setTimeout(() => {
                const box = document.querySelector('#' + viewId);
                if (box) {
                    window.__trace.push({
                        top: box.scrollTop,
                        h: box.scrollHeight,
                        gap: box.scrollHeight - box.scrollTop - box.clientHeight,
                    });
                }
            }, 0);
            if (!window.__stopTrace) requestAnimationFrame(sample);
        };
        requestAnimationFrame(sample);
    }""",
        view_id,
    )


def _trace_report(page):
    return page.evaluate(
        """() => {
        window.__stopTrace = true;
        const trace = window.__trace || [];
        let worstGap = 0;
        let at = -1;
        let stale = 0;
        let run = 0;
        for (let i = 1; i < trace.length; i++) {
            if (trace[i].gap > 2) {
                stale += 1;
                run += 1;
            } else {
                run = 0;
            }
            if (trace[i].gap > worstGap) { worstGap = trace[i].gap; at = i; }
        }
        return {frames: trace.length, worstGap, at, stale, tail: trace.slice(-4)};
    }"""
    )


def test_browser_transcript_never_steps_backwards(built_static, chromium, config):
    with browser_scenario(built_static, chromium, config) as scenario:
        page = scenario.page
        page.add_style_tag(url=scenario.base + "/static/vendor/bundle/pico.min.css")
        page.add_style_tag(url=scenario.base + "/static/style.css")
        page.evaluate(
            """async ({ tall }) => {
            await import('/static/components/chat-view.js');
            const store = Object.assign(new EventTarget(), {
                currentConvId: 'conv-no-backward',
                currentMessages: Array.from({ length: 30 }, (_, i) => ({
                    role: i % 2 === 0 ? 'user' : 'assistant',
                    content: i === 24 ? tall : `Short message ${i}.`,
                    timestamp: `t${i}`,
                })),
                streamingText: '',
                streamingThinking: '',
                streamingProvenance: {},
                isBusy: true,
                toolStatus: null,
                pendingConfirms: [
                    { id: 'c1', tool: 'shell', prompt: 'Run the command?', detail: 'ls -la' },
                ],
                hasMore: false,
                historyLoadCount: 0,
                loadMoreHistory() {},
            });
            const view = document.createElement('chat-view');
            view.id = 'no-backward';
            view.style.height = '600px';
            view.store = store;
            window.__store = store;
            document.body.append(view);
            await view.updateComplete;
        }""",
            {"tall": TALL},
        )
        page.wait_for_function(
            """() => {
            const el = document.querySelector('#no-backward');
            return el && el.scrollHeight > el.clientHeight
                && el.scrollHeight - el.scrollTop - el.clientHeight <= 1;
        }"""
        )
        _start_trace(page, "no-backward")
        # A tall streaming answer arrives in several frames.
        page.evaluate(
            """() => {
            const store = window.__store;
            for (let i = 0; i < 8; i++) {
                store.streamingText += '\\n\\n' + Array.from({ length: 4 }, (_, j) =>
                    `Streamed paragraph ${j} of chunk ${i}, tall enough to outgrow `
                    + 'the estimated row height the window math uses.').join(' ');
                store.dispatchEvent(new Event('change'));
            }
        }"""
        )
        page.wait_for_timeout(250)
        # The approval prompt is answered: its row disappears mid-stream.
        page.evaluate(
            """() => {
            const store = window.__store;
            store.pendingConfirms = [];
            store.dispatchEvent(new Event('change'));
        }"""
        )
        page.wait_for_timeout(250)
        # The turn finishes, adding a tall assistant answer.
        page.evaluate(
            """(tall) => {
            const store = window.__store;
            store.isBusy = false;
            store.streamingText = '';
            store.currentMessages = [...store.currentMessages, {
                role: 'assistant', content: tall, timestamp: 't-done',
            }];
            store.dispatchEvent(new Event('change'));
        }""",
            TALL,
        )
        page.wait_for_timeout(600)
        report = _trace_report(page)
        geometry = page.evaluate(
            """() => {
            const el = document.querySelector('#no-backward');
            return {
                distance: el.scrollHeight - el.scrollTop - el.clientHeight,
                button: Boolean(el.querySelector('.scroll-to-bottom')),
            };
        }"""
        )
    # A following transcript must never be painted behind the bottom, not even
    # for one frame. The sample is taken after paint, so a stale sample here is
    # a frame a person could have seen.
    assert report["stale"] == 0, (
        f"view was painted behind the bottom for {report['stale']} frames, worst "
        f"{report['worstGap']}px at frame {report['at']} of {report['frames']}; "
        f"tail={report['tail']}"
    )
    assert geometry["distance"] <= 1, f"view ended {geometry['distance']}px above the bottom"
    assert not geometry["button"], "New messages button stayed visible while following"

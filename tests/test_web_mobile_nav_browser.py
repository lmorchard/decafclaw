"""Browser scenarios for the mobile navigation rework (#2608, child of #2585).

The hamburger is retired, ``<conversation-controls>`` lives outside the
transformed sidebar, and the side panels (config/schedule/calendar) get
their own mobile bar. Kept in a dedicated file so the (ratcheted)
tests/test_web_browser_scenarios.py does not grow; the shared
Chromium/server machinery lives in tests/browser_support.py.
"""

import pytest

from decafclaw.context_sidecars import write_context_sidecar
from tests.browser_support import browser_scenario, seed_conversation, seed_schedule_models

pytestmark = pytest.mark.browser

MOBILE_VIEWPORT = {"width": 390, "height": 844}
SCHEDULE_NAME = "Mobile_Bar_Schedule"


def seed_mobile_bar_schedule(config):
    """A real schedule file so the schedule page's fetch resolves (the
    scenario fixture fails any 404)."""
    seed_schedule_models(config)
    schedule_path = config.agent_path / "schedules" / f"{SCHEDULE_NAME}.md"
    schedule_path.parent.mkdir(parents=True, exist_ok=True)
    schedule_path.write_text(
        "---\nschedule: '0 3 * * *'\nenabled: true\nmodel: browser-model\n---\n# Mobile bar schedule\n",
    )


def _goto_chat(page, scenario, conv_id):
    page.goto(scenario.base + f"/?conv={conv_id}")
    page.wait_for_selector("#chat-layout:not(.hidden)", timeout=15000)


def test_browser_mobile_hamburger_retired(built_static, chromium, config):
    """#2608: at 390px the hamburger is gone from the DOM and the 3rem
    top gutter above the transcript is reclaimed; the composer trigger
    that remains the sheet's doorway is untouched."""
    conv_id = seed_conversation(config, "Hamburger retired")
    with browser_scenario(built_static, chromium, config, viewport=MOBILE_VIEWPORT) as scenario:
        page = scenario.page
        _goto_chat(page, scenario, conv_id)

        # Not merely hidden — the element is gone.
        assert page.evaluate("() => document.getElementById('hamburger-btn') === null")

        # No 3rem (48px at the default root font size) gutter above the
        # transcript any more.
        padding_top = page.evaluate(
            "() => parseFloat(getComputedStyle(document.querySelector('chat-view')).paddingTop)"
        )
        assert padding_top < 48, f"chat-view still reserves the hamburger gutter ({padding_top}px)"

        # The composer trigger survives as the (future) single entry point.
        assert page.evaluate("() => document.querySelector('chat-input .conversation-actions-btn') !== null")


def test_browser_wiki_mobile_bar(built_static, chromium, config):
    """#2608: side panels replace #chat-main on mobile, so they carry their
    own bar — [ ≡ ] opens the sidebar sheet and ← Back to Chat dismisses
    the active panel through its own hide handler."""
    conv_id = seed_conversation(config, "Wiki mobile bar")
    seed_mobile_bar_schedule(config)
    with browser_scenario(built_static, chromium, config, viewport=MOBILE_VIEWPORT) as scenario:
        page = scenario.page
        _goto_chat(page, scenario, conv_id)

        # Hidden while no side panel is open (the bar lives inside
        # #wiki-main, which is itself hidden).
        assert page.evaluate("() => document.getElementById('wiki-main').classList.contains('hidden')")

        # Opening the config panel shows the bar with it, and the side
        # panel gets no 3rem top gutter of its own.
        page.evaluate("() => document.dispatchEvent(new CustomEvent('config-open'))")
        page.wait_for_selector("#wiki-main:not(.hidden)")
        assert page.evaluate(
            """() => {
            const bar = document.getElementById('wiki-mobile-bar');
            return bar !== null && getComputedStyle(bar).display !== 'none';
        }"""
        )
        padding_top = page.evaluate(
            "() => parseFloat(getComputedStyle(document.getElementById('wiki-main')).paddingTop)"
        )
        assert padding_top < 48, f"#wiki-main still reserves the hamburger gutter ({padding_top}px)"

        # [ ≡ ] opens the sidebar sheet; the backdrop confirms the open state.
        page.click("#wiki-mobile-menu-btn")
        page.wait_for_function("() => document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")
        assert page.evaluate("() => document.getElementById('sidebar-backdrop').classList.contains('visible')")

        # The sheet's own × dismisses it, then ← Back to Chat dismisses the
        # config panel and #chat-main returns.
        page.click("conversation-sidebar .mobile-close-btn")
        page.wait_for_function("() => !document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")
        page.click("#wiki-mobile-back-btn")
        page.wait_for_function("() => document.getElementById('wiki-main').classList.contains('hidden')")
        assert page.evaluate("() => getComputedStyle(document.getElementById('chat-main')).display !== 'none'")

        # The same bar drives the schedule page's hide handler.
        page.evaluate(
            f"() => document.dispatchEvent(new CustomEvent('schedule-open', {{detail: {{name: '{SCHEDULE_NAME}'}}}}))"
        )
        page.wait_for_selector("#wiki-main schedule-page:not(.hidden)")
        page.click("#wiki-mobile-back-btn")
        page.wait_for_function("() => document.getElementById('wiki-main').classList.contains('hidden')")

        # …and the calendar page's.
        page.evaluate("() => document.dispatchEvent(new CustomEvent('calendar-new'))")
        page.wait_for_selector("#wiki-main calendar-page:not(.hidden)")
        page.click("#wiki-mobile-back-btn")
        page.wait_for_function("() => document.getElementById('wiki-main').classList.contains('hidden')")


def test_browser_control_panels_escape_the_sheet(built_static, chromium, config):
    """#2608: panels summoned while the sheet is open render above it,
    unclipped — <conversation-controls> no longer sits inside the
    transformed sidebar, and each panel portals to a body-level mount."""
    conv_id = seed_conversation(config, "Unclipped controls")
    write_context_sidecar(
        config,
        conv_id,
        {
            "total_tokens_estimated": 123,
            "context_window_size": 1000,
            "sources": [{"source": "memory", "tokens_estimated": 123, "items_included": 1}],
        },
    )
    with browser_scenario(built_static, chromium, config, viewport=MOBILE_VIEWPORT) as scenario:
        page = scenario.page
        _goto_chat(page, scenario, conv_id)

        # Open the sheet exactly the way the mobile bar does.
        page.evaluate("() => document.dispatchEvent(new CustomEvent('config-open'))")
        page.wait_for_selector("#wiki-main:not(.hidden)")
        page.click("#wiki-mobile-menu-btn")
        page.wait_for_function("() => document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")

        # Summon each panel through the document-level toggle event the
        # sheet's menu uses; every dialog must land outside the sidebar.
        for event, dialog in (
            ("toggle-context-inspector", ".context-inspector-mount .inspector"),
            ("toggle-subagent-panel", ".subagent-panel-mount .subagent-panel"),
            ("toggle-modified-files-panel", ".modified-files-panel-mount .modified-files-panel"),
            ("toggle-mcp-panel", ".mcp-panel-mount .mcp-panel"),
        ):
            page.evaluate("(event) => document.dispatchEvent(new CustomEvent(event))", event)
            page.wait_for_selector(dialog)
            assert page.evaluate(
                """(dialog) => {
                const el = document.querySelector(dialog);
                const sidebar = document.querySelector('conversation-sidebar');
                return !sidebar.contains(el) && el.getBoundingClientRect().width > 0;
            }""",
                dialog,
            )

        # The context inspector sits at viewport coordinates above the
        # sheet: pre-fix, the sidebar's transform clipped it at 90vw and
        # this point hit nothing.
        page.wait_for_function("() => document.querySelector('.context-inspector-mount .inspector') !== null")
        geom = page.evaluate("""() => {
            const r = document.querySelector('.context-inspector-mount .inspector').getBoundingClientRect();
            return {left: r.left, top: r.top, right: r.right, bottom: r.bottom,
                    vw: innerWidth, vh: innerHeight};
        }""")
        assert geom["left"] >= 0 and geom["top"] >= 0
        assert geom["right"] <= geom["vw"] + 1 and geom["bottom"] <= geom["vh"] + 1
        assert page.evaluate("""() => {
            const r = document.querySelector('.context-inspector-mount .inspector').getBoundingClientRect();
            return document.elementFromPoint(r.right - 4, (r.top + r.bottom) / 2)
                   ?.closest('.inspector') !== null;
        }""")


def test_browser_desktop_unchanged(built_static, chromium, config):
    """#2608: at >= 640px nothing changes — no hamburger, no mobile bar,
    and the desktop control strip still renders."""
    conv_id = seed_conversation(config, "Desktop unchanged")
    with browser_scenario(built_static, chromium, config, viewport={"width": 1280, "height": 800}) as scenario:
        page = scenario.page
        _goto_chat(page, scenario, conv_id)

        assert page.evaluate("() => document.getElementById('hamburger-btn') === null")
        assert page.evaluate(
            """() => {
            const bar = document.getElementById('wiki-mobile-bar');
            return bar === null || getComputedStyle(bar).display === 'none';
        }"""
        )
        # The desktop control strip is visible, not folded into a menu.
        assert page.evaluate(
            """() => {
            const el = document.querySelector('chat-controls');
            return el !== null && getComputedStyle(el).display !== 'none'
                && el.getBoundingClientRect().width > 0;
        }"""
        )
        # The sidebar is a normal flex child: not in its mobile overlay state.
        assert page.evaluate("() => !document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")

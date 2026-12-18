"""Browser scenarios for the mobile navigation rework (#2608, child of #2585).

The hamburger is retired, ``<conversation-controls>`` lives outside the
transformed sidebar, and the side panels (config/schedule/calendar) get
their own mobile bar. Kept in a dedicated file so the (ratcheted)
tests/test_web_browser_scenarios.py does not grow; the shared
Chromium/server machinery lives in tests/browser_support.py.
"""

import pytest

from decafclaw.config_types import ModelConfig
from decafclaw.context_sidecars import write_context_sidecar
from tests.browser_support import browser_scenario, seed_conversation, seed_schedule_models

pytestmark = pytest.mark.browser

MOBILE_VIEWPORT = {"width": 390, "height": 844}
SCHEDULE_NAME = "Mobile_Bar_Schedule"


def _seed_many_models(config, count=30):
    """Enough configured models that the picker's list overflows a phone
    viewport, so the full-height + scrollable assertions of #2610 are
    observable rather than vacuous."""
    config.model_configs = {
        f"browser-model-{i:02d}": ModelConfig(provider="browser", model=f"browser-model-{i:02d}") for i in range(count)
    }
    config.default_model = "browser-model-00"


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


def test_browser_mobile_full_height_model_picker(built_static, chromium, config):
    """#2610: tapping the deck's Model pill opens a full-height searchable
    list above the open sheet — not an inline dropdown clipped by the
    sheet. Acceptance: at 390px the picker renders above the sheet, is
    scrollable to its full height, and the sheet is not visible through
    or clipped over it."""
    conv_id = seed_conversation(config, "Full-height picker")
    _seed_many_models(config)
    with browser_scenario(built_static, chromium, config, viewport=MOBILE_VIEWPORT) as scenario:
        page = scenario.page
        _goto_chat(page, scenario, conv_id)

        # Open the sheet through the composer trigger, then tap Model.
        page.click("chat-input .conversation-actions-btn")
        page.wait_for_function("() => document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")
        page.wait_for_selector("conversation-sidebar .dock-footer model-picker .picker-popup-trigger")
        page.click("conversation-sidebar .dock-footer model-picker .picker-popup-trigger")
        page.wait_for_selector(".picker-popup-panel")

        # The sheet stays open underneath — the picker floats above it.
        assert page.evaluate("() => document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")

        # Full height: the panel fills the visual viewport minus its 0.5rem
        # margins, and the list scrolls inside it.
        geom = page.evaluate(
            """() => {
            const panel = document.querySelector('.picker-popup-panel');
            const r = panel.getBoundingClientRect();
            const list = panel.querySelector('.picker-popup-list');
            return {top: r.top, height: r.height, vh: innerHeight,
                    listScroll: list.scrollHeight, listClient: list.clientHeight};
        }"""
        )
        assert geom["height"] >= geom["vh"] - 24, (
            f"panel height {geom['height']}px is not full-height (viewport {geom['vh']}px)"
        )
        assert geom["top"] <= 12, f"panel top {geom['top']}px leaves a gap above the sheet"
        assert geom["listScroll"] > geom["listClient"], "the list must scroll at full height"

        # Above the sheet, not clipped by it: a point inside the panel that
        # sits above the sheet's top edge hit-tests to the panel. Pre-fix the
        # sheet's transform+overflow clipped the panel there, so this point
        # fell through to the chat underneath.
        sheet_top = page.evaluate("() => document.querySelector('conversation-sidebar').getBoundingClientRect().top")
        hit = page.evaluate(
            """([x, y]) => document.elementFromPoint(x, y)?.closest('.picker-popup-panel') !== null""",
            [195, sheet_top - 12],
        )
        assert hit, (
            f"point above the sheet (y={sheet_top - 12:.0f}) does not hit the panel — "
            "it is clipped by or hidden under the sheet"
        )

        # Searchable at full height: typing filters the list.
        page.fill(".picker-popup-search", "model-07")
        page.wait_for_function("() => document.querySelectorAll('.picker-popup-option').length === 1")

        # Picking a row closes the panel.
        page.click(".picker-popup-option[data-value='browser-model-07']")
        page.wait_for_function("() => document.querySelector('.picker-popup-panel') === null")


def test_browser_mobile_model_picker_sheet_fits_and_cancels(built_static, chromium, config):
    """#2649: at phone width the picker opens as a full-screen sheet that
    fits the viewport and carries a close control which dismisses it without
    changing the selected model. Pre-fix the panel was a fixed descendant of
    the transformed sheet, so its geometry resolved against the sheet's box
    and edges fell outside the viewport with no way to cancel."""
    conv_id = seed_conversation(config, "Picker sheet")
    _seed_many_models(config)
    with browser_scenario(built_static, chromium, config, viewport=MOBILE_VIEWPORT) as scenario:
        page = scenario.page
        _goto_chat(page, scenario, conv_id)

        page.click("chat-input .conversation-actions-btn")
        page.wait_for_function("() => document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")
        page.wait_for_selector("conversation-sidebar .dock-footer model-picker .picker-popup-trigger")
        trigger = "conversation-sidebar .dock-footer model-picker .picker-popup-trigger"
        before = page.evaluate("(sel) => document.querySelector(sel).textContent", trigger)
        page.click(trigger)
        page.wait_for_selector(".picker-popup-panel .picker-popup-close")

        # The sheet fills the viewport: no edge clipped off-screen.
        geom = page.evaluate(
            """() => {
            const r = document.querySelector('.picker-popup-panel').getBoundingClientRect();
            return {top: r.top, bottom: r.bottom, left: r.left, right: r.right,
                    vw: innerWidth, vh: innerHeight};
        }"""
        )
        assert geom["top"] >= -1, f"sheet top {geom['top']}px is clipped above the viewport"
        assert geom["bottom"] <= geom["vh"] + 1, f"sheet bottom {geom['bottom']}px is clipped below the viewport"
        assert geom["left"] >= -1 and geom["right"] <= geom["vw"] + 1, "sheet is clipped horizontally"

        # The close control is a visible tap target and dismisses without picking.
        box = page.locator(".picker-popup-close").bounding_box()
        assert box is not None and box["height"] >= 44, "close control is not a visible tap target"
        page.click(".picker-popup-close")
        page.wait_for_function("() => document.querySelector('.picker-popup-panel') === null")
        after = page.evaluate("(sel) => document.querySelector(sel).textContent", trigger)
        assert after == before, "closing the sheet changed the selected model"


def test_browser_desktop_unchanged(built_static, chromium, config):
    """#2608: at >= 640px nothing changes — no hamburger, no mobile bar,
    and the desktop control strip still renders. #2610 adds: the desktop
    picker keeps its compact sizing (no full-height mobile sheet)."""
    conv_id = seed_conversation(config, "Desktop unchanged")
    _seed_many_models(config)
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

        # #2610 acceptance: the desktop picker keeps its compact budget —
        # the mobile full-height treatment must not leak to >= 640px.
        page.click("chat-controls .picker-popup-trigger")
        page.wait_for_selector(".picker-popup-panel")
        height = page.evaluate("() => document.querySelector('.picker-popup-panel').getBoundingClientRect().height")
        assert height <= 330, f"desktop picker grew to {height}px — the 320px desktop budget is unchanged"


def test_browser_mobile_two_detent_sheet(built_static, chromium, config):
    """#2609: the composer trigger opens a two-detent bottom sheet. Detent 1
    (the thumb deck, ~58% height) fits the workspace grid, conversation
    tiles, gauges strip, and Model/Context pills without scrolling; a
    workspace pill expands to the ~92% browser behind a `← Deck` header, and
    the back button returns to the deck without losing the sheet."""
    conv_id = seed_conversation(config, "Two detent sheet")
    # A configured model so the deck's Model pill has something to offer —
    # the picker mounts only when the catalog is non-empty.
    seed_schedule_models(config)
    with browser_scenario(built_static, chromium, config, viewport=MOBILE_VIEWPORT) as scenario:
        page = scenario.page
        _goto_chat(page, scenario, conv_id)

        # The single lower-left trigger opens the sheet — no popover exists.
        page.click("chat-input .conversation-actions-btn")
        page.wait_for_function("() => document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")
        assert page.evaluate("() => document.querySelector('.conversation-menu') === null")

        # Detent 1: the deck is mounted, the desktop header/footer are not.
        page.wait_for_selector("conversation-sidebar .mobile-deck")
        assert page.evaluate(
            """() => {
            const s = document.querySelector('conversation-sidebar');
            return s.querySelector('.sidebar-header') === null
                && s.querySelector('.sidebar-footer') === null;
        }"""
        )

        # Deck height is ~55-60% of the viewport (the thumb deck).
        deck_ratio = page.evaluate(
            """() => {
            const s = document.querySelector('conversation-sidebar');
            return s.getBoundingClientRect().height / innerHeight;
        }"""
        )
        assert 0.5 <= deck_ratio <= 0.65, f"deck detent height ratio {deck_ratio:.3f} outside 55-65%"

        # The six workspace pills, the tile grid, and the dock footer's three
        # controls are all present.
        assert page.evaluate(
            """() => {
            const s = document.querySelector('conversation-sidebar');
            const pills = [...s.querySelectorAll('.deck-workspace .deck-pill')].map((b) => b.textContent.trim());
            return pills.length === 6
                && s.querySelector('.deck-tiles') !== null
                && s.querySelector('.dock-footer host-gauges') !== null
                && s.querySelector('.dock-footer model-picker') !== null
                && s.querySelector('.dock-footer .deck-context-pill') !== null;
        }"""
        )

        # The whole deck fits its detent without scrolling (no clipped
        # content): scrollHeight stays within the deck's client box.
        assert page.evaluate(
            """() => {
            const deck = document.querySelector('conversation-sidebar .mobile-deck');
            return deck.scrollHeight <= deck.clientHeight + 2;
        }"""
        )

        # A workspace pill expands to the full-height browser (detent 2).
        page.evaluate(
            """() => {
            const pill = [...document.querySelectorAll('conversation-sidebar .deck-workspace .deck-pill')]
                .find((b) => b.textContent.trim() === 'Vault');
            pill.click();
        }"""
        )
        page.wait_for_function(
            "() => document.querySelector('conversation-sidebar').getAttribute('mobile-detent') === 'section'"
        )
        # The sheet's height animates between detents; wait for the browser
        # detent to finish growing before measuring it.
        page.wait_for_function(
            "() => document.querySelector('conversation-sidebar').getBoundingClientRect().height / innerHeight > 0.85"
        )
        section_ratio = page.evaluate(
            """() => {
            const s = document.querySelector('conversation-sidebar');
            return s.getBoundingClientRect().height / innerHeight;
        }"""
        )
        assert 0.85 <= section_ratio <= 0.97, f"section detent height ratio {section_ratio:.3f} outside 85-97%"
        assert page.evaluate("() => document.querySelector('conversation-sidebar .deck-back-btn') !== null")
        assert page.evaluate("() => document.querySelector('conversation-sidebar .mobile-deck') === null")

        # ← Deck returns to the thumb deck without closing the sheet.
        page.click("conversation-sidebar .deck-back-btn")
        page.wait_for_function(
            "() => { const s = document.querySelector('conversation-sidebar');"
            " return s.hasAttribute('mobile-open') && !s.hasAttribute('mobile-detent'); }"
        )
        assert page.evaluate("() => document.querySelector('conversation-sidebar .mobile-deck') !== null")

        # Selecting a conversation closes the sheet.
        page.evaluate(
            """() => {
            const pill = [...document.querySelectorAll('conversation-sidebar .deck-workspace .deck-pill')]
                .find((b) => b.textContent.trim() === 'Chats');
            pill.click();
        }"""
        )
        page.wait_for_selector("conversation-sidebar conversation-list .conv-item")
        page.evaluate(
            """() => {
            const row = [...document.querySelectorAll('conversation-sidebar conversation-list .conv-item')]
                .find((el) => el.textContent.includes('Two detent sheet'));
            row.click();
        }"""
        )
        page.wait_for_function("() => !document.querySelector('conversation-sidebar').hasAttribute('mobile-open')")


def test_browser_mobile_composer_trigger_status_dot(built_static, chromium, config):
    """#2609: the trigger's status dot lights for the three unread sources
    (notifications, canvas updates, context warn/full) and stays dark when
    none is live."""
    conv_id = seed_conversation(config, "Status dot")
    with browser_scenario(built_static, chromium, config, viewport=MOBILE_VIEWPORT) as scenario:
        page = scenario.page
        _goto_chat(page, scenario, conv_id)

        assert page.evaluate("() => document.querySelector('.conversation-actions-dot') === null")

        # Unread notifications light the dot.
        page.evaluate(
            "() => window.dispatchEvent(new CustomEvent('notification-created', {detail: {unread_count: 1}}))"
        )
        page.wait_for_selector("chat-input .conversation-actions-dot")

        # Reading them all clears it.
        page.evaluate("() => window.dispatchEvent(new CustomEvent('notification-read', {detail: {unread_count: 0}}))")
        page.wait_for_function("() => document.querySelector('.conversation-actions-dot') === null")

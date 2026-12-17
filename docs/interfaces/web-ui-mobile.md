# Web UI on Mobile

Conventions for mobile-friendly Web UI components (`< 640px` and coarse-pointer devices):

- **Tap targets**: interactive controls must be at least `44x44px` on mobile.
- **Hover-only controls**: never hide essential actions behind `:hover` alone; keep them visible or accessible on touch devices (`@media (hover: none)`).
- **Popover portals**: render popovers and menus outside `overflow: hidden` or transformed ancestors so they do not clip on small screens.
- **Visual viewport**: listen to `window.visualViewport` resize events so the chat input stays above the on-screen keyboard.
- **Autofocus**: `lib/chat-focus.js` disables automatic composer focus on coarse-pointer devices (`matchMedia('(pointer: coarse)')`) so the keyboard does not pop up unexpectedly.

## How it works

Mobile conventions target viewports `< 640px` and coarse pointers: touch-friendly targets, viewport-safe floating panels anchored to their triggers, and layouts that degrade to single-column stacks. The rules below apply to every component that ships in the Web UI.

## Configuration

No bespoke config; the mobile UI rides the `http` group — see [Configuration — http & terminal](../setup/config.md#http--terminal).

## See also

- [Web UI](web-ui.md)
- [Web UI Design](web-ui-design.md)
- Tests: [`tests/test_web_browser_scenarios.py`](../../tests/test_web_browser_scenarios.py)

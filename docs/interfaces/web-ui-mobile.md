# Web UI on Mobile

Conventions for mobile-friendly Web UI components (`< 640px` and coarse-pointer devices):

- **Tap targets**: interactive controls must be at least `44x44px` on mobile.
- **Hover-only controls**: never hide essential actions behind `:hover` alone; keep them visible or accessible on touch devices (`@media (hover: none)`).
- **Popover portals**: render popovers and menus outside `overflow: hidden` or transformed ancestors so they do not clip on small screens.
- **Visual viewport**: listen to `window.visualViewport` resize events so the chat input stays above the on-screen keyboard.
- **Autofocus**: `lib/chat-focus.js` disables automatic composer focus on coarse-pointer devices (`matchMedia('(pointer: coarse)')`) so the keyboard does not pop up unexpectedly.

## How it works

Mobile conventions target viewports `< 640px` and coarse pointers: touch-friendly targets, viewport-safe floating panels anchored to their triggers, and layouts that degrade to single-column stacks. The rules below apply to every component that ships in the Web UI.

## Two-detent navigation sheet (#2609)

On phone-width viewports the composer's lower-left trigger (`.conversation-actions-btn` in
`chat-input.js`) is the single entry point to navigation. It dispatches a bubbling
`open-mobile-menu` event that `app.js` resolves to `conversation-sidebar.openMobile()`, opening
the sidebar as a bottom sheet with two detents:

- **Detent 1 — thumb deck** (`_mobileDetent === 'deck'`, ~58% of the visual viewport): a header of
  utility buttons, a 3×2 workspace grid (Chats, Vault, Files, Schedules, Calendar, Tags) replacing
  the native section `<select>`, a 4×2 conversation tile grid, and a thumb-nearest `.dock-footer`
  carrying the `<host-gauges>` bars row plus `Model` and `Context %` pills. It fits without
  scrolling.
- **Detent 2 — browser** (`_mobileDetent === 'section'`, ~92%): a `← Deck` header over the selected
  section or the `System & MCP` pane, carrying the same shared utility controls as the deck header
  (System, notifications, theme, Agent Config, close, #2650). Selecting a conversation, opening a
  Vault or File tab, or following a notification closes the sheet; every opening resets to the deck.

The section components stay mounted in both detents (only their `display` toggles), so their
listeners and deep-link hooks remain single-instance. The detent is reflected as a
`mobile-detent` attribute for `styles/mobile.css` to pick the sheet height. `<host-gauges>` takes
an `active` flag so only the visible strip polls `/api/host` — the desktop `chat-controls` copy
goes inactive at phone widths while the deck footer's copy owns the request. At `>= 640px` the
sidebar and its sections behave exactly as before; the deck markup never mounts.

## Full-screen notification sheet (#2645)

The bell-anchored notification popup does not fit narrow viewports: beside the
bell in the mobile deck it overflows the top edge and fights the sheet behind
it. At `<= 639px` the panel drops the anchored-popup layout entirely —
`notification-inbox.js` tracks the breakpoint with `matchMedia` (same pattern
as the sidebar's `_isMobileViewport`), clears the inline anchor styles, and
`styles/notification-inbox.css` lays the panel out full-viewport
(`left/right/top/bottom: 0`, no radius or border). Because the sheet covers
everything, the header grows a close (×) button (shared `.dc-overlay-close-x`
primitive) — the outside-click-to-close rule has nowhere outside to land.
Desktop (`>= 640px`) keeps the bell-anchored popup unchanged.

## Refined deck surfaces (#2648)

The first detent's controls render as the design's flat cards, not Pico's default buttons:
`.deck-pill`/`.deck-tile` in `styles/mobile.css` take `--pico-card-background-color` with a `1px`
`--pico-muted-border-color` border and `4px` radius, with `color: inherit` text (Pico re-scopes
`--pico-color` inside buttons) and a `--pico-primary-focus` hover/pressed tint. The Stop tile keeps
its `--pico-del-color` text; the Sub tile is always present — `Sub (0)` carries a `deck-tile-dim`
modifier and `disabled`, `Sub (n)` above zero fires `toggle-subagent-panel` as before.

The deck footer's `<host-gauges>` mounts the `bars` variant (`.bars=${true}`): three horizontal
percentage bars — CPU, RAM, DISK — with whole-percent values whose fill width tracks the value,
over `cpu_percent`, `memory.used_percent`, and `disk_root.used_percent`. The band thresholds
(warn ≥75, danger ≥90) and the hover/aria detail text are unchanged, and a missing CPU delta
renders `—` with an empty fill. The default six-reading render stays the desktop `chat-controls`
form; `styles/host-gauges.css` hides only that strip (`chat-controls host-gauges`) below `639px`,
so the deck footer's bars remain visible. `.dock-footer` lays out in two rows: the gauges bar
across the full width, then the Model and Context % pills.

## Full-screen model picker sheet and 100%-width canvas (#2610, #2649)

The sheet's `transform` makes it the containing block for its fixed descendants, so
`<picker-popup>` portals its open panel into a body-level `.picker-popup-mount` div — the
same portal pattern the context inspector and subagent panel use — and `position: fixed`
resolves against the viewport instead of the sheet's box (#2649; #2610's in-sheet escape
was the first attempt). At `<= 639px` the panel is a full-screen sheet: `top: 0` with
`max-height: var(--vh, 100dvh)` (app.js tracks the visual viewport, so the sheet also fits
above the soft keyboard) and `z-index: 201`, above the sheet's 200. Its header row carries
the cancel affordance — the picker's title plus a close-X (`dc-overlay-close-x`) that
dismisses without picking — and is hidden on desktop, where Escape, an outside click, and
re-tapping the trigger already dismiss. Desktop (`>= 640px`) picker sizing is unchanged.

With the hamburger retired there is no top-left button to avoid, so `#canvas-main` spans the
full viewport width on mobile (`width: 100%; max-width: 100vw`, collapsed state included — the
transform, not a narrower box, slides it off-screen). The `.canvas-header-mobile` row
(`Tabs (N) ▼` + `×`) is the column's only chrome. Desktop canvas sizing is unchanged.

## Configuration

No bespoke config; the mobile UI rides the `http` group — see [Configuration — http & terminal](../setup/config.md#http--terminal).

## See also

- [Web UI](web-ui.md)
- [Web UI Design](web-ui-design.md)
- Tests: [`tests/test_web_browser_scenarios.py`](../../tests/test_web_browser_scenarios.py)

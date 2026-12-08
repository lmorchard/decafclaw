# Web UI Design System

Shared visual-layer vocabulary for the DecafClaw web UI. See [Web UI](web-ui.md) for component layout and [Web UI Mobile](web-ui-mobile.md) for responsive rules.

The web UI loads [Pico v2](https://picocss.com/) (`src/decafclaw/web/static/vendor/bundle/pico.min.css`) as its base layer and layers custom rules on top.

## Pico-in-context

### Stable variables

- `--pico-muted-color` — secondary/dim text
- `--pico-color` — document text color
- `--pico-primary` — brand primary (accent hovers, active states)
- `--pico-muted-border-color` — neutral 1px borders
- `--pico-card-background-color`, `--pico-form-element-background-color` — non-aliased surface backgrounds
- `--pico-code-background-color`, `--pico-mark-background-color` — subtle inline backgrounds
- `--pico-del-color`, `--pico-ins-color` — destructive / affirmative semantic colors

### Variables Pico re-scopes inside `<button>`

Pico v2 re-aliases `--pico-color` → `--pico-primary-inverse` (white) and `--pico-background-color` → `--pico-primary-background` (brand blue) inside `<button>` and `[role="button"]`. Use `color: inherit` or non-aliased variables (`--pico-card-background-color`, `--pico-form-element-background-color`) when you want document text/surface colors inside a button.

### `--pico-secondary-background` is a TEXT color

Resolves to `#525f7a` in both themes (button text color). Never use it for a panel or strip background; use `--pico-card-background-color` or `--pico-form-element-background-color`.

## Color palettes & theming

The theme uses two attributes on `<html>`, managed by `lib/theme.js` (`THEMES` registry, persisted in `localStorage["decafclaw-theme"]`):
- `data-theme` = `light` | `dark` | *(absent = system)*
- `data-palette` = `dracula` | `solarized-light` | *(absent = stock Pico)*

Palettes are the **only sanctioned place** to set `--pico-primary-background` and `--pico-primary-inverse` (scoped to `:root[data-palette="..."]`). To add a palette: create `styles/palettes/<name>.css`, `@import` it in `style.css` after `variables.css`, and register it in `THEMES` (`lib/theme.js`).

## Component primitives

Defined in `src/decafclaw/web/static/styles/primitives.css` (imported second in `style.css`, right after `variables.css`):

### `.dc-floating-btn`

![Light theme](../assets/web-ui/floating-btn-light.png) ![Dark theme](../assets/web-ui/floating-btn-dark.png)

Border + 6px radius + drop shadow + 44px tap-target floor. Used for floating controls (hamburger, canvas resummon pill, scroll-to-bottom pill, canvas mobile disclosure, mobile `⋮` toggle). Do not redeclare `border`, `border-radius`, `box-shadow`, `min-width`, or `min-height`.

### `.dc-overlay-header`

![Light theme](../assets/web-ui/overlay-header-light.png) ![Dark theme](../assets/web-ui/overlay-header-dark.png)

Mobile-only (`@media (max-width: 639px)`) flex header row (57px min-height, bottom border, `0.4rem 0.75rem` padding) for mobile overlay panels (`conversation-sidebar`, `canvas-panel`).

### `.dc-overlay-close-x`

![Light theme](../assets/web-ui/overlay-close-x-light.png) ![Dark theme](../assets/web-ui/overlay-close-x-dark.png)

Close-X button (`button.dc-overlay-close-x`) on mobile overlay headers (`1.5rem`, muted → `--pico-color` hover, no border/bg).

### `.dc-icon-btn`

![Light theme](../assets/web-ui/icon-btn-light.png) ![Dark theme](../assets/web-ui/icon-btn-dark.png)

Borderless, transparent-bg, muted-color icon button (`button.dc-icon-btn, a.dc-icon-btn`). Quiet flavor hovers to `--pico-color`; accent flavor overrides hover to `--pico-primary`. Do not redeclare `background`, `border`, `color`, `padding`, `margin`, `line-height`, or `cursor` unless documented as a deliberate exception (e.g. `conversation-sidebar button.collapse-btn`). **Tag-qualify all per-component overrides** (`button.foo`, `a.foo`) so specificity ties the primitive (0,1,1) and wins by source order.

*(Per-component toggle/toolbar/opacity-hover buttons — `.theme-btn`, `.wiki-editor-toolbar-btn`, `.conv-archive`, `.archived-toggle`, `.copy-btn`, `.attach-btn`, `.stop-btn` — stay per-component.)*

## Cascade rules of engagement

1. **Tag-qualify custom button rules** (`button.foo`, not `.foo`) to tie Pico's `button:not(...)` and `.dc-icon-btn` specificity (0,1,1).
2. **`box-sizing: border-box` on tap-target floors** so borders/padding don't inflate 44px/57px minimums.
3. **Explicit `display:` inside `@media` blocks** for mobile-only elements hidden on desktop (`display: none` outside the query).
4. **Load order in `style.css`:** `variables.css` → `primitives.css` → component stylesheets.
5. **Never use `--pico-secondary-background` as a panel background.**
6. **Inside `<button>`, `--pico-color` and `--pico-background-color` are re-scoped** (use `color: inherit` or non-aliased vars).
7. **Scope panel input selectors with child combinators** (`.sched-md label > input[type="text"]`, not `.sched-md input[type="text"]`) so panel styles don't capture nested shared components like `<chip-list>`.

## Lit rendering traps

**Never bind `.value` on a `<select>` whose `<option>`s come from a nested template expression.** `lit-html` commits `.value` before the child `<option>`s exist, resetting selection to the first option. Use `?selected=${m === current}` on each `<option>` instead.

## Token vocabulary

| Token | Value | Used by |
|---|---|---|
| Tap-target floor | 44px | `.dc-floating-btn`, mobile button `min-height` |
| Floating-btn radius | 6px | `.dc-floating-btn` |
| Drop shadow | `0 2px 8px rgba(0,0,0,0.25)` | `.dc-floating-btn` |
| Overlay-header min-height | 57px | `.dc-overlay-header` |
| Overlay-header padding | `0.4rem 0.75rem` | `.dc-overlay-header` |
| Close-X font-size / padding | `1.5rem` / `0.4rem 0.6rem` | `.dc-overlay-close-x` |
| Icon-btn padding (default) | `0.25rem 0.5rem` | `.dc-icon-btn` |

## See also

- [Web UI](web-ui.md)
- [Web UI Mobile](web-ui-mobile.md)
- `src/decafclaw/web/static/styles/primitives.css`

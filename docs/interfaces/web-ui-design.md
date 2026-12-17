# Web UI Design System

The Web UI uses Pico CSS v2 (`static/vendor/pico.min.css`) layered with shared primitives (`static/styles/primitives.css`) and theme palettes (`static/styles/palettes/`).

## How it works

The UI layers Pico CSS v2 underneath shared primitives (`primitives.css`) and per-component styles, with a two-axis theme system (`data-theme` × `data-palette`) managed by `lib/theme.js`. The cascade rules below keep component styles from fighting the framework or each other.

## Cascade and specificity rules

1. **Tag-qualify custom button classes**: use `button.foo`, because `.foo` alone loses to Pico's `button:not(...)` specificity.
2. **Avoid Pico button variable leakage**: Pico v2 re-scopes `--pico-color` and `--pico-background-color` inside buttons. Use `color: inherit` or `--pico-card-background-color`.
3. **`--pico-secondary-background` is a text color**, not a panel background.
4. **Scope panel selectors**: use direct-child selectors such as `.sched-md label > input[type="text"]` so panel styles do not bleed into nested components.

## Shared primitives (`primitives.css`)

Reuse shared primitives before adding component-specific borders, radii, shadows, or hover rules:
- `.dc-floating-btn`
- `.dc-overlay-header`
- `.dc-overlay-close-x`
- `.dc-icon-btn`

## Themes (`lib/theme.js`)

Themes have two axes: `data-theme` (`light` / `dark`) and `data-palette` (`default`, `solarized`, `dracula`, etc.). Only palette stylesheets may set `--pico-primary-background` and `--pico-primary-inverse` under `[data-palette]`.

## Configuration

No server config; theme and palette are client-side state. The Web UI itself rides the `http` and `terminal` groups — see [Configuration — http & terminal](../setup/config.md#http--terminal).

## See also

- [Web UI](web-ui.md)
- [Mobile UI](web-ui-mobile.md)
- Tests: [`tests/test_web_static_module_graph.py`](../../tests/test_web_static_module_graph.py)

# Web UI — Mobile Conventions

The web UI uses `<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">` (pinch-zoom disabled), so horizontal overflow or obscured controls are hard bugs on mobile screens.

## Breakpoint & tap targets

- Single mobile breakpoint: `@media (max-width: 639px)` in `src/decafclaw/web/static/styles/mobile.css`.
- `mobile.css` enforces `min-height: 44px` on `button, [role="button"]`. Icon-only buttons without natural width must also set `min-width: 44px`. Any smaller exception (inline chips, code-block copy buttons, breadcrumbs) must carry a one-line comment explaining why in `mobile.css`.

## No hover-only affordances

Touch devices don't fire `:hover`. Any action revealed on `:hover` on desktop (copy buttons, row archive/menu triggers) must have a mobile override in `mobile.css` or live behind an explicit menu.

## No `position: fixed` inside transformed ancestors

An ancestor with `transform`, `perspective`, or `filter` (such as the sliding mobile sidebar) traps `position: fixed` descendants. Popovers/panels triggered from inside the sidebar must **portal to `document.body`** using a mount div and Lit's standalone `render(...)` (`notification-inbox.js`, `context-inspector.js`, `subagent-panel.js`, `modified-files-panel.js`). Use arrow wrappers (`@click=${() => this.#method()}`) on portaled templates because standalone `render` does not bind `this` automatically (or pass `{ host: this }`).

## Constrain wide content at the source

Always give `<pre>`, wide tables, shell commands, and URLs intrinsic wrapping or scrolling (`white-space: pre-wrap; word-break: break-all` or `overflow-x: auto; max-width: 100%`) instead of relying on ancestor `overflow: hidden`.

## Viewport & soft-keyboard handling

- **Height:** `100vh` and `dvh` do not reliably shrink when the mobile soft keyboard opens. `app.js`'s `setupVisualViewportTracking()` writes `window.visualViewport.height` to `--vh`. Full-height surfaces must use `var(--vh, 100vh)`.
- **No auto-focus on touch devices:** `static/lib/chat-focus.js` skips automatic composer focus when `matchMedia('(pointer: coarse)')` matches (covers landscape phones wider than 639px) so the soft keyboard doesn't cover the transcript on switch or turn end.

## Mobile surfaces

- **Canvas panel:** Full-screen fixed overlay (`z-index: 100`), mutually exclusive with the vault wiki overlay (most-recent-open wins). Tab strip becomes a vertical `"Tabs (N) ▼"` overlay with 44px rows/close buttons.
- **Conversation controls:** `<chat-controls>` hides at `≤639px`; Attach file, Context, Canvas, Subagents, Files modified, Terminal, Visor, Side question, and Model/Mode selectors move into the `⋮` `.conversation-actions-btn` menu above the composer.
- **Composer:** The primary action merges Send (`➤`) and Stop (`■`): when busy, it stops only when `_hasText` is false and no attachments are pending; with text or attachments it sends and steers the active turn. `Escape` or the `⋮` menu's Stop item always cancels.

## Pre-merge checklist

- Every new interactive control has a 44×44 tap area on mobile (or a documented exception in `mobile.css`).
- Every hover-revealed action has a touch-accessible equivalent.
- Sidebar popovers portal to `document.body`.
- Wide blocks (`<pre>`, tables, URLs) wrap or scroll internally.
- Full-height containers use `var(--vh, 100vh)`.

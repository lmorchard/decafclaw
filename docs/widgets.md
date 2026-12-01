# Widgets

Tools can return rich UI widgets alongside their text output. The web UI
renders the widget inline inside the tool-result message; Mattermost keeps
rendering the text as before.

Phase 1 ships a single bundled widget, `data_table`, plus the plumbing
for tools and admins to add more.

## Quick tour

A tool opts into rich rendering by attaching a `WidgetRequest` to its
`ToolResult`:

```python
from decafclaw.media import ToolResult, WidgetRequest

async def my_tool(ctx, query: str):
    rows = [{"page": "Alpha", "score": 0.91}, {"page": "Beta", "score": 0.60}]
    return ToolResult(
        text="Found 2 matches",               # LLM / Mattermost / terminal still see this
        display_short_text="2 matches",
        widget=WidgetRequest(
            widget_type="data_table",
            data={
                "caption": f'results for "{query}"',
                "columns": [
                    {"key": "page",  "label": "Page"},
                    {"key": "score", "label": "Score"},
                ],
                "rows": rows,
            },
        ),
    )
```

The `text` field is the contract with the LLM and the non-web channels.
The `widget` field is purely display — never visible to the model, the
reflection judge, or any non-web transport.

Before the widget reaches the browser, the registry validates its
payload against the widget's `data_schema`. On validation failure the
widget is stripped (warning logged), and the tool result still renders
normally as text.

## Bundled widgets

Phase 1:

- **`data_table`** — sortable columns, scrollable overflow, optional
  caption. Data shape: `{columns: [{key, label}], rows: [{...}], caption?}`.

Phase 2:

- **`multiple_choice`** — radio/checkbox prompt; `accepts_input: true`. Data shape: `{prompt, options, allow_multiple?}`.

Phase 3:

- **`markdown_document`** — rendered markdown; inline (collapsed) + canvas modes. Data shape: `{content: string}`.

Phase 4:

- **`code_block`** — syntax-highlighted code; inline (collapsed) + canvas modes. Data shape: `{code: string, language?, filename?}`. See [Phase 4](#phase-4--code_block-and-canvas-tabs).

Post-Phase 4 (#358 part B):

- **`iframe_sandbox`** — agent-authored HTML/CSS/JS rendered in a CSP-locked sandboxed iframe; inline + canvas modes. Data shape (input): `{body: string, title?: string}`. See [iframe_sandbox](#iframe_sandbox-widget).
- **`map`** — interactive geographic map (Leaflet + OSM tiles). Trusted first-party widget: the agent supplies structured data only; the tile source is server config (`config.widgets.map`), injected server-side. Data shape (input): `{markers: [{lat, lng, label?, popup?}], center?: {lat, lng}, zoom?, title?}`. See [map](#map-widget).
- **`web_frame`** — approved local or homelab companion web application (Marimo notebooks, Television artifacts) rendered inside an iframe in canvas mode. Supports scripts, forms, and WebSocket connections with server-side origin allowlisting. Data shape (input): `{url: string, title?: string}`. See [web_frame](#web_frame-widget).

Post-#414:

- **`progress_tracker`** — quiet multi-step status list; inline, canvas, and sticky modes. Display-only, snapshot-rendered (each update replaces the full step list). Data shape: `{steps: [{label, status, note?}], title?, summary?}` where `status ∈ pending | in_progress | done | failed | skipped`. Auto-emitted into the sticky slot by the checklist tools and the project skill; can also be pinned manually via `widget_pin_sticky`. See [progress_tracker](#progress_tracker-widget).

Post-#1625:

- **`web_fetch_result`** — compact HTTP fetch outcome card; inline mode. Shows HTTP status code + reason phrase with tone coloring, page title (for HTML), target/redirect URLs, content type, formatted byte size, and duration. Emitted automatically by `web_fetch`. The raw body is deliberately excluded from the widget payload to prevent source dumps; it remains accessible via the tool row's raw result disclosure. See [web_fetch_result](#web_fetch_result-widget).

Post-#1638:

- **`diff_view`** — unified or side-by-side diff between two text blobs; inline + canvas modes. Data shape: `{before: string, after: string, filename?, language?, view?: "unified" | "split"}`. Inline collapses unchanged runs to three lines of context around each change and caps the preview at 500 rows; canvas renders every row in a scroll container. Emitted by `workspace_edit`, `workspace_diff`, and the admin file-editing tools.

## Adding a new widget

Widgets are extensible by admins without changing DecafClaw's core. Each
widget lives in its own directory with two files:

```
my_widget/
  widget.json   # descriptor
  widget.js     # Lit component registering <dc-widget-my-widget>
```

### Directory locations (scanned at startup, in order)

1. **Bundled** — `src/decafclaw/web/static/widgets/` (shipped with the app)
2. **Admin** — `data/{agent_id}/widgets/` (outside the agent's write path)

Admin widgets override bundled widgets with the same `name`.

Note: there is **no workspace-tier catalog** (`workspace/widgets/`) yet.
Agent-writable widget JS would be a privilege-escalation surface; that
capability is tracked separately in #358.

### `widget.json`

```json
{
  "name": "my_widget",
  "description": "Short summary of what the widget shows.",
  "modes": ["inline"],
  "accepts_input": false,
  "agent_createable": true,
  "data_schema": {
    "type": "object",
    "required": ["value"],
    "properties": {
      "value": { "type": "string" }
    }
  }
}
```

`data_schema` is a JSON Schema fragment. The registry validates each
tool's `WidgetRequest.data` against it before sending to the frontend.

`agent_createable` (default `true`) gates whether the agent-facing
`canvas_new_tab` tool may create this widget type — `canvas.new_tab()`
rejects the call when it's `false` unless the caller opts out with
`enforce_agent_createable=False` (trusted, human-only entry points: the
`/terminal` command handler, the "Open in Canvas" HTTP endpoint). The
terminal widget is the only one that sets it `false` today — see
[docs/web-terminal.md](web-terminal.md#security-model) — because it has no
server-side effect when created through the agent path (no PTY spawns) and
would otherwise leave a dead `[session ended]` tab.

### `widget.js`

A Lit component. The registered element name is always
`dc-widget-<name>` with underscores in `<name>` converted to hyphens.

```js
import { LitElement, html } from 'lit';

export class MyWidget extends LitElement {
  static properties = {
    data: { type: Object },
  };

  createRenderRoot() { return this; }  // light DOM so app CSS applies

  render() {
    return html`<div class="my-widget">${this.data?.value}</div>`;
  }
}

customElements.define('dc-widget-my-widget', MyWidget);
```

The browser dynamic-imports this module the first time the widget is
needed. Use bare specifiers like `'lit'` — they resolve through the
existing importmap.

The browser loads descriptors through the generated `GET /api/widgets`
contract. Descriptor names and `js_url` values remain typed through the
catalog and widget host; `data_schema` remains arbitrary JSON because each
widget owns its schema. The host imports the contract-provided `js_url`, so
admin and bundled widget asset delivery keeps its existing cache-busted URL.

## Input widgets (Phase 2)

Some widgets collect structured input from the user. They pause the
agent turn until the user submits, then resume with the selection
injected as a synthetic user message so the next LLM iteration sees
the answer.

To mark a widget as interactive, set `"accepts_input": true` in its
`widget.json`. Tools that emit an input widget MUST also set
`end_turn=True` on the `ToolResult`.

### Asking the user — `ask_user_multiple_choice` vs `ask_user_text`

Two core tools wrap the input-widget infrastructure. Both pause the
turn until the user submits and only work in the web UI.

**`ask_user_multiple_choice(prompt, options, allow_multiple=False)`** —
pick one (or several) from a fixed list. Renders the `multiple_choice`
widget. Inject string: `"User selected: <label>"`.

```python
await ask_user_multiple_choice(
    prompt="Which deploy target?",
    options=["production", "staging", "dev"],
    allow_multiple=False,  # radios; set True for checkboxes
)
```

**`ask_user_text(prompt, fields=None, submit_label="Submit")`** —
free-form text answer. Single-field by default (`fields` omitted), or
pass `fields=[...]` for a small multi-field form. Renders the
`text_input` widget. Inject string: bare value for a single field,
JSON object for multi-field.

```python
# Single-field common case (keyed 'value'):
await ask_user_text(prompt="What name would you like?")
# → "User responded: Hello"

# Multi-field form:
await ask_user_text(
    prompt="Contact info?",
    fields=[
        {"key": "name", "label": "Name"},
        {"key": "email", "label": "Email", "required": False},
        {"key": "bio", "label": "Bio", "multiline": True, "max_length": 500},
    ],
    submit_label="Send",
)
# → 'User responded: {"name": "Les", "email": "x@y", "bio": "..."}'
```

Per-field options on the dict form: `placeholder`, `default`,
`multiline` (renders a `<textarea>`), `required` (default `true`),
`max_length` (HTML `maxlength` attribute). Bare-string fields get
title-cased labels (`"email_address"` → `"Email Address"`). Keys must
be unique. Enter submits only when there's exactly one non-multiline
field; otherwise Enter won't submit and the user must click the button
(or use Cmd/Ctrl+Enter). Inside a multiline field, plain Enter inserts
a newline as usual.

### Building your own input widget

Tool-side:

```python
from decafclaw.media import ToolResult, WidgetRequest

def on_response(data: dict) -> str:
    # data is {selected: ...} (or whatever the widget sends)
    return f"The user answered: {data['selected']}"

async def my_input_tool(ctx, ...):
    return ToolResult(
        text="[awaiting user response]",
        widget=WidgetRequest(
            widget_type="my_prompt",
            data={"prompt": "pick one", "options": [...]},
            on_response=on_response,
        ),
        end_turn=True,  # REQUIRED for input widgets
    )
```

Widget-side, the Lit component gets three props:

- `data` — the widget's data payload.
- `submitted` — `true` once the user has submitted (live or reloaded).
- `response` — the response payload after submit; seed your UI to show
  the selection.

When the user submits, dispatch a `widget-response` CustomEvent that
bubbles past `dc-widget-host`:

```js
this.dispatchEvent(new CustomEvent('widget-response', {
  detail: { selected: chosenValue },
  bubbles: true,
  composed: true,
}));
```

The response payload (whatever goes in `detail`) reaches the tool's
`on_response` callback as its single argument. The callback's return
string is what gets injected as the synthetic user message.

### Restart recovery

Pending input widgets survive server restart. If the server dies
between the user seeing the widget and submitting it, the next
startup scan picks up the pending confirmation from the archive. When
the user submits after restart, the in-memory `on_response` callback
is gone, so a default handler injects `"User responded with: <data>"`
as the user message so the loop stays coherent.

Input widgets ride on the existing confirmation infra in
`src/decafclaw/confirmations.py`: a pause is a `WIDGET_RESPONSE`-typed
confirmation request + response in the JSONL archive.

## Dev workflow

`make dev` watches the bundled widgets directory for `.json` / `.js`
edits and restarts the backend so the new descriptor is picked up. Then
reload the browser — the cache-busting query param
(`?v={mtime}`) ensures the fresh `widget.js` is fetched.

Admin-tier widgets under `data/{agent_id}/widgets/` are not auto-watched
— edit or add one and restart `make dev` manually.

## Phase 3 — Canvas panel and `markdown_document`

Phase 3 ships the canvas panel UI surface and the first canvas-aware
widget, `markdown_document`. See [Canvas panel](web-ui.md#canvas-panel)
for the full UI description.

### The `target` / mode contract

A widget descriptor's `modes` field enumerates the rendering contexts it
supports: `"inline"` (inside a tool-result message bubble) and/or
`"canvas"` (in the detached canvas panel). The host (`<dc-widget-host>`)
sets `el.mode = 'inline'` or `'canvas'` on the mounted widget element.
Widgets inspect `this.mode` and render accordingly — e.g. truncated vs
full layout.

### `markdown_document` widget

Bundled at `src/decafclaw/web/static/widgets/markdown_document/`.
Supports both `"inline"` and `"canvas"` modes.

**Inline mode:** content collapsed via `max-height: 8rem` with a fade
gradient at the bottom. Two buttons appear below the fade:

- **Expand** — toggles full inline render (removes `max-height` cap).
- **Open in Canvas** — POSTs to `/api/canvas/{conv_id}/new_tab` to push
  the widget into a new canvas tab. The panel opens on the right side of
  the layout. Canvas-aware bundled widgets use the generated request contract
  for this operation while preserving each widget's heterogeneous payload.

**Canvas mode:** full content rendered with no truncation. Scroll
position is preserved across `canvas_update` events (clamped to current
scrollable extent so it doesn't leave the viewport).

**Data shape:** `{ content: string }` (raw markdown string).

## Phase 4 — `code_block` and canvas tabs

Phase 4 surfaces the tab-aware data model from Phase 3 as actual tab UI,
adds the `code_block` widget with syntax highlighting via highlight.js,
and adds explicit tab-ID addressing to the canvas tools API.

### `code_block` widget

Bundled at `src/decafclaw/web/static/widgets/code_block/`.
Supports both `"inline"` and `"canvas"` modes.

**Inline mode:** code collapsed via `max-height: 12rem` with a fade
gradient. Two-button footer (always visible): **Expand** / **Collapse**
+ **Open in Canvas**. Open in Canvas POSTs to
`/api/canvas/{conv_id}/new_tab` with `{widget_type: "code_block", data,
label}` (label: filename → `"{language} snippet"` → `"Code"`).

**Canvas mode:** full code rendered, no truncation. Scroll position
preserved across `canvas_update` events.

**Data shape:** `{code: string, language?, filename?}`.

### highlight.js integration

hljs is bundled at `vendor/bundle/highlight.js` (~20 common languages:
Python, JS/TS, JSON, YAML, TOML, Markdown, Bash, Dockerfile, HTML/XML,
CSS/SCSS, SQL, Go, Rust, Ruby, Java, Kotlin, C/C++, plaintext). Two
themes — `atom-one-dark` and `atom-one-light` — are scoped under
`:root[data-theme="dark"]` / `:root[data-theme="light"]` so they follow
the app's theme toggle.

The same hljs highlighting applies to existing chat fenced code blocks
(via `assistant-message.js`) — not just the `code_block` widget.

### Canvas tools (always-loaded)

Five canvas tools are always-loaded so the agent can drive the panel
without activating a skill. Tab IDs (`canvas_1`, `canvas_2`, …) are
returned by `canvas_new_tab` and required as arguments by the mutating
tools — the implicit active-tab model from Phase 3 is gone. See
[Context Composer](context-composer.md#canvas-tools) for descriptions.

- `canvas_new_tab(widget_type, data, label?, artifact_id?, background?)` —
  append a new tab; return `tab_id` in `ToolResult.data["tab_id"]`.
  Foreground (default) selects it and reveals the panel. `background=true`
  keeps the current selection and a dismissed panel dismissed; an empty
  canvas selects the new tab but stays hidden until opened.
  A `markdown_document` tab also gets a durable `artifact_id` (see below).
  Passing `artifact_id` (and no `widget_type`/`data`) reopens that artifact
  in a fresh tab.
- `canvas_update(tab_id, data)` — replace data on the identified tab
  (errors if `tab_id` not found).
- `canvas_close_tab(tab_id)` — remove the identified tab; activate left
  neighbor (or right; or clear active if last). Last tab → panel hides.
  For an artifact-backed tab this only hides the view; the content stays.
- `canvas_clear()` — empty all tabs; hide the panel. Artifacts are kept.
- `canvas_read()` — return `{active_tab, tabs: [{id, label,
  widget_type, data, artifact_id?}, ...], artifacts: [{artifact_id,
  widget_type, label}]}` via `ToolResult.data`. The `artifacts` list
  includes content whose tab was closed, so the agent can reopen it. Tabs
  whose artifact no longer resolves are omitted and the text says how many
  were hidden (#2083).

### Durable artifact identity (#1253)

A tab is a *view*. For `markdown_document` the content is stored once in
`artifacts.json` beside `canvas.json`, under an `artifact_id` that survives
closing the tab; the tab carries the id instead of `data`. Reads (`/api/canvas`,
`canvas_read`, the standalone page) hydrate `data` back onto each tab, so
clients and tools see the same shape as before.

- **Close hides, never deletes.** `canvas_close_tab`/`canvas_clear` remove views
  and leave artifacts in place.
- **Delete closes every view (#2083).** `canvas.delete_artifact` (HTTP
  `POST /api/canvas/{conv}/delete_artifact` with `{artifact_id}`; the panel's 🗑
  button for the active artifact tab) removes the content and closes every tab
  that viewed it, emitting one `canvas_update kind=close_tab` per view with the
  same neighbor-selection rule as `canvas_close_tab`. The result names the
  deleted artifact and lists the closed tab ids. An unknown id errors rather
  than reporting a successful delete. Consumers never render a tab whose
  artifact no longer resolves: `canvas.read_canvas_state` keeps the hydrated
  `{}` (so callers can detect it), and `canvas.resolved_canvas_state` (used by
  `canvas_read` and `GET /api/canvas`) drops such tabs and repairs
  `active_tab`. The panel and standalone page render an explicit
  "artifact deleted" message if a stale client view misses the close event.
- **Reopen creates a fresh handle.** `canvas_new_tab(artifact_id=...)` (state op
  `canvas.reopen_artifact`) adds `canvas_N` pointing at the same content. Tab ids
  are never rebound, so a tab-locked URL `/canvas/{conv}/{tab_id}` for the closed
  tab keeps selecting nothing.
- **Live binding.** `canvas_update` on any view writes the shared artifact, so
  every tab viewing it renders the new content.
- **Per-conversation.** The store is that conversation's sidecar; an artifact id
  from another conversation does not resolve (see the no-leak tests).

## `iframe_sandbox` widget

Bundled at `src/decafclaw/web/static/widgets/iframe_sandbox/`. Renders
agent-authored HTML/CSS/JS in a sandboxed iframe with **no network
access**. Use for interactive demos, charts, small visualizations, or
anywhere text alone won't do.

For content that genuinely needs the network — map tiles, remote data,
a charting library from a CDN — `iframe_sandbox` is the wrong tool: the
CSP blocks all of it. Use a purpose-built first-party widget instead
(e.g. [`map`](#map-widget) for geographic maps), which renders trusted
vendored code and can reach the network.

### Trust model

Two layers of defense, applied independently:

**1. iframe `sandbox` attribute** (set by `widget.js`):
`sandbox="allow-scripts"`. Critically NOT `allow-same-origin` — that
combination would defeat the sandbox by letting iframe scripts touch
the parent's storage and origin. Without it, the iframe runs in the
"null" origin: scripts can run, but they cannot reach parent cookies,
localStorage, or same-origin XHR. We also omit `allow-forms`,
`allow-top-navigation`, `allow-popups`, `allow-modals`.

**2. CSP `<meta>` tag** (injected backend-side during normalization):

```
default-src 'none';
style-src 'unsafe-inline';
script-src 'unsafe-inline';
img-src data:;
font-src data:;
```

Blocks all network — no `fetch`, no remote scripts, no remote images
or fonts. Permits inline `<style>` and `<script>` so demos can be
self-contained. Permits data-URI images and fonts so demos can embed
small assets.

The CSP is injected in Python (`widgets.py::_normalize_iframe_sandbox`)
before the wrapped HTML reaches the browser. The frontend just sets
the wrapped string as `iframe.srcdoc`. Even a buggy or malicious
admin/workspace-tier `widget.js` cannot drop the CSP, because by the
time wrapped HTML reaches the iframe the meta is already in the
document.

### Data shape

**Input** (what tools and the agent provide):

- `body` (required, string, max 256 KB) — HTML body content. Inline
  `<style>` and `<script>` allowed.
- `title` (optional, string, max 200 chars) — populates `<title>`;
  HTML-escaped before injection.

**Stored / transmitted** (post-normalization):

- `body`, `title` preserved (so `canvas_read` round-trips meaningfully).
- `html` — server-generated wrapped document with CSP meta + base
  styles + body content. The Lit widget consumes only `html` for the
  iframe's `srcdoc`.

Normalization is idempotent: a stale `html` field in the input is
overwritten by re-wrapping from `body`, so a `canvas_read` →
`canvas_update` round-trip can't compound or replay a poisoned
document.

### Usage

Any tool can emit one:

```python
return ToolResult(
    text="Rendered demo on canvas",
    widget=WidgetRequest(
        widget_type="iframe_sandbox",
        data={
            "body": "<h1>Live demo</h1><script>document.body.style.background='lime'</script>",
            "title": "Lime demo",
        },
        target="canvas",
    ),
)
```

Or the agent can use `canvas_new_tab(widget_type="iframe_sandbox", data={"body": "..."})`
to drop a demo straight into the canvas with no tool plumbing.

### Future: input widgets

`accepts_input: false` for v1. To support widget-response from inside
the iframe, add a `postMessage` handler in `widget.js` that validates
`event.source === iframe.contentWindow` (origin will be `null` for
sandboxed-without-same-origin iframes, so source-equality is the trust
check). Filed as a follow-up if/when needed.

## `map` widget

Bundled at `src/decafclaw/web/static/widgets/map/`. Renders an
interactive geographic map (Leaflet + OpenStreetMap tiles) from
structured data. Inline + canvas modes.

Unlike `iframe_sandbox`, this is a **trusted first-party widget**: the
agent supplies data only — never code — so it renders directly in the
page light DOM (like `data_table`) and is allowed to load map tiles over
the network. The threat model is the same as any other data-driven
widget; there's no agent-authored markup or script to sandbox.

### Trust model — why network access is safe here

`iframe_sandbox` blocks the network because the agent authors the HTML
and JS that runs inside it. The `map` widget runs **only vendored
Leaflet**; the agent's contribution is a validated JSON payload of
coordinates and strings. Tile requests go to a server-configured tile
URL, not an agent-chosen one (see below). So "network access" here means
"Leaflet fetches map tiles from a host the operator configured," not
"agent-controlled code can call out to arbitrary origins."

### Data shape

**Input** (what tools and the agent provide):

- `markers` (array) — each `{lat, lng, label?, popup?}`. `lat`/`lng` are
  range-validated (`-90..90`, `-180..180`). `label` shows as a hover
  tooltip; `popup` shows on click.
- `center` (optional) — `{lat, lng}` to center on.
- `zoom` (optional, int `0..20`).
- `title` (optional, string) — rendered as a header above the map.

View resolution (client-side, in order): explicit `center` + `zoom` →
auto-fit bounds to markers → single-marker default zoom (13) → `center`
alone at zoom 10 → world view (`{0,0}`, zoom 1). All fields are optional;
an empty `{markers: []}` is valid and renders the world view.

**Server-injected** (post-normalization, agent cannot author):

- `tile_url`, `tile_attribution`, `max_zoom` — overwritten by
  `widgets.py::_normalize_map` from `config.widgets.map` (defaults to
  OpenStreetMap's public tiles). Any agent-supplied values are discarded.
  Idempotent, like the iframe_sandbox wrapper.

### Configuration

`config.widgets.map` (`MapWidgetConfig`):

- `tile_url` — XYZ tile template. Default
  `https://tile.openstreetmap.org/{z}/{x}/{y}.png`. Env:
  `WIDGETS_MAP_TILE_URL`.
- `tile_attribution` — attribution HTML. Env: `WIDGETS_MAP_TILE_ATTRIBUTION`.
- `max_zoom` — default `19`.

OSM's public tiles are fine for low-volume personal use; point `tile_url`
at your own tile server (or a keyed provider) for anything heavier.

### Rendering notes

Markers use an inline SVG `L.divIcon` rather than Leaflet's default PNG
marker images — the default icon's asset paths break when Leaflet is
bundled, and the SVG pin sidesteps that entirely. Only `leaflet.css`
(panes, controls, zoom buttons) is served, injected once into the
document head on first map render. Leaflet itself is vendored through the
esbuild + import-map pipeline (`leaflet-entry.js` → `vendor/bundle/leaflet.js`).

Marker `popup`/`label` text is bound as DOM nodes via `textContent`, never
as strings — Leaflet renders string popup/tooltip content as **HTML**, and
this widget runs in the host page's light DOM (not a sandboxed iframe), so
binding strings would let agent-supplied data inject markup/JS. The widget
forces text rendering to keep the "agent supplies data, not code" boundary.

### Usage

```python
return ToolResult(
    text="Showed the route on a map",
    widget=WidgetRequest(
        widget_type="map",
        data={
            "markers": [
                {"lat": 37.81, "lng": -122.48, "label": "Start", "popup": "Golden Gate"},
                {"lat": 37.80, "lng": -122.41, "popup": "Ferry Building"},
            ],
            "title": "SF waypoints",
        },
        target="canvas",
    ),
)
```

Or `canvas_new_tab(widget_type="map", data={"markers": [...]})`.

## `web_frame` widget

Bundled at `src/decafclaw/web/static/widgets/web_frame/`. Renders an approved
local or homelab companion web application (e.g. Marimo notebooks, Television
artifacts) inside an iframe in canvas mode.

Unlike `iframe_sandbox`, which enforces a strict `default-src 'none'` CSP and
runs in a null origin without network access, `web_frame` allows interactive
companion applications that need live HTTP and WebSocket connections (such as
communicating with a running Marimo kernel or a Television artifact server).

### Security and origin allowlist

To protect the user from phishing, clickjacking, or unwanted third-party tracking,
the server-side normalizer (`widgets.py::_normalize_web_frame`) verifies the
requested URL before opening the tab:

1. Scheme must be `http` or `https`.
2. Host is checked against permitted origins:
   - **Localhost / loopback** (`127.0.0.1`, `localhost`, `::1`) is always permitted.
   - **LAN & Tailnet** (when `config.widgets.web_frame.allow_lan_and_tailnet` is true,
     which is the default): RFC1918 private IPs (`10.0.0.0/8`, `172.16.0.0/12`,
     `192.168.0.0/16`), Tailscale CGNAT IPs (`100.64.0.0/10`), and common local
     hostnames (`decafclaw`, `*.local`, `*.lan`, `*.internal`, `*.home.arpa`) are allowed.
   - **Configured origins**: explicit entries in `config.widgets.web_frame.allowed_origins`,
     or configured Television server URLs (`config.television.base_url`).

Any URL not meeting these criteria raises a validation error and rejects tab creation.

### Data shape

**Input**:
- `url` (string, required, max length 2048) — target HTTP or HTTPS URL.
- `title` (string, optional, max length 200) — optional title header.

The titlebar follows the active app theme (`--pico-*` tokens, not a fixed
light background) and carries a reload control that re-navigates the iframe
to its original `url`. The header renders even without a `title` so the
reload control is always reachable.

### Usage

```python
canvas_new_tab(
    widget_type="web_frame",
    data={"url": "http://decafclaw:2718", "title": "Marimo Companion"},
)
```

## `progress_tracker` widget

Bundled at `src/decafclaw/web/static/widgets/progress_tracker/`. A quiet
multi-step status list — shows in-flight progress of a task at a glance.
Display-only, snapshot-rendered: every update replaces the full step list
(no incremental diffing). Supports `inline`, `canvas`, and `sticky` modes,
so it can appear as a normal tool-result widget, live in the canvas panel,
or pinned above the chat input.

### Data shape

- `steps` (array, required) — each `{label, status, note?}`. `status` is
  one of `pending | in_progress | done | failed | skipped`, rendered with a
  distinct glyph (○ / ◐ / ● / ✗ / ⊘ respectively). `note` renders inline
  after the label.
- `title` (optional, string) — header above the step list.
- `summary` (optional, string) — a compact one-line status (e.g.
  `"2/5 · Step 3"`); this is what the sticky slot's collapsed header shows.

### Auto-emit

The widget is rarely constructed directly by the agent — it's mirrored
automatically into the sticky slot by three producers:

- **Checklist tools** (`tools/checklist_tools.py`) — every
  `checklist_create` / `checklist_step_done` / `checklist_abort` call
  mirrors the current checklist state as a `progress_tracker` snapshot;
  the slot clears once every step is done or on abort.
- **Project skill** (`skills/project/tools.py`) — while a project is in the
  `executing` phase, plan-mutating tools mirror the plan's steps as a
  `progress_tracker` snapshot; the slot clears on completion or when the
  project leaves `executing` (e.g. `project_advance` back to planning).
- **Background skill** (`skills/background/tools.py`) — a background job
  started with `pin_sticky=True` streams its live output into the slot: an
  initial in-progress pin, throttled updates as output lines arrive, and a
  final done/failed pin on exit (the slot clears when the job is stopped or
  expires). See [background-wake.md](background-wake.md#pin_sticky-and-progress_parser-parameters).

All three producers are fail-open (a sticky-mirror failure never breaks the
underlying tool call) and use `sticky.py`'s `set_sticky` / `clear_sticky`
directly rather than a `WidgetRequest`/`ToolResult`. It can also be pinned
manually via `widget_pin_sticky(widget_type="progress_tracker", data={...})`
like any other sticky-mode widget — see [Sticky slot](#sticky-slot) below.
Since the sticky slot holds a single widget, these producers and manual
pinning are last-writer-wins: a newer pin replaces whatever currently
occupies the slot, and a producer clearing its own tracker (checklist
completion/abort, project leaving `executing`) clears the slot regardless of
who pinned it.

## `web_fetch_result` widget

Bundled at `src/decafclaw/web/static/widgets/web_fetch_result/`. A compact HTTP
fetch outcome card authored to solve #1625: previously, `web_fetch` attached a
`code_block` widget containing the raw HTML markup, creating significant
visual noise.

The `web_fetch_result` widget displays:
- HTTP status code and reason phrase (e.g. `200 OK`, `301 Moved Permanently`) with semantic tone coloring (green for 2xx, amber for 3xx, red for 4xx/5xx).
- Extracted `<title>` when fetching HTML documents.
- Shortened target URL and explicit redirect target when redirects were followed.
- Metadata line: bare media type, humanized payload size (e.g. `48.2 KB`), and wall-clock duration (`ms`).
- A `truncated` warning badge if the response exceeded the 50 KB body cap.

### Data shape

```json
{
  "status": 200,
  "status_text": "OK",
  "url": "https://example.com/page",
  "final_url": "https://example.com/page",
  "content_type": "text/html",
  "bytes": 48213,
  "elapsed_ms": 320,
  "truncated": false,
  "title": "Example Page Title"
}
```

The response body is intentionally omitted from the widget data. The raw body
is returned in `ToolResult.text` (which the LLM sees) and remains viewable in
the web UI by expanding the tool row's built-in "Show raw result" disclosure.

## Sticky slot

A single-slot, display-only widget surface pinned directly above the
conversation controls — which sit directly above the chat input — unlike
inline widgets (which scroll away with the conversation) or the canvas panel
(a detached, multi-tab workspace), the sticky slot stays put so the user
keeps seeing at-a-glance status while a workflow runs. Web UI only.

A widget opts in by adding `"sticky"` to its `modes` array in `widget.json`
(alongside `"inline"` / `"canvas"`). `markdown_document` and
`progress_tracker` are the two sticky-mode widgets so far.

**Driven by tools**, not `WidgetRequest`/`ToolResult` like other widgets:
`widget_pin_sticky(widget_type, data)` pins a widget, replacing any previous
occupant (single slot); `widget_unpin_sticky()` clears it. Both are
normal-priority tools in the base registry (`src/decafclaw/tools/sticky_tools.py`).
As of #414, the checklist tools and the project skill also drive the sticky
slot directly (bypassing these two tools) to auto-emit a `progress_tracker`
snapshot as steps complete, and as of #1104 the background skill streams
`pin_sticky` jobs into the slot — see [progress_tracker](#progress_tracker-widget).

**Collapse to summary.** The header shows a one-line summary (the widget's
`summary` or `title` field, falling back to the widget type name) with a
▾/▸ toggle. Expanded shows the widget body in `mode="sticky"`; collapsed
hides it. Starts expanded on desktop, collapsed on mobile (≤639px); the
collapsed state persists per-conversation in `localStorage`
(`sticky-collapsed.{convId}`) and survives reload and conversation switches.

**Persistence and recovery.** State lives in a JSON sidecar at
`workspace/conversations/{conv_id}/sticky.json`
(`{schema_version, widget_type, data}`), written via `sticky.py`'s
`set_sticky` / `clear_sticky`. On conversation load, the frontend fetches
`GET /api/sticky/{conv_id}` to recover the pinned widget (or empty state)
before any live events arrive. Live updates ride the `sticky_set` /
`sticky_clear` WebSocket message types — see
[websocket-messages.md](websocket-messages.md) for the wire shape.

**External progress updates.** `POST /api/sticky/{conv_id}` (body
`{"widget_type": "...", "data": {...}}`) pins a widget and
`DELETE /api/sticky/{conv_id}` clears the slot, letting external scripts or
CLI tools push live progress for a conversation without an agent turn. Both
require the same auth and conversation-ownership as `GET` and run through the
same `set_sticky` / `clear_sticky` validation.

## Out-of-scope

- Polylines/polygons, GeoJSON overlays, routing, marker clustering for `map` — v1 is markers + popups only; follow-on if needed.
- Diff view, line numbers/highlighting for `code_block` — follow-on issues.
- Drag-to-reorder tabs — follow-on.
- Tab limit / cap — currently unbounded; horizontal scroll handles overflow.
- Multi-tab in standalone view — current standalone is single-tab focus by design.
- Collapsing `EndTurnConfirm` into a widget with a Mattermost-buttons
  adapter — filed as a follow-up issue.
- Workspace-tier widget catalog (`workspace/widgets/` with first-use
  approval) — #358 part A, still deferred. Agent-writable widget JS is
  a privilege-escalation surface; iframe_sandbox covers the
  agent-authored-content case without that risk.
- postMessage→widget-response from inside iframe_sandbox — future.
- Hot-reload of widget catalog without server restart — future.

## Tool widget opportunities

For a comprehensive audit of existing built-in and capability tools that can leverage bundled widgets or benefit from proposed new widgets, see [Tool Widget Opportunities](tool-widget-opportunities.md).

## Related files

- `src/decafclaw/widgets.py` — registry scan + validation
- `src/decafclaw/media.py` — `WidgetRequest`, `WidgetInputPause`, `ToolResult.widget`
- `src/decafclaw/widget_input.py` — input-widget handler + callback map
- `src/decafclaw/tools/core.py` — `ask_user_multiple_choice` tool
- `src/decafclaw/canvas.py` — canvas state operations
- `src/decafclaw/tools/canvas_tools.py` — canvas tools
- `src/decafclaw/web/static/lib/canvas-state.js` — frontend state
- `src/decafclaw/web/static/components/canvas-panel.js` — panel component
- `src/decafclaw/sticky.py` — sticky-slot sidecar persistence + `set_sticky`/`clear_sticky`
- `src/decafclaw/tools/sticky_tools.py` — `widget_pin_sticky`/`widget_unpin_sticky` tools
- `src/decafclaw/web/static/lib/sticky-state.js` — frontend sticky state (collapse persistence, WS event apply)
- `src/decafclaw/web/static/components/sticky-slot.js` — `<sticky-slot>` panel component
- `src/decafclaw/web/static/widgets/` — bundled widgets (data_table, multiple_choice, text_input, markdown_document, code_block, iframe_sandbox, map, progress_tracker)
- `src/decafclaw/web/static/widgets/map/` — map widget descriptor + Lit component (Leaflet)
- `src/decafclaw/web/static/leaflet-entry.js` — Leaflet vendor entry (ESM/UMD interop → default export)
- `src/decafclaw/web/static/widgets/markdown_document/` — markdown_document widget descriptor + Lit component
- `src/decafclaw/web/static/widgets/code_block/` — code_block widget descriptor + Lit component
- `src/decafclaw/web/static/widgets/iframe_sandbox/` — iframe_sandbox widget descriptor + Lit component
- `src/decafclaw/web/static/widgets/progress_tracker/` — progress_tracker widget descriptor + Lit component; auto-emit callers in `tools/checklist_tools.py` and `skills/project/tools.py`
- `src/decafclaw/web/static/widgets/web_fetch_result/` — web_fetch_result widget descriptor + Lit component (#1625)
- `vendor/bundle/highlight.js` — bundled hljs core + ~20 languages + dual themes
- `src/decafclaw/web/static/components/widgets/widget-host.js` — frontend host
- `src/decafclaw/web/static/lib/widget-catalog.js` — catalog client

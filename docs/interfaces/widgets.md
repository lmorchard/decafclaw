# Widgets

Tools can attach rich UI widgets (`WidgetRequest`) alongside `ToolResult.text`. The web UI renders widgets inline inside tool-result messages, in the right-hand canvas panel, or pinned in the sticky slot; non-web channels keep rendering `ToolResult.text`.

## Quick tour

```python
from decafclaw.media import ToolResult, WidgetRequest

return ToolResult(
    text="Found 2 matches",               # LLM / Mattermost / TUI contract
    display_short_text="2 matches",
    widget=WidgetRequest(
        widget_type="data_table",
        data={
            "caption": f'results for "{query}"',
            "columns": [{"key": "page", "label": "Page"}, {"key": "score", "label": "Score"}],
            "rows": rows,
        },
    ),
)
```

`ToolResult.widget` is display-only (never sent to the LLM or reflection judge). `tool_execution.py` validates `WidgetRequest.data` against the widget's JSON Schema (`data_schema`); invalid payloads strip the widget and fall back to text.

## Bundled widgets

| Widget | Modes | Input? | Data shape / Notes |
|---|---|---|---|
| `data_table` | `inline` | no | `{columns: [{key, label}], rows: [{...}], caption?}` — sortable, scrollable |
| `multiple_choice` | `inline` | yes | `{prompt, options, allow_multiple?}` — used by `ask_user_multiple_choice` |
| `text_input` | `inline` | yes | `{prompt, fields, submit_label?}` — used by `ask_user_text` |
| `markdown_document` | `inline`, `canvas`, `sticky` | no | `{content}` — collapsed inline preview, durable `artifacts.json` in canvas |
| `code_block` | `inline`, `canvas` | no | `{code, language?, filename?}` — syntax-highlighted via bundled `highlight.js` |
| `json_view` | `inline`, `canvas` | no | `{value, expand_depth?, path_filter?}` — collapsible JSON tree |
| `diff_view` | `inline`, `canvas` | no | `{before, after, filename?, language?, view?: "unified"\|"split"}` — emitted by file-edit/diff tools |
| `iframe_sandbox` | `inline`, `canvas` | no | `{body, title?}` — CSP-locked `srcdoc` iframe (`sandbox="allow-scripts"`, no network) |
| `map` | `inline`, `canvas` | no | `{markers: [{lat, lng, label?, popup?}], center?, zoom?, title?}` — Leaflet + configured tiles |
| `web_frame` | `canvas` | no | `{url, title?}` — local/tailnet/allowlisted companion web apps (Marimo, Television) |
| `progress_tracker` | `inline`, `canvas`, `sticky` | no | `{steps: [{label, status, note?}], title?, summary?}` — mirrored by checklist, project, background |
| `web_fetch_result` | `inline` | no | `{status, status_text, url, final_url, content_type, bytes, elapsed_ms, truncated, title?}` — emitted by `web_fetch` |
| `terminal` | `canvas` | no | Human-only PTY widget (`agent_createable: false`; see [Web Terminal](web-terminal.md)) |

## Adding a new widget

Widgets live in directories scanned at startup (admin overrides bundled on name collision; no workspace-tier widget catalog exists):
1. Bundled: `src/decafclaw/web/static/widgets/<name>/`
2. Admin: `data/{agent_id}/widgets/<name>/`

Each directory holds `widget.json` (descriptor + `data_schema`) and `widget.js` (Lit component registering `dc-widget-<name>` with underscores replaced by hyphens):

```json
{
  "name": "my_widget",
  "description": "Short summary.",
  "modes": ["inline"],
  "accepts_input": false,
  "agent_createable": true,
  "data_schema": {
    "type": "object",
    "required": ["value"],
    "properties": { "value": { "type": "string" } }
  }
}
```

```js
import { LitElement, html } from 'lit';

export class MyWidget extends LitElement {
  static properties = { data: { type: Object } };
  createRenderRoot() { return this; }
  render() { return html`<div class="my-widget">${this.data?.value}</div>`; }
}
customElements.define('dc-widget-my-widget', MyWidget);
```

- `agent_createable: false` blocks `canvas_new_tab` from creating the widget from agent code (human entry points pass `enforce_agent_createable=False`).
- `<dc-widget-host>` sets `el.mode` (`"inline"` | `"canvas"` | `"sticky"`), loads descriptors via `GET /api/widgets`, and dynamic-imports `js_url` (`?v={mtime}`). `make dev` auto-restarts on bundled widget edits.

## Input widgets

Interactive widgets set `"accepts_input": true` in `widget.json`, and tools emitting them MUST set `end_turn=True` on `ToolResult` (which promotes to `WidgetInputPause` via `confirmations.py`, `ConfirmationAction.WIDGET_RESPONSE`).

Core tools (web UI only):
- `ask_user_multiple_choice(prompt, options, allow_multiple=False)` → `"User selected: <label>"`
- `ask_user_text(prompt, fields=None, submit_label="Submit")` → `"User responded: <value or JSON>"` (supports `placeholder`, `default`, `multiline`, `required`, `max_length`)

Custom input widgets receive `data`, `submitted`, and `response`, and dispatch a bubbling `widget-response` `CustomEvent` whose `detail` passes to `WidgetRequest.on_response(data) -> str`. Pending input widgets survive server restarts (after restart, the default handler injects `"User responded with: <data>"`).

## Canvas panel & durable artifacts

See [Web UI — Canvas panel](web-ui.md#canvas-panel-and-terminals) for UI layout and standalone routes (`/canvas/{conv_id}`, `/canvas/{conv_id}/{tab_id}`).

Always-loaded canvas tools (`src/decafclaw/tools/canvas_tools.py`):
- `canvas_new_tab(widget_type, data, label?, artifact_id?, background?)` → returns `tab_id` (and `artifact_id` for `markdown_document`; pass `artifact_id` without `widget_type`/`data` to reopen)
- `canvas_update(tab_id, data)`
- `canvas_close_tab(tab_id)` (hides tab; keeps artifact)
- `canvas_clear()` (clears tabs; keeps artifacts)
- `canvas_read()` → `{active_tab, tabs, artifacts}`

`markdown_document` content is stored once in `artifacts.json` beside `canvas.json` and hydrated on read (`canvas.delete_artifact` / panel 🗑 deletes content and closes all viewing tabs).

## Security & widget specifics

- **`iframe_sandbox`:** Combines `sandbox="allow-scripts"` (no `allow-same-origin`) with server-injected CSP (`default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; font-src data:`) in `widgets.py::_normalize_iframe_sandbox`. Max `body` 256 KB.
- **`map`:** Light-DOM Leaflet widget where `widgets.py::_normalize_map` injects `tile_url`, `tile_attribution`, and `max_zoom` from `config.widgets.map` (`WIDGETS_MAP_*`), discarding agent-supplied tile settings and binding popup/label text via `textContent`.
- **`web_frame`:** `widgets.py::_normalize_web_frame` enforces `http`/`https` and validates hosts against loopback, LAN/Tailnet (`config.widgets.web_frame.allow_lan_and_tailnet`), `config.widgets.web_frame.allowed_origins`, or `config.television.base_url`.

## `progress_tracker` widget & Sticky slot

The sticky slot is a single display-only surface pinned above the chat controls (`modes` includes `"sticky"`, persisted at `workspace/sessions/{session_id}/{conv_id}/sticky.json`, synced via `sticky_set` / `sticky_clear` in [WebSocket Message Types](websocket-messages.md) and `GET`/`POST`/`DELETE /api/sticky/{conv_id}`).

`progress_tracker` (`{steps: [{label, status, note?}], title?, summary?}`, `status ∈ pending | in_progress | done | failed | skipped`) is mirrored fail-open into the sticky slot by:
- **Checklist tools** (`tools/checklist_tools.py`)
- **Project skill** (`skills/project/tools.py`, while `executing`)
- **Background skill** (`skills/background/tools.py`, when `pin_sticky=True`; see [Background Wake](../behavior/background-wake.md#pin_sticky-and-progress_parser-parameters))
- **Manual tools:** `widget_pin_sticky` / `widget_unpin_sticky` (`tools/sticky_tools.py`)

## Related files

- `src/decafclaw/widgets.py`, `media.py`, `widget_input.py`, `canvas.py`, `sticky.py`
- `src/decafclaw/tools/canvas_tools.py`, `sticky_tools.py`, `core.py`
- `src/decafclaw/web/static/components/widgets/widget-host.js`, `lib/widget-catalog.js`, `components/canvas-panel.js`, `components/sticky-slot.js`
- Historical widget survey: [Tool Widget Opportunities](../specs/tool-widget-opportunities.md)

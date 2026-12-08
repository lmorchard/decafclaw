# Widgets

Interactive tool widgets render rich UI inside chat messages via `<dc-widget-host>` (`static/components/widget-host.js`). Tools attach a `WidgetRequest` to `ToolResult.widget` without changing the text or data contract seen by LLMs.

## Built-in widgets

- `data_table`: sortable, filterable table for structured query results
- `diff_view`: side-by-side or unified diff viewer
- `web_fetch_result`: formatted web page preview
- `json_view`: collapsible JSON tree
- `text_input`: inline input widget (`accepts_input=true`)
- `progress_tracker`: sticky checklist progress bar emitted by `checklist_*` and `workflow` tools

## Input widgets (`accepts_input=true`)

When a tool returns `ToolResult(end_turn=True, widget=WidgetRequest(..., accepts_input=True))`, the agent loop promotes it to `WidgetInputPause`, pauses through confirmation infrastructure, and resumes with the user's selection as a synthetic user message.

Batch precedence when multiple tools finish together: `WidgetInputPause` > `EndTurnConfirm` > `True`.

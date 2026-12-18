# Widgets

Interactive tool widgets render rich UI inside chat messages via `<dc-widget-host>` (`static/components/widget-host.js`). Tools attach a `WidgetRequest` to `ToolResult.widget` without changing the text or data contract seen by LLMs.

## How it works

Tool results carrying widget metadata render inside `<dc-widget-host>` in chat. Input widgets (`accepts_input=true`) pause the turn through the confirmation infrastructure and resume with the user's selection; always-loaded checklist tools iterate step → done → next and emit the sticky `progress_tracker` fail-open.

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

## Configuration

Widget behavior is configured under the `widgets` group — see [Configuration — telemetry, audit_log, widgets, secret_policy](../setup/config.md#telemetry-audit_log-widgets-secret_policy).

## See also

- [Background Wake](../behavior/background-wake.md)
- [Web UI](web-ui.md)
- Tests: [`tests/test_widgets.py`](../../tests/test_widgets.py), [`tests/test_widget_input_pause.py`](../../tests/test_widget_input_pause.py), [`tests/test_web_widgets.py`](../../tests/test_web_widgets.py)

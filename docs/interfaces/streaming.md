# Streaming LLM Responses

DecafClaw streams LLM response tokens as they arrive via Server-Sent Events (SSE) and delivers incremental updates over the WebSocket gateway (`/ws/chat`) and Mattermost message edits.

## Configuration

| Variable | Config field | Default | Description |
|---|---|---|---|
| `LLM_STREAMING` | `llm.streaming` / `model_configs.<name>.streaming` | `true` | Enable streaming; `false` waits for full completion |
| `MATTERMOST_STREAM_THROTTLE_MS` / `LLM_STREAM_THROTTLE_MS` | `mattermost.stream_throttle_ms` | `200` | Min interval (ms) between Mattermost placeholder edits |

Per-model `streaming` on `model_configs.<name>` overrides `llm.streaming` (`config.resolve_streaming`).

## How it works

1. Provider adapters (`vertex`, `openai`, `openai-compat`, `openai-responses`) stream SSE chunks and emit `llm_chunk` events (`content` / `thinking`).
2. **Web UI / TUI / Android:** `_StreamBuffer` in `web/websocket.py` accumulates chunks and forwards `stream_chunk` frames over `/ws/chat`, flushing complete segments as `message_complete` on iteration/tool/confirmation/turn boundaries.
3. **Mattermost:** `mattermost_display.py` edits a placeholder post on the `stream_throttle_ms` cadence (suppressing 429 failures and flushing final text on completion) and shows inline tool-call indicators during tool execution.

## Technical details

- **Usage stats:** OpenAI-compatible streams request `stream_options: {"include_usage": true}` and fall back cleanly when unsupported.
- **Partial failure:** If a stream errors mid-response, accumulated partial content is preserved with `finish_reason="error"`.
- **Callback isolation:** Display callback exceptions are logged without aborting the stream.

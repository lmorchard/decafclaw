# Streaming

DecafClaw streams LLM tokens to Mattermost and the Web UI as they arrive, instead of waiting for the full response.

## How it works

Both `vertex.py` and `openai_compat.py` implement `complete_streaming()` with an `on_chunk(chunk_type, data)` callback (`"text"` or `"thinking"`).

`agent.py` forwards chunks as `EventBus` `llm_chunk` events (`chunk_type`: `"text"`, `"thinking"`, or `"clear"`). On intermediate tool-call turns, streaming still runs and emits `tool_status` updates, then clears partial text before tool execution. `reflect_response` uses non-streaming calls.

## Client rendering

- **Mattermost (`mattermost.py`)**: buffers chunks, edits the placeholder message every ~1 second (`MATTERMOST_STREAM_THROTTLE_MS`, default `1000`), and flushes the final text on `turn_complete`.
- **Web UI (`web/websocket.py`)**: forwards chunks immediately over `/ws/chat` as `MESSAGE_TYPES.CHUNK`. The client appends text and thinking blocks in real time.

## Configuration

| Config Path | Env Var | Default | Description |
|---|---|---|---|
| `llm.streaming` | `LLM_STREAMING` | `true` | Stream LLM responses |
| `mattermost.stream_throttle_ms` | `MATTERMOST_STREAM_THROTTLE_MS` | `1000` | Mattermost message-edit throttle (ms) |

Per-conversation overrides are available in the Web UI and via WebSocket `set_model`.

## See also

- [Client](client.md)
- [Web UI](web-ui.md)
- Tests: [`tests/test_llm_streaming.py`](../../tests/test_llm_streaming.py)

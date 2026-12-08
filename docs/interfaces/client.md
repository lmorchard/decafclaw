# Headless Client (`decafclaw-client`)

`decafclaw-client` drives conversations in a **running** DecafClaw server over `/ws/chat` and prints machine-readable JSON so agents or scripts can smoke-test tools, skills, confirmation gates, and reflection without a browser. Compare with [decafclaw-tui](../../tui/README.md) (interactive terminal client).

## Install & Auth

```bash
uv sync
uv run decafclaw-client --help   # or: uv run python -m decafclaw.client --help
```

Authenticates via the same `decafclaw_session` token (`dfc_...`) as the web UI (`uv run decafclaw-token create <username>`):

```bash
export DECAFCLAW_TOKEN=dfc_…
export DECAFCLAW_HOST=http://localhost:18880   # default is http://localhost:8088
```

## Actions

### `send`

```bash
decafclaw-client send --prompt "Reply with the single word PONG."
decafclaw-client send --conv web-123 --prompt "first" --prompt "second"
decafclaw-client send --script prompts.txt
```

Connects → selects or creates a conversation → optionally switches model → sends prompts sequentially until turn completion, confirmation halt, or timeout. Halts early on confirmation or timeout.

### `respond`

Confirmations never auto-approve; `send` exits `2` leaving the turn paused server-side. Resume explicitly:

```bash
decafclaw-client respond --conv web-123 --confirmation-id <id> --approve   # or --deny
```

## Output & Exit Codes

Default `--format summary` emits JSON (`{conv_id, status, assistant_text, tool_calls, confirmations, errors, reflection, model, usage, raw_event_count}`) where `status` is `complete | halted_confirmation | error | timeout`. `--format jsonl` streams raw WebSocket frames.

| Exit Code | Meaning |
|---|---|
| `0` | Turn completed |
| `1` | Error (or dropped socket) |
| `2` | Halted on confirmation |
| `3` | Timeout |
| `4` | Auth / connection failure |

## Flags

| Flag | Env var | Default | Actions |
|---|---|---|---|
| `--token` | `DECAFCLAW_TOKEN` | (required) | both |
| `--host` | `DECAFCLAW_HOST` | `http://localhost:8088` | both |
| `--timeout` | — | `180` | both |
| `--format` | — | `summary` (`summary` \| `jsonl`) | both |
| `--conv` | — | new conversation | `send` (required for `respond`) |
| `--model` | — | server default | `send` |
| `--prompt` / `--script` | — | — | `send` |
| `--confirmation-id` | — | (required) | `respond` |
| `--approve` / `--deny` | — | `--approve` | `respond` |

## Scope & Implementation

Deliberately minimal: canvas, widget, and notification events count only in `raw_event_count`, and the socket does not reconnect. Implemented in `src/decafclaw/client/` (`cli.py`, `transport.py`, `recorder.py`, `run.py`) against [WebSocket Message Types](websocket-messages.md).

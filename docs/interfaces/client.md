# Headless Client CLI (`decafclaw-client`)

`decafclaw-client` connects to DecafClaw's `/ws/chat` WebSocket for scripted runs, headless automation, and interactive terminal testing.

## How it works

The CLI opens the `/ws/chat` WebSocket, sends a message, and streams tokens to stdout until the turn settles. It records full transcripts for scripted runs and exits with distinct codes per outcome, which makes it usable as a smoke test in CI and deploy hooks.

## Commands

```bash
# Single prompt (exits when turn finishes)
uv run decafclaw-client send "Summarize today's notes."

# Interactive REPL
uv run decafclaw-client chat

# JSON summary output with timeout
uv run decafclaw-client send --format summary --timeout 60 "Run make test"
```

## Options

| Option | Default | Description |
|---|---|---|
| `--url` | `http://localhost:18880` | Server base URL (`DECAFCLAW_URL`) |
| `--token` | from `web_tokens.json` | Auth token (`DECAFCLAW_TOKEN`) |
| `--conv-id` | new conversation | Existing conversation ID |
| `--model` | server default | Model override for the turn |
| `--timeout` | `180` | Turn timeout in seconds |
| `--format` | `text` | `text`, `summary`, or `jsonl` |
| `--auto-confirm` | `false` | Auto-approve confirmation prompts |

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Turn completed |
| `1` | Agent or server error |
| `2` | Halted on a confirmation prompt |
| `3` | Timed out waiting for completion |
| `4` | Auth or connection failure |

## Configuration

The client takes flags and environment variables (see Options above); server behavior is configured in the [Configuration Reference](../setup/config.md).

## See also

- [Streaming](streaming.md)
- [Web UI](web-ui.md)
- [Configuration Reference](../setup/config.md)
- Tests: [`tests/test_client_cli.py`](../../tests/test_client_cli.py), [`tests/test_client_run.py`](../../tests/test_client_run.py), [`tests/test_client_recorder.py`](../../tests/test_client_recorder.py)

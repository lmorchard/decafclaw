# Ephemeral Test Instance (headless end-to-end testing)

Starts a throwaway DecafClaw server from this checkout, runs a scripted conversation via [decafclaw-client](../interfaces/client.md), prints the JSON summary, and tears down the child process and temp directory on every exit path.

## Command

```bash
make ephemeral-test
# or explicitly:
uv run python scripts/ephemeral_instance.py \
    --responses tests/fixtures/ephemeral/tool-roundtrip.responses.json \
    --prompt "Write the exact text hello to the file notes.txt in the workspace."
```

| Flag | Default | Meaning |
|---|---|---|
| `--responses` | (required) | JSON file of [scripted provider](testing.md#scripted-provider-decafclawtesting) responses (see `tests/fixtures/ephemeral/`) |
| `--prompt` / `--script` | — | Repeatable prompt or file of prompts |
| `--timeout` | `180` | Per-turn timeout passed to `decafclaw-client` |
| `--health-timeout` | `60` | Seconds to wait for `/health` |
| `--stop-timeout` | `10` | SIGTERM grace period before SIGKILL |
| `--format` | `summary` | `summary` JSON or `jsonl` |
| `--log-level` | `INFO` | Child `LOG_LEVEL` |

Exit codes match `decafclaw-client` (`0` complete, `1` error, `2` confirmation halt, `3` timeout, `4` auth/connection or launcher failure).

## How it works & safety guarantees

1. Creates a temp `DATA_HOME` with scripted provider config, `mattermost.enabled: false`, `schedules.enabled: false`, empty `heartbeat.interval`, `reflection.enabled: false`, `vault_retrieval.enabled: false`, `http.enabled: true` on `127.0.0.1:<free_port>`, and a temp web token.
2. Runs `uv run --project <checkout> python -m decafclaw.testing.ephemeral_server` with `DECACLAW_LOAD_DOTENV=0` (never reads checkout `.env` or live `DATA_HOME`).
3. Polls `/health`, runs `decafclaw-client send`, then kills the process group and removes the temp directory on every exit path.

Tests: `tests/test_ephemeral_instance.py`.

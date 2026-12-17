# Marimo Pairing

The bundled `marimo` skill drives a running [marimo](https://marimo.io) notebook over its HTTP API (using `httpx`; no `marimo` Python package required in DecafClaw).

## How it works

The skill drives a running [marimo](https://marimo.io) notebook over its HTTP API: it creates and runs cells, reads outputs back as structured results, and keeps notebook state on the server so analysis stays reproducible.

## Requirements & Security

- A running marimo server with a notebook open in a browser tab. `--no-token` servers register in `~/.local/state/marimo/servers/*.json`; token-protected servers use `default_url` and `token`.
- `marimo_eval` and cell tools execute arbitrary Python in the paired kernel. Keep `token` in an env var or `${VAR}` secret reference. `marimo_open_in_canvas` enforces the `web_frame` origin allowlist ([Widgets](../interfaces/widgets.md#security--widget-specifics)).

## Configuration

| Field | Env | Default | Purpose |
|---|---|---|---|
| `token` | `MARIMO_TOKEN` | `""` | Bearer token for protected servers |
| `default_url` | `MARIMO_URL` | `""` | Base URL when registry discovery cannot find the server |
| `servers_dir` | `MARIMO_SERVERS_DIR` | auto | Override registry directory |
| `canvas_url` | `MARIMO_CANVAS_URL` | `""` | Browser-facing base URL for `marimo_open_in_canvas` |
| `request_timeout_sec` | `MARIMO_REQUEST_TIMEOUT_SEC` | `15` | Health/session request timeout |
| `execute_timeout_sec` | `MARIMO_EXECUTE_TIMEOUT_SEC` | `120` | SSE execute read timeout (tool definitions allow up to 240s) |

## Tools

| Tool | Mode | Behavior |
|---|---|---|
| `marimo_list_sessions` | read | Lists servers/sessions; resolves filenames (`include_details=false` skips scratchpad round-trip) |
| `marimo_inspect` | read | Cell IDs, names, status, errors, code, `defs`/`refs`, public variables |
| `marimo_add_cell` / `edit_cell` / `delete_cell` | write | Mutates cells via `marimo._code_mode` (DAG validated; `edit_cell` reads first) |
| `marimo_eval` | write | Runs scratchpad Python via `/api/kernel/execute` SSE (shallow globals copy; non-persistent) |
| `marimo_open_in_canvas` | write | Opens `{base}/?file=<path>` as a `web_frame` canvas tab |

All tools take an optional `file` selector (session ID, path, `file://` URL, or unique filename). Do not edit the `.py` file directly while a live kernel session is active.

## Tests

- Unit tests (mocked transport & fake `marimo._code_mode`): `uv run pytest tests/test_marimo_skill.py -n 0`

## See also

- [Skills Overview](overview.md)
- [Tool Reference](../tools/reference.md)
- [SKILL.md](../../src/decafclaw/skills/marimo/SKILL.md)
- Tests: [`tests/test_marimo_skill.py`](../../tests/test_marimo_skill.py)

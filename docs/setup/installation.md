# Installation and Setup

DecafClaw is a Python 3.13+ project managed with [uv](https://docs.astral.sh/uv/). It requires Python 3.13+ and an LLM provider (Vertex AI, OpenAI, or any OpenAI-compatible endpoint).

## How it works

DecafClaw is a uv-managed Python package: `make install` syncs the venv and vendor assets, `make run` starts the runner against `data/{agent_id}/`, and the worktree flow (`make run-dev`) isolates development instances. The steps below cover prerequisites, install, configuration, and first run.

## Prerequisites

- Python 3.13+
- [uv](https://docs.astral.sh/uv/) (Python package and project manager)
- An LLM provider: Vertex AI (Gemini), OpenAI, or any OpenAI-compatible API such as LiteLLM, Ollama, vLLM, or OpenRouter (see [LLM Providers](providers.md))
- Node 20.19+, 22.12+, or 24+ (only for Web UI JavaScript tooling such as `make test-js`, `make check-js`, and `make vendor`; runtime does not need Node because the vendor bundle is committed, and `.nvmrc` pins Node 22)

Optional components:

- Mattermost server for chat bot mode (without it, the server runs headless or Web UI only)
- Web UI: set `HTTP_ENABLED=true` and create a token (see [Web UI](../interfaces/web-ui.md))
- Tabstack API key for web browsing and research tools ([tabstack.ai](https://tabstack.ai))
- Embeddings for semantic search: `embedding.provider: "fastembed"` locally (ONNX inference runs in an isolated worker process, #2353), or `text-embedding-004` through your LLM endpoint

## Install

```bash
git clone https://github.com/lmorchard/decafclaw.git
cd decafclaw
uv sync
```

This command installs all Python dependencies into a local `.venv`.

## Configuration

Configuration lives in `data/{agent_id}/config.json`. Environment variables (including `.env`) override config file values. See [Configuration Reference](config.md) for all fields.

### LLM provider (required)

Add a provider block to `data/decafclaw/config.json`:

```json
{
  "providers": { "vertex": { "type": "vertex", "project": "my-project", "region": "global" } },
  "model_configs": { "gemini-flash": { "provider": "vertex", "model": "gemini-3.8-flash" } },
  "default_model": "gemini-flash"
}
```

See [LLM Providers](providers.md) for authentication setup per provider.

### Quick environment variables

Common settings for `.env`:

```bash
# Mattermost (optional; omit for web/headless-only mode)
MATTERMOST_URL=https://mattermost.example.com
MATTERMOST_TOKEN=xxx
MATTERMOST_BOT_USERNAME=decafclaw

# Web UI (optional)
HTTP_ENABLED=true
HTTP_SECRET=your-random-secret

# Tabstack (optional; for web tools)
TABSTACK_API_KEY=xxx

# Semantic search: set to "semantic" for embedding-based search
MEMORY_SEARCH_STRATEGY=semantic

# Logging
LOG_LEVEL=INFO
```

### Semantic search caveat

Semantic search uses [sqlite-vec](https://github.com/asg017/sqlite-vec), which requires a Python build with SQLite extension loading enabled. Homebrew Python and python.org installers work. If `enable_load_extension` or `sqlite_vec.load()` fails, leave `MEMORY_SEARCH_STRATEGY` unset so search falls back to `substring`.

## Run

```bash
make run          # Run the server (Mattermost, HTTP/Web UI, schedules)
make dev          # Auto-restart on file changes
make debug        # Run with debug logging
make run-pro      # Run with the gemini-4-argon model
```

Only one bot instance can connect to Mattermost per bot account at a time. A second instance silently misses WebSocket events.

## Test

```bash
make test     # Run pytest
make lint     # Lint Python source files
make check    # Format check, lint, and type check (Python and JS)
```

## Next steps

- [Web UI](../interfaces/web-ui.md): browser chat, vault editor, files tab, and terminal.
- [Skills](../skills/overview.md): bundled, admin, extra, and workspace skills.
- [MCP Servers](../tools/mcp-servers.md): external tool providers in `data/{agent_id}/mcp_servers.json`.
- [Scheduled Tasks](../behavior/schedules.md): periodic automation.
- [Semantic Search](../memory/semantic-search.md): run `make reindex` after initial setup to build the embedding index.
- Prompt overrides: place custom `AGENT.md` or `USER.md` in `data/{agent_id}/`.
- [Deployment](deployment.md): systemd service for a persistent server install.

## See also

- [Deployment](deployment.md)
- [Configuration Reference](config.md)
- [Web UI](../interfaces/web-ui.md)

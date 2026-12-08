# Installation & Setup

DecafClaw is a Python 3.13+ project managed with [uv](https://docs.astral.sh/uv/). It requires an LLM provider (Vertex AI, OpenAI, or any OpenAI-compatible endpoint).

## Prerequisites

- **Python 3.13+**
- **[uv](https://docs.astral.sh/uv/)** — Python package/project manager
- **An LLM provider** — Vertex AI (Gemini), OpenAI, or any OpenAI-compatible API (LiteLLM, Ollama, vLLM, OpenRouter). See [LLM Providers](providers.md).
- **Node 20.19+ / 22.12+ / 24+** — only for the web UI's JS tooling (`make test-js`, `make check-js`, `make vendor`). Nothing at *runtime* needs Node; the vendor bundle is committed. `.nvmrc` pins 22 (`nvm use`).

Optional:
- **Mattermost instance** — for chat bot mode (without it, the server runs headless/web-only)
- **Web UI** — set `HTTP_ENABLED=true` and create a token; see [Web UI](../interfaces/web-ui.md)
- **Tabstack API key** — for web browsing/research tools ([tabstack.ai](https://tabstack.ai))
- **Embeddings** — for semantic search (`embedding.provider: "fastembed"` locally, or `text-embedding-004` via your LLM endpoint)

## Install

```bash
git clone https://github.com/lmorchard/decafclaw.git
cd decafclaw
uv sync
```

This installs dependencies into a local `.venv`.

## Configure

Configuration lives in `data/{agent_id}/config.json`. Env vars (including `.env`) override config file values. See [Configuration Reference](config.md) for all settings.

### LLM provider (required)

Put a provider config in `data/decafclaw/config.json`:

```json
{
  "providers": { "vertex": { "type": "vertex", "project": "my-project", "region": "global" } },
  "model_configs": { "gemini-flash": { "provider": "vertex", "model": "gemini-3.8-flash" } },
  "default_model": "gemini-flash"
}
```

See [LLM Providers](providers.md) for auth setup per provider (Vertex ADC, OpenAI, OpenAI-compatible).

### Quick env vars

Common settings for `.env`:

```bash
# Mattermost (optional — omit for web/headless-only mode)
MATTERMOST_URL=https://mattermost.example.com
MATTERMOST_TOKEN=xxx
MATTERMOST_BOT_USERNAME=decafclaw

# Web UI (optional)
HTTP_ENABLED=true
HTTP_SECRET=your-random-secret

# Tabstack (optional — for web tools)
TABSTACK_API_KEY=xxx

# Semantic search: set to "semantic" for embedding-based search
MEMORY_SEARCH_STRATEGY=semantic

# Logging
LOG_LEVEL=INFO
```

### Semantic search caveat

Semantic search uses [sqlite-vec](https://github.com/asg017/sqlite-vec), which requires SQLite extension loading enabled in Python (Homebrew and python.org builds work). If `enable_load_extension` or `sqlite_vec.load()` fails, leave `MEMORY_SEARCH_STRATEGY` unset (defaults to `substring`).

## Run

```bash
make run          # Run the server (Mattermost, HTTP/Web UI, heartbeat, schedules)
make dev          # Auto-restart on file changes
make debug        # With debug logging
make run-pro      # With gemini-4-argon model
```

Only one bot instance can connect to Mattermost per bot account at a time; a second instance silently misses WebSocket events.

## Test

```bash
make test     # Run pytest
make lint     # Lint Python source files
make check    # Format check + lint + type check (Python + JS)
```

## Next steps

- **[Web UI](../interfaces/web-ui.md)** — browser chat, vault editor, files tab, terminal
- **[Skills](../skills/overview.md)** — bundled, admin, extra, and workspace skills
- **[MCP Servers](../tools/mcp-servers.md)** — external tool providers in `data/{agent_id}/mcp_servers.json`
- **[Heartbeat](../behavior/heartbeat.md)** & **[Scheduled Tasks](../behavior/schedules.md)** — periodic automation
- **[Semantic Search](../memory/semantic-search.md)** — run `make reindex` after initial setup to build the embedding index
- **Prompt overrides** — place custom `AGENT.md` or `USER.md` in `data/{agent_id}/`
- **[Deployment](deployment.md)** — systemd service for a persistent server install

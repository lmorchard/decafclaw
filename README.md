<h1 align="center"><img src="./docs/assets/brand/decafclaw-logo.png" alt="DecafClaw" width="480"></h1>

An agent harness exploration. This is not a coherent product or framework. This is a laboratory in the shape of a Rube Goldberg machine, built to explore agent development patterns — increasingly focused on personal knowledge management and writing tools, with an Obsidian-compatible shared vault where the user and the primary agent collaborate on markdown documents.

DecafClaw is the **harness** — the runtime around a model: tool loop, context composer, hooks, permissions, vault, MCP, and compaction. A **primary agent** such as MokaGnome is the configured generalist that runs inside it; **specialists** and **subagents** handle narrower work. See the [glossary](docs/glossary.md) for the terminology.

![Screenshot](./docs/screenshot.png)

## Features

- **Multi-channel & companion clients:** Mattermost bot, browser [Web UI](docs/interfaces/web-ui.md) (chat, WYSIWYG Milkdown vault editor, CodeMirror workspace Files tab, multi-tab Canvas & rich widgets, human-only PTY Web Terminal), Ink [TUI](tui/README.md), headless [`decafclaw-client`](docs/interfaces/client.md), and an Expo/React Native [Android voice transceiver](contrib/android/README.md).
- **Multi-provider LLMs:** Native Vertex AI (Gemini), OpenAI Responses, OpenAI Chat Completions, and OpenAI-compatible endpoints (LiteLLM, Ollama, vLLM, OpenRouter) with model discovery and per-conversation model switching. See [LLM Providers](docs/setup/providers.md) and [Model Selection](docs/setup/model-selection.md).
- **Shared Obsidian-compatible Vault & Memory:** Curated pages and append-only daily journals (`[[wiki-links]]`, backlink & PageRank indices), hybrid dense (`sqlite-vec` / FastEmbed) + FTS5 lexical search, per-conversation scratchpad notes, and scheduled `!dream` / `!garden` consolidation. See [Vault](docs/memory/vault.md) and [Semantic Search](docs/memory/semantic-search.md).
- **Extensible Tools & Skills:** Built-in workspace, admin, shell (with read-only tier, direction-aware activity, and aux-LLM approval), SSH, and delegation tools; [Agent Skills](docs/skills/overview.md) with trust tiers and optional Python `tools.py`; external [MCP servers](docs/tools/mcp-servers.md) (stdio + HTTP); and priority-based [deferred tool loading](docs/tools/tool-search.md).
- **Autonomous & Durable Behavior:** [Durable workflows](docs/behavior/workflows.md) with deterministic replay, [self-reflection](docs/behavior/reflection.md), [loop breaker](docs/behavior/loop-breaker.md), [heartbeat](docs/behavior/heartbeat.md), [cron schedules](docs/behavior/schedules.md), [calendar events](docs/behavior/calendar.md), [notifications](docs/behavior/notifications.md) (inbox + Mattermost DM, email, ntfy, vault log), and [background wakes](docs/behavior/background-wake.md).

See [docs/](docs/index.md) for the full documentation index.

## Quick start

```bash
git clone https://github.com/lmorchard/decafclaw.git
cd decafclaw
uv sync
cp .env.example .env    # then configure LLM provider — see docs/setup/providers.md
make run                 # Run the server (Mattermost, HTTP/Web UI, heartbeat, schedules)
```

See [Installation & Setup](docs/setup/installation.md) for provider configuration, Mattermost bot setup, and all options.

## Development

```bash
make dev       # Auto-restart on file changes
make test      # Run pytest
make fmt       # Format Python with ruff (run before opening a PR)
make check     # Format check + lint + type check (Python + JS)
make vendor    # Rebuild web UI vendor bundle
make config    # Show resolved config values
```

Major features are developed in **dev sessions**, with design artifacts preserved under [`docs/dev-sessions/`](docs/dev-sessions/) (`spec.md`, `plan.md`, `notes.md`).

## License

MIT

Do what you want with it, if you can make sense of it. I barely can, myself, but I'm learning. 😅

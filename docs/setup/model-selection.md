# Model Selection

DecafClaw separates providers (connections and credentials) from model configurations (named provider, model, and per-model policy). It supports automatic model discovery, UI pickers, and per-conversation model switching.

See [LLM Providers](providers.md) for provider setup and field definitions.

## How it works

Providers describe connections and credentials; `model_configs` name a model plus a provider reference. Users choose models per conversation (the agent cannot change its own model — cost control); resolution ladders pick a model from the conversation, agent, and global defaults.

## Configuration

`model_configs` is a policy layer for pinning a provider, model ID, context window, timeout, streaming, reasoning effort, and vision support. Avoid duplicating gateway aliases by hand when discovery already surfaces them.

```json
{
  "providers": {
    "vertex": { "type": "vertex", "project": "my-gcp-project", "region": "global" },
    "openai": { "type": "openai", "api_key": "${OPENAI_API_KEY}" }
  },
  "model_configs": {
    "gemini-flash": { "provider": "vertex", "model": "gemini-3.8-flash" },
    "gpt-4o": { "provider": "openai", "model": "gpt-4o" }
  },
  "default_model": "gemini-flash",
  "auxiliary_model": "gemini-flash-lite"
}
```

At startup and on `model_configs` reload, DecafClaw logs a non-blocking warning for hand-authored entries whose provider is missing or whose `model` ID is absent from a successful discovery catalog.

## Model discovery

- OpenAI-compatible family (`openai-compat`, `openai`, `openai-responses`): queries `GET {base}/models` and normalizes gateway metadata.
- Vertex AI: derives capability metadata from Google's official Markdown docs alternates (`.md.txt` on `docs.cloud.google.com`) via `llm/vertex_docs.py`, cached in `data/{agent_id}/vertex_models_cache.json` with a 24h TTL (`CACHE_TTL_SEC`). The scraper is fail-open: HTTP errors, 404s, or a doc layout change that parses to nothing keep the previous cache, and with no usable cache discovery falls back to the curated static Gemini list in `llm/providers/vertex.py`. Cached models contribute `context_window_size`, `input_modalities`, `reasoning`, and `thinking_levels`; static-list ids keep their live-confirmed status, while docs-only models join unconfirmed (disabled by default). Delete the cache file to force a re-scrape on the next refresh. Refresh the committed parsing fixtures with `uv run python scripts/refresh_vertex_docs_fixtures.py`.

Discovery runs at startup and when you click Refresh in Agent Config → Models. It never polls. Unreachable gateways record an error per provider and keep serving cached entries.

Capability filtering excludes non-chat models (embeddings, image, audio, realtime) and treats unknown capabilities as unsupported. A discovered model lands enabled only when it reports chat, tool support, and context-window metadata, or when it is in the curated Vertex list. Other models land disabled until you opt in.

Discovery state persists in `data/{agent_id}/model_catalog.json`, keyed by `{provider}/{model_id}`. The Models tab toggles entries, sets global pointers (`default_model`, `aux_approval_model`, `reflection_model`, `verifier_model`), and filters by model ID, key, or provider name. Selecting an empty or inherit option clears the pointer.

## Selecting a model

Model selection is user-only. The agent cannot change its own model.

- Web UI: `<model-picker>` in the conversation control strip, mobile conversation menu, or sidebar fallback switches the model for that conversation (`set_model` WebSocket event). Model changes persist as `{"role": "model", "content": "<name>"}` archive entries.
- WebSocket: send `{"type": "set_model", "conv_id": "...", "model": "<name>"}`.
- `delegate_task`: pass `model` to override the child turn model, or omit it to inherit the parent model.
- Skill frontmatter and schedules: set `model` in `SKILL.md` (applies only to `context: fork`) or `SCHEDULE.md`. Unknown model names warn and fall back to the default model.
- Reflection escalation: when [Self-Reflection](../behavior/reflection.md) exhausts retries, the agent suggests switching to a more capable model in the UI.

## Model-resolution ladders

`effective_default_model` and `effective_context_window` live in `src/decafclaw/model_resolution.py`. All other resolvers live in `src/decafclaw/model_catalog.py`:

| Resolver | Ladder (highest first) |
|---|---|
| `effective_default_model` | sidecar `default_model` pointer → `config.json` `default_model` → `""` |
| `effective_turn_model` | active conversation model (if in `model_configs`) → `effective_default_model` → `""` (caller uses `config.llm`) |
| `effective_active_model` | active conversation model verbatim → `effective_default_model` |
| `effective_aux_model` | `auxiliary_model` → active conversation model → `effective_default_model` → `""` |
| `effective_aux_approval_model` | sidecar `aux_approval_model` → `shell.aux_approval_model` → `effective_aux_model` |
| `effective_reflection_model` | sidecar `reflection_model` → `reflection.model` |
| `effective_verifier_model` | sidecar `verifier_model` → `reflection.verifier_model` |
| `effective_judge_model` | selectable verifier → selectable reflection model → `effective_default_model` (only when no reflection model is set) → legacy `reflection.resolved()` |
| `effective_context_window` | named model `context_window_size` → `llm.context_window_size` → `compaction.max_tokens` |

Selecting a reflection judge equal to the active conversation model is allowed with a UI warning. Disabled or removed pointer targets fall back cleanly down the ladder without a restart.

### Context-window resolution

`llm.ensure_model_context_window` enriches model configurations asynchronously before composition:

1. Configured `model_configs.<name>.context_window_size` (always wins)
2. `provider.get_model_info()` (gateway discovery normalized into `ModelInfo` from `max_input_tokens`, `context_length`, or `context_window`)
3. `provider.default_context_window()` (Vertex family prefix table)
4. `effective_context_window` fallback (`llm.context_window_size`, else `compaction.max_tokens` proxy)

Resolved values are cached on the in-memory `ModelConfig`. Failed lookups are negatively cached until the next configuration reload. `context_diagnostics.get_context_window_size` reads the same ladder synchronously.

## Fallback chains

A `model_configs` entry can declare `fallback_models: ["backup-a", "backup-b"]` (#2737). When the active model fails with a retry-exhausted (`LLMRetryExhaustedError`), connection-refused, or quota/billing error **before committing any output** to the stream, the agent tries each fallback in order; the first healthy model completes the turn. Limits:

- Failover applies only while nothing has been streamed to the user for that call. Partial streams keep the existing partial-error handling.
- Each fallback's context window is re-checked before sending; a model whose window cannot hold the request is skipped.
- When every model in the chain fails, the turn settles with an error naming the exhausted chain.
- Circular references (`a → b → a`) terminate: chains flatten breadth-first with a visited set, and config load/reload warns about cycles and unknown names (`validate_fallback_chains`).
- Specialist profiles with explicit `model` preferences only fall back within those preferences; unallowed fallbacks are skipped.
- Model selection stays operator-configured — the agent cannot edit its own fallback chain at runtime.

The reply is attributed to the model that actually answered: `message_complete.last_call` records `model` and `fallback: true`, the archived assistant row carries the same metadata, and the Web UI labels the reply with a fallback badge.

## See also

- [Providers](providers.md)
- [Architecture Overview](../architecture/overview.md)
- Tests: [`tests/test_model.py`](../../tests/test_model.py), [`tests/test_model_catalog.py`](../../tests/test_model_catalog.py), [`tests/test_model_fallback.py`](../../tests/test_model_fallback.py)

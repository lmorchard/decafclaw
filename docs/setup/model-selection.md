# Model Selection

DecafClaw separates **providers** (connections/credentials) from **model configs** (named provider + model + per-model policy) and supports automatic model discovery, UI pickers, and per-conversation model switching.

See [LLM Providers](providers.md) for provider setup and field definitions.

## Configuration

`model_configs` is a policy layer (pinning a provider, model ID, context window, timeout, streaming, reasoning effort, vision capability) — avoid duplicating gateway aliases by hand when discovery already surfaces them.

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

- **OpenAI-compatible family** (`openai-compat`, `openai`, `openai-responses`): queries `GET {base}/models` and normalizes gateway metadata.
- **Vertex AI**: uses a curated static Gemini list in `llm/providers/vertex.py`.

Discovery runs at startup and on **Refresh** in **⚙ Agent Config → Models** (never polled). Unreachable gateways record an error per provider and keep serving cached entries.

**Capability filtering:** non-chat models (embeddings, image, audio, realtime) are excluded. Unknown capabilities are treated as unsupported. A discovered model lands **enabled** only when it reports chat + tool support + context-window metadata (or is in the curated Vertex list); otherwise it lands **disabled** until opted in.

**Catalog sidecar:** State persists in `data/{agent_id}/model_catalog.json` (never written back to `config.json`), keyed `{provider}/{model_id}`. The Models tab toggles entries, sets global pointers (`default_model`, `aux_approval_model`, `reflection_model`, `verifier_model`), and filters by model ID, key, or provider name. Selecting an empty/inherit option clears the pointer.

## Selecting a model

Model selection is **user-only** — the agent cannot change its own model.

- **Web UI:** `<model-picker>` in the conversation control strip, mobile conversation menu, or sidebar fallback switches the model for that conversation (`set_model` WebSocket event). Model changes persist as `{"role": "model", "content": "<name>"}` archive entries.
- **WebSocket:** `{"type": "set_model", "conv_id": "...", "model": "<name>"}`.
- **`delegate_task`:** Optional `model` parameter overrides the child turn's model (otherwise inherits parent).
- **Skill frontmatter / Schedules:** `model` in `SKILL.md` (applies only to `context: fork`) or `SCHEDULE.md`. Unknown model names warn and fall back to the default model.
- **Reflection escalation:** When [Self-Reflection](../behavior/reflection.md) exhausts retries, the agent suggests switching to a more capable model in the UI.

## Model-resolution ladders

`effective_default_model` and `effective_context_window` live in the leaf `src/decafclaw/model_resolution.py`; all other resolvers live in `src/decafclaw/model_catalog.py`:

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
| `effective_context_window` | named model's `context_window_size` → `llm.context_window_size` → `compaction.max_tokens` |

Selection of a reflection judge equal to the active conversation model is permitted with a UI warning. Disabled or removed pointer targets fall back cleanly down the ladder without a restart.

### Context-window resolution

`llm.ensure_model_context_window` enriches model configs asynchronously before composition:

1. Configured `model_configs.<name>.context_window_size` (always wins)
2. `provider.get_model_info()` (gateway discovery normalized into `ModelInfo` from `max_input_tokens`, `context_length`, or `context_window`)
3. `provider.default_context_window()` (Vertex family prefix table)
4. `effective_context_window` fallback (`llm.context_window_size`, else `compaction.max_tokens` proxy)

Resolved values are cached on the in-memory `ModelConfig`; failed lookups are negatively cached until the next config reload. `context_diagnostics.get_context_window_size` reads the same ladder synchronously.

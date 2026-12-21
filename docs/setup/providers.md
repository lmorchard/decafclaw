# LLM Providers

DecafClaw talks directly to LLM provider APIs without a proxy. Each provider handles its own authentication, request translation, and response normalization.

## Provider types

### Vertex AI (`vertex`)

This provider connects directly to Google Gemini models through the native Gemini REST API.

```json
{
  "providers": {
    "vertex": {
      "type": "vertex",
      "project": "my-gcp-project",
      "region": "global"
    }
  },
  "model_configs": {
    "gemini-flash": { "provider": "vertex", "model": "gemini-3.8-flash" },
    "gemini-pro": { "provider": "vertex", "model": "gemini-4-argon" }
  }
}
```

- Local development authentication (ADC): run `gcloud auth application-default login`, and re-run it when tokens expire.
- Server authentication (service account): create a GCP service account with `roles/aiplatform.user`, download its JSON key, and set `"service_account_file": "/etc/decafclaw/vertex-sa.json"` on the provider or `GOOGLE_APPLICATION_CREDENTIALS` in the environment.
- Regions: use `"region": "global"` (which dispatches to `aiplatform.googleapis.com`) unless you need regional data residency (`us-central1`, `us-east4`, `europe-west1`). Newer Gemini models are often available only on the global endpoint.
- **Model capability metadata** (context window, modalities, reasoning/thinking levels) is derived from Google's official `.md.txt` docs pages and cached under `data/{agent_id}/vertex_models_cache.json`; discovery falls back to a curated static list when the cache is unusable. See [Model selection → Model discovery](model-selection.md#model-discovery).

#### Grounding and caching

- **Google Search grounding** is opt-in per model config: `"google_search": true`. The request appends a `googleSearch` tool alongside the function declarations, so grounding composes with the normal tool loop rather than replacing it. When Vertex returns `groundingMetadata`, its `groundingChunks` sources are normalized to `citations: [{ uri, title }]` on the response, archived with the assistant row, and rendered as a **Sources** list in the web UI. Other providers reject `google_search`. This is model-side search using Google's index with no tool round-trip; the `tabstack` skill remains the choice when we need page extraction, multi-source research, or browser automation.
- **Implicit context caching is already on.** Gemini caches a stable request prefix server-side and bills the hit as `cachedContentTokenCount`; repeated identical prefixes report ~85% cached tokens from the second request onward. We read that into `usage.cached_tokens`, the context meter, and the `llm_cached_prompt_ratio` gauge. **Explicit caches (`cachedContents`) are deliberately not implemented**: implicit caching needs no lifecycle management and captures most of the benefit. Revisit only if measurement shows implicit hits are insufficient or a non-prefix payload must be cached.
- A prompt-prefix change (a tool-schema rewrite, a system-prompt edit) resets the cache once. Watch `llm_cached_prompt_ratio` after such a deploy to confirm hits re-form.
- **Inline documents** (PDF and verified text formats) reach Gemini as `inlineData` parts. Images take the same path. Audio and video are still dropped to text placeholders: the API accepts a `file_data` payload, but end-to-end reading was never confirmed, so they stay outside the declared capability set until verified.

### OpenAI Responses (`openai-responses`)

This provider uses `/v1/responses` for OpenAI reasoning models with function tools.

```json
{
  "providers": {
    "openai": { "type": "openai-responses", "api_key": "${OPENAI_API_KEY}" }
  },
  "model_configs": {
    "luna": {
      "provider": "openai",
      "model": "gpt-6-luna",
      "reasoning_effort": "medium"
    }
  },
  "default_model": "luna"
}
```

- The provider does not read `OPENAI_API_KEY` from the environment automatically unless you reference `${OPENAI_API_KEY}` or set `api_key` directly.
- `url` accepts a base URL (`https://api.openai.com/v1`) or a full `/responses` endpoint. Embeddings use `/embeddings` on the same base path.
- `reasoning_effort` accepts `null` (model default), `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max`. Other provider types reject this setting.
- Requests set `store: false` and ask for encrypted reasoning items. Output items (including assistant `phase`) are archived and replayed only when provider name, endpoint, and model match. Other providers see visible text and tool history.
- OpenAI-hosted tools, hosted conversations, and background Responses are out of scope.

### OpenAI Chat Completions (`openai`)

This provider connects directly to `/v1/chat/completions` as a thin subclass of `openai-compat`. Set `api_key` in the provider entry, because it does not read `OPENAI_API_KEY` automatically. Set `url` for custom endpoints such as Azure OpenAI.

### OpenAI-compatible (`openai-compat`)

Use this provider for LiteLLM, Ollama, vLLM, OpenRouter, or any OpenAI-compatible endpoint (`"litellm"` is an accepted type alias).

```json
{
  "providers": {
    "local": {
      "type": "openai-compat",
      "url": "http://localhost:11434/v1/chat/completions",
      "api_key": "ollama"
    }
  },
  "model_configs": {
    "llama": { "provider": "local", "model": "llama3.2" }
  }
}
```

Legacy configurations with an `llm` block and no `providers` block auto-migrate in memory to a `"default"` `openai-compat` provider.

## Multiple providers and configuration fields

You can configure multiple providers at the same time and switch between models in the [Web UI](../interfaces/web-ui.md#model-picker) (see [Model Selection](model-selection.md)).

### Provider fields (`providers.<name>`)

| Field | Type | Providers | Description |
|---|---|---|---|
| `type` | str | all | `"vertex"`, `"openai-responses"`, `"openai"`, or `"openai-compat"` (`"litellm"` alias) |
| `api_key` | str | openai-responses, openai, openai-compat | API key (secret; prefer `${VAR}` reference) |
| `url` | str | openai-responses, openai, openai-compat | Base URL or API endpoint |
| `project` | str | vertex | GCP project ID |
| `region` | str | vertex | GCP region (such as `global` or `us-central1`) |
| `service_account_file` | str | vertex | Path to service account JSON key file |

### Model configuration fields (`model_configs.<name>`)

| Field | Type | Default | Description |
|---|---|---|---|
| `provider` | str | required | Key into `providers` |
| `model` | str | required | Provider model identifier |
| `context_window_size` | int | `0` | Context window tokens (`0` uses auto-discovery or defaults, else `compaction.max_tokens`) |
| `timeout` | int | `300` | HTTP timeout in seconds |
| `streaming` | bool | `true` | Enable streaming responses |
| `reasoning_effort` | str \| null | `null` | `openai-responses` reasoning effort |
| `supports_vision` | bool \| null | `null` | Tri-state vision capability (`false` replaces images with omission notices) |
| `google_search` | bool | `false` | Vertex only: enable Google Search grounding and carry its citations to the transcript |
| `presence_penalty` | float \| null | `null` | Sampler penalty forwarded by openai-compat providers; finite float in `[-2.0, 2.0]`. Mitigates token-repetition loops on local MoE models (#2436) |
| `frequency_penalty` | float \| null | `null` | Sampler penalty forwarded by openai-compat providers; finite float in `[-2.0, 2.0]`. See `presence_penalty` (#2436) |
| `fallback_models` | list[str] | `[]` | Ordered backup model names tried when this model fails with a retry-exhausted, quota, or connection error before committing output (#2737). See [Model selection](model-selection.md#fallback-chains) |

## How it works

The provider layer lives in `src/decafclaw/llm/`:
- `types.py`: `Provider` protocol (`complete()`, `embed()`, `inline_document_mime_types`).
- `registry.py`: provider registry initialized at startup and rebuilt on configuration reload.
- `providers/openai_compat.py`, `openai.py`, `openai_responses.py`, `vertex.py`: wire adapters.
- `providers/schema_canonical.py`: shared lossless JSON-Schema canonicalizer.
- `inline_documents.py`: per-provider inline document degradation.

All providers normalize responses to the same internal format (`content`, `tool_calls`, `role`, `usage`).

## Tool schema adaptation

Tool parameter schemas stay as canonical JSON Schema in the registry. Each provider derives its own wire copy without mutating the canonical object.

- Vertex emits `parametersJsonSchema` (full JSON Schema) instead of the restricted `parameters` protobuf. Normalization in `vertex.py` moves `$defs` and `definitions` to root `defs` (`#/defs/Name`), cuts reference cycles through required properties, `additionalProperties`, or `minItems`-forced arrays into inert stubs, and drops unresolvable external `$ref`s. `tests/test_vertex_schema_contract.py` validates every emitted declaration against `tests/data/vertex_discovery_v1.json` (refresh with `uv run python scripts/refresh_vertex_discovery_doc.py`).
- OpenAI-family adapters run `schema_canonical.canonicalize_tools()` without model-ID heuristics. It collapses uniform `prefixItems: [A, A, ...]` tuples into `items: A` when `items` is absent with `items: false` and matching `maxItems`, or when `items` is already `A`. Non-collapsible tuples log a diagnostic and pass through unchanged. `tests/test_schema_canonical.py` verifies equivalence against `jsonschema`.
- Validation boundary: `execute_tool` binds Python function signatures (`Expected parameters: ...`) rather than running JSON-Schema validation. Each tool body validates its own arguments.

## Integration tests

```bash
make test-integration    # Real provider API calls (requires credentials; skipped otherwise)
make test                # Unit tests only (skips integration)
make test-all            # All tests
uv run pytest tests/test_responses_integration.py -m integration -n 0  # Responses API tests
```

## Configuration

Provider connections and model references are configured under the `providers` and `model_configs` groups — see [Configuration — providers & model_configs](../setup/config.md#providers--model_configs).

## See also

- [Model Selection](model-selection.md)
- [Configuration Reference](config.md)
- Tests: [`tests/test_provider_registry.py`](../../tests/test_provider_registry.py)

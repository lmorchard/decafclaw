# LLM Providers

DecafClaw talks directly to LLM provider APIs without a proxy. Each provider handles its own auth, request translation, and response normalization.

## Provider types

### Vertex AI (`vertex`)

Direct access to Google's Gemini models via the native Gemini REST API.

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

- **Local dev auth (ADC):** `gcloud auth application-default login` (re-run when tokens expire).
- **Server auth (service account):** Create a GCP service account with `roles/aiplatform.user`, download its JSON key, and set `"service_account_file": "/etc/decafclaw/vertex-sa.json"` on the provider or `GOOGLE_APPLICATION_CREDENTIALS` in the environment.
- **Regions:** Use `"region": "global"` (dispatches to `aiplatform.googleapis.com`) unless you need data residency (`us-central1`, `us-east4`, `europe-west1`). Newer Gemini models are often global-only.

### OpenAI Responses (`openai-responses`)

Uses `/v1/responses` for OpenAI reasoning models with function tools.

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

- Does not auto-read `OPENAI_API_KEY` from env unless referenced via `${OPENAI_API_KEY}` (or set directly).
- `url` accepts a base URL (`https://api.openai.com/v1`) or full `/responses` endpoint. Embeddings use `/embeddings` on the same base path.
- `reasoning_effort`: `null` (model default), `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`. Rejected on other provider types.
- Requests use `store: false` and request encrypted reasoning items. Output items (including assistant `phase`) are archived and replayed only when provider name, endpoint, and model match; other providers see visible text and tool history.
- OpenAI-hosted tools, hosted conversations, and background Responses are out of scope.

### OpenAI Chat Completions (`openai`)

Direct OpenAI `/v1/chat/completions` access. Thin subclass of `openai-compat`. Set `api_key` in the provider entry (does not auto-read `OPENAI_API_KEY`). Set `url` for custom endpoints such as Azure OpenAI.

### OpenAI-compatible (`openai-compat`)

For LiteLLM, Ollama, vLLM, OpenRouter, etc. (`"litellm"` is accepted as a type alias).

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

Legacy configs with an `llm` block and no `providers` block auto-migrate in memory to a `"default"` `openai-compat` provider.

## Multiple providers & config fields

Configure multiple providers simultaneously and switch between models in the [Web UI](../interfaces/web-ui.md#model-picker) (see [Model Selection](model-selection.md)).

### Provider fields (`providers.<name>`)

| Field | Type | Providers | Description |
|-------|------|-----------|-------------|
| `type` | str | all | `"vertex"`, `"openai-responses"`, `"openai"`, or `"openai-compat"` (`"litellm"` alias) |
| `api_key` | str | openai-responses, openai, openai-compat | API key (secret; prefer `${VAR}` ref) |
| `url` | str | openai-responses, openai, openai-compat | Base URL or API endpoint |
| `project` | str | vertex | GCP project ID |
| `region` | str | vertex | GCP region (e.g. `global`, `us-central1`) |
| `service_account_file` | str | vertex | Path to service account JSON key file |

### Model config fields (`model_configs.<name>`)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `provider` | str | required | Key into `providers` |
| `model` | str | required | Provider model identifier |
| `context_window_size` | int | `0` | Context window tokens (`0` = auto-discover / defaults, else `compaction.max_tokens`) |
| `timeout` | int | `300` | HTTP timeout in seconds |
| `streaming` | bool | `true` | Enable streaming responses |
| `reasoning_effort` | str \| null | `null` | `openai-responses` reasoning effort |
| `supports_vision` | bool \| null | `null` | Tri-state vision capability (`false` replaces images with omission notices) |

## Architecture

`src/decafclaw/llm/`:
- `types.py` — `Provider` protocol (`complete()`, `embed()`, `inline_document_mime_types`)
- `registry.py` — provider registry, initialized at startup and rebuilt on config reload
- `providers/openai_compat.py`, `openai.py`, `openai_responses.py`, `vertex.py` — wire adapters
- `providers/schema_canonical.py` — shared lossless JSON-Schema canonicalizer
- `inline_documents.py` — per-provider inline document degradation

All providers normalize responses to the same internal format (`content`, `tool_calls`, `role`, `usage`).

## Tool schema adaptation

Tool parameter schemas are canonical JSON Schema in the registry. Each provider derives its own wire copy without mutating the canonical object:

- **Vertex** emits `parametersJsonSchema` (full JSON Schema) instead of the restricted `parameters` protobuf. Normalization (`vertex.py`) relocates `$defs`/`definitions` to root `defs` (`#/defs/Name`), cuts reference cycles through required properties / `additionalProperties` / `minItems`-forced arrays into inert stubs, and drops unresolvable external `$ref`s. `tests/test_vertex_schema_contract.py` validates every emitted declaration against `tests/data/vertex_discovery_v1.json` (refresh with `uv run python scripts/refresh_vertex_discovery_doc.py`).
- **OpenAI-family adapters** run `schema_canonical.canonicalize_tools()` (model-agnostic; no model-ID heuristics). It losslessly collapses uniform `prefixItems: [A, A, ...]` tuples into `items: A` when `items` is absent with `items: false` + matching `maxItems` or already `A`; non-collapsible tuples log a diagnostic and pass through unchanged. Verified against `jsonschema` in `tests/test_schema_canonical.py`.
- **Validation boundary:** `execute_tool` binds Python function signatures (`Expected parameters: ...`) rather than running JSON-Schema validation; argument validation lives in each tool body.

## Integration tests

```bash
make test-integration    # real provider API calls (requires credentials; skipped otherwise)
make test                # unit tests only (skips integration)
make test-all            # everything
uv run pytest tests/test_responses_integration.py -m integration -n 0  # Responses API tests
```

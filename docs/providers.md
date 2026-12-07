# LLM Providers

DecafClaw talks directly to LLM provider APIs — no proxy required. Each provider handles its own auth, request format, and response normalization.

## Provider types

### Vertex AI (Gemini)

Direct access to Google's Gemini models via Vertex AI. Uses native Gemini REST API (not OpenAI-compatible), so you see exactly what the model receives.

```json
{
  "providers": {
    "vertex": {
      "type": "vertex",
      "project": "my-gcp-project",
      "region": "us-central1"
    }
  },
  "model_configs": {
    "gemini-flash": { "provider": "vertex", "model": "gemini-3.8-flash" },
    "gemini-pro": { "provider": "vertex", "model": "gemini-4-argon" }
  }
}
```

**Auth: Application Default Credentials (ADC)**

For local development:

```bash
gcloud auth application-default login
```

This opens a browser for OAuth. The token expires periodically — re-run when you get auth errors.

**Auth: Service account (for servers)**

For persistent deployments (no browser), use a service account JSON key file:

1. Go to [GCP Console → IAM → Service Accounts](https://console.cloud.google.com/iam-admin/serviceaccounts)
2. Select your project (e.g., `my-gcp-project`)
3. Click **Create Service Account**
4. Name it (e.g., `decafclaw-llm`)
5. Grant the role **Vertex AI User** (`roles/aiplatform.user`)
6. Click the service account → **Keys** → **Add Key** → **Create new key** → **JSON**
7. Save the downloaded JSON file securely (e.g., `/etc/decafclaw/vertex-sa.json`)

Then configure:

```json
{
  "providers": {
    "vertex": {
      "type": "vertex",
      "project": "my-gcp-project",
      "region": "us-central1",
      "service_account_file": "/etc/decafclaw/vertex-sa.json"
    }
  }
}
```

Or set the env var (works without config changes):

```bash
export GOOGLE_APPLICATION_CREDENTIALS=/etc/decafclaw/vertex-sa.json
```

**Regions:** Gemini models are available in `us-central1`, `us-east4`, `europe-west1`, and others. Check [Vertex AI regions](https://cloud.google.com/vertex-ai/generative-ai/docs/learn/locations) for availability.

Set `"region": "global"` to use the multi-region global endpoint. Newer Gemini models are often global-only and 404 on every regional endpoint, so `global` is the safer default unless you have a data-residency requirement. Note that `global` is a *location*, not a host prefix — the provider dispatches it to `aiplatform.googleapis.com` rather than `global-aiplatform.googleapis.com` (which does not exist).

### OpenAI Responses (`openai-responses`)

Use this provider for OpenAI reasoning models with DecafClaw's function tools.
It uses `/v1/responses`; the existing `openai` provider uses Chat Completions.

```json
{
  "providers": {
    "openai": { "type": "openai-responses", "api_key": "sk-..." }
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

Set the key explicitly in the provider configuration. Like `openai`, this
provider does not automatically read `OPENAI_API_KEY`. Merge the entries into
`data/{agent_id}/config.json`, restart, and select the model in the conversation
picker (an existing conversation may retain its previous selection).

`url` accepts a base URL such as `https://api.openai.com/v1` or a full
`/responses` endpoint. If your key requires a regional hostname, set it there;
for example, `https://us.api.openai.com/v1/responses`. Embeddings use the same
base path with `/embeddings`.

`reasoning_effort` is optional. Omit it or set it to `null` to use the model's
default. Accepted values are `none`, `minimal`, `low`, `medium`, `high`, `xhigh`,
and `max`; support varies by model, and the API reports unsupported combinations.
DecafClaw rejects this setting on other provider types instead of silently
ignoring it. For an existing model entry, the CLI supports:

```bash
decafclaw config set model_configs.luna.reasoning_effort low
decafclaw config set model_configs.luna.reasoning_effort null
```

Requests use `store: false` and explicitly request encrypted reasoning items.
Ordered output items, including assistant phase, are archived alongside visible
history and replayed only for the same provider name, endpoint, and model. Other
providers see visible text and tool history. Switching back can reuse unchanged
items still in the working history. Compaction removes replay metadata with the
summarized messages; cleared tool results remain cleared. Browser chat history
does not include opaque replay metadata.

Both streaming modes support text, image attachments, parallel function calls,
and refusals. Tools still run through DecafClaw's execution and approval system.
OpenAI-hosted tools, hosted conversations, and background Responses are outside
this provider's scope. Incomplete, failed, or interrupted responses cannot
execute tools.

See [OpenAI's Responses migration guide](https://developers.openai.com/api/docs/guides/migrate-to-responses)
and [reasoning guidance](https://developers.openai.com/api/docs/guides/reasoning).

### OpenAI Chat Completions (`openai`)

Direct access to OpenAI's API.

```json
{
  "providers": {
    "openai": {
      "type": "openai",
      "api_key": "sk-..."
    }
  },
  "model_configs": {
    "gpt-4o": { "provider": "openai", "model": "gpt-4o" },
    "gpt-4o-mini": { "provider": "openai", "model": "gpt-4o-mini" }
  }
}
```

The `api_key` must be set in the provider config — the provider does not auto-detect `OPENAI_API_KEY` from the environment. To keep secrets out of `config.json`, use the `env` section to load from `.env`:

```json
{
  "providers": {
    "openai": { "type": "openai", "api_key": "sk-..." }
  }
}
```

**Custom base URL:** Set `"url"` to point to an OpenAI-compatible endpoint other than `api.openai.com` (e.g., Azure OpenAI).

### OpenAI-compatible (`openai-compat`)

For any OpenAI-compatible endpoint: LiteLLM proxy, Ollama, vLLM, OpenRouter, etc.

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

This is also the fallback for legacy configs — if you have an `llm` section but no `providers`, a "default" openai-compat provider is auto-created from `llm.url` and `llm.api_key`.

## Multiple providers

You can configure multiple providers simultaneously and assign different models to each:

```json
{
  "providers": {
    "vertex": { "type": "vertex", "project": "my-project", "region": "us-central1" },
    "openai": { "type": "openai", "api_key": "sk-..." },
    "ollama": { "type": "openai-compat", "url": "http://localhost:11434/v1/chat/completions" }
  },
  "model_configs": {
    "gemini-flash": { "provider": "vertex", "model": "gemini-3.8-flash" },
    "gpt-4o": { "provider": "openai", "model": "gpt-4o" },
    "llama-local": { "provider": "ollama", "model": "llama3.2" }
  },
  "default_model": "gemini-flash"
}
```

Users can switch between these via the web UI dropdown.

## Model config fields

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `provider` | string | required | Key into `providers` dict |
| `model` | string | required | Model name for the provider |
| `context_window_size` | int | 0 | Context window in tokens (0 = discover from the provider, else compaction_max_tokens) |
| `timeout` | int | 300 | HTTP timeout in seconds |
| `streaming` | bool | true | Use streaming responses |
| `reasoning_effort` | string or null | null | Responses reasoning effort; omitted/null uses the model default |

## Provider config fields

| Field | Type | Providers | Description |
|-------|------|-----------|-------------|
| `type` | string | all | `"vertex"`, `"openai-responses"`, `"openai"`, or `"openai-compat"` (alias: `"litellm"`) |
| `api_key` | string | openai-responses, openai, openai-compat | API key (secret, masked in config show) |
| `url` | string | openai-responses, openai, openai-compat | Base URL or API endpoint |
| `project` | string | vertex | GCP project ID |
| `region` | string | vertex | GCP region (default: `us-central1`) |
| `service_account_file` | string | vertex | Path to service account JSON key file |

## Architecture

The provider abstraction lives in `src/decafclaw/llm/`:

- `types.py` — `Provider` protocol defining `complete()` and `embed()` methods
- `registry.py` — Named provider registry, initialized from config at startup
- `providers/openai_compat.py` — OpenAI-compat provider (httpx + SSE)
- `providers/openai.py` — Direct OpenAI (thin subclass of openai-compat)
- `providers/openai_responses.py` — OpenAI Responses wire adapter and stateless output-item replay
- `providers/vertex.py` — Native Gemini REST API with ADC/service account auth; tool schemas go out as `parametersJsonSchema` (see below)

All providers normalize responses to the same internal format (`content`, `tool_calls`, `role`, `usage`). Tool definitions are sent in each provider's native format — OpenAI envelope for openai-compat/openai, `FunctionDeclaration` for Vertex/Gemini.

## Tool schema adaptation

Tool parameter schemas are canonical JSON-Schema in the registry. Each provider derives its own wire copy; none mutate the canonical object (pinned in `tests/test_openai_compat_schema_passthrough.py`).

**Vertex emits `parametersJsonSchema`, not `parameters`.** Vertex's `FunctionDeclaration` declares both fields:

- `parameters` — a 25-field OpenAPI-3.0-ish protobuf (`GoogleCloudAiplatformV1Schema`). It rejects any keyword outside that set with HTTP 400 `Unknown name "X"`. Adapting schemas to it required a **denylist**, which was patched at least three times (#424 `$schema`, then `const`/`exclusiveMinimum`/`not`) and was permanently one MCP server behind.
- `parametersJsonSchema` — typed `any`, "in JSON Schema format". Accepts the full spec, including `const`, `oneOf`/`allOf`, `exclusiveMinimum`, `not`, `$schema`, boolean `items`, list-valued `type`, and `prefixItems`.

Since #2254 the provider uses `parametersJsonSchema` and the denylist is gone. Normalization now does only what is required by Vertex's *dialect*, never by keyword:

1. **Relocates definition blocks.** `$defs`/`definitions` become a root `defs` map, and `$ref` becomes `ref: "#/defs/Name"`. Nested definition blocks are hoisted and renamed if a name would collide, because `defs` is only legal at the root.
2. **Cuts required-field reference cycles.** Vertex accepts a ref loop only when it can terminate: through an optional property, a nullable branch, or a potentially-empty array. A loop through a required property, an `additionalProperties` map, or a `minItems`-forced array fails the entire request. Only those unsafe loops are cut, and the looping edge becomes an inert stub (`recursive; nested structure elided`) so the outer shape still reaches the model.
3. **Drops refs Vertex cannot resolve.** A non-local or dangling `$ref` is reported in diagnostics and removed, keeping any sibling keys (`description`) so the parameter stays present but unconstrained.

Diagnostics are logged once per tool name at warning level (then debug), so a schema that needed structural repair is visible without spamming every request.

**The local guard is load-bearing, not optional.** Because `parametersJsonSchema` is typed `any`, Google validates nothing about our schemas — a malformed declaration fails only at request time, or silently produces a model calling tools with wrong arguments. `tests/test_vertex_schema_contract.py` therefore validates every emitted declaration against Google's own published contract, read from a committed slice of the discovery document (`tests/data/vertex_discovery_v1.json`, 10 KB, no network needed in CI). Refresh it with `uv run python scripts/refresh_vertex_discovery_doc.py`.

That guard has two non-obvious requirements, both of which make a naive version fail open:

- **`additionalProperties: false` on every symbol.** JSON Schema ignores unknown keywords; protobuf rejects them. Without closing the symbol definitions the guard accepts every invalid declaration.
- **Discovery documents are not valid JSON Schema.** `type: "any"` is a Google pseudo-type, `$ref` holds a bare type name rather than a pointer, and enums are proto names (`OBJECT`) where the wire takes lowercase (`object`).

**OpenAI-family adapters canonicalize, then pass through.** All three derive a wire copy through `schema_canonical.canonicalize_tools()`: `openai-compat` (streaming and non-streaming) and `openai-responses` (which additionally deep-copies each function entry and adds the `strict` flag). The canonicalizer performs only re-encodings that are true for every backend, so the copy it returns is semantically identical on all of them:

- **Uniform tuple → `items`.** `prefixItems: [A, A, A]` with matching bounds becomes `items: A` plus those bounds. This is required because Gemini does not implement tuple validation, and a Gemini-fronting gateway (Otari fronting `vertex/google/*`) rejects the whole request with `Input should be a valid dictionary or object to extract fields from` (#2261). The rewrite is conditional and lossless — see below.
- **Anything else is left alone.** A tuple that cannot be collapsed without changing meaning is reported as a diagnostic and sent unchanged, because silently narrowing a tool's contract is worse than a visible failure.

**The lossless conditions, stated precisely.** A uniform tuple collapses only when every `prefixItems` entry is structurally identical *and* either (a) `items` is absent-but-derived from `items: false` with `maxItems` equal to the tuple length, or (b) `items` is already that same schema. Cases that must not collapse, and do not:

| Shape | Why it cannot collapse |
|---|---|
| Non-uniform entries | `items` permits any value at every index; the tuple forces a different type per position |
| No `items` key | Absent `items` allows trailing values; `items: A` rejects them |
| `items` differs from the entries | The trailing constraint is not the per-position constraint |
| `items: false` with `maxItems != len(prefixItems)` | Self-contradictory bounds; no single `items` + bound reproduces it |

Only the first row is genuinely inexpressible without a backend-specific decision; it does not occur in the current tool surface. `tests/test_schema_canonical.py` proves the equivalence by enumerating candidate instances and asserting the original and canonical schemas classify each identically using the `jsonschema` reference implementation — the claim is checked, not asserted in prose.

**No code path picks a schema shape from a model id.** An earlier proposal was to key normalization off the `vertex:` prefix. That infers a remote backend's capability from an arbitrary string, and a gateway's routing is not client-visible. The unconditional canonicalization above needs no such guess; `tests/test_schema_canonical.py` pins that the canonicalizer takes no model argument.

**Validation boundary.** Description text is guidance, not enforcement: tool dispatch (`execute_tool`) does not validate arguments against the schema. Enforcement lives in each tool's own body, and the only dispatch-level failure mode is Python signature binding — a missing or misspelled parameter surfaces as an `Expected parameters: …` error. Pinned in `tests/test_dispatch_validation_boundary.py`.

## Integration tests

```bash
make test-integration    # run provider integration tests
make test                # unit tests only (skips integration)
make test-all            # everything
```

Integration tests require credentials (ADC for Vertex, `OPENAI_API_KEY` in `.env` for OpenAI). Tests are auto-skipped when credentials are unavailable.

For the bounded Luna Responses tests, set `OPENAI_API_KEY` in `.env` and run:

```bash
uv run pytest tests/test_responses_integration.py -m integration -n 0
```

These tests exercise an image and two tool iterations in both streaming modes,
with a 2,048-output-token cap per response. Set `OPENAI_RESPONSES_URL` for a
regional test endpoint if required. This variable applies to the tests; runtime
connections use the provider's `url` field in `config.json`.

# #2335 — Vertex Gemini `MALFORMED_RESPONSE` spike

Date: 2026-12-08
Scope: read-only investigation of `src/decafclaw/llm/providers/vertex.py`,
`google-genai` fit, and follow-up recommendations. No production code changed.

## Environment limit

This checkout has **no Vertex ADC credentials**: `GOOGLE_APPLICATION_CREDENTIALS`
is unset and `~/.config/gcloud/application_default_credentials.json` does not
exist. All live `:streamGenerateContent` / `:generateContent` checks are
therefore still required with ADC access. The SDK evaluation below is offline:
it installs `google-genai==3.8.0` into a throwaway venv and drives it with a
mocked `httpx2` transport. The project venv and repository were not modified.

Current checkout: branch `issue-2335-spike-llm-vertex-root-cause-gemini-malfo`
from `origin/main` (`d394562a`). `vertex.py` is 1,238 lines; the three focused
Vertex test files contain 59 tests and all pass (`103 passed` including the
shared retry/stream/inline-document tests).

## TL;DR

- The request translator has several **confirmed Gemini-3 round-trip gaps** that
  are plausible contributors to long, post-tool-call failures:
  1. thinking / thought parts are never sent back;
  2. `thoughtSignature` is captured only on `functionCall` parts — a signature
     on a text or thought part is dropped entirely;
  3. the server's `functionCall.id` is discarded, replaced with a random
     `call_…` id, and never echoed on either the call or the response;
  4. an assistant turn with no text/tool calls is omitted, which can leave two
     consecutive `user` contents in `contents`.
- With 253 full-schema tool declarations and 365k–538k prompt tokens, every
  turn also sends a very large tool catalog. That is model-side pressure, not a
  malformed HTTP body, but it plausibly amplifies malformed generations.
- `MALFORMED_RESPONSE` is an HTTP 200 finish reason, so the provider retry path
  (429/5xx) never sees it; the agent retries once with an **identical** request.
- The official `google-genai` SDK (3.8.0) is a good fit: async streaming,
  tenacity-backed retry hooks, typed `thought_signature` / function-call ids,
  `parameters_json_schema`, `thinkingConfig`, embeddings, and Python 3.13 all
  work. It does **not** make the model stop returning `MALFORMED_RESPONSE`; it
  removes our own translation as a variable.
- **Recommendation: (A) migrate to `google-genai`, but land narrow `vertex.py`
  safeguards first.** The safeguards are small, testable, and let us measure
  whether the round-trip gaps are the trigger before committing to the larger
  provider rewrite. A live ADC repro remains the missing evidence.

## 1. Request-translation audit (`vertex.py`)

### Confirmed offline

Running `_build_request_body` / `_parse_response` directly on the current code
shows the following.

**1. Thinking-only assistant turns are dropped, producing consecutive
`user` contents.** `_build_request_body` (line 1064) ignores
`msg["thinking"]`; an assistant row with empty `content` and no tool calls
produces `parts == []` and is skipped (lines 1096–1113). Reproduction:

```text
input:  user "first"; assistant content="" thinking="hidden thought"; user "second"
output: [{"role":"user","parts":[{"text":"first"}]},
         {"role":"user","parts":[{"text":"second"}]}]
```

Gemini multi-turn requests are expected to alternate `user` / `model`. An empty
assistant row is exactly what `_handle_no_tool_calls` archives after a second
empty completion (`src/decafclaw/agent.py`), so one `MALFORMED_RESPONSE` can
poison later turns by removing the model turn from history. This is also part
of #2336's visible-error work, but the wire-level alternation guard belongs in
this provider or in shared history assembly.

**2. `thoughtSignature` is only harvested from `functionCall` parts.**
`_thought_signature` (line 371) is called from `_parse_response` and
`_VertexStreamState.process_chunk` only inside the `functionCall` branch. A
signature attached to a text part is ignored:

```text
input part: {"text":"answer","thoughtSignature":"text-sig"}
parsed:     {"content":"answer","thinking":None,"tool_calls":None}
```

`assistant_message` (`llm/history.py`) preserves `thinking` text but has no
place for a text-part signature, and `_build_request_body` never emits a
`thought` part. Gemini 3 thought signatures are required to round-trip; the SDK
exposes `Part.thought_signature` specifically for this.

**3. Function-call ids are not round-tripped.**
`_tool_call_from_fc` (line 387) invents `call_<uuid>` and ignores the server's
`functionCall.id`. `_build_request_body` then emits:

```json
{"functionCall": {"name": "search", "args": {"q": "x"}},
 "thoughtSignature": "sig-z"}
...
{"functionResponse": {"name": "search", "response": {"ok": 1}}}
```

Neither side carries the server id. Vertex/Gemini 3 can return a function-call
`id` and expects the matching `functionResponse.id`; parallel calls (or a
repeated tool name) are then associated only by name/order. This is a concrete
degenerate case worth fixing regardless of migration.

**4. `thoughtsTokenCount` is dropped.** `_parse_usage` and the streaming usage
path keep prompt/completion/total/cached, but not `thoughtsTokenCount` (or
tool-use token counts). The incident's signature — zero text/tool parts with
only thoughts tokens — is therefore not visible in the app's own usage data.

**5. Thinking control is absent.** `_generation_config` (line 1044) maps only
temperature/topP/maxOutputTokens/stopSequences. Neither `thinkingConfig` nor
`thinkingLevel` is sent, so the model uses its native default. #2319 tracks the
full capability-aware feature, but even a diagnostic `thinkingLevel` override
would let us test whether default thinking contributes to the failures.

**6. `MALFORMED_RESPONSE` is not retried or adapted.** `_complete_streaming`
uses `run_with_retries` (line 236), which retries only `RetryableError`
(429/5xx). `MALFORMED_RESPONSE` is HTTP 200 and is returned to the agent as
`finish_reason == "malformed_response"`. The agent's empty-response path retries
once immediately with the same history and same 253 tools, which is likely to
reproduce the same malformed generation.

### Other translation risks

- **Tool-catalog scale.** Every request re-sends all function declarations
  (`parametersJsonSchema`, full JSON Schema). The observed session had 253
  active tools at 365k–538k prompt tokens. `parametersJsonSchema` deliberately
  has no Google-side validation, so a single unusual MCP schema also reaches
  the model unvalidated. Existing deferred-tool/tool-search machinery (#1051)
  is the natural mitigation; a request-size/tool-count diagnostic would show
  whether the malformed turns cluster at a threshold.
- **Response merging edge.** Tool responses merge only when the previous
  message's **first** part is `functionResponse` (lines 1137–1145). A user
  message with a text part first, or an interleaved synthetic user note, can
  produce a second consecutive user content instead of one merged turn.
- **Empty tool name.** If `tool_call_id` is absent from the lookup and the tool
  message has no `name`, `functionResponse.name` becomes `""`. That is a
  request-level error rather than a malformed generation, but it is easy to
  hit with restored/compacted history and should be logged loudly.
- **No alternation/merge guard.** The translator does not coalesce adjacent
  same-role contents before sending, so any history producer can create an
  invalid sequence.

### Live repro status

Not run. A minimal repro needs ADC and should isolate four variables:
context size (short vs ~400k), tool count (0 vs ~250), a post-tool-call
continuation, and signature/thinking round-trip on vs off. Until that runs, the
round-trip gaps above are strong suspects, not a proven single root cause.

## 2. `google-genai` SDK fit

Evaluated `google-genai==3.8.0` (current PyPI resolution on 2026-12-08) in a
disposable Python 3.13.5 venv.

### Dependency and compatibility

- `Requires-Python >=3.11`; imports and runs on 3.13.5.
- `uv pip install --dry-run google-genai` adds `google-genai`, `tenacity`, and
  upgrades `google-auth` to >=2.56; `httpx2` is already in the project venv via
  `mcp 2.3.0`, so no second transport library is introduced in practice.
- Installed SDK payload is ~11 MB on disk; the package is typed/pydantic-based.
- It uses `v1beta1` for Vertex by default. Set
  `HttpOptions(api_version="v1")` to match the current `:streamGenerateContent`
  endpoint.

### Async streaming, cancellation, retries

`client.aio.models.generate_content_stream(...)` is a coroutine returning an
async iterator (await it, then `async for`). With a mocked transport:

- SSE chunks decode into typed `GenerateContentResponse` objects.
- A 429 followed by 200 is retried by the SDK's tenacity path
  (`HttpRetryOptions(attempts=..., http_status_codes=...)`); the second request
  succeeded in the mock.
- Streaming errors surface as SDK exceptions with the response attached.
- Cancellation is task cancellation / `aclose()` of the async iterator rather
  than the provider's explicit `cancel_event` check. The adapter would wrap the
  iterator with a cancel-aware loop or rely on task cancellation; this is a
  small interface change, not an obstacle.

### Thought signatures / ids / thinking

The serializer maps `types.Part.thought_signature` (bytes) to
`thoughtSignature` and keeps `FunctionCall.id` / `FunctionResponse.id`. Mocked
streaming parsed a text-part signature back as bytes. The SDK does **not**
synthesize missing signatures; our history still has to preserve and pass them.
It also surfaces `FinishReason.MALFORMED_RESPONSE` with empty parts exactly like
the current code, so migration alone will not change that finish reason.

### Tool schemas

`types.FunctionDeclaration.parameters_json_schema` takes the normalized JSON
Schema. The SDK performs no Vertex-dialect rewriting, so
`_normalize_tool_schema` (defs/ref relocation, required-cycle cuts, unresolvable
ref drops) still has to exist and be tested. That is a useful signal: migration
removes HTTP/SSE/retry/auth plumbing, not the schema contract.

### Thinking config

`types.ThinkingConfig` has `thinking_level` (MINIMAL/LOW/MEDIUM/HIGH/XHIGH) and
`thinking_budget`, and `GenerateContentConfig` carries it. This directly enables
#2319 once the provider forwards a resolved level; no custom `generationConfig`
mapping is needed.

### Discovery, metadata, multimodal, embeddings

- `models.get/list` exists, but the underlying Vertex publisher-metadata
  endpoint still reports no token limits (#2320). Keep the curated
  `_VERTEX_STATIC_MODELS` / family-window fallback, or feed #2320's cache into
  it.
- `types.Part.inline_data=types.Blob(mime_type=..., data=...)` covers the
  existing `inlineData` document/image path directly.
- `client.aio.models.embed_content(...)` replaces the custom `:predict` +
  `post_embedding` retry loop for Vertex embeddings; `EmbedContentConfig` covers
  task type, dimensionality, and truncation.

### Test-seam impact

The current tests import private helpers directly: 46 in
`tests/test_vertex_translation.py`, 11 in
`tests/test_vertex_schema_contract.py`, and 2 in
`tests/test_vertex_endpoint.py`. A migration would rewrite the translation and
endpoint tests around SDK request models (or a mock transport JSON assertion),
while keeping schema-normalization and discovery tests. `test_vertex_endpoint`
becomes a client-configuration test; `test_vertex_schema_contract` can continue
to validate the normalized schema before it is handed to the SDK.

## 3. Recommendation and follow-ups

**Recommendation: migrate `VertexProvider` to `google-genai` (A), staged behind
immediate `vertex.py` safeguards.** The SDK removes the highest-maintenance
layer (auth, HTTP/SSE, retries, typed parts, thinking config, embeddings) and
makes signature/id round-trip a type-level concern instead of a hand-written
dictionary path. It cannot fix a model-side `MALFORMED_RESPONSE`, so the
safeguards and live repro must come first.

### Immediate safeguards (small PRs, before migration)

1. Preserve thought parts/signatures on assistant history (including text-part
   signatures), and emit them back as `thought` parts; add a translation test
   that a signature survives a full request → response → request round-trip.
2. Preserve `functionCall.id` and echo matching `functionResponse.id`; fall back
   to name/order only when the server omits the id.
3. Never emit two adjacent `user` contents: either merge them or emit a
   non-empty model placeholder for an empty assistant row. Add a regression
   test for the `content="" + thinking` history shape.
4. Add diagnostics: request bytes, tool count, prompt/thought token counts, and
   the count of candidate parts per stream. On `malformed_response`, retry with
   an adjusted request (merge/alternation fix, reduced tool set) rather than an
   identical one.

### Follow-up issue outline

1. **`fix(llm/vertex): round-trip Gemini thinking, thought signatures, and function-call ids`**
   (P0, S) — safeguards 1–2 above; tests in `test_vertex_translation.py`;
   no SDK dependency.
2. **`fix(llm/vertex): keep contents alternating and retry malformed responses with an adjusted request`**
   (P1, S/M) — safeguard 3, request diagnostics, backoff; coordinate with #2336
   so empty/error assistant rows are visible and non-empty.
3. **`spike(llm/vertex): live-reproduce MALFORMED_RESPONSE with ADC and isolate context/tool-count thresholds`**
   (P0, S; needs host access) — minimal script against `:streamGenerateContent`
   with short/long context and 0/250 tools, with and without signature
   round-trip. This is the missing root-cause evidence.
4. **`feat(llm/vertex): migrate VertexProvider to google-genai`**
   (P1, L) — async streaming + cancellation adapter, SDK retry options,
   `ThinkingConfig`, `embed_content`, schema normalizer retained, typed
   signature/id handling; rewrite the three Vertex test files; add an
   integration test gated on ADC.
5. **`feat(llm): forward thinking level to Vertex`** — #2319 remains the feature
   issue; the SDK migration makes its `thinkingConfig` mapping trivial.

## Evidence commands

```text
uv run pytest tests/test_vertex_translation.py tests/test_vertex_schema_contract.py \
  tests/test_vertex_endpoint.py tests/test_inline_document_capabilities.py \
  tests/test_llm_retry.py tests/test_llm_stream_state.py -n 0 -q
→ 103 passed in 1.99s

.venv/bin/python - <<'PY'  # _build_request_body / _parse_response probes
→ consecutive user contents; server functionCall id lost; text-part signature dropped
PY

uv venv --python 3.13 .genai-venv && uv pip install google-genai==3.8.0
→ google-genai 3.8.0, Python 3.13.5 import OK
→ mocked httpx2 streaming: text + thoughtSignature parsed; 429 retried to 200;
  MALFORMED_RESPONSE + thoughtsTokenCount surfaced with empty parts
→ serializer: FunctionDeclaration.parameters_json_schema, FunctionCall.id,
  FunctionResponse.id, Part.thought_signature, ThinkingConfig all present
```

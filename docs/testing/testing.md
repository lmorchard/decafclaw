# Testing

This guide explains how to write deterministic runtime tests for the agent using the scripted LLM provider, the integration harness, and the network guards.

## Unstubbed-LLM-call guard (`tests/conftest.py`)

By default, every test patches the LLM seams to fail loudly. An unstubbed completion raises `RuntimeError("Unstubbed LLM call...")` instead of hitting a real provider. Opt out only for tests that run real provider code with HTTP mocked below the guard (`@pytest.mark.live_llm`).

## OTel global-provider guard (`tests/conftest.py`)

By default, every test runs a teardown check that fails if the test set OpenTelemetry's global tracer provider. `opentelemetry-api` has no public reset for that global, so setting it leaks into later tests in the same worker. Tests that need spans must monkeypatch the application's import-time tracers to a test-local provider (see `memory_exporter` in `tests/test_telemetry_otlp.py`).

## Scripted provider (`decafclaw.testing`)

`ScriptedProvider` is a test-only in-memory `Provider` that replays queued assistant responses through the normal `complete()` and `on_chunk` streaming contract. It ships inside `decafclaw` so ephemeral test servers can register it in a child process.

```python
from decafclaw.testing import (
    ScriptedProvider,
    ScriptedResponse,
    register_scripted_provider,
    unregister_scripted_provider,
)
```

- `ScriptedResponse.text("...")` and `ScriptedResponse.tool_call(name, args)` build responses. The dataclass also accepts `thinking`, `usage`, `finish_reason`, `error`, `stream_chunks`, and `hold` (a barrier event raced against `cancel_event`).
- `ScriptedProvider(responses)` consumes one entry per `complete()` call. A callable entry acts as a request-aware factory receiving `ScriptedRequest`. A bare callable answers every call.
- `provider.requests` records every sent request (`messages`, `tools`, `streaming`) for assertions.
- Exhausting the queue raises `ScriptExhaustedError` with the call number and a digest of prior calls.
- `error` simulates a failed stream (`("error", msg)` in `stream_chunks` kills the stream mid-response with `finish_reason="error"`).
- `register_scripted_provider(name="scripted", responses=[...])` registers the provider globally, and `unregister_scripted_provider(name)` removes it.

## Integration harness (`tests/harness.py`)

`AgentHarness` drives the real `ConversationManager` and `TurnRunner` stack against `ScriptedProvider` using a temporary data directory:

```python
@pytest.mark.scripted_provider
async def test_tool_roundtrip(tmp_path):
    async with AgentHarness(tmp_path) as h:
        h.tool("echo", echo_tool, description="Echoes its input.")
        h.script(
            ScriptedResponse.tool_call("echo", {"text": "hi"}, call_id="call_1"),
            ScriptedResponse.text("Echoed: hi"),
        )
        result = await (await h.enqueue("Please echo hi."))
        assert result.text == "Echoed: hi"
```

- `enqueue()` submits a turn and returns the manager future. Interact with confirmations or cancellation before awaiting it to test in-flight turns.
- `wait_for_event("turn_start", ...)` blocks until a matching event arrives without polling or sleeps.
- `AgentHarness(tmp_path, streaming=False)` tests the non-streaming path.
- `AgentHarness(tmp_path, reflection=True)` enables the reflection judge on the scripted model (alternate agent responses with `{"pass": true|false, "critique": "..."}` judge responses).
- Closing the harness shuts down the manager and drops the scripted provider registration.

## `@pytest.mark.scripted_provider`

This marker keeps `call_llm` and `call_llm_streaming` live so `ScriptedProvider` works, while keeping real network providers guarded. Any configuration that resolves outside the scripted provider still fails loudly.

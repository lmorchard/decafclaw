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

## Prompt-surface snapshot guard (`tests/test_prompt_surface_snapshot.py`)

The stock system prompt and active `tools[]` surface have a committed golden
snapshot, so accidental prompt bloat, tool-description growth, or
`<skill_catalog>`/`<agent_catalog>`/`<tool_guidance>` rendering changes show
up in review as an explicit byte-level fixture diff.

- `decafclaw.testing.prompt_surface.build_stock_surface()` renders the stock
  surface from a hermetic temp agent home: bundled `AGENT.md` sections plus
  the skill and agent catalogs (no user `USER.md`/`CUSTOM.md`, no MCP servers,
  no network). It returns the HEAD system message, the `<deferred_tools>`/
  `<tool_guidance>` blocks, the active tool definitions, and a token/count
  summary.
- `tests/test_prompt_surface_snapshot.py` compares that render byte-for-byte
  against `tests/fixtures/prompt_surface/` (`system_prompt.md`,
  `tool_context.md`, `tools.json`) and fails on any drift. A second test
  asserts two renders in one process agree, catching order/time/host
  dependence before it churns the fixture.
- When the snapshot test fails, the finding names the changed file or tool
  and prints the regeneration command. After reviewing a deliberate change,
  regenerate and commit the fixture diff:

  ```sh
  uv run python scripts/prompt_surface.py render   # rewrite the fixtures
  uv run python scripts/prompt_surface.py check    # compare, exit 1 on drift
  ```

## Code-size and complexity ratchet (`scripts/check_code_health.py`)

Core modules grew into multi-thousand-line files because nothing in `make
check` objected. This gate raises the floor so features extract cohesive
modules instead of appending to oversized files (#2442). It is wired into
`make check` (target `check-code-health`), so CI gates it.

Two enforced dimensions, both measured with `ast` over every `.py` under
`src/`, `tests/`, `scripts/`, and `contrib/`:

- **File size** — line count.
- **Function complexity** — cyclomatic complexity (1 + branches: `if`/`elif`,
  loops, `except`, `and`/`or` chains, ternaries, comprehension filters; nested
  functions count separately).

The rules are a **ratchet**:

- **New files** must stay under both caps (default 2,000 lines, CC 20). Exceeding
  either fails CI: extract a module or split the function.
- **Legacy oversized files** are recorded in the checked-in manifest
  `scripts/code_health_baseline.json`. They may shrink or stay equal, never
  grow — growing past a recorded baseline fails CI.
- **Exemptions** are explicit manifest entries (`"path": "reason"`), so genuine
  edge cases stay auditable rather than hidden in code.

When a baselined file is refactored below the caps, tighten the manifest with:

```sh
uv run python scripts/check_code_health.py --update-baseline
```

`--update-baseline` only moves entries down (or drops them once a file is
within the caps); it refuses to raise an entry or to baseline a brand-new
oversized file, so it cannot be used to sneak growth past the gate. It
merges: naming specific files updates only those entries and preserves
every other entry verbatim, so a post-refactor invocation on one file
cannot destroy the rest of the manifest.

Run the whole gate directly with `make check-code-health`, or check specific
files: `uv run python scripts/check_code_health.py path/to/file.py`.

After renaming or moving a baselined file, its stale key lingers in the
manifest until a no-args `--update-baseline` run cleans it up. Unused keys
are harmless (they never exempt anything); they are just clutter.

import asyncio

import pytest
from opentelemetry import trace
from opentelemetry.trace import ProxyTracerProvider


@pytest.fixture
def no_tail_notes(config):
    """Keep exact-dialogue tests focused; prefix tests cover archived metadata."""
    config.agent.show_context_status = False
    config.agent.preemptive_search.enabled = False


@pytest.fixture
def agent_audit_tools():
    """Load the bundled agent-audit skill's tools without activating it."""
    from pathlib import Path

    import decafclaw
    from decafclaw.skills import SkillInfo
    from decafclaw.tools.native_tools import _load_native_tools

    root = Path(decafclaw.__file__).parent / "skills" / "agent-audit"
    info = SkillInfo(
        name="agent-audit",
        description="specialist audits",
        location=root,
        has_native_tools=True,
        tools_location=root,
        trust_tier="bundled",
    )
    tools, _definitions, _module = _load_native_tools(info)
    return tools


class StubLlmCalls(list):
    """List of captured LLM calls with customizable canned response."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.response = {
            "content": "hi",
            "tool_calls": None,
            "role": "assistant",
            "usage": {},
        }


@pytest.fixture
def stub_llm(monkeypatch):
    """Stub LLM seams, record received calls, and return canned model responses."""
    calls = StubLlmCalls()

    async def fake_call(config=None, messages=None, tools=None, *args, **kwargs):
        record = dict(kwargs)
        record["config"] = config
        record["messages"] = messages
        record["tools"] = tools
        if args:
            record["args"] = args
        calls.append(record)
        return dict(calls.response)

    async def fake_provider_complete(self, model, messages, *, tools=None, **kwargs):
        record = dict(kwargs)
        record["model"] = model
        record["messages"] = messages
        record["tools"] = tools
        calls.append(record)
        return dict(calls.response)

    monkeypatch.setattr("decafclaw.agent.call_llm", fake_call)
    monkeypatch.setattr("decafclaw.llm.call_llm", fake_call)
    monkeypatch.setattr("decafclaw.llm.call_llm_streaming", fake_call)
    monkeypatch.setattr(
        "decafclaw.llm.providers.openai_compat.OpenAICompatProvider.complete",
        fake_provider_complete,
    )
    monkeypatch.setattr(
        "decafclaw.llm.providers.vertex.VertexProvider.complete",
        fake_provider_complete,
    )
    monkeypatch.setattr(
        "decafclaw.llm.providers.openai_responses.OpenAIResponsesProvider.complete",
        fake_provider_complete,
    )
    return calls


@pytest.fixture(autouse=True)
def guard_chat_completions(monkeypatch, request):
    """Guard chat completion seams against unstubbed real network calls in tests."""
    if request.node.get_closest_marker("live_llm") or request.node.get_closest_marker("integration"):
        return

    if "stub_llm" in request.fixturenames:
        return

    async def _guard_fail(*args, **kwargs):
        raise RuntimeError(
            f"Unstubbed LLM call in test: {request.node.nodeid}. "
            "Use stub_llm fixture or mark with @pytest.mark.live_llm"
        )

    if request.node.get_closest_marker("scripted_provider"):
        # The test drives the normal LLM path through an in-memory
        # ScriptedProvider (issue #923): the agent entry seams must stay
        # live so the registered provider is reachable. The real network
        # providers stay guarded, so a config that resolves anywhere but
        # the scripted provider still fails loudly (#851).
        for target in (
            "decafclaw.llm.providers.openai_compat.OpenAICompatProvider.complete",
            "decafclaw.llm.providers.vertex.VertexProvider.complete",
            "decafclaw.llm.providers.openai_responses.OpenAIResponsesProvider.complete",
        ):
            monkeypatch.setattr(target, _guard_fail)
        return

    monkeypatch.setattr("decafclaw.agent.call_llm", _guard_fail)
    monkeypatch.setattr("decafclaw.llm.call_llm_streaming", _guard_fail)
    monkeypatch.setattr(
        "decafclaw.llm.providers.openai_compat.OpenAICompatProvider.complete",
        _guard_fail,
    )
    monkeypatch.setattr(
        "decafclaw.llm.providers.vertex.VertexProvider.complete",
        _guard_fail,
    )
    monkeypatch.setattr(
        "decafclaw.llm.providers.openai_responses.OpenAIResponsesProvider.complete",
        _guard_fail,
    )


@pytest.fixture(autouse=True)
def guard_otel_global_provider(request):
    """Fail a test that sets OpenTelemetry's global tracer provider.

    opentelemetry-api has no public reset for the global provider (#1424):
    once set, it leaks to every later test in the worker — the one-shot guard
    blocks re-setting and captured proxy tracers cache their first resolution.
    Tests that need spans must monkeypatch the app's captured tracers instead
    (see ``memory_exporter`` in tests/test_telemetry_otlp.py). Assumes the
    OTEL_PYTHON_TRACER_PROVIDER env var is unset, as in .env and CI.
    """
    yield
    if not isinstance(trace.get_tracer_provider(), ProxyTracerProvider):
        pytest.fail(
            f"{request.node.nodeid} set OpenTelemetry's global tracer provider. "
            "There is no public reset (#1424); monkeypatch the app's captured "
            "tracers (memory_exporter in tests/test_telemetry_otlp.py) instead."
        )


def check_asyncio_loop_leak(request) -> None:
    """Fail the test if it left asyncio's running-loop mark set.

    A stale mark makes every later async test on this worker fail with
    'Runner.run() cannot be called from a running event loop' (#941), far
    from the cause. The mark is cleared before the failure so one leak does
    not cascade; the next leaker then fails at its own source.
    """
    if asyncio._get_running_loop() is not None:
        asyncio._set_running_loop(None)
        pytest.fail(
            f"{request.node.nodeid} left an asyncio running-loop mark set "
            "(asyncio._set_running_loop was called without a matching clear). "
            "The mark was cleared, so later tests on this worker are unaffected."
        )


@pytest.fixture(autouse=True)
def scratch_state_file(tmp_path, monkeypatch):
    """Never let a test append to the operator's real ``state.jsonl`` (#2329).

    ``state.announce`` writes to ``$DECAFCLAW_STATE_FILE`` or the user's XDG
    state directory. Any test that constructs a ``RestartCoordinator`` (or
    otherwise exercises the lifecycle) must be redirected here, not trust a
    module-local fixture: the forced restart paths announce ``stopping`` and a
    stray claim makes the watchdog report a false freeze on a healthy host.
    """
    from decafclaw import state

    monkeypatch.setenv("DECAFCLAW_STATE_FILE", str(tmp_path / "state.jsonl"))
    monkeypatch.setattr(state, "_stopping_at", None)
    monkeypatch.setattr(state, "_process_started", None)


@pytest.fixture(autouse=True)
def guard_asyncio_loop_leak(request):
    """Fail a test that leaks asyncio's running-loop mark.

    Sync on purpose: an async fixture's teardown would run inside the loop
    pytest-asyncio drives and see it as running. As an autouse fixture it is
    set up before the test's own fixtures, so the check runs after they
    finish. Teardown failures show as ERROR, which names the leaker.
    """
    yield
    check_asyncio_loop_leak(request)

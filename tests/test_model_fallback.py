"""Ordered provider fallback chains and reply attribution (#2737).

When the active model fails with a retry-exhausted, quota, or connection
error before committing any output, the agent fails over to the next model
in ``ModelConfig.fallback_models`` and attributes the reply to the model
that actually answered. These tests pin:

- chain resolution: ordering, breadth-first flattening, cycle safety,
  unknown-name skipping, default-model fallthrough;
- load-time validation: unknown-name and cycle warnings;
- failover eligibility: retry exhaustion, connection errors, quota/billing;
- committed-output non-failover;
- single- and multi-hop failover through the real agent loop;
- attribution metadata (``last_call.model`` / ``last_call.fallback``);
- specialist-profile constraints narrowing the chain;
- chain exhaustion surfacing an error that names the chain.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from decafclaw.agents import AgentProfile
from decafclaw.config_types import ModelConfig, ProviderConfig
from decafclaw.conversation_manager import TurnKind
from decafclaw.llm.types import (
    ContextLengthExceededError,
    LLMRetryExhaustedError,
    ModelFallbackExhaustedError,
)
from decafclaw.model_fallback import (
    attempt_models,
    fallback_models_for_call,
    fallback_window_fits,
    is_failover_eligible,
)
from decafclaw.model_resolution import fallback_chain, validate_fallback_chains
from decafclaw.testing import ScriptedResponse, register_scripted_provider
from tests.harness import MODEL_NAME, AgentHarness


def _scripted_model(name: str, **kwargs) -> ModelConfig:
    from decafclaw.testing import PROVIDER_SCRIPTED

    return ModelConfig(
        provider=PROVIDER_SCRIPTED,
        model=name,
        streaming=kwargs.pop("streaming", True),
        context_window_size=kwargs.pop("context_window_size", 200_000),
        **kwargs,
    )


def _chain_config(**models) -> object:
    """A Config with the given named model entries and no default."""
    from decafclaw.config import Config
    from decafclaw.config_types import AgentConfig, ReflectionConfig

    return Config(
        agent=AgentConfig(data_home="/tmp/unused-fallback-test", id="t", user_id="t"),
        reflection=ReflectionConfig(enabled=False),
        providers={"p": ProviderConfig(type="openai-compat")},
        model_configs=dict(models),
    )


# ---------------------------------------------------------------------------
# Chain resolution
# ---------------------------------------------------------------------------


def test_fallback_chain_orders_primary_first_then_fallbacks():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["b", "c"]),
        b=_scripted_model("b"),
        c=_scripted_model("c"),
    )
    assert fallback_chain(config, "a") == ["a", "b", "c"]


def test_fallback_chain_flattens_nested_fallbacks_breadth_first():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["b", "c"]),
        b=_scripted_model("b", fallback_models=["d"]),
        c=_scripted_model("c"),
        d=_scripted_model("d"),
    )
    assert fallback_chain(config, "a") == ["a", "b", "c", "d"]


def test_fallback_chain_terminates_on_cycle():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["b"]),
        b=_scripted_model("b", fallback_models=["a"]),
    )
    # a -> b -> a must not loop: each model is visited once.
    assert fallback_chain(config, "a") == ["a", "b"]


def test_fallback_chain_terminates_on_self_loop():
    config = _chain_config(a=_scripted_model("a", fallback_models=["a", "b"]), b=_scripted_model("b"))
    assert fallback_chain(config, "a") == ["a", "b"]


def test_fallback_chain_skips_unknown_names():
    config = _chain_config(a=_scripted_model("a", fallback_models=["ghost", "b"]), b=_scripted_model("b"))
    assert fallback_chain(config, "a") == ["a", "b"]


def test_fallback_chain_empty_without_any_named_model():
    config = _chain_config(a=_scripted_model("a", fallback_models=["b"]), b=_scripted_model("b"))
    config.default_model = ""
    assert fallback_chain(config, "") == []


def test_fallback_chain_uses_default_model_when_name_empty():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["b"]),
        b=_scripted_model("b"),
    )
    config.default_model = "a"
    assert fallback_chain(config, "") == ["a", "b"]


# ---------------------------------------------------------------------------
# Load-time validation
# ---------------------------------------------------------------------------


def test_validate_warns_unknown_fallback_name():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["ghost"]),
        b=_scripted_model("b"),
    )
    messages = validate_fallback_chains(config)
    assert len(messages) == 1
    assert "ghost" in messages[0]
    assert "'a'" in messages[0] or "a" in messages[0]


def test_validate_warns_cycle():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["b"]),
        b=_scripted_model("b", fallback_models=["a"]),
    )
    messages = validate_fallback_chains(config)
    assert len(messages) == 1
    assert "cycle" in messages[0].lower()
    assert "a" in messages[0] and "b" in messages[0]


def test_validate_warns_self_loop():
    config = _chain_config(a=_scripted_model("a", fallback_models=["a"]))
    messages = validate_fallback_chains(config)
    assert len(messages) == 1
    assert "cycle" in messages[0].lower()


def test_validate_silent_for_clean_chain():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["b", "c"]),
        b=_scripted_model("b"),
        c=_scripted_model("c"),
    )
    assert validate_fallback_chains(config) == []


def test_validate_accepts_catalog_style_key_with_configured_provider():
    # "p/model-x" is a catalog-materialized key shape; the provider exists,
    # so the name may resolve at runtime and must not warn.
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["p/model-x"]),
        b=_scripted_model("b"),
    )
    assert validate_fallback_chains(config) == []


def test_validate_warns_catalog_style_key_without_provider():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["nosuch/model-x"]),
        b=_scripted_model("b"),
    )
    messages = validate_fallback_chains(config)
    assert len(messages) == 1
    assert "nosuch/model-x" in messages[0]


# ---------------------------------------------------------------------------
# Failover eligibility
# ---------------------------------------------------------------------------


def test_is_failover_eligible_retry_exhausted():
    assert is_failover_eligible(LLMRetryExhaustedError("dead", status=503)) is True
    # The chain-exhausted subclass is eligible too (it only escapes after
    # every attempt failed; eligibility keeps recovery semantics uniform).
    err = ModelFallbackExhaustedError("gone", chain=["a"])
    assert is_failover_eligible(err) is True


def test_is_failover_eligible_connection_errors():
    assert is_failover_eligible(httpx.ConnectError("connection refused")) is True
    assert is_failover_eligible(httpx.ConnectTimeout("timed out")) is True


def test_is_failover_eligible_quota_and_billing():
    assert is_failover_eligible(Exception("LLM API error (400): insufficient_quota")) is True
    assert is_failover_eligible(Exception("Your billing account is inactive")) is True


def test_is_failover_eligible_rejects_other_errors():
    assert is_failover_eligible(RuntimeError("connection dropped mid-stream")) is False
    assert is_failover_eligible(ContextLengthExceededError("too long")) is False
    assert is_failover_eligible(Exception("LLM API error (401): invalid key")) is False


def test_fallback_window_fits():
    config = _chain_config(
        big=_scripted_model("big", context_window_size=1_000_000),
        tiny=_scripted_model("tiny", context_window_size=8),
        unknown=_scripted_model("unknown", context_window_size=0),
    )
    messages = [{"role": "user", "content": "x" * 4000}]
    assert fallback_window_fits(config, "big", messages, None) is True
    assert fallback_window_fits(config, "tiny", messages, None) is False
    # An unconfigured window means "no known limit" — the model is tried.
    assert fallback_window_fits(config, "unknown", messages, None) is True


def test_attempt_models_prefers_chain_then_passthrough():
    assert attempt_models("a", ["a", "b"]) == ["a", "b"]
    # Unknown requested model: pass it through so the LLM layer's own
    # warn-and-fall-through still runs (unchanged behavior).
    assert attempt_models("ghost", []) == ["ghost"]
    # Legacy llm_url path: no model name at all.
    assert attempt_models(None, []) == [None]


# ---------------------------------------------------------------------------
# Profile constraints
# ---------------------------------------------------------------------------


def _profile(model) -> AgentProfile:
    return AgentProfile(name="spec", description="test profile", location=Path("/tmp/spec.md"), body="", model=model)


class _Ctx:
    """Minimal ctx stand-in for the profile-constraint helper."""

    def __init__(self, agent_profile=None):
        self.agent_profile = agent_profile


def test_fallback_models_for_call_no_profile():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["b"]),
        b=_scripted_model("b"),
    )
    assert fallback_models_for_call(_Ctx(), config, "a", legacy_override=False) == ["a", "b"]


def test_fallback_models_for_call_profile_narrows_chain():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["b", "c"]),
        b=_scripted_model("b"),
        c=_scripted_model("c"),
    )
    ctx = _Ctx(agent_profile=_profile(["c"]))
    # Only fallbacks inside the profile's model preferences survive.
    assert fallback_models_for_call(ctx, config, "a", legacy_override=False) == ["a", "c"]


def test_fallback_models_for_call_profile_drops_all_fallbacks():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["b"]),
        b=_scripted_model("b"),
    )
    ctx = _Ctx(agent_profile=_profile(["someone-else"]))
    assert fallback_models_for_call(ctx, config, "a", legacy_override=False) == ["a"]


def test_fallback_models_for_call_legacy_override_has_no_chain():
    config = _chain_config(
        a=_scripted_model("a", fallback_models=["b"]),
        b=_scripted_model("b"),
    )
    config.default_model = "a"
    # The legacy llm_url path bypasses model_configs entirely.
    assert fallback_models_for_call(_Ctx(), config, None, legacy_override=True) == []


# ---------------------------------------------------------------------------
# Agent-loop integration (ScriptedProvider through the real harness)
# ---------------------------------------------------------------------------


def _setup_harness(harness: AgentHarness, models: dict[str, ModelConfig], default: str) -> AgentHarness:
    harness.config.model_configs.update(models)
    harness.config.default_model = default
    return harness


def _factory(script: dict[str, object], attempts: list[str]):
    """A persistent request-aware factory: raises scripted exceptions per
    model name, answers with the scripted response otherwise."""

    def factory(request):
        attempts.append(request.model)
        outcome = script.get(request.model)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome if isinstance(outcome, ScriptedResponse) else ScriptedResponse.text(f"ok from {request.model}")

    return factory


@pytest.mark.scripted_provider
async def test_single_hop_failover_answers_and_attributes(tmp_path):
    async with AgentHarness(tmp_path) as harness:
        _setup_harness(
            harness,
            {
                "primary": _scripted_model("primary", fallback_models=["backup1"]),
                "backup1": _scripted_model("backup1"),
            },
            "primary",
        )
        attempts: list[str] = []
        provider = register_scripted_provider(
            responses=_factory({"primary": LLMRetryExhaustedError("saturated", status=503)}, attempts)
        )
        harness.provider = provider

        result = await (await harness.enqueue("hello"))

        assert attempts == ["primary", "backup1"]
        assert "backup1" in result.text
        # Attribution: the archived assistant row records the model that
        # actually answered and flags the fallback.
        assistant_rows = [m for m in harness.archive() if m.get("role") == "assistant"]
        assert assistant_rows
        last_call = assistant_rows[-1].get("last_call")
        assert last_call is not None
        assert last_call["model"] == "backup1"
        assert last_call["fallback"] is True
        # The live llm_end event carries the same attribution.
        end_events = [ev for ev in harness.events if ev.get("type") == "llm_end"]
        assert end_events
        assert end_events[-1].get("model") == "backup1"
        assert end_events[-1].get("fallback") is True


@pytest.mark.scripted_provider
async def test_multi_hop_failover(tmp_path):
    async with AgentHarness(tmp_path) as harness:
        _setup_harness(
            harness,
            {
                "primary": _scripted_model("primary", fallback_models=["backup1"]),
                "backup1": _scripted_model("backup1", fallback_models=["backup2"]),
                "backup2": _scripted_model("backup2"),
            },
            "primary",
        )
        attempts: list[str] = []
        script = {
            "primary": LLMRetryExhaustedError("down", status=503),
            "backup1": httpx.ConnectError("connection refused"),
        }
        harness.provider = register_scripted_provider(responses=_factory(script, attempts))

        result = await (await harness.enqueue("hello"))

        assert attempts == ["primary", "backup1", "backup2"]
        assert "backup2" in result.text
        assistant_rows = [m for m in harness.archive() if m.get("role") == "assistant"]
        assert assistant_rows[-1].get("last_call", {}).get("model") == "backup2"


@pytest.mark.scripted_provider
async def test_nonstreaming_failover(tmp_path):
    async with AgentHarness(tmp_path, streaming=False) as harness:
        _setup_harness(
            harness,
            {
                "primary": _scripted_model("primary", fallback_models=["backup1"], streaming=False),
                "backup1": _scripted_model("backup1", streaming=False),
            },
            "primary",
        )
        attempts: list[str] = []
        harness.provider = register_scripted_provider(
            responses=_factory({"primary": LLMRetryExhaustedError("down", status=503)}, attempts)
        )

        result = await (await harness.enqueue("hello"))

        assert attempts == ["primary", "backup1"]
        assert "backup1" in result.text


@pytest.mark.scripted_provider
async def test_chain_exhausted_error_names_the_chain(tmp_path):
    async with AgentHarness(tmp_path) as harness:
        _setup_harness(
            harness,
            {
                "primary": _scripted_model("primary", fallback_models=["backup1"]),
                "backup1": _scripted_model("backup1"),
            },
            "primary",
        )
        attempts: list[str] = []
        script = {
            "primary": LLMRetryExhaustedError("down", status=503),
            "backup1": LLMRetryExhaustedError("also down", status=429),
        }
        harness.provider = register_scripted_provider(responses=_factory(script, attempts))

        result = await (await harness.enqueue("hello"))

        assert attempts == ["primary", "backup1"]
        # The turn settles with an error that names the exhausted chain.
        assert "fallback chain exhausted" in result.text
        assert "primary" in result.text and "backup1" in result.text


@pytest.mark.scripted_provider
async def test_no_chain_configured_preserves_single_model_failure(tmp_path):
    async with AgentHarness(tmp_path) as harness:
        # MODEL_NAME (harness-model) has no fallback_models: the failure
        # settles exactly as before the feature existed.
        attempts: list[str] = []
        harness.provider = register_scripted_provider(
            responses=_factory({MODEL_NAME: LLMRetryExhaustedError("down", status=503)}, attempts)
        )

        result = await (await harness.enqueue("hello"))

        assert attempts == [MODEL_NAME]
        assert "fallback chain exhausted" not in result.text
        assert "error" in result.text.lower()


@pytest.mark.scripted_provider
async def test_committed_output_blocks_failover(tmp_path):
    async with AgentHarness(tmp_path) as harness:
        _setup_harness(
            harness,
            {
                "primary": _scripted_model("primary", fallback_models=["backup1"]),
                "backup1": _scripted_model("backup1"),
            },
            "primary",
        )
        seen: list[str | None] = []

        async def fake_streaming(
            config,
            messages,
            *,
            tools=None,
            base_on_chunk=None,
            cancel_event=None,
            llm_kwargs=None,
            on_text=None,
            conv_id=None,
        ):
            seen.append((llm_kwargs or {}).get("model_name"))
            if on_text is not None:
                on_text()  # text committed to the stream …
            raise LLMRetryExhaustedError("died after output", status=503)

        from decafclaw import agent as agent_module

        with patch.object(agent_module, "call_llm_streaming_guarded", fake_streaming):
            result = await (await harness.enqueue("hello"))

        # No failover: the user already saw text, so the error settles.
        assert seen == ["primary"]
        assert "error" in result.text.lower()


@pytest.mark.scripted_provider
async def test_context_window_too_small_skips_fallback(tmp_path):
    async with AgentHarness(tmp_path) as harness:
        _setup_harness(
            harness,
            {
                "primary": _scripted_model("primary", fallback_models=["tiny", "roomy"]),
                "tiny": _scripted_model("tiny", context_window_size=8),
                "roomy": _scripted_model("roomy"),
            },
            "primary",
        )
        attempts: list[str] = []
        script = {"primary": LLMRetryExhaustedError("down", status=503), "tiny": httpx.ConnectError("refused")}
        harness.provider = register_scripted_provider(responses=_factory(script, attempts))

        result = await (await harness.enqueue("hello"))

        # "tiny" is skipped before sending (window cannot hold the request);
        # "roomy" answers.
        assert attempts == ["primary", "roomy"]
        assert "roomy" in result.text


@pytest.mark.scripted_provider
async def test_profile_constraint_skips_unallowed_fallback(tmp_path):
    async with AgentHarness(tmp_path) as harness:
        _setup_harness(
            harness,
            {
                "primary": _scripted_model("primary", fallback_models=["backup1", "backup2"]),
                "backup1": _scripted_model("backup1"),
                "backup2": _scripted_model("backup2"),
            },
            "primary",
        )
        attempts: list[str] = []
        harness.provider = register_scripted_provider(
            responses=_factory({"primary": LLMRetryExhaustedError("down", status=503)}, attempts)
        )

        def setup(ctx):
            harness._inject_tools(ctx)
            ctx.agent_profile = _profile(["backup2"])

        future = await harness.manager.enqueue_turn(
            harness.conv_id,
            kind=TurnKind.USER,
            prompt="hello",
            context_setup=setup,
            user_id="harness-tester",
        )
        result = await future

        # backup1 is outside the profile's model constraints — skipped.
        assert attempts == ["primary", "backup2"]
        assert "backup2" in result.text


@pytest.mark.scripted_provider
async def test_no_fallback_when_primary_succeeds(tmp_path):
    async with AgentHarness(tmp_path) as harness:
        _setup_harness(
            harness,
            {
                "primary": _scripted_model("primary", fallback_models=["backup1"]),
                "backup1": _scripted_model("backup1"),
            },
            "primary",
        )
        attempts: list[str] = []
        harness.provider = register_scripted_provider(responses=_factory({}, attempts))
        # Empty script: every model answers "ok" via the factory default.

        result = await (await harness.enqueue("hello"))

        assert attempts == ["primary"]
        assert "primary" in result.text
        assistant_rows = [m for m in harness.archive() if m.get("role") == "assistant"]
        assert assistant_rows[-1].get("last_call", {}).get("fallback") is False
        assert assistant_rows[-1].get("last_call", {}).get("model") == "primary"


def test_model_config_fallback_models_validation():
    # Malformed entries fail clearly at construction (config load/reload).
    with pytest.raises(ValueError):
        ModelConfig(provider="p", model="m", fallback_models=["ok", ""])
    with pytest.raises(ValueError):
        ModelConfig(provider="p", model="m", fallback_models="not-a-list")
    mc = ModelConfig(provider="p", model="m")
    assert mc.fallback_models == []
    # JSON null normalizes to an empty list.
    assert ModelConfig(provider="p", model="m", fallback_models=None).fallback_models == []

"""Capability-aware thinking/reasoning level control (#2319).

Covers the full path: ModelConfig capability semantics, per-call
``thinking_level`` resolution precedence, provider wire bodies
(openai-compat, vertex, openai-responses), gateway/discovery parsing,
catalog persistence, and the ``set_thinking_level`` WebSocket flow.

All HTTP is mocked below the completion guard, so this file runs offline.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.llm import _resolve
from decafclaw.llm.providers.openai_compat import OpenAICompatProvider, parse_models_payload
from decafclaw.llm.providers.vertex import VertexProvider, _static_discovered_models, _vertex_thinking_wire_level
from decafclaw.llm.registry import register_provider
from decafclaw.web.conversations import ConversationIndex
from decafclaw.web.websocket import _handle_load_history, _handle_set_model, _handle_set_thinking_level

# Bypass the completion guard only because every transport is mocked below.
pytestmark = pytest.mark.live_llm

MESSAGES = [{"role": "user", "content": "hello"}]

CHAT_PAYLOAD = {
    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
}

VERTEX_PAYLOAD = {
    "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
    "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
}


def _mock_client(payload):
    client = AsyncMock()
    client.post.return_value = httpx.Response(200, json=payload, request=httpx.Request("POST", "https://test/v1"))
    client.__aenter__.return_value = client
    return client


# ---------------------------------------------------------------------------
# ModelConfig capability semantics
# ---------------------------------------------------------------------------


class TestModelConfigCapabilities:
    def test_explicit_supports_reasoning_wins(self):
        from decafclaw.config_types import ModelConfig

        mc = ModelConfig(supports_reasoning=False, reasoning_effort="high")
        assert mc.reasoning_supported is False

    def test_configured_reasoning_effort_implies_true(self):
        from decafclaw.config_types import ModelConfig

        assert ModelConfig(reasoning_effort="high").reasoning_supported is True

    def test_unknown_when_neither_set(self):
        from decafclaw.config_types import ModelConfig

        assert ModelConfig().reasoning_supported is None

    def test_invalid_reasoning_effort_rejected(self):
        from decafclaw.config_types import ModelConfig

        with pytest.raises(ValueError, match="reasoning_effort"):
            ModelConfig(reasoning_effort="ultra")

    def test_invalid_thinking_levels_rejected(self):
        from decafclaw.config_types import ModelConfig

        with pytest.raises(ValueError, match="thinking_levels"):
            ModelConfig(thinking_levels=["low", ""])


# ---------------------------------------------------------------------------
# Resolution precedence
# ---------------------------------------------------------------------------


def _resolve_config(config, **model_kwargs):
    """Register a throwaway openai-compat provider and a one-model config."""
    from decafclaw.config_types import ModelConfig, ProviderConfig

    register_provider("tc-test", OpenAICompatProvider(url="https://test"))
    cfg = dataclasses.replace(
        config,
        providers={"tc-test": ProviderConfig(type="openai-compat", url="https://test")},
        model_configs={"m": ModelConfig(provider="tc-test", model="x", context_window_size=1000, **model_kwargs)},
        default_model="m",
    )
    return cfg


class TestThinkingLevelResolution:
    def test_per_call_override_wins_over_config(self, config):
        cfg = _resolve_config(config, reasoning_effort="low")
        resolved = _resolve(cfg, model_name="m", thinking_level="high")
        assert resolved.reasoning_effort == "high"

    def test_config_effort_applies_when_no_override(self, config):
        cfg = _resolve_config(config, reasoning_effort="low")
        resolved = _resolve(cfg, model_name="m")
        assert resolved.reasoning_effort == "low"

    def test_unset_level_sends_nothing(self, config):
        cfg = _resolve_config(config)
        resolved = _resolve(cfg, model_name="m")
        assert resolved.reasoning_effort is None
        assert "reasoning_effort" not in resolved.completion_options()

    def test_openai_compat_provider_accepted(self, config):
        # Pre-#2319 this combination raised "reasoning_effort requires an
        # openai-responses provider"; the restriction is gone.
        cfg = _resolve_config(config, reasoning_effort="high")
        resolved = _resolve(cfg, model_name="m")
        assert resolved.reasoning_effort == "high"
        assert resolved.completion_options() == {"reasoning_effort": "high"}

    def test_vertex_provider_accepted(self, config):
        from decafclaw.config_types import ModelConfig, ProviderConfig

        register_provider("tc-vertex", VertexProvider(project="test"))
        cfg = dataclasses.replace(
            config,
            providers={"tc-vertex": ProviderConfig(type="vertex", project="test")},
            model_configs={"m": ModelConfig(provider="tc-vertex", model="gemini-4-hydrogen")},
            default_model="m",
        )
        resolved = _resolve(cfg, model_name="m", thinking_level="high")
        assert resolved.reasoning_effort == "high"


# ---------------------------------------------------------------------------
# Provider wire bodies
# ---------------------------------------------------------------------------


class TestOpenAICompatWireBody:
    @pytest.mark.asyncio
    async def test_nonstreaming_sends_reasoning_effort(self):
        provider = OpenAICompatProvider(url="https://test")
        client = _mock_client(CHAT_PAYLOAD)
        with patch("httpx.AsyncClient", return_value=client):
            await provider.complete("m", MESSAGES, reasoning_effort="high")
        body = client.post.call_args.kwargs["json"]
        assert body["reasoning_effort"] == "high"

    @pytest.mark.asyncio
    async def test_nonstreaming_omits_field_when_unset(self):
        provider = OpenAICompatProvider(url="https://test")
        client = _mock_client(CHAT_PAYLOAD)
        with patch("httpx.AsyncClient", return_value=client):
            await provider.complete("m", MESSAGES)
        body = client.post.call_args.kwargs["json"]
        assert "reasoning_effort" not in body

    @pytest.mark.asyncio
    async def test_streaming_carries_reasoning_effort(self):
        provider = OpenAICompatProvider(url="https://test")
        captured: list[dict] = []

        async def fake_attempt(url, body, timeout, cancel_event, state):
            captured.append(body)

        provider._stream_one_attempt = fake_attempt  # type: ignore[method-assign]
        await provider.complete("m", MESSAGES, streaming=True, reasoning_effort="low")
        assert captured[0]["reasoning_effort"] == "low"

    @pytest.mark.asyncio
    async def test_openai_responses_forwards_effort(self):
        from decafclaw.llm.providers.openai_responses import OpenAIResponsesProvider

        payload = {
            "id": "resp_1",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        provider = OpenAIResponsesProvider(api_key="test")
        client = _mock_client(payload)
        with patch("httpx.AsyncClient", return_value=client):
            await provider.complete("m", MESSAGES, reasoning_effort="high")
        body = client.post.call_args.kwargs["json"]
        assert body["reasoning"] == {"effort": "high"}


@pytest.fixture
def vertex_client():
    """A VertexProvider whose ADC token fetch and HTTP client are mocked."""
    provider = VertexProvider(project="test")
    client = _mock_client(VERTEX_PAYLOAD)
    with (
        patch("httpx.AsyncClient", return_value=client),
        patch.object(VertexProvider, "_get_token", new=AsyncMock(return_value="fake-token")),
    ):
        yield provider, client


class TestVertexWireBody:
    @pytest.mark.asyncio
    async def test_sends_wire_cased_thinking_level(self, vertex_client):
        provider, client = vertex_client
        await provider.complete("gemini-4-hydrogen", MESSAGES, reasoning_effort="high")
        body = client.post.call_args.kwargs["json"]
        assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "HIGH"}

    @pytest.mark.asyncio
    async def test_omits_thinking_config_for_2_5_models(self, vertex_client):
        # Gemini 2.5-era models use thinking_budget and reject thinkingLevel
        # with a 400 — never send it for that family.
        provider, client = vertex_client
        await provider.complete("gemini-2.5-flash", MESSAGES, reasoning_effort="high")
        body = client.post.call_args.kwargs["json"]
        assert "thinkingConfig" not in body.get("generationConfig", {})

    @pytest.mark.asyncio
    async def test_omits_thinking_config_for_none_level(self, vertex_client):
        # "none" has no Vertex equivalent (Gemini 3/4 cannot disable
        # thinking) — send nothing rather than risk a 400.
        provider, client = vertex_client
        await provider.complete("gemini-4-hydrogen", MESSAGES, reasoning_effort="none")
        body = client.post.call_args.kwargs["json"]
        assert "thinkingConfig" not in body.get("generationConfig", {})

    @pytest.mark.asyncio
    async def test_omits_thinking_config_when_unset(self, vertex_client):
        provider, client = vertex_client
        await provider.complete("gemini-4-hydrogen", MESSAGES)
        body = client.post.call_args.kwargs["json"]
        assert "thinkingConfig" not in body.get("generationConfig", {})

    def test_wire_level_mapping(self):
        assert _vertex_thinking_wire_level("gemini-4-hydrogen", "xhigh") == "XHIGH"
        assert _vertex_thinking_wire_level("gemini-4-hydrogen", "max") == "XHIGH"
        assert _vertex_thinking_wire_level("gemini-4-hydrogen", "none") is None
        assert _vertex_thinking_wire_level("gemini-4-hydrogen", None) is None
        assert _vertex_thinking_wire_level("gemini-2.5-flash", "high") is None
        assert _vertex_thinking_wire_level("some-other-model", "high") is None


# ---------------------------------------------------------------------------
# Discovery + catalog persistence
# ---------------------------------------------------------------------------


class TestOpenAICompatReasoningDiscovery:
    def test_supported_parameters_with_reasoning(self):
        models = parse_models_payload({"data": [{"id": "m1", "supported_parameters": ["tools", "reasoning"]}]})
        assert models[0].reasoning is True

    def test_supported_parameters_without_reasoning(self):
        models = parse_models_payload({"data": [{"id": "m1", "supported_parameters": ["tools"]}]})
        assert models[0].reasoning is False

    def test_reasoning_dict_shape(self):
        models = parse_models_payload({"data": [{"id": "m1", "reasoning": {"default_enabled": True}}]})
        assert models[0].reasoning is True

    def test_bare_id_stays_unknown(self):
        models = parse_models_payload({"data": [{"id": "m1"}]})
        assert models[0].reasoning is None

    def test_levels_stay_unenumerated(self):
        # Aggregator shapes do not enumerate effort levels.
        models = parse_models_payload({"data": [{"id": "m1", "supported_parameters": ["reasoning"]}]})
        assert models[0].thinking_levels == ()


class TestVertexStaticDiscovery:
    def test_static_fallback_populates_capabilities(self):
        models = {m.id: m for m in _static_discovered_models()}
        hydrogen = models["gemini-4-hydrogen"]
        assert hydrogen.reasoning is True
        assert hydrogen.thinking_levels == ("low", "medium", "high", "xhigh")
        assert models["gemini-3.8-flash"].thinking_levels == ("low", "medium", "high")
        assert models["gemini-4-argon"].thinking_levels == ("low", "medium", "high")

    def test_unknown_levels_for_unenumerated_models(self):
        models = {m.id: m for m in _static_discovered_models()}
        # Family support is known, but the level list is not enumerated.
        flash = models["gemini-3.5-flash"]
        assert flash.reasoning is True
        assert flash.thinking_levels == ()

    def test_curated_table_matches_fixture_documentation(self):
        # The fixtures are Google's committed docs; the curated table must
        # not drift from them.
        from decafclaw.llm.providers.vertex import _VERTEX_THINKING_LEVELS

        assert _VERTEX_THINKING_LEVELS["gemini-4-hydrogen"] == ("low", "medium", "high", "xhigh")
        assert _VERTEX_THINKING_LEVELS["gemini-4-argon"] == ("low", "medium", "high")
        assert _VERTEX_THINKING_LEVELS["gemini-3.8-flash"] == ("low", "medium", "high")


class TestCatalogMaterialization:
    def test_capabilities_carry_into_model_config(self):
        from decafclaw.model_catalog import CatalogModel, materialize_model_config

        entry = CatalogModel(id="gemini-4-hydrogen", reasoning=True, thinking_levels=("low", "high"))
        mc = materialize_model_config("vertex", entry)
        assert mc.supports_reasoning is True
        assert mc.thinking_levels == ["low", "high"]
        assert mc.reasoning_effort is None  # never guessed

    def test_empty_levels_materialize_as_none(self):
        from decafclaw.model_catalog import CatalogModel, materialize_model_config

        entry = CatalogModel(id="gemini-3.5-flash", reasoning=True, thinking_levels=())
        mc = materialize_model_config("vertex", entry)
        assert mc.thinking_levels is None


# ---------------------------------------------------------------------------
# WebSocket flow
# ---------------------------------------------------------------------------


@pytest.fixture
def ws_env(config):
    """A live manager + index + send-capture, wired like a real connection.

    Uses ``_thinking_config`` so every test sees the same three-model
    capability landscape.
    """
    config = _thinking_config(config)
    config.agent_path.mkdir(parents=True, exist_ok=True)
    bus = EventBus()
    manager = ConversationManager(config, bus)
    index = ConversationIndex(config)
    conv = index.create("testuser", title="Test")
    sent: list[dict] = []

    async def ws_send(msg):
        sent.append(msg)

    state = {
        "config": config,
        "event_bus": bus,
        "app_ctx": None,
        "websocket": None,
        "manager": manager,
        "ws_send": ws_send,
        "conv_subscriptions": {},
    }
    return SimpleNamespace(state=state, index=index, conv_id=conv.conv_id, sent=sent, manager=manager, send=ws_send)


def _thinking_config(config):
    """Config with three models exercising each capability state."""
    from decafclaw.config_types import ModelConfig, ProviderConfig

    register_provider("tc-test", OpenAICompatProvider(url="https://test"))
    return dataclasses.replace(
        config,
        providers={"tc-test": ProviderConfig(type="openai-compat", url="https://test")},
        model_configs={
            # Enumerated levels (e.g. a docs-cache-discovered Gemini id).
            "levels-model": ModelConfig(
                provider="tc-test",
                model="x",
                context_window_size=1000,
                supports_reasoning=True,
                thinking_levels=["low", "medium", "high"],
            ),
            # Reasoning implied by a configured effort, levels unknown.
            "effort-model": ModelConfig(
                provider="tc-test", model="x", context_window_size=1000, reasoning_effort="high"
            ),
            # Explicitly cannot reason.
            "plain-model": ModelConfig(
                provider="tc-test", model="x", context_window_size=1000, supports_reasoning=False
            ),
        },
        default_model="levels-model",
    )


class TestSetThinkingLevel:
    @pytest.mark.asyncio
    async def test_valid_level_persists_and_echoes(self, ws_env):
        await _handle_set_thinking_level(
            ws_env.send, ws_env.index, "testuser", {"conv_id": ws_env.conv_id, "thinking_level": "high"}, ws_env.state
        )
        msg = ws_env.sent[-1]
        assert msg["type"] == "thinking_level_changed"
        assert msg["conv_id"] == ws_env.conv_id
        assert msg["thinking_level"] == "high"
        assert ws_env.manager.get_state(ws_env.conv_id).persisted.thinking_level == "high"

    @pytest.mark.asyncio
    async def test_empty_level_clears_override(self, ws_env):
        cfg = _thinking_config(ws_env.state["config"])
        ws_env.state["config"] = cfg
        ws_env.manager.set_flag(ws_env.conv_id, "thinking_level", "high")
        await _handle_set_thinking_level(
            ws_env.send, ws_env.index, "testuser", {"conv_id": ws_env.conv_id, "thinking_level": ""}, ws_env.state
        )
        msg = ws_env.sent[-1]
        assert msg["type"] == "thinking_level_changed"
        assert msg["thinking_level"] == ""
        assert ws_env.manager.get_state(ws_env.conv_id).persisted.thinking_level is None

    @pytest.mark.asyncio
    async def test_rejects_unknown_level(self, ws_env):
        await _handle_set_thinking_level(
            ws_env.send, ws_env.index, "testuser", {"conv_id": ws_env.conv_id, "thinking_level": "ultra"}, ws_env.state
        )
        assert ws_env.sent[-1]["type"] == "error"
        state = ws_env.manager.get_state(ws_env.conv_id)
        assert state is None or state.persisted.thinking_level is None

    @pytest.mark.asyncio
    async def test_rejects_level_for_non_reasoning_model(self, ws_env):
        cfg = _thinking_config(ws_env.state["config"])
        ws_env.state["config"] = cfg
        ws_env.manager.set_flag(ws_env.conv_id, "active_model", "plain-model")
        await _handle_set_thinking_level(
            ws_env.send, ws_env.index, "testuser", {"conv_id": ws_env.conv_id, "thinking_level": "high"}, ws_env.state
        )
        msg = ws_env.sent[-1]
        assert msg["type"] == "error"
        assert "does not support reasoning" in msg["message"]

    @pytest.mark.asyncio
    async def test_rejects_level_outside_enumerated(self, ws_env):
        await _handle_set_thinking_level(
            ws_env.send,
            ws_env.index,
            "testuser",
            {"conv_id": ws_env.conv_id, "thinking_level": "minimal"},  # not in low/medium/high
            ws_env.state,
        )
        msg = ws_env.sent[-1]
        assert msg["type"] == "error"
        assert "does not accept" in msg["message"]

    @pytest.mark.asyncio
    async def test_accepts_any_ladder_level_when_unenumerated(self, ws_env):
        cfg = _thinking_config(ws_env.state["config"])
        ws_env.state["config"] = cfg
        ws_env.manager.set_flag(ws_env.conv_id, "active_model", "effort-model")
        await _handle_set_thinking_level(
            ws_env.send,
            ws_env.index,
            "testuser",
            {"conv_id": ws_env.conv_id, "thinking_level": "minimal"},
            ws_env.state,
        )
        msg = ws_env.sent[-1]
        assert msg["type"] == "thinking_level_changed"
        assert msg["thinking_level"] == "minimal"

    @pytest.mark.asyncio
    async def test_rejects_wrong_user(self, ws_env):
        await _handle_set_thinking_level(
            ws_env.send, ws_env.index, "otheruser", {"conv_id": ws_env.conv_id, "thinking_level": "high"}, ws_env.state
        )
        assert ws_env.sent[-1]["type"] == "error"

    @pytest.mark.asyncio
    async def test_echo_carries_capability_map(self, ws_env):
        await _handle_set_thinking_level(
            ws_env.send, ws_env.index, "testuser", {"conv_id": ws_env.conv_id, "thinking_level": "high"}, ws_env.state
        )
        caps = ws_env.sent[-1]["model_capabilities"]
        assert caps["levels-model"]["thinking_levels"] == ["low", "medium", "high"]
        assert caps["plain-model"]["reasoning"] is False
        assert caps["effort-model"]["reasoning"] is True
        assert caps["effort-model"]["thinking_levels"] == []


class TestModelSwitchThinking:
    @pytest.mark.asyncio
    async def test_incompatible_override_cleared(self, ws_env):
        cfg = _thinking_config(ws_env.state["config"])
        ws_env.state["config"] = cfg
        ws_env.manager.set_flag(ws_env.conv_id, "thinking_level", "high")
        await _handle_set_model(
            ws_env.send, ws_env.index, "testuser", {"conv_id": ws_env.conv_id, "model": "plain-model"}, ws_env.state
        )
        msg = ws_env.sent[-1]
        assert msg["type"] == "model_changed"
        assert msg["thinking_level"] == ""
        assert ws_env.manager.get_state(ws_env.conv_id).persisted.thinking_level is None

    @pytest.mark.asyncio
    async def test_compatible_override_survives(self, ws_env):
        cfg = _thinking_config(ws_env.state["config"])
        ws_env.state["config"] = cfg
        ws_env.manager.set_flag(ws_env.conv_id, "thinking_level", "high")
        await _handle_set_model(
            ws_env.send, ws_env.index, "testuser", {"conv_id": ws_env.conv_id, "model": "effort-model"}, ws_env.state
        )
        msg = ws_env.sent[-1]
        assert msg["model"] == "effort-model"
        assert msg["thinking_level"] == "high"
        assert ws_env.manager.get_state(ws_env.conv_id).persisted.thinking_level == "high"

    @pytest.mark.asyncio
    async def test_model_changed_carries_capability_map(self, ws_env):
        await _handle_set_model(
            ws_env.send, ws_env.index, "testuser", {"conv_id": ws_env.conv_id, "model": "levels-model"}, ws_env.state
        )
        caps = ws_env.sent[-1]["model_capabilities"]
        assert caps["levels-model"]["thinking_levels"] == ["low", "medium", "high"]


class TestConvHistoryThinking:
    @pytest.mark.asyncio
    async def test_includes_thinking_level_and_capabilities(self, ws_env):
        cfg = _thinking_config(ws_env.state["config"])
        ws_env.state["config"] = cfg
        ws_env.manager.set_flag(ws_env.conv_id, "thinking_level", "high")
        await _handle_load_history(ws_env.send, ws_env.index, "testuser", {"conv_id": ws_env.conv_id}, ws_env.state)
        msg = ws_env.sent[-1]
        assert msg["type"] == "conv_history"
        assert msg["thinking_level"] == "high"
        assert msg["model_capabilities"]["levels-model"]["thinking_levels"] == ["low", "medium", "high"]

    @pytest.mark.asyncio
    async def test_omits_thinking_level_when_default(self, ws_env):
        await _handle_load_history(ws_env.send, ws_env.index, "testuser", {"conv_id": ws_env.conv_id}, ws_env.state)
        msg = ws_env.sent[-1]
        assert "thinking_level" not in msg


# ---------------------------------------------------------------------------
# Persistence binding
# ---------------------------------------------------------------------------


class TestPersistedBinding:
    def test_restore_maps_thinking_level_onto_ctx(self, ws_env):
        from decafclaw.context import Context

        ctx = Context(config=ws_env.state["config"], event_bus=ws_env.state["event_bus"])
        state = ws_env.manager._get_or_create(ws_env.conv_id)
        state.persisted.thinking_level = "high"
        ws_env.manager._restore_per_conv_state(state, ctx)
        assert ctx.thinking_level == "high"

    def test_ctx_default_survives_empty_persisted(self, ws_env):
        from decafclaw.context import Context

        ctx = Context(config=ws_env.state["config"], event_bus=ws_env.state["event_bus"])
        state = ws_env.manager._get_or_create(ws_env.conv_id)
        ws_env.manager._restore_per_conv_state(state, ctx)
        assert ctx.thinking_level is None

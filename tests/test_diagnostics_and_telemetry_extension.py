"""Tests for DiagnosticsAndTelemetryExtension (#1488)."""

import json
import logging
from unittest.mock import patch

import pytest

from decafclaw.config import load_config
from decafclaw.config_types import ExtensionConfig
from decafclaw.context_sidecars import read_last_request_sidecar
from decafclaw.context_types import SourceEntry
from decafclaw.events import EventBus, TurnLifecycle
from decafclaw.extensions import clear_extension_types, init_extensions
from decafclaw.extensions.diagnostics_and_telemetry import DiagnosticsAndTelemetryExtension
from decafclaw.metrics import _prom_counters, _prom_counts, _prom_sums, format_prometheus_metrics


@pytest.fixture(autouse=True)
def _clean_registry_and_metrics():
    clear_extension_types()
    _prom_counters.clear()
    _prom_sums.clear()
    _prom_counts.clear()
    yield
    clear_extension_types()
    _prom_counters.clear()
    _prom_sums.clear()
    _prom_counts.clear()


@pytest.fixture(autouse=True)
def _configured_model(ctx):
    """The legacy llm default is empty; metrics need a model label."""
    ctx.config.llm.model = "test-model"


def _extension(config) -> DiagnosticsAndTelemetryExtension:
    return DiagnosticsAndTelemetryExtension({}, config)


@pytest.mark.asyncio
async def test_capture_freezes_request_and_settle_writes_sidecar(ctx):
    """BEFORE_LLM_CALL snapshots the payload; ON_TURN_SETTLE persists it."""
    ctx.composer.last_sources = [SourceEntry(source="system", tokens_estimated=12, items_included=1)]
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)

    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "memory_recent"}}]
    ext.on_before_llm_call(ctx, messages, tools)
    # Later loop iterations append to the live list; the snapshot must not grow.
    messages.append({"role": "assistant", "content": "later"})

    await ext.on_turn_settle_hook(ctx)

    data = read_last_request_sidecar(ctx.config, ctx.conv_id)
    assert data is not None
    assert data["model"] == ctx.config.llm.model
    assert data["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ]
    assert data["tools"] == tools
    assert data["sources"] == [
        {
            "details": {},
            "items_included": 1,
            "items_truncated": 0,
            "source": "system",
            "tokens_estimated": 12,
            "slot": "",
            "extension": "",
        }
    ]


@pytest.mark.asyncio
async def test_last_llm_call_wins(ctx):
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)

    ext.on_before_llm_call(ctx, [{"role": "user", "content": "first"}], [])
    ext.on_before_llm_call(ctx, [{"role": "tool", "content": "second"}], [])
    await ext.on_turn_settle_hook(ctx)

    data = read_last_request_sidecar(ctx.config, ctx.conv_id)
    assert data["messages"] == [{"role": "tool", "content": "second"}]


@pytest.mark.asyncio
async def test_settle_without_capture_writes_nothing(ctx):
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)

    await ext.on_turn_settle_hook(ctx)

    assert read_last_request_sidecar(ctx.config, ctx.conv_id) is None


@pytest.mark.asyncio
async def test_empty_conversation_id_is_noop(ctx):
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    ctx.conv_id = ""
    ctx.channel_id = ""

    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], [])
    await ext.on_turn_settle_hook(ctx)

    assert ext._snapshots == {}


@pytest.mark.asyncio
async def test_attach_to_bus_and_dispatch(ctx):
    ctx.event_bus = EventBus()
    """The extension's hooks are what the bus gives the core loop."""
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)

    before = ctx.event_bus.get_lifecycle_hooks(TurnLifecycle.BEFORE_LLM_CALL)
    settle = ctx.event_bus.get_lifecycle_hooks(TurnLifecycle.ON_TURN_SETTLE)
    assert before == [ext.on_before_llm_call]
    assert settle == [ext.on_turn_settle_hook]

    before[0](ctx, [{"role": "user", "content": "bus"}], [])
    await settle[0](ctx, [])

    assert read_last_request_sidecar(ctx.config, ctx.conv_id)["messages"][0]["content"] == "bus"


@pytest.mark.asyncio
async def test_sidecar_write_failure_is_isolated(ctx, caplog):
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], [])

    with caplog.at_level(logging.WARNING):
        with patch(
            "decafclaw.extensions.diagnostics_and_telemetry._write_snapshot",
            side_effect=OSError("disk error"),
        ):
            await ext.on_turn_settle_hook(ctx)

    assert "Failed to write last request sidecar" in caplog.text


@pytest.mark.asyncio
async def test_metric_failure_does_not_block_sidecar(ctx, caplog):
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    ctx.tokens.total_prompt = 10
    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], [])

    with caplog.at_level(logging.WARNING):
        with patch(
            "decafclaw.extensions.diagnostics_and_telemetry.record_metric",
            side_effect=RuntimeError("metrics down"),
        ):
            await ext.on_turn_settle_hook(ctx)

    assert read_last_request_sidecar(ctx.config, ctx.conv_id) is not None
    assert "Failed to record token metrics" in caplog.text


@pytest.mark.asyncio
async def test_token_counters_recorded(ctx):
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    ctx.tokens.total_prompt = 120
    ctx.tokens.total_cached_prompt = 50
    ctx.tokens.total_completion = 30
    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], [])

    await ext.on_turn_settle_hook(ctx)

    prom = format_prometheus_metrics()
    model = ctx.config.llm.model
    assert f'llm_tokens_total{{kind="prompt",model="{model}"}} 120.0' in prom
    assert f'llm_tokens_total{{kind="cached",model="{model}"}} 50.0' in prom
    assert f'llm_tokens_total{{kind="completion",model="{model}"}} 30.0' in prom


@pytest.mark.asyncio
async def test_token_counters_respect_metrics_switch(ctx):
    ctx.config.telemetry.metrics_enabled = False
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    ctx.tokens.total_prompt = 120
    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], [])

    await ext.on_turn_settle_hook(ctx)

    assert "llm_tokens_total" not in format_prometheus_metrics()
    assert read_last_request_sidecar(ctx.config, ctx.conv_id) is not None


@pytest.mark.asyncio
async def test_disable_detaches_hooks_and_drops_snapshots(ctx):
    ctx.event_bus = EventBus()
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], [])

    ext.disable(ctx.event_bus)

    assert ctx.event_bus.get_lifecycle_hooks(TurnLifecycle.BEFORE_LLM_CALL) == []
    assert ctx.event_bus.get_lifecycle_hooks(TurnLifecycle.ON_TURN_SETTLE) == []
    assert ext._snapshots == {}
    await ext.on_turn_settle_hook(ctx)
    assert read_last_request_sidecar(ctx.config, ctx.conv_id) is None


def test_disabled_extension_has_no_hooks(config):
    config.extensions["diagnostics_and_telemetry"] = ExtensionConfig(
        enabled=False, type="diagnostics_and_telemetry", options={}
    )
    bus = EventBus()

    manager = init_extensions(config, bus)

    assert not manager.is_enabled("diagnostics_and_telemetry")
    assert bus.get_lifecycle_hooks(TurnLifecycle.BEFORE_LLM_CALL) == []
    assert bus.get_lifecycle_hooks(TurnLifecycle.ON_TURN_SETTLE) == []


def test_enabled_extension_initialized_from_config(ctx):
    ctx.event_bus = EventBus()
    ctx.config.extensions["diagnostics_and_telemetry"] = ExtensionConfig(
        enabled=True, type="diagnostics_and_telemetry", options={}
    )
    manager = init_extensions(ctx.config, ctx.event_bus)

    assert manager.is_enabled("diagnostics_and_telemetry")
    assert ctx.event_bus.get_lifecycle_hooks(TurnLifecycle.BEFORE_LLM_CALL) == [
        manager.get("diagnostics_and_telemetry").on_before_llm_call
    ]


def test_loaded_config_enables_diagnostics_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr("decafclaw.config.load_dotenv", lambda **kw: None)
    monkeypatch.setenv("DATA_HOME", str(tmp_path))

    config = load_config()

    entry = config.extensions["diagnostics_and_telemetry"]
    assert entry.enabled is True
    assert entry.type == "diagnostics_and_telemetry"


def test_config_can_disable_default_extension(tmp_path, monkeypatch):
    monkeypatch.setattr("decafclaw.config.load_dotenv", lambda **kw: None)
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(
        json.dumps({"extensions": {"diagnostics_and_telemetry": {"enabled": False}}})
    )
    monkeypatch.setenv("DATA_HOME", str(tmp_path))

    config = load_config()

    assert config.extensions["diagnostics_and_telemetry"].enabled is False


@pytest.mark.asyncio
async def test_cached_prompt_ratio_gauge_recorded(ctx):
    """#2255 — the latest call's cache-hit ratio is exposed for visibility."""
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    ctx.tokens.total_prompt = 120
    ctx.tokens.last_prompt = 100
    ctx.tokens.last_cached_prompt = 60
    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], [])

    await ext.on_turn_settle_hook(ctx)

    prom = format_prometheus_metrics()
    model = ctx.config.llm.model
    assert f'llm_cached_prompt_ratio{{model="{model}"}} 0.6' in prom


@pytest.mark.asyncio
async def test_uncached_prompt_counter_recorded(ctx):
    """#2283 — the uncached prompt split (total minus cached) is exposed
    alongside the existing prompt/cached/completion counters."""
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    ctx.tokens.total_prompt = 120
    ctx.tokens.total_cached_prompt = 50
    ctx.tokens.total_completion = 30
    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], [])

    await ext.on_turn_settle_hook(ctx)

    prom = format_prometheus_metrics()
    model = ctx.config.llm.model
    assert f'llm_tokens_total{{kind="uncached",model="{model}"}} 70.0' in prom
    # The pre-existing counters still land unchanged.
    assert f'llm_tokens_total{{kind="prompt",model="{model}"}} 120.0' in prom
    assert f'llm_tokens_total{{kind="cached",model="{model}"}} 50.0' in prom


@pytest.mark.asyncio
async def test_snapshot_includes_prefix_rent_breakdown(ctx):
    """#2283 — last_request.json carries the fixed-prefix breakdown: the
    payload-measured system/tools parts plus the composer's total estimate
    (which includes HEAD-slot contributions beyond system+tools)."""
    ctx.composer.last_sources = [
        SourceEntry(source="system_prompt", tokens_estimated=100, items_included=1, slot="head"),
        SourceEntry(source="tools", tokens_estimated=40, items_included=5),
        SourceEntry(source="vault_guide", tokens_estimated=30, items_included=1, slot="head"),
    ]
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)

    messages = [{"role": "system", "content": "S" * 400}, {"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "memory_recent"}}]
    ext.on_before_llm_call(ctx, messages, tools)
    await ext.on_turn_settle_hook(ctx)

    data = read_last_request_sidecar(ctx.config, ctx.conv_id)
    assert data is not None
    rent = data["prefix_rent"]
    # Payload-measured parts.
    assert rent["system"] == 100  # estimate_tokens("S" * 400)
    assert rent["tools"] == len(json.dumps(tools)) // 4
    # Composer total includes the HEAD-slot guide beyond system+tools.
    assert rent["total"] == 170


@pytest.mark.asyncio
async def test_snapshot_omits_prefix_rent_when_nothing_composed(ctx):
    """No system message and no tools means no rent to report — the key is
    absent rather than a misleading zero."""
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)

    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], [])
    await ext.on_turn_settle_hook(ctx)

    data = read_last_request_sidecar(ctx.config, ctx.conv_id)
    assert data is not None
    assert "prefix_rent" not in data


# -- Tools-array churn telemetry (#2382) ---------------------------------------


@pytest.mark.asyncio
async def test_tools_churn_unchanged_on_steady_turn(ctx):
    """#2382 — a steady turn shows an unchanged tools hash, tracked as its
    own signal alongside (not inside) prefix_rent."""
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    tools = [
        {"type": "function", "function": {"name": "tool_a"}},
        {"type": "function", "function": {"name": "tool_b"}},
    ]

    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], tools)
    await ext.on_turn_settle_hook(ctx)
    ext.on_before_llm_call(ctx, [{"role": "user", "content": "again"}], tools)
    await ext.on_turn_settle_hook(ctx)

    data = read_last_request_sidecar(ctx.config, ctx.conv_id)
    churn = data["tools_churn"]
    assert churn["changed"] is False
    assert churn["hash"]
    assert churn["added"] == []
    assert churn["removed"] == []
    assert churn["reasons"] == {}


@pytest.mark.asyncio
async def test_tools_churn_reports_added_names_with_reasons(ctx):
    """#2382 — a discovery turn shows the added names and the promotion
    reason recorded in the ledger."""
    from decafclaw.tools.tool_registry import record_tool_promotions

    record_tool_promotions(ctx, {"tool_c"}, "tool_search")
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    base = [
        {"type": "function", "function": {"name": "tool_a"}},
        {"type": "function", "function": {"name": "tool_b"}},
    ]

    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], base)
    await ext.on_turn_settle_hook(ctx)
    ext.on_before_llm_call(
        ctx,
        [{"role": "user", "content": "hi"}],
        base + [{"type": "function", "function": {"name": "tool_c"}}],
    )
    await ext.on_turn_settle_hook(ctx)

    data = read_last_request_sidecar(ctx.config, ctx.conv_id)
    churn = data["tools_churn"]
    assert churn["changed"] is True
    assert churn["added"] == ["tool_c"]
    assert churn["reasons"] == {"tool_c": "tool_search"}


@pytest.mark.asyncio
async def test_tools_churn_reports_removed_names(ctx):
    """#2382 — removals (config changes, breaker trips) are visible too,
    even though the ledger has no reason for them."""
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    tools = [
        {"type": "function", "function": {"name": "tool_a"}},
        {"type": "function", "function": {"name": "tool_b"}},
    ]

    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], tools)
    await ext.on_turn_settle_hook(ctx)
    ext.on_before_llm_call(ctx, [{"role": "user", "content": "hi"}], tools[:1])
    await ext.on_turn_settle_hook(ctx)

    data = read_last_request_sidecar(ctx.config, ctx.conv_id)
    churn = data["tools_churn"]
    assert churn["changed"] is True
    assert churn["added"] == []
    assert churn["removed"] == ["tool_b"]


@pytest.mark.asyncio
async def test_tools_churn_tracked_separately_from_system_prompt_changes(ctx):
    """#2382 — system-prompt edits do not mark tools churn changed: the two
    signals are tracked separately."""
    ext = _extension(ctx.config)
    ext.enable(ctx.event_bus)
    tools = [{"type": "function", "function": {"name": "tool_a"}}]

    ext.on_before_llm_call(ctx, [{"role": "system", "content": "v1"}, {"role": "user", "content": "hi"}], tools)
    await ext.on_turn_settle_hook(ctx)
    ext.on_before_llm_call(ctx, [{"role": "system", "content": "v1, edited"}, {"role": "user", "content": "hi"}], tools)
    await ext.on_turn_settle_hook(ctx)

    data = read_last_request_sidecar(ctx.config, ctx.conv_id)
    assert data["tools_churn"]["changed"] is False
    # The system prompt did change — the payload snapshot reflects it while
    # the tools signal stays quiet.
    assert data["messages"][0]["content"] == "v1, edited"

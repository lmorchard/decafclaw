import asyncio
import dataclasses
from unittest.mock import Mock

import pytest

from decafclaw.config import Config
from decafclaw.config_types import AgentConfig
from decafclaw.context import Context
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.metrics import (
    _prom_counters,
    _prom_counts,
    _prom_sums,
    format_prometheus_metrics,
    make_metrics_subscriber,
)


@pytest.fixture
def config(tmp_path):
    return Config(agent=AgentConfig(data_home=str(tmp_path), id="t"))


@pytest.fixture(autouse=True)
def clear_metrics():
    _prom_counters.clear()
    _prom_sums.clear()
    _prom_counts.clear()


@pytest.mark.asyncio
async def test_llm_call_latency_recorded():
    subscriber = make_metrics_subscriber()
    await subscriber({"type": "llm_end", "model": "gpt-4o", "duration_ms": 120.5})

    prom_out = format_prometheus_metrics()
    assert 'llm_calls_total{model="gpt-4o"} 1.0' in prom_out
    assert 'llm_call_latency_ms_sum{model="gpt-4o"} 120.5' in prom_out
    assert 'llm_call_latency_ms_count{model="gpt-4o"} 1' in prom_out


@pytest.mark.asyncio
async def test_tool_usage_metrics_recorded():
    subscriber = make_metrics_subscriber()
    await subscriber(
        {
            "type": "tool_end",
            "tool": "vault_write",
            "result_text": "wrote page",
            "duration_ms": 50.0,
        }
    )

    prom_out = format_prometheus_metrics()
    assert 'tool_calls_total{outcome="success",tool="vault_write"} 1.0' in prom_out
    assert 'tool_duration_ms_sum{outcome="success",tool="vault_write"} 50.0' in prom_out

    await subscriber(
        {
            "type": "tool_end",
            "tool": "bash",
            "result_text": "[error: exit code 1]",
            "duration_ms": 10.0,
        }
    )

    prom_out = format_prometheus_metrics()
    assert 'tool_calls_total{outcome="error",tool="bash"} 1.0' in prom_out
    assert 'errors_total{component="tool",name="bash"} 1.0' in prom_out


def test_metrics_endpoint_or_query(config):
    app = create_app(config, Mock())

    from fastapi.testclient import TestClient

    client = TestClient(app)

    subscriber = make_metrics_subscriber()
    asyncio.run(subscriber({"type": "loop_breaker", "action": "stop"}))

    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "text/plain; charset=utf-8"
    assert 'loop_breaker_trips_total{action="stop"} 1.0' in resp.text


# -- #848 review blockers -----------------------------------------------------


def _config_with_streaming(tmp_path, streaming: bool, **kwargs):
    config = Config(agent=AgentConfig(data_home=str(tmp_path), id="t"), **kwargs)
    return dataclasses.replace(config, llm=dataclasses.replace(config.llm, streaming=streaming))


async def _publish_llm_end(config, stub_llm, **call_kwargs) -> dict:
    """Run one instrumented LLM call and return the ``llm_end`` event."""
    from decafclaw import agent

    bus = EventBus()
    seen: list[dict] = []
    bus.subscribe(lambda event: seen.append(event))

    ctx = Context(config=config, event_bus=bus)
    await agent._call_llm_with_events(ctx, config, [], [], **call_kwargs)

    assert len(stub_llm) == 1, "the LLM seam was not stubbed — this call hit the network"
    return next(e for e in seen if e.get("type") == "llm_end")


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.asyncio
async def test_llm_end_carries_resolved_model_on_default_path(stub_llm, tmp_path, streaming):
    """Regression: ``model`` was ``ctx.active_model``, which is "" unless the
    conversation pinned a named model config — so every default-model call
    landed in ``llm_calls_total{model=""}``. Prometheus cannot distinguish an
    empty label value from an absent one, which made the label useless.
    """
    config = _config_with_streaming(tmp_path, streaming, default_model="gemini-flash")
    ctx_model = Context(config=config, event_bus=EventBus()).active_model
    assert ctx_model == "", "precondition: nothing pinned the model"

    llm_end = await _publish_llm_end(config, stub_llm)
    assert llm_end["model"] == "gemini-flash"


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.asyncio
async def test_llm_end_prefers_explicit_model_override(stub_llm, tmp_path, streaming):
    config = _config_with_streaming(tmp_path, streaming, default_model="gemini-flash")

    llm_end = await _publish_llm_end(config, stub_llm, model_name="opus-5")
    assert llm_end["model"] == "opus-5"


@pytest.mark.asyncio
async def test_label_values_are_escaped_for_exposition():
    """A quote, backslash, or newline in a label value produces a malformed
    exposition line, and Prometheus fails the *entire* scrape on one parse
    error — so one oddly-named model config would drop every metric. Model
    config names are user-supplied, so this is reachable.
    """
    raw_model = 'gpt"4\\o\nbeta'  # a double quote, a backslash, and a newline

    subscriber = make_metrics_subscriber()
    await subscriber({"type": "llm_end", "model": raw_model, "duration_ms": 1.0})

    # Exact line match: also proves the newline did not split the line in two.
    expected = 'llm_calls_total{model="gpt\\"4\\\\o\\nbeta"} 1.0'
    assert expected in format_prometheus_metrics().splitlines()


def test_metrics_module_does_no_io():
    """Metrics are scrape-only by decision: Prometheus owns retention, so a
    sidecar here would duplicate what the scrape target already stores (#848
    removed the JSONL and SQLite surfaces this shipped with).

    Two structural facts keep that true. The subscriber factory takes no
    ``config``, so it cannot reach ``workspace_path``; and the module imports
    nothing that does I/O. Either would have to be undone deliberately.
    """
    import inspect
    from pathlib import Path

    import decafclaw.metrics as metrics_mod

    assert not inspect.signature(make_metrics_subscriber).parameters, (
        "make_metrics_subscriber must take no config — that is what makes a durable write impossible to add by accident"
    )

    source = Path(metrics_mod.__file__).read_text()
    body = source.split('"""', 2)[-1]  # skip the module docstring
    for forbidden in ("sqlite3", "import os", "from pathlib", "open(", "to_thread"):
        assert forbidden not in body, f"{forbidden!r} suggests I/O crept back into metrics.py"


def test_metrics_subscriber_is_config_gated():
    """Structural: the four sibling telemetry subscribers in ``runner.py`` are
    each wired behind a ``config.telemetry.*_enabled`` guard. Without one there
    is no way to stop feeding the endpoint.
    """
    from pathlib import Path

    import decafclaw.runner as runner_mod

    source = Path(runner_mod.__file__).read_text()
    idx = source.index("make_metrics_subscriber")
    preceding = source[:idx]
    guard = "if config.telemetry.metrics_enabled:"
    assert guard in preceding, f"{guard!r} must gate make_metrics_subscriber"
    assert preceding.rindex(guard) > preceding.rindex("config.telemetry.retrieval_enabled")


def test_telemetry_config_exposes_metrics_flag():
    from decafclaw.config_types import TelemetryConfig

    cfg = TelemetryConfig()
    assert cfg.metrics_enabled is True
    # No path fields: the subscriber keeps no sidecar.
    assert not any(
        f.name.startswith("metrics_") and f.name != "metrics_enabled" for f in dataclasses.fields(TelemetryConfig)
    )


# -- scavenger fleet metrics (#1752) -----------------------------------------
#
# The scavenger fleet runs no daemons on the target boxen, so the controller
# records probe/lease/job state here and Prometheus scrapes /metrics instead.
# The helpers are duck-typed (Protocols), so these stubs stand in for the
# skill's HostStatus / EnvReservation dataclasses.


class _StubHostStatus:
    name = "portia"
    arch = "arm64"
    online = True
    eligible = True
    on_ac_power = None
    mem_available_gb = 8.0
    load_avg = "1.25"


class _StubLease:
    env_id = "e1"
    host = "portia"
    kind = "container"
    expires_at = 4600.0


def test_scavenger_host_status_gauges():
    from decafclaw.metrics import record_fleet_host_status

    record_fleet_host_status(_StubHostStatus())
    prom_out = format_prometheus_metrics()
    assert 'scavenger_host_online{arch="arm64",host="portia"} 1.0' in prom_out
    assert 'scavenger_host_eligible{host="portia"} 1.0' in prom_out
    # on_ac_power is None (no battery): exposed as NaN, "not applicable".
    assert 'scavenger_host_on_ac_power{host="portia"} nan' in prom_out
    assert 'scavenger_host_available_memory_bytes{host="portia"} 8589934592.0' in prom_out
    assert 'scavenger_host_load_average{host="portia"} 1.25' in prom_out


def test_scavenger_host_status_ac_power_and_unparseable_load():
    from decafclaw.metrics import record_fleet_host_status

    stub = _StubHostStatus()
    stub.on_ac_power = False
    stub.load_avg = "not-a-number"
    record_fleet_host_status(stub)
    prom_out = format_prometheus_metrics()
    assert 'scavenger_host_on_ac_power{host="portia"} 0.0' in prom_out
    # An unparseable load average is skipped, not fatal.
    assert "scavenger_host_load_average" not in prom_out


def test_scavenger_host_status_offline_and_mem_absent():
    from decafclaw.metrics import record_fleet_host_status

    stub = _StubHostStatus()
    stub.online = False
    stub.eligible = False
    stub.mem_available_gb = None
    record_fleet_host_status(stub)
    prom_out = format_prometheus_metrics()
    assert 'scavenger_host_online{arch="arm64",host="portia"} 0.0' in prom_out
    assert 'scavenger_host_eligible{host="portia"} 0.0' in prom_out
    assert "scavenger_host_available_memory_bytes" not in prom_out


def test_scavenger_lease_gauges_are_snapshots():
    from decafclaw.metrics import record_fleet_leases

    record_fleet_leases({"e1": _StubLease()}, now=1000.0)
    prom_out = format_prometheus_metrics()
    assert 'scavenger_active_leases{host="portia",kind="container"} 1.0' in prom_out
    assert 'scavenger_lease_remaining_seconds{env_id="e1",host="portia",kind="container"} 3600.0' in prom_out

    # A later snapshot replaces the state: the destroyed lease is gone, and a
    # second lease on the same host/kind raises the count instead of adding.
    lease2 = _StubLease()
    lease2.env_id = "e2"
    record_fleet_leases({"e1": _StubLease(), "e2": lease2}, now=1000.0)
    prom_out = format_prometheus_metrics()
    assert 'scavenger_active_leases{host="portia",kind="container"} 2.0' in prom_out
    assert 'scavenger_lease_remaining_seconds{env_id="e2",host="portia",kind="container"} 3600.0' in prom_out

    record_fleet_leases({}, now=1000.0)
    prom_out = format_prometheus_metrics()
    assert "scavenger_active_leases" not in prom_out
    assert "scavenger_lease_remaining_seconds" not in prom_out


def test_scavenger_expired_lease_is_not_active():
    from decafclaw.metrics import record_fleet_leases

    lease = _StubLease()
    lease.expires_at = 500.0  # already expired at now=1000.0
    record_fleet_leases({"old": lease}, now=1000.0)
    prom_out = format_prometheus_metrics()
    assert "scavenger_active_leases" not in prom_out
    assert "scavenger_lease_remaining_seconds" not in prom_out


def test_scavenger_job_metrics():
    from decafclaw.metrics import record_fleet_job

    record_fleet_job("portia", "success", 12.5, offloaded_memory_bytes=16 * 1024**3)
    prom_out = format_prometheus_metrics()
    assert 'scavenger_jobs_total{host="portia",status="success"} 1.0' in prom_out
    assert 'scavenger_job_duration_seconds_sum{host="portia"} 12.5' in prom_out
    assert 'scavenger_job_duration_seconds_count{host="portia"} 1' in prom_out
    assert 'scavenger_offloaded_memory_bytes{host="portia"} 17179869184.0' in prom_out

    record_fleet_job("portia", "timeout", 1800.0)
    prom_out = format_prometheus_metrics()
    assert 'scavenger_jobs_total{host="portia",status="timeout"} 1.0' in prom_out
    assert 'scavenger_job_duration_seconds_count{host="portia"} 2' in prom_out
    # No memory figure for this run: no extra counter series.
    assert prom_out.count('scavenger_offloaded_memory_bytes{host="portia"}') == 1


def test_metrics_endpoint_exports_scavenger_fleet_metrics(config):
    from decafclaw.metrics import record_fleet_host_status, record_fleet_job, record_fleet_leases

    record_fleet_host_status(_StubHostStatus())
    record_fleet_leases({"e1": _StubLease()}, now=1000.0)
    record_fleet_job("portia", "failure", 3.0)

    from fastapi.testclient import TestClient

    app = create_app(config, Mock())
    client = TestClient(app)
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert 'scavenger_host_online{arch="arm64",host="portia"} 1.0' in resp.text
    assert 'scavenger_active_leases{host="portia",kind="container"} 1.0' in resp.text
    assert 'scavenger_jobs_total{host="portia",status="failure"} 1.0' in resp.text

# Observability and Tracing

DecafClaw supports OpenTelemetry (`OTLP`) tracing for agent execution waterfalls.

## How it works

OpenTelemetry spans wrap the agent loop — context composition, LLM calls, tool execution — and export over OTLP when an exporter is configured. Without an exporter the tracing path is inert, so the feature is safe to leave off.

## Instrumented spans

When OpenTelemetry is enabled, DecafClaw records spans for:

- Agent loop iterations (`TurnRunner._run_iteration`)
- Context composition (`ContextComposer.compose`)
- Tool execution (`execute_single_tool`)
- LLM client requests (`call_llm` and `call_llm_streaming`)

## Configuration

Tracing is disabled by default (NoOp tracer). Enable it in `config.json` or with environment variables:

```json
{
  "telemetry": {
    "otlp_endpoint": "http://localhost:4317",
    "otlp_service_name": "decafclaw-local"
  }
}
```

Environment variables: `TELEMETRY_OTLP_ENDPOINT` and `TELEMETRY_OTLP_SERVICE_NAME`.

## Related telemetry

- JSONL sidecars (`tool_usage.jsonl`, `telemetry/retrieval.jsonl`, `reflection/metrics.jsonl`, `telemetry/loop_breaker.jsonl`) provide offline historical reports (`make tool-usage-report`, `make reflection-stats`, `make retrieval-report`). The reflection sidecar is opt-in (#2581): its subscriber is wired only when `reflection.enabled` is true, so a default run writes zero rows and `make reflection-stats` inspects opt-in judge runs only.
- Prometheus `/metrics` provides live aggregate counters and histograms. See [Metrics](metrics.md).

## See also

- [Metrics](metrics.md)
- [Configuration Reference](../setup/config.md)
- Tests: [`tests/test_telemetry_otlp.py`](../../tests/test_telemetry_otlp.py), [`tests/test_telemetry_rotation.py`](../../tests/test_telemetry_rotation.py)

# Observability and Tracing

DecafClaw supports **OpenTelemetry (OTLP)** tracing for agent execution waterfalls.

## Instrumented spans

- **Agent Loop Iterations:** `TurnRunner._run_iteration`
- **Context Composition:** `ContextComposer.compose`
- **Tool Execution:** `execute_single_tool`
- **LLM Client Requests:** `call_llm`, `call_llm_streaming`

## Configuration

Disabled by default (NoOp tracer). Enable via `config.json` or env vars:

```json
{
  "telemetry": {
    "otlp_endpoint": "http://localhost:4317",
    "otlp_service_name": "decafclaw-local"
  }
}
```

Env vars: `TELEMETRY_OTLP_ENDPOINT`, `TELEMETRY_OTLP_SERVICE_NAME`.

## Related telemetry

- **JSONL sidecars** (`tool_usage.jsonl`, `telemetry/retrieval.jsonl`, `reflection/metrics.jsonl`, `telemetry/loop_breaker.jsonl`) — offline historical reports (`make tool-usage-report`, `make reflection-stats`, `make retrieval-report`).
- **Prometheus `/metrics`** — live aggregate counters and histograms. See [Metrics](metrics.md).

# Metrics

Runtime counters and latency exposed at `GET /metrics` in Prometheus text format. In-memory only (process-lifetime; no sidecar — Prometheus owns retention). Fed by `EventBus` subscribers in `src/decafclaw/metrics.py`.

Complements [Observability](observability.md): traces show per-turn waterfalls; `/metrics` tracks aggregate rates and latency.

## Agent loop metrics

| Metric | Type | Labels | Source |
|---|---|---|---|
| `llm_calls_total` | counter | `model` | `llm_end` |
| `llm_call_latency_ms` | histogram | `model` | `llm_end` |
| `llm_time_to_first_token_ms` | histogram | `model` | `llm_end` (`ttft_ms`, streaming only) |
| `llm_completion_tok_per_sec` | histogram | `model` | `llm_end` (`completion_tps`) |
| `llm_tokens_total` | counter | `model`, `kind` (`prompt`/`cached`/`completion`) | `DiagnosticsAndTelemetryExtension` (`ON_TURN_SETTLE`) |
| `tool_calls_total` | counter | `tool`, `outcome` | `tool_end` (`infer_outcome()`) |
| `tool_duration_ms` | histogram | `tool`, `outcome` | `tool_end` |
| `errors_total` | counter | `component`, `name` | `tool_end` (on error) |
| `loop_breaker_trips_total` | counter | `action` | `loop_breaker` (see [Loop Breaker](../behavior/loop-breaker.md)) |

The `model` label resolves to the actual model used (turn override → conversation model → `config.default_model`).

## Scavenger fleet metrics

Recorded by `contrib/skills/scavenger` via `record_fleet_*` helpers in `metrics.py` so target hosts need no monitoring daemons:

| Metric | Type | Labels | Recorded when |
|---|---|---|---|
| `scavenger_host_online` | gauge | `host`, `arch` | `probe_host()` |
| `scavenger_host_eligible` | gauge | `host` | `probe_host()` |
| `scavenger_host_on_ac_power` | gauge | `host` | `probe_host()` (`nan` if N/A) |
| `scavenger_host_available_memory_bytes` | gauge | `host` | `probe_host()` |
| `scavenger_host_load_average` | gauge | `host` | `probe_host()` |
| `scavenger_active_leases` | gauge | `host`, `kind` | Lease mutations (snapshot) |
| `scavenger_lease_remaining_seconds` | gauge | `env_id`, `host`, `kind` | Lease mutations |
| `scavenger_jobs_total` | counter | `host`, `status` | `scavenger_run` / `execute_job` |
| `scavenger_job_duration_seconds` | histogram | `host` | `scavenger_run` / `execute_job` |
| `scavenger_offloaded_memory_bytes` | counter | `host` | `scavenger_run` / `execute_job` |

## Endpoint & recording invariants

- `GET /metrics` is **unauthenticated** (like `/health`); bind `http.host` to localhost or place behind a reverse proxy if untrusted clients can reach the port.
- Label values are escaped for Prometheus text format.
- `EventBus.publish` awaits subscribers inline, so `record_metric` is allocation-only (no I/O or locks) and fail-open.

## Configuration

`telemetry.metrics_enabled: true` (`TELEMETRY_METRICS_ENABLED`). See [Configuration](../setup/config.md#telemetry-audit_log-widgets-secret_policy).

## Known gaps

- Histograms emit `_sum` and `_count` only (no `_bucket` series).
- Cancelled LLM calls still publish `llm_end`, inflating latency averages.
- OpenAPI declares `application/json` for `/metrics` (`text/plain` response).

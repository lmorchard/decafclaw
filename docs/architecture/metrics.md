# Metrics

DecafClaw exposes runtime counters and latency at `GET /metrics` in Prometheus text format. Metrics stay in memory for the lifetime of the process, because Prometheus owns retention. `EventBus` subscribers in `src/decafclaw/metrics.py` record all values.

This endpoint complements [Observability](observability.md): traces show where one turn spent time, while `/metrics` tracks aggregate rates and latency.

## How it works

An allocation-only `EventBus` subscriber (`make_metrics_subscriber`) increments in-memory Prometheus counters as turns, tools, and LLM calls settle; `GET /metrics` renders them in Prometheus text format. Subscribers never block or mutate the turn — recording is fire-and-forget.

## Agent loop metrics

| Metric | Type | Labels | Source |
|---|---|---|---|
| `llm_calls_total` | counter | `model` | `llm_end` |
| `llm_call_latency_ms` | histogram | `model` | `llm_end` |
| `llm_time_to_first_token_ms` | histogram | `model` | `llm_end` (`ttft_ms`, streaming only) |
| `llm_completion_tok_per_sec` | histogram | `model` | `llm_end` (`completion_tps`) |
| `llm_prompt_tokens_total` | counter | `model`, `kind` (`cached`/`uncached`) | `llm_end` (per call, when usage reported; #2283) |
| `llm_tokens_total` | counter | `model`, `kind` (`prompt`/`cached`/`uncached`/`completion`) | `DiagnosticsAndTelemetryExtension` (`ON_TURN_SETTLE`) |
| `llm_cached_prompt_ratio` | gauge | `model` | `DiagnosticsAndTelemetryExtension` (`ON_TURN_SETTLE`; latest call's `cached_tokens / prompt_tokens`, #2255) |
| `tool_calls_total` | counter | `tool`, `outcome` | `tool_end` (`infer_outcome()`) |
| `tool_duration_ms` | histogram | `tool`, `outcome` | `tool_end` |
| `errors_total` | counter | `component`, `name` | `tool_end` (on error) |
| `loop_breaker_trips_total` | counter | `action` | `loop_breaker` (see [Loop Breaker](../behavior/loop-breaker.md)) |

The `model` label resolves to the actual model used for the call: turn override, then conversation model, then `config.default_model`.

## Scavenger fleet metrics

`contrib/skills/scavenger` calls `record_fleet_*` helpers in `metrics.py` so target hosts need no monitoring daemons:

| Metric | Type | Labels | Recorded when |
|---|---|---|---|
| `scavenger_host_online` | gauge | `host`, `arch` | `probe_host()` |
| `scavenger_host_eligible` | gauge | `host` | `probe_host()` |
| `scavenger_host_on_ac_power` | gauge | `host` | `probe_host()` (`nan` if not applicable) |
| `scavenger_host_available_memory_bytes` | gauge | `host` | `probe_host()` |
| `scavenger_host_load_average` | gauge | `host` | `probe_host()` |
| `scavenger_active_leases` | gauge | `host`, `kind` | Lease mutations (snapshot) |
| `scavenger_lease_remaining_seconds` | gauge | `env_id`, `host`, `kind` | Lease mutations |
| `scavenger_jobs_total` | counter | `host`, `status` | `scavenger_run` or `execute_job` |
| `scavenger_job_duration_seconds` | histogram | `host` | `scavenger_run` or `execute_job` |
| `scavenger_offloaded_memory_bytes` | counter | `host` | `scavenger_run` or `execute_job` |

## Process memory and conversation gauges (#2447)

`GET /metrics` folds live process facts in at scrape time, so a slow leak on
the host VM becomes visible before it hits swap:

| Metric | Type | Labels | Recorded when |
|---|---|---|---|
| `decafclaw_process_rss_bytes` | gauge | — | every scrape (`resource.getrusage` high-water mark; bytes on macOS, KiB-scaled elsewhere) |
| `decafclaw_python_heap_bytes` | gauge | — | every scrape **only while `tracemalloc` is enabled** (absent, never fabricated, otherwise) |
| `decafclaw_conversations_tracked` | gauge | — | every scrape, when the app has a `ConversationManager` (`conversation_counts()`) |
| `decafclaw_conversations_busy` | gauge | — | every scrape, when the app has a `ConversationManager` |

The same facts appear in the unauthenticated `/health` JSON: `process.memory_rss_mb`,
`process.python_heap_mb` + `process.heap_tracked` (whether the heap figure is
meaningful), and `busy.tracked` beside the busy-conversation list. Index/cache
counts that health already reported (`embeddings.total`, `schedules.total`)
round out the picture; retention-style assertions over these structures live
in [`tests/test_memory_retention.py`](../../tests/test_memory_retention.py)
(`tracemalloc` delta bounds + `weakref` release across multi-thousand-iteration
churn of the event bus, conversation indexes, and repeated turn composition).

## Endpoint and recording invariants

- `GET /metrics` is unauthenticated, like `/health`. Bind `http.host` to localhost or place it behind a reverse proxy if untrusted clients can reach the port.
- Label values are escaped for Prometheus text format.
- `EventBus.publish` awaits subscribers inline, so `record_metric` is allocation-only (no I/O or locks) and fail-open.

## Configuration

Set `telemetry.metrics_enabled: true` (`TELEMETRY_METRICS_ENABLED`). See [Configuration](../setup/config.md#telemetry-audit_log-widgets-secret_policy).

## Known gaps

- Histograms emit `_sum` and `_count` only, with no `_bucket` series.
- Cancelled LLM calls still publish `llm_end`, which inflates latency averages.
- OpenAPI declares `application/json` for `/metrics` even though the response is `text/plain`.

## See also

- [Observability](observability.md)
- [Architecture Overview](overview.md)
- [Configuration Reference](../setup/config.md)
- Tests: [`tests/test_metrics.py`](../../tests/test_metrics.py), [`tests/test_telemetry_subscribers.py`](../../tests/test_telemetry_subscribers.py), [`tests/test_memory_retention.py`](../../tests/test_memory_retention.py)

"""Prometheus metrics for the agent loop (#10).

In-memory counters and latency sums, scraped by ``GET /metrics`` in Prometheus
text format. Everything is derived from EventBus events the agent loop already
publishes (``llm_end``, ``tool_end``, ``loop_breaker``) — there are no metric
call sites in the loop itself.

Deliberately memory-only: Prometheus owns retention and querying on its side of
the scrape, so a durable sidecar here would be a second copy of data the scrape
target already has. Counters therefore reset on restart, which Prometheus
handles for ``rate()``/``increase()`` via counter-reset detection. Lifetime
totals across restarts are not available, by design.

Fail-open: a metrics error must never break a turn.
"""

import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from typing import Optional, Protocol

from decafclaw.host_metrics import read_process_rss_bytes, read_python_heap_bytes
from decafclaw.tool_telemetry import infer_outcome

log = logging.getLogger(__name__)

# Keyed by metric name, then by the rendered label string:
# _prom_counters["llm_calls_total"]['model="opus-5"'] = 3.0
_prom_counters: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
_prom_sums: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
_prom_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))


def _escape_label_value(value: str) -> str:
    """Escape a label value for the Prometheus text exposition format.

    A raw double quote, backslash, or line feed produces a malformed line, and
    Prometheus fails the *entire* scrape on one parse error — so a single
    oddly-named model config would silently drop every metric, not just its
    own. Backslash first, or the escapes introduced below get re-escaped.
    """
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_labels(labels: dict[str, str]) -> str:
    return ",".join(f'{k}="{_escape_label_value(v)}"' for k, v in sorted(labels.items()))


def record_metric(
    metric_name: str,
    labels: dict[str, str],
    value: float,
    metric_type: str = "counter",
) -> None:
    """Fold one observation into the exposition state.

    Synchronous and allocation-only — safe to call from the event loop, which
    matters because ``EventBus.publish`` awaits its subscribers inline on the
    publishing coroutine.
    """
    label_str = _format_labels(labels)
    if metric_type == "counter":
        _prom_counters[metric_name][label_str] += value
    elif metric_type == "histogram":
        _prom_sums[f"{metric_name}_sum"][label_str] += value
        _prom_counts[f"{metric_name}_count"][label_str] += 1
    elif metric_type == "gauge":
        _prom_counters[metric_name][label_str] = value


def record_process_gauges() -> None:
    """Fold live process memory facts into gauge state (#2447).

    Called by the ``/metrics`` scrape handler, so every scrape reports the
    current RSS high-water mark and — only while ``tracemalloc`` is enabled —
    the traced heap size. Allocation-only like :func:`record_metric`, so it
    is safe to call on the event loop.
    """
    rss = read_process_rss_bytes()
    if rss is not None:
        record_metric("decafclaw_process_rss_bytes", {}, rss, "gauge")
    heap = read_python_heap_bytes()
    if heap is not None:
        record_metric("decafclaw_python_heap_bytes", {}, heap, "gauge")


def record_conversation_gauges(manager) -> None:
    """Fold active conversation counts from a live ``ConversationManager``.

    No manager (or one without the counting method) simply leaves the
    gauges absent — the endpoint reports what it can observe, never a
    fabricated zero. Fail-open: a broken count must not break the scrape.
    """
    counts_fn = getattr(manager, "conversation_counts", None)
    if counts_fn is None:
        return
    try:
        counts = counts_fn()
        tracked = float(counts.get("tracked", 0))
        busy = float(counts.get("busy", 0))
    except Exception as exc:  # fail-open
        log.debug("conversation gauge error: %s", exc)
        return
    record_metric("decafclaw_conversations_tracked", {}, tracked, "gauge")
    record_metric("decafclaw_conversations_busy", {}, busy, "gauge")


# ---------------------------------------------------------------------------
# Scavenger fleet metrics (#1752)
#
# The scavenger fleet (contrib/skills/scavenger) borrows compute from LAN
# machines that deliberately run no daemons, so node_exporter/Cadvisors on the
# target boxen would scrape-timeout every time a laptop lid closes. The
# controller records what its own probes and job runs observe, and Prometheus
# scrapes this endpoint instead. The helpers below are duck-typed (Protocols)
# so core does not import the contrib skill; they stay allocation-only like
# record_metric so they are safe on the event loop.
# ---------------------------------------------------------------------------


class _FleetHostStatus(Protocol):
    """Structural view of a scavenger ``HostStatus`` (one probe result)."""

    name: str
    arch: str
    online: bool
    eligible: bool
    on_ac_power: Optional[bool]
    mem_available_gb: Optional[float]
    load_avg: str


class _FleetLease(Protocol):
    """Structural view of a scavenger ``EnvReservation`` (one lease record)."""

    env_id: str
    host: str
    kind: str
    expires_at: float


def _reset_gauge(metric_name: str) -> None:
    """Drop every series of a gauge so the next record is a full snapshot."""
    _prom_counters.pop(metric_name, None)


def record_fleet_host_status(status: _FleetHostStatus) -> None:
    """Fold one scavenger host probe result into the fleet-health gauges.

    Gauges hold the *latest* probe per host: a host that stops answering is
    simply never updated again, and Prometheus alerts on staleness/absence.
    """
    host = str(status.name)
    record_metric(
        "scavenger_host_online", {"host": host, "arch": str(status.arch)}, 1.0 if status.online else 0.0, "gauge"
    )
    record_metric("scavenger_host_eligible", {"host": host}, 1.0 if status.eligible else 0.0, "gauge")
    # NaN, not absent: "not applicable" (e.g. a desktop with no battery) is a
    # fact worth exposing, and it keeps the label set stable across hosts.
    ac_value = float("nan") if status.on_ac_power is None else (1.0 if status.on_ac_power else 0.0)
    record_metric("scavenger_host_on_ac_power", {"host": host}, ac_value, "gauge")
    if status.mem_available_gb is not None:
        record_metric(
            "scavenger_host_available_memory_bytes",
            {"host": host},
            status.mem_available_gb * 1024**3,
            "gauge",
        )
    if status.load_avg:
        try:
            record_metric("scavenger_host_load_average", {"host": host}, float(status.load_avg), "gauge")
        except ValueError:
            pass


def record_fleet_leases(leases: Mapping[str, _FleetLease], now: Optional[float] = None) -> None:
    """Replace the active-lease gauges with a full snapshot of ``leases``.

    Lease gauges are snapshots, not accumulations: a destroyed or reaped lease
    must disappear from the exposition, so every call resets both lease
    metrics before folding the current cache. Expired-but-not-yet-reaped
    leases are not active and are skipped.
    """
    _reset_gauge("scavenger_active_leases")
    _reset_gauge("scavenger_lease_remaining_seconds")
    if now is None:
        now = time.time()
    counts: dict[str, float] = defaultdict(float)
    for res in leases.values():
        remaining = float(res.expires_at) - now
        if remaining <= 0:
            continue
        counts[_format_labels({"host": str(res.host), "kind": str(res.kind)})] += 1.0
        record_metric(
            "scavenger_lease_remaining_seconds",
            {"env_id": str(res.env_id), "host": str(res.host), "kind": str(res.kind)},
            remaining,
            "gauge",
        )
    for label_str, count in counts.items():
        _prom_counters["scavenger_active_leases"][label_str] = count


def record_fleet_job(
    host: str,
    status: str,
    duration_seconds: float,
    offloaded_memory_bytes: Optional[float] = None,
) -> None:
    """Fold one ephemeral scavenger job outcome into the execution metrics.

    ``status`` is ``success``, ``failure``, or ``timeout``. The duration
    histogram has no buckets (see docs/architecture/metrics.md), so only an average is
    derivable. ``offloaded_memory_bytes`` is the container memory limit of the
    job — the memory this run moved off the controller VM.
    """
    host = str(host)
    record_metric("scavenger_jobs_total", {"host": host, "status": str(status)}, 1, "counter")
    record_metric("scavenger_job_duration_seconds", {"host": host}, float(duration_seconds), "histogram")
    if offloaded_memory_bytes is not None:
        record_metric("scavenger_offloaded_memory_bytes", {"host": host}, float(offloaded_memory_bytes), "counter")


def make_metrics_subscriber() -> Callable[[dict], Awaitable[None]]:
    """EventBus subscriber: turns ``llm_end`` / ``tool_end`` / ``loop_breaker``
    into metrics. Fail-open.
    """

    async def handle(event: dict) -> None:
        try:
            event_type = event.get("type")

            if event_type == "llm_end":
                model = event.get("model") or ""
                duration_ms = event.get("duration_ms") or 0.0
                record_metric("llm_call_latency_ms", {"model": model}, duration_ms, "histogram")
                record_metric("llm_calls_total", {"model": model}, 1, "counter")
                # Throughput metrics (#2189). Both are optional on the event:
                # TTFT only exists for streaming calls that showed a content
                # chunk, and tok/s only when usage reported completion tokens.
                ttft_ms = event.get("ttft_ms")
                if ttft_ms is not None:
                    record_metric("llm_time_to_first_token_ms", {"model": model}, float(ttft_ms), "histogram")
                completion_tps = event.get("completion_tps")
                if completion_tps is not None:
                    record_metric("llm_completion_tok_per_sec", {"model": model}, float(completion_tps), "histogram")
                # Prompt cache split per call (#2283). Optional like the
                # throughput fields: only calls that reported usage emit the
                # pair. A zero cached counter is the cache-miss signal, so
                # both kinds are recorded whenever prompt_tokens is present.
                prompt_tokens = event.get("prompt_tokens")
                if prompt_tokens is not None:
                    cached = float(event.get("cached_tokens") or 0)
                    uncached = max(0.0, float(prompt_tokens) - cached)
                    record_metric("llm_prompt_tokens_total", {"model": model, "kind": "cached"}, cached, "counter")
                    record_metric("llm_prompt_tokens_total", {"model": model, "kind": "uncached"}, uncached, "counter")

            elif event_type == "tool_end":
                tool = event.get("tool") or ""
                # Structured status field first; text-prefix fallback for events
                # that predate it (#1332) — keeps metrics and tool telemetry in
                # agreement on the outcome.
                outcome = infer_outcome(event.get("result_text") or "", event.get("status"))
                duration_ms = event.get("duration_ms") or 0.0
                labels = {"tool": tool, "outcome": outcome}

                record_metric("tool_duration_ms", labels, duration_ms, "histogram")
                record_metric("tool_calls_total", labels, 1, "counter")
                if outcome == "error":
                    record_metric("errors_total", {"component": "tool", "name": tool}, 1, "counter")

            elif event_type == "loop_breaker":
                action = event.get("action") or ""
                record_metric("loop_breaker_trips_total", {"action": action}, 1, "counter")

        except Exception as exc:  # fail-open
            log.debug("metrics subscriber error: %s", exc)

    return handle


def format_prometheus_metrics() -> str:
    """Render the in-memory state in Prometheus text format."""
    lines = []

    for metric_name, labels_dict in _prom_counters.items():
        if metric_name.endswith("_total"):
            lines.append(f"# TYPE {metric_name} counter")
        else:
            lines.append(f"# TYPE {metric_name} gauge")

        for label_str, val in labels_dict.items():
            if label_str:
                lines.append(f"{metric_name}{{{label_str}}} {val}")
            else:
                lines.append(f"{metric_name} {val}")

    for metric_name, labels_dict in _prom_sums.items():
        base_name = metric_name[:-4]  # strip _sum
        lines.append(f"# TYPE {base_name} histogram")
        for label_str, val in labels_dict.items():
            count_name = f"{base_name}_count"
            count = _prom_counts[count_name][label_str]
            if label_str:
                lines.append(f"{metric_name}{{{label_str}}} {val}")
                lines.append(f"{count_name}{{{label_str}}} {count}")
            else:
                lines.append(f"{metric_name} {val}")
                lines.append(f"{count_name} {count}")

    return "\n".join(lines) + "\n"

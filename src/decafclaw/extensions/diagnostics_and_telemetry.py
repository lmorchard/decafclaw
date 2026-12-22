"""Diagnostics and telemetry core extension (#1488).

Writes the Context Inspector's ``last_request.json`` sidecar and records turn
token counters for Prometheus. Both jobs observe the turn loop through
lifecycle hooks only:

- ``BEFORE_LLM_CALL`` captures a frozen snapshot of the request payload the
  core loop is about to send (model, messages, tools, and composer sources).
  Synchronous and allocation-only — no I/O in the turn path.
- ``ON_TURN_SETTLE`` writes the latest snapshot for the conversation and folds
  the turn's token totals into the in-memory metrics registry. The hook is
  dispatched by the core loop as an unawaited background task.

Fail-open everywhere: a capture, write, or metric failure logs a warning and
never raises into the turn. Disabling the extension (or the ``metrics_enabled``
knob for the counters) leaves the core loop running with no sidecar writes.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import hashlib
import json
import logging
from typing import Any, cast

from decafclaw.context_types import ALL_MODES
from decafclaw.events import EventBus, TurnLifecycle
from decafclaw.metrics import record_metric

from . import BaseExtension, register_extension_type

log = logging.getLogger(__name__)


def _conv_id(ctx: Any) -> str:
    return str(getattr(ctx, "conv_id", "") or getattr(ctx, "channel_id", "") or "")


def _resolve_target_model(ctx: Any, config: Any) -> str:
    """Return the model the core loop will actually use.

    Mirrors ``agent._resolve_model_override``: a named ``ctx.active_model``
    wins when it resolves, otherwise the effective default. The legacy
    ``llm_url``/``llm_model`` overrides are not used by the turn loop.
    """
    model_name = getattr(ctx, "active_model", "") or None
    try:
        from decafclaw.llm import _resolve

        return _resolve(config, model_name=model_name).model
    except Exception:
        from decafclaw.model_catalog import effective_default_model

        return model_name or effective_default_model(config) or getattr(config.llm, "model", "")


def _snapshot_sources(ctx: Any) -> list[dict[str, Any]] | None:
    """Serialize the composer's per-source diagnostics, when the turn composed."""
    sources = getattr(getattr(ctx, "composer", None), "last_sources", None)
    if not sources:
        return None
    serialized: list[dict[str, Any]] = []
    for entry in sources:
        if dataclasses.is_dataclass(entry):
            serialized.append(dataclasses.asdict(cast(Any, entry)))
        else:  # pragma: no cover - composer always produces SourceEntry
            serialized.append(dict(entry))
    return serialized


def _prefix_rent(ctx: Any, messages: list[dict], tools: list[dict]) -> dict[str, Any] | None:
    """Fixed-prefix breakdown for the outgoing request (#2283).

    ``system``/``tools`` are measured from the payload about to be sent;
    ``total`` prefers the composer's per-source estimate, which includes
    HEAD-slot contributions beyond system+tools. Returns None when there is
    no prefix to report (no system message, no tools, no composed sources).
    """
    from decafclaw.context_types import fixed_prefix_tokens
    from decafclaw.util import estimate_tokens

    system = next((m for m in messages if m.get("role") == "system"), None)
    system_tokens = estimate_tokens(system.get("content", "") if system else "")
    tools_tokens = estimate_tokens(json.dumps(tools))
    sources = getattr(getattr(ctx, "composer", None), "last_sources", None)
    total = fixed_prefix_tokens(sources) or system_tokens + tools_tokens
    if not total:
        return None
    return {"system": system_tokens, "tools": tools_tokens, "total": total}


def _write_snapshot(config: Any, conv_id: str, snapshot: dict[str, Any]) -> None:
    """Write one conversation's last request payload. Raises on failure.

    No-op for ephemeral conversations (#2798): the last-request sidecar is
    persistent state, and this mode keeps nothing on disk.
    """
    from decafclaw.conversation_paths import last_request_path
    from decafclaw.ephemeral import is_ephemeral

    if is_ephemeral(conv_id):
        return
    path = last_request_path(config, conv_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot, indent=2, default=str), encoding="utf-8")


def _tool_names(tools: list[dict]) -> list[str]:
    return [str(td.get("function", {}).get("name", "")) for td in tools]


def _tools_churn(
    ctx: Any, conv_id: str, tools: list[dict], history: dict[str, tuple[str, list[str]]]
) -> dict[str, Any]:
    """Mid-conversation tools-array churn for this request (#2382).

    Hashes the outgoing ``tools`` array (same digest scheme as
    ``record_prefix``), compares it against the previous LLM call for this
    conversation, and reports what moved: the hash always, ``added`` /
    ``removed`` names and the promotion ``reasons`` (from the ledger in
    ``ctx.skills.data``) when the array changed. Tracked as its own signal —
    separate from the system-prompt fingerprints — so tools-array churn is
    visible per turn instead of hiding in token totals.
    """
    from decafclaw.tools.tool_registry import get_tool_promotions

    digest = hashlib.sha256(json.dumps(tools, sort_keys=True).encode()).hexdigest()
    names = _tool_names(tools)
    previous = history.get(conv_id)
    # History is kept after settle (unlike _snapshots) so churn is measured
    # across turns, not just within one. First observation has no baseline:
    # reported as unchanged.
    history[conv_id] = (digest, names)
    if previous is None or previous[0] == digest:
        return {"hash": digest, "changed": False, "added": [], "removed": [], "reasons": {}}
    prev_names = previous[1]
    prev_set = set(prev_names)
    added = [name for name in names if name not in prev_set]
    removed = [name for name in prev_names if name not in set(names)]
    reasons: dict[str, str] = {}
    if added:
        ledger = {entry.get("name"): entry.get("reason", "") for entry in get_tool_promotions(ctx)}
        for name in added:
            reason = ledger.get(name)
            if reason:
                reasons[name] = reason
    return {"hash": digest, "changed": True, "added": added, "removed": removed, "reasons": reasons}


class DiagnosticsAndTelemetryExtension(BaseExtension):
    """Observe the turn loop for the Context Inspector and Prometheus metrics."""

    default_modes = ALL_MODES

    def __init__(self, options: dict[str, Any], config: Any):
        super().__init__(name="diagnostics_and_telemetry")
        self.options = options or {}
        self.config = config
        # conv_id -> frozen snapshot captured by the latest BEFORE_LLM_CALL.
        # Turns are serialized per conversation, so one entry is enough; it is
        # replaced on every call and consumed by the turn's settle hook.
        self._snapshots: dict[str, dict[str, Any]] = {}
        # conv_id -> (tools-array digest, ordered tool names) from the
        # previous BEFORE_LLM_CALL (#2382). Kept across settle so tools-array
        # churn is measured between turns, not just within one.
        self._tools_history: dict[str, tuple[str, list[str]]] = {}

    def enable(self, bus: EventBus) -> list[str]:
        self.disable(bus)
        self.subscription_ids = [
            bus.subscribe(TurnLifecycle.BEFORE_LLM_CALL, self.on_before_llm_call),
            bus.subscribe(TurnLifecycle.ON_TURN_SETTLE, self.on_turn_settle_hook),
        ]
        return self.subscription_ids

    def disable(self, bus: EventBus) -> None:
        super().disable(bus)
        self._snapshots.clear()
        self._tools_history.clear()

    def on_before_llm_call(self, ctx: Any, messages: list[dict], tools: list[dict]) -> None:
        """Capture the outgoing request payload; never mutate it."""
        conv_id = _conv_id(ctx)
        if not conv_id:
            return
        try:
            # Deep copy: the loop appends tool results to the same message list
            # after the call, and the snapshot must stay what the provider saw.
            snapshot: dict[str, Any] = {
                "model": _resolve_target_model(ctx, self.config),
                "messages": copy.deepcopy(messages),
                "tools": copy.deepcopy(tools),
            }
            sources = _snapshot_sources(ctx)
            if sources is not None:
                snapshot["sources"] = sources
            # #2283 — record the fixed-prefix rent this request pays so the
            # sidecar shows what the harness costs apart from history.
            rent = _prefix_rent(ctx, messages, tools)
            if rent is not None:
                snapshot["prefix_rent"] = rent
            # #2382 — tools-array churn: hash plus added/removed names and
            # promotion reasons, tracked separately from system-prompt
            # changes so mid-conversation tools mutations are visible.
            snapshot["tools_churn"] = _tools_churn(ctx, conv_id, tools, self._tools_history)
            self._snapshots[conv_id] = snapshot
        except Exception as exc:  # fail-open observer
            log.warning("Diagnostics snapshot capture failed for %s: %s", conv_id, exc)

    async def on_turn_settle_hook(self, ctx: Any, _transcript: list[dict] | None = None) -> None:
        """Persist the turn's last request and token counters. Fail-open."""
        conv_id = _conv_id(ctx)
        if not conv_id:
            return
        snapshot = self._snapshots.pop(conv_id, None)
        if snapshot is not None:
            try:
                # File I/O off the event loop; the core dispatches this hook as
                # an unawaited task so it never delays turn settlement.
                await asyncio.to_thread(_write_snapshot, self.config, conv_id, snapshot)
            except Exception as exc:  # fail-open observer
                log.warning("Failed to write last request sidecar for %s: %s", conv_id, exc)
        self._record_token_metrics(ctx, snapshot)

    def _record_token_metrics(self, ctx: Any, snapshot: dict[str, Any] | None) -> None:
        try:
            if not getattr(getattr(self.config, "telemetry", None), "metrics_enabled", True):
                return
            tokens = getattr(ctx, "tokens", None)
            if tokens is None:
                return
            model = snapshot.get("model") if snapshot else _resolve_target_model(ctx, self.config)
            if not model:
                return
            prompt_total = getattr(tokens, "total_prompt", 0)
            cached_total = getattr(tokens, "total_cached_prompt", 0)
            counters = {
                "prompt": prompt_total,
                "cached": cached_total,
                # Uncached split (#2283): prompt tokens the provider served
                # fresh. Derived, so it costs nothing extra to observe.
                "uncached": max(0, prompt_total - cached_total),
                "completion": getattr(tokens, "total_completion", 0),
            }
            for kind, value in counters.items():
                if value:
                    record_metric("llm_tokens_total", {"model": model, "kind": kind}, value, "counter")
            # Cache-hit visibility (#2255): without this ratio nobody can tell
            # whether the provider's implicit prefix cache is actually hitting.
            # Gauge the latest call so a busted prefix (e.g. a tool-schema
            # rewrite) shows up immediately instead of hiding in totals.
            last_prompt = getattr(tokens, "last_prompt", 0)
            if last_prompt:
                ratio = getattr(tokens, "last_cached_prompt", 0) / last_prompt
                record_metric("llm_cached_prompt_ratio", {"model": model}, ratio, "gauge")
        except Exception as exc:  # fail-open observer
            log.warning("Failed to record token metrics: %s", exc)


register_extension_type("diagnostics_and_telemetry", DiagnosticsAndTelemetryExtension, default_enabled=True)

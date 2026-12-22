"""Compaction core extension (#1490).

Owns the compaction *policy* for the turn loop: whether the context budget is
over threshold and, if so, running ``compaction.compact_history`` (which
dispatches ``PRE_COMPACTION`` to sibling extensions, summarizes, and rewrites
the transcript and file ledger).

Core still drives *when* the check runs — after each LLM call with actual
prompt usage, and after a provider context-length error — because compaction
rewrites live history and performs an LLM call of its own. That work cannot
live inside a bounded ``PRE_COMPOSE`` collector, so the turn loop looks up the
enabled instance through ``ctx.extension_manager`` and calls
``maybe_compact`` / ``compact`` directly.

Eager background compaction (#2662): with ``eager_threshold_ratio`` set (or
the identically named extension option), the extension also subscribes
``ON_TURN_SETTLE``. A turn settling above ``ratio * threshold`` (but below the
hard threshold) stages a summary out-of-band via ``compaction.eager``; the
next ``maybe_compact`` over the hard threshold adopts the staged summary when
the history prefix still matches, instead of stalling the turn on the
summarizer. Staging and adoption are both fail-open.

Disabled (``extensions.compaction.enabled: false``), core stops performing
proactive compaction and reactive overflow recovery; the bounded LLM recovery
policy still handles the resulting provider error. Options override the
legacy``config.compaction`` policy fields this extension owns:

- ``max_tokens`` — fixed threshold fallback.
- ``threshold_ratio`` — fraction of the resolved model context window.
- ``eager_threshold_ratio`` — eager background staging watermark.

Summarization settings (``model``, ``preserve_turns``, decisions slice, memory
sweep) stay on ``config.compaction`` because ``compact_history`` reads them.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any

from decafclaw import compaction
from decafclaw.compaction import eager as compaction_eager
from decafclaw.context_types import ALL_MODES
from decafclaw.events import EventBus, TurnLifecycle

from . import BaseExtension, register_extension_type

log = logging.getLogger(__name__)


class CompactionExtension(BaseExtension):
    """Compaction policy service consulted by the turn loop."""

    default_modes = ALL_MODES

    def __init__(self, options: dict[str, Any], config: Any):
        super().__init__(name="compaction")
        self.options = options or {}
        self.config = config
        # Parse policy knobs once; a malformed option is reported and ignored
        # rather than turning every turn's budget check into an exception.
        self._max_tokens = self._parse_option("max_tokens", int)
        self._threshold_ratio = self._parse_option("threshold_ratio", float)
        self._eager_threshold_ratio = self._parse_option("eager_threshold_ratio", float)
        # Eager background compaction (#2662): staged candidates keyed by
        # conversation key, plus the in-flight staging tasks (held by
        # reference so asyncio cannot garbage-collect them mid-run, and used
        # as the duplicate-staging guard).
        self._staged: dict[str, compaction_eager.StagedCompaction] = {}
        self._eager_tasks: dict[str, asyncio.Task] = {}

    def _parse_option(self, name: str, coerce: Any) -> Any:
        if name not in self.options:
            return None
        try:
            return coerce(self.options[name])
        except (TypeError, ValueError):
            log.warning("Invalid compaction option %s=%r; ignoring", name, self.options[name])
            return None

    def enable(self, bus: EventBus) -> list[str]:
        """Subscribe the eager-staging settle hook; core invokes compaction directly."""
        self.disable(bus)
        self.subscription_ids = [bus.subscribe(TurnLifecycle.ON_TURN_SETTLE, self.on_turn_settle_hook)]
        return self.subscription_ids

    def _policy_config(self, config: Any) -> Any:
        """Apply extension options over the legacy ``compaction`` section."""
        overrides: dict[str, Any] = {}
        if self._max_tokens is not None:
            overrides["max_tokens"] = self._max_tokens
        if self._threshold_ratio is not None:
            overrides["threshold_ratio"] = self._threshold_ratio
        if self._eager_threshold_ratio is not None:
            overrides["eager_threshold_ratio"] = self._eager_threshold_ratio
        if not overrides:
            return config
        return replace(config, compaction=replace(config.compaction, **overrides))

    def threshold(self, ctx: Any, config: Any, *, lowered: int | None = None) -> int:
        """Resolve the effective auto-compaction token threshold."""
        from decafclaw.context_composer import effective_compaction_threshold

        return effective_compaction_threshold(self._policy_config(config), ctx, lowered=lowered)

    # -- Eager background compaction (#2662) ------------------------------------

    def _resolve_eager_ratio(self, config: Any) -> float | None:
        """Effective eager watermark ratio: extension option wins over config."""
        ratio = self._eager_threshold_ratio
        if ratio is None:
            ratio = getattr(getattr(config, "compaction", None), "eager_threshold_ratio", None)
        if ratio is None:
            return None
        try:
            ratio = float(ratio)
        except (TypeError, ValueError):
            log.warning("Invalid eager_threshold_ratio %r; eager compaction disabled", ratio)
            return None
        if not 0.0 < ratio <= 1.0:
            log.warning("eager_threshold_ratio=%r outside (0, 1]; eager compaction disabled", ratio)
            return None
        return ratio

    async def on_turn_settle_hook(self, ctx: Any, transcript: list | None = None) -> None:
        """Stage an eager compaction when a settled turn crossed the watermark.

        Fail-open observer: every failure is logged and swallowed. The heavy
        work runs in an unawaited task (``_stage_eager_background``), so turn
        delivery never waits on the summarizer.
        """
        try:
            config = getattr(ctx, "config", None) or self.config
            ratio = self._resolve_eager_ratio(config)
            if ratio is None:
                return
            tokens = getattr(ctx, "tokens", None)
            prompt_tokens = getattr(tokens, "last_prompt", 0) or 0
            if not prompt_tokens:
                return
            threshold = self.threshold(ctx, config)
            if threshold <= 0:
                return
            watermark = int(threshold * ratio)
            # Stage only inside the band ahead of the hard threshold: at or
            # over it, the synchronous path owns compaction.
            if not watermark < prompt_tokens < threshold:
                return
            history = getattr(ctx, "history", None)
            if not history:
                return
            conv_id = ctx.key()
            existing = self._eager_tasks.get(conv_id)
            if existing is not None and not existing.done():
                return
            # Snapshot the settled list synchronously so the boundary is the
            # settle point even if later turns mutate the live list first.
            snapshot = list(history)
            self._eager_tasks[conv_id] = asyncio.create_task(
                self._stage_eager_background(ctx, config, conv_id, snapshot)
            )
        except Exception:
            log.warning("Eager compaction settle hook failed", exc_info=True)

    async def _stage_eager_background(self, ctx: Any, config: Any, conv_id: str, snapshot: list) -> None:
        """Out-of-band summarization for one settled turn; never affects a turn."""
        try:
            staged = await asyncio.wait_for(
                compaction_eager.stage_compaction_summary(ctx, config, conv_id, snapshot),
                timeout=compaction_eager.EAGER_STAGE_TIMEOUT_SEC,
            )
            if staged is not None:
                self._staged[conv_id] = staged
        except asyncio.TimeoutError:
            log.warning(
                "Eager compaction staging for %s timed out after %.0fs; candidate discarded",
                conv_id,
                compaction_eager.EAGER_STAGE_TIMEOUT_SEC,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.error("Eager compaction staging failed for %s", conv_id, exc_info=True)
        finally:
            self._eager_tasks.pop(conv_id, None)

    def _take_staged(self, conv_id: str, history: list) -> compaction_eager.StagedCompaction | None:
        """Consume the staged candidate for ``conv_id`` if it still matches.

        Pops the entry unconditionally: a diverged history (manual compact,
        fork, cancellation rewrite, restore) yields ``None`` and the caller
        falls back to synchronous ``compact_history``.
        """
        staged = self._staged.get(conv_id)
        if staged is None:
            return None
        del self._staged[conv_id]
        if not compaction_eager.validate_staged(staged, history):
            log.info(
                "Staged eager compaction for %s no longer matches the history head; discarded",
                conv_id or "unknown",
            )
            return None
        return staged

    @staticmethod
    def _note_compaction(tokens: Any, threshold: int) -> None:
        """Record a successful compaction in the turn's token bookkeeping."""
        tokens.compaction_count_this_turn += 1
        post_est = (
            tokens.post_compaction_estimate
            if tokens.post_compaction_estimate is not None
            else tokens.last_compaction_estimate
        )
        tokens.post_compaction_estimate = post_est
        tokens.last_compaction_brought_below_threshold = post_est is not None and post_est < threshold

    async def compact(self, ctx: Any, history: list) -> bool:
        """Run compaction; fail-open so a summarizer error cannot crash a turn."""
        try:
            return await compaction.compact_history(ctx, history)
        except Exception:
            log.error("Compaction failed", exc_info=True)
            return False

    @staticmethod
    def _repeat_compaction_blocked(tokens: Any, threshold: int) -> bool:
        """Per-turn limit (#2206): True when a repeat attempt this turn must skip.

        Compaction cannot run repeatedly per tool-iteration within a single
        turn unless an earlier run brought the estimate below threshold.
        """
        if tokens is None or tokens.compaction_count_this_turn == 0:
            return False
        last_est = (
            tokens.post_compaction_estimate
            if tokens.post_compaction_estimate is not None
            else tokens.last_compaction_estimate
        )
        if last_est is not None:
            blocked = last_est >= threshold
        else:
            blocked = not tokens.last_compaction_brought_below_threshold
        if blocked:
            log.info(
                "Compaction already ran this turn and did not bring estimate below threshold; skipping repeat attempt"
            )
        return blocked

    async def _adopt_staged(self, ctx: Any, config: Any, conv_id: str, history: list) -> bool:
        """Adopt a matching staged eager candidate (#2662), or return False.

        False covers all three non-adoption outcomes — no candidate, a
        diverged history, or a failed apply — so the caller falls back to
        the synchronous path.
        """
        staged = self._take_staged(conv_id, history)
        if staged is None:
            return False
        log.info("Adopting staged eager compaction for %s (boundary=%d)", conv_id or "unknown", staged.boundary)
        compacted = await compaction_eager.apply_staged_summary(ctx, config, conv_id, history, staged)
        if not compacted:
            log.warning(
                "Staged eager compaction could not be applied for %s; falling back to synchronous compaction",
                conv_id or "unknown",
            )
        return compacted

    async def maybe_compact(
        self,
        ctx: Any,
        history: list,
        prompt_tokens: int,
        *,
        lowered: int | None = None,
    ) -> bool:
        """Compact when actual prompt usage exceeds the effective threshold."""
        config = getattr(ctx, "config", None) or self.config
        threshold = self.threshold(ctx, config, lowered=lowered)
        conv_id = getattr(ctx, "conv_id", "") or ""
        history_tokens = compaction.estimate_history_tokens(history) if history else 0
        log.info(
            "Compaction check: conv_id=%s, prompt_tokens=%s, history_tokens=%s, threshold=%s",
            conv_id or "unknown",
            prompt_tokens,
            history_tokens,
            threshold,
        )
        if not prompt_tokens or prompt_tokens <= threshold:
            return False
        tokens = getattr(ctx, "tokens", None)
        if self._repeat_compaction_blocked(tokens, threshold):
            return False
        log.info("Token budget exceeded (%s > %s), triggering compaction", prompt_tokens, threshold)
        # Eager adoption (#2662): a matching staged snapshot replaces the
        # summarizer LLM call; anything else falls back to the sync path.
        compacted = await self._adopt_staged(ctx, config, conv_id or ctx.key(), history)
        if not compacted:
            compacted = await self.compact(ctx, history)
        if compacted and tokens is not None:
            self._note_compaction(tokens, threshold)
        return compacted

    @staticmethod
    def overflow_threshold(prompt_tokens: int, estimated_tokens: int) -> int:
        """Turn-local threshold after a provider context-length error."""
        return max(1000, int((prompt_tokens or estimated_tokens or 10000) * 0.8))


def find_compaction_extension(ctx: Any) -> CompactionExtension | None:
    """Return the enabled CompactionExtension for this context, if any."""
    manager = getattr(ctx, "extension_manager", None)
    if manager is None:
        return None
    try:
        for name in manager.list_extensions():
            if not manager.is_enabled(name):
                continue
            extension = manager.get(name)
            if isinstance(extension, CompactionExtension):
                return extension
    except Exception:  # fail-open lookup
        log.warning("Compaction extension lookup failed", exc_info=True)
    return None


register_extension_type("compaction", CompactionExtension, default_enabled=True)

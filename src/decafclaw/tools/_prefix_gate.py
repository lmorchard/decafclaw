"""Leader-first prefix-cache warm-up gate for parallel delegate batches (#2437).

When ``delegate_tasks`` fans out same-model children, every child's first
LLM call misses the provider's prompt prefix cache and pays cold prefill
together (on both cached cloud routes and local llama.cpp-style servers).
The gate lets child 0 (the batch leader) start immediately and holds
same-model siblings until the leader emits its first LLM signal (the
provider cache entry is now readable), the leader finishes or fails, or
``max_wait_s`` elapses — at most one leader TTFT of stagger instead of N
cold prefills.

Prior art: NousResearch/hermes-agent ``agent/subagents/prefix_gate.py``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from decafclaw.events import EventBus

log = logging.getLogger(__name__)

# Event types that indicate the leader's provider request has produced
# response content — the moment the prompt prefix cache is readable.
# Children do not stream (``on_stream_chunk`` is None on child contexts),
# so ``llm_end`` is the first observable signal; ``llm_stream_chunk`` is
# matched for forward compatibility if chunk events are ever emitted.
_WARMUP_EVENT_TYPES = frozenset({"llm_stream_chunk", "llm_end"})


class PrefixCacheGate:
    """Holds same-model siblings of a delegate batch behind the leader.

    The leader (child 0) never waits — it starts immediately and its first
    LLM signal (or its completion) opens the gate. Siblings whose resolved
    model differs from the leader's get ``"different-model"`` immediately:
    their provider cache entries are unrelated, so they must not wait on
    each other. Same-model siblings block in :meth:`wait` until released,
    the stagger cap elapses (``"timeout"`` — they start anyway), or the
    parent's cancellation event fires (``"cancelled"`` — they must not
    launch orphaned LLM calls).
    """

    def __init__(
        self,
        *,
        max_wait_s: float,
        event_bus: EventBus | None = None,
        leader_context_id: str = "",
        leader_model: str = "",
    ):
        self._max_wait_s = max_wait_s
        self._leader_model = leader_model
        self._released = asyncio.Event()
        self._reason = ""
        self._event_bus = event_bus
        self._leader_context_id = leader_context_id
        self._sub_id: str | None = None

    @property
    def leader_model(self) -> str:
        return self._leader_model

    @property
    def released(self) -> bool:
        """True once the gate has opened (release is sticky)."""
        return self._released.is_set()

    @property
    def reason(self) -> str:
        """Why the gate opened; ``""`` while still closed."""
        return self._reason

    def start(self) -> None:
        """Subscribe to the leader's first-signal events on the bus."""
        if self._event_bus is None or self._sub_id is not None or not self._leader_context_id:
            return

        def _on_event(event: dict) -> None:
            if event.get("context_id") != self._leader_context_id:
                return
            if event.get("type") in _WARMUP_EVENT_TYPES:
                self.release("leader-first-signal")

        self._sub_id = self._event_bus.subscribe(_on_event)

    def stop(self) -> None:
        """Remove the bus subscription (idempotent)."""
        if self._event_bus is not None and self._sub_id is not None:
            self._event_bus.unsubscribe(self._sub_id)
            self._sub_id = None

    def release(self, reason: str) -> None:
        """Open the gate; later releases are no-ops."""
        if not self._released.is_set():
            self._reason = reason
            log.debug("delegate_tasks: prefix-cache gate released (%s)", reason)
            self._released.set()

    async def wait(self, model_key: str, cancelled: asyncio.Event | None = None) -> str:
        """Block a sibling until the gate opens, the cap elapses, or cancellation.

        Args:
            model_key: The sibling's resolved model. When it differs from
                the leader's, return ``"different-model"`` without waiting.
            cancelled: The parent's cancellation event. When set, waiting
                siblings unblock with ``"cancelled"`` and must not launch.

        Returns ``"released"``, ``"timeout"``, ``"cancelled"``, or
        ``"different-model"``.
        """
        if model_key != self._leader_model:
            return "different-model"
        if self._released.is_set():
            return "released"
        if cancelled is not None and cancelled.is_set():
            return "cancelled"

        released_wait = asyncio.ensure_future(self._released.wait())
        cancel_wait = asyncio.ensure_future(cancelled.wait()) if cancelled is not None else None
        try:
            await asyncio.wait(
                [w for w in (released_wait, cancel_wait) if w is not None],
                timeout=self._max_wait_s,
                # FIRST_COMPLETED is explicit because asyncio.wait's default
                # is ALL_COMPLETED — the released wait would otherwise hold
                # the sibling until the cap even after cancellation.
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            released_wait.cancel()
            if cancel_wait is not None:
                cancel_wait.cancel()

        if self._released.is_set():
            return "released"
        if cancelled is not None and cancelled.is_set():
            return "cancelled"
        return "timeout"

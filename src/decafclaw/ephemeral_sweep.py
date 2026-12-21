"""Ephemeral temporary-chat TTL sweep (#2739).

Background pass that drops temporary chats idle longer than
``config.ephemeral.ttl_sec``. Mirrors :class:`~decafclaw.idle_compaction.
IdleCompactionSweeper`: constructed by :class:`~decafclaw.conversation_manager.
ConversationManager`, ``start()`` is a no-op when the TTL is ``<= 0``, and
``shutdown()`` stops the task so it cannot outlive the server.

A sweep tick only removes registry entries and manager state; the
conversation simply stops existing — there is no disk state to clean, which
is the point of ephemeral mode. Clients holding a dropped conversation
discover it on their next send ("Conversation not found").
"""

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .conversation_manager import ConversationManager

log = logging.getLogger(__name__)

_DEFAULT_SWEEP_INTERVAL_SEC = 60.0


class EphemeralSweeper:
    """Drops idle temporary chats on a fixed interval (#2739)."""

    def __init__(self, config: Any, manager: "ConversationManager"):
        self.config = config
        self.manager = manager
        self._task: asyncio.Task | None = None
        self._stopping = asyncio.Event()

    # -- lifecycle ----------------------------------------------------------

    def _ttl(self) -> float:
        try:
            return float(self.config.ephemeral.ttl_sec)
        except (TypeError, ValueError, AttributeError):
            return 0.0

    def _sweep_interval(self) -> float:
        try:
            return max(1.0, float(self.config.ephemeral.sweep_interval_sec))
        except (TypeError, ValueError, AttributeError):
            return _DEFAULT_SWEEP_INTERVAL_SEC

    def start(self) -> None:
        """Start the sweep loop if the TTL is positive and it is not running."""
        if self._task is not None and not self._task.done():
            return
        if self._ttl() <= 0:
            log.debug("Ephemeral TTL sweep disabled (ephemeral.ttl_sec <= 0)")
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="ephemeral-ttl-sweep")
        log.info("Ephemeral TTL sweep started (ttl_sec=%s, sweep every %ss)", self._ttl(), self._sweep_interval())

    async def stop(self) -> None:
        """Cancel the sweep task and wait for it to finish."""
        task = self._task
        self._stopping.set()
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Fail-open: one bad sweep must not kill the loop.
                log.exception("Ephemeral TTL sweep tick failed")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self._sweep_interval())
                return  # stop() was requested while waiting
            except asyncio.TimeoutError:
                continue

    # -- sweep --------------------------------------------------------------

    def tick(self, now: float | None = None) -> list[str]:
        """Run one sweep pass; return the conv_ids dropped.

        A conversation with an in-flight turn or a pending confirmation is
        deferred (its idle clock restarts), never dropped mid-work — the
        same races :class:`~decafclaw.idle_compaction.IdleCompactionSweeper`
        avoids. Dropping removes the registry entry and the manager state,
        so the conversation simply stops existing.
        """
        from . import ephemeral

        now = now if now is not None else time.monotonic()
        ttl = self._ttl()
        if ttl <= 0:
            return []
        dropped: list[str] = []
        for conv_id in ephemeral.ephemeral_ids():
            entry = ephemeral.entry_of(conv_id)
            if entry is None or now - entry.last_activity < ttl:
                continue
            state = self.manager._conversations.get(conv_id)
            if state is not None and self._in_flight(state):
                # Defer: refresh the idle clock so the next tick re-checks.
                ephemeral.touch_ephemeral(conv_id)
                continue
            ephemeral.drop_ephemeral(conv_id)
            if state is not None:
                self.manager._conversations.pop(conv_id, None)
            dropped.append(conv_id)
        if dropped:
            log.info("Ephemeral TTL sweep dropped %d chat(s)", len(dropped))
        return sorted(dropped)

    def _in_flight(self, state: Any) -> bool:
        """True when a turn or confirmation is live for ``state``."""
        if state.busy:
            return True
        if state.agent_task is not None and not state.agent_task.done():
            return True
        if state.pending_confirmation is not None or state.confirmation_queue:
            return True
        return False
"""Ephemeral conversation lifecycle machinery for ConversationManager (#2798).

An ephemeral conversation lives only in this process: the process-lifetime
registry (:mod:`decafclaw.ephemeral`) holds its record, and
:class:`ConversationManager` owns the in-memory state the registry protects.
This module holds the manager-side machinery that makes the no-persistence
contract hold:

- **Idle TTL** — ``EPHEMERAL_IDLE_TTL_SEC`` of silence drops the conversation.
  Enforcement is two-layered: lazy checks at every manager entry point that
  resolves state (:meth:`EphemeralLifecycle._check_ephemeral_expiry`), plus a
  proactive background sweep (:meth:`EphemeralLifecycle.start_ephemeral_sweep`,
  started by the runner beside ``idle_compaction.start()`` and stopped by
  ``manager.shutdown()``).
- **Close** — :meth:`EphemeralLifecycle.discard_conversation` drops the
  registry entry, the conversation state, and any in-memory queued turns.
- **Restart** — the registry is process memory, so it dies with the process;
  every probe of an old ephemeral id then reports "unknown".

:class:`EphemeralLifecycle` is a mixin: :class:`ConversationManager` keeps
its public API (``is_ephemeral``, ``discard_conversation``, ``sweep_ephemeral``,
``start_ephemeral_sweep``/``stop_ephemeral_sweep``) and the state fields it
initializes in ``__init__``; the mixin supplies the machinery over them. This
mirrors :mod:`decafclaw.idle_compaction` (#2736): the sweep logic lives in its
own module, the manager keeps only the wiring.
"""

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from .ephemeral import ephemeral_conv_ids, is_ephemeral, last_activity, unmark_ephemeral
from .inbox import purge_inbox_memory

if TYPE_CHECKING:
    from .conversation_manager import ConversationState

log = logging.getLogger(__name__)

# Ephemeral conversation idle TTL (#2798). An ephemeral conversation that has
# seen no activity for this long is dropped. The TTL is named here, beside the
# lifecycle machinery that enforces it, so no use site inlines the number.
EPHEMERAL_IDLE_TTL_SEC = 30 * 60
# Cadence of the background sweep that proactively drops idle ephemeral
# conversations (the runner starts it; lazy access-point checks also enforce
# the TTL for callers that never start the sweep).
EPHEMERAL_SWEEP_INTERVAL_SEC = 60


class EphemeralLifecycle:
    """Mixin supplying the ephemeral TTL/discard machinery to ConversationManager.

    The manager initializes the state fields below in its ``__init__``; the
    mixin only reads and assigns them, so the class keeps one owner of
    conversation state.
    """

    # -- Manager-owned state the mixin operates on (set in ConversationManager.__init__)
    _conversations: dict[str, "ConversationState"]
    _ephemeral_sweep_task: asyncio.Task | None
    _ephemeral_sweep_stopping: asyncio.Event
    _ephemeral_sweep_interval: float

    def is_ephemeral(self, conv_id: str) -> bool:
        """True when ``conv_id`` is an ephemeral conversation of this process."""
        return is_ephemeral(conv_id)

    def _check_ephemeral_expiry(self, conv_id: str) -> None:
        """Drop an ephemeral conversation whose idle TTL has elapsed.

        Lazy enforcement at access points: every manager entry point that
        resolves conversation state passes through here, so an idle-expired
        ephemeral conversation reports "unknown" instead of resurrecting.
        Busy conversations are never dropped (activity is happening); the
        background sweep (:meth:`sweep_ephemeral`) applies the same rule.
        """
        if not is_ephemeral(conv_id):
            return
        last = last_activity(conv_id)
        if last is None or time.monotonic() - last < EPHEMERAL_IDLE_TTL_SEC:
            return
        state = self._conversations.get(conv_id)
        if state is not None and state.busy:
            return
        log.info("Ephemeral conversation %s idle past TTL (%ss); dropping", conv_id[:8], EPHEMERAL_IDLE_TTL_SEC)
        self.discard_conversation(conv_id)

    def discard_conversation(self, conv_id: str) -> bool:
        """Drop an ephemeral conversation's in-memory state (close or TTL).

        Removes the registry entry, the conversation state, and any
        in-memory queued turns. Returns False for non-ephemeral
        conversations — those persist through the normal archive/index
        delete path and must not be dropped here.
        """
        if not is_ephemeral(conv_id):
            return False
        self._conversations.pop(conv_id, None)
        unmark_ephemeral(conv_id)
        purge_inbox_memory(conv_id)
        log.info("Discarded ephemeral conversation %s", conv_id[:8])
        return True

    def sweep_ephemeral(self) -> list[str]:
        """Drop every ephemeral conversation idle past the TTL. One pass.

        Returns the dropped conv_ids. Busy conversations are skipped (their
        activity clock refreshes when the turn settles).
        """
        dropped: list[str] = []
        now = time.monotonic()
        for conv_id in ephemeral_conv_ids():
            last = last_activity(conv_id)
            if last is not None and now - last < EPHEMERAL_IDLE_TTL_SEC:
                continue
            state = self._conversations.get(conv_id)
            if state is not None and state.busy:
                continue
            self.discard_conversation(conv_id)
            dropped.append(conv_id)
        return dropped

    def start_ephemeral_sweep(self, interval_sec: float = EPHEMERAL_SWEEP_INTERVAL_SEC) -> None:
        """Start the background idle-TTL sweep for ephemeral conversations.

        Called by the runner beside ``idle_compaction.start()``; stopped by
        :meth:`stop_ephemeral_sweep` from the manager's shutdown. A no-op when
        a sweep is already running or no event loop is available (test
        contexts that never start one).
        """
        if self._ephemeral_sweep_task is not None and not self._ephemeral_sweep_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.debug("No running loop; ephemeral sweep not started (lazy TTL checks still apply)")
            return
        self._ephemeral_sweep_stopping.clear()
        self._ephemeral_sweep_interval = max(1.0, float(interval_sec))
        self._ephemeral_sweep_task = loop.create_task(self._ephemeral_sweep_loop(), name="ephemeral-ttl-sweep")

    async def stop_ephemeral_sweep(self) -> None:
        """Cancel the background sweep and wait for it to finish."""
        self._ephemeral_sweep_stopping.set()
        task = self._ephemeral_sweep_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._ephemeral_sweep_task = None

    async def _ephemeral_sweep_loop(self) -> None:
        while not self._ephemeral_sweep_stopping.is_set():
            try:
                self.sweep_ephemeral()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Fail-open: one bad sweep must not kill the loop.
                log.exception("Ephemeral TTL sweep tick failed")
            try:
                await asyncio.wait_for(self._ephemeral_sweep_stopping.wait(), timeout=self._ephemeral_sweep_interval)
                return  # stop() was requested while waiting
            except asyncio.TimeoutError:
                continue

"""Idle auto-compaction sweep (#2736).

Conversations that grow large and then sit untouched would otherwise wait
until the next user prompt arrives before compacting — a latency stall the
user feels on returning hours or days later. This module adds an opt-in
background pass (``compaction.idle_timeout_sec > 0``) that compacts settled,
idle conversations above a size floor through the same
``compaction.compact_history`` path the turn loop uses, so a returning user
finds a compacted transcript instead of paying the compaction cost mid-turn.

The sweep lives beside :class:`~decafclaw.conversation_manager.ConversationManager`
because the idle state it reads (``last_settled_at``, the busy/confirmation
flags, the workflow journal) is manager-owned. The actual compaction is
delegated to the enabled ``CompactionExtension`` (see
``extensions/compaction.py``), so disabling that extension also disables
idle compaction, and the fail-open ``compact`` wrapper keeps a summarizer
error from corrupting ``archive.jsonl`` / ``compacted.jsonl``.

Limits honored here:

- A conversation with an in-flight turn, a pending or queued confirmation,
  or a ``running`` workflow journal is skipped — idle compaction never races
  live work.
- Interactive transcripts stay inspectable in ``archive.jsonl``; only the
  LLM compaction boundary (``compacted.jsonl`` + the in-memory history the
  next turn loads) advances.
- Each settle generation is compacted at most once: a successful sweep
  consumes the current ``last_settled_at`` value, and only a new settled
  turn re-arms eligibility.
"""

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from .compaction import estimate_history_tokens
from .context import Context
from .extensions.compaction import find_compaction_extension

if TYPE_CHECKING:
    from .conversation_manager import ConversationManager, ConversationState

log = logging.getLogger(__name__)

# Fallback sweep interval when the configured value is missing or malformed.
_DEFAULT_SWEEP_INTERVAL_SEC = 60.0


class IdleCompactionSweeper:
    """Background sweep that idle-compacts settled conversations (#2736).

    Constructed by :class:`ConversationManager` (which owns the conversation
    states it scans). ``start()`` is a no-op unless
    ``config.compaction.idle_timeout_sec > 0``; ``stop()`` is called from the
    manager's shutdown so the task cannot outlive the server.
    """

    def __init__(self, config: Any, manager: "ConversationManager"):
        self.config = config
        self.manager = manager
        self._task: asyncio.Task | None = None
        self._stopping = asyncio.Event()

    # -- lifecycle ----------------------------------------------------------

    def _enabled(self) -> bool:
        try:
            return float(self.config.compaction.idle_timeout_sec) > 0
        except (TypeError, ValueError):
            return False

    def start(self) -> None:
        """Start the sweep loop if enabled and not already running."""
        if self._task is not None and not self._task.done():
            return
        if not self._enabled():
            log.debug("Idle auto-compaction disabled (compaction.idle_timeout_sec <= 0)")
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="idle-compaction-sweep")
        log.info(
            "Idle auto-compaction sweep started (idle_timeout_sec=%s, sweep every %ss)",
            self.config.compaction.idle_timeout_sec,
            self._sweep_interval(),
        )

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

    def _sweep_interval(self) -> float:
        try:
            return max(1.0, float(self.config.compaction.idle_sweep_interval_sec))
        except (TypeError, ValueError):
            return _DEFAULT_SWEEP_INTERVAL_SEC

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Fail-open: one bad sweep must not kill the loop.
                log.exception("Idle compaction sweep tick failed")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self._sweep_interval())
                return  # stop() was requested while waiting
            except asyncio.TimeoutError:
                continue

    # -- sweep --------------------------------------------------------------

    async def tick(self, now: float | None = None) -> list[str]:
        """Run one sweep pass over tracked conversations.

        Returns the conv_ids that were idle-compacted. Never raises for a
        per-conversation failure: each candidate is isolated so one bad
        summarizer cannot stop the sweep (fail-open).
        """
        now = now if now is not None else time.monotonic()
        compacted: list[str] = []
        for conv_id, state in list(self.manager._conversations.items()):
            if not self._eligible(state, now):
                continue
            try:
                if await self._compact_idle(state):
                    compacted.append(conv_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Idle compaction failed for conv %s", conv_id[:8])
        return compacted

    def _eligible(self, state: "ConversationState", now: float) -> bool:
        """True when ``state`` is idle past the timeout and safe to compact."""
        try:
            timeout = float(self.config.compaction.idle_timeout_sec)
        except (TypeError, ValueError):
            return False
        if timeout <= 0:
            return False
        # Only conversations that settled during this process: a restart
        # loses the settle clock, and the first prompt's normal threshold
        # compaction still covers restored transcripts.
        if state.last_settled_at <= 0:
            return False
        # Each settle generation is compacted at most once (#2736 success
        # condition): a new turn must settle to re-arm eligibility.
        if state.last_settled_at <= state.idle_compacted_settled_at:
            return False
        if now - state.last_settled_at < timeout:
            return False
        # Never race a live turn or queued dispatch.
        if state.busy:
            return False
        if state.agent_task is not None and not state.agent_task.done():
            return False
        # Never race a confirmation wait (active slot or FIFO queue).
        if state.pending_confirmation is not None or state.confirmation_queue:
            return False
        # Never race an active workflow.
        if self._workflow_running(state.conv_id):
            return False
        return True

    def _workflow_running(self, conv_id: str) -> bool:
        """True when a workflow journal for ``conv_id`` says ``running``.

        Fails closed: a journal that cannot be read is treated as running,
        because compacting under an unknown workflow state is the risky side
        of the error.
        """
        from .workflow.journal import load_journal

        try:
            journal = load_journal(self.config, conv_id)
        except Exception:
            log.warning("Idle compaction: workflow journal read failed for %s", conv_id[:8], exc_info=True)
            return True
        return journal is not None and journal.status == "running"

    async def _compact_idle(self, state: "ConversationState") -> bool:
        """Compact one eligible conversation; True when it compacted."""
        ext = find_compaction_extension(self.manager)
        if ext is None:
            # Compaction extension disabled: no proactive compaction policy
            # exists, so idle compaction must not run either.
            return False

        # Floor check on the in-memory history the next turn would load.
        # A fresh list keeps the compaction rewrite off the live
        # ``state.history`` object: if a turn starts while the LLM summary
        # runs, the running turn keeps its own list and the next turn loads
        # the compacted one from the swap below (or from disk).
        history = list(state.history or [])
        cfg = self.config.compaction
        if cfg.idle_min_tokens and estimate_history_tokens(history) < cfg.idle_min_tokens:
            log.debug(
                "Idle compaction skipped for %s: %s tokens below floor %s",
                state.conv_id[:8],
                estimate_history_tokens(history),
                cfg.idle_min_tokens,
            )
            return False
        if cfg.idle_min_messages and len(history) < cfg.idle_min_messages:
            log.debug(
                "Idle compaction skipped for %s: %s messages below floor %s",
                state.conv_id[:8],
                len(history),
                cfg.idle_min_messages,
            )
            return False

        # A turn-context shell for the conversation: compaction reads
        # ``config``/``key()``/``event_bus`` off it and rewrites ``history``
        # in place; the manager wiring keeps PRE_COMPACTION hooks and
        # publish working as they do mid-turn.
        ctx = Context(config=self.config, event_bus=self.manager.event_bus)
        ctx.conv_id = state.conv_id
        ctx.channel_id = state.conv_id
        ctx.extension_manager = self.manager.extension_manager
        ctx.manager = self.manager

        compacted = await ext.compact(ctx, history)
        if compacted:
            # Publish the compacted view to the conversation. The swap is a
            # single attribute assignment, so a concurrent turn holding the
            # old list is unaffected; ``load_history`` serves the new list
            # (or disk) to the next turn.
            state.history = history
            # Consume this settle generation so subsequent ticks skip until
            # a new turn settles (#2736: no repeated re-compaction).
            state.idle_compacted_settled_at = state.last_settled_at
            log.info(
                "Idle-compacted conv %s (%s messages, settled %.0fs ago)",
                state.conv_id[:8],
                len(history),
                time.monotonic() - state.last_settled_at,
            )
        return compacted

"""Mise en Place prompt injection for wake turns (#2162).

Autonomous wakes (scheduled tasks, calendar events such as Morning Briefing,
and Heartbeat ticks) previously started blind and spent exploratory tool calls
assembling situational state. This module collects a scoped
:class:`~decafclaw.mise.MiseSnapshot` during prompt assembly and renders it as
the transient ``<mise_en_place>`` working-memory block.

The block is never archived: it mounts through the ``WORKING_MEMORY`` slot, so
later turns cannot replay a stale snapshot. Collection is gated by
``config.mise.enabled`` and fails open — a collector error leaves the wake
turn without the block rather than breaking it.
"""

from __future__ import annotations

import enum
import logging
from typing import TYPE_CHECKING

from .context_types import TaskMode
from .extensions import ContextSlot
from .mise import (
    LIGHTWEIGHT_SECTIONS,
    MiseSnapshot,
    collect_mise,
)
from .util import estimate_tokens

if TYPE_CHECKING:
    from .context import Context
    from .context_types import SourceEntry

log = logging.getLogger(__name__)


class MiseScope(enum.Enum):
    """Which sections a turn should collect, or whether to skip collection."""

    SKIP = "skip"
    #: Core lightweight sections for Heartbeat and other low-cost wakes.
    LIGHTWEIGHT = "lightweight"
    #: Every registered probe, including trusted skill contributions.
    ALL = "all"


def scope_for_ctx(ctx: "Context") -> MiseScope:
    """Choose the mise section scope for a turn.

    Only unattended, exploratory wakes get a snapshot. Interactive and child
    agent turns keep their existing context assembly. Heartbeat and ordinary
    scheduled/background wakes get the lightweight core sections; a calendar
    wake (Morning Briefing and friends) can use everything registered.
    """
    task_mode = getattr(ctx, "task_mode", None)
    if task_mode is TaskMode.HEARTBEAT or task_mode is TaskMode.SCHEDULED:
        return MiseScope.LIGHTWEIGHT
    if task_mode is TaskMode.BACKGROUND_WAKE:
        metadata = getattr(ctx, "turn_metadata", None) or {}
        if metadata.get("calendar_event_id"):
            return MiseScope.ALL
        return MiseScope.LIGHTWEIGHT
    return MiseScope.SKIP


def sections_for_scope(scope: MiseScope) -> list[str] | None:
    """Return the section ids to collect; ``None`` means every registered probe."""
    if scope is MiseScope.LIGHTWEIGHT:
        return list(LIGHTWEIGHT_SECTIONS)
    if scope is MiseScope.ALL:
        return None
    return []


def is_quiet(snapshot: MiseSnapshot) -> bool:
    """True when every section is healthy and nothing needs attention."""
    return all(section.status in ("ok", "idle") and section.attention_count == 0 for section in snapshot.sections)


def fast_exit_sentinel(ctx: "Context", snapshot: MiseSnapshot) -> str | None:
    """Return the sentinel a clean wake may answer with, or ``None``.

    The sentinel is guidance, not a hard short-circuit: the model still owns
    the turn, but a clean state board tells it not to open exploratory tool
    loops. Only Heartbeat has a quiet-cycle sentinel; calendar wakes such as
    Morning Briefing always produce their own output, and scheduled tasks
    need a narrative summary even when nothing happened.
    """
    if not snapshot.sections or not is_quiet(snapshot):
        return None
    if getattr(ctx, "task_mode", None) is TaskMode.HEARTBEAT:
        return "HEARTBEAT_OK"
    return None


def render_prompt_block(snapshot: MiseSnapshot, *, sentinel: str | None = None) -> str:
    """Render a compact, scannable ``<mise_en_place>`` body.

    Each section contributes status, attention count, one-line summary, and
    pointers only — never the structured ``data`` payload. The working-memory
    envelope adds the surrounding ``<mise_en_place>`` tag from the message
    role, so this text stays unwrapped.
    """
    lines = [
        f"attention: {snapshot.attention_count}",
    ]
    for section in snapshot.sections:
        lines.append(
            f"- {section.name}: {section.status} "
            f"(attention {section.attention_count}) — {section.summary or '(no summary)'}"
        )
        if section.error:
            lines.append(f"  error: {section.error}")
        for pointer in section.pointers[:3]:
            lines.append(f"  pointer: {pointer}")
    if sentinel:
        lines.append(f"No section needs attention. Reply with {sentinel} and do not run exploratory tool calls.")
    return "\n".join(lines)


async def compose_mise_context(ctx: "Context") -> tuple[list[dict], "SourceEntry | None"]:
    """Collect and render the mise block for this turn, if it is a wake.

    Returns ``(messages, source_entry)``. Both are empty/None when mise is
    disabled, the turn is not a wake, collection returns no sections, or the
    collector raises. The caller mounts the message into working memory.
    """
    config = getattr(ctx, "config", None)
    mise_config = getattr(config, "mise", None)
    if not getattr(mise_config, "enabled", False):
        return [], None

    scope = scope_for_ctx(ctx)
    if scope is MiseScope.SKIP:
        return [], None

    try:
        snapshot = await collect_mise(ctx, sections=sections_for_scope(scope))
    except Exception:  # noqa: BLE001 - a wake turn must survive a broken collector
        log.warning("Mise en Place collection failed; wake turn continues without it", exc_info=True)
        return [], None

    if not snapshot.sections:
        return [], None

    text = render_prompt_block(snapshot, sentinel=fast_exit_sentinel(ctx, snapshot))
    from .context_types import SourceEntry

    return (
        [{"role": "mise_en_place", "content": text}],
        SourceEntry(
            source="mise_en_place",
            tokens_estimated=estimate_tokens(text),
            items_included=len(snapshot.sections),
            slot=ContextSlot.WORKING_MEMORY.value,
        ),
    )

"""Mise en Place prompt injection for wake turns (#2162) and Home turns (#2341).

Autonomous wakes (scheduled tasks, calendar events such as Morning Briefing,
and unattended system turns) previously started blind and spent exploratory
tool calls assembling situational state. This module collects a scoped
:class:`~decafclaw.mise.MiseSnapshot` during prompt assembly and renders it as
the transient ``<mise_en_place>`` working-memory block.

Attended turns on the user's Home conversation (#2341) get the same block
from a short-TTL cache, so voice/mobile PTT check-ins ("anything need me?")
answer in one turn without exploratory tool loops — and a rapid series of
check-ins never each pays a full collection.

The block is never archived: it mounts through the ``WORKING_MEMORY`` slot, so
later turns cannot replay a stale snapshot. Collection is gated by
``config.mise.enabled`` and fails open — a collector error leaves the wake
turn without the block rather than breaking it.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import time
from typing import TYPE_CHECKING

from .context_types import TaskMode
from .extensions import ContextSlot
from .mise import (
    LIGHTWEIGHT_SECTIONS,
    MiseSnapshot,
    collect_mise,
)
from .util import estimate_tokens
from .web.conversations import is_home_conv_id

if TYPE_CHECKING:
    from .context import Context
    from .context_types import SourceEntry

log = logging.getLogger(__name__)


class MiseScope(enum.Enum):
    """Which sections a turn should collect, or whether to skip collection."""

    SKIP = "skip"
    #: Core lightweight sections for unattended system turns and other low-cost wakes.
    LIGHTWEIGHT = "lightweight"
    #: Every registered probe, including trusted skill contributions.
    ALL = "all"
    #: Attended turns on the user's Home conversation (#2341): the same
    #: lightweight sections as wakes, served from a short-TTL cache.
    HOME = "home"


def scope_for_ctx(ctx: "Context") -> MiseScope:
    """Choose the mise section scope for a turn.

    Unattended, exploratory wakes get a snapshot: unattended system turns and
    ordinary scheduled/background wakes get the lightweight core sections; a
    calendar wake (Morning Briefing and friends) can use everything registered.
    Attended turns on the user's Home conversation get the lightweight
    sections from the TTL cache (#2341). Interactive turns elsewhere and
    child agent turns keep their existing context assembly.
    """
    task_mode = getattr(ctx, "task_mode", None)
    if task_mode is TaskMode.UNATTENDED or task_mode is TaskMode.SCHEDULED:
        return MiseScope.LIGHTWEIGHT
    if task_mode is TaskMode.BACKGROUND_WAKE:
        metadata = getattr(ctx, "turn_metadata", None) or {}
        if metadata.get("calendar_event_id"):
            return MiseScope.ALL
        return MiseScope.LIGHTWEIGHT
    if task_mode is TaskMode.INTERACTIVE and is_home_conv_id(getattr(ctx, "conv_id", "") or ""):
        return MiseScope.HOME
    return MiseScope.SKIP


def sections_for_scope(scope: MiseScope) -> list[str] | None:
    """Return the section ids to collect; ``None`` means every registered probe."""
    if scope is MiseScope.LIGHTWEIGHT or scope is MiseScope.HOME:
        return list(LIGHTWEIGHT_SECTIONS)
    if scope is MiseScope.ALL:
        return None
    return []


#: How long a collected Home snapshot stays reusable (#2341). Home check-ins
#: are short and rapid-fire; a minute-old board is fresh enough and keeps a
#: PTT question from paying a full collection each time.
HOME_MISE_TTL_SEC = 60.0

_home_cache: MiseSnapshot | None = None
_home_cache_at: float = 0.0
_home_lock = asyncio.Lock()


def reset_home_mise_cache() -> None:
    """Drop the cached Home snapshot (tests and config reloads)."""
    global _home_cache, _home_cache_at
    _home_cache = None
    _home_cache_at = 0.0


async def _collect_home_snapshot(ctx: "Context") -> MiseSnapshot:
    """Return the cached Home snapshot, collecting at most once per TTL.

    The lock serializes concurrent Home turns so a burst of check-ins after
    expiry triggers one collection, not one per turn; waiters then read the
    fresh entry.
    """
    global _home_cache, _home_cache_at
    async with _home_lock:
        now = time.monotonic()
        if _home_cache is not None and now - _home_cache_at < HOME_MISE_TTL_SEC:
            return _home_cache
        snapshot = await collect_mise(ctx, sections=list(LIGHTWEIGHT_SECTIONS))
        _home_cache = snapshot
        _home_cache_at = time.monotonic()
        return snapshot


def is_quiet(snapshot: MiseSnapshot) -> bool:
    """True when every section is healthy and nothing needs attention."""
    return all(section.status in ("ok", "idle") and section.attention_count == 0 for section in snapshot.sections)


def fast_exit_sentinel(ctx: "Context", snapshot: MiseSnapshot) -> str | None:
    """Return the sentinel a clean wake may answer with, or ``None``.

    The sentinel is guidance, not a hard short-circuit: the model still owns
    the turn, but a clean state board tells it not to open exploratory tool
    loops. Only unattended system turns have a quiet-cycle sentinel; calendar
    wakes such as Morning Briefing always produce their own output, and
    scheduled tasks need a narrative summary even when nothing happened.
    """
    if not snapshot.sections or not is_quiet(snapshot):
        return None
    if getattr(ctx, "task_mode", None) is TaskMode.UNATTENDED:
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
        if scope is MiseScope.HOME:
            snapshot = await _collect_home_snapshot(ctx)
        else:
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

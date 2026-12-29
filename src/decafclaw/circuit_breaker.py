"""Per-tool circuit breaker — a consecutive-failure error budget for tool calls.

A tool that fails ``AgentConfig.tool_error_budget`` consecutive times within a
conversation has its circuit "opened": further calls to that tool during the
conversation fail fast with a ``ToolResult`` error instead of executing, so an
agent retry loop against a broken tool stops wasting tokens, network capacity,
and user time. A successful call resets that tool's consecutive failure count
to zero.

Once open, the breaker does not latch forever: after
``AgentConfig.tool_breaker_cooldown_sec`` (a "half-open" window) one call is let
through as a probe. If it succeeds the circuit closes; if it fails the breaker
re-opens and the cooldown restarts. ``cooldown <= 0`` restores the original
permanent latch (#2395). A security denial is classified
``ToolStatus.DENIED`` by :func:`decafclaw.media.derive_tool_status`, so it moves
neither counter — the guard fired, the tool did not break. A deterministic
pre-flight refusal is classified ``ToolStatus.REFUSED`` (set explicitly at the
refusal site, #2472) and likewise moves neither counter.

This is distinct from the two other breakers that sound similar:

- ``conversation_manager``'s turn-rate breaker (``_circuit_breaker_*``,
  configured via ``mattermost.circuit_breaker_*``) rate-limits *user turns*
  per conversation.
- ``loop_breaker.LoopBreaker`` detects identical-argument thrash within a
  single turn.

State is per-conversation and in-memory only (keyed by ``Context.key()``): it
survives across non-user turns of a conversation but is never persisted to disk
and is lost on process restart. A **user** turn forgets it, so a tool that
tripped on an external precondition is retryable once the person reports the fix
(#2851).

See https://github.com/lmorchard/decafclaw/issues/325.
"""

from __future__ import annotations

import dataclasses
import time


@dataclasses.dataclass
class ToolCircuitBreaker:
    """Consecutive-failure counts per tool for one conversation.

    The breaker is "open" for a tool once its consecutive failure count
    reaches ``budget`` (see :meth:`is_open`). ``budget <= 0`` disables the
    breaker: every check reports closed. An executed call that errors
    increments the count; one that succeeds resets it to zero. A fast-fail
    while open is not an execution, so it leaves the count untouched.

    An open breaker recovers through a half-open window: once it has been open
    for the cooldown, :meth:`is_open` reports closed so a single probe call runs.
    A success resets the count and closes it; another failure re-opens it and
    restarts the cooldown. ``cooldown <= 0`` keeps the breaker latched until a
    success (the pre-#2395 behaviour).
    """

    _counts: dict[str, int] = dataclasses.field(default_factory=dict)
    # Monotonic timestamp when each tool was first observed open while a
    # cooldown was in force, i.e. when the half-open window started. Set lazily
    # by `is_open` (which is the only place that runs on every call), so it
    # survives across turns and is forgotten by `reset`/`record_success`.
    _opened_at: dict[str, float] = dataclasses.field(default_factory=dict)

    def is_open(self, name: str, budget: int, *, cooldown: float = 0, now: float | None = None) -> bool:
        """True when ``name`` should fail fast *right now*.

        A tool whose consecutive failure count has reached ``budget`` is open,
        except during the half-open window: once it has been open for
        ``cooldown`` seconds, this reports closed so exactly one probe call is
        allowed through. ``budget <= 0`` disables the breaker (always closed);
        ``cooldown <= 0`` disables recovery (open stays open until a success).

        ``now`` defaults to the wall clock; callers pass a value mainly in
        tests. The open instant is recorded lazily on the first check that finds
        the count at or above budget, so a breaker opened by a direct
        ``record_failure`` still gets a well-defined cooldown start.
        """
        if budget <= 0:
            return False
        if self._counts.get(name, 0) < budget:
            self._opened_at.pop(name, None)
            return False
        if cooldown <= 0:
            return True
        if now is None:
            now = time.monotonic()
        opened = self._opened_at.get(name)
        if opened is None:
            self._opened_at[name] = now
            return True
        return (now - opened) < cooldown

    def count(self, name: str) -> int:
        """Current consecutive failure count for ``name`` (0 if never seen)."""
        return self._counts.get(name, 0)

    def remaining_cooldown(self, name: str, *, cooldown: float = 0, now: float | None = None) -> float | None:
        """Seconds left in the half-open window, or None when no retry time exists.

        Returns None when ``cooldown <= 0``: the breaker stays latched until a
        success, so no retry time can be named. Otherwise it reports how long
        until the half-open probe is allowed. ``is_open`` stamps ``_opened_at``
        on the first check that finds the count at or above budget, so the
        first call after opening reports the full cooldown.
        """
        if cooldown <= 0:
            return None
        opened = self._opened_at.get(name)
        if opened is None:
            return float(cooldown)
        current = time.monotonic() if now is None else now
        return max(0.0, cooldown - (current - opened))

    def record_failure(self, name: str) -> None:
        """Increment ``name``'s consecutive failure count after an errored call."""
        self._counts[name] = self._counts.get(name, 0) + 1
        # A fresh failure re-opens the tool: restart its half-open window.
        self._opened_at.pop(name, None)

    def record_success(self, name: str) -> None:
        """Reset ``name``'s consecutive failure count to zero."""
        self._counts[name] = 0
        self._opened_at.pop(name, None)

    def reset(self, name: str) -> None:
        """Forget ``name``'s count entirely."""
        self._counts.pop(name, None)
        self._opened_at.pop(name, None)


# In-memory registry of per-conversation breakers, keyed by conversation key
# (``Context.key()``). Survives across turns of a conversation; lost on
# process restart (never persisted to disk). The lifecycle mirrors
# ``ConversationManager._conversations``, which also holds per-conversation
# state in memory for the life of the process.
_BREAKERS: dict[str, ToolCircuitBreaker] = {}


def get_breaker(conv_key: str) -> ToolCircuitBreaker:
    """Return the circuit breaker for ``conv_key``, creating it on first use."""
    breaker = _BREAKERS.get(conv_key)
    if breaker is None:
        breaker = ToolCircuitBreaker()
        _BREAKERS[conv_key] = breaker
    return breaker


def forget_breaker(conv_key: str) -> None:
    """Drop ``conv_key``'s breaker state entirely.

    Used at the start of a user turn (#2851): the failure budget exists to stop
    an *agent* retry loop, so new human input must be able to clear it. Dropping
    the entry rather than zeroing the counts also releases the half-open
    timestamps, so a fresh turn starts with no cooldown in force.
    """
    _BREAKERS.pop(conv_key, None)


def reset_for_user_turn(ctx) -> None:
    """Forget the breaker for ``ctx``'s conversation at the start of a user turn.

    The budget exists to stop an *agent* retry loop. Without this, a tool that
    tripped on an external precondition (network partition, expired login) still
    fast-fails on the first call after the person reports it fixed, and the agent
    burns the turn sleeping out the cooldown (#2851). Non-user kinds do not call
    this, so an unattended retry loop cannot launder its own failures by
    starting a turn.

    Takes the context rather than a key so the reset uses the same
    ``Context.key()`` derivation as the tool call site — one definition of which
    state belongs to a conversation, so a reset cannot miss the entry a call
    would read.
    """
    forget_breaker(ctx.key())


def clear_breakers() -> None:
    """Drop all breaker state. Used by tests to isolate cases."""
    _BREAKERS.clear()

"""Replay-safety policy for workflow tool calls (#920).

A workflow tool call may have an external side effect (send an email, flip
a remote flag). When the process dies between the side effect and the
journal write, recovery must decide whether re-running the tool is safe.
The decision requires TWO declarations, both conservative:

  1. The policy persisted with the intent at record time (stored policy).
  2. The CURRENT implementation's declaration — a tool function marked
     with :func:`declare_replay_safe`.

If either declaration is missing, the tool is unsafe: recovery surfaces
the partial-execution uncertainty instead of retrying. Skill and MCP tool
semantics are unknown to this policy, so they default to unsafe — only
callables that explicitly opt in can ever be replayed.

Exactly-once delivery of an external effect is NOT manufactured here: a
journal can only avoid blind retries. Real exactly-once semantics require
idempotency keys or reconciliation at the external service.
"""

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

#: Attribute name a tool callable carries to declare replay safety.
REPLAY_SAFE_ATTR = "__wf_replay_safe__"


def declare_replay_safe(fn):
    """Mark a tool implementation as safe to re-execute during replay recovery.

    Usable as a decorator or a plain marker call. Idempotent. Callables that
    refuse attribute assignment (some builtins) stay unsafe with a warning —
    the conservative default always wins.
    """
    try:
        setattr(fn, REPLAY_SAFE_ATTR, True)
    except (AttributeError, TypeError) as exc:
        log.warning("cannot mark %r replay-safe (%s); it stays unsafe", fn, exc)
    return fn


def _resolve_tool_callable(ctx: "Context", name: str) -> Any | None:
    """Resolve a tool name to its callable, mirroring `execute_tool`'s
    lookup order (skill-provided `extra` first, then the global registry).

    MCP tools (`mcp__*`) route through the MCP registry and are deliberately
    NOT resolved here: their semantics are unknown to this policy, so they
    stay unsafe.
    """
    from decafclaw.tools import SEARCH_TOOLS, TOOLS

    extra = ctx.tools.extra or {}
    return extra.get(name) or TOOLS.get(name) or SEARCH_TOOLS.get(name)


def is_replay_safe(ctx: "Context", name: str) -> bool:
    """True only when the tool's current implementation explicitly declares
    replay safety. Missing metadata (unregistered names, undeclared callables,
    MCP tools) defaults to unsafe."""
    fn = _resolve_tool_callable(ctx, name)
    if fn is None:
        return False
    return getattr(fn, REPLAY_SAFE_ATTR, False) is True


def replay_policy(ctx: "Context", name: str) -> str:
    """The policy string persisted with a tool intent: "safe" or "unsafe"."""
    return "safe" if is_replay_safe(ctx, name) else "unsafe"

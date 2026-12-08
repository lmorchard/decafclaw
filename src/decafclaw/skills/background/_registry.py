"""Canonical background-job manager registry (#2271).

``background`` is an always-loaded skill: activation loads its tools.py via
``_import_tools_module("decafclaw_skill_background", ...)``, which execs the
source as a FRESH module object every time. A module-level registry inside
tools.py would therefore exist once per loaded instance, while shell_tools'
auto-promotion handoff and ssh_tools register jobs through the statically
imported ``decafclaw.skills.background.tools`` — a disjoint ``_managers``
dict. Jobs registered through one module object were invisible to the other,
so ``shell_background_status``/``shell_background_stop`` answered
``[error: job '<job_id>' not found]`` for auto-promoted jobs and
``shell_background_list`` reported none.

This module is a regular package module: exactly one instance per process,
never re-exec'd by the skill loader. The static tools.py and every
skill-loaded instance re-export these names, so all registrations land in
the same ``_managers`` dict no matter which module object resolves them.

``BackgroundJobManager`` is imported lazily inside ``_get_job_manager``:
tools.py re-exports this module at module level (and tools.py imports
shell_tools at module level), so a module-level import of tools here would
close a tools → _registry → tools cycle at import time.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from decafclaw.context import Context
    from decafclaw.skills.background.tools import BackgroundJobManager

# Module-level registry keyed by conv_id. We can't use ctx.skills.data
# because it gets JSON-serialized for persistence, and BackgroundJobManager
# contains non-serializable state (subprocess handles, asyncio tasks, deques).
# Mutate it in place (item assignment, .clear()) — rebinding the name here or
# in a re-exporting module would split the registry again (#2271).
_managers: dict[str, "BackgroundJobManager"] = {}


def _get_job_manager(ctx: "Context") -> "BackgroundJobManager":
    """Get or create the per-conversation BackgroundJobManager."""
    from decafclaw.skills.background.tools import BackgroundJobManager

    conv_id = ctx.conv_id or ctx.context_id
    if conv_id not in _managers:
        _managers[conv_id] = BackgroundJobManager()
    manager = _managers[conv_id]
    # Clean up empty managers to prevent unbounded growth of _managers dict
    empty = [cid for cid, m in _managers.items() if not m.jobs and cid != conv_id]
    for cid in empty:
        del _managers[cid]
    return manager


def get_job_manager(ctx: "Context") -> "BackgroundJobManager":
    """Public accessor for the per-conversation job manager (#2171).

    Other tool modules (ssh_tools) share the same registry so job IDs, status,
    stop, and list observe every background process in the conversation.
    """
    return _get_job_manager(ctx)

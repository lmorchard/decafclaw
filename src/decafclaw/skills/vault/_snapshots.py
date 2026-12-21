"""Vault snapshot tools — git-versioned ``vault/agent`` history (#2738).

The implementation lives here (not in ``tools.py``) so the already-oversized
``tools.py`` only pays the wiring cost: the ratchet baseline is shrink-only.
``tools.py`` folds :data:`SNAPSHOT_TOOLS` and :data:`SNAPSHOT_TOOL_DEFINITIONS`
into its registries.

Two tools:

- ``vault_snapshot_log`` — list recent snapshots, or show one snapshot's diff.
- ``vault_snapshot_restore`` — roll ``vault/agent/`` back to a snapshot,
  refreshing the embedding and backlink indexes.
"""

import logging
from typing import TYPE_CHECKING

from decafclaw.media import ToolResult
from decafclaw.tools.schema_builder import build_tool_definition
from decafclaw.vault_history import list_snapshots, restore_snapshot, show_snapshot

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Largest diff `vault_snapshot_log` returns for one snapshot, in characters.
# A whole-vault rewrite must not flood the conversation.
MAX_SNAPSHOT_DIFF_CHARS = 30_000


async def tool_vault_snapshot_log(ctx: "Context", limit: int = 20, ref: str = "") -> ToolResult:
    """List recent vault/agent snapshots, or show the diff of one snapshot."""
    log.info(f"[tool:vault_snapshot_log] limit={limit} ref={ref!r}")
    if ref:
        diff = await show_snapshot(ctx.config, ref)
        if diff is None:
            return ToolResult(
                text=(
                    f"[error: no vault snapshot matches '{ref}' — call vault_snapshot_log "
                    "with no ref to list snapshots]"
                )
            )
        if len(diff) > MAX_SNAPSHOT_DIFF_CHARS:
            diff = diff[:MAX_SNAPSHOT_DIFF_CHARS] + "\n... (diff truncated)"
        return ToolResult(text=diff, data={"ref": ref})
    snaps = await list_snapshots(ctx.config, limit=limit)
    if not snaps:
        return ToolResult(
            text=(
                "No vault snapshots recorded yet. dream/garden runs snapshot vault/agent "
                "automatically; once they exist, each run appears here with its changed pages."
            )
        )
    lines = [f"{len(snaps)} vault snapshot(s), newest first (pass ref=<sha> to see one snapshot's diff):"]
    for s in snaps:
        files = ", ".join(f"{f['status']}:{f['path']}" for f in s["files"][:12])
        more = f" (+{len(s['files']) - 12} more)" if len(s["files"]) > 12 else ""
        conv = f" conv={s['conv_id']}" if s.get("conv_id") else ""
        lines.append(f"- {s['short_sha']} {s['date']} {s['subject']}{conv}: {files}{more}")
    return ToolResult(text="\n".join(lines), data={"snapshots": snaps})


async def tool_vault_snapshot_restore(ctx: "Context", ref: str, reason: str = "") -> ToolResult:
    """Roll vault/agent back to a previous snapshot, refreshing indexes."""
    log.info(f"[tool:vault_snapshot_restore] ref={ref!r} reason={reason!r}")
    result = await restore_snapshot(ctx.config, ref, reason=reason)
    if not result.get("ok"):
        return ToolResult(text=f"[error: {result.get('error', 'restore failed')}]")
    files = result.get("files") or []
    if files:
        listed = ", ".join(files[:12]) + (f" (+{len(files) - 12} more)" if len(files) > 12 else "")
    else:
        listed = "none (vault was already at that state)"
    commit = result.get("commit") or ""
    commit_note = f" Restore recorded as {commit[:7]}." if commit else ""
    return ToolResult(
        text=(
            f"Restored vault/agent to {result['short_sha']}: {listed}. "
            f"Embedding and backlink indexes refreshed.{commit_note}"
        ),
        data=result,
    )


SNAPSHOT_TOOLS = {
    "vault_snapshot_log": tool_vault_snapshot_log,
    "vault_snapshot_restore": tool_vault_snapshot_restore,
}

SNAPSHOT_TOOL_DEFINITIONS = [
    build_tool_definition(
        tool_vault_snapshot_log,
        priority="normal",
        writes=False,
        description=(
            "List recent snapshots of the agent's vault folder (vault/agent/), recorded "
            "automatically before and after scheduled dream and garden runs. Without ref, "
            "returns the newest snapshots (sha, date, subject, run conv_id, changed pages). "
            "With ref (a sha or sha prefix from this list), returns that snapshot's unified "
            "diff — the exact pages and edits a consolidation or gardening pass made. Use "
            "this to inspect what a dream/garden run changed before deciding to roll it back."
        ),
        param_descriptions={
            "limit": "Maximum number of snapshots to list (default 20, newest first).",
            "ref": "Snapshot sha or sha prefix. When set, returns that snapshot's diff instead of the list.",
        },
    ),
    build_tool_definition(
        tool_vault_snapshot_restore,
        priority="normal",
        writes=True,
        description=(
            "Roll back the agent's vault folder (vault/agent/) to a previous snapshot "
            "recorded by a dream or garden run. Ref identifies the snapshot to restore "
            "(sha or prefix from vault_snapshot_log). Refuses when vault/agent has "
            "uncommitted manual edits or untracked manual files that would be overwritten, "
            "so hand-written work is never silently lost; the revert is recorded as a new "
            "restore commit and the embedding and backlink indexes are refreshed to match. "
            "Use when a consolidation or gardening pass merged the wrong concepts, dropped "
            "detail, or made unwanted edits."
        ),
        param_descriptions={
            "ref": "Snapshot sha or sha prefix to restore (from vault_snapshot_log).",
            "reason": "Optional short note recorded with the restore commit (e.g. 'merged the wrong concepts').",
        },
    ),
]

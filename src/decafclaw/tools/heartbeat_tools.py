"""Structured heartbeat/scheduled-cycle status tool (#553).

The legacy quiet-cycle signal is the text sentinel ``HEARTBEAT_OK``, matched
by ``sentinels.is_heartbeat_ok()`` — fragile (trailing whitespace, prompt
drift) and leaking into user-visible notification bodies. This module adds
the structured replacement: the model calls ``heartbeat_status`` with
``status="quiet"`` or ``status="action_needed"`` instead of encoding the
verdict in text.

The record lives on the turn's :class:`~decafclaw.context.Context`
(``heartbeat_status``, a mutable dict so the shallow tool-call forks share
it — the same sharing ``reminder_hits`` relies on). The agent loop copies
the record onto the final ``ToolResult.data`` (see
``heartbeat_result_data``), so ``sentinels.is_heartbeat_ok`` can evaluate
the structured verdict from the turn result, with the legacy text sentinel
kept as a backwards-compatible fallback.
"""

import logging
from typing import TYPE_CHECKING

from ..media import ToolResult

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

#: The only permitted ``heartbeat_status`` values.
HEARTBEAT_STATUSES = ("quiet", "action_needed")


async def heartbeat_status(ctx: "Context", status: str, summary: str = "") -> ToolResult:
    """Record a structured quiet/action-needed status for this cycle (#553).

    The write mutates the dict in place: tool calls run on shallow forks of
    the turn context that share this container, so an assignment here would
    rebind only the fork's attribute and the turn would never see the verdict.
    """
    log.info("[tool:heartbeat_status]")
    normalized = (status or "").strip().lower()
    if normalized not in HEARTBEAT_STATUSES:
        allowed = ", ".join(repr(s) for s in HEARTBEAT_STATUSES)
        return ToolResult(text=f"[error: status must be one of {allowed}; got {status!r}]")
    record = ctx.heartbeat_status
    record["status"] = normalized
    record["summary"] = (summary or "").strip()
    note = f" Heartbeat status recorded: {normalized}."
    if record["summary"]:
        note += f" Summary: {record['summary']}."
    note += " Finish your turn with the required narrative summary."
    return ToolResult(text=note, data={"heartbeat_status": normalized, "summary": record["summary"]})


def heartbeat_result_data(ctx: "Context") -> dict | None:
    """The structured status recorded during this turn, for ``ToolResult.data``.

    Returns ``None`` when no ``heartbeat_status`` call happened, so turns
    without the tool carry no data and keep using the legacy text path.
    """
    record = ctx.heartbeat_status
    status = record.get("status")
    if not status:
        return None
    return {"heartbeat_status": status, "summary": record.get("summary", "")}


HEARTBEAT_TOOLS = {"heartbeat_status": heartbeat_status}

HEARTBEAT_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "critical",
        "writes": False,
        "summary": "Signal a structured quiet/action-needed status for this heartbeat or scheduled cycle.",
        "function": {
            "name": "heartbeat_status",
            "description": (
                "Record the structured status of this heartbeat or scheduled cycle "
                "instead of encoding the verdict in response text. Call with "
                'status="quiet" when the cycle was quiet (nothing notable '
                "happened) so alert notifications are suppressed; call with "
                'status="action_needed" when something needs attention, which '
                "raises a high-priority alert. Pass a short summary saying why "
                "(it becomes the notification body). Prefer this over writing "
                "HEARTBEAT_OK in your response text."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": (
                            'The cycle verdict: "quiet" (nothing to report) or '
                            '"action_needed" (something needs attention). Any other '
                            "value is rejected."
                        ),
                    },
                    "summary": {
                        "type": "string",
                        "description": (
                            "One-line reason for the status — why the cycle was quiet, "
                            "or what needs attention. Used as the notification body."
                        ),
                    },
                },
                "required": ["status"],
            },
        },
    },
]

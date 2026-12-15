"""Specialist audit tools — the deterministic miner and reviewer scans.

Both tools call the same functions as the module CLIs, so a pinned specialist
gets the scan without shell or approval prompts. They write only under the
agent workspace; neither installs or edits a profile.

No `from __future__ import annotations` here: the skill loader execs this
module in a fresh object that can leave sys.modules, and postponed dataclass
annotations then crash loading (see docs/skills/overview.md). Quote them
instead.
"""

import asyncio
import json
import logging
from typing import TYPE_CHECKING

from decafclaw.agent_miner import (
    DEFAULT_WINDOW_DAYS,
    build_summary_markdown,
    mine_candidates,
    notify_candidates,
    result_to_json,
    write_candidate_artifacts,
)
from decafclaw.agent_review import (
    build_report_markdown,
    review_profiles,
    reviews_to_json,
    write_review_artifacts,
)
from decafclaw.media import ToolResult

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

_DEFAULT_TOP = 5


def _positive_int(value, default: int, *, name: str) -> int:
    """Coerce a positive integer tool argument, warning and falling back."""
    try:
        resolved = int(value)
    except (TypeError, ValueError):
        log.warning("agent-audit: ignoring non-integer %s=%r", name, value)
        return default
    if resolved <= 0:
        log.warning("agent-audit: ignoring non-positive %s=%r", name, value)
        return default
    return resolved


async def agent_miner_scan(
    ctx: "Context",
    days: int = DEFAULT_WINDOW_DAYS,
    top: int = _DEFAULT_TOP,
    write: bool = True,
    notify: bool = False,
    as_json: bool = False,
) -> ToolResult:
    """Run the deterministic specialist-candidate miner."""
    window = _positive_int(days, DEFAULT_WINDOW_DAYS, name="days")
    limit = _positive_int(top, _DEFAULT_TOP, name="top")
    try:
        result = await asyncio.to_thread(mine_candidates, ctx.config, days=window, top=limit)
    except Exception as exc:  # noqa: BLE001 — surface the scan failure to the model
        log.error("agent_miner_scan failed: %s", exc)
        return ToolResult(text=f"[error: miner scan failed: {exc}]")

    out_dir = None
    if write:
        try:
            out_dir = await asyncio.to_thread(write_candidate_artifacts, ctx.config, result)
        except OSError as exc:
            log.warning("agent_miner_scan: artifact write failed: %s", exc)
            return ToolResult(text=f"[error: cannot write miner artifacts: {exc}]")

    if notify:
        try:
            await notify_candidates(ctx.config, result, event_bus=ctx.event_bus)
        except Exception as exc:  # noqa: BLE001 — notification is a courtesy
            log.warning("agent_miner_scan: notification failed: %s", exc)

    text = json.dumps(result_to_json(result), indent=2) if as_json else build_summary_markdown(result)
    if out_dir is not None:
        text = f"Wrote miner artifacts for {len(result.candidates)} candidate(s) to {out_dir}\n{text}"
    return ToolResult(
        text=text,
        data={
            "artifact_dir": str(out_dir) if out_dir is not None else "",
            "candidates": len(result.candidates),
            "conversations": result.conversations,
            "tool_calls": result.tool_calls,
        },
    )


async def agent_review_scan(
    ctx: "Context",
    profile: str = "",
    write: bool = True,
    as_json: bool = False,
) -> ToolResult:
    """Run the deterministic specialist run reviewer."""
    try:
        reviews = await asyncio.to_thread(
            review_profiles,
            ctx.config,
            profile_name=profile or None,
        )
    except Exception as exc:  # noqa: BLE001 — surface the scan failure to the model
        log.error("agent_review_scan failed: %s", exc)
        return ToolResult(text=f"[error: review scan failed: {exc}]")

    out_dir = None
    if write:
        try:
            out_dir = await asyncio.to_thread(write_review_artifacts, ctx.config, reviews)
        except OSError as exc:
            log.warning("agent_review_scan: artifact write failed: %s", exc)
            return ToolResult(text=f"[error: cannot write review artifacts: {exc}]")

    text = json.dumps(reviews_to_json(reviews), indent=2) if as_json else build_report_markdown(reviews)
    if out_dir is not None:
        runs = sum(len(review.runs) for review in reviews)
        text = f"Wrote review artifacts for {len(reviews)} profile(s) ({runs} run(s)) to {out_dir}\n{text}"
    return ToolResult(
        text=text,
        data={
            "artifact_dir": str(out_dir) if out_dir is not None else "",
            "profiles": len(reviews),
            "runs": sum(len(review.runs) for review in reviews),
        },
    )


TOOLS = {
    "agent_miner_scan": agent_miner_scan,
    "agent_review_scan": agent_review_scan,
}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "agent_miner_scan",
            "description": (
                "Run the deterministic conversation miner over the rolling window. Writes "
                "report.md, candidates.json, and one installable bundle per candidate "
                "(profile, README, and a paired skill stub when command evidence exists) under "
                "workspace/agent_candidates/<stamp>/drafts/, then returns the Markdown summary and "
                "artifact path. Use this instead of shell or `python -m "
                "decafclaw.agent_miner`. Set write=false for a dry run, notify=true for the "
                "inbox summary, days=N to change the window, or as_json=true for the "
                "machine payload."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": f"Rolling window in days (default {DEFAULT_WINDOW_DAYS}).",
                    },
                    "top": {
                        "type": "integer",
                        "description": f"Max candidates per pattern kind (default {_DEFAULT_TOP}).",
                    },
                    "write": {
                        "type": "boolean",
                        "description": "Write artifacts under workspace/agent_candidates/ (default true).",
                    },
                    "notify": {
                        "type": "boolean",
                        "description": "Emit the inbox notification summary (default false).",
                    },
                    "as_json": {
                        "type": "boolean",
                        "description": "Return the machine-readable payload instead of Markdown (default false).",
                    },
                },
                "required": [],
            },
        },
        # Writes artifacts under the agent-writable workspace only.
        "writes": True,
    },
    {
        "type": "function",
        "function": {
            "name": "agent_review_scan",
            "description": (
                "Run the deterministic specialist run reviewer. Writes report.md, review.json, "
                "and proposal diffs under workspace/agent_reviews/<stamp>/, then returns the "
                "Markdown report and artifact path. Use this instead of shell or `python -m "
                "decafclaw.agent_review`. Pass profile='<name>' to review one specialist, "
                "write=false for a dry run, or as_json=true for the machine payload."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "profile": {
                        "type": "string",
                        "description": "Review only this specialist profile name; empty reviews all.",
                    },
                    "write": {
                        "type": "boolean",
                        "description": "Write artifacts under workspace/agent_reviews/ (default true).",
                    },
                    "as_json": {
                        "type": "boolean",
                        "description": "Return the machine-readable payload instead of Markdown (default false).",
                    },
                },
                "required": [],
            },
        },
        # Writes artifacts under the agent-writable workspace only.
        "writes": True,
    },
]

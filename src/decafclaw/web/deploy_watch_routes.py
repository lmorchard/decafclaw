"""Post-deploy health-watch trigger endpoints (#2334).

A forward deploy runs in ``scripts/deploy_runner.py``, which must not
import the ``decafclaw`` runtime package. Its ``post-start`` hooks may
call ``scripts/deploy_watch.py`` — a stdlib-only helper — which POSTs the
deploy facts here. This module owns the receiving half: create a
dedicated watch conversation and schedule a delayed one-shot wake turn
(:mod:`decafclaw.scheduled_wakes`) carrying the deployed commit range
(``prev_sha..new_sha``) and deploy timestamp, so the ``deploy_watch``
skill can inspect the runtime window a few minutes after the deploy
without disturbing existing interactive sessions.

Observe and alert only: the endpoint schedules inspection, never rollback
or code changes — those decisions stay with the human and follow-up
triage.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TypedDict

from fastapi import APIRouter, Request
from pydantic import BaseModel, ValidationError
from starlette.responses import JSONResponse

from ..scheduled_wakes import MAX_DELAY_SECONDS
from .http_auth import _authenticated
from .openapi_helpers import _request_schema

log = logging.getLogger(__name__)

# The issue settles the default wake delay at ~180-300s after the deploy so
# a meaningful runtime window exists before the watch inspects it.
DEFAULT_DEPLOY_WATCH_DELAY_SECONDS = 240

DEPLOY_WATCH_NOTE_TEMPLATE = (
    "This conversation was created automatically by the post-deploy "
    "health-watch trigger (#2334) after a forward deploy of decafclaw. "
    "Deployed commit range: {range_text}. Deploy timestamp: {deployed_at}. "
    "A delayed wake turn is scheduled; when it fires, activate the "
    "deploy_watch skill and inspect the runtime window since the deploy "
    "timestamp. This conversation is conv://{conv_id} — use that link when "
    "sending alerts. Observe and alert only: do not roll back or change "
    "code from this session."
)


class DeployWatchRequest(BaseModel):
    """Deploy facts for the watch trigger. Every field is optional; the
    helper supplies what it knows and the endpoint fills the gaps."""

    prev_sha: str = ""
    new_sha: str = ""
    deployed_at: str = ""
    delay_seconds: int = DEFAULT_DEPLOY_WATCH_DELAY_SECONDS
    title: str = ""


class DeployWatchResponse(TypedDict):
    conv_id: str
    schedule_id: str
    fire_at: str
    title: str
    delay_seconds: int


def _commit_range_text(prev_sha: str, new_sha: str) -> str:
    """``prev..new`` when both ends are known, else the known end, else unknown."""
    if prev_sha and new_sha:
        return f"{prev_sha}..{new_sha}"
    return new_sha or prev_sha or "unknown"


def _default_title(new_sha: str, deployed_at: str) -> str:
    if new_sha:
        return f"Deploy watch {new_sha[:12]} {deployed_at}"
    return f"Deploy watch {deployed_at}"


def deploy_watch_reason(range_text: str, deployed_at: str) -> str:
    """The wake turn's steering text: it carries the facts and names the skill."""
    return (
        f"Post-deploy health watch: decafclaw deployed {range_text} at {deployed_at}. "
        "Activate the deploy_watch skill and inspect the runtime window since the "
        "deploy timestamp. Alert with send_notification at priority high only if "
        "subtle regressions appear (error/warning bursts, tracebacks, PRE_COMPOSE "
        "timeouts, malformed or empty responses, MCP retry churn, restart loops, "
        "elevated latency); otherwise reply BACKGROUND_WAKE_OK to remain silent."
    )


@_authenticated
async def create_deploy_watch(request: Request, username: str) -> JSONResponse:
    """POST /api/ops/deploy-watch — create the watch conversation + delayed wake."""
    config = request.app.state.config
    manager = getattr(request.app.state, "manager", None)
    scheduled = getattr(manager, "scheduled_wakes", None) if manager is not None else None
    if scheduled is None:
        # No ConversationManager means no wake scheduler in this process.
        # Refuse rather than pretend: a wake written here would not fire
        # until some later restart.
        return JSONResponse(
            {"error": "conversation manager unavailable; cannot schedule the deploy watch"},
            status_code=503,
        )

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    try:
        parsed = DeployWatchRequest(**body)
    except ValidationError as exc:
        return JSONResponse({"error": f"invalid deploy-watch request: {exc}"}, status_code=400)

    delay = parsed.delay_seconds
    if delay < 1 or delay > MAX_DELAY_SECONDS:
        return JSONResponse(
            {"error": f"delay_seconds must be between 1 and {MAX_DELAY_SECONDS} (got {delay})"},
            status_code=400,
        )

    prev_sha = parsed.prev_sha.strip()
    new_sha = parsed.new_sha.strip()
    deployed_at = parsed.deployed_at.strip() or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    range_text = _commit_range_text(prev_sha, new_sha)
    title = parsed.title.strip() or _default_title(new_sha, deployed_at)

    from .conversations import ConversationIndex

    index = ConversationIndex(config)
    conv = index.create(username, title=title)

    from ..archive import write_archive

    note = DEPLOY_WATCH_NOTE_TEMPLATE.format(
        range_text=range_text,
        deployed_at=deployed_at,
        conv_id=conv.conv_id,
    )
    try:
        write_archive(config, conv.conv_id, [{"role": "system", "content": note}])
    except OSError as exc:
        index.delete(conv.conv_id)
        log.warning("Deploy-watch archive seeding failed for conv %s: %s", conv.conv_id, exc)
        return JSONResponse({"error": f"could not seed the watch conversation: {exc}"}, status_code=500)

    try:
        wake = await scheduled.schedule(
            conv_id=conv.conv_id,
            delay_seconds=delay,
            reason=deploy_watch_reason(range_text, deployed_at),
            metadata={
                "deploy_watch": {
                    "prev_sha": prev_sha,
                    "new_sha": new_sha,
                    "deployed_at": deployed_at,
                    "commit_range": range_text,
                }
            },
            user_id=username,
        )
    except Exception as exc:
        # Do not leave a conversation whose wake can never fire.
        index.delete(conv.conv_id)
        log.warning("Deploy-watch scheduling failed: %s", exc)
        return JSONResponse({"error": f"could not schedule the deploy watch wake: {exc}"}, status_code=502)

    log.info(
        "Deploy-watch trigger: conv %s, wake %s fires in %ds (range %s)",
        conv.conv_id,
        wake.schedule_id,
        delay,
        range_text[:24],
    )
    return JSONResponse(
        {
            "conv_id": conv.conv_id,
            "schedule_id": wake.schedule_id,
            "fire_at": wake.fire_at,
            "title": conv.title,
            "delay_seconds": delay,
        },
        status_code=201,
    )


# -- Router --------------------------------------------------------------------

deploy_watch_router = APIRouter()

deploy_watch_router.add_api_route(
    "/api/ops/deploy-watch",
    create_deploy_watch,
    methods=["POST"],
    status_code=201,
    response_model=DeployWatchResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _request_schema(DeployWatchRequest)}},
        }
    },
)

"""Authenticated webhook entry for external triggers (#2734).

``POST /api/triggers/{trigger_id}/webhook`` lets homelab services, CI jobs,
and systemd ``OnFailure=`` hooks wake DecafClaw over HTTP. Authentication is
a per-trigger bearer token: ``Authorization: Bearer <token>`` or the
``X-Webhook-Token`` header, compared against the trigger definition's
``webhook_token`` in constant time. Triggers without a configured token
reject webhook deliveries (403); unknown trigger ids are 404; a missing or
invalid token is 401/403; payloads over the cap are 413.

The endpoint never runs a turn itself: it writes a durable delivery file
(:func:`decafclaw.triggers.fire_trigger`) that the daemon's dispatcher
claims and enqueues as a ``TurnKind.WAKE`` turn. Unauthenticated public
webhooks are out of scope — there is no path that enqueues without a valid
per-trigger secret.
"""

from __future__ import annotations

import json
import logging
from typing import TypedDict

from fastapi import APIRouter, Request
from starlette.responses import JSONResponse

from ..triggers import TriggerError, fire_trigger, load_trigger, payload_limit, webhook_token_matches

log = logging.getLogger(__name__)

# Header carrying the per-trigger bearer token as an alternative to
# ``Authorization: Bearer`` (some hook runners cannot set Authorization).
TOKEN_HEADER = "x-webhook-token"

# JSON body keys accepted as the trigger message, most specific first.
_MESSAGE_KEYS = ("message", "text", "prompt", "body")


class TriggerWebhookResponse(TypedDict):
    trigger_id: str
    delivery_id: str
    conv_id: str


def _extract_token(request: Request) -> str:
    """Presented webhook token from ``Authorization: Bearer`` or the custom header."""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get(TOKEN_HEADER, "").strip()


async def _read_body_capped(request: Request, limit: int) -> bytes | None:
    """Read the request body up to ``limit`` bytes; None when it exceeds the cap.

    The declared Content-Length is checked first so an oversized upload is
    refused before reading; the stream read enforces the cap for chunked
    bodies that declare no length.
    """
    declared = request.headers.get("content-length")
    if declared is not None and declared.strip().isdigit() and int(declared.strip()) > limit:
        return None
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def message_from_body(body: bytes, content_type: str) -> str | None:
    """Normalize a webhook payload to a message string, or None when unusable.

    JSON bodies are accepted when they carry a string under one of
    ``_MESSAGE_KEYS`` (or are a bare JSON string); anything else is treated
    as plain text. Empty/whitespace-only payloads are unusable (None).
    """
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    looks_json = "json" in content_type.lower() or text[0] in "{["
    if looks_json:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return text  # claimed JSON but isn't: treat as plain text
        if isinstance(parsed, dict):
            for key in _MESSAGE_KEYS:
                value = parsed.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return None
        if isinstance(parsed, str):
            return parsed.strip() or None
        return None
    return text


async def trigger_webhook(request: Request, trigger_id: str) -> JSONResponse:
    """POST /api/triggers/{trigger_id}/webhook — authenticated trigger delivery."""
    config = request.app.state.config
    if not getattr(config.triggers, "enabled", False):
        # The daemon never polls the queue in this mode: refuse rather than
        # write a delivery that would sit unread until some later restart.
        return JSONResponse({"error": "external triggers are disabled"}, status_code=503)

    trigger_def = load_trigger(config, trigger_id)
    if trigger_def is None:
        return JSONResponse({"error": f"unknown trigger {trigger_id!r}"}, status_code=404)

    token = _extract_token(request)
    if not trigger_def.webhook_token:
        return JSONResponse({"error": f"trigger {trigger_id!r} has no webhook token configured"}, status_code=403)
    if not token:
        return JSONResponse({"error": "missing webhook token"}, status_code=401)
    if not webhook_token_matches(trigger_def, token):
        return JSONResponse({"error": "invalid webhook token"}, status_code=403)

    limit = payload_limit(config, trigger_def)
    body = await _read_body_capped(request, limit)
    if body is None:
        return JSONResponse({"error": f"payload exceeds the {limit} byte limit"}, status_code=413)

    message = message_from_body(body, request.headers.get("content-type", ""))
    if not message:
        return JSONResponse({"error": "payload carried no message"}, status_code=400)

    try:
        delivery = fire_trigger(config, trigger_def.id, message, source="webhook")
    except TriggerError as exc:
        # Disabled between the checks above and the write: reject, keep the def.
        return JSONResponse({"error": str(exc)}, status_code=403)

    log.info("Webhook trigger %s queued delivery %s (%d bytes)", trigger_def.id, delivery.delivery_id, len(body))
    return JSONResponse(
        {"trigger_id": trigger_def.id, "delivery_id": delivery.delivery_id, "conv_id": trigger_def.conv_id},
        status_code=202,
    )


# -- Router --------------------------------------------------------------------

trigger_router = APIRouter()

trigger_router.add_api_route(
    "/api/triggers/{trigger_id}/webhook",
    trigger_webhook,
    methods=["POST"],
    status_code=202,
    response_model=TriggerWebhookResponse,
    openapi_extra={
        "parameters": [
            {
                "name": "Authorization",
                "in": "header",
                "required": False,
                "schema": {"type": "string"},
                "description": "Bearer token from the trigger definition (or use the X-Webhook-Token header).",
            },
            {
                "name": "X-Webhook-Token",
                "in": "header",
                "required": False,
                "schema": {"type": "string"},
                "description": "Alternative to Authorization: Bearer for hook runners that cannot set it.",
            },
        ],
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": {}},
                "text/plain": {"schema": {"type": "string"}},
            },
        },
    },
)

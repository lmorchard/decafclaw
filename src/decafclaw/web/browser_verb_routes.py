"""Browser sidecar capture-verb routes (#2155, #2783).

One ``web/<resource>_routes.py`` module holds the sidecar's expressive
capture verbs. The DecafClaw browser extension's side panel frames the Web
UI, which renders pre-composed action chips — Rhyme, Spark, Who — in its
empty/idle state:

- ``GET  /api/browser/verbs`` — the chip catalog (name, label, question,
  needs_tab).
- ``POST /api/browser/verbs/{verb}`` — a chip tap: the sidecar posts the
  active tab's context plus the framed conversation's id, and the daemon
  enqueues one USER-kind agent turn whose prompt was pre-composed from the
  verb registry (:mod:`decafclaw.capture_verbs`). No manual prompt typing.

The routes extend the ``/api/browser/*`` namespace the browser companion
uses (#2153 fingerprint ingest, #2154 Linkding save) and follow the same
session-cookie auth as the rest of the web UI: the side panel frames the
localhost UI, so it already holds the session.
"""

import logging

from fastapi import APIRouter, Request
from pydantic import BaseModel
from starlette.responses import JSONResponse

from ..capture_verbs import TabContext, UnknownVerbError, compose_prompt, get_verb, list_verbs
from ..conversation_manager import TurnKind
from .conversations import ConversationIndex
from .http_auth import _authenticated

log = logging.getLogger(__name__)


# -- Models --------------------------------------------------------------------


class VerbChip(BaseModel):
    """One pre-composed chip rendered in the framed Web UI's idle state.

    ``needs_tab`` records whether the verb acts on the active tab, so the
    chip row knows when a tap requires tab context relayed by the extension.
    """

    name: str
    label: str
    question: str
    needs_tab: bool


class VerbListResponse(BaseModel):
    verbs: list[VerbChip]


class CaptureVerbRequest(BaseModel):
    """A chip tap: the framed conversation plus the active tab's context."""

    conversation_id: str = ""
    url: str = ""
    title: str = ""
    byline: str = ""
    selection: str = ""


class CaptureVerbResponse(BaseModel):
    ok: bool
    conv_id: str = ""
    queued: bool = False
    rate_limited: bool = False
    error: str = ""


# -- Handlers ------------------------------------------------------------------


@_authenticated
async def list_capture_verbs(request: Request, username: str) -> JSONResponse:
    """Return the pre-composed chip catalog for the framed Web UI."""
    return JSONResponse({"verbs": list_verbs()})


@_authenticated
async def trigger_capture_verb(request: Request, username: str, verb: str, body: CaptureVerbRequest) -> JSONResponse:
    """Turn one chip tap into one agent turn on the framed conversation."""
    known = get_verb(verb)
    if known is None:
        return JSONResponse({"error": f"unknown capture verb '{verb}'"}, status_code=404)

    conv_id = body.conversation_id.strip()
    if not conv_id:
        return JSONResponse({"error": "conversation_id is required"}, status_code=400)

    index = ConversationIndex(request.app.state.config)
    conv = index.get(conv_id)
    if conv is None or conv.user_id != username:
        return JSONResponse({"error": "Conversation not found"}, status_code=404)

    tab = TabContext(
        url=body.url.strip(),
        title=body.title.strip(),
        byline=body.byline.strip(),
        selection=body.selection.strip(),
    )
    try:
        prompt = compose_prompt(known.name, tab)
    except UnknownVerbError as exc:  # pragma: no cover - registry already checked
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    manager = getattr(request.app.state, "manager", None)
    if manager is None:
        return JSONResponse({"error": "no ConversationManager available to submit the capture turn"}, status_code=503)

    def context_setup(turn_ctx) -> None:
        turn_ctx.channel_name = "web"
        turn_ctx.transport = "web"

    try:
        future = await manager.enqueue_turn(
            conv_id,
            kind=TurnKind.USER,
            prompt=prompt,
            user_id=username,
            context_setup=context_setup,
            metadata={"capture_verb": known.name, "browser_sidecar": True, "source_url": tab.url},
        )
    except Exception as exc:
        log.warning("capture verb %s failed to enqueue turn for %s: %s", known.name, conv_id, exc)
        return JSONResponse({"error": f"capture turn failed: {exc}"}, status_code=503)

    if future.done():
        # The manager resolved the future synchronously: the per-conversation
        # circuit breaker is tripped (paused conversation) and the turn was
        # dropped before dispatch (#2728 review finding). Report failure so the
        # chip row surfaces an error instead of a phantom success.
        log.info("Sidecar capture verb %s dropped on paused conversation %s", known.name, conv_id)
        return JSONResponse(
            {
                "ok": False,
                "error": "conversation is paused; the capture turn was dropped",
                "conv_id": conv_id,
                "queued": False,
                "rate_limited": False,
            }
        )

    index.touch(conv_id)
    log.info("Sidecar capture verb %s triggered on %s (%s)", known.name, conv_id, tab.url or "(no url)")
    return JSONResponse(
        {
            "ok": True,
            "conv_id": conv_id,
            "queued": bool(future.queued),
            "rate_limited": bool(future.rate_limited),
        }
    )


# -- Router --------------------------------------------------------------------

browser_verb_router = APIRouter()

browser_verb_router.add_api_route(
    "/api/browser/verbs",
    list_capture_verbs,
    methods=["GET"],
    response_model=VerbListResponse,
)
browser_verb_router.add_api_route(
    "/api/browser/verbs/{verb}",
    trigger_capture_verb,
    methods=["POST"],
    response_model=CaptureVerbResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": CaptureVerbRequest.model_json_schema()}},
        }
    },
)

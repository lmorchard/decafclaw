"""Asides resource routes — per-resource route module (#2150).

One ``web/<resource>_routes.py`` module holds a resource's request/response
models, its handlers, and an ``APIRouter`` that ties them together.
``http_server.create_app`` aggregates the routers.

The asides resource serves the web UI's margin tray: the out-of-band
"Reverse BTW" channel where the agent taps the user on the shoulder after a
turn settles. Endpoints under ``/api/asides`` implement the bounded
1-turn resolution contract:

- ``GET  /api/asides`` — list aside records (newest first) plus snooze state;
  optional ``status`` filter (``all`` returns everything) and ``limit``
  (#2670 history view).
- ``POST /api/asides/{id}/dismiss`` — the aside quietly evaporates.
- ``POST /api/asides/{id}/answer`` — a one-line micro-commit answer is
  evaluated and, when it carries an instruction, executed as a bounded
  1-turn vault/journal action (``decafclaw.aside_actions``); the aside
  closes either way.
- ``POST /api/asides/{id}/fork`` — branch the topic into a fresh dedicated
  session via the conversation index (and the manager's turn queue), leaving
  the primary conversation untouched.
- ``POST /api/asides/snooze`` — manual snooze of aside emission.

Asides never enter the conversation history; these routes only read and
update ``workspace/asides.jsonl`` and publish ``aside_resolved``/
``aside_snoozed`` events on the bus for multi-tab sync.
"""

import logging
import time
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel
from starlette.responses import JSONResponse

from .. import archive, aside_actions, asides, embers
from .http_auth import _authenticated

log = logging.getLogger(__name__)


# -- Models --------------------------------------------------------------------


class AsideResponse(BaseModel):
    id: str
    topic: str
    prompt: str
    origin_conv_id: str
    created_at: str
    status: str
    resolved_at: str | None = None
    answer: str | None = None
    fork_conv_id: str | None = None
    # Ambient ember fields (#2153); empty strings for turn-settled asides.
    kind: str = ""
    ember_kind: str = ""
    entity: str = ""
    source: str = ""
    tab_url: str = ""
    tab_title: str = ""


class AsideListResponse(BaseModel):
    asides: list[AsideResponse]
    snoozed: bool


class AsideResolveResponse(BaseModel):
    ok: bool
    aside: AsideResponse | None = None


class AsideAnswerRequest(BaseModel):
    answer: str


class AsideSnoozeRequest(BaseModel):
    seconds: float


class AsideSnoozeResponse(BaseModel):
    ok: bool
    snooze_until: float


class AsideForkRequest(BaseModel):
    title: str = ""
    prompt: str = ""


class AsideForkResponse(BaseModel):
    ok: bool
    aside: AsideResponse | None = None
    target_conv_id: str | None = None
    error: str | None = None


# -- Helpers -------------------------------------------------------------------


def _origin_context_excerpt(config: Any, conv_id: str, *, max_chars: int = 4000) -> str:
    """Render a bounded tail of the origin conversation's user/assistant exchange.

    The fork kickoff (#2668) needs a slice of what happened in the originating
    turn so the new session is grounded in real context instead of the bare
    aside line. The archive is read-only here — the origin conversation is
    never written to. Fail-open: a missing or unreadable archive yields ""
    so the fork still proceeds with topic + observation framing.
    """
    conv_id = (conv_id or "").strip()
    if not conv_id:
        return ""
    try:
        messages = archive.read_archive(config, conv_id)
    except Exception as exc:  # noqa: BLE001 - context is best-effort, never blocks the fork
        log.warning("aside fork origin context read failed for %s: %s", conv_id, exc)
        return ""
    lines: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        content = message.get("content")
        if isinstance(content, list):
            blocks: list[str] = []
            for block in content:
                if isinstance(block, str):
                    blocks.append(block)
                elif isinstance(block, dict):
                    text = block.get("text") or block.get("content")
                    if isinstance(text, str):
                        blocks.append(text)
            content = "\n".join(blocks)
        if not isinstance(content, str):
            continue
        text = content.strip()
        if text:
            lines.append(f"{role}: {text}")
    rendered = "\n\n".join(lines)
    if max_chars > 0 and len(rendered) > max_chars:
        rendered = "…(earlier messages trimmed)…\n" + rendered[-max_chars:]
    return rendered


def _build_fork_kickoff(aside: dict[str, Any], *, override_prompt: str, origin_excerpt: str) -> str:
    """Build the framed kickoff prompt for a forked aside session (#2668).

    The aside's ``prompt`` is written *by the agent addressed to the user*, so
    queueing it verbatim as a USER turn would make the new session see the
    agent's own observation as if the user typed it. The frame states the
    aside topic, attributes the observation as the agent's, and includes the
    bounded origin excerpt. Returns "" when there is nothing substantive to
    frame (no topic, no prompt, no excerpt), preserving the old behavior of
    not queueing a kickoff turn.
    """
    topic = (aside.get("topic") or "").strip()
    observation = (override_prompt or aside.get("prompt") or "").strip()
    if not (topic or observation or origin_excerpt):
        return ""
    parts: list[str] = []
    if topic:
        parts.append(f'This session was forked to continue an aside about "{topic}".')
    if observation:
        parts.append(f'The agent\'s aside observation: "{observation}"')
    if origin_excerpt:
        parts.append("Recent exchange from the originating conversation:\n" + origin_excerpt)
    parts.append("Continue the thread naturally from here; do not repeat the aside verbatim.")
    return "\n\n".join(parts)


def _to_response(record: dict) -> dict:
    return {
        "id": record.get("id", ""),
        "topic": record.get("topic", ""),
        "prompt": record.get("prompt", ""),
        "origin_conv_id": record.get("origin_conv_id", ""),
        "created_at": record.get("created_at", ""),
        "status": record.get("status", ""),
        "resolved_at": record.get("resolved_at"),
        "answer": record.get("answer"),
        "fork_conv_id": record.get("fork_conv_id"),
        # Ember contract (#2153): kind distinguishes ambient pills from
        # turn-settled asides; the entity fields feed the resonance card.
        "kind": record.get("kind", ""),
        "ember_kind": record.get("ember_kind", ""),
        "entity": record.get("entity", ""),
        "source": record.get("source", ""),
        "tab_url": record.get("tab_url", ""),
        "tab_title": record.get("tab_title", ""),
    }


# Statuses a record may be answered or forked from (#2670): pending asides
# are the live margin-tray path; tucked (auto-tucked by #2669) and dismissed
# asides stay retroactively actionable from the web history view. Terminal
# resolution states (answered/forked/stashed/evaporated) keep the #2150
# re-answer / re-fork conflict guard.
_RESOLVABLE_STATUSES = ("pending", "tucked", "dismissed")


def _parse_limit(raw: str | None) -> int | None:
    """Parse an optional ``limit`` query param; raises ``ValueError`` when invalid."""
    if raw is None or raw == "":
        return None
    limit = int(raw)
    if limit <= 0 or limit > 200:
        raise ValueError("limit must be in [1, 200]")
    return limit


# -- Handlers ------------------------------------------------------------------


@_authenticated
async def list_asides(request: Request, username: str) -> JSONResponse:
    """Return aside records newest first, plus whether emission is snoozed."""
    config = request.app.state.config
    # Age-only auto-tuck fallback (#2669): works when no further turns occur
    # or the observer is disabled; a snooze pauses it. Each transition is
    # pushed so open trays clear without a reload.
    for record in asides.tuck_ignored_asides(config, conv_id=None, interactive=False):
        await asides.publish_aside_event(
            request.app.state.event_bus, "aside_resolved", id=record.get("id"), status="tucked"
        )
    records = asides.read_asides(config)
    status_filter = request.query_params.get("status", "pending")
    if status_filter and status_filter != "all":
        records = [r for r in records if r.get("status") == status_filter]
    try:
        limit = _parse_limit(request.query_params.get("limit"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "limit must be an integer in [1, 200]"}, status_code=400)
    records.reverse()
    if limit is not None:
        records = records[:limit]
    snoozed = asides.read_snooze(config) > time.time()
    return JSONResponse({"asides": [_to_response(r) for r in records], "snoozed": snoozed})


@_authenticated
async def aside_snooze(request: Request, username: str, body: AsideSnoozeRequest) -> JSONResponse:
    """Snooze aside emission for ``seconds`` (shared state with the observer)."""
    config = request.app.state.config
    until = asides.write_snooze(config, body.seconds)
    await asides.publish_aside_event(request.app.state.event_bus, "aside_snoozed", snooze_until=until)
    return JSONResponse({"ok": True, "snooze_until": until})


@_authenticated
async def aside_dismiss(request: Request, username: str, id: str) -> JSONResponse:
    """Dismiss an aside: it quietly evaporates."""
    config = request.app.state.config
    existing = asides.get_aside(config, id)
    if existing is None:
        return JSONResponse({"error": "aside not found"}, status_code=404)
    if existing.get("status") != "pending":
        if existing.get("status") == "dismissed":
            return JSONResponse({"ok": True, "aside": _to_response(existing)})
        return JSONResponse({"error": f"aside already {existing.get('status')}"}, status_code=409)
    updated = asides.resolve_aside(config, id, "dismissed")
    if updated is None:
        return JSONResponse({"error": "aside not found or already resolved"}, status_code=404)
    await asides.publish_aside_event(request.app.state.event_bus, "aside_resolved", id=id, status="dismissed")
    return JSONResponse({"ok": True, "aside": _to_response(updated)})


@_authenticated
async def aside_answer(request: Request, username: str, id: str, body: AsideAnswerRequest) -> JSONResponse:
    """Micro-commit: evaluate the answer, execute any vault/journal action,
    journal the note, and close the aside (#2667).

    The answer runs through the bounded 1-turn evaluator/executor in
    :mod:`decafclaw.aside_actions`: an instruction like *"Yes, file a stub
    tagged #metaphor"* creates or updates the appropriate vault page (via the
    standard vault helpers, so it is indexed), while a plain factual reply —
    or any execution failure — still journals cleanly. The primary
    conversation's history and ``archive.jsonl`` are never touched.
    """
    config = request.app.state.config
    answer = (body.answer or "").strip()
    if not answer:
        return JSONResponse({"error": "answer must not be empty"}, status_code=400)
    existing = asides.get_aside(config, id)
    if existing is None:
        return JSONResponse({"error": "aside not found"}, status_code=404)
    if existing.get("status") not in _RESOLVABLE_STATUSES:
        return JSONResponse({"error": f"aside already {existing.get('status')}"}, status_code=409)
    outcome = await aside_actions.run_micro_commit(
        config,
        existing,
        answer,
        event_bus=request.app.state.event_bus,
    )
    if not outcome.ok:
        log.warning("Aside %s micro-commit fell back to plain journal: %s", id, outcome.detail)
    updated = asides.resolve_aside(config, id, "answered", extra={"answer": answer}, from_statuses=_RESOLVABLE_STATUSES)
    if updated is None:
        return JSONResponse({"error": "aside not found or already resolved"}, status_code=404)
    await asides.publish_aside_event(request.app.state.event_bus, "aside_resolved", id=id, status="answered")
    return JSONResponse({"ok": True, "aside": _to_response(updated)})


@_authenticated
async def aside_fork(request: Request, username: str, id: str, body: AsideForkRequest) -> JSONResponse:
    """Fork the aside topic into a fresh dedicated session.

    Creates the conversation through the shared :class:`ConversationIndex`
    and queues a *framed kickoff* (#2668) as its first user turn when a
    ConversationManager is available: the aside topic, the agent's
    observation attributed as an aside (not verbatim as if the user typed
    it), and a bounded excerpt of the recent exchange from the origin
    conversation. The origin conversation and its ``origin_conv_id`` are
    never modified; the response carries ``target_conv_id`` so the UI can
    offer navigation.
    """
    config = request.app.state.config
    manager = getattr(request.app.state, "manager", None)
    existing = asides.get_aside(config, id)
    if existing is None:
        return JSONResponse({"error": "aside not found"}, status_code=404)
    if existing.get("status") not in _RESOLVABLE_STATUSES:
        return JSONResponse({"error": f"aside already {existing.get('status')}"}, status_code=409)

    from ..web.conversations import ConversationIndex

    origin_excerpt = _origin_context_excerpt(config, existing.get("origin_conv_id") or "")
    kickoff = _build_fork_kickoff(
        existing,
        override_prompt=(body.prompt or "").strip(),
        origin_excerpt=origin_excerpt,
    )
    title = (body.title or existing.get("topic") or "").strip() or "Aside discussion"
    index = ConversationIndex(config)
    new_conv = index.create(username, title=title)

    error = ""
    if kickoff and manager is not None:
        from ..conversation_manager import TurnKind

        def context_setup(turn_ctx) -> None:
            turn_ctx.channel_name = "web"
            turn_ctx.transport = "web"

        try:
            await manager.enqueue_turn(
                new_conv.conv_id,
                kind=TurnKind.USER,
                prompt=kickoff,
                user_id=username,
                context_setup=context_setup,
                # ``aside_origin_conv_id`` deliberately avoids the
                # ``source_conv_id`` key, which the agent's session-wake
                # attribution path reads off turn metadata and would stamp
                # onto the forked session's replies as a peer message (#2668).
                metadata={"aside_origin_conv_id": existing.get("origin_conv_id"), "aside_fork": True},
            )
        except Exception as exc:
            log.warning("aside fork kickoff turn failed for %s: %s", new_conv.conv_id, exc)
            error = str(exc)
    elif kickoff and manager is None:
        error = "no ConversationManager available to submit the fork's initial prompt"

    updated = asides.resolve_aside(
        config, id, "forked", extra={"fork_conv_id": new_conv.conv_id}, from_statuses=_RESOLVABLE_STATUSES
    )
    await asides.publish_aside_event(request.app.state.event_bus, "aside_resolved", id=id, status="forked")
    return JSONResponse(
        {
            "ok": True,
            "aside": _to_response(updated) if updated else None,
            "target_conv_id": new_conv.conv_id,
            "error": error or None,
        }
    )


@_authenticated
async def aside_stash(request: Request, username: str, id: str) -> JSONResponse:
    """Stash an ambient ember (#2153): append the connection to today's
    vault journal, then close the record (``status="stashed"``).

    Best-effort journaling mirrors :func:`decafclaw.asides.record_aside_answer`:
    a vault write failure is logged, and the record still closes.
    """
    config = request.app.state.config
    existing = asides.get_aside(config, id)
    if existing is None:
        return JSONResponse({"error": "aside not found"}, status_code=404)
    if existing.get("status") != "pending":
        if existing.get("status") == "stashed":
            return JSONResponse({"ok": True, "aside": _to_response(existing)})
        return JSONResponse({"error": f"aside already {existing.get('status')}"}, status_code=409)
    embers.stash_ember(config, existing)
    updated = asides.resolve_aside(config, id, "stashed")
    if updated is None:
        return JSONResponse({"error": "aside not found or already resolved"}, status_code=404)
    await asides.publish_aside_event(request.app.state.event_bus, "aside_resolved", id=id, status="stashed")
    return JSONResponse({"ok": True, "aside": _to_response(updated)})


# -- Router --------------------------------------------------------------------

aside_router = APIRouter()

aside_router.add_api_route(
    "/api/asides",
    list_asides,
    methods=["GET"],
    response_model=AsideListResponse,
    # Schema-only queries: the handler keeps its own parsing (and 400 for a
    # bad limit), but the OpenAPI spec exposes ``status``/``limit`` so the
    # generated client can pass them — the history view (#2670) lists with
    # ``status=all`` plus an optional status filter and limit.
    openapi_extra={
        "parameters": [
            {
                "name": "status",
                "in": "query",
                "required": False,
                "schema": {"type": "string", "description": "Aside status to filter by; 'all' (default 'pending')."},
            },
            {
                "name": "limit",
                "in": "query",
                "required": False,
                "schema": {"type": "integer", "minimum": 1, "maximum": 200},
            },
        ]
    },
)
aside_router.add_api_route(
    "/api/asides/snooze",
    aside_snooze,
    methods=["POST"],
    response_model=AsideSnoozeResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": AsideSnoozeRequest.model_json_schema()}},
        }
    },
)
aside_router.add_api_route(
    "/api/asides/{id}/dismiss",
    aside_dismiss,
    methods=["POST"],
    response_model=AsideResolveResponse,
)
aside_router.add_api_route(
    "/api/asides/{id}/answer",
    aside_answer,
    methods=["POST"],
    response_model=AsideResolveResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": AsideAnswerRequest.model_json_schema()}},
        }
    },
)
aside_router.add_api_route(
    "/api/asides/{id}/fork",
    aside_fork,
    methods=["POST"],
    response_model=AsideForkResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": AsideForkRequest.model_json_schema()}},
        }
    },
)
aside_router.add_api_route(
    "/api/asides/{id}/stash",
    aside_stash,
    methods=["POST"],
    response_model=AsideResolveResponse,
)

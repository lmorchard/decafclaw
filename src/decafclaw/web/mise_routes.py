"""Mise en Place resource routes — per-resource route module (#2165).

Serves the Web UI's Mise en Place inspector and the badge next to the
Notifications bell: ``GET /api/mise`` returns the current
:class:`~decafclaw.mise.MiseSnapshot`.

Read policy:

- Default (no query): serve the persisted ``workspace/mise.json`` when it
  exists, parses, and is fresh enough — its ``generated_at`` (falling back
  to the file mtime) is within ``mise.cache_ttl_sec`` of now — so opening
  the panel or loading the badge stays cheap. When no usable snapshot is
  persisted, or the persisted one has outlived the TTL, collect live and
  persist the fresh result (#2399).
- ``?refresh=1``: always collect live (the inspector's Refresh button) and
  persist the fresh snapshot, regardless of TTL.

Collection itself is fail-open per probe (``MiseRegistry.collect`` turns a
broken probe into a ``fault`` section); a whole-collection failure answers
503 like ``/api/host`` so the UI renders an error row, not a broken page.
"""

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Request
from pydantic import BaseModel
from starlette.responses import JSONResponse

from .. import mise as mise_mod
from ..context import Context
from .http_auth import _authenticated

log = logging.getLogger(__name__)


# -- Models --------------------------------------------------------------------


class MiseSectionResponse(BaseModel):
    name: str
    status: str
    attention_count: int
    summary: str = ""
    pointers: list[str] = []
    data: dict = {}
    error: str | None = None
    duration_ms: int = 0
    collected_at: str = ""


class MiseSnapshotResponse(BaseModel):
    schema_version: int
    generated_at: str
    attention_count: int
    sections: list[MiseSectionResponse]


# -- Handlers ------------------------------------------------------------------


def _ctx_for(request: Request) -> Context:
    """Resolve a Context for collection.

    Prefer the app-wide context (it carries ``discovered_skills``); tests
    and bare ``create_app(config, bus)`` wiring leave it unset, so build an
    equivalent one from config + event bus.
    """
    ctx = getattr(request.app.state, "app_ctx", None)
    if ctx is not None and getattr(ctx, "config", None) is not None:
        return ctx
    return Context(config=request.app.state.config, event_bus=request.app.state.event_bus)


def _read_persisted(path) -> dict | None:
    """Return the persisted snapshot payload, or None when absent/corrupt."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("mise: persisted snapshot unreadable (%s); collecting live", exc)
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("sections"), list):
        log.warning("mise: persisted snapshot has unexpected shape; collecting live")
        return None
    return payload


def _snapshot_age_sec(payload: dict | None, path: Path) -> float | None:
    """Return the persisted snapshot's age in seconds, or None if unknown.

    Prefers the snapshot's own ``generated_at`` timestamp; falls back to the
    file's mtime when that is absent or unparseable, so a hand-written or
    legacy ``mise.json`` still ages correctly.
    """
    if payload is not None:
        generated_at = payload.get("generated_at")
        if isinstance(generated_at, str) and generated_at.strip():
            try:
                parsed = datetime.fromisoformat(generated_at)
            except ValueError:
                parsed = None
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds())
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


def _persisted_is_fresh(payload: dict, path: Path, ttl_sec: float) -> bool:
    """Whether a persisted snapshot is young enough to serve without a re-collect.

    A non-positive TTL disables the cache entirely (#2399): every read
    re-collects live.
    """
    if ttl_sec <= 0:
        return False
    age = _snapshot_age_sec(payload, path)
    return age is not None and age <= ttl_sec


def _is_refresh(request: Request) -> bool:
    return request.query_params.get("refresh", "").lower() in ("1", "true", "yes")


@_authenticated
async def get_mise_snapshot(request: Request, username: str) -> JSONResponse:
    """Return the current Mise en Place snapshot for the inspector."""
    config = request.app.state.config
    path = mise_mod.mise_json_path(config)

    if not _is_refresh(request):
        persisted = await asyncio.to_thread(_read_persisted, path)
        if persisted is not None and _persisted_is_fresh(persisted, path, config.mise.cache_ttl_sec):
            return JSONResponse(persisted)

    try:
        snapshot = await mise_mod.collect_mise(_ctx_for(request))
    except Exception:  # noqa: BLE001 - fail open like /api/host
        log.exception("mise: collection failed")
        return JSONResponse({"error": "mise collection failed"}, status_code=503)

    try:
        await asyncio.to_thread(mise_mod.write_snapshot, snapshot, path)
    except OSError as exc:
        # Persistence is an optimization; a failed write must not fail the read.
        log.warning("mise: failed to persist %s: %s", path, exc)

    return JSONResponse(snapshot.to_dict())


# -- Router --------------------------------------------------------------------

mise_router = APIRouter()

mise_router.add_api_route(
    "/api/mise",
    get_mise_snapshot,
    methods=["GET"],
    response_model=MiseSnapshotResponse,
    openapi_extra={
        "parameters": [
            {
                "name": "refresh",
                "in": "query",
                "required": False,
                # Schema-only: preserves the handler's own parsing so any
                # unexpected value falls back to the persisted-snapshot read.
                "schema": {"type": "string"},
            },
        ]
    },
)

"""Linkding save route for the browser sidecar (#2154).

The sidecar's **[Save to Linkding]** header button posts the active tab's
metadata — plus its warm readability text when available — to
``POST /api/browser/linkding/save``. The daemon creates the Linkding
bookmark and writes/updates the vault source note immediately, so a
one-click save needs no context switch and no batch scraper. Mirrors the
extension-facing shape of ``/api/browser/tab`` (#2153).
"""

import logging

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from ..linkding import LinkdingError, save_bookmark
from .http_auth import _authenticated

log = logging.getLogger(__name__)


class LinkdingSaveRequest(BaseModel):
    """The sidecar button's save request — tab metadata plus warm text."""

    url: str = ""
    title: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    unread: bool = True
    content: str = ""


class LinkdingSaveResponse(BaseModel):
    ok: bool
    error: str = ""
    tags: list[str] = Field(default_factory=list)
    suggested_tags: list[str] = Field(default_factory=list)
    vault_note: dict | None = None
    vault_note_error: str = ""


@_authenticated
async def browser_linkding_save(request: Request, username: str, body: LinkdingSaveRequest) -> JSONResponse:
    """Create the Linkding bookmark and ingest the warm text into the vault."""
    config = request.app.state.config
    try:
        result = await save_bookmark(
            config,
            url=body.url,
            title=body.title,
            description=body.description,
            tags=body.tags,
            unread=body.unread,
            content=body.content,
            event_bus=request.app.state.event_bus,
        )
    except LinkdingError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    log.info("Sidecar saved bookmark via Linkding: %s", body.url)
    return JSONResponse({"ok": True, **{k: v for k, v in result.items() if k != "bookmark"}})


linkding_router = APIRouter()

linkding_router.add_api_route(
    "/api/browser/linkding/save",
    browser_linkding_save,
    methods=["POST"],
    response_model=LinkdingSaveResponse,
)

"""Browser ambient-ember resource routes (#2153).

One ``web/<resource>_routes.py`` module holds the browser companion's
fingerprint ingest. The extension sends a debounced tab navigation
fingerprint (URL + title + description) to ``POST /api/browser/tab``; this
route evaluates it out-of-band against people cards, vault embeddings, and
Linkding bookmarks (:mod:`decafclaw.embers`) and, when resonance clears the
bar, appends an ember record to the shared asides store and publishes
``aside_created`` so the sidecar tray renders a quiet pill.

Quiet-by-default behaviors live here too:

- No ``extensions.ember_observer`` config entry (or ``enabled: false``)
  means the route is a no-op that reports ``disabled``.
- A fingerprint whose normalized URL matches the previous one is a
  duplicate: no re-evaluation, no evaporation.
- A *changed* URL evaporates pending embers (they were never clicked)
  before the new page is evaluated, publishing ``aside_resolved`` with
  ``status="evaporated"``.
- The shared snooze file and an ember-specific :class:`RateGate`
  (minimum interval, rolling daily cap) govern emission.
"""

import logging

from fastapi import APIRouter, Request
from pydantic import BaseModel
from starlette.responses import JSONResponse

from .. import asides, embers
from .http_auth import _authenticated

log = logging.getLogger(__name__)


# -- Models --------------------------------------------------------------------


class TabFingerprintRequest(BaseModel):
    """The extension's debounced tab navigation fingerprint."""

    url: str = ""
    title: str = ""
    description: str = ""


class TabFingerprintResponse(BaseModel):
    ok: bool
    disabled: bool = False
    duplicate: bool = False
    ember: dict | None = None
    evaporated: list[str] = []


# -- Handlers ------------------------------------------------------------------


@_authenticated
async def browser_tab(request: Request, username: str, body: TabFingerprintRequest) -> JSONResponse:
    """Ingest one tab fingerprint; emit an ember when the page resonates."""
    config = request.app.state.config
    options = embers.ember_options(config)
    if options is None:
        return JSONResponse({"ok": True, "disabled": True, "duplicate": False, "ember": None, "evaporated": []})

    fingerprint = embers.TabFingerprint(
        url=(body.url or "").strip(),
        title=(body.title or "").strip(),
        description=(body.description or "").strip(),
    )
    state = request.app.state
    last_url = getattr(state, "last_tab_url", "")
    url_key = embers.normalize_url(fingerprint.url)
    duplicate = bool(url_key) and url_key == last_url

    evaporated: list[dict] = []
    ember_payload: dict | None = None
    if fingerprint.url and not duplicate:
        # Navigation moved on: unclicked embers from the previous page
        # quietly evaporate (acceptance criterion 3).
        evaporated = embers.evaporate_pending_embers(config)
        for record in evaporated:
            await asides.publish_aside_event(
                request.app.state.event_bus, "aside_resolved", id=record["id"], status="evaporated"
            )
        state.last_tab_url = url_key

        gate = embers.rate_gate(config, options)
        if gate.is_snoozed():
            log.debug("Ember suppressed by manual snooze")
        elif not gate.allowed():
            log.debug("Ember rate-limited")
        else:
            linkding = embers.linkding_client_from_options(options)
            try:
                match = await embers.evaluate_fingerprint(config, fingerprint, options=options, linkding=linkding)
            finally:
                if linkding is not None:
                    await linkding.aclose()
            if match is not None:
                record = embers.build_ember_record(match, fingerprint)
                asides.append_aside(config, record)
                gate.record_emit()
                log.debug("Ember %s raised for %s", record["id"], fingerprint.url)
                await asides.publish_aside_event(request.app.state.event_bus, "aside_created", aside=record)
                ember_payload = record

    return JSONResponse(
        {
            "ok": True,
            "disabled": False,
            "duplicate": duplicate,
            "ember": ember_payload,
            "evaporated": [str(r.get("id") or "") for r in evaporated],
        }
    )


# -- Router --------------------------------------------------------------------

browser_router = APIRouter()

browser_router.add_api_route(
    "/api/browser/tab",
    browser_tab,
    methods=["POST"],
    response_model=TabFingerprintResponse,
)

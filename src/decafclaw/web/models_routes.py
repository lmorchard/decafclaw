"""Models resource routes — per-resource route module.

One ``web/<resource>_routes.py`` module holds a resource's request/response
models, its handlers, and an ``APIRouter`` that ties them together.
``http_server.create_app`` aggregates the routers; it no longer defines a
resource's routes inline.

Conventions for adding or editing a resource module:

- **Models + handlers + router live here.** ``http_server`` imports the
  router and extends its route list with it. Handlers read their dependencies
  off ``request.app.state`` (populated by ``create_app``) and take the
  authenticated username via :func:`decafclaw.web.http_auth._authenticated`.
- **Shared auth lives in ``http_auth``**, not here: the decorator is applied at
  module load, so it must be importable without a cycle back to ``http_server``.
  Cross-cutting helpers that several resources share stay in ``http_server``
  and are imported at call time.
- **Route order is part of the contract.** The generated OpenAPI spec lists
  paths in registration order, and ``make check`` fails on any drift. Register
  routes so the app's final order is unchanged: this router's routes land in
  their historical positions (see ``create_app``).

The models resource serves the web UI's model picker and catalog management:
the named-model list under ``/api/models`` plus the discovery state and
UI-managed flags (enable/disable, default/aux/reflection/verifier pointers)
under ``/api/models/catalog``.
"""

import logging

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict
from starlette.responses import JSONResponse

from ..model_catalog import (
    set_aux_approval_model,
    set_default_model,
    set_reflection_model,
    set_verifier_model,
)
from .http_auth import _authenticated
from .openapi_helpers import _request_schema

log = logging.getLogger(__name__)


# -- Models --------------------------------------------------------------------


class ModelListResponse(BaseModel):
    models: list[str]
    default: str


class CatalogModelEntry(BaseModel):
    key: str
    id: str
    enabled: bool
    chat: bool | None = None
    tools: bool | None = None
    context_window_size: int | None = None
    owned_by: str = ""
    selectable: bool = False


class CatalogProviderEntry(BaseModel):
    discovered_at: str = ""
    error: str = ""
    models: list[CatalogModelEntry]


class ModelCatalogResponse(BaseModel):
    """GET/POST /api/models/catalog* — discovery state + UI-managed flags."""

    default_model: str
    default_pointer: str
    picker_models: list[str]
    providers: dict[str, CatalogProviderEntry]
    # Shell auto-approval judge pointer (#1213): raw sidecar pointer plus the
    # effective model it resolves to (empty = ride on the active conversation
    # model).
    aux_approval_model: str = ""
    aux_approval_pointer: str = ""
    # Reflection-judge / verifier pointers (#1212): raw sidecar pointers plus
    # the effective judge/verifier names they resolve to. Empty pointer = inherit.
    reflection_model: str = ""
    reflection_pointer: str = ""
    verifier_model: str = ""
    verifier_pointer: str = ""


class ModelCatalogUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str | None = None
    enabled: bool | None = None
    model: str | None = None


class CatalogProviderUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    enabled: bool


# -- Handlers ------------------------------------------------------------------


@_authenticated
async def models_list(request: Request, username: str) -> JSONResponse:
    """GET /api/models — named model configs for UI pickers.

    A standalone route rather than a field on the schedules payload: the
    schedules page is reachable with no conversation open, and the WS
    `available_models` push is only populated once one loads.

    Returns the picker's model list: hand-authored configs plus enabled
    models discovered from providers (#1211), and the effective global
    default (catalog pointer → config.json default_model).
    """
    config = request.app.state.config
    from ..model_catalog import effective_default_model, picker_models

    return JSONResponse(
        {
            "models": picker_models(config),
            "default": effective_default_model(config),
        }
    )


@_authenticated
async def models_catalog_get(request: Request, username: str) -> JSONResponse:
    """GET /api/models/catalog — full catalog for the management UI."""
    from ..model_catalog import catalog_payload

    return JSONResponse(catalog_payload(request.app.state.config))


@_authenticated
async def models_catalog_discover(request: Request, username: str) -> JSONResponse:
    """POST /api/models/catalog/discover — run discovery on demand.

    Explicit refresh only, user-triggered; never polled. A failing
    gateway records its error and keeps cached entries.
    """
    from ..model_catalog import catalog_payload, refresh_catalog

    config = request.app.state.config
    await refresh_catalog(config, event_bus=request.app.state.event_bus)
    return JSONResponse(catalog_payload(config))


@_authenticated
async def models_catalog_set_enabled(request: Request, username: str) -> JSONResponse:
    """POST /api/models/catalog/model — enable/disable a discovered model."""
    from ..model_catalog import catalog_payload, set_model_enabled

    config = request.app.state.config
    try:
        body = await request.json()
    except Exception as exc:
        log.debug("models_catalog_set_enabled: invalid JSON body: %s", exc)
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict) or not isinstance(body.get("key"), str) or not body["key"]:
        return JSONResponse({"error": "request body must include a model key"}, status_code=400)
    if not isinstance(body.get("enabled"), bool):
        return JSONResponse({"error": "request body must include a boolean 'enabled'"}, status_code=400)

    catalog = await set_model_enabled(config, body["key"], body["enabled"], event_bus=request.app.state.event_bus)
    if catalog is None:
        return JSONResponse({"error": f"unknown catalog model: {body['key']}"}, status_code=404)
    return JSONResponse(catalog_payload(config))


@_authenticated
async def models_catalog_set_provider_enabled(request: Request, username: str) -> JSONResponse:
    """POST /api/models/catalog/provider — bulk enable/disable a provider's discovered models.

    Applies to that provider's catalog entries only; hand-authored
    `model_configs` entries are never touched and `config.json` is never
    written.
    """
    from ..model_catalog import catalog_payload, set_provider_models_enabled

    config = request.app.state.config
    try:
        body = await request.json()
    except Exception as exc:
        log.debug("models_catalog_set_provider_enabled: invalid JSON body: %s", exc)
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict) or not isinstance(body.get("provider"), str) or not body["provider"]:
        return JSONResponse({"error": "request body must include a provider name"}, status_code=400)
    if not isinstance(body.get("enabled"), bool):
        return JSONResponse({"error": "request body must include a boolean 'enabled'"}, status_code=400)

    catalog = await set_provider_models_enabled(
        config, body["provider"], body["enabled"], event_bus=request.app.state.event_bus
    )
    if catalog is None:
        return JSONResponse({"error": f"unknown catalog provider: {body['provider']}"}, status_code=404)
    return JSONResponse(catalog_payload(config))


def _make_set_model_pointer_handler(action_name, setter):
    """Build a handler for one model-pointer endpoint.

    The four pointer endpoints (default, aux_approval, reflection,
    verifier) share the JSON-parse preamble and selectability check; only
    the action name (for logging) and the catalog setter differ. An empty
    `model` clears the pointer — each setter's docstring documents what
    resolution falls back to. A non-empty name must be selectable: an
    enabled discovered model or a hand-authored config.
    """

    async def handler(request: Request, username: str) -> JSONResponse:
        from ..model_catalog import catalog_payload, picker_models

        config = request.app.state.config
        try:
            body = await request.json()
        except Exception as exc:
            log.debug("models_catalog_set_%s: invalid JSON body: %s", action_name, exc)
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        if not isinstance(body, dict) or not isinstance(body.get("model"), str):
            return JSONResponse({"error": "request body must include a 'model' name"}, status_code=400)

        name = body["model"]
        if name and name not in picker_models(config):
            return JSONResponse({"error": f"model is not selectable: {name}"}, status_code=400)
        await setter(config, name, event_bus=request.app.state.event_bus)
        return JSONResponse(catalog_payload(config))

    handler.__name__ = f"models_catalog_set_{action_name}"
    return handler


# POST /api/models/catalog/default — set or clear the default-model pointer.
# Empty clears it (config.json's default_model takes over again).
models_catalog_set_default = _authenticated(_make_set_model_pointer_handler("default", set_default_model))

# POST /api/models/catalog/aux_approval — shell auto-approval judge pointer (#1213).
# Empty clears it (resolution falls through to the active conversation model).
models_catalog_set_aux_approval = _authenticated(
    _make_set_model_pointer_handler("aux_approval", set_aux_approval_model)
)

# POST /api/models/catalog/reflection — reflection-judge pointer (#1212).
# Empty clears it (config.json's reflection.model seeds the resolution chain);
# the judge then resolves through it on the next run — no restart.
models_catalog_set_reflection = _authenticated(_make_set_model_pointer_handler("reflection", set_reflection_model))

# POST /api/models/catalog/verifier — verifier-model pointer (#1212).
# Empty clears it (config.json's reflection.verifier_model takes over).
models_catalog_set_verifier = _authenticated(_make_set_model_pointer_handler("verifier", set_verifier_model))


# -- Router --------------------------------------------------------------------

models_router = APIRouter()

models_router.add_api_route("/api/models", models_list, methods=["GET"], response_model=ModelListResponse)
models_router.add_api_route(
    "/api/models/catalog",
    models_catalog_get,
    methods=["GET"],
    response_model=ModelCatalogResponse,
)
models_router.add_api_route(
    "/api/models/catalog/discover",
    models_catalog_discover,
    methods=["POST"],
    response_model=ModelCatalogResponse,
)
models_router.add_api_route(
    "/api/models/catalog/model",
    models_catalog_set_enabled,
    methods=["POST"],
    response_model=ModelCatalogResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(ModelCatalogUpdateRequest),
                },
            },
        },
    },
)
models_router.add_api_route(
    "/api/models/catalog/default",
    models_catalog_set_default,
    methods=["POST"],
    response_model=ModelCatalogResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(ModelCatalogUpdateRequest),
                },
            },
        },
    },
)
models_router.add_api_route(
    "/api/models/catalog/aux_approval",
    models_catalog_set_aux_approval,
    methods=["POST"],
    response_model=ModelCatalogResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(ModelCatalogUpdateRequest),
                },
            },
        },
    },
)
models_router.add_api_route(
    "/api/models/catalog/reflection",
    models_catalog_set_reflection,
    methods=["POST"],
    response_model=ModelCatalogResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(ModelCatalogUpdateRequest),
                },
            },
        },
    },
)
models_router.add_api_route(
    "/api/models/catalog/verifier",
    models_catalog_set_verifier,
    methods=["POST"],
    response_model=ModelCatalogResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(ModelCatalogUpdateRequest),
                },
            },
        },
    },
)
models_router.add_api_route(
    "/api/models/catalog/provider",
    models_catalog_set_provider_enabled,
    methods=["POST"],
    response_model=ModelCatalogResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(CatalogProviderUpdateRequest),
                },
            },
        },
    },
)

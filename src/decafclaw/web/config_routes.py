"""Config-file resource routes — per-resource route module.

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
  Cross-cutting helpers that several resources share (e.g. mtime-conflict
  detection) stay in ``http_server`` and are imported at call time.
- **Route order is part of the contract.** The generated OpenAPI spec lists
  paths in registration order, and ``make check`` fails on any drift. Register
  routes so the app's final order is unchanged: this router's routes land in
  their historical positions (see ``create_app``).

The config-file resource serves the web UI's editable agent files: list, read,
and write the admin/workspace config files (AGENT.md, USER.md, ...) and their
schedules under ``/api/config/files``.
"""

import re
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel
from starlette.responses import JSONResponse

from .http_auth import _authenticated
from .openapi_helpers import _request_schema


# -- Constants -----------------------------------------------------------------

_CONFIG_FILES = [
    {"name": "AGENT.md", "path": "AGENT.md", "description": "Behavioral instructions", "scope": "admin"},
    {"name": "USER.md", "path": "USER.md", "description": "User-specific context", "scope": "admin"},
    {"name": "HEARTBEAT.md", "path": "HEARTBEAT.md", "description": "Heartbeat check sections", "scope": "admin"},
    {"name": "COMPACTION.md", "path": "COMPACTION.md", "description": "Compaction prompt override", "scope": "admin"},
    {
        "name": "SHELL_APPROVAL.md",
        "path": "SHELL_APPROVAL.md",
        "description": "Shell auto-approval judge prompt override",
        "scope": "admin",
    },
    {
        "name": "activity_domains.jsonl",
        "path": "activity_domains.jsonl",
        "description": "Shell activity domain rules (JSONL)",
        "scope": "admin",
    },
]


# -- Models --------------------------------------------------------------------


class ConfigFileEntry(BaseModel):
    name: str
    path: str
    description: str
    scope: Literal["admin", "workspace"]
    modified: float | None
    exists: bool


class ConfigFileResponse(BaseModel):
    content: str
    modified: float | None
    name: str
    default: bool


class ConfigSaveRequest(BaseModel):
    content: str
    modified: float | None = None


class ConfigWriteResponse(BaseModel):
    ok: Literal[True]
    modified: float


# -- Handlers ------------------------------------------------------------------


def _resolve_config_path(config, path_str: str) -> tuple:
    """Resolve a config-file relative path to (filesystem_path, scope).

    Returns ``(None, None)`` when the path doesn't match a known editable
    config file or schedules pattern.
    """
    for f in _CONFIG_FILES:
        if f["path"] == path_str:
            if path_str.startswith("workspace/"):
                return (config.workspace_path / path_str.removeprefix("workspace/"), f["scope"])
            return config.agent_path / path_str, f["scope"]
    if re.match(r"^schedules/[^/]+\.md$", path_str):
        return config.agent_path / path_str, "admin"
    if re.match(r"^workspace/schedules/[^/]+\.md$", path_str):
        return (config.workspace_path / path_str.removeprefix("workspace/"), "workspace")
    return None, None


@_authenticated
async def config_list_files(request: Request, username: str) -> JSONResponse:
    """List editable config files (admin + workspace scopes + schedules)."""
    config = request.app.state.config
    result = []
    for f in _CONFIG_FILES:
        if f["path"].startswith("workspace/"):
            fpath = config.workspace_path / f["path"].removeprefix("workspace/")
        else:
            fpath = config.agent_path / f["path"]
        exists = fpath.exists()
        modified = fpath.stat().st_mtime if exists else None
        result.append(
            {
                "name": f["name"],
                "path": f["path"],
                "description": f["description"],
                "scope": f["scope"],
                "modified": modified,
                "exists": exists,
            }
        )
    for scope, base, prefix in [
        ("admin", config.agent_path, "schedules"),
        ("workspace", config.workspace_path, "workspace/schedules"),
    ]:
        sched_dir = base / "schedules"
        if sched_dir.is_dir():
            for p in sorted(sched_dir.glob("*.md")):
                stat = p.stat()
                result.append(
                    {
                        "name": p.name,
                        "path": f"{prefix}/{p.name}",
                        "description": "Scheduled task",
                        "scope": scope,
                        "modified": stat.st_mtime,
                        "exists": True,
                    }
                )
    return JSONResponse(result)


@_authenticated
async def config_read_file(request: Request, username: str) -> JSONResponse:
    """Read a config file (falls through to bundled default if missing)."""
    config = request.app.state.config
    path_str = request.path_params.get("path", "")
    fpath, _scope = _resolve_config_path(config, path_str)
    if fpath is None:
        return JSONResponse({"error": "invalid config path"}, status_code=400)
    is_default = False
    if fpath.exists():
        content = fpath.read_text(encoding="utf-8")
        modified = fpath.stat().st_mtime
    else:
        # Fall through to the bundled default in `prompts/` if present. This
        # module lives one directory below http_server, so climb to the package
        # root before reaching for `prompts/`.
        prompts_dir = Path(__file__).parent.parent / "prompts"
        bundled = prompts_dir / Path(path_str).name
        if bundled.exists():
            content = bundled.read_text(encoding="utf-8")
            modified = None
            is_default = True
        else:
            content = ""
            modified = None
            is_default = True
    return JSONResponse(
        {
            "content": content,
            "modified": modified,
            "name": Path(path_str).name,
            "default": is_default,
        }
    )


@_authenticated
async def config_write_file(request: Request, username: str) -> JSONResponse:
    """Write a config file with optimistic-concurrency mtime check."""
    config = request.app.state.config
    path_str = request.path_params.get("path", "")
    fpath, _scope = _resolve_config_path(config, path_str)
    if fpath is None:
        return JSONResponse({"error": "invalid config path"}, status_code=400)
    body = await request.json()
    content = body.get("content")
    if content is None or not isinstance(content, str):
        return JSONResponse({"error": "content (string) required"}, status_code=400)
    modified = body.get("modified")
    if modified is not None:
        try:
            modified = float(modified)
        except (TypeError, ValueError):
            return JSONResponse({"error": "modified must be a number"}, status_code=400)
        if fpath.exists():
            # Function-level import: http_server imports this module for its
            # router, so a module-level import back would be circular.
            from ..http_server import check_mtime_conflict

            conflict = check_mtime_conflict(fpath.stat().st_mtime, modified)
            if conflict is not None:
                return conflict
    fpath.parent.mkdir(parents=True, exist_ok=True)
    fpath.write_text(content, encoding="utf-8")
    return JSONResponse({"ok": True, "modified": fpath.stat().st_mtime})


# -- Router --------------------------------------------------------------------

config_router = APIRouter()

config_router.add_api_route(
    "/api/config/files",
    config_list_files,
    methods=["GET"],
    response_model=list[ConfigFileEntry],
)
config_router.add_api_route(
    "/api/config/files/{path:path}",
    config_read_file,
    methods=["GET"],
    response_model=ConfigFileResponse,
    openapi_extra={
        "parameters": [
            {
                "name": "path",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            }
        ]
    },
)
config_router.add_api_route(
    "/api/config/files/{path:path}",
    config_write_file,
    methods=["PUT"],
    response_model=ConfigWriteResponse,
    # Schema metadata only: keep manual parsing and its existing
    # 400 responses instead of introducing FastAPI 422s.
    openapi_extra={
        "parameters": [
            {
                "name": "path",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            }
        ],
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(ConfigSaveRequest),
                },
            },
        },
    },
)

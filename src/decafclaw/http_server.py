"""HTTP server — FastAPI ASGI app for interactive callbacks and future web UI."""

import asyncio
import functools
import html
import json
import logging
import os
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, cast

from fastapi import FastAPI, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, JsonValue
from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import BaseRoute, Mount, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from .browser_bridge import BrowserBridge, set_browser_bridge, ws_browser_endpoint
from .mattermost_ui import get_token_registry
from .web.aside_routes import aside_router
from .web.bookmarks import KINDS_BY_TARGET, BookmarkStore, validate_bookmark_path
from .web.browser_routes import browser_router
from .web.browser_verb_routes import browser_verb_router
from .web.calendar_routes import calendar_router
from .web.config_routes import config_router
from .web.conversation_routes import conversation_router
from .web.deploy_watch_routes import deploy_watch_router
from .web.http_auth import _authenticated
from .web.linkding_routes import linkding_router
from .web.mcp_routes import mcp_router
from .web.mise_routes import mise_router
from .web.models_routes import models_router
from .web.notification_routes import notification_router
from .web.schedule_routes import schedule_router
from .web.terminal_routes import terminal_router
from .web.trigger_routes import trigger_router
from .web.vault_routes import vault_router
from .web.widget_routes import widget_router
from .web.workspace_paths import (
    PathContainmentError,
    resolve_contained,
)
from .web.workspace_routes import workspace_router

log = logging.getLogger(__name__)


class AttachmentResponse(BaseModel):
    filename: str
    path: str
    mime_type: str


class BookmarkEntry(BaseModel):
    path: str
    label: str
    kind: Literal["file", "dir", "page", "folder"]


class BookmarksResponse(BaseModel):
    files: list[BookmarkEntry]
    vault: list[BookmarkEntry]


class HostMemoryGauge(BaseModel):
    """Memory and swap in bytes.

    ``available_bytes`` is ``MemAvailable`` — reclaimable cache included —
    rather than ``MemFree``, which reads alarmingly low on a healthy box.
    """

    total_bytes: int
    available_bytes: int
    used_bytes: int
    used_percent: float
    swap_total_bytes: int
    swap_used_bytes: int
    swap_used_percent: float


class HostLoadGauge(BaseModel):
    """Load averages plus the runnable/total task counts from /proc/loadavg."""

    one: float
    five: float
    fifteen: float
    running: int | None = None
    total: int | None = None


class HostDiskGauge(BaseModel):
    """One filesystem's capacity, using df's used/(used+available) ratio."""

    path: str
    total_bytes: int
    used_bytes: int
    available_bytes: int
    used_percent: float


class HostMetricsResponse(BaseModel):
    """Capacity and load for the VM DecafClaw runs on.

    Every field is optional: each source degrades independently, so an
    unreadable /proc file nulls its own gauge instead of failing the response.
    """

    timestamp: float
    cpu_count: int | None = None
    # None until two /proc/stat samples exist — a since-boot average is not a
    # gauge, so there is no honest value on a cold first read.
    cpu_percent: float | None = None
    memory: HostMemoryGauge | None = None
    load: HostLoadGauge | None = None
    disk_root: HostDiskGauge | None = None
    disk_tmpfs: HostDiskGauge | None = None
    process_count: int | None = None
    uptime_seconds: float | None = None


class BookmarkAddRequest(BaseModel):
    target: Literal["files", "vault"]
    path: str
    label: str | None = None
    kind: Literal["file", "dir", "page", "folder"]


class VaultCompletion(BaseModel):
    type: Literal["vault"]
    id: str
    label: str
    description: str


class McpCompletion(BaseModel):
    type: Literal["mcp"]
    id: str
    label: str
    description: str


class FileCompletion(BaseModel):
    type: Literal["file"]
    id: str
    label: str
    description: str


class AutocompleteResponse(BaseModel):
    results: list[VaultCompletion | McpCompletion | FileCompletion]


# -- Health + confirmation callback handlers ---------------------------------


async def health(request: Request) -> JSONResponse:
    """Health/readiness probe for monitoring and deploy gates.

    Returns 503 when any section failed to gather. The payload carries the
    commit the process started from and the busy-conversation state, so an
    external runner can tell a fresh process from a stale one.
    """
    from .tools.health import get_health_data

    data = get_health_data(
        request.app.state.config,
        manager=getattr(request.app.state, "manager", None),
    )
    return JSONResponse(data, status_code=200 if data["status"] == "ok" else 503)


async def ping(request: Request) -> JSONResponse:
    """Liveness canary: prove the event loop can serve a request right now.

    Deliberately does no work — no config read, no /proc, no auth lookup, no
    allocation beyond the response. Its entire cost is event-loop scheduling
    and queue time, so latency here measures loop availability rather than
    gather time. `/health` is the readiness probe (real work, 503 on
    degradation); this is the opposite: cheap enough that any delay is a
    finding, not a measurement artifact.

    A blocking call on the loop stalls this like everything else, which is
    exactly what makes it useful — see #2216.
    """
    return JSONResponse({"ok": True})


async def metrics_endpoint(request: Request) -> Response:
    """Prometheus text format metrics endpoint."""
    from .metrics import format_prometheus_metrics, record_conversation_gauges, record_process_gauges

    # Fold live process/conversation facts in at scrape time so the gauges
    # reflect this instant, not a background tick (#2447). Both are
    # allocation-only and safe inline on the loop.
    record_process_gauges()
    record_conversation_gauges(getattr(request.app.state, "manager", None))
    content = format_prometheus_metrics()
    return Response(content, media_type="text/plain")


@_authenticated
async def host_metrics(request: Request, username: str) -> JSONResponse:
    """Live capacity and load for the host VM (VM 302).

    Both processes and disk contents are visible here, so this is
    authenticated like the rest of ``/api`` — ``/health`` and ``/metrics`` are
    deliberately probe-only and carry no host inventory.
    """
    from .host_metrics import get_sampler

    try:
        # snapshot() reads /proc and statvfs synchronously; inline on the
        # loop, every UI poll stalled the whole server (#2366).
        snapshot = await asyncio.to_thread(get_sampler().snapshot)
    except Exception:  # fail-open: the strip renders dashes, not an error page
        log.exception("host_metrics: snapshot failed")
        return JSONResponse({"error": "host metrics unavailable"}, status_code=503)
    return JSONResponse(snapshot)


async def _read_json_object(request: Request) -> dict:
    """Read a JSON object body, tolerating empty and non-object payloads.

    Mattermost sends a rich action payload; ntfy ``action=http`` callbacks
    typically send an empty POST and carry everything in the
    authenticated query token. A malformed body must fall through to the
    token data, not raise a 500.
    """
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


async def _read_json_body(request: Request) -> dict | None:
    """Read and parse a JSON object body, returning ``None`` when it is not one.

    ``request.json()`` raises an unhandled ``JSONDecodeError`` (a 500) on a
    malformed body. Endpoints that must answer a clean 400 for bad input call
    this helper and check the result: ``None`` means the body was malformed JSON
    or not a JSON object, so they should return ``400 invalid JSON body``.

    Distinct from :func:`_read_json_object`, which returns ``{}`` for a missing
    or malformed body because the confirm callbacks treat an empty POST as valid.
    """
    try:
        body = await request.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


# Tolerance for mtime conflict detection, in seconds. An unchanged file stats
# to the same mtime on every read; drift beyond this means the file changed
# since the client's snapshot. 1ms absorbs float and filesystem-precision noise.
MTIME_CONFLICT_TOLERANCE = 1e-3


def check_mtime_conflict(existing_mtime: float, client_mtime: float) -> JSONResponse | None:
    """Return a 409 conflict response if the file changed since the client's snapshot.

    Shared by workspace, vault, and config writes: one tolerance
    (:data:`MTIME_CONFLICT_TOLERANCE`) and one payload key (``modified``,
    matching every read and write-success response in this API). Returns
    ``None`` when the mtimes agree within tolerance.
    """
    if abs(existing_mtime - client_mtime) > MTIME_CONFLICT_TOLERANCE:
        return JSONResponse(
            {"error": "conflict", "modified": existing_mtime},
            status_code=409,
        )
    return None


async def handle_confirm(request: Request) -> Response:
    """Handle interactive button/link callbacks for tool confirmation."""
    config = request.app.state.config
    event_bus = request.app.state.event_bus
    manager = request.app.state.manager

    # Verify token (single-use, per-confirmation)
    token = request.query_params.get("token", "")
    token_data = get_token_registry().consume(token)

    # Also check static secret as fallback (defense in depth)
    secret = request.query_params.get("secret", "")
    has_valid_secret = config.http.secret and secret == config.http.secret

    if not token_data and not has_valid_secret:
        log.warning("Confirm callback rejected: invalid token and no valid secret")
        if request.method == "GET":
            return HTMLResponse(
                "<!DOCTYPE html><html><head><meta name='viewport' content='width=device-width, initial-scale=1'>"
                "<title>Token Invalid</title>"
                "<style>body { font-family: system-ui, -apple-system, sans-serif; padding: 2rem; max-width: 500px; margin: 0 auto; text-align: center; color: #24292f; background: #f6f8fa; }"
                ".card { background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 2rem; box-shadow: 0 1px 3px rgba(0,0,0,0.05); }</style></head>"
                "<body><div class='card'><h2>⚠️ Token Expired or Invalid</h2><p>This confirmation link has already been used or has expired.</p></div></body></html>",
                status_code=403,
            )
        return JSONResponse({"error": "unauthorized"}, status_code=403)

    body = await _read_json_object(request)
    context = body.get("context", {})
    if not isinstance(context, dict):
        context = {}

    # Use token data if available, fall back to POST body context
    if token_data:
        action = token_data.get("action", "") or context.get("action", "")
        context_id = token_data["context_id"]
        tool_name = token_data["tool"]
        original_message = token_data["original_message"]
        tool_call_id = token_data.get("tool_call_id", "")
    else:
        action = context.get("action", "")
        context_id = context.get("context_id", "")
        tool_name = context.get("tool", "")
        original_message = context.get("original_message", "")
        tool_call_id = context.get("tool_call_id", "")

    # Extract manager-routing fields from token data
    conv_id = (token_data or {}).get("conv_id", "") or context.get("conv_id", "")
    confirmation_id = (token_data or {}).get("confirmation_id", "") or context.get("confirmation_id", "")

    log.info(f"Confirm callback: action={action} tool={tool_name} context={context_id[:8]}")

    # Map action to event fields
    approved = action in ("approve", "always")
    always = action == "always"

    # Route through manager if available, fall back to event bus
    if manager and conv_id and confirmation_id:
        await manager.respond_to_confirmation(
            conv_id,
            confirmation_id,
            approved=approved,
            always=always,
        )
    else:
        await event_bus.publish(
            {
                "type": "tool_confirm_response",
                "context_id": context_id,
                "tool": tool_name,
                "approved": approved,
                **({"tool_call_id": tool_call_id} if tool_call_id else {}),
                **({"always": True} if always else {}),
            }
        )

    # Determine result label
    labels = {
        "approve": "\u2705 Approved",
        "always": "\u2705 Always approved",
        "deny": "\U0001f44e Denied",
    }
    label = labels.get(action, f"\u2753 Unknown action: {action}")

    if request.method == "GET":
        escaped_msg = html.escape(original_message).replace("\n", "<br>")
        html_content = (
            "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>{label}</title>"
            "<style>"
            "body { font-family: system-ui, -apple-system, sans-serif; padding: 2rem; max-width: 600px; margin: 0 auto; color: #24292f; background: #f6f8fa; }"
            ".card { background: #ffffff; border: 1px solid #d0d7de; border-radius: 8px; padding: 1.5rem; box-shadow: 0 1px 3px rgba(0,0,0,0.05); }"
            "h2 { margin-top: 0; }"
            "pre { background: #f6f8fa; padding: 1rem; border-radius: 6px; overflow-x: auto; white-space: pre-wrap; font-size: 0.875rem; }"
            "</style></head><body>"
            f"<div class='card'><h2>{label}</h2><p>Decision has been recorded.</p>"
            f"{f'<pre>{escaped_msg}</pre>' if escaped_msg else ''}"
            "</div></body></html>"
        )
        return HTMLResponse(html_content)

    # Return update response — removes buttons, shows result
    return JSONResponse(
        {
            "update": {
                "message": f"{original_message}\n\n**Result:** {label}",
                "props": {"attachments": []},
            }
        }
    )


async def handle_cancel(request: Request) -> Response:
    """Handle interactive button/link callback for stop/cancel."""
    event_bus = request.app.state.event_bus
    manager = request.app.state.manager

    token = request.query_params.get("token", "")
    token_data = get_token_registry().consume(token)

    if not token_data:
        log.warning("Cancel callback rejected: invalid or expired token")
        if request.method == "GET":
            return HTMLResponse(
                "<!DOCTYPE html><html><head><meta name='viewport' content='width=device-width, initial-scale=1'>"
                "<title>Token Invalid</title>"
                "<style>body { font-family: system-ui, -apple-system, sans-serif; padding: 2rem; max-width: 500px; margin: 0 auto; text-align: center; color: #24292f; background: #f6f8fa; }"
                ".card { background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 2rem; box-shadow: 0 1px 3px rgba(0,0,0,0.05); }</style></head>"
                "<body><div class='card'><h2>⚠️ Token Expired or Invalid</h2><p>This cancellation link has already been used or has expired.</p></div></body></html>",
                status_code=403,
            )
        return JSONResponse({"error": "unauthorized"}, status_code=403)

    conv_id = token_data.get("conv_id", "") or token_data.get("context_id", "")
    log.info(f"Cancel button pressed for conversation {conv_id[:8]}")

    if manager and conv_id:
        await manager.cancel_turn(conv_id)
    else:
        await event_bus.publish(
            {
                "type": "cancel_turn",
                "conv_id": conv_id,
            }
        )

    if request.method == "GET":
        return HTMLResponse(
            "<!DOCTYPE html><html><head><meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>Stopped</title>"
            "<style>body { font-family: system-ui, -apple-system, sans-serif; padding: 2rem; max-width: 500px; margin: 0 auto; text-align: center; color: #24292f; background: #f6f8fa; }"
            ".card { background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 2rem; box-shadow: 0 1px 3px rgba(0,0,0,0.05); }</style></head>"
            "<body><div class='card'><h2>⏹️ Stopped</h2><p>The turn was cancelled.</p></div></body></html>"
        )

    return JSONResponse(
        {
            "update": {
                "message": "\u23f9\ufe0f Stopped",
                "props": {"attachments": []},
            }
        }
    )


# -- Ask answer callback -----------------------------------------------------


async def handle_answer(request: Request) -> Response:
    """Resolve a generic ask, or render the page that would resolve it.

    **POST resolves. GET only reports.** This asymmetry is the security
    property, not a style choice: link-preview crawlers and chat unfurlers
    issue GETs, so a generic ask -- which can carry "delete the branch" as an
    option -- must not be answerable by a bot that merely previews a URL.

    The two response shapes serve different clients from the same route:

    * A browser on a phone POSTs a form and wants an HTML result page.
    * An ntfy ``action=http`` button wants the JSON ``update`` shape used by
      the confirm route.

    They are told apart by the ``Accept`` header rather than a query
    parameter, so the URL a notification carries has exactly one form and
    nothing about the caller has to be encoded in it.
    """
    from .asks import (
        get_ask_registry,
        render_ask_page,
        render_result_page,
    )

    registry = get_ask_registry()
    token = request.query_params.get("token", "")
    wants_html = "text/html" in (request.headers.get("accept") or "")

    ask, option = registry.peek(token)
    if ask is None:
        if wants_html:
            body = (
                "<div class='card'><h1>Unknown or expired</h1>"
                "<p class='sub'>This question is no longer open. It may have "
                "already been answered, or the process that asked it has "
                "restarted.</p></div>"
            )
            from .asks import _page

            page, status = _page("Unknown question", body, 403)
            return HTMLResponse(page, status_code=status)
        return JSONResponse({"error": "unknown_token"}, status_code=403)

    if request.method == "GET":
        # Read-only. Offer the choices as POST buttons; decide nothing.
        page, status = render_ask_page(ask, str(request.url).split("?")[0])
        return HTMLResponse(page, status_code=status)

    # POST: this is the only path that resolves.
    result = registry.resolve(token, option)
    if result["status"] == "unknown":
        if wants_html:
            page, status = render_ask_page(ask, str(request.url).split("?")[0])
            return HTMLResponse(page, status_code=409)
        return JSONResponse({"error": "unknown_option"}, status_code=400)

    duplicated = result["status"] == "duplicate"
    chosen = result["option"]
    timed_out_late = bool(result.get("timed_out"))
    log.info(
        "Ask answer: %s -> %s%s",
        result["ask_id"],
        chosen,
        " (duplicate)" if duplicated else "",
    )

    # Hand the answer to the executor, if the asker registered one. A failure
    # here must not turn a recorded answer into an error page: the human's
    # decision already counts, and the executor can be retried separately.
    executor_name = (ask.executor or "").strip()
    if executor_name and not duplicated:
        await _run_ask_executor(request, ask, chosen)

    if wants_html:
        note = None
        if timed_out_late:
            note = (
                "<p class='sub'>No answer arrived before this question's "
                "deadline, so it has ended. Your press was not applied and "
                "nothing was changed.</p>"
            )
        page, status = render_result_page(ask, chosen, duplicated=duplicated, note=note)
        return HTMLResponse(page, status_code=status)

    label = ask.option(chosen)
    if timed_out_late:
        return JSONResponse(
            {
                "update": {
                    "message": f"{ask.question}\n\nThis question's deadline passed "
                    "before an answer arrived; nothing was changed.",
                    "props": {"attachments": []},
                }
            }
        )
    return JSONResponse(
        {
            "update": {
                "message": f"{ask.question}\n\n**Answer:** {label.label if label else chosen}",
                "props": {"attachments": []},
            }
        }
    )


async def _run_ask_executor(request: Request, ask, option):
    """Run the ask's registered executor, swallowing failures.

    Deliberately no LLM in this path. The executor is a plain function that
    applies a decision a human already made; routing it through a model turn
    would make a keystroke slow and non-deterministic, and would put a model
    in the position of deciding what the human meant.
    """
    from .asks import get_ask_executor

    fn = get_ask_executor(ask.executor)
    if fn is None:
        log.warning(
            "Ask %s named executor %r but none is registered; answer recorded only",
            ask.ask_id,
            ask.executor,
        )
        return
    try:
        result = fn(ask, option)
        if asyncio.iscoroutine(result):
            await result
    except Exception:
        log.exception("Ask %s executor %r failed", ask.ask_id, ask.executor)


# -- Ask read API (#2406) -----------------------------------------------------


@_authenticated
async def asks_list(request: Request, username: str) -> JSONResponse:
    """GET /api/asks?status=pending — the digest list of asks.

    ``status=pending`` (the default) lists asks a human can still answer;
    ``status=all`` includes answered and timed-out asks. ``conv_id`` narrows
    to one conversation.
    """
    from .asks import get_ask_registry

    registry = get_ask_registry()
    status = (request.query_params.get("status") or "pending").strip().lower()
    conv_id = request.query_params.get("conv_id", "")
    if status == "pending":
        asks = registry.pending(conv_id=conv_id)
    elif status == "all":
        asks = registry.listing(conv_id=conv_id)
    else:
        return JSONResponse({"error": f"unknown status {status!r}; use pending or all"}, status_code=400)
    return JSONResponse({"asks": [a.public() for a in asks]})


@_authenticated
async def asks_get(request: Request, ask_id: str, username: str) -> JSONResponse:
    """GET /api/asks/{ask_id} — one ask's state."""
    from .asks import get_ask_registry

    ask = get_ask_registry().get(ask_id)
    if ask is None:
        return JSONResponse({"error": "unknown_ask"}, status_code=404)
    return JSONResponse(ask.public())


# -- Auth routes -------------------------------------------------------------


class LoginRequest(BaseModel):
    token: str


class LoginResponse(BaseModel):
    username: str


class LogoutResponse(BaseModel):
    ok: bool


async def auth_login(request: Request) -> JSONResponse:
    """Validate a one-time login token, then set the session cookie."""
    from .web.auth import validate_token

    config = request.app.state.config
    body = await request.json()
    token = body.get("token", "")
    username = validate_token(config, token)
    if not username:
        return JSONResponse({"error": "invalid token"}, status_code=401)
    response = JSONResponse({"username": username})
    response.set_cookie(
        "decafclaw_session",
        token,
        httponly=True,
        samesite="lax",
        max_age=30 * 24 * 3600,
    )
    return response


async def auth_logout(request: Request) -> JSONResponse:
    """Clear the session cookie."""
    response = JSONResponse({"ok": True})
    response.delete_cookie("decafclaw_session")
    return response


class UserResponse(BaseModel):
    username: str | None


@_authenticated
async def auth_me(request: Request, username: str) -> UserResponse:
    """Return the current authenticated user."""
    return UserResponse(username=username)


# -- Notification routes ------------------------------------------------------
# The notifications resource's models, handlers, and router live in
# web/notification_routes.py; create_app aggregates its routes.


# -- Workspace routes ---------------------------------------------------------
# The workspace resource's models, handlers, and router live in
# web/workspace_routes.py; create_app aggregates its routes. The autocomplete
# route below is a separate resource that shares this area of the file.


# Autocomplete caps: one per source so a noisy vault or MCP server cannot crowd
# out the other sources, and one total to bound the response.
_MAX_AUTOCOMPLETE_PER_SOURCE = 20
_MAX_AUTOCOMPLETE_RESULTS = 50


@_authenticated
async def autocomplete(request: Request, username: str) -> JSONResponse:
    """Return autocomplete suggestions for files, MCP resources, and vault pages."""
    query = request.query_params.get("q", "").strip()
    if query.startswith("@"):
        query = query[1:]

    results = []

    # 1. Search Vault Pages
    config = request.app.state.config
    vault_root = config.vault_root
    if vault_root.is_dir():
        try:
            vault_resolved = vault_root.resolve()

            def _find_vault_pages():
                matches = []
                visited_dirs = set()

                for dirpath, dirnames, filenames in os.walk(vault_root, followlinks=True):
                    try:
                        resolved_dir = Path(dirpath).resolve()
                        if resolved_dir in visited_dirs:
                            dirnames[:] = []
                            continue
                        visited_dirs.add(resolved_dir)
                    except Exception as exc:
                        log.debug("Autocomplete vault search skipped unresolvable dir %s: %s", dirpath, exc)
                        dirnames[:] = []
                        continue

                    dirnames[:] = [d for d in dirnames if not d.startswith(".")]

                    for fname in filenames:
                        if fname.startswith(".") or not fname.endswith(".md"):
                            continue
                        fpath = Path(dirpath) / fname
                        try:
                            f_resolved = resolve_contained(vault_resolved, fpath.resolve(), label="vault")
                            if not f_resolved.is_file():
                                continue
                            rel = f_resolved.relative_to(vault_resolved)
                            if any(part.startswith(".") for part in rel.parts):
                                continue
                            page_name = rel.with_suffix("").as_posix()
                            if not query or query.lower() in page_name.lower():
                                matches.append(
                                    {
                                        "type": "vault",
                                        "id": page_name,
                                        "label": page_name,
                                        "description": "Vault Page",
                                    }
                                )
                        except (OSError, ValueError):
                            continue

                matches.sort(key=lambda x: x["label"].lower())
                return matches[:_MAX_AUTOCOMPLETE_PER_SOURCE]

            vault_matches = await asyncio.to_thread(_find_vault_pages)
            results.extend(vault_matches)
        except Exception as e:
            log.warning("Autocomplete vault page search failed: %s", e)

    # 2. Search MCP Resources
    from .mcp_client import get_registry

    registry = get_registry()
    if registry:
        try:
            mcp_resources = registry.get_resources()
            mcp_matches = []
            for server_name, res in mcp_resources:
                uri = str(getattr(res, "uri", ""))
                name = str(getattr(res, "name", uri))
                desc = str(getattr(res, "description", ""))
                mcp_id = f"{server_name}/{name}"
                if not query or any(query.lower() in val.lower() for val in [server_name, name, uri]):
                    mcp_matches.append(
                        {
                            "type": "mcp",
                            "id": mcp_id,
                            "label": f"mcp/{server_name}/{name}",
                            "description": desc or f"MCP Resource: {uri}",
                        }
                    )
            mcp_matches.sort(key=lambda x: x["label"].lower())
            results.extend(mcp_matches[:_MAX_AUTOCOMPLETE_PER_SOURCE])
        except Exception as e:
            log.warning("Autocomplete MCP search failed: %s", e)

    # 3. Search Workspace Files (via cached index)
    workspace_root = config.workspace_path
    if workspace_root.is_dir():
        try:
            from .workspace_index import get_workspace_files

            # Get files from cache (instant, triggers background refresh if stale)
            all_files = await get_workspace_files(config)

            # Filter and format matches
            matches = []
            for rel_str in all_files:
                if len(matches) >= _MAX_AUTOCOMPLETE_PER_SOURCE:
                    break
                if not query or query.lower() in rel_str.lower():
                    matches.append(
                        {
                            "type": "file",
                            "id": rel_str,
                            "label": rel_str,
                            "description": "Workspace File",
                        }
                    )

            results.extend(matches)
        except Exception as e:
            log.warning("Autocomplete workspace search failed: %s", e)

    return JSONResponse({"results": results[:_MAX_AUTOCOMPLETE_RESULTS]})


# -- Bookmark routes ------------------------------------------------------------


@_authenticated
async def bookmarks_list(request: Request, username: str) -> JSONResponse:
    """GET /api/bookmarks — the agent's current bookmarks."""
    config = request.app.state.config
    data = await BookmarkStore(config).list()
    return JSONResponse(data)


@_authenticated
async def bookmarks_add(request: Request, username: str) -> JSONResponse:
    """POST /api/bookmarks — add (or update) a bookmark.

    Body: ``{"target": "files"|"vault", "path": str, "label"?: str,
    "kind": "file"|"dir"|"page"|"folder"}``. Returns the updated payload.
    """
    config = request.app.state.config
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    target = body.get("target")
    path = body.get("path")
    label = body.get("label")
    kind = body.get("kind")
    # `target` may arrive as a JSON array/object (malformed); an unhashable
    # value would blow up the dict membership test below with a TypeError, so
    # check the type before comparing.
    if not isinstance(target, str) or target not in KINDS_BY_TARGET:
        return JSONResponse({"error": "target must be 'files' or 'vault'"}, status_code=400)
    if not isinstance(path, str):
        return JSONResponse({"error": "path is required"}, status_code=400)
    err = validate_bookmark_path(path)
    if err:
        return JSONResponse({"error": err}, status_code=400)
    if not isinstance(kind, str) or kind not in KINDS_BY_TARGET[target]:
        return JSONResponse(
            {"error": f"kind must be one of {list(KINDS_BY_TARGET[target])} for target '{target}'"},
            status_code=400,
        )
    if label is not None and not isinstance(label, str):
        return JSONResponse({"error": "label must be a string"}, status_code=400)
    data = await BookmarkStore(config).add(target, path, kind, label)
    return JSONResponse(data)


@_authenticated
async def bookmarks_delete(request: Request, username: str) -> JSONResponse:
    """DELETE /api/bookmarks?target=...&path=... — remove a bookmark.

    ``target`` and ``path`` come from the query string; a JSON body with
    the same keys is accepted as a fallback. Returns the updated payload;
    404 when the bookmark is not present.
    """
    config = request.app.state.config
    target = request.query_params.get("target")
    path = request.query_params.get("path")
    if target is None or path is None:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = None
        if isinstance(body, dict):
            target = body.get("target") if target is None else target
            path = body.get("path") if path is None else path
    # Same as POST: a malformed (array/object) `target` from the query-string
    # fallback body must be a 400, not an unhandled TypeError from the
    # unhashable-key dict lookup below.
    if not isinstance(target, str) or target not in KINDS_BY_TARGET:
        return JSONResponse({"error": "target must be 'files' or 'vault'"}, status_code=400)
    if not isinstance(path, str) or not path:
        return JSONResponse({"error": "path query parameter is required"}, status_code=400)
    data = await BookmarkStore(config).remove(target, path)
    if data is None:
        return JSONResponse({"error": "bookmark not found"}, status_code=404)
    return JSONResponse(data)


# -- Upload route -------------------------------------------------------------


@_authenticated
async def handle_upload(request: Request, username: str) -> JSONResponse:
    """Handle file upload for a conversation."""
    from .attachments import save_attachment
    from .web.conversations import ConversationIndex

    config = request.app.state.config
    conv_id = request.path_params["conv_id"]
    index = ConversationIndex(config)
    conv = index.get(conv_id)
    if not conv or conv.user_id != username:
        return JSONResponse({"error": "not found"}, status_code=404)
    # Early size check via Content-Length header
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > config.http.max_upload_bytes:
                return JSONResponse({"error": "file too large"}, status_code=413)
        except ValueError:
            return JSONResponse({"error": "invalid content-length"}, status_code=400)
    try:
        form = await request.form()
    except RuntimeError:
        return JSONResponse({"error": "multipart form parsing unavailable"}, status_code=400)
    except ValueError:
        return JSONResponse({"error": "invalid form data"}, status_code=400)
    upload = form.get("file")
    if upload is None or isinstance(upload, str):
        return JSONResponse({"error": "no file in request"}, status_code=400)
    data = await upload.read()
    if len(data) > config.http.max_upload_bytes:
        return JSONResponse({"error": "file too large"}, status_code=413)
    content_type = upload.content_type or "application/octet-stream"
    filename = upload.filename or "upload"
    result = save_attachment(config, conv_id, filename, data, content_type)
    return JSONResponse(result, status_code=201)


# The config-file resource's routes live in web/config_routes.py; create_app
# aggregates them.


# -- WebSocket adapter --------------------------------------------------------


async def ws_chat(websocket):
    """WebSocket entry point — defers to the gateway in `web/websocket.py`."""
    from .web.websocket import websocket_chat

    state = websocket.app.state
    await websocket_chat(
        websocket,
        state.config,
        state.event_bus,
        state.app_ctx,
        manager=state.manager,
        terminal_registry=state.terminal_registry,
    )


async def ws_browser(websocket):
    """WebSocket entry point for the browser extension sensory bridge (#2152).

    Defers to `browser_bridge.ws_browser_endpoint`, which authenticates the
    extension's token and serves its frame loop against the bridge published
    on ``app.state.browser_bridge``.
    """
    state = websocket.app.state
    await ws_browser_endpoint(websocket, state.config, state.browser_bridge)


# The terminal resource's route lives in web/terminal_routes.py; create_app
# aggregates it. Its gateway is the same `web/websocket.py` module as ws_chat.


# The models resource's routes live in web/models_routes.py; create_app
# aggregates them.


async def openapi_yaml(request: Request) -> Response:
    import yaml

    app = request.app
    return Response(content=yaml.dump(app.openapi(), sort_keys=False), media_type="application/x-yaml")


class RevalidatingStaticFiles(StaticFiles):
    """Static assets that every reload must revalidate (#1443).

    Starlette sends ``Last-Modified``/``ETag`` but no ``Cache-Control``.
    Browsers then apply heuristic freshness (10% of the file's age) and can
    keep running pre-fix JavaScript across ordinary reloads after a deploy,
    which made a merged web fix look unshipped. ``no-cache`` forbids reuse
    without revalidation; the conditional request still answers ``304`` when
    the file is unchanged.
    """

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["cache-control"] = "no-cache"
        return response


class ActionCorsMiddleware(CORSMiddleware):
    """CORS limited to the ``/actions/*`` notification callback routes (#1795).

    The ntfy desktop web client runs on a different origin than the callback
    server and ``fetch``es the Approve/Deny URLs from a browser document, so
    the browser requires CORS headers on those routes — including Chrome's
    Private Network Access probe (``Access-Control-Allow-Private-Network``)
    when a public page reaches a private tailnet address. The web UI is
    same-origin, so every other route passes through untouched.

    Origins are read live from ``config.http.allowed_origins`` (the config
    watcher mutates ``config`` in place, so updates apply without a restart).
    An empty allowlist — the default — emits no CORS headers at all, and
    requests from origins outside the allowlist pass through untouched, so
    both keep the pre-#1795 behavior.
    """

    def __init__(self, app, config) -> None:
        super().__init__(
            app,
            # Origins resolve through the live ``is_allowed_origin`` override;
            # the constructor list would be a stale snapshot.
            allow_origins=(),
            allow_methods=("POST", "OPTIONS"),
            # The safelisted browser headers (Accept, Accept-Language,
            # Content-Language, Content-Type) stay allowed; the ntfy action
            # buttons send no custom headers.
            allow_headers=(),
            allow_private_network=True,
        )
        self._config = config

    def is_allowed_origin(self, origin: str) -> bool:
        return origin in self._config.http.allowed_origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/actions/"):
            await self.app(scope, receive, send)
            return
        origin = Headers(scope=scope).get("origin")
        if origin is None or not self.is_allowed_origin(origin):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def create_app(config, event_bus, app_ctx=None, manager=None) -> FastAPI:
    """Wire up the FastAPI ASGI app — handlers live at module level
    and read deps off ``request.app.state`` (populated below).
    """

    routes: list[BaseRoute] = [
        APIRoute("/openapi.yaml", openapi_yaml, methods=["GET"], include_in_schema=False),
        APIRoute(
            "/health",
            health,
            methods=["GET"],
            responses={
                200: {"description": "Healthy"},
                503: {"description": "Degraded: one or more health sections failed"},
            },
        ),
        # Unauthenticated liveness canary beside /health: no work, so latency
        # measures event-loop availability alone. See the ping() docstring.
        APIRoute("/ping", ping, methods=["GET"], include_in_schema=False),
        APIRoute("/metrics", metrics_endpoint, methods=["GET"]),
        # One route per method keeps the generated operation IDs stable. A
        # shared route with both methods makes FastAPI emit duplicate IDs and
        # lets generation flip the suffix (#1884).
        APIRoute("/actions/confirm", handle_confirm, methods=["GET"], operation_id="confirm_action_get"),
        APIRoute("/actions/confirm", handle_confirm, methods=["POST"], operation_id="confirm_action_post"),
        APIRoute("/actions/cancel", handle_cancel, methods=["GET"], operation_id="cancel_action_get"),
        APIRoute("/actions/cancel", handle_cancel, methods=["POST"], operation_id="cancel_action_post"),
        # Asks (#2386). POST resolves; GET renders the page that would.
        # Same one-route-per-method shape for the same operation-ID reason.
        APIRoute("/actions/answer", handle_answer, methods=["GET"], operation_id="answer_action_get"),
        APIRoute("/actions/answer", handle_answer, methods=["POST"], operation_id="answer_action_post"),
        # Ask read API (#2406): the digest list and one ask's state.
        APIRoute("/api/asks", asks_list, methods=["GET"], operation_id="asks_list"),
        APIRoute("/api/asks/{ask_id}", asks_get, methods=["GET"], operation_id="asks_get"),
        APIRoute(
            "/api/auth/login",
            auth_login,
            methods=["POST"],
            response_model=LoginResponse,
            openapi_extra={
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {"schema": LoginRequest.model_json_schema()},
                    },
                }
            },
        ),
        APIRoute("/api/auth/logout", auth_logout, methods=["POST"], response_model=LogoutResponse),
        APIRoute("/api/auth/me", auth_me, methods=["GET"]),
        # The conversation resource's routes live in web/conversation_routes.py.
        # Its router registers them in their historical order — registration
        # order is part of the contract: the generated OpenAPI spec lists paths
        # in that order.
        *conversation_router.routes,
        # The notifications resource's routes live in web/notification_routes.py.
        # Its router registers them in their historical order — registration
        # order is part of the contract: the generated OpenAPI spec lists paths
        # in that order.
        *notification_router.routes,
        APIRoute(
            "/api/upload/{conv_id}",
            handle_upload,
            methods=["POST"],
            response_model=AttachmentResponse,
            status_code=201,
            openapi_extra={
                "parameters": [
                    {
                        "name": "conv_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "multipart/form-data": {
                            "schema": {
                                "type": "object",
                                "properties": {"file": {"type": "string", "format": "binary"}},
                                "required": ["file"],
                            }
                        }
                    },
                },
            },
        ),
        # The workspace resource's routes live in web/workspace_routes.py. Its
        # router registers them in historical order, but the autocomplete route
        # below is a separate resource that historically sat between them, so we
        # splice the router's routes around it. Registration order is part of
        # the contract: the generated OpenAPI spec lists paths in that order.
        *workspace_router.routes[:4],  # list, create, recent, search — literal paths first
        APIRoute(
            "/api/autocomplete",
            autocomplete,
            methods=["GET"],
            response_model=AutocompleteResponse,
            # Every browser caller supplies q, while the handler still
            # accepts a missing value for legacy clients.
            openapi_extra={
                "parameters": [
                    {
                        "name": "q",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ]
            },
        ),
        *workspace_router.routes[4:],  # read, serve, write, delete — catch-alls last
        # The config-file resource's routes live in web/config_routes.py. Its
        # router registers them in their historical order — registration order
        # is part of the contract: the generated OpenAPI spec lists paths in
        # that order.
        *config_router.routes,
        # The models resource's routes live in web/models_routes.py. Its router
        # registers them in historical order, but the host route below is a
        # separate resource that historically sat between /api/models and the
        # catalog routes, so we splice the router's routes around it.
        *models_router.routes[:1],  # /api/models — literal path first
        APIRoute("/api/host", host_metrics, methods=["GET"], response_model=HostMetricsResponse),
        *models_router.routes[1:],  # /api/models/catalog* — the catalog resource
        *calendar_router.routes,
        # The schedules resource's routes live in web/schedule_routes.py. Its
        # router registers them in their historical order — registration order
        # is part of the contract: the generated OpenAPI spec lists paths in
        # that order.
        *schedule_router.routes,
        # The vault resource's routes live in web/vault_routes.py. Its router is
        # spliced around the bookmarks routes to keep the app's final order
        # unchanged — registration order is part of the contract: the generated
        # OpenAPI spec lists paths in that order.
        *vault_router.routes[:10],  # /api/vault + /vault/{page} — the vault resource
        APIRoute("/api/bookmarks", bookmarks_list, methods=["GET"], response_model=BookmarksResponse),
        APIRoute(
            "/api/bookmarks",
            bookmarks_add,
            methods=["POST"],
            response_model=BookmarksResponse,
            openapi_extra={
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {"schema": BookmarkAddRequest.model_json_schema()},
                    },
                }
            },
        ),
        APIRoute(
            "/api/bookmarks",
            bookmarks_delete,
            methods=["DELETE"],
            response_model=BookmarksResponse,
            openapi_extra={
                "parameters": [
                    {
                        "name": "target",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string", "enum": ["files", "vault"]},
                    },
                    {"name": "path", "in": "query", "required": True, "schema": {"type": "string"}},
                ]
            },
        ),
        # Legacy /api/wiki/* aliases — vault handlers under the old name. They
        # registered after bookmarks historically, so they come from the tail of
        # the vault router.
        *vault_router.routes[10:],
        # The widget/canvas/sticky resource's routes live in web/widget_routes.py.
        # Its router registers them in their historical order — registration
        # order is part of the contract: the generated OpenAPI spec lists paths
        # in that order.
        *widget_router.routes,
        WebSocketRoute("/ws/chat", ws_chat),
        # The browser extension sensory bridge (#2152): the extension's
        # service worker connects here; browser_* tools query it.
        WebSocketRoute("/ws/browser", ws_browser),
        # The terminal resource's route lives in web/terminal_routes.py; its
        # router registers it in its historical position.
        *terminal_router.routes,
        # The asides resource's routes live in web/aside_routes.py (#2150).
        # Appended last so existing OpenAPI path order is undisturbed.
        *aside_router.routes,
        # The MCP server resource's routes live in web/mcp_routes.py (#2263).
        # Appended last so existing OpenAPI path order is undisturbed.
        *mcp_router.routes,
        # The Mise en Place resource's routes live in web/mise_routes.py (#2165).
        # Appended last so existing OpenAPI path order is undisturbed.
        *mise_router.routes,
        # The deploy-watch trigger's routes live in web/deploy_watch_routes.py (#2334).
        # Appended last so existing OpenAPI path order is undisturbed.
        *deploy_watch_router.routes,
        # The external triggers' webhook route lives in web/trigger_routes.py (#2734).
        # Appended last so existing OpenAPI path order is undisturbed.
        *trigger_router.routes,
        # The browser ambient-ember ingest route lives in web/browser_routes.py
        # (#2153), and the Linkding save route for the browser sidecar lives in
        # web/linkding_routes.py (#2154). Both appended last so existing
        # OpenAPI path order is undisturbed.
        *browser_router.routes,
        *linkding_router.routes,
        # The browser sidecar capture-verb routes live in web/browser_verb_routes.py
        # (#2155, #2783): the chip catalog and chip-trigger endpoints the framed
        # Web UI's verb-chip row consumes. Appended last so existing OpenAPI path
        # order is undisturbed.
        *browser_verb_router.routes,
    ]

    # Static file serving for web UI
    static_dir = Path(__file__).parent / "web" / "static"
    if static_dir.is_dir():

        async def serve_index(request: Request):
            return FileResponse(static_dir / "index.html", headers={"cache-control": "no-cache"})

        async def serve_favicon(request: Request):
            return FileResponse(static_dir / "icons" / "favicon.ico")

        routes.append(APIRoute("/", serve_index, methods=["GET"]))
        routes.append(APIRoute("/favicon.ico", serve_favicon, methods=["GET"], include_in_schema=False))
        routes.append(Mount("/static", RevalidatingStaticFiles(directory=str(static_dir)), name="static"))

    app = FastAPI(routes=routes)
    # CORS for the notification action callback routes (#1795): the ntfy web
    # client fetches /actions/* from a different origin. The middleware
    # scopes itself to /actions/ internally; the same-origin web UI is
    # untouched. Origins come from config.http.allowed_origins (default
    # empty = no CORS headers, today's behavior).
    app.add_middleware(ActionCorsMiddleware, config=config)
    # Module-level handlers read deps off ``request.app.state``. Closures
    # currently capture them via the enclosing scope; as handlers migrate
    # out of `create_app` they switch to the state-based lookup.
    app.state.config = config
    app.state.event_bus = event_bus
    app.state.manager = manager
    app.state.app_ctx = app_ctx
    # Sensory bridge for the browser companion extension (#2152). One bridge
    # per app, published module-wide so tool calls (which only receive a
    # Context) can find it; the /ws/browser route serves extension clients.
    browser_bridge = BrowserBridge()
    app.state.browser_bridge = browser_bridge
    set_browser_bridge(browser_bridge)
    from .terminals import TerminalRegistry

    app.state.terminal_registry = TerminalRegistry(config)
    # Read the commit once at startup: the health payload reports the code
    # this process started from, not whatever the checkout contains later.
    from .tools.health import read_commit_sha

    read_commit_sha()
    # Background vault reindex tasks, chained per vault-relative path.
    app.state.vault_index_tasks = {}

    # Wire terminal registry to manager if available
    if manager is not None:
        manager.terminal_registry = app.state.terminal_registry

    return app


_http_server = None  # uvicorn.Server instance, set by run_http_server
_http_app: FastAPI | None = None  # FastAPI app instance, set by run_http_server


async def run_http_server(config, event_bus, app_ctx=None, manager=None) -> None:
    """Start the HTTP server as an asyncio task."""
    global _http_server, _http_app
    import uvicorn

    app = create_app(config, event_bus, app_ctx=app_ctx, manager=manager)
    _http_app = app
    server_config = uvicorn.Config(
        app,
        host=config.http.host,
        port=config.http.port,
        log_level="info",
    )
    _http_server = uvicorn.Server(server_config)
    from .workspace_index import start_workspace_index_loop

    start_workspace_index_loop(config)
    # The host gauge strip polls this sampler. Started here, alongside the
    # other boot tasks, so its /proc/stat delta window covers the server's
    # whole life rather than being reset by each poll.
    from .host_metrics import get_sampler

    get_sampler().start()
    log.info(f"HTTP server starting on {config.http.host}:{config.http.port}")
    await _http_server.serve()


async def shutdown_http_server() -> None:
    """Gracefully shut down the HTTP server (avoids CancelledError tracebacks).

    Also kills any still-running terminal PTY sessions first — they're
    child processes of this server, not the OS session, and would
    otherwise be orphaned on restart/shutdown.
    """
    if _http_app is not None:
        reg = getattr(_http_app.state, "terminal_registry", None)
        if reg is not None:
            await reg.shutdown_all()
    from .host_metrics import get_sampler

    await get_sampler().stop()
    if _http_server is not None:
        _http_server.should_exit = True

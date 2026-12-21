"""Conversation resource routes — per-resource route module.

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

The conversation resource serves the web UI's sidebar and the per-conversation
views: listing (folders, archived, system, search), session grouping, lifecycle
(create, fork, archive, delete), history, side questions, context diagnostics,
export, and conversation folders. Message metadata lives in
:mod:`decafclaw.web.conversations`; the per-user folder index lives in
:mod:`decafclaw.web.conversation_folders`.
"""

import asyncio
import json
import logging
from typing import Any, Literal, NotRequired, TypedDict

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, JsonValue
from starlette.responses import JSONResponse, Response

from .http_auth import _authenticated

log = logging.getLogger(__name__)


def _validate_folder_param(folder_param: str) -> str | None:
    """Validate a folder query parameter. Returns error message or None.

    Empty input is OK (means "root"). Reject leading slashes and any
    segment that's empty or ``..``.
    """
    if not folder_param:
        return None
    if folder_param.startswith("/"):
        return "invalid folder path"
    segments = folder_param.split("/")
    if any(not seg or seg == ".." for seg in segments):
        return "invalid folder path"
    return None


# -- Conversation routes ------------------------------------------------------


class ConversationListingItem(BaseModel):
    conv_id: str
    title: str
    created_at: str
    updated_at: str
    status: str = "idle"
    #: Specialist profile name when the session was launched as a standalone
    #: workbench (#2301, #2339); "" for ordinary sessions. The sidebar badges
    #: specialist rows from this field.
    agent_profile: str = ""


class SystemConversationListingItem(BaseModel):
    conv_id: str
    title: str
    conv_type: str
    updated_at: str
    status: str = "idle"


class ConversationFolderEntry(BaseModel):
    name: str
    path: str


class VirtualConversationFolderEntry(ConversationFolderEntry):
    virtual: Literal[True]


class ConversationListingResponse(BaseModel):
    folder: str
    folders: list[ConversationFolderEntry | VirtualConversationFolderEntry]
    conversations: list[ConversationListingItem]


class SystemConversationListingResponse(BaseModel):
    folder: str
    folders: list[ConversationFolderEntry]
    conversations: list[SystemConversationListingItem]


class SessionConversationItem(BaseModel):
    """One conversation inside a session group — the parent or a subagent."""

    conv_id: str
    title: str
    kind: str = "parent"
    created_at: str = ""
    updated_at: str = ""
    status: str = "idle"
    #: Specialist profile name for a standalone workbench (#2301, #2339);
    #: "" for ordinary sessions.
    agent_profile: str = ""
    #: Latest tool-call name from the conversation's archive (#2574); the
    #: inline subagent tree shows it as the row's activity detail. "" for
    #: parents and for children that have not called a tool yet.
    last_tool: str = ""


class SessionEntry(BaseModel):
    """A session: one root conversation plus its delegated subagent children."""

    session_id: str
    title: str
    created_at: str = ""
    updated_at: str = ""
    status: str = "idle"
    conversations: list[SessionConversationItem] = []


class SessionListingResponse(BaseModel):
    folder: str
    sessions: list[SessionEntry]
    # Pinned sessions are global: their root may live in any folder, so they
    # are returned alongside (and excluded from) the folder-scoped list.
    pinned: list[SessionEntry] = Field(default_factory=list)


class SessionConversationsResponse(BaseModel):
    session_id: str
    conversations: list[SessionConversationItem]


class ConversationSearchMatch(BaseModel):
    conv_id: str
    title: str
    updated_at: str = ""
    snippet: str | None = None
    matched_role: str | None = None
    archived: bool = False


class ConversationSearchResponse(BaseModel):
    query: str
    matches: list[ConversationSearchMatch]


@_authenticated
async def list_conversations(
    request: Request, username: str, folder: str = ""
) -> ConversationListingResponse | JSONResponse:
    """List conversations and subfolders for a specific folder.

    Query params:
        folder — folder path (default: top-level)

    Returns ``{folder, folders, conversations}`` mirroring vault_list pattern.
    """
    from .conversation_folders import ConversationFolderIndex
    from .conversations import ConversationIndex

    config = request.app.state.config
    folder_param = folder.strip()
    err = _validate_folder_param(folder_param)
    if err:
        return JSONResponse({"error": err}, status_code=400)
    index = ConversationIndex(config)
    folder_index = ConversationFolderIndex(config, username)
    convs = index.list_for_user(username)
    assignments = await folder_index.get_all_assignments()
    filtered = [c for c in convs if assignments.get(c.conv_id, "") == folder_param]
    child_names = await folder_index.list_folders(folder_param)
    folders: list[dict] = [
        {"name": name, "path": f"{folder_param}/{name}" if folder_param else name} for name in child_names
    ]
    if not folder_param:
        folders.append({"name": "Archived", "path": "_archived", "virtual": True})
        folders.append({"name": "System", "path": "_system", "virtual": True})
    manager = getattr(request.app.state, "manager", None)
    conv_items = []
    for c in filtered:
        item = c.to_dict()
        item["status"] = manager.get_activity_status(c.conv_id) if manager else "idle"
        item["agent_profile"] = c.agent_profile
        conv_items.append(item)
    return ConversationListingResponse.model_validate(
        {
            "folder": folder_param,
            "folders": folders,
            "conversations": conv_items,
        }
    )


@_authenticated
async def list_archived_conversations(
    request: Request, username: str, folder: str = ""
) -> ConversationListingResponse | JSONResponse:
    """List archived conversations, optionally filtered by folder."""
    from .conversation_folders import ConversationFolderIndex
    from .conversations import ConversationIndex

    config = request.app.state.config
    folder_param = folder.strip()
    err = _validate_folder_param(folder_param)
    if err:
        return JSONResponse({"error": err}, status_code=400)
    index = ConversationIndex(config)
    folder_index = ConversationFolderIndex(config, username)
    convs = index.list_for_user(username, include_archived=True)
    archived = [c for c in convs if c.archived]
    assignments = await folder_index.get_all_assignments()
    filtered = [c for c in archived if assignments.get(c.conv_id, "") == folder_param]
    # Derive child folders from archived conversation assignments — extract
    # immediate child segment of nested folder paths.
    prefix = f"{folder_param}/" if folder_param else ""
    child_names = set()
    for c in archived:
        folder = assignments.get(c.conv_id, "")
        if not folder:
            continue
        if folder_param == "":
            child_names.add(folder.split("/")[0])
        elif folder.startswith(prefix):
            rest = folder[len(prefix) :]
            if rest:
                child_names.add(rest.split("/")[0])
    folders = [
        {"name": name, "path": f"{folder_param}/{name}" if folder_param else name} for name in sorted(child_names)
    ]
    manager = getattr(request.app.state, "manager", None)
    conv_items = []
    for c in filtered:
        item = c.to_dict()
        item["status"] = manager.get_activity_status(c.conv_id) if manager else "idle"
        item["agent_profile"] = c.agent_profile
        conv_items.append(item)
    return ConversationListingResponse.model_validate(
        {
            "folder": folder_param,
            "folders": folders,
            "conversations": conv_items,
        }
    )


@_authenticated
async def list_system_conversations(
    request: Request, username: str, folder: str = ""
) -> SystemConversationListingResponse | JSONResponse:
    """List system conversations, grouped by type sub-folders."""
    from .conversations import list_system_conversations as list_sys

    config = request.app.state.config
    folder_param = folder.strip()
    all_sys = list_sys(config, username=username)
    if not folder_param:
        folders = [
            {"name": "Schedule", "path": "schedule"},
            {"name": "Delegated", "path": "delegated"},
        ]
        return SystemConversationListingResponse.model_validate(
            {
                "folder": "",
                "folders": folders,
                "conversations": [],
            }
        )
    valid_types = {"schedule", "delegated"}
    if folder_param not in valid_types:
        return JSONResponse({"error": "invalid system folder"}, status_code=400)
    manager = getattr(request.app.state, "manager", None)
    filtered = [
        dict(c, status=manager.get_activity_status(c["conv_id"]) if manager else "idle")
        for c in all_sys
        if c.get("conv_type") == folder_param
    ]
    return SystemConversationListingResponse.model_validate(
        {
            "folder": folder_param,
            "folders": [],
            "conversations": filtered,
        }
    )


@_authenticated
async def search_conversations(
    request: Request,
    username: str,
    q: str = "",
    limit: int = 20,
    include_archived: bool = True,
) -> ConversationSearchResponse | JSONResponse:
    """Search the user's sessions by title and message content (#1451).

    Query params:
        q — search phrase; empty returns no matches
        limit — maximum results (clamped by the search helper)
        include_archived — include archived sessions (default true, so old
            threads remain findable from the UI)
    """
    from .conversation_search import search_sessions

    config = request.app.state.config
    hits = await asyncio.to_thread(
        search_sessions,
        config,
        username,
        q,
        limit=limit,
        include_archived=include_archived,
    )
    return ConversationSearchResponse.model_validate(
        {
            "query": q,
            "matches": [
                {
                    "conv_id": hit.meta.conv_id,
                    "title": hit.meta.title,
                    "updated_at": hit.meta.updated_at,
                    "snippet": hit.snippet,
                    "matched_role": hit.matched_role,
                    "archived": hit.meta.archived,
                }
                for hit in hits
            ],
        }
    )


def _last_tool_name(config, conv_id: str) -> str:
    """Name of the latest tool call in a conversation's archive ('' when none).

    Scans the archive newest-first for the most recent assistant tool call
    (#2574 — the inline subagent tree's "latest tool" column). Callers run
    this off the event loop: it parses a JSONL file per child.
    """
    from ..archive import read_archive

    for message in reversed(read_archive(config, conv_id)):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for tool_call in reversed(message.get("tool_calls") or []):
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function")
            if isinstance(function, dict):
                name = str(function.get("name") or "")
                if name:
                    return name
    return ""


def _annotate_last_tools(config, sessions: list[dict]) -> None:
    """Add ``last_tool`` to each subagent session item in place (#2574).

    Parents and non-child items keep the model's "" default. Synchronous
    archive reads — call via ``asyncio.to_thread`` (#2251).
    """
    for session in sessions:
        for item in session.get("conversations") or []:
            if item.get("kind") == "subagent":
                item["last_tool"] = _last_tool_name(config, item["conv_id"])


@_authenticated
async def list_sessions(request: Request, username: str, folder: str = "") -> SessionListingResponse | JSONResponse:
    """List sessions (root conversation + delegated subagents) for the sidebar hierarchy.

    Query params:
        folder — optional folder path (default: top-level). Sessions whose
            root conversation is assigned to the folder are returned.

    Returns ``{folder, sessions}`` where each session carries its root
    conversation metadata plus the nested subagent conversations.

    Subagent children are discovered from the archive layer — they have no
    ConversationIndex entries (see ``discover_child_convs``). A session's
    ``status`` reflects its root conversation only; children carry per-item
    status.
    """
    from .conversation_folders import ConversationFolderIndex
    from .conversations import (
        ConversationIndex,
        discover_child_convs,
        group_conversations_into_sessions,
        parent_conv_id_of,
    )

    config = request.app.state.config
    folder_param = folder.strip()
    err = _validate_folder_param(folder_param)
    if err:
        return JSONResponse({"error": err}, status_code=400)
    index = ConversationIndex(config)
    folder_index = ConversationFolderIndex(config, username)
    convs = index.list_for_user(username)
    # Off the loop (#2251): the discovery walk stats every archive file on
    # disk — running it inline stalled the whole server (the /ping canary
    # went deaf) while the sidebar loaded.
    convs = convs + await asyncio.to_thread(discover_child_convs, config, index, username)
    assignments = await folder_index.get_all_assignments()
    pinned_ids = await folder_index.list_pinned()
    manager = getattr(request.app.state, "manager", None)

    # Pinned sessions are global: build them from every active conversation,
    # regardless of the folder being listed, and in pin order. A pinned id
    # whose root was archived or deleted simply drops out of the hierarchy.
    all_sessions = group_conversations_into_sessions(convs, manager)
    sessions_by_id = {session["session_id"]: session for session in all_sessions}
    pinned_sessions = [sessions_by_id[conv_id] for conv_id in pinned_ids if conv_id in sessions_by_id]
    pinned_roots = {session["session_id"] for session in pinned_sessions}

    def _in_folder(c) -> bool:
        # A session's folder is its root's assignment — children have no
        # folder assignments of their own and ride with their root. Applied
        # at every level: top-level ("") shows sessions whose root has no
        # folder, mirroring the flat listing.
        parent_id = parent_conv_id_of(c.conv_id)
        if parent_id is None:
            return assignments.get(c.conv_id, "") == folder_param
        return assignments.get(parent_id, "") == folder_param

    # Pinned sessions render in their own section, so leave them out of the
    # folder-scoped list to avoid duplicate rows.
    convs = [c for c in convs if _in_folder(c) and (parent_conv_id_of(c.conv_id) or c.conv_id) not in pinned_roots]
    sessions = group_conversations_into_sessions(convs, manager)
    # Off the loop (#2251): latest-tool derivation parses each child's
    # archive JSONL (#2574). Pinned sessions share the dicts built above, so
    # annotating the folder-scoped list plus the pinned list covers both.
    await asyncio.to_thread(_annotate_last_tools, config, [*sessions, *pinned_sessions])
    return SessionListingResponse.model_validate(
        {
            "folder": folder_param,
            "sessions": sessions,
            "pinned": pinned_sessions,
        }
    )


@_authenticated
async def list_session_conversations(
    request: Request, username: str, session_id: str
) -> SessionConversationsResponse | JSONResponse:
    """List the conversations within one session.

    ``session_id`` may name a root conversation (optionally with delegated
    subagents) or one of its subagent conversation ids; both resolve to the
    same session list — the root plus its subagent children. Children are
    discovered from the archive layer; they have no ConversationIndex
    entries (see ``discover_child_convs``).
    """
    from .conversations import (
        ConversationIndex,
        discover_child_convs,
        group_conversations_into_sessions,
        parent_conv_id_of,
    )

    config = request.app.state.config
    index = ConversationIndex(config)
    # A subagent conversation id resolves to its parent session.
    root_id = parent_conv_id_of(session_id) or session_id
    root = index.get(root_id)
    if root is None or root.user_id != username:
        return JSONResponse({"error": "not found"}, status_code=404)
    manager = getattr(request.app.state, "manager", None)
    # Off the loop (#2251): same archive-layer walk as ``list_sessions`` —
    # inline it would stall the event loop for the duration of the scan.
    children = await asyncio.to_thread(discover_child_convs, config, index, username)
    members = [root] + [c for c in children if c.conv_id != root_id and parent_conv_id_of(c.conv_id) == root_id]
    sessions = group_conversations_into_sessions(members, manager)
    conversations = sessions[0]["conversations"] if sessions else []
    # Off the loop (#2251): same latest-tool derivation as ``list_sessions``.
    await asyncio.to_thread(_annotate_last_tools, config, sessions)
    return SessionConversationsResponse.model_validate({"session_id": root_id, "conversations": conversations})


class SessionPinResponse(BaseModel):
    ok: Literal[True]
    pinned: bool


@_authenticated
async def pin_session(request: Request, username: str, session_id: str) -> SessionPinResponse | JSONResponse:
    """Pin a session to the top of the sidebar. ``session_id`` may name a
    subagent conversation; it resolves to its root session."""
    from .conversation_folders import ConversationFolderIndex
    from .conversations import ConversationIndex, parent_conv_id_of

    config = request.app.state.config
    root_id = parent_conv_id_of(session_id) or session_id
    conv = ConversationIndex(config).get(root_id)
    if conv is None or conv.user_id != username:
        return JSONResponse({"error": "not found"}, status_code=404)
    await ConversationFolderIndex(config, username).pin(root_id)
    return SessionPinResponse(ok=True, pinned=True)


@_authenticated
async def unpin_session(request: Request, username: str, session_id: str) -> SessionPinResponse | JSONResponse:
    """Remove a session from the pinned section. Idempotent when not pinned."""
    from .conversation_folders import ConversationFolderIndex
    from .conversations import ConversationIndex, parent_conv_id_of

    config = request.app.state.config
    root_id = parent_conv_id_of(session_id) or session_id
    conv = ConversationIndex(config).get(root_id)
    if conv is None or conv.user_id != username:
        return JSONResponse({"error": "not found"}, status_code=404)
    await ConversationFolderIndex(config, username).unpin(root_id)
    return SessionPinResponse(ok=True, pinned=False)


# Schema-only input: the handler retains legacy JSON parsing and coercions.
class ConversationCreateRequest(BaseModel):
    title: str = ""
    model: str = ""
    folder: str = ""
    effort: str = ""
    #: Specialist profile name (``agents/<name>.md``, ``mode: session|all``)
    #: the new session boots pinned to (#2339); "" for an ordinary session.
    agent: str = ""
    #: Temporary chat (#2739): the conversation lives in process memory
    #: only — no archive, no index entry, no mining/vault trace. Cleaned
    #: up on close, after ``ephemeral.ttl_sec`` of idleness, or on restart.
    ephemeral: bool = False


class ConversationCreateResponse(TypedDict):
    conv_id: str
    title: str
    created_at: str
    updated_at: str
    folder: NotRequired[str]
    model: NotRequired[str]
    agent_profile: NotRequired[str]
    ephemeral: NotRequired[bool]


class AgentProfileEntry(BaseModel):
    """One specialist profile eligible for standalone sessions (#2339)."""

    name: str
    description: str
    #: The profile's preferred model, as declared ("" when it declares none);
    #: an ordered list joins with ", ".
    model: str = ""
    has_initial_prompt: bool = False
    #: Discovery trust tier: workspace | admin | bundled | extra.
    trust_tier: str = ""
    #: ``skills.grants_capability()`` for the profile's placement — False for
    #: agent-writable workspace profiles, whose capability fields discovery
    #: stripped.
    capability_granted: bool = False


class AgentsResponse(BaseModel):
    agents: list[AgentProfileEntry]


@_authenticated
async def list_agents(request: Request, username: str) -> AgentsResponse:
    """GET /api/agents — specialist profiles that can back standalone
    sessions (#2339).

    Profiles whose ``mode`` is ``session`` or ``all``; ``subagent``-only
    profiles are omitted (they are reachable through ``delegate_task``
    instead). Sorted by name for a stable sidebar launcher.
    """
    from ..agents import discover_agents
    from ..skills import grants_capability

    config = request.app.state.config
    entries = [
        AgentProfileEntry(
            name=p.name,
            description=p.description,
            model=", ".join(p.model_preferences()),
            has_initial_prompt=bool(p.initial_prompt.strip()),
            trust_tier=p.trust_tier,
            capability_granted=grants_capability(p),  # type: ignore[arg-type]
        )
        for p in discover_agents(config)
        if p.mode in ("session", "all")
    ]
    entries.sort(key=lambda e: e.name)
    return AgentsResponse(agents=entries)


class ConversationForkRequest(BaseModel):
    # One of these anchors the fork. The web UI sends the timestamp because
    # rendered rows are merged and do not map 1:1 onto raw archive lines.
    message_index: int | None = None
    message_timestamp: str = ""


class ConversationForkResponse(TypedDict):
    conv_id: str
    title: str
    created_at: str
    updated_at: str
    folder: NotRequired[str]
    model: NotRequired[str]


class ConversationLifecycleResponse(BaseModel):
    ok: Literal[True]


@_authenticated
async def create_conversation(request: Request, username: str) -> JSONResponse:
    """Create a new conversation, optionally in a folder with a model.

    ``agent`` names a discovered specialist profile (``agents/<name>.md``
    with ``mode: session`` or ``all``): the session boots pinned to that
    profile through the same sidecar/skill-pinning helper
    ``session_create(agent=...)`` uses (#2301, #2339). Unknown profiles are
    404; ``subagent``-only profiles are 400 — those belong to
    ``delegate_task(agent=...)``.
    """
    config = request.app.state.config
    body = await request.json()
    folder = str(body.get("folder", "")).strip()
    model_name = str(body.get("model", body.get("effort", ""))).strip()
    from ..model_catalog import picker_models

    if model_name and model_name not in config.model_configs and model_name not in picker_models(config):
        return JSONResponse({"error": f"Unknown model: {model_name}"}, status_code=400)

    # Specialist validation before anything is created, so a rejected
    # profile never leaves an orphan session (session_create's rule).
    agent_name = str(body.get("agent", "")).strip()
    profile = None
    if agent_name:
        from ..agents import load_agent_profile

        profile = load_agent_profile(config, agent_name)
        if profile is None:
            return JSONResponse({"error": f"Unknown agent profile: {agent_name}"}, status_code=404)
        if profile.mode == "subagent":
            return JSONResponse(
                {
                    "error": (
                        f"Agent profile '{profile.name}' is subagent-only (mode: subagent) and "
                        "cannot back a standalone session; use delegate_task(agent=...) to consult it."
                    )
                },
                status_code=400,
            )

    if folder:
        from .conversation_folders import ConversationFolderIndex

        folder_index = ConversationFolderIndex(config, username)
        if not await folder_index.folder_exists(folder):
            return JSONResponse({"error": "Folder does not exist"}, status_code=400)

    # Temporary chat (#2739): register in the process-lifetime registry and
    # skip every persisted path — no index entry, no folder assignment, no
    # specialist binding sidecar, no model archive row.
    if bool(body.get("ephemeral", False)):
        if agent_name:
            return JSONResponse(
                {"error": "Temporary chats cannot use specialist profiles; their binding persists to disk."},
                status_code=400,
            )
        if folder:
            return JSONResponse(
                {"error": "Temporary chats cannot live in folders; they leave no index entry to organize."},
                status_code=400,
            )
        from .. import ephemeral
        from ..ephemeral import mint_conv_id

        conv_id = mint_conv_id(username)
        manager = getattr(request.app.state, "manager", None)
        if manager is not None:
            entry = manager.create_ephemeral_conversation(conv_id, username, title=str(body.get("title", "")))
            if model_name:
                # The model row would normally be archived; ephemeral chats
                # keep the choice in persisted state instead.
                manager.set_flag(conv_id, "active_model", model_name)
        else:
            entry = ephemeral.mark_ephemeral(conv_id, username, title=str(body.get("title", "")))
        result = {
            "conv_id": conv_id,
            "title": entry.title or "Temporary chat",
            "created_at": entry.created_at,
            "updated_at": entry.created_at,
            "ephemeral": True,
        }
        if model_name:
            result["model"] = model_name
        return JSONResponse(result, status_code=201)

    from .conversations import ConversationIndex

    index = ConversationIndex(config)
    conv = index.create(username, title=body.get("title", ""), agent_profile=profile.name if profile else "")
    if folder:
        await folder_index.set_folder(conv.conv_id, folder)
    if profile is not None:
        # Persist the specialist identity BEFORE the first turn, via the
        # same #2301 helper session_create uses: binding sidecar, pinned
        # skills' state, and the resolved model's archive row.
        from ..tools.session_tools import _persist_specialist_binding

        manager = getattr(request.app.state, "manager", None)
        _persist_specialist_binding(
            config,
            conv.conv_id,
            profile,
            active_model=model_name,
            manager=manager,
        )
    if model_name:
        from ..archive import append_message

        append_message(config, conv.conv_id, {"role": "model", "content": model_name})
    result = conv.to_dict()
    if folder:
        result["folder"] = folder
    if model_name:
        result["model"] = model_name
    if profile is not None:
        result["agent_profile"] = profile.name
    return JSONResponse(result, status_code=201)


@_authenticated
async def get_home_conversation(request: Request, username: str) -> JSONResponse:
    """GET /api/conversations/home — get or lazily create the user's Home/Lobby conversation."""
    config = request.app.state.config
    from .conversations import ConversationIndex

    index = ConversationIndex(config)
    home_conv = index.get_or_create_home(username)
    return JSONResponse(home_conv.to_dict())


@_authenticated
async def fork_conversation(request: Request, username: str, id: str) -> JSONResponse:
    """Fork a conversation up to one message (#1581).

    Body: ``{"message_index": N}`` (raw archive index, inclusive) or
    ``{"message_timestamp": "..."}``. The slice ends at the nearest complete
    turn boundary at or before the anchor. The new conversation inherits the
    source's folder and current model, and the source is left untouched.
    """
    config = request.app.state.config
    from . import conversation_fork
    from .conversation_folders import ConversationFolderIndex
    from .conversations import ConversationIndex, can_read_conversation

    index = ConversationIndex(config)
    if not can_read_conversation(config, index, id, username):
        return JSONResponse({"error": "not found"}, status_code=404)
    from .. import ephemeral

    if ephemeral.is_ephemeral(id):
        # A fork seeds a persisted conversation from an archive slice; an
        # ephemeral chat has no archive to seed from (#2739).
        return JSONResponse(
            {"error": "Temporary chats cannot be forked; their history is not persisted."},
            status_code=409,
        )
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid json body"}, status_code=400)
    message_index = body.get("message_index")
    if message_index is not None and (isinstance(message_index, bool) or not isinstance(message_index, int)):
        return JSONResponse({"error": "message_index must be an integer"}, status_code=400)
    message_timestamp = body.get("message_timestamp", "")
    if not isinstance(message_timestamp, str):
        return JSONResponse({"error": "message_timestamp must be a string"}, status_code=400)
    tool_call_id = body.get("tool_call_id", "")
    if not isinstance(tool_call_id, str):
        return JSONResponse({"error": "tool_call_id must be a string"}, status_code=400)
    template = body.get("template", "")
    if not isinstance(template, str):
        return JSONResponse({"error": "template must be a string"}, status_code=400)
    instruction = body.get("instruction", "")
    if not isinstance(instruction, str):
        return JSONResponse({"error": "instruction must be a string"}, status_code=400)
    if message_index is None and not message_timestamp and not tool_call_id:
        return JSONResponse({"error": "message_index, message_timestamp, or tool_call_id is required"}, status_code=400)
    if template == "dissect" and not instruction:
        instruction = conversation_fork.DISSECT_INSTRUCTION
    folder_index = ConversationFolderIndex(config, username)
    source_folder = await folder_index.get_folder(id)
    try:
        conv, model = conversation_fork.fork_conversation(
            config,
            index,
            username,
            id,
            message_index=message_index,
            message_timestamp=message_timestamp,
            instruction=instruction,
            tool_call_id=tool_call_id,
            template=template,
        )
    except conversation_fork.ForkError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if source_folder and await folder_index.folder_exists(source_folder):
        await folder_index.set_folder(conv.conv_id, source_folder)
    result = conv.to_dict()
    result["folder"] = source_folder
    if model:
        result["model"] = model
    return JSONResponse(result, status_code=201)


@_authenticated
async def get_conversation(request: Request, username: str) -> JSONResponse:
    """Get conversation metadata."""
    from .. import ephemeral
    from .conversations import ConversationMeta, ConversationIndex

    config = request.app.state.config
    conv_id = request.path_params["id"]
    index = ConversationIndex(config)
    conv = index.get(conv_id)
    if conv is None and ephemeral.is_ephemeral(conv_id):
        entry = ephemeral.entry_of(conv_id)
        if entry is not None and entry.user_id == username:
            conv = ConversationMeta(
                conv_id=entry.conv_id,
                user_id=entry.user_id,
                title=entry.title or "Temporary chat",
                created_at=entry.created_at,
                updated_at=entry.created_at,
            )
    if not conv or conv.user_id != username:
        return JSONResponse({"error": "not found"}, status_code=404)
    result = conv.to_dict()
    if ephemeral.is_ephemeral(conv_id):
        result["ephemeral"] = True
    return JSONResponse(result)


class ConversationPatchRequest(BaseModel):
    title: str | None = None
    folder: str | None = None
    # Per-conversation auto-compaction threshold overrides (#1099). Applied
    # through ConversationManager.set_flag so they land in the conversation's
    # per-conversation persisted state and apply to subsequent turns.
    compaction_threshold: int | None = None
    compaction_threshold_ratio: float | None = None


class ConversationPatchResponse(TypedDict):
    conv_id: str
    title: str
    created_at: str
    updated_at: str
    folder: NotRequired[str]


@_authenticated
async def rename_conversation(request: Request, username: str, id: str) -> JSONResponse:
    """Rename and/or move a conversation to a different folder."""
    from .conversations import ConversationIndex

    config = request.app.state.config
    manager = request.app.state.manager
    conv_id = id
    body = await request.json()
    index = ConversationIndex(config)
    conv = index.get(conv_id)
    if not conv or conv.user_id != username:
        return JSONResponse({"error": "not found"}, status_code=404)
    folder = body.get("folder")
    if folder is not None:
        folder = str(folder).strip()
        from .conversation_folders import ConversationFolderIndex

        folder_index = ConversationFolderIndex(config, username)
        if folder != "":
            if not await folder_index.folder_exists(folder):
                return JSONResponse({"error": "Folder does not exist"}, status_code=400)
    title = body.get("title")
    if title is not None:
        updated = index.rename(conv_id, title, manual=True)
        if not updated:
            return JSONResponse({"error": "not found"}, status_code=404)
        conv = updated
    if folder is not None:
        ok, err = await folder_index.set_folder(conv_id, folder)
        if not ok:
            return JSONResponse({"error": err}, status_code=400)
    # #1099 — per-conversation compaction threshold overrides. Accepted as
    # optional fields on PATCH /api/conversations/{id}; applied through the
    # manager so they persist in the conversation's per-conversation state.
    # Key-presence based (not value-based) so an explicit JSON null clears an
    # override — the context inspector reset control sends nulls while absent
    # keys leave the override untouched.
    if "compaction_threshold" in body:
        manager.set_flag(conv_id, "compaction_threshold", body.get("compaction_threshold"))
    if "compaction_threshold_ratio" in body:
        manager.set_flag(conv_id, "compaction_threshold_ratio", body.get("compaction_threshold_ratio"))
    result = conv.to_dict()
    if folder is not None:
        result["folder"] = folder
    return JSONResponse(result)


@_authenticated
async def get_conversation_history(request: Request, username: str) -> JSONResponse:
    """Load paginated conversation history."""
    from ..llm.history import without_provider_data
    from .conversations import ConversationIndex, can_read_conversation

    config = request.app.state.config
    conv_id = request.path_params["id"]
    index = ConversationIndex(config)
    if not can_read_conversation(config, index, conv_id, username):
        return JSONResponse({"error": "not found"}, status_code=404)
    limit = int(request.query_params.get("limit", "50"))
    before = request.query_params.get("before", "")
    manager = getattr(request.app.state, "manager", None)
    if manager is not None and manager.is_ephemeral(conv_id):
        # Temporary chats (#2739) have no archive: serve the in-memory
        # history the manager holds for the live conversation.
        state = manager.get_state(conv_id)
        all_messages = list(state.history) if state is not None else []
        if before:
            all_messages = [m for m in all_messages if m.get("timestamp", "") < before]
        has_more = len(all_messages) > limit
        messages = all_messages[-limit:] if has_more else all_messages
        return JSONResponse({"messages": without_provider_data(messages), "has_more": has_more})
    messages, has_more = index.load_history(conv_id, limit=limit, before=before)
    return JSONResponse({"messages": messages, "has_more": has_more})


class SideQuestionRequest(BaseModel):
    question: str
    side_history: list[dict[str, str]] | None = None
    model: str | None = None


class SideQuestionCancelResponse(BaseModel):
    ok: Literal[True]


@_authenticated
async def handle_side_question(request: Request, username: str, id: str) -> Response:
    """Stream an ephemeral explanation-only side question via SSE."""
    config = request.app.state.config
    manager = request.app.state.manager
    conv_id = id
    if not conv_id:
        return JSONResponse({"error": "missing conversation id"}, status_code=400)

    from .conversations import ConversationIndex, can_read_conversation

    index = ConversationIndex(config)
    if not can_read_conversation(config, index, conv_id, username):
        return JSONResponse({"error": "not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)

    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid json body"}, status_code=400)

    try:
        req_data = SideQuestionRequest(**body)
    except Exception as exc:
        return JSONResponse({"error": f"invalid request payload: {exc}"}, status_code=400)

    question = req_data.question.strip()
    if not question:
        return JSONResponse({"error": "question is required"}, status_code=400)

    side_history = req_data.side_history
    model_name = req_data.model
    if model_name and model_name not in config.model_configs:
        return JSONResponse({"error": f"Unknown model: {model_name}"}, status_code=400)

    if manager is None:
        return JSONResponse({"error": "manager not available"}, status_code=503)

    from sse_starlette.sse import EventSourceResponse

    async def event_generator():
        cancel_event = asyncio.Event()
        queue: asyncio.Queue[dict[str, str] | None] = asyncio.Queue()

        async def on_chunk(chunk_type: str, data: Any):
            if chunk_type == "text" and isinstance(data, str):
                await queue.put({"event": "chunk", "data": json.dumps({"type": "chunk", "text": data})})

        async def worker():
            try:
                result = await manager.run_side_question(
                    conv_id,
                    question,
                    side_history=side_history,
                    cancel_event=cancel_event,
                    on_chunk=on_chunk,
                    model_name=model_name,
                )
                full_text = result.get("content", "") if isinstance(result, dict) else str(result)
                await queue.put({"event": "done", "data": json.dumps({"type": "done", "text": full_text})})
            except asyncio.CancelledError:
                pass
            except Exception as e:
                log.exception("Side question error")
                await queue.put({"event": "error", "data": json.dumps({"type": "error", "error": str(e)})})
            finally:
                await queue.put(None)

        task = asyncio.create_task(worker())
        try:
            while True:
                if await request.is_disconnected():
                    cancel_event.set()
                    task.cancel()
                    break

                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.2)
                except asyncio.TimeoutError:
                    continue

                if item is None:
                    break
                yield item
        finally:
            cancel_event.set()
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

    return EventSourceResponse(event_generator())


@_authenticated
async def handle_cancel_side_question(request: Request, username: str, id: str) -> JSONResponse:
    """Cancel in-flight side questions for a conversation."""
    config = request.app.state.config
    manager = request.app.state.manager
    conv_id = id
    if not conv_id:
        return JSONResponse({"error": "missing conversation id"}, status_code=400)

    from .conversations import ConversationIndex, can_read_conversation

    index = ConversationIndex(config)
    if not can_read_conversation(config, index, conv_id, username):
        return JSONResponse({"error": "not found"}, status_code=404)

    if manager:
        manager.cancel_side_question(conv_id)
    return JSONResponse({"ok": True})


class SideQuestionSpawnRequest(BaseModel):
    question: str = ""
    answer: str = ""
    side_history: list[dict[str, str]] | None = None


class ConversationSpawnResponse(TypedDict):
    conv_id: str
    title: str
    created_at: str
    updated_at: str
    folder: NotRequired[str]


@_authenticated
async def handle_spawn_side_question(request: Request, username: str, id: str) -> JSONResponse:
    """Spawn a new top-level conversation seeded with a side-question thread (#2196, #2318).

    Body: ``{"side_history": [{"role": "user"|"assistant", "content": "..."}]}``
    seeds every exchange up to the clicked answer; the legacy
    ``{"question": "...", "answer": "..."}`` shape still works for direct API
    callers. The new conversation's archive receives a provenance system note
    citing the parent (``conv://<id>``, plus ``parent_conv_id`` metadata for
    the visible return link) and the seeded exchanges. Parent history is not
    copied; cross-conversation read tools cover any further context needs.
    The spawn inherits the parent's folder, like a fork.
    """
    config = request.app.state.config
    from . import conversation_spawn
    from .conversation_folders import ConversationFolderIndex
    from .conversations import ConversationIndex, can_read_conversation

    index = ConversationIndex(config)
    if not can_read_conversation(config, index, id, username):
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid json body"}, status_code=400)
    try:
        req_data = SideQuestionSpawnRequest(**body)
    except Exception as exc:
        return JSONResponse({"error": f"invalid request payload: {exc}"}, status_code=400)
    question = req_data.question.strip()
    side_history = conversation_spawn.usable_side_entries(req_data.side_history)
    if not question and not side_history:
        return JSONResponse({"error": "question is required"}, status_code=400)

    conv = conversation_spawn.spawn_side_question_conversation(
        config,
        index,
        username,
        id,
        question=question,
        answer=req_data.answer.strip(),
        side_history=side_history,
    )
    folder_index = ConversationFolderIndex(config, username)
    source_folder = await folder_index.get_folder(id)
    if source_folder and await folder_index.folder_exists(source_folder):
        await folder_index.set_folder(conv.conv_id, source_folder)
    result = conv.to_dict()
    if source_folder:
        result["folder"] = source_folder
    return JSONResponse(result, status_code=201)


class ContextMatch(BaseModel):
    name: str
    score: float


class ContextSourceDetails(BaseModel):
    top_score: float | None = None
    min_score: float | None = None
    budget_source: str | None = None
    deferred_mode: bool | None = None
    matches: list[ContextMatch] | None = None
    input_tokens: list[str] | None = None


class ContextSource(BaseModel):
    source: str
    tokens_estimated: int | None = None
    items_included: int | None = None
    items_truncated: int | None = None
    details: ContextSourceDetails | None = None
    # Lifecycle slot and originating extension for hook-driven contributions
    # (#1509). Empty/None for sources that do not mount into a slot.
    slot: str | None = None
    extension: str | None = None


class ContextCandidate(BaseModel):
    file_path: str | None = None
    source_type: str | None = None
    composite_score: float | None = None
    tokens_estimated: int | None = None
    similarity: float | None = None
    recency: float | None = None
    importance: float | None = None
    linked_from: str | None = None


class ContextDiagnosticsResponse(BaseModel):
    sources: list[ContextSource] | None = None
    memory_candidates: list[ContextCandidate] | None = None
    total_tokens_estimated: int | None = None
    total_tokens_actual: int | None = None
    cached_prompt_tokens: int | None = None
    cache_hit_rate: float | None = None
    context_window_size: int | None = None
    compaction_threshold: int | None = None


class ContextRawResponse(BaseModel):
    model: str | None = None
    messages: list[dict[str, JsonValue]] | None = None
    tools: list[dict[str, JsonValue]] | None = None
    sources: list[ContextSource] | None = None


@_authenticated
async def get_context_diagnostics(request: Request, username: str, id: str) -> JSONResponse:
    """Return context composer diagnostics for a conversation."""
    from ..context_sidecars import read_context_sidecar
    from .conversations import ConversationIndex, can_read_conversation

    config = request.app.state.config
    conv_id = id
    index = ConversationIndex(config)
    if not can_read_conversation(config, index, conv_id, username):
        return JSONResponse({"error": "not found"}, status_code=404)
    data = await asyncio.to_thread(read_context_sidecar, config, conv_id)
    if data is None:
        return JSONResponse({"error": "no context data"}, status_code=404)
    return JSONResponse(data)


@_authenticated
async def get_context_raw(request: Request, username: str, id: str) -> JSONResponse:
    """Return raw last request payload for a conversation."""
    from ..context_sidecars import read_last_request_sidecar
    from .conversations import ConversationIndex, can_read_conversation

    config = request.app.state.config
    conv_id = id
    index = ConversationIndex(config)
    if not can_read_conversation(config, index, conv_id, username):
        return JSONResponse({"error": "not found"}, status_code=404)
    data = await asyncio.to_thread(read_last_request_sidecar, config, conv_id)
    if data is None:
        return JSONResponse({"error": "no raw context data"}, status_code=404)
    return JSONResponse(data)


@_authenticated
async def export_conversation(request: Request, username: str, id: str) -> Response:
    """Export a conversation as raw JSONL or rendered markdown.

    Query param ``format`` must be ``jsonl`` or ``markdown``. 400 on missing
    or unknown format, 404 if the conversation isn't owned by the user or
    no archive exists.
    """
    from ..archive import archive_path, read_archive
    from ..conversation_export import render_markdown
    from .conversations import ConversationIndex, can_read_conversation

    config = request.app.state.config
    conv_id = id
    fmt = request.query_params.get("format", "")
    if fmt not in ("jsonl", "markdown"):
        return JSONResponse(
            {"error": "format must be 'jsonl' or 'markdown'"},
            status_code=400,
        )
    index = ConversationIndex(config)
    if not can_read_conversation(config, index, conv_id, username):
        return JSONResponse({"error": "not found"}, status_code=404)
    # Both formats gate on the archive file existing; an empty or corrupt
    # file is still a legitimate (if uninteresting) export — the markdown
    # form just becomes the header-only document.
    path = archive_path(config, conv_id)
    # Off the loop (#2326): existence check, raw read, and archive parse are
    # all disk I/O — inline they stalled the server on large transcripts.
    if not await asyncio.to_thread(path.exists):
        return JSONResponse({"error": "no archive"}, status_code=404)
    if fmt == "jsonl":
        body = await asyncio.to_thread(path.read_bytes)
        return Response(body, media_type="application/x-ndjson; charset=utf-8")
    messages = await asyncio.to_thread(read_archive, config, conv_id)
    text = render_markdown(messages, conv_id)
    return Response(text, media_type="text/markdown; charset=utf-8")


@_authenticated
async def archive_conversation(request: Request, username: str, id: str) -> JSONResponse:
    """Archive a conversation (hide from list, keep data)."""
    from .conversation_folders import ConversationFolderIndex
    from .conversations import ConversationIndex

    config = request.app.state.config
    conv_id = id
    index = ConversationIndex(config)
    conv = index.get(conv_id)
    if not conv or conv.user_id != username:
        return JSONResponse({"error": "not found"}, status_code=404)
    index.archive(conv_id)
    # An archived session is not listed, so its pin would be invisible and
    # unremovable; drop it with the archive.
    await ConversationFolderIndex(config, username).unpin(conv_id)
    return JSONResponse({"ok": True})


@_authenticated
async def unarchive_conversation(request: Request, username: str, id: str) -> JSONResponse:
    """Unarchive a conversation (restore to active list)."""
    from .conversations import ConversationIndex

    config = request.app.state.config
    conv_id = id
    index = ConversationIndex(config)
    conv = index.get(conv_id)
    if not conv or conv.user_id != username:
        return JSONResponse({"error": "not found"}, status_code=404)
    index.unarchive(conv_id)
    return JSONResponse({"ok": True})


@_authenticated
async def delete_conversation(request: Request, username: str, id: str) -> JSONResponse:
    """Permanently delete a conversation and all associated files.

    Temporary chats (#2739) have no files: deleting one drops its registry
    entry, in-memory queued-turn backlog, and manager state instead.
    """
    from .. import ephemeral
    from ..conversation_paths import delete_conversation_files
    from .conversation_folders import ConversationFolderIndex
    from .conversations import ConversationIndex

    config = request.app.state.config
    conv_id = id
    index = ConversationIndex(config)
    is_ephemeral = ephemeral.is_ephemeral(conv_id)
    conv = index.get(conv_id)
    if is_ephemeral:
        owner = ephemeral.owner_of(conv_id)
    else:
        owner = conv.user_id if conv else None
    if owner != username:
        return JSONResponse({"error": "not found"}, status_code=404)

    # Kill any live terminal sessions before removing files out from under
    # them — the shell's cwd may be inside the conversation's workspace.
    terminal_registry = request.app.state.terminal_registry
    await terminal_registry.kill_sessions_for_conv(conv_id)

    # Cancel any active in-memory wake timers for this conversation
    manager = getattr(request.app.state, "manager", None)
    if manager and hasattr(manager, "scheduled_wakes"):
        await manager.scheduled_wakes.cancel_all_for_conversation(conv_id)
    if manager and hasattr(manager, "file_watches"):
        await manager.file_watches.cancel_all_for_conversation(conv_id)
    if manager and hasattr(manager, "calendar"):
        await manager.calendar.cancel_all_for_conversation(conv_id)

    if is_ephemeral:
        # Nothing on disk to remove — drop the in-memory state (#2739).
        if manager is not None:
            manager.drop_ephemeral_conversation(conv_id)
        else:
            ephemeral.drop_ephemeral(conv_id)
        return JSONResponse({"ok": True})

    # Remove the {id}/ dir (archive, sidecars, uploads, workflow.json) and
    # any leftover flat legacy sidecar files.
    delete_conversation_files(config, conv_id)
    index.delete(conv_id)
    folder_index = ConversationFolderIndex(config, username)
    await folder_index.remove_assignment(conv_id)
    await folder_index.unpin(conv_id)
    return JSONResponse({"ok": True})


# -- Conversation folder routes ----------------------------------------------


class ConversationFolderRequest(BaseModel):
    path: str


class ConversationFolderResponse(BaseModel):
    ok: Literal[True]


class ConversationFolderCreateResponse(ConversationFolderResponse):
    path: str


@_authenticated
async def create_conv_folder(request: Request, username: str) -> JSONResponse:
    """Create a conversation folder."""
    from .conversation_folders import ConversationFolderIndex

    config = request.app.state.config
    body = await request.json()
    path = body.get("path", "")
    if not path or not isinstance(path, str):
        return JSONResponse({"error": "path (string) required"}, status_code=400)
    folder_index = ConversationFolderIndex(config, username)
    ok, err = await folder_index.create_folder(path.strip())
    if not ok:
        status = 409 if "already exists" in err else 400
        return JSONResponse({"error": err}, status_code=status)
    return JSONResponse({"ok": True, "path": path.strip()})


@_authenticated
async def delete_conv_folder(request: Request, username: str, path: str) -> JSONResponse:
    """Delete an empty conversation folder."""
    from .conversation_folders import ConversationFolderIndex

    config = request.app.state.config
    if not path:
        return JSONResponse({"error": "path required"}, status_code=400)
    folder_index = ConversationFolderIndex(config, username)
    ok, err = await folder_index.delete_folder(path)
    if not ok:
        status = 409 if "contains" in err else 404
        return JSONResponse({"error": err}, status_code=status)
    return JSONResponse({"ok": True})


@_authenticated
async def rename_conv_folder(request: Request, username: str, path: str) -> JSONResponse:
    """Rename/move a conversation folder. Merges if target exists."""
    from .conversation_folders import ConversationFolderIndex

    config = request.app.state.config
    old_path = path
    if not old_path:
        return JSONResponse({"error": "path required"}, status_code=400)
    body = await request.json()
    new_path = body.get("path", "")
    if not new_path or not isinstance(new_path, str):
        return JSONResponse({"error": "path (string) required in body"}, status_code=400)
    folder_index = ConversationFolderIndex(config, username)
    ok, err = await folder_index.rename_folder(old_path, new_path.strip())
    if not ok:
        status = 404 if "not found" in err else 400
        return JSONResponse({"error": err}, status_code=status)
    return JSONResponse({"ok": True})


# -- Router --------------------------------------------------------------------

conversation_router = APIRouter()

conversation_router.add_api_route(
    "/api/conversations", list_conversations, methods=["GET"], response_model=ConversationListingResponse
)
conversation_router.add_api_route("/api/conversations/home", get_home_conversation, methods=["GET"])
conversation_router.add_api_route(
    "/api/conversations/search",
    search_conversations,
    methods=["GET"],
    response_model=ConversationSearchResponse,
)
conversation_router.add_api_route(
    "/api/conversations/archived",
    list_archived_conversations,
    methods=["GET"],
    response_model=ConversationListingResponse,
)
conversation_router.add_api_route(
    "/api/conversations/system",
    list_system_conversations,
    methods=["GET"],
    response_model=SystemConversationListingResponse,
)
conversation_router.add_api_route(
    "/api/sessions", list_sessions, methods=["GET"], response_model=SessionListingResponse
)
conversation_router.add_api_route(
    "/api/sessions/{session_id}/conversations",
    list_session_conversations,
    methods=["GET"],
    response_model=SessionConversationsResponse,
)
conversation_router.add_api_route(
    "/api/sessions/{session_id}/pin",
    pin_session,
    methods=["POST"],
    response_model=SessionPinResponse,
)
conversation_router.add_api_route(
    "/api/sessions/{session_id}/pin",
    unpin_session,
    methods=["DELETE"],
    response_model=SessionPinResponse,
)
conversation_router.add_api_route(
    "/api/conversations",
    create_conversation,
    methods=["POST"],
    status_code=201,
    response_model=ConversationCreateResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": ConversationCreateRequest.model_json_schema()},
            },
        }
    },
)
conversation_router.add_api_route(
    "/api/conversations/{id}/fork",
    fork_conversation,
    methods=["POST"],
    status_code=201,
    response_model=ConversationForkResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": ConversationForkRequest.model_json_schema()},
            },
        }
    },
)
conversation_router.add_api_route("/api/conversations/{id}", get_conversation, methods=["GET"])
# Document the input without replacing this route's legacy parsing,
# null/coercion behavior, authentication order, or 400 responses.
conversation_router.add_api_route(
    "/api/conversations/{id}",
    rename_conversation,
    methods=["PATCH"],
    response_model=ConversationPatchResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": ConversationPatchRequest.model_json_schema()},
            },
        }
    },
)
conversation_router.add_api_route("/api/conversations/{id}/history", get_conversation_history, methods=["GET"])
conversation_router.add_api_route(
    "/api/conversations/{id}/side-question",
    handle_side_question,
    methods=["POST"],
    response_class=Response,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": SideQuestionRequest.model_json_schema()},
            },
        },
        "responses": {
            "200": {
                "description": "SSE stream of response tokens and completion events",
                "content": {"text/event-stream": {}},
            }
        },
    },
)
conversation_router.add_api_route(
    "/api/conversations/{id}/side-question/cancel",
    handle_cancel_side_question,
    methods=["POST"],
    response_model=SideQuestionCancelResponse,
)
conversation_router.add_api_route(
    "/api/conversations/{id}/side-question/spawn",
    handle_spawn_side_question,
    methods=["POST"],
    status_code=201,
    response_model=ConversationSpawnResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": SideQuestionSpawnRequest.model_json_schema()},
            },
        }
    },
)
conversation_router.add_api_route(
    "/api/conversations/{id}/context",
    get_context_diagnostics,
    methods=["GET"],
    response_model=ContextDiagnosticsResponse,
)
conversation_router.add_api_route(
    "/api/conversations/{id}/context/raw",
    get_context_raw,
    methods=["GET"],
    response_model=ContextRawResponse,
)
conversation_router.add_api_route(
    "/api/conversations/{id}/export",
    export_conversation,
    methods=["GET"],
    response_class=Response,
    # Describe the query without changing legacy 400/auth ordering.
    openapi_extra={
        "parameters": [
            {
                "name": "format",
                "in": "query",
                "required": True,
                "schema": {"type": "string", "enum": ["jsonl", "markdown"]},
            }
        ]
    },
    responses={
        200: {
            "content": {
                "application/x-ndjson": {"schema": {"type": "string"}},
                "text/markdown": {"schema": {"type": "string"}},
            }
        }
    },
)
conversation_router.add_api_route(
    "/api/conversations/folders",
    create_conv_folder,
    methods=["POST"],
    response_model=ConversationFolderCreateResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": ConversationFolderRequest.model_json_schema()},
            },
        }
    },
)
conversation_router.add_api_route(
    "/api/conversations/folders/{path:path}",
    delete_conv_folder,
    methods=["DELETE"],
    response_model=ConversationFolderResponse,
)
conversation_router.add_api_route(
    "/api/conversations/folders/{path:path}",
    rename_conv_folder,
    methods=["PUT"],
    response_model=ConversationFolderResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": ConversationFolderRequest.model_json_schema()},
            },
        }
    },
)
conversation_router.add_api_route(
    "/api/conversations/{id}",
    delete_conversation,
    methods=["DELETE"],
    response_model=ConversationLifecycleResponse,
)
conversation_router.add_api_route(
    "/api/conversations/{id}/archive",
    archive_conversation,
    methods=["POST"],
    response_model=ConversationLifecycleResponse,
)
conversation_router.add_api_route(
    "/api/conversations/{id}/unarchive",
    unarchive_conversation,
    methods=["POST"],
    response_model=ConversationLifecycleResponse,
)
# Registered last so every historical route keeps its position in the
# generated OpenAPI spec; the new path simply follows them (#2339).
conversation_router.add_api_route("/api/agents", list_agents, methods=["GET"], response_model=AgentsResponse)

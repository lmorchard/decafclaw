"""Vault resource routes for the Web UI.

The Vault tab browses, reads, and edits agent vault pages (Markdown with
frontmatter) under ``/api/vault``, serves the page HTML shell at
``/vault/{page}``, and keeps legacy ``/api/wiki`` aliases for the old name.
Writes re-index embeddings in a background task and publish
``vault_changed`` on the global bus so open tabs refresh.

This module follows the per-resource route-module pattern (issue #1390):
models + handlers + router live here; ``http_server.create_app`` aggregates
the router. Route registration order is part of the contract — the generated
OpenAPI spec lists paths in that order, so routes are registered in their
historical positions.
"""

import asyncio
import logging
import re
from pathlib import Path
from typing import Literal

import yaml
from fastapi import APIRouter, Request
from pydantic import BaseModel, JsonValue
from starlette.responses import FileResponse, JSONResponse

from ..frontmatter import (
    join_frontmatter,
    merge_frontmatter,
    parse_frontmatter_block,
    split_frontmatter,
    to_json_safe,
)
from ..skills.vault._events import (
    KIND_CREATE,
    KIND_DELETE,
    KIND_RENAME,
    KIND_UPDATE,
    publish_vault_changed,
)
from ..tags import collect_all_tags
from .http_auth import _authenticated
from .openapi_helpers import _request_schema
from .workspace_paths import (
    PathContainmentError,
    resolve_contained,
)

log = logging.getLogger(__name__)


# -- Models --------------------------------------------------------------------


class VaultFolderEntry(BaseModel):
    name: str
    path: str


class VaultPageListEntry(BaseModel):
    title: str
    path: str
    folder: str
    modified: float
    summary: str


class VaultListingResponse(BaseModel):
    folder: str
    folders: list[VaultFolderEntry]
    pages: list[VaultPageListEntry]


class VaultRecentResponse(BaseModel):
    pages: list[VaultPageListEntry]


class VaultTagEntry(BaseModel):
    tag: str
    count: int
    pages: list[str]


class VaultTagsResponse(BaseModel):
    tags: list[VaultTagEntry]


class VaultSearchResult(BaseModel):
    title: str
    path: str
    source_type: str
    snippet: str = ""
    score: float = 0.0


class VaultSearchResponse(BaseModel):
    results: list[VaultSearchResult]
    complete: bool


class VaultCreateRequest(BaseModel):
    name: str
    content: str | None = None


class VaultCreateResponse(BaseModel):
    ok: Literal[True]
    page: str
    modified: float


class VaultFolderCreateRequest(BaseModel):
    folder: str


class VaultFolderCreateResponse(BaseModel):
    ok: Literal[True]
    folder: str


class VaultWriteRequest(BaseModel):
    content: str | None = None
    body: str | None = None
    modified: float | None = None
    frontmatter: dict[str, JsonValue] | None = None
    frontmatter_raw: str | None = None
    rename_to: str | None = None


class VaultWriteResponse(BaseModel):
    ok: Literal[True]
    modified: float
    frontmatter: dict[str, JsonValue] | None = None
    frontmatter_raw: str | None = None
    frontmatter_error: str | None = None
    title: str | None = None
    path: str | None = None
    folder: str | None = None


class VaultDeleteResponse(BaseModel):
    ok: Literal[True]


class VaultPageResponse(BaseModel):
    title: str
    path: str
    body: str
    modified: float
    frontmatter: dict[str, JsonValue]
    frontmatter_raw: str
    frontmatter_error: str | None = None


# -- Helpers -------------------------------------------------------------------


def _vault_root(config) -> Path:
    return config.vault_root


def _resolve_vault_page(config, page_name: str):
    """Resolve a vault page name to a file path."""
    from ..skills.vault.tools import resolve_page

    return resolve_page(config, page_name)


def validate_vault_page_name(name: str) -> str | None:
    """Validate a vault page or folder name against path traversal.

    Returns ``None`` when the name is safe, otherwise a single canonical
    error message. Rejects absolute paths and any path component that is
    exactly ``..`` (a real parent-directory hop). Names that merely *contain*
    the substring ``..`` — such as ``foo..bar`` or ``...`` — are allowed,
    since they resolve to an ordinary file name rather than a traversal.
    """
    if not isinstance(name, str) or not name:
        return "invalid vault page name"
    if name.startswith("/"):
        return "invalid vault page name"
    if any(part == ".." for part in name.split("/")):
        return "invalid vault page name"
    return None


def _vault_source_type(config, filepath: Path) -> str:
    """Determine source type for a vault file."""
    from ..skills.vault.tools import _source_type_for_path

    return _source_type_for_path(config, filepath)


def _dump_frontmatter(metadata: dict) -> str | None:
    """Serialize a metadata dict to a raw frontmatter block, or None if empty.

    Returns the block body only — no delimiters, no trailing newline — for
    `join_frontmatter`.
    """
    if not metadata:
        return None
    return yaml.dump(
        metadata,
        default_flow_style=False,
        allow_unicode=True,
    ).rstrip("\n")


def _resolve_frontmatter(
    existing_raw: str | None,
    existing_meta: dict,
    fm_error: str | None,
    fm_raw: str | None,
    fm_patch: dict | None,
) -> tuple[str | None, dict | None]:
    """Resolve new raw frontmatter block from `frontmatter_raw` or `frontmatter` patch.

    - `frontmatter_raw` is stored verbatim (stripping outer newlines) to preserve
      user comments, custom formatting, and key order. It is checked to ensure
      it does not contain a column-0 `---` line (which would break vault file
      parser framing) and that it parses as a valid YAML mapping.
    - `frontmatter` patch merges updates into existing metadata and dumps back to YAML.
    """
    new_raw = existing_raw
    if fm_raw is not None:
        stripped = fm_raw.strip()
        if not stripped:
            new_raw = None
        else:
            # Reject column-0 '---' lines because they conflict with the file-level
            # vault frontmatter delimiter block.
            if re.search(r"(?m)^---$", fm_raw):
                return None, {"error": "frontmatter_raw must not contain a '---' line", "status_code": 400}
            meta_parsed, fm_validation_error = parse_frontmatter_block(stripped)
            if fm_validation_error is not None:
                return None, {"error": fm_validation_error, "status_code": 400}
            if not isinstance(meta_parsed, dict):
                return None, {"error": "frontmatter must be a YAML mapping", "status_code": 400}
            new_raw = fm_raw.strip("\n")
    elif fm_patch is not None:
        if fm_error is not None:
            return None, {"error": f"existing frontmatter is malformed: {fm_error}", "status_code": 400}
        merged = merge_frontmatter(existing_meta, fm_patch, overwrite=True)
        for key, value in fm_patch.items():
            if value is None:
                merged.pop(key, None)
        new_raw = _dump_frontmatter(merged)
    return new_raw, None


def _page_summary(path: Path) -> str:
    """Read a page's frontmatter `summary`, or "" if absent or unreadable.

    Fail-open: a malformed or unreadable page must not break a listing.
    UnicodeDecodeError is caught alongside OSError — it is a ValueError, not
    an OSError, so a page with invalid UTF-8 would otherwise 500 the whole
    listing.
    """
    try:
        raw_block, _ = split_frontmatter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        log.debug("Could not read %s for summary: %s", path, exc)
        return ""
    metadata, _ = parse_frontmatter_block(raw_block)
    summary = metadata.get("summary")
    return str(summary) if summary else ""


# -- Search --------------------------------------------------------------------

# Same cap as chat search, so the vault box cannot ask the index for more than
# the UI can usefully render.
_VAULT_SEARCH_MAX_RESULTS = 50
_SEARCH_SNIPPET_MAX = 200
_SEARCH_WHITESPACE_RE = re.compile(r"\s+")


def _clamp_search_limit(limit: str | int, default: int = 20) -> int:
    """Parse and clamp a search limit query value."""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(value, _VAULT_SEARCH_MAX_RESULTS))


def _search_snippet(entry_text: str, query: str) -> str:
    """Collapse whitespace and center a short snippet on the first match."""
    text = _SEARCH_WHITESPACE_RE.sub(" ", entry_text or "").strip()
    if len(text) <= _SEARCH_SNIPPET_MAX:
        return text
    lowered = text.lower()
    match_at = lowered.find(query.lower().strip()) if query.strip() else -1
    if match_at < 0:
        for token in _SEARCH_WHITESPACE_RE.split(query.strip()):
            if not token:
                continue
            match_at = lowered.find(token.lower())
            if match_at >= 0:
                break
    if match_at < 0:
        return text[:_SEARCH_SNIPPET_MAX].rstrip() + "…"
    start = max(0, match_at - 80)
    end = min(len(text), start + _SEARCH_SNIPPET_MAX)
    snippet = text[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet += "…"
    return snippet


def _scan_vault_folder(vault_resolved: Path, target_dir: Path, folder_param: str) -> tuple[list[dict], list[dict]]:
    """List pages and subfolders in one vault folder (#2326).

    Synchronous by design: callers run it through ``asyncio.to_thread`` so
    the ``iterdir``/``stat``/frontmatter reads stay off the event loop.
    """
    pages = []
    for child in target_dir.iterdir():
        if child.is_file() and child.suffix == ".md":
            try:
                resolve_contained(vault_resolved, child, label="vault")
            except PathContainmentError:
                continue
            stat = child.stat()
            rel = child.relative_to(vault_resolved)
            pages.append(
                {
                    "title": child.stem,
                    "path": str(rel.with_suffix("")),
                    "folder": folder_param,
                    "modified": stat.st_mtime,
                    "summary": _page_summary(child),
                }
            )
    pages.sort(key=lambda p: p["title"].lower())

    folders = []
    for child in sorted(target_dir.iterdir(), key=lambda c: c.name.lower()):
        if child.is_dir() and not child.name.startswith("."):
            rel = child.relative_to(vault_resolved)
            folders.append({"name": child.name, "path": str(rel)})
    return pages, folders


def _scan_recent_pages(agent_resolved: Path, vault_resolved: Path) -> list[dict]:
    """Walk the agent's vault folder for recently modified pages (#2326).

    Synchronous by design: callers run it through ``asyncio.to_thread`` so
    the recursive ``rglob`` and per-page frontmatter reads stay off the loop.
    """
    pages = []
    for md_file in agent_resolved.rglob("*.md"):
        if not md_file.is_file():
            continue
        try:
            resolve_contained(agent_resolved, md_file, label="the agent vault folder")
        except PathContainmentError:
            continue
        # Skip hidden directories (.obsidian, .git, .trash, etc.)
        if any(part.startswith(".") for part in md_file.relative_to(agent_resolved).parts[:-1]):
            continue
        rel = md_file.relative_to(vault_resolved)
        pages.append(
            {
                "title": md_file.stem,
                "path": str(rel.with_suffix("")),
                "folder": str(rel.parent) if str(rel.parent) != "." else "",
                "modified": md_file.stat().st_mtime,
                "summary": _page_summary(md_file),
            }
        )
    return pages


def _read_vault_page(config, page_name: str):
    """Resolve, read, and stat one vault page (#2326).

    Synchronous by design: callers run it through ``asyncio.to_thread`` so
    the fallback ``rglob`` in ``resolve_page`` and the file read stay off
    the event loop.
    """
    resolved = _resolve_vault_page(config, page_name)
    if not resolved:
        return None
    content = resolved.read_text(encoding="utf-8")
    stat = resolved.stat()
    rel = resolved.relative_to(_vault_root(config).resolve())
    return resolved, content, stat, rel


# -- Handlers ------------------------------------------------------------------


@_authenticated
async def vault_list(request: Request, username: str) -> JSONResponse:
    """List vault pages and subfolders for a specific folder.

    Returns ``{folder, folders, pages}`` where *folders* are immediate
    child directories that contain at least one ``.md`` file and *pages*
    are ``.md`` files directly in the requested folder.
    """
    config = request.app.state.config
    vault = _vault_root(config)
    if not vault.is_dir():
        return JSONResponse({"folder": "", "folders": [], "pages": []})

    folder_param = request.query_params.get("folder", "").strip()
    if folder_param:
        error = validate_vault_page_name(folder_param)
        if error:
            return JSONResponse({"error": error}, status_code=400)
        try:
            target_dir = resolve_contained(vault, folder_param, label="vault")
        except PathContainmentError:
            return JSONResponse({"error": "path outside vault"}, status_code=403)
        if not target_dir.is_dir():
            return JSONResponse({"error": "folder not found"}, status_code=404)
    else:
        target_dir = vault.resolve()

    vault_resolved = vault.resolve()
    # Off the loop (#2326): the per-folder ``iterdir`` + ``stat`` + frontmatter
    # reads added up on large vaults and stalled every other request.
    pages, folders = await asyncio.to_thread(_scan_vault_folder, vault_resolved, target_dir, folder_param)

    return JSONResponse(
        {
            "folder": folder_param,
            "folders": folders,
            "pages": pages,
        }
    )


@_authenticated
async def vault_recent(request: Request, username: str) -> JSONResponse:
    """List recently modified agent vault pages sorted by mtime descending.

    Only scans the agent's folder within the vault — pages and journal,
    not the user's personal vault files.
    """
    config = request.app.state.config
    agent_dir = config.vault_agent_dir
    if not agent_dir.is_dir():
        return JSONResponse({"pages": []})

    vault_resolved = _vault_root(config).resolve()
    agent_resolved = agent_dir.resolve()
    try:
        resolve_contained(vault_resolved, agent_resolved, label="vault")
    except PathContainmentError:
        log.warning("vault_agent_dir is outside vault_root, skipping recent changes")
        return JSONResponse({"pages": []})
    limit = config.vault.recent_changes_limit
    try:
        limit = int(request.query_params.get("limit", limit))
    except (ValueError, TypeError):
        pass
    limit = max(0, limit)

    # Off the loop (#2326): the recursive ``rglob`` plus a frontmatter read
    # per page froze the server on large vaults.
    pages = await asyncio.to_thread(_scan_recent_pages, agent_resolved, vault_resolved)

    pages.sort(key=lambda p: p["modified"], reverse=True)
    return JSONResponse({"pages": pages[:limit]})


@_authenticated
async def vault_tags(request: Request, username: str) -> JSONResponse:
    """List all tags in use across the vault with usage counts and pages.

    Sorted by count descending, tie-broken by (normalized) tag name
    ascending — same ordering as the ``vault_tags`` tool.
    """
    config = request.app.state.config
    # Off the loop (#2326): ``collect_all_tags`` rglobs the vault and parses
    # every page/journal frontmatter — inline, the tags panel froze the server.
    tag_map = await asyncio.to_thread(collect_all_tags, config)
    ordered = sorted(tag_map.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    tags = [{"tag": info["display"], "count": info["count"], "pages": info["pages"]} for _, info in ordered]
    return JSONResponse({"tags": tags})


@_authenticated
async def vault_search(request: Request, username: str) -> JSONResponse:
    """Search vault content through the existing hybrid dense+FTS backend.

    Query params:
        q — search phrase; blank returns no results (never the whole vault)
        limit — maximum results, clamped to ``_VAULT_SEARCH_MAX_RESULTS``
        source_type — optional backend source filter (page, user, journal)

    ``complete`` is false when the backend found more hits than ``limit``.
    """
    config = request.app.state.config
    query = request.query_params.get("q", "").strip()
    limit = _clamp_search_limit(request.query_params.get("limit", "20"))
    source_type = request.query_params.get("source_type", "").strip() or None
    if not query:
        return JSONResponse({"results": [], "complete": True})

    from ..memory_context import search_vault_content

    # Fetch one extra to tell truncation from a complete result set.
    hits = await search_vault_content(config, query, limit=limit + 1, source_type=source_type)
    vault = _vault_root(config).resolve()

    results: list[dict] = []
    for hit in hits:
        rel_path = str(hit.get("file_path") or "")
        if not rel_path:
            continue
        try:
            resolved = resolve_contained(vault, rel_path, label="vault")
        except PathContainmentError:
            continue
        if not resolved.is_file():
            continue
        page_path = rel_path.removesuffix(".md")
        score = hit.get("rrf_score_normalized")
        if score is None:
            score = hit.get("similarity", 0.0)
        results.append(
            {
                "title": resolved.stem,
                "path": page_path,
                "source_type": str(hit.get("source_type", "")),
                "snippet": _search_snippet(str(hit.get("entry_text") or ""), query),
                "score": float(score or 0.0),
            }
        )
        if len(results) > limit:
            break

    return JSONResponse(
        {
            "results": results[:limit],
            "complete": len(results) <= limit,
        }
    )


@_authenticated
async def vault_read(request: Request, username: str) -> JSONResponse:
    """Read a single vault page as JSON."""
    config = request.app.state.config
    page_name = request.path_params.get("page", "")
    if not page_name:
        return JSONResponse({"error": "page name required"}, status_code=400)
    # Off the loop (#2326): ``_resolve_vault_page`` can fall back to a full
    # vault ``rglob``, and the read/stat are disk I/O.
    loaded = await asyncio.to_thread(_read_vault_page, config, page_name)
    if loaded is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    resolved, content, stat, rel = loaded
    raw_block, page_body = split_frontmatter(content)
    metadata, fm_error = parse_frontmatter_block(raw_block)
    payload = {
        "title": resolved.stem,
        "path": str(rel.with_suffix("")),
        # Arbitrary user YAML: dates/sets/NaN would otherwise 500 the render.
        "frontmatter": to_json_safe(metadata),
        # Always the real bytes: the raw editor has replace semantics, so
        # re-serializing the parsed dict would reorder keys and drop comments
        # the moment anyone opened the panel.
        "frontmatter_raw": raw_block or "",
        "body": page_body,
        "modified": stat.st_mtime,
    }
    if fm_error is not None:
        payload["frontmatter_error"] = fm_error
    return JSONResponse(payload)


def _schedule_vault_index(
    app,
    config,
    rel_path: str,
    content: str,
    source_type: str,
    *,
    delete_paths: tuple[tuple[str, str | None], ...] = (),
) -> None:
    """Index a vault page after the write response, without blocking it.

    Embedding a normal page takes 1-2s. Awaiting it inside the PUT left the
    client's optimistic-concurrency snapshot stale long enough for the next
    autosave to reuse it and earn a 409 (#1767). Writes are chained per path
    so an older, slower embed can never land after a newer one. Failures stay
    fail-open: the page is already on disk, and a later reindex repairs the
    index.
    """
    tasks: dict[str, asyncio.Task] = app.state.vault_index_tasks

    async def run(previous: asyncio.Task | None) -> None:
        if previous is not None:
            try:
                await previous
            except Exception:
                pass
        from ..embeddings import delete_entries, index_entry

        try:
            for old_path, old_source_type in delete_paths:
                delete_entries(config, old_path, source_type=old_source_type)
            delete_entries(config, rel_path, source_type=source_type)
            await index_entry(config, rel_path, content, source_type=source_type)
        except Exception as e:
            log.warning(f"Failed to index vault page '{rel_path}': {e}")

    previous = tasks.get(rel_path)
    task = asyncio.create_task(run(previous))
    tasks[rel_path] = task

    def _forget(done: asyncio.Task) -> None:
        if tasks.get(rel_path) is done:
            tasks.pop(rel_path, None)

    task.add_done_callback(_forget)


async def _vault_rename(
    app,
    config,
    vault: Path,
    old_file: Path,
    old_name: str,
    rename_to: str,
    event_bus=None,
) -> JSONResponse:
    """Rename/move a vault page; re-indexes embeddings on success."""
    if not isinstance(rename_to, str) or not rename_to.strip():
        return JSONResponse({"error": "rename_to must be a non-empty string"}, status_code=400)
    rename_to = rename_to.strip()
    error = validate_vault_page_name(rename_to)
    if error:
        return JSONResponse({"error": error}, status_code=400)
    rename_path = Path(rename_to)
    if not rename_path.name:
        return JSONResponse({"error": "invalid rename path"}, status_code=400)
    if rename_path.suffix.lower() == ".md":
        rename_path = rename_path.with_suffix("")
    try:
        new_file = resolve_contained(vault, f"{rename_path}.md", label="vault")
    except PathContainmentError:
        return JSONResponse({"error": "path outside vault directory"}, status_code=403)
    if not old_file.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    if new_file.exists():
        return JSONResponse({"error": "target already exists"}, status_code=409)
    new_file.parent.mkdir(parents=True, exist_ok=True)
    old_file.rename(new_file)
    # Clean up empty parent directories from old location
    old_dir = old_file.parent
    vault_resolved = vault.resolve()
    while old_dir.resolve() != vault_resolved:
        try:
            old_dir.rmdir()
        except OSError:
            break
        old_dir = old_dir.parent
    old_rel = f"{old_name}.md"
    old_source_type = _vault_source_type(config, old_file)
    new_rel = str(new_file.relative_to(vault_resolved))
    new_content = new_file.read_text(encoding="utf-8")
    new_source_type = _vault_source_type(config, new_file)
    _schedule_vault_index(
        app,
        config,
        new_rel,
        new_content,
        new_source_type,
        delete_paths=((old_rel, old_source_type),),
    )
    await publish_vault_changed(event_bus, config, kind=KIND_RENAME, path=new_file)
    stat = new_file.stat()
    rel = new_file.relative_to(vault_resolved)
    folder = str(rel.parent) if rel.parent != Path(".") else ""
    return JSONResponse(
        {
            "ok": True,
            "title": new_file.stem,
            "path": str(rel.with_suffix("")),
            "folder": folder,
            "modified": stat.st_mtime,
        }
    )


@_authenticated
async def vault_write(request: Request, username: str) -> JSONResponse:
    """Create or update a vault page, or rename/move it."""
    config = request.app.state.config
    event_bus = request.app.state.event_bus
    page_name = request.path_params.get("page", "")
    if not page_name:
        return JSONResponse({"error": "page name required"}, status_code=400)
    error = validate_vault_page_name(page_name)
    if error:
        return JSONResponse({"error": error}, status_code=400)
    vault = _vault_root(config)
    vault.mkdir(parents=True, exist_ok=True)
    try:
        target = resolve_contained(vault, f"{page_name}.md", label="vault")
    except PathContainmentError:
        return JSONResponse({"error": "path outside vault directory"}, status_code=403)
    # Function-level import: http_server imports this module for its router, so
    # a module-level import back would be circular.
    from ..http_server import _read_json_body

    body = await _read_json_body(request)
    if body is None:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    rename_to = body.get("rename_to")
    if rename_to is not None:
        conflicting = [key for key in ("content", "body", "frontmatter", "frontmatter_raw") if key in body]
        if conflicting:
            return JSONResponse(
                {"error": f"cannot combine rename_to with {', '.join(sorted(conflicting))}"},
                status_code=400,
            )
        return await _vault_rename(
            request.app,
            config,
            vault,
            target,
            page_name,
            rename_to,
            event_bus=event_bus,
        )

    # `content` is the legacy alias for `body`. Remember which name the client
    # actually sent so a type error names the field they typed, not ours.
    body_field = "body"
    if "content" in body and "body" not in body:
        body["body"] = body.pop("content")
        body_field = "content"
    new_body = body.get("body")
    fm_patch = body.get("frontmatter")
    if new_body is not None and not isinstance(new_body, str):
        return JSONResponse(
            {"error": f"{body_field} must be a string"},
            status_code=400,
        )
    if fm_patch is not None and not isinstance(fm_patch, dict):
        return JSONResponse(
            {"error": "frontmatter must be an object"},
            status_code=400,
        )
    fm_raw = body.get("frontmatter_raw")
    if fm_raw is not None and not isinstance(fm_raw, str):
        return JSONResponse(
            {"error": "frontmatter_raw must be a string"},
            status_code=400,
        )
    if fm_patch is not None and fm_raw is not None:
        return JSONResponse(
            {"error": "frontmatter and frontmatter_raw are mutually exclusive"},
            status_code=400,
        )
    if new_body is None and fm_patch is None and fm_raw is None:
        return JSONResponse(
            {"error": "request must include body (or its alias content), frontmatter, or frontmatter_raw"},
            status_code=400,
        )

    modified = body.get("modified")
    if modified is not None:
        try:
            modified = float(modified)
        except (TypeError, ValueError):
            return JSONResponse({"error": "modified must be a number"}, status_code=400)
        if target.exists():
            from ..http_server import check_mtime_conflict

            conflict = check_mtime_conflict(target.stat().st_mtime, modified)
            if conflict is not None:
                return conflict

    existed = target.exists()
    existing_text = target.read_text(encoding="utf-8") if existed else ""
    existing_raw, existing_body = split_frontmatter(existing_text)
    existing_meta, fm_error = parse_frontmatter_block(existing_raw)

    new_raw, fm_err_dict = _resolve_frontmatter(
        existing_raw,
        existing_meta,
        fm_error,
        fm_raw,
        fm_patch,
    )
    if fm_err_dict is not None:
        return JSONResponse({"error": fm_err_dict["error"]}, status_code=fm_err_dict["status_code"])

    final_body = existing_body if new_body is None else new_body
    content = join_frontmatter(new_raw, final_body)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    result_meta, result_fm_error = parse_frontmatter_block(new_raw)
    source_type = _vault_source_type(config, target)
    rel_path = str(target.relative_to(vault.resolve()))
    _schedule_vault_index(request.app, config, rel_path, content, source_type)
    await publish_vault_changed(
        event_bus,
        config,
        kind=KIND_UPDATE if existed else KIND_CREATE,
        path=target,
    )
    return JSONResponse(
        {
            "ok": True,
            "modified": target.stat().st_mtime,
            # Coerced for the wire only — `new_raw` above was already written to
            # disk, so a real date stays unquoted in the user's file.
            "frontmatter": to_json_safe(result_meta),
            # Returned so the client can reseed its raw editor without a second
            # GET. The metadata paths validate before writing, so they always leave
            # a parseable block — but a body-only write splices an existing block
            # back verbatim, malformed YAML included, and then reports
            # `frontmatter: {}`. Mirror GET and report the parse error too, so no
            # caller has to guess whether `{}` means "empty" or "unparseable".
            "frontmatter_raw": new_raw or "",
            "frontmatter_error": result_fm_error or "",
        }
    )


@_authenticated
async def vault_create(request: Request, username: str) -> JSONResponse:
    """Create a new vault page."""
    config = request.app.state.config
    event_bus = request.app.state.event_bus
    from ..http_server import _read_json_body

    body = await _read_json_body(request)
    if body is None:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    name = body.get("name")
    if not name or not isinstance(name, str):
        return JSONResponse({"error": "name (string) required"}, status_code=400)
    name = name.strip()
    if not name:
        return JSONResponse({"error": "name (string) required"}, status_code=400)
    error = validate_vault_page_name(name)
    if error:
        return JSONResponse({"error": error}, status_code=400)
    vault = _vault_root(config)
    vault.mkdir(parents=True, exist_ok=True)
    try:
        target = resolve_contained(vault, f"{name}.md", label="vault")
    except PathContainmentError:
        return JSONResponse({"error": "path outside vault directory"}, status_code=403)
    if target.exists():
        return JSONResponse({"error": "page already exists"}, status_code=409)
    content = body.get("content")
    if content is None or not isinstance(content, str):
        content = f"# {Path(name).stem}\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    source_type = _vault_source_type(config, target)
    rel_path = str(target.relative_to(vault.resolve()))
    _schedule_vault_index(request.app, config, rel_path, content, source_type)
    await publish_vault_changed(event_bus, config, kind=KIND_CREATE, path=target)
    return JSONResponse({"ok": True, "page": name, "modified": target.stat().st_mtime})


@_authenticated
async def vault_create_folder(request: Request, username: str) -> JSONResponse:
    """Create a new empty folder in the vault."""
    config = request.app.state.config
    event_bus = request.app.state.event_bus
    from ..http_server import _read_json_body

    body = await _read_json_body(request)
    if body is None:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    folder = body.get("folder")
    if not folder or not isinstance(folder, str):
        return JSONResponse({"error": "folder (string) required"}, status_code=400)
    folder = folder.strip()
    if not folder:
        return JSONResponse({"error": "folder (string) required"}, status_code=400)
    error = validate_vault_page_name(folder)
    if error:
        return JSONResponse({"error": error}, status_code=400)
    vault = _vault_root(config)
    try:
        target = resolve_contained(vault, folder, label="vault")
    except PathContainmentError:
        return JSONResponse({"error": "path outside vault directory"}, status_code=403)
    if target.exists():
        return JSONResponse({"error": "folder already exists"}, status_code=409)
    target.mkdir(parents=True, exist_ok=True)
    await publish_vault_changed(event_bus, config, kind=KIND_CREATE, path=target)
    return JSONResponse({"ok": True, "folder": folder})


@_authenticated
async def vault_delete(request: Request, username: str) -> JSONResponse:
    """Delete a vault page."""
    config = request.app.state.config
    event_bus = request.app.state.event_bus
    page_name = request.path_params.get("page", "")
    if not page_name:
        return JSONResponse({"error": "page name required"}, status_code=400)
    error = validate_vault_page_name(page_name)
    if error:
        return JSONResponse({"error": error}, status_code=400)
    vault = _vault_root(config)
    try:
        target = resolve_contained(vault, f"{page_name}.md", label="vault")
    except PathContainmentError:
        return JSONResponse({"error": "path outside vault directory"}, status_code=403)
    if not target.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    target.unlink()
    parent = target.parent
    vault_resolved = vault.resolve()
    while parent.resolve() != vault_resolved:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent
    try:
        from ..embeddings import delete_entries

        rel_path = f"{page_name}.md"
        source_type = _vault_source_type(config, target)
        delete_entries(config, rel_path, source_type=source_type)
    except Exception as e:
        log.warning(f"Failed to remove embeddings for '{page_name}': {e}")
    await publish_vault_changed(event_bus, config, kind=KIND_DELETE, path=target)
    return JSONResponse({"ok": True})


@_authenticated
async def serve_vault_page(request: Request, username: str):
    """Serve the vault page HTML shell."""
    vault_html = Path(__file__).parent / "static" / "vault.html"
    if not vault_html.exists():
        return JSONResponse({"error": "vault page not found"}, status_code=404)
    return FileResponse(str(vault_html))


# -- Router --------------------------------------------------------------------
# Registration order is part of the contract: the generated OpenAPI spec lists
# paths in that order. Literal paths first, then the {page:path} catch-alls,
# then the legacy /api/wiki aliases — the historical positions from
# http_server.create_app.


vault_router = APIRouter()
vault_router.add_api_route(
    "/api/vault",
    vault_create,
    methods=["POST"],
    response_model=VaultCreateResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(VaultCreateRequest),
                },
            },
        }
    },
)
vault_router.add_api_route(
    "/api/vault",
    vault_list,
    methods=["GET"],
    response_model=VaultListingResponse,
    # Schema-only query metadata preserves the handler's current
    # validation and its established 400/403/404 responses.
    openapi_extra={
        "parameters": [
            {
                "name": "folder",
                "in": "query",
                "required": False,
                "schema": {"type": "string"},
            }
        ]
    },
)
vault_router.add_api_route(
    "/api/vault/folders",
    vault_create_folder,
    methods=["POST"],
    response_model=VaultFolderCreateResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(VaultFolderCreateRequest),
                },
            },
        }
    },
)
vault_router.add_api_route("/api/vault/recent", vault_recent, methods=["GET"], response_model=VaultRecentResponse)
vault_router.add_api_route("/api/vault/tags", vault_tags, methods=["GET"], response_model=VaultTagsResponse)
vault_router.add_api_route(
    "/api/vault/search",
    vault_search,
    methods=["GET"],
    response_model=VaultSearchResponse,
    # Schema-only query metadata keeps the handler's own parsing and empty-query
    # behavior (a blank q must not list the whole vault).
    openapi_extra={
        "parameters": [
            {"name": "q", "in": "query", "required": False, "schema": {"type": "string"}},
            {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer"}},
            {"name": "source_type", "in": "query", "required": False, "schema": {"type": "string"}},
        ]
    },
)
vault_router.add_api_route(
    "/api/vault/{page:path}",
    vault_write,
    methods=["PUT"],
    response_model=VaultWriteResponse,
    # Schema metadata only: the handler keeps its manual parsing,
    # conflict checks, mutually-exclusive fields, and 400s.
    openapi_extra={
        "parameters": [
            {
                "name": "page",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            }
        ],
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(VaultWriteRequest),
                },
            },
        },
    },
)
vault_router.add_api_route(
    "/api/vault/{page:path}",
    vault_read,
    methods=["GET"],
    response_model=VaultPageResponse,
    openapi_extra={
        "parameters": [
            {
                "name": "page",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            }
        ]
    },
)
vault_router.add_api_route(
    "/api/vault/{page:path}",
    vault_delete,
    methods=["DELETE"],
    response_model=VaultDeleteResponse,
    openapi_extra={
        "parameters": [
            {
                "name": "page",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            }
        ]
    },
)
vault_router.add_api_route("/vault/{page:path}", serve_vault_page, methods=["GET"])
# Legacy /api/wiki/* aliases — vault handlers under the old name.
vault_router.add_api_route("/api/wiki", vault_list, methods=["GET"])
vault_router.add_api_route("/api/wiki/{page:path}", vault_read, methods=["GET"])

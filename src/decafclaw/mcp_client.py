"""MCP client — connect to external MCP servers as tool providers."""

import asyncio
import base64
import contextlib
import dataclasses
import json
import logging
import mimetypes
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import unquote

log = logging.getLogger(__name__)

# Reconnection budget (#2023). A failed server may spend _MAX_RETRIES_PER_WINDOW
# attempts, but only within _RETRY_WINDOW_S of the first one. Once the window
# elapses the count is forgiven and the server is tried again, so a transient
# outage early in a long-lived process cannot retire a server permanently.
_MAX_RETRIES_PER_WINDOW = 3
_RETRY_WINDOW_S = 600.0


_MISSING = object()


def _snake_case(name: str) -> str:
    """Convert a camelCase SDK field name to its snake_case attribute name."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _ga(obj, key, default=None) -> Any:
    """Get a field from a dict or SDK object uniformly.

    SDK v2 models use snake_case attributes with camelCase JSON aliases; callers
    pass the JSON spelling. Try the exact key first (dicts and v1-style mocks),
    then the snake_case attribute.
    """
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        snake = _snake_case(key)
        if snake in obj:
            return obj[snake]
        return default
    value = getattr(obj, key, _MISSING)
    if value is not _MISSING:
        return value
    return getattr(obj, _snake_case(key), default)


def _extract_list(result, attr: str) -> list:
    """Extract a list from an MCP SDK response (handles dict, object, or raw list)."""
    if isinstance(result, list):
        return result
    value = _ga(result, attr, [])
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return []


# Server name validation: lowercase alphanumeric + hyphens
_VALID_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# Env var expansion: ${VAR} or ${VAR:-default}
_ENV_VAR_RE = re.compile(r"\$\{([^}:]+?)(?::-([^}]*))?\}")

# MCP protocol revision policy. "auto" keeps the legacy initialize handshake and
# steps up to 2026-07-28 only when an HTTP server says it is modern-only.
PROTOCOL_AUTO = "auto"
PROTOCOL_LEGACY = "2024-11-05"
PROTOCOL_MODERN = "2026-07-28"
_VALID_PROTOCOLS = frozenset({PROTOCOL_AUTO, PROTOCOL_LEGACY, PROTOCOL_MODERN})

# Tool-load mode (#2381). "always" loads the server's tools into the active
# set like any other tool source. "on_demand" keeps them out of the active
# payload until the conversation asks for them: tool_search fetches matching
# tools, mcp_status(action="unsuppress") activates the whole server, and a
# specialist profile declaring the server in `mcpServers` bypasses the
# default suppression at turn zero.
MCP_MODE_ALWAYS = "always"
MCP_MODE_ON_DEMAND = "on_demand"
_VALID_MODES = frozenset({MCP_MODE_ALWAYS, MCP_MODE_ON_DEMAND})


@dataclass
class MCPServerConfig:
    """Configuration for a single MCP server."""

    name: str
    type: str  # "stdio" or "http"
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    # Working directory for a stdio server. Relative values resolve against the
    # agent workspace; an empty value means the workspace itself (see #2078:
    # Playwright MCP writes relative outputs into its cwd).
    cwd: str = ""
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    timeout: int = 30000  # ms
    protocol: str = PROTOCOL_AUTO
    # Runtime/global enablement (#2263). Omitted in mcp_servers.json means
    # enabled; disabled servers keep their config but are never connected.
    enabled: bool = True
    # Reliability tier (#2385). An MCP server is an *external* resource: it can
    # be unreachable for reasons that say nothing about the code being deployed
    # (a laptop that slept, a dropped SSH tunnel, an app that was quit). Only a
    # server that declares itself required may fail a deploy gate. Omitted in
    # mcp_servers.json means NOT required, so a new server never silently
    # acquires the power to roll back a release.
    required: bool = False
    # Tool-load mode (#2381). "always" (default) loads the server's tools into
    # the active set; "on_demand" keeps them out of the active payload until
    # the conversation activates the server (tool_search fetch,
    # mcp_status(action="unsuppress"), or a specialist profile that declares
    # it). Omitted in mcp_servers.json means "always".
    mode: str = MCP_MODE_ALWAYS
    # One-line description used by the compact <mcp_catalog> block that
    # advertises suppressed on-demand servers (#2381). Empty means the
    # catalog line carries just the server name and tool count.
    description: str = ""


def _expand_env(value: str) -> str:
    """Expand ${VAR} and ${VAR:-default} in a string from os.environ."""

    def _replace(match):
        var_name = match.group(1)
        default = match.group(2)
        result = os.environ.get(var_name)
        if result is not None:
            return result
        if default is not None:
            return default
        log.warning(f"Environment variable ${{{var_name}}} not set and no default")
        return ""

    return _ENV_VAR_RE.sub(_replace, value)


def _expand_config(obj):
    """Recursively expand env vars in strings, lists, and dicts."""
    if isinstance(obj, str):
        return _expand_env(obj)
    if isinstance(obj, list):
        return [_expand_config(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _expand_config(v) for k, v in obj.items()}
    return obj


def _validate_server_name(name: str) -> bool:
    """Check that a server name is lowercase alphanumeric + hyphens."""
    return bool(_VALID_NAME_RE.match(name))


def _resolve_stdio_cwd(config, value: str) -> str:
    """Resolve a stdio server's working directory.

    An empty value (the default) means the agent workspace: a server that
    writes relative output paths — Playwright screenshots are the motivating
    case (#2078) — then writes somewhere the agent's file tools can read.
    Relative configured values also resolve against the workspace so config
    can say ``"cwd": "tmp/screenshots"`` without hard-coding an install path.
    """
    workspace = Path(config.workspace_path)
    if not value:
        return str(workspace)
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = workspace / path
    return str(path)


def load_mcp_config(config) -> list[MCPServerConfig]:
    """Load MCP server configurations from mcp_servers.json.

    Returns empty list if file is missing (not an error).
    """
    path = config.agent_path / "mcp_servers.json"
    if not path.exists():
        return []

    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as e:
        log.warning(f"Could not read MCP config: {e}")
        return []

    servers_data = data.get("mcpServers", {})
    if not isinstance(servers_data, dict):
        log.warning("mcpServers must be a JSON object")
        return []

    configs = []
    for name, server_data in servers_data.items():
        if not _validate_server_name(name):
            log.warning(f"Skipping MCP server with invalid name: {name!r}")
            continue

        if not isinstance(server_data, dict):
            log.warning(f"Skipping MCP server {name!r}: config must be an object")
            continue

        # Expand env vars in all string values
        server_data: dict = _expand_config(server_data)  # type: ignore[assignment]

        server_type = server_data.get("type", "stdio")
        protocol = server_data.get("protocol", PROTOCOL_AUTO)
        if protocol not in _VALID_PROTOCOLS:
            log.warning(
                f"MCP server {name!r}: unknown protocol {protocol!r}; "
                f"expected one of {sorted(_VALID_PROTOCOLS)}. Using {PROTOCOL_AUTO!r}."
            )
            protocol = PROTOCOL_AUTO

        cwd = server_data.get("cwd", "")
        if not isinstance(cwd, str):
            log.warning(f"MCP server {name!r}: cwd must be a string; using the workspace")
            cwd = ""
        if server_type == "stdio":
            cwd = _resolve_stdio_cwd(config, cwd)
        else:
            cwd = ""

        enabled = server_data.get("enabled", True)
        if not isinstance(enabled, bool):
            log.warning(f"MCP server {name!r}: enabled must be a boolean; treating as enabled")
            enabled = True

        # A non-bool ``required`` must never grant gate authority: fail closed to
        # "not required" so a typo cannot turn an external dependency into a
        # deploy-blocking one (#2385).
        required = server_data.get("required", False)
        if not isinstance(required, bool):
            log.warning(f"MCP server {name!r}: required must be a boolean; treating as not required")
            required = False

        # Tool-load mode (#2381). ``mode: "on_demand"`` (or the equivalent
        # ``default_suppressed: true``) keeps the server's tools out of the
        # active payload until the conversation activates it. Unknown mode
        # values fall back to "always" with a warning; a non-bool
        # ``default_suppressed`` fails closed to not-suppressed.
        mode = server_data.get("mode", MCP_MODE_ALWAYS)
        if not isinstance(mode, str) or mode not in _VALID_MODES:
            log.warning(
                f"MCP server {name!r}: unknown mode {mode!r}; "
                f"expected one of {sorted(_VALID_MODES)}. Using {MCP_MODE_ALWAYS!r}."
            )
            mode = MCP_MODE_ALWAYS
        default_suppressed = server_data.get("default_suppressed", False)
        if not isinstance(default_suppressed, bool):
            log.warning(f"MCP server {name!r}: default_suppressed must be a boolean; treating as not suppressed")
            default_suppressed = False
        if default_suppressed:
            mode = MCP_MODE_ON_DEMAND

        description = server_data.get("description", "")
        if not isinstance(description, str):
            log.warning(f"MCP server {name!r}: description must be a string; ignoring")
            description = ""

        configs.append(
            MCPServerConfig(
                name=name,
                type=server_type,
                command=server_data.get("command", ""),
                args=server_data.get("args", []),
                env=server_data.get("env", {}),
                cwd=cwd,
                url=server_data.get("url", ""),
                headers=server_data.get("headers", {}),
                timeout=server_data.get("timeout", 30000),
                protocol=protocol,
                enabled=enabled,
                required=required,
                mode=mode,
                description=description,
            )
        )

    log.info(f"Loaded {len(configs)} MCP server config(s): {[c.name for c in configs]}")
    return configs


def mcp_config_path(config) -> Path:
    """Path to the agent's mcp_servers.json."""
    return config.agent_path / "mcp_servers.json"


def _write_json_atomic(path: Path, data) -> None:
    """Write human-readable JSON through a temp file so readers never see a torn file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def set_server_enabled(config, server_name: str, enabled: bool) -> None:
    """Persist a server's global ``enabled`` flag in mcp_servers.json (#2263).

    Reads and rewrites only the raw JSON so env-var placeholders and every
    other field/secret stay byte-for-byte intact. Raises KeyError when the
    server is not configured and ValueError when the file is malformed.
    """
    path = mcp_config_path(config)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise KeyError(server_name) from None
    except (json.JSONDecodeError, OSError) as exc:
        raise ValueError(f"could not read {path.name}: {exc}") from exc

    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or not isinstance(servers.get(server_name), dict):
        raise KeyError(server_name)
    servers[server_name]["enabled"] = bool(enabled)
    _write_json_atomic(path, data)


async def set_server_enabled_live(config, registry, server_name: str, enabled: bool) -> None:
    """Persist and apply a global enable/disable without restarting (#2263).

    The live registry disconnects a disabled server in the task that owns its
    connection (see ``disconnect_server``) and starts a tracked replacement
    connection when re-enabled.
    """
    configs = {cfg.name: cfg for cfg in load_mcp_config(config)}
    if server_name not in configs:
        raise KeyError(server_name)
    set_server_enabled(config, server_name, enabled)

    if registry is None:
        return

    state = registry.servers.get(server_name)
    if state is None:
        registry.servers[server_name] = MCPServerState(config=configs[server_name])
        state = registry.servers[server_name]
    state.config = dataclasses.replace(state.config, enabled=enabled)

    if enabled:
        registry.start_connect_server(state.config)
        return

    await registry.disconnect_server(server_name)
    # disconnect_server reports DISCONNECTED; disabled is the distinct,
    # user-requested state mcp_status and the web UI surface.
    state.status = ConnState.DISABLED
    state.error = None
    state.settled_event.set()


# -- Tool namespacing ----------------------------------------------------------


def _normalize_server_segment(server_name: str) -> str:
    """Normalize a server name for use in namespaced tool identifiers.

    Hyphens are replaced with underscores. This is a workaround for
    Gemini, which normalizes hyphens to underscores at the function-call
    serialization layer — a tool registered as ``mcp__foo-bar__baz``
    would be emitted as ``mcp__foo_bar__baz`` and fail to route. By
    advertising underscored names up-front, every provider can
    round-trip the identifier.

    The *actual* MCP SDK server name (used for calls via
    ``session.call_tool``) is preserved separately — this only affects
    the identifier seen by the LLM.
    """
    return server_name.replace("-", "_")


def _namespace_tool(server_name: str, tool_name: str) -> str:
    """Create a namespaced tool name: mcp__<server>__<tool>.

    The server segment is normalized (hyphens → underscores) for
    provider-compatibility; see ``_normalize_server_segment``.
    """
    return f"mcp__{_normalize_server_segment(server_name)}__{tool_name}"


def parse_mcp_tool_name(name: str) -> tuple[str, str] | None:
    """Parse an ``mcp__<server>__<tool>`` name into (server, tool).

    The returned server segment is the normalized form
    (hyphens replaced with underscores) as advertised by
    ``_namespace_tool``. It will not match an original MCP server name if
    the server had hyphens; callers that need the original server name
    should look it up via the registry.

    Returns None if the name doesn't match the mcp__<server>__<tool>
    pattern (non-MCP names, or missing/empty segments). This is the single
    parse helper for MCP tool identifiers — use it instead of ad-hoc
    ``name.split("__", 2)``.
    """
    if not name.startswith("mcp__"):
        return None
    rest = name[5:]  # after "mcp__"
    parts = rest.split("__", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return parts[0], parts[1]


def _convert_tool_definition(server_name: str, mcp_tool) -> dict:
    """Convert an MCP tool definition to OpenAI-style tool definition.

    mcp_tool can be a dict or an SDK Tool object (has .name, .description,
    .input_schema / .inputSchema).
    """
    name = _ga(mcp_tool, "name", "")
    description = _ga(mcp_tool, "description", "")
    input_schema = _ga(mcp_tool, "inputSchema", {"type": "object", "properties": {}})

    return {
        "type": "function",
        "function": {
            "name": _namespace_tool(server_name, name),
            "description": description or f"MCP tool from {server_name}",
            "parameters": input_schema,
        },
    }


# Root keywords that keep an object schema open even alongside
# ``additionalProperties: false``; a schema using any of them is never
# rejected locally (#2439).
_OPEN_ROOT_SCHEMA_KEYS = frozenset({"anyOf", "oneOf", "allOf", "$ref", "patternProperties"})


def _closed_schema_violation(parameters, arguments) -> str | None:
    """Check ``arguments`` against an MCP tool's JSON Schema before dispatch.

    Returns a human-readable violation message when the arguments break a
    *closed* schema — a missing ``required`` key, or an undeclared key under
    ``additionalProperties: false`` — and ``None`` otherwise.

    Fail-open by design: non-dict inputs, schemas that are not closed object
    schemas, and root-level open combinators
    (``anyOf``/``oneOf``/``allOf``/``$ref``/``patternProperties``) pass
    through to the remote server untouched.
    """
    if not isinstance(parameters, dict) or not isinstance(arguments, dict):
        return None
    if any(key in parameters for key in _OPEN_ROOT_SCHEMA_KEYS):
        return None

    props = parameters.get("properties")
    props = props if isinstance(props, dict) else {}

    problems = []

    required = parameters.get("required")
    if isinstance(required, list):
        missing = [key for key in required if isinstance(key, str) and key not in arguments]
        if missing:
            details = []
            for key in missing:
                spec = props.get(key)
                choices = spec.get("enum") if isinstance(spec, dict) else None
                if isinstance(choices, list) and choices:
                    details.append(f"{key!r} (allowed: {', '.join(str(c) for c in choices)})")
                else:
                    details.append(repr(key))
            problems.append(f"missing required argument(s) {', '.join(details)}")

    if parameters.get("additionalProperties") is False:
        unknown = sorted(key for key in arguments if key not in props)
        if unknown:
            valid = ", ".join(sorted(props)) if props else "(none)"
            problems.append(
                f"argument(s) {', '.join(repr(k) for k in unknown)} not declared by this "
                f"closed schema (valid properties: {valid})"
            )

    if not problems:
        return None
    return "; ".join(problems) + ". Fix the argument shape and retry."


def _decode_media(item, label: str, count: int, default_mime: str, default_ext: str):
    """Decode a base64 media item into a media attachment dict and text placeholder.

    Returns (media_dict, placeholder_text).
    """
    data_str = _ga(item, "data", "")
    mime_type = _ga(item, "mimeType", "") or default_mime
    ext = mimetypes.guess_extension(mime_type) or default_ext

    try:
        data = base64.b64decode(data_str)
    except Exception:
        data = data_str.encode() if isinstance(data_str, str) else data_str

    filename = f"mcp-{label}-{count}{ext}"
    attachment = {
        "type": "file",
        "filename": filename,
        "data": data,
        "content_type": mime_type,
    }
    placeholder = f"[file attached: {filename} ({mime_type}) — will appear as an attachment on your reply]"
    return attachment, placeholder


_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")


def _annotate_relative_file_links(text: str, base_dir: str | None) -> str:
    """Append the absolute path of files named by relative markdown links.

    MCP tools that write files (Playwright screenshots, traces, PDFs) often
    report a link relative to their working directory. The agent should not
    have to guess where that is or search for the file afterwards (#2078).
    Only targets that resolve to an existing file inside ``base_dir`` are
    annotated; URLs and absolute paths pass through untouched.
    """
    if not base_dir:
        return text
    base = Path(base_dir).resolve()
    absolute_paths: list[str] = []
    seen: set[str] = set()
    for match in _MARKDOWN_LINK_RE.finditer(text):
        target = match.group(1).strip()
        if not target or "://" in target or target.startswith(("#", "/", "mailto:", "tel:", "data:")):
            continue
        try:
            resolved = (base / unquote(target)).resolve()
            resolved.relative_to(base)
        except (OSError, ValueError):
            continue
        if not resolved.is_file():
            continue
        path = str(resolved)
        if path not in seen:
            seen.add(path)
            absolute_paths.append(path)
    if not absolute_paths:
        return text
    return text + "\n" + "\n".join(f"- Absolute path: {path}" for path in absolute_paths)


def _convert_mcp_response(result, *, base_dir: str | None = None):
    """Convert an MCP tools/call response to a ToolResult.

    Handles text, image/audio media, and errors.
    Returns a ToolResult with text and optional media attachments.
    ``base_dir`` lets file-writing tools report absolute output paths.
    """
    from .media import ToolResult

    is_error = _ga(result, "isError", False)
    content = _ga(result, "content", [])

    parts = []
    media = []
    img_count = 0
    audio_count = 0

    for item in content:
        item_type = _ga(item, "type", "")
        text = _ga(item, "text", "")

        if item_type == "text":
            parts.append(text)
        elif item_type == "image":
            img_count += 1
            attachment, placeholder = _decode_media(item, "image", img_count, "image/png", ".png")
            media.append(attachment)
            parts.append(placeholder)
        elif item_type == "audio":
            audio_count += 1
            attachment, placeholder = _decode_media(item, "audio", audio_count, "audio/wav", ".wav")
            media.append(attachment)
            parts.append(placeholder)
        else:
            parts.append(f"[{item_type}: unsupported content type]")

    text = "\n".join(parts) if parts else "(no content)"
    if not parts:
        structured = _ga(result, "structuredContent")
        if structured is not None:
            text = json.dumps(structured, indent=2, default=str)

    if is_error:
        return ToolResult(text=f"[error: {text}]", media=media)
    return ToolResult(text=_annotate_relative_file_links(text, base_dir), media=media)


def _convert_resource_response(result):
    """Convert an MCP resources/read response to a ToolResult.

    Handles TextResourceContents and BlobResourceContents.
    Returns a ToolResult with text and optional media attachments.
    """
    from .media import ToolResult

    contents = _ga(result, "contents", [])

    parts = []
    media = []
    blob_count = 0

    for item in contents:
        item_text = _ga(item, "text")
        item_blob = _ga(item, "blob")
        item_uri = _ga(item, "uri", "")
        if not isinstance(item_uri, str):
            item_uri = str(item_uri)
        item_mime = _ga(item, "mimeType", "") or ""

        if item_text is not None:
            parts.append(item_text)
        elif item_blob is not None:
            mime_type = item_mime or "application/octet-stream"
            ext = mimetypes.guess_extension(mime_type) or ".bin"
            try:
                data = base64.b64decode(item_blob)
            except Exception:
                data = item_blob.encode() if isinstance(item_blob, str) else item_blob

            blob_count += 1
            filename = f"mcp-resource-{blob_count}{ext}"
            media.append(
                {
                    "type": "file",
                    "filename": filename,
                    "data": data,
                    "content_type": mime_type,
                }
            )
            parts.append(f"[file attached: {filename} ({mime_type}) — will appear as an attachment on your reply]")
        else:
            parts.append(f"[unsupported resource content from {item_uri}]")

    text = "\n".join(parts) if parts else "(no content)"
    return ToolResult(text=text, media=media)


def _convert_prompt_response(result):
    """Convert an MCP prompts/get response to a text string.

    The result contains .messages — a list of PromptMessage objects
    with .role and .content. Converts to a readable text block.
    """
    messages = _ga(result, "messages", [])

    parts = []
    for msg in messages:
        role = _ga(msg, "role", "unknown")
        content = _ga(msg, "content", {})

        # Content can be TextContent, ImageContent, EmbeddedResource, or a dict
        if isinstance(content, dict):
            text = content.get("text", str(content))
        elif hasattr(content, "text"):
            text = content.text
        elif isinstance(content, str):
            text = content
        else:
            content_type = getattr(content, "type", type(content).__name__)
            text = f"({content_type} content)"

        parts.append(f"[{role}]: {text}")

    return "\n".join(parts) if parts else "(no messages)"


# -- Exceptions ----------------------------------------------------------------


class MCPReadinessError(RuntimeError):
    """Base error for MCP readiness policy failures."""


class MCPTimeoutError(MCPReadinessError):
    """Raised when waiting for required MCP servers times out."""


class MCPConnectionError(MCPReadinessError):
    """Raised when a required MCP server fails to connect."""


def _find_mcp_error(exc: BaseException) -> BaseException | None:
    """Find an MCPError inside the task-group ExceptionGroups the SDK raises."""
    from mcp.shared.exceptions import MCPError

    if isinstance(exc, MCPError):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            found = _find_mcp_error(sub)
            if found is not None:
                return found
    return None


def _is_modern_only_error(exc: BaseException) -> bool:
    """Whether an initialize failure is positive evidence of a modern-only server.

    MCP revision 2026-07-28 servers reject the legacy handshake with -32022
    and a ``supported`` list. Only that signal triggers the step-up; method
    errors, timeouts, and transport failures keep the legacy verdict.
    """
    from mcp.shared.exceptions import MCPError
    from mcp.types import UNSUPPORTED_PROTOCOL_VERSION, UnsupportedProtocolVersionErrorData
    from mcp.types.version import MODERN_PROTOCOL_VERSIONS
    from pydantic import ValidationError

    if not isinstance(exc, MCPError) or exc.code != UNSUPPORTED_PROTOCOL_VERSION:
        return False

    data = getattr(getattr(exc, "error", None), "data", None)
    try:
        supported = UnsupportedProtocolVersionErrorData.model_validate(data).supported
    except (TypeError, ValidationError):
        # -32022 without a parsable version list still names a revision we do
        # not speak; let the modern probe settle it.
        return True
    return any(version in MODERN_PROTOCOL_VERSIONS for version in supported)


# -- MCP Registry --------------------------------------------------------------


class ConnState(Enum):
    """Connection lifecycle state for an MCP server."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    FAILED = "failed"
    DISABLED = "disabled"


@dataclass
class MCPServerState:
    """Runtime state for a single MCP server connection."""

    config: MCPServerConfig
    status: ConnState = ConnState.DISCONNECTED
    session: Any = None  # ClientSession when connected
    capabilities: Any = None  # ServerCapabilities from initialize()
    tools: dict = field(default_factory=dict)  # namespaced_name -> callable
    tool_definitions: list = field(default_factory=list)  # OpenAI-style defs
    resources: list = field(default_factory=list)  # from list_resources()
    resource_templates: list = field(default_factory=list)  # from list_resource_templates()
    prompts: list = field(default_factory=list)  # from list_prompts()
    retry_count: int = 0
    last_retry_time: float = 0.0
    error: str | None = None
    settled_event: asyncio.Event = field(default_factory=asyncio.Event)
    _generation: int = 0
    _exit_stack: Any = None  # AsyncExitStack for managing context lifetimes
    # Set by disconnect_server to ask the owning connection task to close its
    # own exit stack. AnyIO cancel scopes must be exited by the task that
    # entered them (#2263), so teardown happens in the connection task.
    _stop_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def is_ready(self) -> bool:
        """Check if server is ready/connected."""
        return self.status == ConnState.CONNECTED


@contextlib.asynccontextmanager
async def _open_stdio_session(server_config: MCPServerConfig, message_handler, *, modern: bool):
    """Open a stdio ClientSession and complete the configured handshake."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    cwd = server_config.cwd or None
    if cwd:
        Path(cwd).mkdir(parents=True, exist_ok=True)
    params = StdioServerParameters(
        command=server_config.command,
        args=server_config.args,
        env={**os.environ, **server_config.env} if server_config.env else None,
        cwd=cwd,
    )
    session_kwargs = {"message_handler": message_handler} if message_handler else {}
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream, **session_kwargs) as session:
            if modern:
                await session.discover()
            else:
                await session.initialize()
            yield session


@contextlib.asynccontextmanager
async def _open_http_session(server_config: MCPServerConfig, message_handler, *, modern: bool):
    """Open a Streamable HTTP ClientSession and complete the configured handshake."""
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    http_client = (
        # Mirror the SDK's transport defaults: short connect/write/pool waits,
        # long read waits for server-held response streams.
        httpx2.AsyncClient(headers=server_config.headers, timeout=httpx2.Timeout(30.0, read=300.0))
        if server_config.headers
        else None
    )
    session_kwargs = {"message_handler": message_handler} if message_handler else {}
    try:
        async with streamable_http_client(server_config.url, http_client=http_client) as (
            read_stream,
            write_stream,
        ):
            async with ClientSession(read_stream, write_stream, **session_kwargs) as session:
                if modern:
                    await session.discover()
                else:
                    await session.initialize()
                yield session
    finally:
        if http_client is not None:
            await http_client.aclose()


async def _completed_task() -> None:
    return None


async def _wait_settled(state: MCPServerState, owner: asyncio.Task) -> None:
    """Readiness waiter: return once an attempt settles or its owner ends.

    A superseded attempt's owner task is cancelled before it can set the
    shared settled event (the replacement already cleared it), so watching the
    owner as well keeps the returned task from leaking into the replacement.
    """
    settled = asyncio.create_task(state.settled_event.wait())
    try:
        await asyncio.wait({owner, settled}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if not settled.done():
            settled.cancel()
            try:
                await settled
            except asyncio.CancelledError:
                pass


class MCPRegistry:
    """Registry of MCP server connections and their tools."""

    def __init__(self, event_bus=None):
        self.servers: dict[str, MCPServerState] = {}
        self.event_bus = event_bus
        self._closed: bool = False
        self._connection_tasks: dict[str, asyncio.Task] = {}

    async def reprobe_failed(self) -> list[str]:
        """Re-attempt every FAILED server. Returns the names that recovered.

        `_maybe_reconnect` was previously reachable only from `_make_tool_caller`
        (#2023). A server that failed has no registered tools, so nothing ever
        called into it again -- a dead end with no code path that would notice
        the upstream came back. This makes recovery independent of someone
        calling a tool that no longer exists.

        Failures here are swallowed: a re-probe is opportunistic, and one bad
        server must not break the caller's turn.
        """
        if self._closed:
            return []
        recovered = []
        for name, state in list(self.servers.items()):
            if state.status != ConnState.FAILED:
                continue
            try:
                if await self._maybe_reconnect(name):
                    recovered.append(name)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("MCP re-probe of %r raised: %s", name, exc)
        return recovered

    def start_reprobe_failed(self) -> asyncio.Task | None:
        """Schedule `reprobe_failed` in the background for a sync caller.

        The per-turn tool reconcile is synchronous, so it schedules rather than
        awaiting. Returns the task, or None when there is nothing to probe.
        """
        if self._closed:
            return None
        if not any(s.status == ConnState.FAILED for s in self.servers.values()):
            return None
        task = asyncio.create_task(self.reprobe_failed(), name="mcp-reprobe-failed")

        def _log(t):
            try:
                done = t.result()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.debug("MCP re-probe task raised: %s", exc)
                return
            if done:
                log.info("MCP servers recovered by re-probe: %s", ", ".join(done))

        task.add_done_callback(_log)
        return task

    def get_tools(self, exclude_servers: set[str] | frozenset[str] | None = None) -> dict:
        """Return all MCP tools as {namespaced_name: async_callable}.

        ``exclude_servers`` drops conversation-suppressed servers (#2263)
        without touching the shared registry state other conversations use.
        """
        tools = {}
        for name, state in self.servers.items():
            if exclude_servers and name in exclude_servers:
                continue
            if state.status == ConnState.CONNECTED:
                tools.update(state.tools)
        return tools

    def get_tool_definitions(self, exclude_servers: set[str] | frozenset[str] | None = None) -> list[dict]:
        """Return all MCP tool definitions in OpenAI format."""
        defs = []
        for name, state in self.servers.items():
            if exclude_servers and name in exclude_servers:
                continue
            if state.status == ConnState.CONNECTED:
                defs.extend(state.tool_definitions)
        return defs

    def server_for_tool(self, tool_name: str) -> str | None:
        """Return the server name owning ``tool_name``, or None if unknown."""
        for name, state in self.servers.items():
            if tool_name in state.tools:
                return name
        return None

    def server_summaries(self) -> list[dict]:
        """Status rows for the mcp_status tool and the web UI (#2263)."""
        rows = []
        for name, state in self.servers.items():
            definitions = state.tool_definitions
            schema = json.dumps(definitions, ensure_ascii=False, separators=(",", ":"))
            rows.append(
                {
                    "name": name,
                    "type": state.config.type,
                    "enabled": state.config.enabled,
                    "status": state.status.value,
                    "tool_count": len(state.tools),
                    "schema_bytes": len(schema.encode("utf-8")),
                }
            )
        return rows

    def get_resources(self) -> list[tuple[str, Any]]:
        """Return all MCP resources as (server_name, resource) tuples."""
        results = []
        for name, state in self.servers.items():
            if state.status == ConnState.CONNECTED:
                for res in state.resources:
                    results.append((name, res))
        return results

    def get_resource_templates(self) -> list[tuple[str, Any]]:
        """Return all MCP resource templates as (server_name, template) tuples."""
        results = []
        for name, state in self.servers.items():
            if state.status == ConnState.CONNECTED:
                for tmpl in state.resource_templates:
                    results.append((name, tmpl))
        return results

    def get_prompts(self) -> list[tuple[str, Any]]:
        """Return all MCP prompts as (server_name, prompt) tuples."""
        results = []
        for name, state in self.servers.items():
            if state.status == ConnState.CONNECTED:
                for prompt in state.prompts:
                    results.append((name, prompt))
        return results

    async def refresh_tools(self, server_name: str):
        """Re-discover tools for a connected server."""
        state = self.servers.get(server_name)
        if not state or state.status != ConnState.CONNECTED or not state.session:
            return

        try:
            tools_result = await state.session.list_tools()
            tools_list = tools_result.tools if hasattr(tools_result, "tools") else tools_result

            new_tools = {}
            new_defs = []
            for mcp_tool in tools_list:
                tool_def = _convert_tool_definition(server_name, mcp_tool)
                namespaced = tool_def["function"]["name"]
                tool_name = mcp_tool.name if hasattr(mcp_tool, "name") else mcp_tool["name"]
                new_tools[namespaced] = self._make_tool_caller(
                    server_name, tool_name, state.config.timeout, tool_def["function"]["parameters"]
                )
                new_defs.append(tool_def)

            # Atomic swap
            state.tools = new_tools
            state.tool_definitions = new_defs
            log.info(f"MCP server {server_name!r} tools refreshed: {len(new_tools)} tool(s)")
        except Exception as e:
            log.warning(f"MCP server {server_name!r}: failed to refresh tools: {e}")

    async def refresh_resources(self, server_name: str):
        """Re-discover resources for a connected server."""
        state = self.servers.get(server_name)
        if not state or state.status != ConnState.CONNECTED or not state.session:
            return
        if not state.capabilities or not getattr(state.capabilities, "resources", None):
            return

        try:
            res_result = await state.session.list_resources()
            state.resources = _extract_list(res_result, "resources")
            tmpl_result = await state.session.list_resource_templates()
            state.resource_templates = _extract_list(tmpl_result, "resourceTemplates")
            log.info(
                f"MCP server {server_name!r} resources refreshed: "
                f"{len(state.resources)} resource(s), {len(state.resource_templates)} template(s)"
            )
        except Exception as e:
            log.warning(f"MCP server {server_name!r}: failed to refresh resources: {e}")

    async def refresh_prompts(self, server_name: str):
        """Re-discover prompts for a connected server."""
        state = self.servers.get(server_name)
        if not state or state.status != ConnState.CONNECTED or not state.session:
            return
        if not state.capabilities or not getattr(state.capabilities, "prompts", None):
            return

        try:
            prompts_result = await state.session.list_prompts()
            state.prompts = _extract_list(prompts_result, "prompts")
            log.info(f"MCP server {server_name!r} prompts refreshed: {len(state.prompts)} prompt(s)")
        except Exception as e:
            log.warning(f"MCP server {server_name!r}: failed to refresh prompts: {e}")

    def _make_notification_handler(self, server_name: str):
        """Create a message_handler callback for a ClientSession.

        Handles ToolListChanged, ResourceListChanged, and PromptListChanged
        notifications by re-discovering the corresponding primitives.
        """

        async def handler(message):
            from mcp import types as _mcp_types

            # Stream errors arrive as Exception items; only notifications matter.
            if isinstance(message, Exception):
                return

            try:
                if isinstance(message, _mcp_types.ToolListChangedNotification):
                    await self.refresh_tools(server_name)
                elif isinstance(message, _mcp_types.ResourceListChangedNotification):
                    await self.refresh_resources(server_name)
                elif isinstance(message, _mcp_types.PromptListChangedNotification):
                    await self.refresh_prompts(server_name)
                else:
                    log.debug(f"MCP server {server_name!r}: unhandled notification {type(message).__name__}")
            except Exception as e:
                log.warning(f"MCP server {server_name!r}: notification handler error: {e}")

        return handler

    def _register_disabled(self, server_config: MCPServerConfig) -> None:
        """Expose a disabled server in status listings without connecting it."""
        name = server_config.name
        state = self.servers.get(name)
        if state is None:
            state = MCPServerState(config=server_config, status=ConnState.DISABLED)
            self.servers[name] = state
        else:
            state.config = server_config
            state.status = ConnState.DISABLED
            state.error = None
        state.tools.clear()
        state.tool_definitions.clear()
        state.resources.clear()
        state.resource_templates.clear()
        state.prompts.clear()
        state.settled_event.set()

    def start_connect_server(self, server_config: MCPServerConfig) -> asyncio.Task:
        """Start connecting to a single MCP server in the background.

        Returns a readiness task that completes once the attempt has settled
        (connected, failed, or disabled). The actual connection is owned by a
        separate long-lived task stored in ``_connection_tasks`` so the task
        that entered the transport's AnyIO cancel scopes also exits them when
        the server is disconnected (#2263).
        """
        name = server_config.name
        state = self.servers.get(name)
        if state is None:
            state = MCPServerState(config=server_config, status=ConnState.CONNECTING)
            self.servers[name] = state
        else:
            state.config = server_config
            state.status = ConnState.CONNECTING
            state.error = None
            state.settled_event.clear()
            state._stop_event = asyncio.Event()

        if not server_config.enabled:
            self._register_disabled(server_config)
            return asyncio.create_task(_completed_task(), name=f"mcp-ready-{name}")

        # Increment generation counter so old in-flight attempts cannot clobber replacement
        state._generation += 1
        gen = state._generation

        # Cancel existing task for this server if one is still running
        existing_task = self._connection_tasks.get(name)
        if existing_task and not existing_task.done() and existing_task is not asyncio.current_task():
            existing_task.cancel()

        task = asyncio.create_task(
            self._connect_server_wrapper(server_config, gen),
            name=f"mcp-connect-{name}",
        )
        self._connection_tasks[name] = task

        def _cleanup(t):
            if self._connection_tasks.get(name) is t:
                self._connection_tasks.pop(name, None)

        task.add_done_callback(_cleanup)
        return asyncio.create_task(_wait_settled(state, task), name=f"mcp-ready-{name}")

    async def _connect_server_wrapper(self, server_config: MCPServerConfig, gen: int):
        try:
            await self.connect_server(server_config, generation=gen, hold_open=True)
        except asyncio.CancelledError:
            log.debug("MCP connection task for %r cancelled", server_config.name)
            raise

    def start_connect_all(self, configs: list[MCPServerConfig]) -> list[asyncio.Task]:
        """Start connecting all configured MCP servers concurrently in the background."""
        if self._closed:
            log.debug("MCPRegistry is closed; not starting connections")
            return []
        ready = []
        for cfg in configs:
            if not cfg.enabled:
                self._register_disabled(cfg)
                ready.append(asyncio.create_task(_completed_task(), name=f"mcp-ready-{cfg.name}"))
                continue
            ready.append(self.start_connect_server(cfg))
        return ready

    async def connect_server(
        self,
        server_config: MCPServerConfig,
        generation: int | None = None,
        *,
        hold_open: bool = False,
    ):
        """Connect to a single MCP server and discover its tools.

        ``hold_open`` keeps this coroutine (and therefore the task that entered
        the transport contexts) alive until ``disconnect_server`` sets the
        server's stop event, so AnyIO cancel scopes are always exited by their
        owning task (#2263). Direct callers that connect and disconnect from
        the same task can leave it False.
        """
        name = server_config.name
        state = self.servers.get(name)
        if self._closed:
            log.debug("MCPRegistry is closed; skipping connection to %r", name)
            if state:
                state.status = ConnState.DISCONNECTED
                state.settled_event.set()
            return

        if not server_config.enabled:
            self._register_disabled(server_config)
            return

        if state is None:
            state = MCPServerState(config=server_config, status=ConnState.CONNECTING)
            self.servers[name] = state
        else:
            state.config = server_config
            state.status = ConnState.CONNECTING
            state.error = None
            state.settled_event.clear()

        if generation is None:
            state._generation += 1
            gen = state._generation
        else:
            gen = generation

        if self.event_bus:
            try:
                await self.event_bus.publish({"type": "mcp_server_connecting", "server": name})
            except Exception as e:
                log.debug("failed to publish mcp_server_connecting: %s", e)

        exit_stack = contextlib.AsyncExitStack()
        try:
            state._exit_stack = exit_stack
            await exit_stack.__aenter__()

            if self._closed or state._generation != gen:
                await exit_stack.__aexit__(None, None, None)
                if state._generation == gen:
                    state._exit_stack = None
                    state.status = ConnState.DISCONNECTED
                    state.settled_event.set()
                return

            message_handler = self._make_notification_handler(name)

            if server_config.type == "stdio":
                session = await self._connect_stdio(exit_stack, server_config, message_handler)
            elif server_config.type == "http":
                session = await self._connect_http(exit_stack, server_config, message_handler)
            else:
                log.warning(f"MCP server {name!r}: unknown type {server_config.type!r}")
                await exit_stack.__aexit__(None, None, None)
                if state._generation == gen:
                    state.status = ConnState.FAILED
                    state.error = f"unknown server type {server_config.type!r}"
                    state._exit_stack = None
                    state.settled_event.set()
                if self.event_bus:
                    try:
                        await self.event_bus.publish(
                            {"type": "mcp_server_failed", "server": name, "error": state.error or "unknown type"}
                        )
                    except Exception as exc:
                        log.debug("failed to publish mcp_server_failed: %s", exc)
                return

            if self._closed or state._generation != gen:
                await exit_stack.__aexit__(None, None, None)
                if state._generation == gen:
                    state._exit_stack = None
                    state.status = ConnState.DISCONNECTED
                    state.settled_event.set()
                return

            state.session = session

            # Store server capabilities for capability-aware discovery
            state.capabilities = session.server_capabilities

            # Discover tools
            tools_result = await session.list_tools()
            tools_list = tools_result.tools if hasattr(tools_result, "tools") else tools_result

            new_tools = {}
            new_defs = []
            for mcp_tool in tools_list:
                tool_def = _convert_tool_definition(name, mcp_tool)
                namespaced = tool_def["function"]["name"]
                tool_name = mcp_tool.name if hasattr(mcp_tool, "name") else mcp_tool["name"]

                # Build async callable wrapper (uses state.session, supports reconnect)
                new_tools[namespaced] = self._make_tool_caller(
                    name, tool_name, server_config.timeout, tool_def["function"]["parameters"]
                )
                new_defs.append(tool_def)

            state.tools = new_tools
            state.tool_definitions = new_defs

            # Discover resources if server supports them
            if state.capabilities and getattr(state.capabilities, "resources", None):
                try:
                    res_result = await session.list_resources()
                    state.resources = _extract_list(res_result, "resources")
                    tmpl_result = await session.list_resource_templates()
                    state.resource_templates = _extract_list(tmpl_result, "resourceTemplates")
                except Exception as e:
                    log.warning(f"MCP server {name!r}: failed to discover resources: {e}")

            # Discover prompts if server supports them
            if state.capabilities and getattr(state.capabilities, "prompts", None):
                try:
                    prompts_result = await session.list_prompts()
                    state.prompts = _extract_list(prompts_result, "prompts")
                except Exception as e:
                    log.warning(f"MCP server {name!r}: failed to discover prompts: {e}")

            if self._closed or state._generation != gen:
                await exit_stack.__aexit__(None, None, None)
                if state._generation == gen:
                    state._exit_stack = None
                    state.tools.clear()
                    state.tool_definitions.clear()
                    state.resources.clear()
                    state.resource_templates.clear()
                    state.prompts.clear()
                    state.status = ConnState.DISCONNECTED
                    state.settled_event.set()
                return

            state.status = ConnState.CONNECTED
            state.retry_count = 0
            state.error = None
            state.settled_event.set()

            if self.event_bus:
                try:
                    await self.event_bus.publish({"type": "mcp_server_connected", "server": name})
                except Exception as e:
                    log.debug("failed to publish mcp_server_connected: %s", e)

            log.info(
                f"MCP server {name!r} connected: {len(state.tools)} tool(s), "
                f"{len(state.resources)} resource(s), {len(state.prompts)} prompt(s)"
            )

            if hold_open:
                # Stay in this task so teardown can close the transport's AnyIO
                # scopes from the task that entered them (#2263).
                await state._stop_event.wait()
                await exit_stack.__aexit__(None, None, None)
                if state._generation == gen and state._exit_stack is exit_stack:
                    state._exit_stack = None
                    state.session = None
                    state.capabilities = None
                    state.tools.clear()
                    state.tool_definitions.clear()
                    state.resources.clear()
                    state.resource_templates.clear()
                    state.prompts.clear()
                    state.status = ConnState.DISCONNECTED
                    state.settled_event.set()
                    # disconnect_server publishes mcp_server_disconnected once
                    # it observes this task finish; publishing here too would
                    # duplicate the event (#2263).
                return

        except asyncio.CancelledError:
            log.debug(f"MCP server {name!r} connection cancelled")
            try:
                await exit_stack.__aexit__(None, None, None)
            except Exception as exc:
                log.debug("MCP server %r exit-stack cleanup failed: %s", name, exc)
            if state._generation == gen:
                if state._exit_stack is exit_stack:
                    state._exit_stack = None
                state.status = ConnState.DISCONNECTED
                state.settled_event.set()
            raise
        except BaseException as e:
            log.warning(f"MCP server {name!r} failed to connect: {e}")
            try:
                await exit_stack.__aexit__(None, None, None)
            except Exception as exc:
                log.debug("MCP server %r exit-stack cleanup failed: %s", name, exc)
            if state._generation == gen:
                state.status = ConnState.FAILED
                state.error = str(e)
                state.settled_event.set()
                if state._exit_stack is exit_stack:
                    state._exit_stack = None
            if self.event_bus:
                try:
                    await self.event_bus.publish({"type": "mcp_server_failed", "server": name, "error": str(e)})
                except Exception as exc:
                    log.debug("failed to publish mcp_server_failed: %s", exc)

    async def _connect_stdio(self, exit_stack, server_config, message_handler=None):
        """Connect to a stdio MCP server. Override in tests."""
        modern = server_config.protocol == PROTOCOL_MODERN
        return await exit_stack.enter_async_context(_open_stdio_session(server_config, message_handler, modern=modern))

    async def _connect_http(self, exit_stack, server_config, message_handler=None):
        """Connect to an HTTP MCP server. Override in tests.

        ``auto`` tries the legacy initialize handshake first, because the
        existing server fleet is legacy-only and a few servers mishandle an
        unknown ``server/discover``. A -32022 that names a modern revision is
        positive evidence of a modern-only server, so the connection is retried
        with discovery.
        """
        if server_config.protocol == PROTOCOL_MODERN:
            return await exit_stack.enter_async_context(_open_http_session(server_config, message_handler, modern=True))
        if server_config.protocol == PROTOCOL_LEGACY:
            return await exit_stack.enter_async_context(
                _open_http_session(server_config, message_handler, modern=False)
            )

        try:
            return await exit_stack.enter_async_context(
                _open_http_session(server_config, message_handler, modern=False)
            )
        except Exception as exc:
            mcp_error = _find_mcp_error(exc)
            if mcp_error is None or not _is_modern_only_error(mcp_error):
                raise
            log.info(
                "MCP server %r is modern-only; retrying with protocol %s",
                server_config.name,
                PROTOCOL_MODERN,
            )

        return await exit_stack.enter_async_context(_open_http_session(server_config, message_handler, modern=True))

    def _make_tool_caller(self, server_name, tool_name, timeout_ms, parameters=None):
        """Create an async callable that invokes an MCP tool.

        Uses the server state's current session, supporting auto-reconnect.

        When ``parameters`` (the tool's registered JSON Schema) is provided,
        arguments that violate a closed schema — missing ``required`` keys or
        undeclared keys under ``additionalProperties: false`` — are rejected
        locally before any MCP RPC is issued (#2439).
        """
        timeout_s = timeout_ms / 1000

        async def call_tool(arguments):
            from .media import ToolResult

            violation = _closed_schema_violation(parameters, arguments)
            if violation:
                return ToolResult(text=f"[error: MCP tool {tool_name} on {server_name}: {violation}]")

            # Try auto-reconnect if server is down
            if not await self._maybe_reconnect(server_name):
                return ToolResult(text=f"[error: MCP server {server_name} is not available]")

            state = self.servers.get(server_name)
            if not state or not state.session:
                return ToolResult(text=f"[error: MCP server {server_name} has no active session]")

            try:
                result = await asyncio.wait_for(
                    state.session.call_tool(tool_name, arguments),
                    timeout=timeout_s,
                )
                # A successful call proves the connection is healthy, so the
                # failure budget is consecutive, not a lifetime quota (#2023).
                # Without this, three transient failures spread across a day
                # would permanently retire a server that has been fine since.
                state.retry_count = 0
                return _convert_mcp_response(result, base_dir=state.config.cwd or None)
            except asyncio.TimeoutError:
                return ToolResult(text=f"[error: MCP tool {tool_name} on {server_name} timed out after {timeout_s}s]")
            except Exception as e:
                # Mark server as failed for auto-restart on next call
                if state:
                    state.status = ConnState.FAILED
                return ToolResult(text=f"[error: MCP tool {tool_name} on {server_name} failed: {e}]")

        return call_tool

    async def _maybe_reconnect(self, server_name: str) -> bool:
        """Check if a server needs reconnection and attempt it.

        Returns True if the server is connected (or was reconnected).

        The failure budget is a *cooldown*, not a lifetime verdict (#2023).
        ``max_retries`` bounds how many attempts may be spent inside one
        ``_RETRY_WINDOW_S`` window; once the window passes, the counter is
        forgiven and reconnection is attempted again. A server that fails three
        times over a morning must not stay retired all afternoon while being
        healthy since -- which is exactly what happened to autofile.
        """
        state = self.servers.get(server_name)
        if not state:
            return False

        if not state.config.enabled or state.status == ConnState.DISABLED:
            return False

        if state.status == ConnState.CONNECTED:
            return True

        now = time.monotonic()

        # Forgive failures that have aged out of the retry window. This is what
        # keeps the budget consecutive rather than cumulative.
        if state.retry_count and now - state.last_retry_time >= _RETRY_WINDOW_S:
            log.info(
                "MCP server %r: retry window elapsed, forgiving %d prior failure(s)",
                server_name,
                state.retry_count,
            )
            state.retry_count = 0

        if state.retry_count >= _MAX_RETRIES_PER_WINDOW:
            return False

        # Check backoff timing
        backoff = min(2**state.retry_count, 8)
        if state.retry_count and now - state.last_retry_time < backoff:
            return False

        # Attempt reconnection
        log.info(
            "Attempting reconnection for MCP server %r (attempt %d/%d in this window)",
            server_name,
            state.retry_count + 1,
            _MAX_RETRIES_PER_WINDOW,
        )
        state.last_retry_time = now

        # Disconnect first if there's stale state
        await self.disconnect_server(server_name)

        # Reconnect
        await self.connect_server(state.config)

        new_state = self.servers.get(server_name)
        if new_state and new_state.status == ConnState.CONNECTED:
            log.info(f"MCP server {server_name!r} reconnected successfully")
            return True

        # Increment retry count (connect_server resets it on success,
        # so we only get here on failure)
        if new_state:
            new_state.retry_count = state.retry_count + 1
        return False

    async def connect_all(self, configs: list[MCPServerConfig], wait: bool = True):
        """Connect to all configured MCP servers (in parallel)."""
        tasks = self.start_connect_all(configs)
        if wait and tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        connected = sum(1 for s in self.servers.values() if s.status == ConnState.CONNECTED)
        failed = sum(1 for s in self.servers.values() if s.status == ConnState.FAILED)
        connecting = sum(1 for s in self.servers.values() if s.status == ConnState.CONNECTING)
        total_tools = sum(len(s.tools) for s in self.servers.values())
        log.info(f"MCP: {connected} connected, {connecting} connecting, {failed} failed, {total_tools} tool(s)")

    async def wait_for_server(self, name: str, timeout: float | None = 30.0) -> bool:
        """Wait for a single MCP server to connect or fail within deadline.

        Raises:
            MCPReadinessError: If the server is not configured.
            MCPTimeoutError: If the server does not settle before timeout.
            MCPConnectionError: If the server fails to connect.
        """
        state = self.servers.get(name)
        if not state:
            raise MCPReadinessError(f"Required MCP server {name!r} is not configured")

        if state.status == ConnState.CONNECTED:
            return True
        if state.status == ConnState.FAILED:
            raise MCPConnectionError(
                f"Required MCP server {name!r} failed to connect: {state.error or 'connection failed'}"
            )

        try:
            if timeout is not None:
                await asyncio.wait_for(state.settled_event.wait(), timeout=timeout)
            else:
                await state.settled_event.wait()
        except asyncio.TimeoutError:
            raise MCPTimeoutError(f"Required MCP server {name!r} timed out waiting for connection after {timeout}s")

        if state.status == ConnState.CONNECTED:
            return True
        raise MCPConnectionError(
            f"Required MCP server {name!r} failed to connect: {state.error or 'connection failed'}"
        )

    async def wait_for_servers(self, names: list[str] | set[str], timeout: float = 30.0) -> dict[str, bool]:
        """Wait for declared server dependencies concurrently within deadline.

        Does not wait on unmentioned slow servers.
        Raises MCPReadinessError/MCPTimeoutError/MCPConnectionError on failure.
        """
        if not names:
            return {}

        results = await asyncio.gather(
            *(self.wait_for_server(name, timeout=timeout) for name in names),
            return_exceptions=False,
        )
        return dict(zip(names, results))

    async def disconnect_server(self, name: str):
        """Disconnect a single MCP server.

        Connected servers are stopped gracefully: the owning connection task
        wakes from its stop event and closes its own AsyncExitStack. In-flight
        connection attempts are cancelled so they cannot keep running after
        teardown. Both paths keep AnyIO cancel-scope exit in the owning task
        (#2263).
        """
        state = self.servers.get(name)
        if state:
            state._stop_event.set()

        task = self._connection_tasks.pop(name, None)
        if task and not task.done():
            if not state or state.status != ConnState.CONNECTED:
                task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception) as exc:
                log.debug("MCP server %r connection task ended with %r", name, exc)

        if not state:
            return

        # Fallback for stacks entered outside a tracked connection task (direct
        # connect_server calls and manually constructed test states).
        if state._exit_stack:
            try:
                await state._exit_stack.__aexit__(None, None, None)
            except asyncio.CancelledError:
                log.debug(f"MCP server {name!r} disconnect cancelled")
            except Exception as e:
                log.debug(f"Error closing MCP server {name!r}: {e}")
            state._exit_stack = None

        state.session = None
        state.capabilities = None
        state.tools.clear()
        state.tool_definitions.clear()
        state.resources.clear()
        state.resource_templates.clear()
        state.prompts.clear()
        state.status = ConnState.DISCONNECTED
        state.settled_event.set()
        log.info(f"MCP server {name!r} disconnected")
        if self.event_bus:
            try:
                await self.event_bus.publish({"type": "mcp_server_disconnected", "server": name})
            except Exception as exc:
                log.debug("failed to publish mcp_server_disconnected: %s", exc)

    async def disconnect_all(self):
        """Cancel in-flight connection tasks and disconnect all servers with a timeout."""
        self._closed = True

        # 1. Cancel and drain all in-flight connection tasks
        active_tasks = [t for t in self._connection_tasks.values() if not t.done()]
        for t in active_tasks:
            t.cancel()
        if active_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*active_tasks, return_exceptions=True),
                    timeout=5.0,
                )
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        self._connection_tasks.clear()

        # 2. Disconnect any connected servers
        try:
            await asyncio.wait_for(
                self._disconnect_all_inner(),
                timeout=5.0,
            )
        except asyncio.TimeoutError:
            log.warning("MCP disconnect timed out after 5s")
        except asyncio.CancelledError:
            log.debug("MCP disconnect cancelled during shutdown")

    async def _disconnect_all_inner(self):
        for name in list(self.servers.keys()):
            await self.disconnect_server(name)


# Module-level global registry
_registry: MCPRegistry | None = None


def get_registry() -> MCPRegistry | None:
    """Return the global MCP registry, or None if not initialized."""
    return _registry


async def init_mcp(config, event_bus=None, wait: bool = False) -> MCPRegistry | None:
    """Initialize the global MCP registry and start connecting servers."""
    global _registry
    configs = load_mcp_config(config)
    if not configs:
        log.info("No MCP servers configured")
        return None

    _registry = MCPRegistry(event_bus=event_bus)
    if wait:
        await _registry.connect_all(configs, wait=True)
    else:
        _registry.start_connect_all(configs)
    return _registry


async def shutdown_mcp():
    """Shut down the global MCP registry."""
    global _registry
    if _registry:
        reg = _registry
        _registry = None
        await reg.disconnect_all()

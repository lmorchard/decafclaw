"""MCP management tools — status, resources, prompts, restart."""

import asyncio
import logging
from typing import TYPE_CHECKING

from decafclaw.media import ToolResult

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)


async def tool_mcp_status(ctx: "Context", action: str = "status", server: str = "") -> str | ToolResult:
    """Show MCP server status, toggle servers globally or per conversation, or restart."""
    from decafclaw.mcp_client import ConnState, get_registry

    log.info(f"[tool:mcp_status] action={action} server={server}")

    registry = get_registry()

    if action == "restart":
        return await _restart(ctx, registry, server)
    if action in ("disable", "enable"):
        return await _set_enabled(ctx, registry, server, action == "enable")
    if action in ("suppress", "unsuppress"):
        return _set_suppressed(ctx, registry, server, action == "suppress")

    # Default: status
    if not registry or not registry.servers:
        return "No MCP servers configured."

    from decafclaw.mcp_suppression import effective_suppressed_servers, load_suppressed_servers

    conv_id = ctx.key("")
    suppressed = load_suppressed_servers(ctx.config, conv_id)
    effective = effective_suppressed_servers(
        ctx.config,
        conv_id,
        registry=registry,
        agent_profile=getattr(ctx, "agent_profile", None),
    )

    lines = ["MCP Server Status:\n"]
    for name, state in registry.servers.items():
        tool_count = len(state.tools)
        resource_count = len(state.resources)
        template_count = len(state.resource_templates)
        prompt_count = len(state.prompts)

        parts = [f"{tool_count} tool(s)"]
        if resource_count or template_count:
            parts.append(f"{resource_count} resource(s)")
            if template_count:
                parts.append(f"{template_count} template(s)")
        if prompt_count:
            parts.append(f"{prompt_count} prompt(s)")
        counts_str = ", ".join(parts)

        status = state.status.value
        if state.status in (ConnState.NEEDS_AUTH, ConnState.FAILED):
            # A connection-level problem outranks the enable/suppression display
            # overrides below (#2575): an on_demand OAuth server in needs_auth
            # must still read as needs_auth (with its authorize URL) or as
            # failed, not as "on-demand (tools not loaded)". Hiding the problem
            # behind the on-demand label is exactly what stops the user from
            # reaching the authorize link.
            pass
        elif name in suppressed and state.config.enabled:
            status = "suppressed (this conversation)"
        elif name in effective and state.config.enabled:
            # On-demand server this conversation has not activated (#2381).
            status = "on-demand (tools not loaded; use tool_search or unsuppress)"
        lines.append(f"- **{name}** ({state.config.type}, {status}): {counts_str}")
        if state.status.value == "needs_auth":
            # An OAuth server the user must authorize in the web UI (#36).
            # This is how a Mattermost user gets to the link: the agent gives
            # it, and the notification reaches channels via the DM adapter.
            url = registry.oauth_authorize_url(name)
            if url:
                lines.append(f"  - authorize: {url}")

    return "\n".join(lines)


def _find_server(ctx: "Context", registry, server_name: str):
    """Resolve a configured server's config from the registry or disk."""
    from decafclaw.mcp_client import load_mcp_config

    if registry and server_name in registry.servers:
        return registry.servers[server_name].config
    for cfg in load_mcp_config(ctx.config):
        if cfg.name == server_name:
            return cfg
    return None


async def _set_enabled(ctx: "Context", registry, server_name: str, enabled: bool) -> ToolResult | str:
    """Persist and apply a global enable/disable without a daemon restart."""
    from decafclaw.mcp_client import set_server_enabled_live

    if not server_name:
        return ToolResult(text="[error: 'server' is required for enable/disable]")
    if _find_server(ctx, registry, server_name) is None:
        return ToolResult(text=f"[error: MCP server '{server_name}' not found]")
    try:
        await set_server_enabled_live(ctx.config, registry, server_name, enabled)
    except (KeyError, ValueError, OSError) as exc:
        return ToolResult(text=f"[error: could not update MCP config: {exc}]")
    if enabled:
        return f"MCP server '{server_name}' enabled; reconnecting."
    return f"MCP server '{server_name}' disabled and disconnected."


def _set_suppressed(ctx: "Context", registry, server_name: str, suppressed: bool) -> ToolResult | str:
    """Toggle a server's tools for this conversation only (#2263)."""
    from decafclaw.mcp_suppression import set_server_suppressed
    from decafclaw.tools.tool_registry import record_tool_promotions

    conv_id = ctx.key("")
    if not conv_id:
        return ToolResult(text="[error: per-conversation suppression needs a conversation id]")
    if not server_name:
        return ToolResult(text="[error: 'server' is required for suppress/unsuppress]")
    if _find_server(ctx, registry, server_name) is None:
        return ToolResult(text=f"[error: MCP server '{server_name}' not found]")
    set_server_suppressed(ctx.config, conv_id, server_name, suppressed)
    if suppressed:
        return f"MCP server '{server_name}' suppressed for this conversation."
    # Tail-append promotions (#2382): the restored server's tools enter the
    # active set at the tail in discovery order instead of being re-sorted
    # into the middle. Enumerated from the registry; a server known only on
    # disk (not connected yet) records nothing — its tools will be appended
    # once they connect and are fetched or unsuppressed again.
    if registry is not None:
        state = registry.servers.get(server_name)
        if state is not None:
            record_tool_promotions(
                ctx,
                {td.get("function", {}).get("name", "") for td in state.tool_definitions},
                "mcp_unsuppress",
            )
    return f"MCP server '{server_name}' restored for this conversation."


async def _restart(ctx: "Context", registry, server_name) -> str | ToolResult:
    """Restart MCP servers by scheduling a restart and reporting status.

    Due to anyio/asyncio cancel scope incompatibilities, MCP servers
    cannot be safely disconnected from within a tool call. Instead,
    we mark servers for reconnection — the auto-restart mechanism
    will reconnect them on the next tool call.

    For a full reload (all servers), we connect new servers without
    disconnecting old ones first, then swap the registry.
    """
    import decafclaw.mcp_client as _mcp
    from decafclaw.mcp_client import ConnState, MCPRegistry, load_mcp_config

    try:
        if server_name:
            if not registry or server_name not in registry.servers:
                return ToolResult(text=f"[error: MCP server '{server_name}' not found]")

            # Cancel and drain in-flight connection task if active
            task = getattr(registry, "_connection_tasks", {}).pop(server_name, None)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

            state = registry.servers[server_name]
            cfg = state.config

            # Disconnect previous session cleanly
            await registry.disconnect_server(server_name)

            # Start tracked replacement connection
            registry.start_connect_server(cfg)
            return f"MCP server '{server_name}' restarting."

        else:
            # Full reload: create a fresh registry and connect
            configs = load_mcp_config(ctx.config)
            if not configs:
                if registry:
                    await registry.disconnect_all()
                    _mcp._registry = None
                return "MCP servers reloaded: no servers configured."

            old_registry = registry
            new_registry = MCPRegistry(event_bus=ctx.event_bus, config=ctx.config)
            _mcp._registry = new_registry

            # Drain and disconnect the old registry to prevent task leakage
            if old_registry:
                await old_registry.disconnect_all()

            await new_registry.connect_all(configs)

            connected = sum(1 for s in new_registry.servers.values() if s.status == ConnState.CONNECTED)
            total_tools = sum(len(s.tools) for s in new_registry.servers.values())
            return f"MCP servers reloaded: {connected} connected, {total_tools} tool(s)"
    except BaseException as e:
        log.error(f"MCP restart failed: {e}", exc_info=True)
        return ToolResult(text=f"[error: MCP restart failed: {e}]")


async def tool_mcp_list_resources(ctx: "Context") -> str | ToolResult:
    """List all MCP resources and resource templates."""
    from decafclaw.mcp_client import _ga, get_registry

    registry = get_registry()
    if not registry:
        return "No MCP servers configured."

    resources = registry.get_resources()
    templates = registry.get_resource_templates()

    if not resources and not templates:
        return "No MCP resources available."

    lines = ["**MCP Resources:**\n"]

    if resources:
        for server_name, res in resources:
            uri = str(getattr(res, "uri", ""))
            name = getattr(res, "name", uri)
            desc = getattr(res, "description", "")
            mime = _ga(res, "mimeType", "")
            parts = [f"- **{server_name}** / `{uri}`"]
            if name and name != uri:
                parts.append(f" — {name}")
            if desc:
                parts.append(f": {desc}")
            if mime:
                parts.append(f" [{mime}]")
            lines.append("".join(parts))

    if templates:
        lines.append("\n**Resource Templates:**\n")
        for server_name, tmpl in templates:
            uri_tmpl = str(_ga(tmpl, "uriTemplate", ""))
            name = getattr(tmpl, "name", uri_tmpl)
            desc = getattr(tmpl, "description", "")
            parts = [f"- **{server_name}** / `{uri_tmpl}` (template)"]
            if name and name != uri_tmpl:
                parts.append(f" — {name}")
            if desc:
                parts.append(f": {desc}")
            lines.append("".join(parts))

    return "\n".join(lines)


async def tool_mcp_read_resource(ctx: "Context", server: str = "", uri: str = "") -> str | ToolResult:
    """Read a resource from an MCP server by URI."""
    import asyncio

    from decafclaw.mcp_client import ConnState, _convert_resource_response, get_registry

    if not server or not uri:
        return ToolResult(text="[error: both 'server' and 'uri' parameters are required]")

    registry = get_registry()
    if not registry:
        return ToolResult(text="[error: no MCP servers configured]")

    state = registry.servers.get(server)
    if not state:
        return ToolResult(text=f"[error: MCP server '{server}' not found]")
    if state.status != ConnState.CONNECTED or not state.session:
        return ToolResult(text=f"[error: MCP server '{server}' is not connected]")

    try:
        timeout_s = state.config.timeout / 1000
        result = await asyncio.wait_for(
            state.session.read_resource(uri),
            timeout=timeout_s,
        )
        return _convert_resource_response(result)
    except asyncio.TimeoutError:
        return ToolResult(text=f"[error: reading resource timed out after {timeout_s}s]")
    except Exception as e:
        return ToolResult(text=f"[error: failed to read resource: {e}]")


async def tool_mcp_list_prompts(ctx: "Context") -> str | ToolResult:
    """List all MCP prompts from connected servers."""
    from decafclaw.mcp_client import get_registry

    registry = get_registry()
    if not registry:
        return "No MCP servers configured."

    prompts = registry.get_prompts()
    if not prompts:
        return "No MCP prompts available."

    lines = ["**MCP Prompts:**\n"]
    for server_name, prompt in prompts:
        name = getattr(prompt, "name", "")
        desc = getattr(prompt, "description", "")
        args = getattr(prompt, "arguments", []) or []

        line = f"- **{server_name}** / `{name}`"
        if desc:
            line += f" — {desc}"
        lines.append(line)

        for arg in args:
            arg_name = getattr(arg, "name", "") if not isinstance(arg, dict) else arg.get("name", "")
            arg_desc = getattr(arg, "description", "") if not isinstance(arg, dict) else arg.get("description", "")
            arg_req = getattr(arg, "required", False) if not isinstance(arg, dict) else arg.get("required", False)
            req_str = "required" if arg_req else "optional"
            line = f"  - `{arg_name}` ({req_str})"
            if arg_desc:
                line += f": {arg_desc}"
            lines.append(line)

    return "\n".join(lines)


async def tool_mcp_get_prompt(
    ctx: "Context", server: str = "", name: str = "", arguments: dict | str | None = None
) -> str | ToolResult:
    """Get a prompt from an MCP server and return its messages."""
    import asyncio
    import json as _json

    from decafclaw.mcp_client import ConnState, _convert_prompt_response, get_registry

    if not server or not name:
        return ToolResult(text="[error: both 'server' and 'name' parameters are required]")

    registry = get_registry()
    if not registry:
        return ToolResult(text="[error: no MCP servers configured]")

    state = registry.servers.get(server)
    if not state:
        return ToolResult(text=f"[error: MCP server '{server}' not found]")
    if state.status != ConnState.CONNECTED or not state.session:
        return ToolResult(text=f"[error: MCP server '{server}' is not connected]")

    if arguments is None:
        args_dict = {}
    elif isinstance(arguments, dict):
        args_dict = arguments
    elif isinstance(arguments, str):
        try:
            parsed = _json.loads(arguments) if arguments else {}
        except _json.JSONDecodeError as e:
            return ToolResult(text=f"[error: arguments must be an object; invalid JSON: {e}]")
        if not isinstance(parsed, dict):
            return ToolResult(text=f"[error: arguments must be an object, got {type(parsed).__name__}]")
        args_dict = parsed
    else:
        return ToolResult(text=f"[error: arguments must be an object, got {type(arguments).__name__}]")

    try:
        timeout_s = state.config.timeout / 1000
        result = await asyncio.wait_for(
            state.session.get_prompt(name, args_dict or None),
            timeout=timeout_s,
        )
        text = _convert_prompt_response(result)
        return ToolResult(text=text)
    except asyncio.TimeoutError:
        return ToolResult(text=f"[error: getting prompt timed out after {timeout_s}s]")
    except Exception as e:
        return ToolResult(text=f"[error: failed to get prompt: {e}]")


# -- Registration -------------------------------------------------------------

TOOLS = {
    "mcp_status": tool_mcp_status,
    "mcp_list_resources": tool_mcp_list_resources,
    "mcp_read_resource": tool_mcp_read_resource,
    "mcp_list_prompts": tool_mcp_list_prompts,
    "mcp_get_prompt": tool_mcp_get_prompt,
}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "function": {
            "name": "mcp_status",
            "description": (
                "Show status of MCP servers, enable/disable them globally or for this conversation, "
                "or restart them. "
                "Use 'status' (default) to see servers and their tools, resources, and prompts. "
                "Use 'disable'/'enable' with a server to persist and apply the change live without a restart. "
                "Use 'suppress'/'unsuppress' with a server to hide its tools from this conversation only. "
                "Servers with mode on_demand load no tools until unsuppressed or fetched via tool_search. "
                "Use 'restart' to reconnect a specific server or reload all config. "
                "Restart also re-reads the MCP config file to pick up changes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "restart", "disable", "enable", "suppress", "unsuppress"],
                        "description": "Action to perform (default: status)",
                    },
                    "server": {
                        "type": "string",
                        "description": "Server name for targeted restart, enable/disable, or suppression.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "function": {
            "name": "mcp_list_resources",
            "description": (
                "List all resources and resource templates from connected MCP servers. "
                "Shows URI, name, description, and MIME type for each resource."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "function": {
            "name": "mcp_read_resource",
            "description": ("Read a resource from an MCP server by URI. Returns text content or binary attachments."),
            "parameters": {
                "type": "object",
                "properties": {
                    "server": {
                        "type": "string",
                        "description": "MCP server name",
                    },
                    "uri": {
                        "type": "string",
                        "description": "Resource URI to read",
                    },
                },
                "required": ["server", "uri"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "function": {
            "name": "mcp_list_prompts",
            "description": (
                "List all prompts from connected MCP servers. Shows name, description, and arguments for each prompt."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "function": {
            "name": "mcp_get_prompt",
            "description": (
                "Get a prompt from an MCP server and return its messages. "
                "The prompt may include templated content based on the arguments."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "server": {
                        "type": "string",
                        "description": "MCP server name",
                    },
                    "name": {
                        "type": "string",
                        "description": "Prompt name",
                    },
                    "arguments": {
                        "type": "object",
                        "description": "Object of prompt arguments (default: empty object)",
                    },
                },
                "required": ["server", "name"],
            },
        },
    },
]

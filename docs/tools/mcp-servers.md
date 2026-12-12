# MCP Server Support

DecafClaw connects to external [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) servers as tool, resource, and prompt providers.

## Configuration

Configure servers in `data/{agent_id}/mcp_servers.json` (Claude Code compatible format; supports `${VAR}` and `${VAR:-default}` env expansion):

```json
{
  "mcpServers": {
    "oblique-strategies": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "git+https://github.com/lmorchard/oblique-strategies-mcp", "oblique-strategies-mcp"]
    },
    "remote-api": {
      "type": "http",
      "url": "https://mcp.example.com/mcp",
      "headers": { "Authorization": "Bearer ${API_KEY}" }
    }
  }
}
```

- **Types**: `stdio` (`command`, `args`, `env`, `cwd`) and `http` (`url`, `headers`).
- **Optional fields**: `timeout` (ms, default `30000`), `enabled` (`true`), `required` (`false`), `env`, `cwd` (relative paths resolve inside the workspace), `protocol` (`"auto"` | `"2024-11-05"` | `"2026-07-28"`), and `mode`/`description` (see [On-demand servers](#on-demand-servers)).
- **`required`** declares a server reliable enough to gate a deploy — see [Deploy gating](#deploy-gating) below. Omitted means `false`.

### On-demand servers

A server with `"mode": "on_demand"` (or the equivalent `"default_suppressed": true`) keeps its tools out of the active tool payload until the conversation asks for them. This matters on large-window models: the percentage tool budget (`agent.tool_context_budget_pct`, capped by `agent.tool_context_budget_max_tokens`) would otherwise afford nearly every MCP server eagerly on turn zero, spending tens of thousands of schema tokens per turn on tools a conversation never calls.

An on-demand server is advertised compactly instead: suppressed servers appear in a one-line-per-server `<mcp_catalog>` system block (server name, `description`, tool count) so the model knows the capability exists. The conversation pulls a server in three ways:

- **`tool_search`** — a match fetches only the matching tools, not the whole server.
- **`mcp_status(action="unsuppress", server=...)`** — activates the whole server for the conversation (persisted as an `activated` entry in the per-conversation `mcp_suppression.json` sidecar, so later turns keep the tools).
- **Specialist profiles** (`agents/<name>.md`, see [agent profiles](../agents/profiles.md)) declaring the server in `mcpServers` bypass default suppression at turn zero.

Suppression is per conversation: activating a server in one conversation leaves every other conversation's payload untouched. A direct call to a non-activated server's tool is refused with guidance toward `tool_search`/`unsuppress`. Unknown `mode` values fall back to `"always"` with a warning; a non-boolean `default_suppressed` is read as `false`.

### Deploy gating

An MCP server is an **external resource**. It can be unreachable for reasons that say nothing about the code being released: a laptop that slept, a dropped SSH tunnel, an app that was quit, a home-automation host rebooting. The deploy runner therefore treats MCP connectivity as *observation*, not as an assertion about release quality.

A server only gates a deploy if **both** are true, judged from the pre-deploy baseline:

1. it is configured `"required": true`, and
2. it was actually connected when the deploy started.

So a `required` server that is already down does not block the deploy that might fix it, and a server that never claimed reliability has no standing at all — losing it mid-deploy is ignored, even though it appears in `connected_servers`.

The gate compares only the gated servers, including their individual tool counts. The aggregate `tool_count` is not used: an unrelated flaky server dropping would drag it down and read as a regression in the release.

Rollback verification deliberately skips this comparison entirely. A restart drops every external MCP connection by definition, so parity with a pre-restart baseline is unreachable — and the very condition that triggered a rollback would otherwise fail the rollback for the same cause, reporting "deploy and rollback both failed" for a service that is healthy. A rollback only has to prove it put the good code back: right commit, `status: ok`.

Practical guidance: mark `required: true` for servers on the agent's own host or an always-up LAN service. Leave anything reached over SSH to a laptop, a desktop app, or a browser session undeclared. A non-boolean `required` value is read as `false` with a warning — a typo never grants gate authority.

### Protocol revisions

- `auto` (default): HTTP tries legacy `2024-11-05` initialize first and reconnects with `server/discover` on `-32022` modern responses. Stdio always uses legacy initialize.
- `2026-07-28`: starts with `server/discover` and sends `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`, and `_meta` envelopes. Refresh manually via `mcp_status(action="restart")`.

## Startup and tool namespacing

Servers connect concurrently in the background on startup without blocking chat surfaces. Scheduled tasks can wait on prerequisites via `required-servers` and `server-timeout`.

Tool names are namespaced `mcp__<server>__<tool>` with hyphens in server names normalized to underscores so Gemini/Vertex function-call serialization round-trips cleanly. User-invokable prompt commands keep raw names (`!mcp__oblique-strategies__promptname`).

## Pre-dispatch argument validation

Each MCP tool's registered JSON Schema is captured when its caller is built, so malformed arguments are rejected locally before any RPC reaches the remote server (#2439). A call is refused without touching the server when:

- a key listed in the schema's `required` is missing from the arguments (the error names the field and, when the property declares `enum`, its allowed choices), or
- the schema closes the object (`additionalProperties: false`, with no open root combinators) and the arguments contain keys that are not in `properties` (the error names the unknown keys and the valid properties).

The check is fail-open: schemas without `additionalProperties: false`, root-level open combinators (`anyOf`/`oneOf`/`allOf`/`$ref`/`patternProperties`), and non-dict arguments pass through to the server untouched. This stops a hallucinated parameter name from being silently stripped by a Zod/Pydantic-backed server and answered with a misleading "success".

## Resources and prompts

The bundled `mcp` skill (always-loaded) exposes:
- `mcp_list_resources`, `mcp_read_resource(server, uri)`
- `mcp_list_prompts`, `mcp_get_prompt(server, name, arguments)`
- `mcp_status`: inspect status, `restart` (re-reads `mcp_servers.json`), global `disable`/`enable` (persists `enabled` in `mcp_servers.json`), and per-conversation `suppress`/`unsuppress` (`mcp_suppression.json` sidecar; global `enabled: false` wins). In the Web UI, global enable/disable lives on the settings surface (sidebar gear → Agent Config → MCP tab), while the conversation-scoped plug popover offers a per-chat availability toggle (checked = tools usable in this conversation) anchored near its trigger button.

MCP prompts also register as `!mcp__<server>__<prompt>` and `/mcp__<server>__<prompt>` commands.

## Auto-restart and `list_changed`

Crashed `stdio` servers auto-reconnect on the next tool call with exponential backoff (1s, 2s, 4s, 8s; max 3 retries). Legacy `notifications/*/list_changed` pushes trigger automatic re-discovery for the next turn.

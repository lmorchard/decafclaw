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
- **Optional fields**: `timeout` (ms, default `30000`), `enabled` (`true`), `required` (`false`), `env`, `cwd` (relative paths resolve inside the workspace), and `protocol` (`"auto"` | `"2024-11-05"` | `"2026-07-28"`).
- **`required`** declares a server reliable enough to gate a deploy — see [Deploy gating](#deploy-gating) below. Omitted means `false`.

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

## Resources and prompts

The bundled `mcp` skill (always-loaded) exposes:
- `mcp_list_resources`, `mcp_read_resource(server, uri)`
- `mcp_list_prompts`, `mcp_get_prompt(server, name, arguments)`
- `mcp_status`: inspect status, `restart` (re-reads `mcp_servers.json`), global `disable`/`enable` (persists `enabled` in `mcp_servers.json`), and per-conversation `suppress`/`unsuppress` (`mcp_suppression.json` sidecar; global `enabled: false` wins). Also manageable from the Web UI plug panel.

MCP prompts also register as `!mcp__<server>__<prompt>` and `/mcp__<server>__<prompt>` commands.

## Auto-restart and `list_changed`

Crashed `stdio` servers auto-reconnect on the next tool call with exponential backoff (1s, 2s, 4s, 8s; max 3 retries). Legacy `notifications/*/list_changed` pushes trigger automatic re-discovery for the next turn.

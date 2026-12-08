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

- **Types:** `stdio` (`command`, `args`, `env`, `cwd`) and `http` (`url`, `headers`).
- **Optional fields:** `timeout` (ms, default `30000`), `enabled` (`true`), `env`, `cwd` (relative paths resolve inside workspace; defaults to workspace root), `protocol` (`"auto"` | `"2024-11-05"` | `"2026-07-28"`).

### Protocol revisions

- `auto` (default): HTTP tries legacy `2024-11-05` initialize first and reconnects with `server/discover` on `-32022` modern responses; stdio always uses legacy initialize.
- `2026-07-28`: Starts with `server/discover` and sends `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`, and `_meta` envelopes (no `list_changed` push; refresh via `mcp_status(action="restart")`).

## Startup & tool namespacing

Servers connect concurrently in the background on startup without blocking chat surfaces; scheduled tasks can wait on prerequisites via `required-servers` / `server-timeout`.

Tool names are namespaced `mcp__<server>__<tool>` with **hyphens in server names normalized to underscores** so Gemini/Vertex function-call serialization round-trips cleanly (MCP SDK routing still uses the configured server name). User-invokable prompt commands keep raw names (`!mcp__oblique-strategies__promptname`).

## Resources & Prompts

The bundled `mcp` skill (always-loaded) exposes:
- `mcp_list_resources`, `mcp_read_resource(server, uri)`
- `mcp_list_prompts`, `mcp_get_prompt(server, name, arguments)`
- `mcp_status` — inspect status, `restart` (re-reads `mcp_servers.json`), global `disable`/`enable` (persists `enabled` in `mcp_servers.json`), and per-conversation `suppress`/`unsuppress` (`mcp_suppression.json` sidecar; global `enabled: false` wins). Also manageable from the Web UI plug panel.

MCP prompts also register as `!mcp__<server>__<prompt>` / `/mcp__<server>__<prompt>` commands.

## Auto-restart & list-changed

Crashed `stdio` servers auto-reconnect on the next tool call with exponential backoff (1s, 2s, 4s, 8s; max 3 retries). Legacy `notifications/*/list_changed` pushes trigger automatic re-discovery for the next turn.

# MCP Server Support

DecafClaw can connect to external [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) servers as tool providers. This gives the agent access to tools from any MCP-compatible server — file systems, databases, APIs, and more.

## Configuration

Create `data/{agent_id}/mcp_servers.json` with your server definitions. The format matches [Claude Code's MCP config](https://code.claude.com/docs/en/mcp) for familiarity:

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
      "headers": {
        "Authorization": "Bearer ${API_KEY}"
      }
    }
  }
}
```

### Server types

| Type | Description | Fields |
|------|-------------|--------|
| `stdio` | Launches a local subprocess | `command`, `args`, `env`, `cwd` |
| `http` | Connects to an HTTP endpoint | `url`, `headers` |

### Optional fields

- `timeout` — Tool call timeout in milliseconds (default: 30000)
- `enabled` — Whether the server connects at all (default: `true`). Omitted means
  enabled. Set to `false` to keep the configuration but skip connecting; this is
  also what the runtime toggles write (see [Enabling and disabling](#enabling-and-disabling)).
- `env` — Environment variables passed to stdio subprocesses
- `cwd` — Working directory for a stdio subprocess. Relative paths resolve
  against the agent workspace; omit it to run in the workspace itself. Servers
  that write relative output files (Playwright screenshots, for example) land
  inside the workspace and stay readable by the agent's file tools (#2078).
  When a tool result links to a relative file, DecafClaw also appends its
  absolute path.
- `protocol` — MCP protocol revision policy: `"auto"` (default), `"2024-11-05"`, or `"2026-07-28"`

For example, to keep Playwright's default screenshot output under a workspace
subdirectory without relying on `--output-dir`:

```json
{
  "mcpServers": {
    "playwright": {
      "command": "npx",
      "args": ["@playwright/mcp@latest", "--headless"],
      "cwd": "tmp/playwright"
    }
  }
}
```

Passing Playwright's own `--output-dir` is still supported and takes
precedence for files written without an explicit filename.

### Protocol revisions

DecafClaw supports both the legacy `2024-11-05` initialize handshake and the
`2026-07-28` revision used by newer Streamable HTTP servers. The `protocol`
field selects the policy per server:

| Value | Behavior |
|-------|----------|
| `auto` (default) | HTTP: try the legacy handshake first; if the server answers `-32022` with a modern revision, reconnect with `server/discover`. stdio: always use the legacy handshake. |
| `2024-11-05` | Always use the legacy initialize handshake. |
| `2026-07-28` | Start with `server/discover` and use the modern request envelope. |

On a modern connection the SDK sends `MCP-Protocol-Version`, `Mcp-Method`, and
(for `tools/call`) `Mcp-Name` headers plus the per-request `_meta` envelope
(`io.modelcontextprotocol/protocolVersion`, client info, and capabilities).
Legacy servers never see `server/discover` under `auto`, so a fleet that only
speaks `2024-11-05` keeps working unchanged. The legacy handshake proposes the
SDK's newest handshake-era revision (currently `2025-11-25`); the server selects
the exact revision it supports.

Modern servers have no legacy `notifications/*/list_changed` push; tool,
resource, and prompt lists are discovered at connect time. Use
`mcp_status(action="restart")` to re-discover them.

### Environment variable expansion

Use `${VAR}` or `${VAR:-default}` in any string value. Variables are expanded from the host process environment:

```json
{
  "headers": {
    "Authorization": "Bearer ${MY_API_KEY}"
  },
  "env": {
    "DB_URL": "${DATABASE_URL:-sqlite:///default.db}"
  }
}
```

### Server name requirements

Server names must be lowercase alphanumeric with hyphens or underscores (e.g., `my-server` or `my_server`). They become part of the tool namespace — **hyphens are normalized to underscores** in the identifier the LLM sees (see [Tool namespacing](#tool-namespacing) below).

## How it works

1. On startup, DecafClaw reads `mcp_servers.json` and begins connecting servers concurrently in the background. Interactive surfaces (chat, status UI) start immediately without waiting for slow MCP handshakes.
2. Server capabilities are checked — tools, resources, and prompts are discovered based on what each server supports.
3. Tools are registered with namespaced names: `mcp__<server>__<tool>`.
4. As servers complete connecting, their tools become available at the next eligible turn boundary. In-flight turns freeze their tool availability snapshot to maintain execution consistency.
5. Resources and prompts are cached for on-demand access via agent tools.
6. Scheduled and unattended tasks can declare `required-servers` and `server-timeout` in their frontmatter to wait only for declared prerequisites before executing, failing explicitly if unavailable.
7. Healthy servers remain fully usable even if one server fails or disconnects.
## Tool namespacing

All MCP tools are prefixed with the server name to prevent collisions.

**Hyphens in server names are normalized to underscores in the namespaced tool identifier.** For a server configured as `oblique-strategies`, the agent sees:

```
mcp__oblique_strategies__get_strategy
mcp__oblique_strategies__search_strategies
mcp__oblique_strategies__list_editions
```

### Why normalize?

Gemini normalizes hyphens to underscores in tool identifiers at the function-call serialization layer — a tool registered as `mcp__oblique-strategies__get_strategy` gets emitted as `mcp__oblique_strategies__get_strategy` and fails to route. The model literally cannot produce a hyphen inside a tool identifier, even when it knows the correct name. By advertising underscored names up-front, every provider round-trips the identifier reliably.

This is a DecafClaw-layer convention — the actual MCP SDK call preserves the original server name (including hyphens), so protocol interop is unaffected. Only the identifier the LLM sees changes.

### Consequences

- **Config server names can use hyphens or underscores** — e.g., `my-api-server` or `my_api_server`. Both produce the same advertised tool names (`mcp__my_api_server__...`). Collisions would be rare but possible; avoid configuring two servers whose names differ only in separator.
- **User-invokable prompt commands still use the raw server name** — if you named a server `oblique-strategies` you invoke prompts as `!mcp__oblique-strategies__promptname` (humans can type hyphens fine). This asymmetry is small and targeted; we may unify later.
- **The agent calls tools by the normalized name.** The prefix is stripped and the *original* server name is used to route to the correct MCP session.

## Resources

MCP servers can expose resources — data the agent can read on demand (files, database records, API responses, etc.).

- **`mcp_list_resources`** — Lists all resources and resource templates from connected servers
- **`mcp_read_resource(server, uri)`** — Reads a resource by URI, returning text content or binary attachments

Both tools are deferred (loaded via `tool_search`). Resources are discovered automatically on connection for servers that advertise resource capabilities.

Resource templates show URI patterns (e.g., `file:///{path}`) — the agent constructs concrete URIs from these to read specific resources.

## Prompts

MCP servers can provide prompt templates — pre-built interactions with arguments.

### As agent tools (deferred)

- **`mcp_list_prompts`** — Lists all prompts from connected servers with their arguments
- **`mcp_get_prompt(server, name, arguments)`** — Gets a prompt's messages from the server

### As user-invokable commands

MCP prompts are automatically available as commands:

```
!mcp__server__promptname arg1 "multi word arg2"
```

Arguments are positional, mapping to the prompt's declared arguments in order. Multi-word arguments must be quoted. Missing required arguments produce a helpful error with usage information.

The returned prompt content is injected as a user message for the agent to respond to.

Use `!help` to see available MCP prompt commands.

## Management

The `mcp_status` tool provides visibility and control:

- **Status**: shows all servers, their connection state, tool/resource/prompt counts
- **Disable / Enable**: toggles a server globally, disconnecting or reconnecting it live
- **Suppress / Unsuppress**: hides a server's tools from the current conversation only
- **Restart**: reconnects a specific server or reloads all config

The agent can use this tool, or you can ask it: "show me the MCP server status", "disable the Homarr MCP server", or "restart the MCP servers."

Restart also re-reads `mcp_servers.json`, so you can add/remove/modify servers without restarting DecafClaw.

### Enabling and disabling

A server can be turned off in two independent ways:

- **Global** (`mcp_status(action="disable", server="...")`) disconnects the
  server, sets `enabled: false` in `mcp_servers.json`, and leaves it disabled
  across daemon restarts. `enable` reconnects it live. Other fields and
  `${ENV}` placeholders in the server's config are preserved.
- **Per conversation** (`mcp_status(action="suppress", server="...")`) hides
  that server's tools from the current conversation only, persisted in the
  conversation's `mcp_suppression.json` sidecar. The server stays connected
  for every other conversation; `unsuppress` restores it.

Global `enabled: false` wins over per-conversation suppression. Both remove
the server's tools from the request payload for affected conversations.

The web UI's plug button opens an MCP server panel listing each server's
status, tool count, and schema payload size, with global and per-conversation
toggles.

## Auto-restart

If a stdio server crashes, DecafClaw automatically attempts to reconnect on the next tool call:

- Exponential backoff: 1s, 2s, 4s, 8s between attempts
- Maximum 3 retries, then gives up
- Retry counter resets on successful reconnection
- Use `mcp_status(action="restart")` to manually trigger reconnection

## List changed notifications

When an MCP server sends `notifications/tools/list_changed`, `notifications/resources/list_changed`, or `notifications/prompts/list_changed`, DecafClaw automatically re-discovers the corresponding primitives. Changes take effect on the next conversation turn.

## Example: oblique-strategies-mcp

A simple test server that serves creative prompt cards:

```json
{
  "mcpServers": {
    "oblique-strategies": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "git+https://github.com/lmorchard/oblique-strategies-mcp", "oblique-strategies-mcp"]
    }
  }
}
```

This provides three tools: `get_strategy`, `search_strategies`, and `list_editions`.

## Finding MCP servers

- [MCP Server Registry](https://github.com/modelcontextprotocol/servers) — official list of community servers
- Many servers are installable via `npx` or `uvx` without cloning repos

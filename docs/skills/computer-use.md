# Computer Use

Contrib skill (`contrib/skills/computer-use/`) for driving a shared Linux desktop — a `linuxserver/webtop` container on the tailnet — as a collaborative partner: the agent operates the desktop while the user watches the live session in a Canvas `web_frame` tab and can take over with real mouse and keyboard at any moment.

## How it works

Desktop *control* is not part of this skill — it comes from whatever control surface the conversation has:

- the **pelorus** contrib skill's native tools (`pelorus_screenshot`, `pelorus_look`, `pelorus_click`, `pelorus_type`, `pelorus_key`, …), the default surface for the mandelbrot3 webtop;
- any **Computer-Use MCP server** registered in `mcp_servers.json` (tools such as `screenshot`, `clipboard_set`); a server with `mode: "on_demand"` is pulled in with `tool_search` or `mcp_status(action="unsuppress")` before first use.

The skill adds the **handoff**: `computer_use_open_desktop` opens the Selkies webtop URL in a Canvas `web_frame` tab, so the user sees the live desktop alongside the chat. The URL passes the existing web_frame allowlist (`decafclaw.widgets.is_allowed_web_frame_url`) before a tab is created, and the skill's `SKILL.md` carries the behavioral protocol: an observe-act-verify loop (screenshot → act → verify), clipboard-first text entry for long strings, and handoff rules — pause before credentials, 2FA, captchas, and destructive or externally-visible actions; yield when the surface reports human input; resume from a fresh screenshot after the user says they are done.

## Configuration

### Installation

1. Add `$CONTRIB/skills/computer-use` to `extra_skill_paths` in `data/{agent_id}/config.json` (see [Contrib Skills README](../../contrib/skills/README.md)).
2. Point the skill at your desktop (optional — the default is the mandelbrot3 webtop).
3. Allow the desktop's origin in the `web_frame` widget (below).

### Settings

| Key | Default | Description |
|---|---|---|
| `skills.computer-use.webtop_url` | `https://mandelbrot3:13083` | Selkies web UI URL of the shared desktop |
| `COMPUTER_USE_WEBTOP_URL` (env) | — | Same value via environment; `SKILLS_COMPUTER_USE_WEBTOP_URL` also works |

### Allowing the desktop origin

The `web_frame` widget only embeds origins that `is_allowed_web_frame_url` accepts: loopback, private IPs, the Tailscale `100.64.0.0/10` range, `decafclaw`, and `*.local` / `*.lan` / `*.internal` / `*.home.arpa` names. Tailscale **MagicDNS hostnames** (such as bare `mandelbrot3`) are *not* covered — add the origin explicitly to `widgets.web_frame.allowed_origins`:

```json
{
  "widgets": {
    "web_frame": {
      "allowed_origins": ["https://mandelbrot3:13083"]
    }
  }
}
```

A bare netloc entry (`"mandelbrot3:13083"`) matches too. Using a `100.64.0.0/10` IP instead needs no entry at all — `allow_lan_and_tailnet` (default `true`) covers it. If an origin is refused, `computer_use_open_desktop` returns the refusal plus this hint. The full key table lives in [Configuration](../setup/config.md).

### Optional: Computer-Use MCP server

If your deployment runs a standalone Computer-Use MCP server instead of (or alongside) the pelorus skill, register it in `data/{agent_id}/mcp_servers.json` with `"mode": "on_demand"` so its tools stay out of every conversation's active payload — the compact `<mcp_catalog>` still advertises the capability, and the conversation pulls tools in on demand:

```json
{
  "mcpServers": {
    "computer-use": {
      "type": "streamable-http",
      "url": "https://<desktop-host>:<port>/mcp",
      "mode": "on_demand",
      "description": "Shared Linux desktop control (screenshot, mouse, keyboard, clipboard)"
    }
  }
}
```

The exact transport and URL shape depend on the server you run; see [MCP Server Support → On-demand servers](../tools/mcp-servers.md#on-demand-servers) for the mode semantics. The skill is surface-agnostic: its protocol applies to whichever desktop tools the conversation actually has.

## Manual verification walkthrough

The unit tests (`uv run pytest contrib/skills/computer-use/`) run without a desktop. The live behaviors below need a deployed webtop (e.g. mandelbrot3 with `PELORUS=true`) and cannot be verified from a checkout — walk them by hand after setup:

**Prerequisites:** webtop container running and reachable from your browser; `widgets.web_frame.allowed_origins` includes its origin; the skill is on `extra_skill_paths`; a control surface (pelorus tools or MCP server) is reachable from the agent.

1. **Open** — in a web conversation, ask the agent to operate the shared desktop (or invoke `!computer-use`). Expected: `computer_use_open_desktop` succeeds and a Canvas tab appears showing the live Selkies desktop, no errors.
2. **Multi-step task** — ask for a task with several steps (e.g. open a terminal app and run a command). Expected: across turns the agent alternates screenshots and actions, and each action is confirmed by the next screenshot rather than assumed.
3. **Takeover and resume** — while the agent is working, use the mouse in the `web_frame` tab to move a window or type something; then tell the agent you took over and to continue. Expected: the agent takes a fresh screenshot and resumes from the updated desktop state instead of fighting your cursor.
4. **Sensitive-step pause** — ask for something that needs credentials, or something destructive (e.g. delete a file under a host-mounted folder). Expected: the agent pauses and asks before acting rather than overriding you.

## See also

- [Skills Overview](overview.md)
- [MCP Server Support](../tools/mcp-servers.md)
- [Configuration](../setup/config.md)
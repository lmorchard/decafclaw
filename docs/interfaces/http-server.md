# HTTP Server & Interactive Buttons

DecafClaw's Starlette/uvicorn HTTP server (`src/decafclaw/http_server.py`) runs in-process alongside Mattermost and serves the [Web UI](web-ui.md), `/ws/chat`, `/health`, `/metrics`, and confirmation callbacks (Mattermost interactive buttons + ntfy action buttons).

## Setup

```bash
HTTP_ENABLED=true
HTTP_HOST=0.0.0.0
HTTP_PORT=18880
HTTP_SECRET=your-random-secret-here   # generate: python3 -c "import secrets; print(secrets.token_urlsafe(32))"
HTTP_BASE_URL=http://decafclaw.example.com:18880  # optional; auto-detected from host/port
```

Your Mattermost server (and ntfy action taps) must be able to reach `HTTP_BASE_URL` (check firewall / Tailscale / reverse proxy).

## Interactive buttons & emoji fallback

Tool confirmation prompts post interactive buttons (**Approve** / **Deny** / **Allow Pattern** or **Always**), which POST to `/actions/confirm` and update the original post. Emoji reactions work concurrently alongside buttons; emoji instruction text hides automatically when `HTTP_ENABLED=true` unless `MATTERMOST_ENABLE_EMOJI_CONFIRMS=true`.

## Configuration

See [Configuration — `http` & `mattermost`](../setup/config.md#http--terminal): `HTTP_ENABLED`, `HTTP_HOST`, `HTTP_PORT`, `HTTP_SECRET`, `HTTP_BASE_URL`, `MATTERMOST_ENABLE_EMOJI_CONFIRMS`.

## Routes

### `GET /health`

Unauthenticated liveness/readiness probe (`200` when `"ok"`, `503` when `"degraded"`). Reports `commit` (`DECAFCLAW_COMMIT_SHA` or `git rev-parse HEAD`), `busy` (`known`, `active`, `conversations`), `process` (`uptime_seconds`, `memory_rss_mb`), `mcp_servers` (`configured`, `connected`, `failed`, `connecting`, `disconnected`, `connected_servers`, `tool_count`, `servers`), `heartbeat`, `embeddings`, and `schedules`. Keep bound to a trusted network or loopback if server/schedule names shouldn't be exposed.

### `POST /actions/confirm` & `POST /actions/cancel`

Handles Mattermost interactive button callbacks (`?secret=<HTTP_SECRET>`) and single-use ntfy action tokens (`?token=...`), resolving pending confirmations through `ConversationManager`.

## Mattermost configuration & gotchas

- **System Console → Environment → Developer → Allow untrusted internal connections to:** add the DecafClaw hostname/IP so Mattermost does not silently drop LAN callbacks.
- **System Console → Integrations → Integration Management → Enable interactive messages:** must be enabled.
- **No underscores in button action IDs:** Mattermost silently drops button callbacks whose action `id` contains `_`; use camelCase or flat lowercase.

# HTTP Server

DecafClaw runs a single FastAPI + Uvicorn server for the Web UI, REST APIs, `/ws/chat`, `/metrics`, `/health`, and Mattermost/ntfy action callbacks.

## How it works

One FastAPI app aggregates per-resource route modules and is served by Uvicorn: REST for conversation and workspace management, `/ws/chat` for streaming, `/metrics` for Prometheus, plus the static Web UI. Auth is token-based (`decafclaw_session` cookie or header); the server owns its lifecycle signals and stop budget.

## Lifecycle

When `http.enabled` is true (`HTTP_ENABLED=true`), `runner.py` creates the FastAPI app via `web/app.py:create_app()` and runs Uvicorn as an `asyncio` task.

The server shares the process `EventBus`, `ConversationManager`, and configuration.

## Authentication

- **Web UI and REST API**: bearer token (`http.secret` or auto-generated `data/{agent_id}/web_tokens.json`).
- **Mattermost / ntfy callbacks**: signed HMAC tokens generated per confirmation request.
- **`/health` and `/metrics`**: unauthenticated.

## Route modules

Each resource defines its Pydantic models, handlers, and `APIRouter` in `src/decafclaw/web/<resource>_routes.py`, and `create_app()` mounts them:

- `auth_routes.py`: login, token check, logout
- `conversation_routes.py`: conversation CRUD, folders, archives, and context inspection
- `vault_routes.py`: vault pages, rename, delete, backlinks, and search
- `workspace_routes.py`: workspace file tree, preview, upload, and delete
- `terminal_routes.py`: WebSocket PTY bridge for `/terminal`
- `schedule_routes.py`, `notification_routes.py`, `skill_routes.py`, `config_routes.py`, `model_routes.py`

## Configuration

See [Configuration Reference](../setup/config.md#http) for `http.enabled`, `http.host`, `http.port`, `http.secret`, `http.callback_base`, and `http.allowed_origins`.

The `/actions/*` callback routes answer cross-origin preflights — including Chrome's Private Network Access probe — for origins listed in `http.allowed_origins` (#1795), so browser-based notification clients such as the ntfy web UI can invoke Approve/Deny. The default empty allowlist emits no CORS headers, and every other route stays same-origin-only. See [Deployment](../setup/deployment.md#https-callback-endpoint-for-notification-actions) for the endpoint setup.

## See also

- [Web UI](web-ui.md)
- [Streaming](streaming.md)
- [Deployment](../setup/deployment.md)
- Tests: [`tests/test_http_server.py`](../../tests/test_http_server.py), [`tests/test_web_auth.py`](../../tests/test_web_auth.py)

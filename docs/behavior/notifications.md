# Notifications

Append-only notification inbox (`{workspace}/notifications/`) with a push-driven Web UI bell, deferred escalation, and fan-out channel adapters (`mattermost_dm`, `email`, `ntfy`, `vault_page`).

## Web UI bell & WebSocket push

`<notification-inbox>` in the sidebar footer seeds unread counts on mount and reconnect via `GET /api/notifications/unread-count`, then updates live over `/ws/chat` (`notification_created` and `notification_read` frames bridged in `app.js`). Clicking a row marks it read (`POST /api/notifications/{id}/read`) and opens `conv://<id>`, `vault://<path>`, or HTTP(S) URLs.

*(Single-user scope: the inbox is per-agent rather than partitioned per authenticated web username.)*

## Storage & Record Shape

```
workspace/notifications/
  inbox.jsonl          # live records
  read.jsonl           # read / read-all markers
  archive/YYYY-MM.jsonl
```

`notifications.retention_days` (default 30) opportunistically rotates old records into `archive/` under a per-agent `asyncio.Lock` using atomic `os.replace`.

`NotificationRecord`: `id`, `timestamp` (UTC ISO-8601), `category`, `title`, `priority` (`low` | `normal` | `high`), `body`, `link`, `conv_id`, `attended` (`bool`).

## Producers

| Category | Source | Priority | Notes |
|---|---|---|---|
| `schedule` | `schedules.py` | `high` on failure, else `normal` | Links `conv://<id>` |
| `background` | `skills/background/tools.py` | `high` on non-zero exit | Unattended jobs only; attended jobs wake directly ([Background Wake](background-wake.md)) |
| `calendar` | `calendar_manager.py` | `normal` | Fires when no client is connected to target |
| `decision` | `tools/session_tools.py` | `high` | Decision-request wake (`expects_decision=true`) to a conversation with no live subscriber; links `conv://<id>` (#2341) |

Producers emit via `ctx.notify(...)` or `notifications.notify(config, event_bus, ...)` (always fail-open).

## REST API

Session-cookie authenticated (`src/decafclaw/web/notification_routes.py`):
- `GET /api/notifications?limit=20&before=<iso>`
- `GET /api/notifications/unread-count`
- `POST /api/notifications/{id}/read` & `POST /api/notifications/read-all`

## Deferred delivery & confirmation escalation

Interrupting channels (`mattermost_dm`, `email`, `ntfy`) default to `delivery: "deferred"`:

| Rule | Behavior |
|---|---|
| `delivery: "immediate"` | Deliver immediately at publish |
| `delivery: "deferred"` | Arm timer for `escalate_after_sec` (default 60s); cancel if acknowledged first (`notification_read`) |
| `priority: high / urgent`, `category: security / denial / egress / outside_workspace`, or `attended: false` | Always immediate |

Armed escalations persist in `data/{agent_id}/pending_escalations.jsonl` (outside workspace; removed before firing so restarts never duplicate pushes).

For `ntfy` tool confirmations (`notify_on_confirmation: true`), `confirmation_escalate_after_sec` (default 60s) waits before pushing Approve/Deny action buttons; cancelled if the confirmation resolves in-transcript first. Config load rejects `confirmation_escalate_after_sec >= agent.confirmation_timeout_sec` when the timeout is set.

## Channel adapters

`notification_channels.init_notification_channels(config, event_bus, ...)` wires adapters onto `EventBus` (fire-and-forget `asyncio.create_task`; inbox write stays authoritative):

| Adapter | Module | Startup guard | Notes |
|---|---|---|---|
| **Mattermost DM** | `mattermost_dm.py` | `enabled` + `recipient_username` + running Mattermost client | Default `min_priority: high`, `delivery: deferred` |
| **Email** | `email.py` | `enabled` + `recipient_addresses` + `email.enabled` + `smtp_host` + `sender_address` | Plain text; `recipient_addresses` is the trust boundary ([Email](email.md)) |
| **ntfy** | `ntfy.py` | `enabled` + `topic` + `http(s)://` `server_url` | Push + Approve/Deny callback buttons (`ConfirmTokenRegistry`, requires `http.enabled`; browser clients need their origin in `http.allowed_origins`, see [Deployment](../setup/deployment.md#https-callback-endpoint-for-notification-actions)) |
| **Vault page** | `vault_page.py` | `enabled` (default **`true`**) | Immediate daily audit log under `agent/pages/notifications/YYYY-MM-DD.md` (not embedded) |

See [Configuration — `notifications`](../setup/config.md#notifications--email) for all fields and env vars. To add an adapter: add a config dataclass in `config_types.py`, create `src/decafclaw/notification_channels/<name>.py`, and wire it in `notification_channels/__init__.py`.

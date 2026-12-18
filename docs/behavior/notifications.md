# Notifications

Append-only notification inbox (`{workspace}/notifications/`) with a push-driven Web UI bell, deferred escalation, and fan-out channel adapters (`mattermost_dm`, `email`, `ntfy`, `vault_page`).

## How it works

Producers append JSONL records to the conversation's inbox (`{workspace}/notifications/`); EventBus subscribers fan records out to delivery adapters (Web UI bell/WebSocket push, ntfy with Approve/Deny buttons, email, Mattermost). Deferred delivery queues records while a turn is active and escalates confirmations on a timer. Producers fail open — a broken channel never blocks the producing turn.

## Web UI bell & WebSocket push

`<notification-inbox>` in the sidebar footer seeds unread counts on mount and reconnect via `GET /api/notifications/unread-count`, then updates live over `/ws/chat` (`notification_created` and `notification_read` frames bridged in `app.js`). Clicking a row marks it read (`POST /api/notifications/{id}/read`) and opens `conv://<id>`, `vault://<path>`, or HTTP(S) URLs. On phone widths (`< 640px`) the panel drops the bell-anchored popup and opens as a full-screen sheet with a close control — see [mobile UI](../interfaces/web-ui-mobile.md#full-screen-notification-sheet-2645).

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

## Ask delivery (#2407)

`send_ask` (#2406) publishes `ask_created` on the bus; every channel adapter consumes it and renders the ask via `build_ask_payload(config, ask)` (`src/decafclaw/ask_notifications.py`). The push carries **one "Answer" affordance that opens the ask's answer page** (`{http_callback_base}/actions/answer?token=…`) — never inline option buttons: ntfy clients render ~3 inline actions, ask panels routinely have 3 plus free text, only a page can render *"stale — here is the new question"*, a `destructive` option needs a confirm step, and #1795 proved inline `action=http` buttons break on the desktop web client. The page POSTs same-origin and dodges mixed content, CORS, and Private Network Access.

| Channel | Ask shape |
|---|---|
| ntfy | title = question, message = context line, one `view` action → answer page; priority from `confirmation_priority` |
| Mattermost DM | markdown message: question + context line + answer-page link |
| email | text + link, tolerant of a slow reply; `recipient_addresses` remains the trust boundary |
| vault_page | daily-page append (audit trail), no interaction |

Escalation mirrors the approval flow: the ask is surfaced immediately where a human may be watching (a live web UI via the `/api/asks` read API), a `delivery: "deferred"` channel waits `escalate_after_sec`, and **answering anywhere cancels the armed escalation by `ask_id`** — `AskRegistry.resolve()` and `timeout_ask()` call `cancel_escalations(ask_id)`, so every resolution path (`/actions/answer`, the web UI, an executor) cancels. The deferred deliverers re-read the live registry at fire time: after a restart the ask is gone and the push drops rather than buzzing with a dead token; a terminal ask drops too.

A channel without a usable link (`http.enabled` off) degrades to text — no dead-end button — and the ask stays answerable from the web UI.

## Channel adapters

`notification_channels.init_notification_channels(config, event_bus, ...)` wires adapters onto `EventBus` (fire-and-forget `asyncio.create_task`; inbox write stays authoritative):

| Adapter | Module | Startup guard | Notes |
|---|---|---|---|
| **Mattermost DM** | `mattermost_dm.py` | `enabled` + `recipient_username` + running Mattermost client | Default `min_priority: high`, `delivery: deferred` |
| **Email** | `email.py` | `enabled` + `recipient_addresses` + `email.enabled` + `smtp_host` + `sender_address` | Plain text; `recipient_addresses` is the trust boundary ([Email](email.md)) |
| **ntfy** | `ntfy.py` | `enabled` + `topic` + `http(s)://` `server_url` | Push + Approve/Deny callback buttons (`ConfirmTokenRegistry`, requires `http.enabled`; browser clients need their origin in `http.allowed_origins`, see [Deployment](../setup/deployment.md#https-callback-endpoint-for-notification-actions)) |
| **Vault page** | `vault_page.py` | `enabled` (default **`true`**) | Immediate daily audit log under `agent/pages/notifications/YYYY-MM-DD.md` (not embedded) |

See [Configuration — `notifications`](../setup/config.md#notifications--email) for all fields and env vars. To add an adapter: add a config dataclass in `config_types.py`, create `src/decafclaw/notification_channels/<name>.py`, and wire it in `notification_channels/__init__.py`.

## Configuration

Delivery adapters and escalation timers are configured under the `notifications` group — see [Configuration — notifications & email](../setup/config.md#notifications--email).

## See also

- [Email](email.md)
- [Background Wake](background-wake.md)
- [Deployment](../setup/deployment.md)
- Tests: [`tests/test_notifications.py`](../../tests/test_notifications.py), [`tests/test_notification_producers.py`](../../tests/test_notification_producers.py), [`tests/test_notification_escalation.py`](../../tests/test_notification_escalation.py)

# Notifications

DecafClaw maintains an **inbox** of noteworthy agent-initiated events so you
don't have to babysit the bot. Heartbeats, scheduled tasks, background
processes, compaction, and reflection rejections all append a record. You see
them in the web UI as a bell-icon badge in the sidebar footer, and click
through to the associated conversation or vault page.

This page covers the Phase 1 design: the inbox primitive + the web UI bell.
Phase 2+ will add delivery channels (Mattermost DM, email, vault summary
pages). See the [issue #292](https://github.com/lmorchard/decafclaw/issues/292)
tracker for deferred work.

## What the bell does

The web UI sidebar footer renders a `<notification-inbox>` component next to
the config gear. The badge shows the unread count when non-zero.

The bell is **push-driven over the existing authenticated WebSocket**: each
time `notify()` or a mark-read happens on the server, the WebSocket
broadcasts a typed event (see [WebSocket push](#websocket-push) below) and
every connected tab updates its count in place. The bell hits `GET
/api/notifications/unread-count` once on mount and once on every WebSocket
reconnect to seed / re-seed its state — no periodic polling.

Clicking the bell opens a dropdown panel with the 20 most recent records,
newest first. Each row shows the title, a two-line body preview, the
category, and a relative timestamp ("just now", "2m ago"). Clicking a row:

1. POSTs to `/api/notifications/{id}/read` (idempotent).
2. Navigates according to the record's `link` field:
   - `conv://<id>` — opens the linked conversation in the chat view.
   - `vault://<path>` — opens the linked vault page in the sidebar editor.
   - `http://...` or `https://...` — opens in a new tab.
   - no link — just closes the panel.
3. Decrements the badge.

The **Mark all read** button POSTs to `/api/notifications/read-all`, which
appends a `read-all` event. Records with a timestamp at or before that event
are treated as read on subsequent reads.

The inbox uses generated REST methods for list, count, and read actions.
Generated record types continue through its state, display, and navigation helpers.
`make check-js` regenerates these types before checking the component.

Count failures leave the badge unchanged. List failures appear in the panel.
A row click updates read state immediately and navigates after the request settles.
Read actions ignore HTTP status and response bodies, including malformed JSON.
Mark all read updates local state after any HTTP response, but a network failure leaves it unchanged.
Later list refreshes restore server state. These calls use same-origin session cookies.

## Storage

All notification state lives as JSONL files under
`{workspace}/notifications/`:

```
notifications/
  inbox.jsonl                 # live records (newest appended at end)
  read.jsonl                  # read and read-all events
  archive/
    YYYY-MM.jsonl             # rotated-out records, grouped by month
```

Rotation is **opportunistic**: every call to `notify()` (and
`mark_read` / `mark_all_read`) checks whether the first record in the file is
older than `retention_days` and, if so, partitions the file — old records go
to `archive/YYYY-MM.jsonl`, recent records stay. The read-log uses the same
retention window but simply drops old events (they're metadata, not content).

Concurrent appends are guarded by a module-level `asyncio.Lock` keyed on the
agent id. Atomic rewrites use tmp-file + `os.replace` so a crash mid-rotation
can't corrupt the inbox.

## Record shape

```python
@dataclass
class NotificationRecord:
    id: str                    # 12-char hex, unique per record
    timestamp: str             # ISO-8601 UTC, e.g. "2026-04-22T10:15:00Z"
    category: str              # "heartbeat" | "schedule" | "background" | "calendar" | ...
    title: str
    priority: str = "normal"   # "low" | "normal" | "high"
    body: str = ""
    link: str | None = None    # "conv://<id>", "vault://<path>", "https://..."
    conv_id: str | None = None # correlation — set when the event is tied to a conversation
    attended: bool = False     # a human may be watching (see deferred delivery)
```

## Producers (Phase 1)

Three day-one producers emit notifications during normal operation:

| Category | Source | Priority | Link |
|----------|--------|----------|------|
| `heartbeat` | `run_heartbeat_cycle` in `heartbeat.py` — after all sections finish | `high` if any section alerts, else `normal` | none (cycle spans conversations) |
| `schedule` | `run_schedule_task` in `schedules.py` — after each task turn | `high` on failure, else `normal` | `conv://<id>` (the task's run) |
| `background` | `_run_reader` in `skills/background/tools.py` — after `process.wait()`; unattended jobs only (#1842) | `high` on non-zero exit, else `normal` | originating `conv_id` populated |
| `calendar` | `CalendarManager._notify` in `calendar_manager.py` — when a calendar event fires with no live subscriber (#1896) | `normal` | `conv://<target conversation>` |

Compaction and reflection are intentionally *not* producers — both are
mid-turn events visible in-line in the conversation UI, so emitting a
separate async notification would just be noise.

**Agent-facing wake.** When an unattended background job exits, the inbox
record above serves the user. An attended job (started in a live conversation)
skips the inbox because its wake turn already reports the result there; both
kinds fire an agent wake-turn on the originating conversation. See
[docs/background-wake.md](background-wake.md).

All producers are **fail-open**: any exception during `notify()` is logged
at warning level and discarded. The producer's primary job finishes regardless
of inbox state.

## REST API

All endpoints are guarded by the session cookie auth used elsewhere in the
web UI (401 on unauthenticated requests).

> **Single-user scope.** Phase 1 is single-user by design: the inbox is
> per-agent, not per-authenticated-user. All authenticated callers see the
> same records. Multi-user partitioning (separate inbox + read-state per
> `username`) is tracked with the other multi-user concerns under Phase 2+.
> Don't expose these endpoints across tenants until partitioning lands.

### `GET /api/notifications?limit=20&before=<iso>`

List records newest first. Each record is the raw JSONL payload with a joined
`read: bool` field derived from the current read-state.

- `limit` — 1..200, default 20.
- `before` — optional ISO-8601 timestamp, exclusive upper bound for
  pagination.

Response:

```json
{
  "records": [
    {"id": "...", "timestamp": "...", "category": "heartbeat",
     "title": "Heartbeat completed", "body": "...", "priority": "normal",
     "link": null, "conv_id": null, "read": false}
  ],
  "has_more": false
}
```

### `GET /api/notifications/unread-count`

Cheap counter. The web UI bell calls it once on mount and once on every
WebSocket reconnect to seed state; steady-state updates arrive via the
WebSocket push (see below). Response: `{"count": N}`.

### `POST /api/notifications/{id}/read`

Idempotent — appends a `read` event. Response: `{"ok": true}`.

### `POST /api/notifications/read-all`

Appends a `read-all` event. Response: `{"ok": true}`.

## Adding a new producer

From anywhere with a `Context`:

```python
await ctx.notify(
    category="my-category",
    title="Short headline",
    body="Optional longer description (~160 chars).",
    priority="normal",          # "low" | "normal" | "high"
    link="conv://<conv_id>",    # or vault://<path>, or full URL
)
```

`ctx.notify()` auto-populates `conv_id` from the context. Producers without a
`Context` (cron-style cycle runners, detached reader tasks) call the module
function directly:

```python
from decafclaw import notifications
await notifications.notify(
    config, event_bus, category="my-category", title="..."
)
```

The second positional arg is the event bus. It's optional — without it,
the record still gets written to the inbox (durable), just nothing fans
out to channel adapters. Pass it whenever you have it.

Failures inside `notify()` raise normally, so wrap the call in `try/except`
if the emission is best-effort — see any of the producers for the pattern.

## Deferred delivery and confirmation escalation

Every channel used to deliver the instant a record was published, so an
interrupting channel fired even when the operator was already looking at the
event in the transcript. A channel can now be configured `delivery:
"deferred"`: it arms a durable escalation instead of delivering, and the
delivery is dropped if the event is acknowledged first (#1664).

The inbox record is unchanged: it is still written synchronously before any
channel sees it, and it remains the source of truth. Deferral only decides
*when* an interrupting channel speaks.

### What can defer

| rule | effect |
| --- | --- |
| `delivery: "immediate"` | deliver at publish, as before |
| `delivery: "deferred"` | arm an escalation for `escalate_after_sec` |
| priority `high` / `urgent` | always immediate — scheduled-run crash reports must not be demoted |
| category `security` / `denial` / `egress` / `outside_workspace` | always immediate |
| `attended: false` (unattended turn) | always immediate — nobody is watching the transcript |

`attended` is set by the producer: `ctx.notify()` and the
`send_notification` tool mark a record attended when the turn is not
unattended (`TaskMode`-derived, the same partition `request_confirmation`
uses). Heartbeat, schedule, background-job, and other detached producers
leave it `false`, so their records are immediate by definition.

Defaults: all three interrupting channels (ntfy, Mattermost DM, email)
are `deferred` — an attended record never buzzes a channel the operator
is already looking at (#1664, #1665). All three accept `delivery` and
`escalate_after_sec`. Set `delivery: "immediate"` on a channel to
restore send-at-publish — the right choice when that channel is the
operator's primary interface (a Mattermost DM used as the main UI, for
example) rather than an escalation channel.

### Acknowledgement cancels

The cancel signal is explicit acknowledgement, not presence inference:

- `notification_read` on the global bus (from `mark_read` /
  `mark_all_read`) cancels the armed entry for those record ids. The
  WebSocket bridge already publishes it.
- Confirmation escalation cancels when the confirmation resolves —
  answered, cancelled, or timed out. `ConversationManager` calls
  `cancel_escalations(confirmation_id)` on each of those paths.

A record that was merely rendered but never marked read still escalates;
that is deliberate. Presence is unreliable, and a cheap "seen" signal
would need client-side reporting that does not exist.

### Durable pending escalations

An armed escalation is a line in
`data/{agent_id}/pending_escalations.jsonl`:

```json
{"channel":"ntfy","key":"<record id>","fire_at":"2026-11-21T12:01:00.250000+00:00","payload":{"record_id":"<record id>"}}
```

The file is outside the agent-writable workspace: a forged entry could make
the agent buzz the operator, the same rationale as `scheduled_wakes/`. On startup the scheduler reloads the file, re-arms
future entries, and fires overdue ones. An entry is removed from disk before
delivery runs, so a crash can lose at most one push, never duplicate it.

Deferred payloads carry only the record id. The channel re-reads the durable
inbox record at fire time and drops the delivery if the record is gone or
already marked read. Confirmation payloads carry the request event so the
push can be rebuilt after a restart; approval tokens are minted fresh at
fire time, not persisted.

### Confirmation ladder

With ntfy `notify_on_confirmation` and
`confirmation_escalate_after_sec > 0`:

| t | event |
| --- | --- |
| 0 | confirmation appears in the transcript; no push |
| answered before the threshold | done, no push ever |
| unanswered at the threshold | push with the existing Approve/Deny tokens |
| answered on the phone | existing `/actions/confirm` resolves it |
| still unanswered | `agent.confirmation_timeout_sec` applies (if set) |

`agent.confirmation_timeout_sec` currently means **deny** when it expires.
A push at or after that point would alert on a command that was already
refused, so config load rejects
`confirmation_escalate_after_sec >= confirmation_timeout_sec` whenever ntfy
confirmation pushes are enabled and the timeout is set. The default timeout
is still `None` (wait indefinitely); escalation makes the indefinite default
the safer choice. Set `confirmation_escalate_after_sec: 0` to push
immediately.

`notify_on_confirmation` remains the master switch for confirmation pushes,
independent of `min_priority` and of the general notification `delivery`.

### Scope

Deferral is wired for Mattermost DM, email, and ntfy. The vault-page channel
is a passive local log and stays immediate. Each channel module registers
its delivery callback with the scheduler; an adapter constructed without a
scheduler (direct unit tests) keeps the immediate behaviour.

## Channel adapters

Beyond the inbox, notifications can fan out to delivery channels
external to the web UI. Four ship today: **Mattermost DM**,
**email**, **ntfy** (push notifications with interactive confirmation
buttons), and **vault page** (a daily rollup file in the agent's
vault). The extension point is a single `init_notification_channels`
dispatch in the package's `__init__.py` — adding a new adapter is a
self-contained module + one `if` block there.

### How dispatch works

Every call to `notify()` that carries an event bus publishes a
`notification_created` event **after** the durable inbox append:

```python
{"type": "notification_created", "record": record.to_dict()}
```

Channel adapters are just `EventBus.subscribe(handler)` callables. All
startup wiring lives in a single
`notification_channels.init_notification_channels(config, event_bus, **deps)`
function; `runner.py` calls it once after the Mattermost client is
ready. Adding a new channel means editing that function — not
`runner.py` — along with the new channel module and its
`<name>ChannelConfig` dataclass. There's no new Protocol or registry,
just the event bus.

**Inbox stays authoritative.** The JSONL write happens synchronously
under the per-agent lock; the event publish runs after. A failed inbox
write raises (source of truth must be durable); a failed adapter is
caught, logged, and dropped (delivery is best-effort).

**Dispatch is fire-and-forget.** Each adapter's handler inspects the
event, filters against its own config, and then kicks off its real
delivery work via `asyncio.create_task(self._deliver(record))`. This
means a slow Mattermost post or an SMTP timeout **never blocks
`notify()`** or the producer that called it. A `delivery: "deferred"`
channel arms a durable escalation instead; see [deferred
delivery](#deferred-delivery-and-confirmation-escalation).

**Filtering is per-adapter.** There's no central router. Each adapter
reads its own config section (`config.notifications.channels.<name>`)
and decides whether a given record matches its priority threshold,
category allow-list, recipient rules, etc. The handler re-reads the
in-memory `config` object on every event, so any in-process mutation
(e.g. a future REST config endpoint) takes effect on the next
notification. **Editing `config.json` on disk still requires an agent
restart** — there's no file-reload mechanism today.

### Mattermost DM adapter

`src/decafclaw/notification_channels/mattermost_dm.py`.

Subscribed at startup iff:
- `config.notifications.channels.mattermost_dm.enabled` is `true`
- `config.notifications.channels.mattermost_dm.recipient_username` is non-empty
- The Mattermost client is configured and running
  (`config.mattermost.url` + `config.mattermost.token`)

If any of those are missing, the adapter isn't wired — no `notify()`-
time errors, no log spam.

Per-event filter: records at or above
`config.notifications.channels.mattermost_dm.min_priority` (default
`high`) are delivered; others are dropped silently.

DM body shape:

```
⚠️ **Heartbeat: 2 alert(s)**
1 OK, 2 alert(s) across 3 section(s).
→ <http://agent.local/#conv=heartbeat-20260423-1201-0>
```

- Priority glyph (`·` low / `🔔` normal / `⚠️` high) plus bolded title.
- Body on the next line(s) (only when non-empty).
- Link line at the bottom — present only when either the record has an
  explicit `http(s)://` link **or** `config.http.base_url` is set and
  the record carries a `conv_id` (in which case the link is
  `<base_url>/#conv=<conv_id>`).

Delivery failures log at `warning` level with category, priority, and
conv_id for diagnosis. The inbox record is the source of truth, so the
DM is best-effort; we don't retry.

### Email adapter

`src/decafclaw/notification_channels/email.py`. Full user-facing guide
in [email.md](email.md); this section covers the channel-adapter
specifics only.

Configured under `config.notifications.channels.email`:

- `enabled: bool` — master switch.
- `recipient_addresses: list[str]` — plain-text addresses the email is
  sent to (this list IS the trust boundary; the channel does NOT
  consult the tool's `email.allowed_recipients`).
- `min_priority: "low" | "normal" | "high"` (default `high`).

**Startup guard** — the adapter is only subscribed when all of:

- `notifications.channels.email.enabled` is true
- `recipient_addresses` is non-empty
- `email.enabled` is true (the core SMTP config)
- `email.smtp_host` is non-empty
- `email.sender_address` is non-empty

Missing any piece → adapter not wired; no runtime errors.

**Body format:** plain text only. Priority glyph + title on the header
line, body on the next lines, optional link line at the bottom (same
shape as the Mattermost DM body, minus the markdown bold since mail
clients render literal text). Subject is `[<agent_id>] [<category>] <title>` — the agent-id prefix makes it easy to filter in a shared inbox.

**Dispatch:** fire-and-forget via `asyncio.create_task(_deliver(...))`.
Errors in `_deliver` log at warning level and are swallowed.

### NTFY adapter

`src/decafclaw/notification_channels/ntfy.py` (#1494). Publishes to a
self-hosted (or public) [ntfy](https://ntfy.sh) topic over its HTTP
publish API.

Configured under `config.notifications.channels.ntfy`:

- `enabled: bool` (default `false`) — master switch.
- `server_url: str` (default `https://ntfy.sh`) — must be an absolute
  `http(s)://` URL.
- `topic: str` (default `""`) — topic name; empty keeps the adapter
  unsubscribed.
- `access_token: str` (default `""`, secret) — sent as
  `Authorization: Bearer` when set.
- `min_priority: "low" | "normal" | "high"` (default `low`) — inbox
  records below the threshold are dropped.
- `notify_on_confirmation: bool` (default `true`) — push pending tool
  confirmations.
- `default_priority: int` (default `1`) — ntfy priority (1–5) for
  general notifications (1 = min/lowest urgency, silent in drawer).
- `confirmation_priority: int` (default `3`) — ntfy priority (1–5) for
  tool approval confirmations (3 = default/medium urgency).
- `delivery: "immediate" | "deferred"` (default `deferred`) — defer
  general notification pushes until acknowledged or
  `escalate_after_sec` elapses. See
  [deferred delivery](#deferred-delivery-and-confirmation-escalation).
- `escalate_after_sec: float` (default `60`) — deferred push delay.
- `confirmation_escalate_after_sec: float` (default `60`) — wait this
  long for a confirmation to be answered in the transcript before
  pushing it; `0` pushes immediately. Must be below
  `agent.confirmation_timeout_sec` when that timeout is set.

**Startup guard:** `enabled`, a non-empty `topic`, and an `http(s)`
`server_url`. Missing any piece → adapter not wired.

**Notification pushes.** `notification_created` records at or above
`min_priority` become an ntfy JSON publish: `title` is the record
title, `message` is the body (falling back to the title), `priority`
is `default_priority` (default 1, lowest urgency), and `tags` carries
the record category.
When the HTTP server is enabled, the record's `http(s)` link (or its
`conv_id` mapped to `<web base>/?conv=<id>`) becomes the notification
`click` target.

**Confirmation pushes.** After `confirmation_escalate_after_sec` without a
response (or immediately when it is `0`), `confirmation_request` events
become medium-urgency
(`priority: 3` / `confirmation_priority`) notifications with actions:

- **Approve** / **Deny** (`action=http`, `method=POST`, `clear=true`)
  → `POST {http callback base}/actions/confirm?token=<single-use token>`.
  Tokens come from the shared `ConfirmTokenRegistry` and carry
  `conv_id` + `confirmation_id`, so the HTTP handler resolves the
  pending confirmation through `ConversationManager`.
- **Open Session** (`action=view`) → `<web base>/?conv=<conv_id>`.

The Approve/Deny actions are only included when `config.http.enabled`
(the callback must be reachable) and the event carries both routing
ids. Confirmation pushes ignore `min_priority`; timing is decided by
`confirmation_escalate_after_sec`, not by priority. The push itself is only as private as the ntfy
topic; treat the approve links as credentials (they are single-use).

**Transport callbacks.** `handle_confirm` reads the query token and
tolerates an empty or non-JSON POST body, which is what ntfy's
`action=http` sends. The Mattermost JSON payload still supplies
context for tokenless/static-secret callbacks.

**Dispatch:** fire-and-forget `asyncio.create_task`; failures log at
warning level and are swallowed.

### Vault page adapter

`src/decafclaw/notification_channels/vault_page.py`.

Appends each matching notification to a daily rollup page under the
configured folder (default `<vault_root>/agent/pages/notifications/YYYY-MM-DD.md`).
Complements the push channels (MM DM, email) with a persistent, local
audit trail — notifications become part of the vault filesystem and
are browsable alongside other agent pages.

Configured under `config.notifications.channels.vault_page`:

- `enabled: bool` (default `true`) — on by default. Pure local writes,
  no external delivery, no cost — useful out of the box as an audit
  trail. Set to `false` to disable.
- `min_priority: "low" | "normal" | "high"` (default `low` — channel's
  job is completeness; no external noise concern).
- `folder: str` — vault-root-relative (default `agent/pages/notifications`).

**Startup guard is just `enabled`.** No transport dep to check. The
adapter subscribes whenever `enabled` is true. All folder validation
happens at use time in `_daily_page_path`, which emits **one warning
per bad folder** (covers empty, absolute, `..`-containing, and paths
resolving outside the vault root) and then returns `None` silently
for the life of the process. Result: a misconfigured folder disables
the channel effectively without log spam.

**Entry format.** Each notification becomes its own markdown section
appended to the day's file:

```markdown
## 14:32 UTC · ⚠️ [heartbeat] Heartbeat: 2 alert(s)

- priority: high
- conv_id: —
- link: —

1 OK, 2 alert(s) across 3 section(s).

```

Priority glyphs match the other channels (`·` / `🔔` / `⚠️`). Em-dashes
fill in for empty `conv_id` / `link` / `body`. Obsidian's document
outline turns the subheadings into a browsable daily index; each
section is fragment-linkable (e.g. `[[2026-04-23#14:32 UTC]]`).

**Page initialization.** The first notification of a new day writes a
small header — YAML frontmatter (`title`, `tags: [notifications,
system]`) + H1 — before the entry. Subsequent entries append directly.

**No embedding.** Notification pages are deliberately NOT added to the
semantic search index. They're rolling audit log, not reference
material; re-embedding a growing day-page on every append would be
both expensive and low-value for search relevance. Discoverability
happens via `vault_list` + folder navigation. If a real use case for
semantic search over past notifications surfaces, adding embedding is
a small forward change.

**Concurrency.** Per-path `asyncio.Lock` (module-level `_locks` dict
keyed on resolved path — same pattern as `notifications._locks`)
serializes concurrent appends to the same day. The lock covers the
exists-check + create-if-missing + append, so midnight-boundary races
between two deliveries are handled safely.

**Dispatch:** fire-and-forget `asyncio.create_task`. Delivery failures
log at warning level and are otherwise swallowed — the inbox record
stands as the source of truth.

### Adding a new adapter

1. Add a typed channel-config dataclass to
   `config_types.py::NotificationsChannelsConfig`.
2. Create `src/decafclaw/notification_channels/<name>.py` with a
   `make_<name>_adapter(config, ...deps) -> handler` factory.
3. Add an `if <name>_cfg.enabled and ...: event_bus.subscribe(...)` block
   to `init_notification_channels` in
   `src/decafclaw/notification_channels/__init__.py`. If the adapter
   needs a runtime dep (e.g. an SMTP client or a bot connection), add a
   keyword arg to `init_notification_channels` and pass it from
   `runner.py`.
4. Follow the established pattern: filter → format → `asyncio.create_task(deliver)` → catch + log in `_deliver`.
5. To support deferred delivery, accept the scheduler in the factory
   (`make_<name>_adapter(config, ..., scheduler=None)`), call
   `scheduler.register("<channel>", deliverer)`, and replace the immediate
   `create_task` with `scheduler.arm(...)` when `should_defer(...)` is true.
   `init_notification_channels` constructs the scheduler and starts it after
   every adapter has registered.

The Mattermost DM and email adapters are ~90 lines each and both are
good templates.

## WebSocket push

The web UI bell is live-updated over the existing per-user WebSocket —
no polling. Two event types flow:

- **`notification_created`** — published by `notify()` after the inbox
  write, with the full record **plus a post-write `unread_count`** so
  subscribers can set the badge without re-reading the inbox. The
  existing channel adapters (Mattermost DM, email, vault page) ignore
  the new field; it's additive.
- **`notification_read`** — published from `notifications.mark_read()`
  and `notifications.mark_all_read()` when they're called with an
  `event_bus=` argument (both REST handlers pass it; producers that
  bypass REST can too). Payload: `{"type": "notification_read",
  "ids": [...], "unread_count": N}`. A single `mark_read` carries a
  one-element `ids`; `mark_all_read` aggregates every id that
  transitioned from unread to read into one event. Empty → no
  publish (nothing to mark is a legitimate no-op).

`unread_count` is computed **once at publish time** by the function
making the state change. WebSocket subscribers forward it as-is; they
do not re-read inbox state per event. Keeps fan-out cheap when many
tabs are open.

### Server-side bridge

`src/decafclaw/web/websocket.py::websocket_chat` registers one bus
subscriber for the connection's lifetime via
`_make_notification_forwarder(ws_send)`. The subscriber filters by
`event["type"]` and forwards matching events to the socket as typed
JSON. The subscription id is unsubscribed in the handler's `finally`
block — no leak across connect/disconnect cycles.

No per-user filtering today: every connected socket receives every
event. Multi-user routing (recipient field, per-user inbox) is
deferred; tracked in
[issue #336](https://github.com/lmorchard/decafclaw/issues/336).

### Client-side wiring

`src/decafclaw/web/static/app.js` bridges inbound WS messages to
`window` custom events (matching the existing `turn_complete` pattern,
so component code never needs to reach for the `ws` instance):

- `notification_created` → `window.CustomEvent("notification-created")`
- `notification_read` → `window.CustomEvent("notification-read")`
- `ws "open"` → `window.CustomEvent("ws-connected")`

`<notification-inbox>` listens for those events: seeds on mount via
`GET /api/notifications/unread-count`, re-seeds on every
`ws-connected` (covers reconnects), and on every notification event
sets `_count = detail.unread_count` plus re-fetches the list if the
dropdown is open.

## Configuration

See [config.md#notifications](config.md#notifications) for the inbox
tunable:

- `notifications.retention_days` — how long records stay in the live
  inbox (default 30).

## Coming in later phases

Deferred follow-ups split out of #292:

- [#330](https://github.com/lmorchard/decafclaw/issues/330) —
  Mattermost channel adapter (distinct from DM).
- [#331](https://github.com/lmorchard/decafclaw/issues/331) — per-
  category routing config.
- [#334](https://github.com/lmorchard/decafclaw/issues/334) — rate
  limiting / coalescing.
- [#335](https://github.com/lmorchard/decafclaw/issues/335) — size-
  threshold retention rotation.
- [#336](https://github.com/lmorchard/decafclaw/issues/336) — multi-
  user inbox partitioning.
- [#283](https://github.com/lmorchard/decafclaw/issues/283) —
  periodic newsletters coalescing scheduled-task activity.

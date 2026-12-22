# External Triggers

Named wake entries that external tools — CI jobs, systemd `OnFailure=`
hooks, homelab services, shell scripts — can fire from a CLI command or an
authenticated HTTP webhook (#2734). A trigger delivery is a durable file on
disk: it survives daemon restarts and waits safely while the target
conversation is busy, then runs as a `TurnKind.WAKE` turn under that
conversation's existing policy.

## How it works

```
decafclaw trigger <id> [message]        POST /api/triggers/{id}/webhook
        │                                          │
        └──────────────┬───────────────────────────┘
                       ▼
        data/{agent_id}/triggers/queue/{delivery}.json   (durable, atomic create)
                       │  TriggerDispatcher poll loop (config.triggers.poll_interval_sec)
                       ▼  claim = atomic rename queue/ → inflight/
        ConversationManager.enqueue_turn(kind=TurnKind.WAKE)
                       ├─ conversation busy → manager's durable inbox (survives restart)
                       └─ run audit entry → triggers/runs.jsonl
```

## Trust model

- Trigger definitions and the queue live under `data/{agent_id}/triggers/`
  — the admin data area, outside the agent-writable workspace, the same
  partition as `scheduled_wakes/`, `calendar/`, and `file_watches/`.
  Workspace file tools cannot forge or overwrite trigger state.
- A trigger only wakes its target conversation with that conversation's
  existing tool/skill policy. It grants no elevated shell or workspace
  capabilities, and unauthenticated public webhooks are out of scope: every
  delivery path requires either local CLI access or a valid per-trigger
  secret.
- The CLI writes the queue file directly — no daemon connection required —
  so a delivery made while the daemon is offline is delivered once it runs.

## Trigger definitions

One JSON file per trigger at `data/{agent_id}/triggers/defs/{id}.json`:

| Field | Meaning |
| --- | --- |
| `id` | Trigger name (used in CLI and webhook URLs). |
| `conv_id` | Target conversation. Empty → dedicated-session mode: the first delivery creates a dedicated conversation (titled `session_title`) and records its id here. |
| `session_title` | Title for the dedicated conversation. |
| `enabled` | `false` rejects new deliveries without deleting the definition. |
| `webhook_token` | Per-trigger bearer secret. Empty disables the webhook surface for this trigger. |
| `model` | Optional model pinned as the conversation's `active_model` for trigger turns. |
| `max_payload_bytes` | Optional webhook payload cap override (default from config). |

Manage them with the CLI:

```sh
decafclaw trigger add ci-fail --conv <conv-id> --token <secret>
decafclaw trigger add nightly-review --title "Nightly review"   # dedicated session
decafclaw trigger disable ci-fail
decafclaw trigger enable ci-fail
decafclaw trigger list
decafclaw trigger status          # pending/claimed delivery counts
decafclaw trigger runs            # recent run audit entries
```

## Firing

```sh
decafclaw trigger ci-fail "build broke on main"   # message as arguments
echo "disk pressure" | decafclaw trigger ci-fail  # message from stdin
```

Both forms write one delivery file into `triggers/queue/`. The dispatcher
claims it on its next poll, enqueues the wake turn, and records a run entry
in `triggers/runs.jsonl` (outcome: `accepted`, `rejected_disabled`,
`dropped`, or `failed`).

### Webhook

```sh
curl -X POST http://localhost:8088/api/triggers/ci-fail/webhook \
  -H "Authorization: Bearer <secret>" \
  -H "Content-Type: application/json" \
  -d '{"message": "build broke on main"}'
```

- Auth: `Authorization: Bearer <token>` or the `X-Webhook-Token` header,
  compared against `webhook_token` in constant time. Missing token → `401`;
  invalid token, no token configured, or disabled trigger → `403`; unknown
  trigger → `404`; triggers globally disabled (`triggers.enabled=false`) →
  `503`.
- Payload: JSON bodies are normalized from a `message`/`text`/`prompt`/`body`
  string field (or a bare JSON string); any other body is treated as plain
  text. Bodies over `max_payload_bytes` (default 64 KiB) are rejected with
  `413`. An empty message is `400`.
- Response: `202` with `{trigger_id, delivery_id, conv_id}` — the delivery
  is queued, not yet run.

Example systemd hook:

```ini
[Unit]
OnFailure=decafclaw-trigger@%n.service

# decafclaw-trigger@.service
[Service]
Type=oneshot
ExecStart=/bin/sh -c 'systemctl status %i | decafclaw trigger systemd-fail'
```

## Configuration

`triggers` section in `config.json` (or `TRIGGERS_*` env vars):

| Field | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Global off switch for the dispatcher and the webhook endpoint. |
| `poll_interval_sec` | `1.0` | Queue scan interval; bounds delivery latency. |
| `max_payload_bytes` | `65536` | Webhook request body cap. |
| `max_attempts` | `3` | Delivery retries before the delivery is failed out with an audit entry. |
| `max_concurrent_deliveries` | `4` | Cap on in-flight trigger turns. |

## Durability

- **Enqueue** is an atomic file create; **claim** is an atomic rename
  (`queue/` → `inflight/`), so concurrent claimers never double-deliver and a
  corrupt file is dropped instead of blocking the queue.
- A delivery claimed but not completed by a crash stays in `inflight/`;
  startup recovery moves them back to `queue/` (at-least-once delivery —
  consecutive wakes on one conversation coalesce, so duplicates stay cheap).
- A wake enqueued onto a busy conversation lands in the conversation's own
  durable inbox (`inbox.jsonl`) and is delivered when the conversation frees
  up, live or after restart.

## See also

- [Background Job Agent Wake](background-wake.md) — the `TurnKind.WAKE`
  orchestration this facility reuses.
- [Post-Deploy Health Watch](deploy-watch.md) — a purpose-built webhook
  trigger for deploys (#2334).
- [Scheduled Tasks](schedules.md) — clock-driven wakes, the internal
  counterpart to these externally fired ones.
# Calendar Events

One-shot and recurring (RFC 5545 `RRULE`) reminders firing at absolute wall-clock times into a conversation or a dedicated session (`TurnKind.WAKE`). Separate from [Scheduled Tasks](schedules.md) (cron in fresh conversations) and [Background Wake](background-wake.md).

## How it works

Calendar events are stored per conversation as JSON; a poller compares due times against the wall clock and enqueues due events into the conversation as scheduled turns. Recurring events expand RFC 5545 `RRULE`s, and restart recovery re-fires events that came due while the server was down.

## Storage (`data/{agent_id}/calendar/{conv_id}.json`)

Stored outside the workspace by origin conversation (`conv_id`). Deleting the origin conversation cancels pending events and removes the sidecar.

Fields: `event_id`, `conv_id`, `target_conv_id`, `session_mode` (`current` | `dedicated`), `session_key`, `session_title`, `title`, `reason`, `fire_at`, `fire_at_ts`, `status` (`pending` | `fired` | `cancelled` | `orphaned` | `completed`), `last_fired_at`, `snooze_until`, `recurrence`, `timezone`, `recurrence_start`, `occurrence_at`, `recurrence_until`.

## Agent tools (interactive conversations only)

- `calendar_create`, `calendar_list`, `calendar_update`, `calendar_cancel`, `calendar_snooze`
- `fire_at` requires an ISO-8601 timestamp with timezone (the agent translates natural language).
- Any agent edit of a `policy_granted` event strips its grant so human review is required before running under human pre-approvals.

## Recurrence & Target Sessions

- **Recurrence:** `RRULE` (`FREQ=DAILY|WEEKLY|MONTHLY...`; `HOURLY`/`MINUTELY`/`SECONDLY` refused) + required IANA `timezone` (`zoneinfo` preserves wall-clock time across DST). `calendar_snooze` moves only the current occurrence (`occurrence_at`/`recurrence_start` stay anchored); `calendar_update(fire_at=...)` shifts the series. Offline missed occurrences fire **once** on startup and advance to the next future slot.
- **Dedicated sessions:** Deterministic `web-{user_id}-cal{hash}` upserted by `session_key` (reuses, unarchives, or recreates as needed).

## Firing, Restart Recovery & Web UI

At fire time, `CalendarManager` re-reads the event, resolves the target conversation, enqueues `TurnKind.WAKE` (bypasses wake rate limit; `suppressible=False`), advances or completes the event, and writes an inbox notification when no client is connected. Startup recovery fires overdue events immediately.

Web UI **Calendar** tab (`src/decafclaw/web/calendar_routes.py`, refreshes on `calendar_changed`):
- `GET /api/calendar/events`, `GET /api/calendar/occurrences` (max 2000 records, max 400-day span)
- `POST /api/calendar/events`, `PUT/DELETE /api/calendar/events/{event_id}`
- `POST /api/calendar/events/{event_id}/snooze`, `POST .../run` (rehearses immediately without advancing recurring state or touching `status`; no agent tool exists for `run`)

Scope limits: no exception dates, all-day events, attendees, attachments, or external CalDAV/Google sync.

## Configuration

No bespoke config keys; firing behavior is documented above. See the [Configuration Reference](../setup/config.md).

## See also

- [Schedules](schedules.md)
- [Reminders](reminders.md)
- [Web UI](../interfaces/web-ui.md)
- Tests: [`tests/test_calendar.py`](../../tests/test_calendar.py), [`tests/test_calendar_recurrence.py`](../../tests/test_calendar_recurrence.py), [`tests/test_calendar_routes.py`](../../tests/test_calendar_routes.py)

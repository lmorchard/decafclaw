# Background Job Agent Wake

When a background process exits, a wake timer fires, a watched file changes, a calendar event fires, or an `admin_restart` completes, DecafClaw enqueues a synthetic `TurnKind.WAKE` turn (`TaskMode.BACKGROUND_WAKE`) on the conversation via `ConversationManager.enqueue_turn`.

## Background process exit flow

`_finalize_job(job)` (`skills/background/tools.py`):
1. **Unattended notification:** Emits an inbox notification only when the job started on an unattended turn (attended jobs rely on the wake turn itself).
2. **Archive record:** Appends `role: "background_event"` (`job_id`, `command`, `status` ∈ `completed | error | expired | stopped`, `exit_code`, `stdout_tail`, `stderr_tail`, `elapsed_ms`, `completion_tail_lines`) to `archive.jsonl`.
3. **Enqueue wake:** Calls `manager.enqueue_turn(conv_id=..., kind=TurnKind.WAKE)` (rate-limited per conversation; queues behind active turns).

At LLM assembly, `ContextComposer` expands `background_event` records into synthetic `shell_background_status` assistant/tool message pairs so process output always carries untrusted tool-role framing.

## Other wake sources

- **Scheduled turns (`schedule_turn` / `schedule_cancel` / `schedule_list`):** Persisted in `data/{agent_id}/scheduled_wakes/{conv_id}.json` (outside workspace; unattended execution; survives restarts).
- **Post-restart wakes (`admin_restart`):** Persisted in `data/{agent_id}/restart_wakes/{conv_id}.json`; startup scan reads and deletes before enqueueing `TurnKind.WAKE`.
- **File watch wakes (`watch_file` / `watch_cancel` / `watch_list`):** One-shot workspace stat poller (`data/{agent_id}/file_watches/{conv_id}.json`, `file_watch.*` config); fires on `modify`/`create`/`delete`/`any` (including changes missed across downtime via stored baseline stat).
- **Calendar event wakes:** Absolute-time and recurring reminders (`bypass_wake_rate_limit=True`, `suppressible=False`; see [Calendar Events](calendar.md)).

## `shell_background_start` & `shell_background_status` features

- **`completion_tail_lines`:** Stored lines per stream on exit (default `background.default_completion_tail_lines: 50`, clamped `0–500`, 4 KB cap per tail).
- **`follow_files`:** Workspace-contained file paths/globs (max 5 files, re-resolved on poll for late-created logs, per-file cursors, rotation detection, 500-line per-read cap).
- **Archive fallback after reap:** Finished jobs stay in memory for 1 hour (max 100); after reap or restart, `shell_background_status` falls back to the archived `background_event` record (`source: "archive"`).
- **`pin_sticky` & `progress_parser`:** Streams `progress_tracker` updates (`auto` | `step` | `percent` | `pytest` | `none` via `skills/background/parsers.py`) into the [sticky slot](../interfaces/widgets.md#progress_tracker-widget--sticky-slot) (fail-open, throttled 0.5s) and attaches structured `progress` metadata to `shell_background_status`.

## `BACKGROUND_WAKE_OK` sentinel & rate limiting

- **Silent suppression:** Replies starting with `BACKGROUND_WAKE_OK` (first 300 chars, case-insensitive) set `suppress_user_message: true` and strip the marker on archive write; transports suppress chat output and reload renders `◇ wake · silent`.
- **Rate limiting:** `background.wake_max_per_window` (20) per `background.wake_window_sec` (60s) per conversation drops excess wakes (archive record and unattended notifications still fire).

## Unified turn orchestration (`TurnKind`)

All turn types enter through `ConversationManager.enqueue_turn(kind=...)`:

| Policy | `USER` | `HEARTBEAT_SECTION` / `SCHEDULED_TASK` / `CHILD_AGENT` | `WAKE` |
|---|---|---|---|
| Circuit breaker | yes | no | no (wake rate limiter) |
| `user_message` event | yes | no | no |
| `Context.for_task` | no | yes | yes (`TaskMode.BACKGROUND_WAKE`) |
| Persist per-conv state | yes | no | yes |
| Suppress on sentinel | no | no | yes |

Config: see [Configuration — `background` & `file_watch`](../setup/config.md#heartbeat-schedules-pre_script-restart-background-file_watch).

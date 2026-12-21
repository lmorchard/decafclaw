# Background Job Agent Wake

When a background process exits, a wake timer fires, a watched file changes, a calendar event fires, or an `admin_restart` completes, DecafClaw enqueues a synthetic `TurnKind.WAKE` turn (`TaskMode.BACKGROUND_WAKE`) on the conversation via `ConversationManager.enqueue_turn`.

## How it works

When a tracked process exits, a durable wake timer fires and the conversation runs a wake turn: `scheduled_wakes.py` persists pending wakes in the conversation sidecar, `startup_scan` resumes them after restart, and the wake turn activates the responsible skill (for example `deploy_watch`). Overdue wakes fire immediately, and the `BACKGROUND_WAKE_OK` convention keeps clean results silent.

## Background process exit flow

`_finalize_job(job)` (`skills/background/tools.py`):
1. **Unattended notification:** Emits an inbox notification only when the job started on an unattended turn (attended jobs rely on the wake turn itself).
2. **Archive record:** Appends `role: "background_event"` (`job_id`, `command`, `status` ∈ `completed | error | expired | stopped`, `exit_code`, `stdout_tail`, `stderr_tail`, `elapsed_ms`, `completion_tail_lines`) to `archive.jsonl`.
3. **Enqueue wake:** Calls `manager.enqueue_turn(conv_id=..., kind=TurnKind.WAKE)` (rate-limited per conversation; queues behind active turns).

At LLM assembly, `ContextComposer` expands `background_event` records into synthetic `shell_background_status` assistant/tool message pairs so process output always carries untrusted tool-role framing. Only the **latest** record per `job_id` is expanded/rendered (see below).

## Pre-dispatch journaling (#2212)

`BackgroundJobManager.start` appends a pre-dispatch **intent** record (`background_event` with `intent: true`, `status: "unknown"`, plus `job_id`, `command`, `kind`, and the dispatch timestamp) to the archive **before** spawning the subprocess, so a daemon crash/restart/kill while a job runs leaves the dispatch on record instead of vanishing:

- **Status:** after the in-memory registry is lost, `shell_background_status`/`ssh_background_status` serve the unresolved intent as `status: "unknown"` (`source: "archive"`) — not `"not found"`, which reads as "never ran" and can re-fire side-effecting work.
- **List:** `shell_background_list`/`ssh_background_list` scan the archive for unresolved intents (last record per `job_id` is an intent, job not in the manager) and surface them as `unknown`.
- **Composer/UI/export:** consumers keep only the latest record per `job_id` — a normally completed job shows just its terminal record (no duplicate cards); a killed job's intent renders as `unknown` (web UI ❓, export blockquote).
- **Spawn failure:** if `create_subprocess_exec` raises before launch, a terminal `error` record (with `spawn_error`) settles the journal — status never claims `unknown` for a process that never started.
- **Foreground handoff (#1136):** the budgeted `shell` path starts with `journal=False`; commands claimed as foreground and aborted quietly leave no misleading `unknown`.
- Journaling is fail-open: an unwritable archive logs a warning and the job still starts.

## Other wake sources

- **Scheduled turns (`schedule_turn` / `schedule_cancel` / `schedule_list`):** Persisted in `data/{agent_id}/scheduled_wakes/{conv_id}.json` (outside workspace; unattended execution; survives restarts).
- **Post-restart wakes (`admin_restart`):** Persisted in `data/{agent_id}/restart_wakes/{conv_id}.json`; startup scan reads and deletes before enqueueing `TurnKind.WAKE`.
- **File watch wakes (`watch_file` / `watch_cancel` / `watch_list`):** One-shot workspace stat poller (`data/{agent_id}/file_watches/{conv_id}.json`, `file_watch.*` config); fires on `modify`/`create`/`delete`/`any` (including changes missed across downtime via stored baseline stat).
- **Calendar event wakes:** Absolute-time and recurring reminders (`bypass_wake_rate_limit=True`, `suppressible=False`; see [Calendar Events](calendar.md)).

## `shell_background_start` & `shell_background_status` features

- **`completion_tail_lines`:** Stored lines per stream on exit (default `background.default_completion_tail_lines: 50`, clamped `0–500`, 4 KB cap per tail).
- **`follow_files`:** Workspace-contained file paths/globs (max 5 files, re-resolved on poll for late-created logs, per-file cursors, rotation detection, 500-line per-read cap).
- **Archive fallback after reap:** Finished jobs stay in memory for 1 hour (max 100); after reap or restart, `shell_background_status` falls back to the archived `background_event` record (`source: "archive"`) — or reports `unknown` when the only record is an unresolved pre-dispatch intent (#2212).
- **`pin_sticky` & `progress_parser`:** Streams `progress_tracker` updates (`auto` | `step` | `percent` | `pytest` | `none` via `skills/background/parsers.py`) into the [sticky slot](../interfaces/widgets.md#progress_tracker-widget--sticky-slot) (fail-open, throttled 0.5s) and attaches structured `progress` metadata to `shell_background_status`.

## `BACKGROUND_WAKE_OK` sentinel & rate limiting

- **Silent suppression:** Replies starting with `BACKGROUND_WAKE_OK` (first 300 chars, case-insensitive) set `suppress_user_message: true` and strip the marker on archive write; transports suppress chat output and reload renders `◇ wake · silent`. The chip's `<details>` expansion shows the turn's metadata when there is no delivered text: the trigger reason (joined from the hidden `wake_trigger` archive row onto the wake row by the websocket history join), the turn timestamp, and the tool-call count. With no metadata available (legacy rows) the interior stays empty as before (#2342).
- **Rate limiting:** `background.wake_max_per_window` (20) per `background.wake_window_sec` (60s) per conversation drops excess wakes (archive record and unattended notifications still fire).

## Interrupted-turn resume (#2664)

An in-flight turn killed by a daemon restart (drain timeout, `TimeoutStopSec` SIGKILL, crash) is recoverable when `resume.enabled` is set:

- **Marker:** `_start_turn` writes `turn_checkpoint.json` in the conversation dir (`turn_checkpoint.py`) once the busy transition commits; `_TurnLifecycle.run`'s finally block clears it on settle, cancellation, or handled error. Child and workflow turns are excluded — they own other durability mechanisms. A marker surviving to startup means the process died mid-turn.
- **Scan:** `startup_scan` (opt-in via `resume.enabled`) detects un-cleared markers and skips conversations that are busy, hold a recovered `pending_confirmation`, or have a running `workflow.json` journal — those resume through their own paths. Bounded by `resume.max_resume_attempts` (attempt spent on disk before the enqueue, same crash-safety contract as workflow resumes; `0` disables) and `resume.max_age_hours` staleness (older checkpoints are dropped).
- **Reconcile:** the trailing `assistant(tool_calls)` row in `archive.jsonl` is matched against the `tool` results that follow it; each call id without a result gets a synthetic `tool` row carrying `INTERRUPTED_TOOL_NOTICE` ("interrupted by a daemon restart, not re-run automatically — re-issue if needed"). The interrupted tool is never re-executed, so side-effecting calls cannot duplicate; provider pairing stays intact.
- **Resume:** a `TurnKind.WAKE` turn is enqueued with an explicit `TaskMode.INTERACTIVE` override (confirmations still reach a human) and `bypass_wake_rate_limit=True`. It runs against the archived history, so the model continues from the checkpoint; its prompt archives as a normal user row.

Config: see [Configuration — `resume`](../setup/config.md#reflection-loop_breaker-reminders-lifecycle-workflow-resume). Tests: [`tests/test_turn_checkpoint.py`](../../tests/test_turn_checkpoint.py).

## Unified turn orchestration (`TurnKind`)

All turn types enter through `ConversationManager.enqueue_turn(kind=...)`:

| Policy | `USER` | `UNATTENDED` / `SCHEDULED_TASK` / `CHILD_AGENT` | `WAKE` | `WORKFLOW` |
|---|---|---|---|---|
| Circuit breaker | yes | no | no (wake rate limiter) | no |
| `user_message` event | yes | no | no | no |
| `Context.for_task` | no | yes | yes (`TaskMode.BACKGROUND_WAKE`) | yes (`TaskMode.INTERACTIVE`, #575) |
| Persist per-conv state | yes | no | yes | no |
| Suppress on sentinel | no | no | yes | no |

Config: see [Configuration — `background` & `file_watch`](../setup/config.md#schedules-pre_script-restart-background-file_watch).

## Configuration

Wake timers and file watches are configured under the `background` and `file_watch` groups — see [Configuration — schedules, pre_script, restart, background, file_watch](../setup/config.md#schedules-pre_script-restart-background-file_watch).

## See also

- [Deploy Watch](deploy-watch.md)
- [Widgets](../interfaces/widgets.md)
- [Tool Reference](../tools/reference.md)
- Tests: [`tests/test_background_wake_integration.py`](../../tests/test_background_wake_integration.py), [`tests/test_background_tools.py`](../../tests/test_background_tools.py)

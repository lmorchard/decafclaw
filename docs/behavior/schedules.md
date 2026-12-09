# Scheduled Tasks

Cron-style tasks (`src/decafclaw/schedules.py`) that run as independent `TurnKind.SCHEDULED_TASK` (`TaskMode.SCHEDULED`) turns on a 60-second poll timer (`croniter`). Compare with [Heartbeat](heartbeat.md) (single shared interval).

## Discovery & Precedence

When names collide, the highest-precedence source wins completely (no field merging):
1. `data/{agent_id}/schedules/{name}.md` — admin standalone (and copy-on-write overlay for skill schedules; delete to revert)
2. `data/{agent_id}/workspace/schedules/{name}.md` — agent-writable standalone
3. Skill `SCHEDULE.md` sidecar beside `SKILL.md` (precedence `admin > extra > bundled`; `workspace/skills/` cannot have `SCHEDULE.md`; `extra` contrib `SCHEDULE.md` defaults to `enabled: false` until copied to an admin overlay)

Bundled skills `dream`, `garden`, and `newsletter` ship `SCHEDULE.md` sidecars.

## Schedule file format

YAML frontmatter + prompt markdown body:

```markdown
---
schedule: "0 9 * * 1-5"
channel: "abc123channelid"
model: gemini-flash
allowed-tools:
  - workspace_read
  - workspace_list
required-skills:
  - vault
---

Summarize workspace changes from the last 24 hours.
```

| Field | Required | Default | Description |
|---|---|---|---|
| `schedule` | yes | — | 5-field cron expression |
| `channel` | no | — | Mattermost channel ID for output (omit for log/inbox only) |
| `enabled` | no | `true` | Enable/disable flag |
| `model` | no | — | Named `model_configs` key (`effort` accepted as legacy alias) |
| `allowed-tools` | no | all | Tool allowlist (automatically adds `tool_search` and `activate_skill` escape hatches) |
| `shell_patterns` | no | derived | Derived from `shell(...)` entries in `allowed-tools`; editable in UI, not a raw frontmatter key |
| `email-recipients` | no | — | Pre-approved addresses/`@domain` for `send_email` ([Email](email.md)) |
| `pre_script` | no | — | Admin/bundled-only Python script under `data/{agent_id}/` (not `workspace/`) run before turn |
| `required-skills` | no | — | Skills pre-activated before turn |

Unrecognized frontmatter keys log a warning and are dropped on the next UI/API save.

## Permissions are tier-dependent

Every tier can **restrict** tools via `allowed-tools`, but **pre-approvals** (`shell(...)`, `email-recipients`, `pre_script`) apply **only at `admin` and `bundled` tiers** (never `workspace` or `extra`). Unattended turns deny unapproved shell/skill requests.

- **`required-skills`:** Only capability-tier skills (`skills.grants_schedule_capability(info)` — trusted placement OR `config.trusted_workspace_skills` promotion) are pre-activated and injected into `<loaded_skills>`.
- **`$SKILL_DIR`:** Resolved against `discovered_skills`; workspace-tier skills are refused so pre-approved `shell($SKILL_DIR/...)` patterns never point into agent-writable directories.

## Execution features

- **Global switch:** `schedules.enabled: false` (`SCHEDULES_ENABLED=false`) disables the schedule timer completely ([Configuration](../setup/config.md#heartbeat-schedules-pre_script-restart-background-file_watch)).
- **Last-run tracking & overlap:** State persists in `workspace/.schedule_last_run/`; running tasks are skipped on overlap.
- **Pre-agent scripts (`pre_script`):** Runs via `sys.executable` (no shell, cwd `workspace/`, timeout `pre_script.timeout_sec` default 60s, uncharged against `max_tool_iterations`); stdout up to 8000 chars injects as `<pre_script_output>`. Disabled cleanly with `pre_script.enabled = false`.
- **Sentinels:** Start-anchored `HEARTBEAT_OK` logs a compact line while keeping the archive narrative; start-anchored `[SILENT]` suppresses notification emission completely (failures are never suppressed).

## HTTP API & Web UI

All `/api/schedules` endpoints require session cookie auth (`src/decafclaw/web/schedule_routes.py`):
- `GET /api/schedules` — list discovered schedules (`source_tier`, `has_overlay`, `next_run_iso`, `last_run_iso`, `modified`)
- `GET /api/schedules/{name}` / `PUT /api/schedules/{name}` — inspect or update (writes admin overlay for skill schedules; edits standalone in place)
- `POST /api/schedules/{name}/run` — immediate background run (returns `202` `{conv_id, task_name, started_at}`)
- `DELETE /api/schedules/{name}/overlay` — revert admin overlay to skill default
- `GET /api/models` — available model configs for dropdowns

The Web UI **Schedules** sidebar tab provides toggles, metadata chip editors, Milkdown body editor, **Run now**, **Reset to default**, and `?schedule={name}` deep links ([Web UI](../interfaces/web-ui.md#files-schedules-calendar-tags-bookmarks)).

# Scheduled Tasks

Cron-style tasks (`src/decafclaw/schedules.py`) that run as independent `TurnKind.SCHEDULED_TASK` (`TaskMode.SCHEDULED`) turns on a 60-second poll timer (`croniter`).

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
| `schedule` | yes* | — | 5-field cron expression — or a natural-language condition string (advisory only; see [Declarative triggers](#declarative-triggers)) |
| `trigger` | no | — | Declarative preconditions evaluated against the Mise en Place snapshot, plus `cooldown` ([Declarative triggers](#declarative-triggers)) |
| `channel` | no | — | Mattermost channel ID for output (omit for log/inbox only) |
| `enabled` | no | `true` | Enable/disable flag |
| `model` | no | — | Named `model_configs` key (`effort` accepted as legacy alias) |
| `allowed-tools` | no | all | Tool allowlist (automatically adds `tool_search` and `activate_skill` escape hatches) |
| `shell_patterns` | no | derived | Derived from `shell(...)` entries in `allowed-tools`; editable in UI, not a raw frontmatter key |
| `email-recipients` | no | — | Pre-approved addresses/`@domain` for `send_email` ([Email](email.md)) |
| `pre_script` | no | — | Admin/bundled-only Python script under `data/{agent_id}/` (not `workspace/`) run before turn |
| `required-skills` | no | — | Skills pre-activated before turn |
| `heavy` | no | `false` | Serialize this task against other heavy tasks; one heavy turn runs at a time ([Capacity-aware dispatch](#capacity-aware-dispatch)) |
| `requires-capacity` | no | — | Name of a [Mise en Place](mise.md) section whose status gates this task; the task defers unless the section reports `ok`/`ripe` |
| `deadman` | no | — | Silence-monitoring threshold: a duration (`48h`, `2d`, `1w`, or bare seconds) — the maximum allowed interval between productive (non-quiet) runs ([Silence monitoring](#silence-monitoring--958)) |
| `quiet-streak` | no | — | Silence-monitoring threshold: alert on the Nth consecutive quiet (`HEARTBEAT_OK`) cycle ([Silence monitoring](#silence-monitoring--958)) |
| `run-mode` | no | — | Per-pipeline autonomy trust dial (`auto`, `supervised`, `manual`); empty/absent inherits the global `run_mode` ([Run modes](#run-modes--2167)) |

\* A file needs `schedule:`, `trigger:`, or both; a file with neither is skipped with a warning.

Unrecognized frontmatter keys log a warning and are dropped on the next UI/API save.

## Declarative triggers

A schedule can declare *when it is worth running* instead of *when the clock
says so* (`src/decafclaw/schedule_triggers.py`, #2163). `trigger:` frontmatter
carries structured predicates evaluated deterministically against the
[Mise en Place](mise.md) snapshot — a task whose preconditions are not
satisfied is skipped without spending an LLM turn.

```markdown
---
trigger:
  gh.untriaged_issues: ">0"
  vault_cadence: "ripe"
  cooldown: "4h"
---
```

Predicate key forms:

- `section` — the section the snapshot resolves by that name: a status-word
  operand (`ripe`, `idle`, …) compares `status`; a numeric operand compares
  `attention_count`.
- `section.data_key` — a value inside that section's `data` dict
  (e.g. `vault_cadence.unprocessed_journal_entries: ">0"`).
- `data_key` (no dot, no such section) — scanned across every section's
  `data`; satisfied when any section reports a matching value (this is how
  skill-contributed probes like `untriaged_issues` are addressed without
  naming the contributing skill).

Operand forms: `>`, `>=`, `<`, `<=`, `==`, `!=` with a number or a status
word, or a bare status word / number (equality). Relational operators on
statuses have no defined meaning and never fire. A `fault` section, a
missing section, a missing data key, or an absent snapshot never satisfies
a predicate — an unverifiable precondition is an unmet one, so the task is
skipped (fail closed). All predicates must hold (AND).

`cooldown` (`90s`/`30m`/`4h`/`2d`/`1w`, or a bare number of seconds) is the
minimum interval between runs, enforced from the same
`workspace/.schedule_last_run/` timestamps the clock uses. Last-run is
written when the turn launches, and the overlap guard still prevents a task
running twice at once — together they stop rapid re-triggering.

Composition rules in the 60-second timer:

- `trigger:` only — runs when cooldown has elapsed and all predicates hold;
  a cooldown-only trigger (no predicates) needs no snapshot at all.
- `schedule:` cron + `trigger:` — both gates must pass (AND): cron sets the
  earliest fire time, the trigger the readiness.
- `schedule:` cron only — unchanged clock behavior.
- `schedule:` natural-language string only — advisory: the timer never fires
  it on its own; the text rides the prompt (`Activation condition: …`) of
  any run it does get (manual run, cron, or trigger). A typo'd cron
  expression is interpreted as this kind of string, so a demand-driven task
  that must fire needs `trigger:`.

`schedules.find_ripe_tasks(config, tasks, snapshot)` exposes the same
readiness check as a matcher for other dispatchers: it filters
trigger-declaring tasks to those ripe right now. Skill-facing schedules
(`SCHEDULE.md` sidecars) are ordinary tasks in that list, so it answers
"which skills are ripe for execution right now?" without an LLM call.

Trigger collection respects `mise.enabled`: when mise is disabled, tasks
with predicates stay skipped (no snapshot to evaluate against) while
cooldown-only triggers still fire.

## Permissions are tier-dependent

Every tier can **restrict** tools via `allowed-tools`, but **pre-approvals** (`shell(...)`, `email-recipients`, `pre_script`) apply **only at `admin` and `bundled` tiers** (never `workspace` or `extra`). Unattended turns deny unapproved shell/skill requests.

- **`required-skills`:** Only capability-tier skills (`skills.grants_schedule_capability(info)` — trusted placement OR `config.trusted_workspace_skills` promotion) are pre-activated and injected into `<loaded_skills>`.
- **`$SKILL_DIR`:** Resolved against `discovered_skills`; workspace-tier skills are refused so pre-approved `shell($SKILL_DIR/...)` patterns never point into agent-writable directories.

## Run modes (#2167)

The autonomy trust dial says how much autonomy unattended pipelines get. It
lives in `src/decafclaw/run_mode.py` and has three positions:

| Mode | Schedule | Dispatch | Landing / merging |
|------|----------|----------|-------------------|
| `auto` (default) | automatic | automatic | automatic when test gates pass |
| `supervised` | automatic | automatic | pauses at an operator review barrier — never merges to main without explicit operator confirmation |
| `manual` | operator-triggered only | operator-triggered only | nothing runs unattended |

**Configuration.** The global default is the top-level `run_mode` field in
`config.json` (env: `DECAFCLAW_RUN_MODE`, then `RUN_MODE`); an unrecognized
value warns and falls back to `auto` rather than failing the load. A
per-pipeline override is the `run-mode` frontmatter key on a schedule file —
this is also the per-skill override, since skills schedule themselves through
their `SCHEDULE.md` sidecar, and any skill schedule can be overridden through
an admin overlay. Resolution: task override → global `run_mode` → `auto`.

**Runtime switching.** `decafclaw mode` prints the effective mode;
`decafclaw mode set supervised` validates and writes `config.json` — the
running daemon picks the change up through the config watcher within a poll
interval. The Web UI reports the effective mode per schedule (sidebar badge,
run-mode select in the schedule editor) and accepts per-schedule overrides
through `PUT /api/schedules/{name}` (`run_mode: ""` clears the override).

**Enforcement.** In `manual` mode the schedule timer never auto-dispatches a
task whose effective mode is manual: the task stays due (last-run is not
written) until the operator triggers it — Web UI "Run now" or
`POST /api/schedules/{name}/run`. In `supervised` mode every scheduled turn's
prompt carries a `<run_mode>` block: the agent may plan, code, and test
autonomously in an isolated branch or worktree, but must not merge, land, or
push to main without explicit operator confirmation — it prepares the branch,
passes the gates, and asks for review instead. `auto` mode injects nothing
(it is the silent default, the pre-#2167 behavior).

**Telemetry.** The `ready` lifecycle announcement in `state.jsonl` carries
`run_mode`, and an in-place mode change applied by the config watcher appends
a record (`previous`, `current`, `trigger`, `t`, `pid`) to the fail-open
`workspace/telemetry/run_mode.jsonl` sidecar.

**External pipelines.** Pipeline tooling outside the agent (e.g. `ghflow`'s
merge queue) reads the same dial through `decafclaw mode` / `config.json`
rather than reimplementing it; the contract predicates `auto_dispatches()`
and `landing_requires_confirmation()` are the single source of truth.

## Execution features

- **Global switch:** `schedules.enabled: false` (`SCHEDULES_ENABLED=false`) disables the schedule timer completely ([Configuration](../setup/config.md#schedules-pre_script-restart-background-file_watch)).
- **Last-run tracking & overlap:** State persists in `workspace/.schedule_last_run/`; running tasks are skipped on overlap.
- **Pre-agent scripts (`pre_script`):** Runs via `sys.executable` (no shell, cwd `workspace/`, timeout `pre_script.timeout_sec` default 60s, uncharged against `max_tool_iterations`); stdout up to 8000 chars injects as `<pre_script_output>`. Disabled cleanly with `pre_script.enabled = false`.
- **Sentinels:** Start-anchored `HEARTBEAT_OK` logs a compact line while keeping the archive narrative; start-anchored `[SILENT]` suppresses notification emission completely (failures are never suppressed).
- **Structured status (#553):** Scheduled/heartbeat turns prefer the `heartbeat_status` tool (`status="quiet"` or `"action_needed"`) over the text sentinel. The verdict rides on the turn result's `data`, quiet cycles stay normal-priority, `action_needed` raises a high-priority alert, and the notification body uses the tool's `summary` so sentinel text never leaks. `is_heartbeat_ok()` still accepts a leading `HEARTBEAT_OK` as a backwards-compatible fallback.

## Silence monitoring (#958)

A scheduled task can fail *silently*: it keeps firing on schedule and keeps
answering `HEARTBEAT_OK`, yet stops producing meaningful work — the upstream
source went stale, the condition is always empty, the artifact never appears
again. Nothing errors, so nothing alerts. Two optional per-task frontmatter
thresholds (`src/decafclaw/schedule_silence.py`) turn that silence into a
loud, high-priority notification:

```markdown
---
schedule: "0 9 * * *"
deadman: "48h"      # alert when no productive run for 48h
quiet-streak: 14    # alert on the 14th consecutive quiet cycle (and every multiple)
---
```

- **Quiet cycle** — `is_heartbeat_ok(result)` is true: the turn called
  `heartbeat_status(status="quiet")` or answered with the legacy
  `HEARTBEAT_OK` fallback. Quiet runs increment the task's streak; any
  non-quiet run (including errors — a loud error is not silence) resets it
  and moves the dead-man baseline.
- **`deadman: <duration>`** — the maximum allowed interval between
  productive runs. Exceeding it fires a `Scheduled task stalled: <name>`
  alert (priority `high`, category `schedule`), which repeats every
  `deadman` seconds while the task stays stalled. The baseline is the last
  productive run, or — if the task has never been productive — its first
  observed run.
- **`quiet-streak: <N>`** — fires on the Nth consecutive quiet cycle and
  again on every subsequent multiple (N, 2N, 3N, …), so a permanently
  stalled task keeps a periodic reminder without alerting on every cycle.
- An unparseable `deadman:` or non-integer `quiet-streak:` logs a warning
  and disables that rule (it never rejects the whole schedule file).
- State persists as human-readable JSON in
  `workspace/.schedule_silence/<task>.json` (the same pattern as
  `.schedule_last_run/`), so streaks survive restarts. Tracking is
  fail-open: a tracking failure is logged and never breaks the scheduled
  turn that triggered it.
- `health_status` (and the HTTP `/health` endpoint) reports per-task
  `consecutive_quiet`, productive-output recency, and a **STALLED** marker
  for tasks past their threshold.

Limit: in-process detection can only fire when a task actually runs. A
scheduler that dies entirely produces no runs to evaluate — that failure
mode needs external dead-man monitoring (systemd, healthchecks.io).

## Capacity-aware dispatch

The timer does not fire every due task the moment its cron slot arrives. Before launching a due task it runs three capacity rules (`decafclaw.schedules._capacity_deferral`); a task that fails any rule is **deferred** — it stays due and is retried on the next poll tick rather than dropped, and its `last_run` is not written, so a deferred task is never silently skipped (#2164).

- **Concurrency cap** — at most `schedules.max_concurrent_tasks` (`SCHEDULES_MAX_CONCURRENT_TASKS`, default 2) scheduled turns run at once. A burst of staggered cron slots defers the overflow instead of stampeding local compute. Values below 1 are clamped to 1.
- **Heavy serialization** — a task marked `heavy: true` defers while another heavy task is in flight; the bundled `dream` and `garden` schedules are heavy, so the two nightly vault passes never overlap on a small VM. `last_run` is written only once the heavy task actually starts.
- **Declared capacity** — `requires-capacity: <section>` defers unless the collected [Mise en Place](mise.md) snapshot carries that section with status `ok` or `ripe`. A missing section, a `waiting`/`idle`/`fault` status, or a collection error all fail closed (defer). The `scavenger` skill contributes a `scavenger` capacity probe, so `requires-capacity: scavenger` defers heavy compile/test work while every fleet host is leased.

The timer collects the mise snapshot once per tick (only when a capacity-gated task is due) and shares it across every gated task in that tick. A failing collector degrades to "no capacity verifiable" — gated tasks defer rather than launch blind.

## HTTP API & Web UI

All `/api/schedules` endpoints require session cookie auth (`src/decafclaw/web/schedule_routes.py`):
- `GET /api/schedules` — list discovered schedules (`source_tier`, `has_overlay`, `next_run_iso`, `last_run_iso`, `modified`)
- `GET /api/schedules/{name}` / `PUT /api/schedules/{name}` — inspect or update (writes admin overlay for skill schedules; edits standalone in place)
- `POST /api/schedules/{name}/run` — immediate background run (returns `202` `{conv_id, task_name, started_at}`)
- `DELETE /api/schedules/{name}/overlay` — revert admin overlay to skill default
- `GET /api/models` — available model configs for dropdowns

The Web UI **Schedules** sidebar tab provides toggles, metadata chip editors, Milkdown body editor, **Run now**, **Reset to default**, and `?schedule={name}` deep links ([Web UI](../interfaces/web-ui.md#files-schedules-calendar-tags-bookmarks)).

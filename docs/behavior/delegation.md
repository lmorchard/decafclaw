# Sub-Agent Delegation

`delegate_task` (`src/decafclaw/tools/delegate.py`) forks child agents for focused subtasks, or runs parallel batches (`delegate_task(task=[...])` / `delegate_tasks`).

## Usage & Parameters

Each child starts with an empty history, focused system prompt, inherited parent tools/activated skills (minus `delegate_task`), shared cancel event, and parent `skill_data`.

| Parameter | Description |
|---|---|
| `task` | Task string or list of task strings (parallel dispatch) |
| `model` | Named `model_configs` key (omit to inherit parent; with `agent`, resolves the profile's ordered preferences) |
| `max_iterations` | Tool-iteration cap (default `agent.child_max_tool_iterations`, 10; clamped to `agent.max_tool_iterations`) |
| `agent` | Name of an `agents/<name>.md` specialist profile ([Agent Profiles](../agents/profiles.md)); the child runs with only that profile's prompt, pinned skills, and declared tool/MCP/model/iteration policy |
| `read_only` | `true` strips write-capable tools (`writes != false`, fail-closed) and adds read-only instructions |
| `allow_vault_retrieval` | Opt child into proactive turn-start memory retrieval (default `false`) |
| `allow_vault_read` | Opt child into `vault_read`, `vault_search`, `vault_list`, `vault_backlinks` (default `false`) |
| `return_schema` | JSON-schema hint; child emits prose + fenced JSON parsed onto `ToolResult.data` (silent fallback on parse failure) |
| `background` | `true` returns `[subagent spawned: {child_conv_id}]` immediately; manage via `subagent_list` / `subagent_cancel` (cannot combine with `return_schema`) |

**Vault writes** (`vault_write`, `vault_edit`, `vault_append`, `vault_replace_lines`, `vault_journal_append`, `vault_delete`, `vault_rename`) are categorically blocked for children regardless of flags.

## Specialist profiles

`agent="<name>"` runs the child as an `agents/<name>.md` profile instead of a
generic fork: stripped prompt (profile body + trusted pinned skill bodies
only), profile-only skill activation, and the profile's declared tool/MCP/model/
iteration policy. The child's tool set is intersected with the caller's
`tools.allowed`, so a specialist cannot escalate past its caller's bounds;
`mode: session` profiles are rejected. Available profiles are listed in the
orchestrator's system prompt (`<agent_catalog>`) with one-line descriptions.
See [Agent Profiles](../agents/profiles.md) for the full scoping rules.

## Parallel dispatch

- Up to `agent.max_parallel_delegates` (3) children run concurrently; batch size is capped at `agent.max_tasks_per_delegate_call` (10).
- Child failures/timeouts (`[subtask timed out after Ns]`) are isolated per item in `ToolResult.data.results`.
- Per-child UI events are suppressed in batch mode; parent emits aggregate `tool_status`.

## Session messaging (`session_send`)

`src/decafclaw/session_messaging.py` lets conversations exchange messages (`{parent}--child-{hex}`):
- **Session-scoped by default** (`cross_session=true` reaches other conversations owned by the same user, attributed and guarded against ping-pong replies).
- **`mode="wake"`** (default): queues a rate-limited `TurnKind.WAKE` turn without interrupting in-flight turns.
- **`mode="note"`**: appends a passive message to the target archive without triggering a turn.
- **`home`/`lobby` targets** resolve to the user's canonical Home conversation (`web-<user>-home`), lazily creating it when it has never been opened (#2341).
- **`expects_decision=true`** marks a wake as an attention/decision request (#2341): the target presents the question to the user and relays the human's answer back to `reply_to` (default: the sending conversation) via `session_send`. When no client is subscribed to the target, a high-priority `decision` notification deep-links it (`conv://<id>`). See [Mise en Place](mise.md) for the Home attention desk's state context.

## Configuration & Limitations

| Env var | Default | Description |
|---|---|---|
| `CHILD_MAX_TOOL_ITERATIONS` | `10` | Default child iteration cap |
| `CHILD_TIMEOUT_SEC` | `300` | Per-child timeout (seconds) |
| `MAX_PARALLEL_DELEGATES` | `3` | Concurrent batch cap |
| `MAX_TASKS_PER_DELEGATE_CALL` | `10` | Max tasks per `delegate_tasks` call |
| `MAX_CONCURRENT_TOOLS` | `5` | Global outer tool semaphore |

Limitations: no nested delegation, no live text streaming to parent UI, and `delegate_tasks` shares one parameter set across the batch.

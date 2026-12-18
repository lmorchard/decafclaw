# Sub-Agent Delegation

`delegate_task` (`src/decafclaw/tools/delegate.py`) forks child agents for focused subtasks, or runs parallel batches (`delegate_task(task=[...])` / `delegate_tasks`).

## How it works

`delegate_task` forks a child agent with a fresh `Context`: the child runs an isolated loop, reports a structured result back to the parent, and its transcript stays out of the parent's history. `delegate_tasks` runs a batch of children concurrently with a staggered start; specialist profiles (`agents/`) supply identity and tool restrictions.

## Usage & Parameters

Each child starts with an empty history (a `conv_id` follow-up continues with
the child's prior turns), a focused system prompt, inherited parent tools/activated skills (minus `delegate_task`), shared cancel event, and parent `skill_data`.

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
| `conv_id` | Continue an existing child conversation (multi-turn consultation, #2300): pass the `child_conv_id` from an earlier result. The child keeps its prior turns, profile, pinned skills, and tool restrictions. Must be a child of this conversation; unrelated ids are refused. Cannot combine with a task list |

**Vault writes** (`vault_write`, `vault_edit`, `vault_append`, `vault_replace_lines`, `vault_journal_append`, `vault_delete`, `vault_rename`) are categorically blocked for children regardless of flags.

## Multi-turn consultation and the profile sidecar

Every `delegate_task` result (awaited or background) carries the
`child_conv_id` on `ToolResult.data`. Passing it back as `conv_id` consults
the same child again: the follow-up loads the child's archive history
instead of starting amnesic, and restores the child's persisted binding.

The binding lives in a per-conversation sidecar (`agent_profile.json`, next
to the skills sidecar; `src/decafclaw/persistence.py`), written when the
child spawns: profile name, `is_child`, parent conv id, the spawn-resolved
tool allowlist, and the resolved model. `_setup_turn_state` (`src/decafclaw/agent.py`)
applies it on **every** turn targeting that conversation — including turns
that arrive without the delegate setup closure, like a `session_send` WAKE
or a resume. A woken child therefore keeps `is_child=True`, its
`ComposerMode.SPECIALIST` prompt (no global `AGENT.md`/`USER.md`), its
intersected tools, and its archive history.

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
- Prefix-cache stagger (#2437): same-model siblings hold until the leader child (child 0) emits its first LLM signal — the provider prompt prefix cache is then readable — or the leader finishes, or `agent.delegate_prefix_stagger_sec` (default 60s, `<= 0` disables) elapses. The batch pays one cold prefill per model instead of N; children on a different model never wait on each other.
- Child failures/timeouts (`[subtask timed out after Ns]`) are isolated per item in `ToolResult.data.results`.
- Per-child UI events are suppressed in batch mode; parent emits aggregate `tool_status`.

## Session messaging (`session_send`)

`src/decafclaw/session_messaging.py` lets conversations exchange messages (`{parent}--child-{hex}`):
- **Session-scoped by default** (`cross_session=true` reaches other conversations owned by the same user; the message is attributed to the sending session and guarded against bare automatic acknowledgements, which would ping-pong two sessions).
- **`mode="wake"`** (default): queues a rate-limited `TurnKind.WAKE` turn without interrupting in-flight turns — the target reacts to the message and acts when it calls for it (#2423). `BACKGROUND_WAKE_OK` stays reserved for messages that need nothing.
- **`mode="note"`** (explicit opt-in for FYI-only traffic): appends a passive message to the target archive without triggering a turn; the web UI labels the row "no turn started" so the silence is explained (#2423).
- **Sibling wakes** (child → sibling child of the same root) restore the target's profile sidecar (#2300) and carry a ping-pong guard: a child that already handled `SIBLING_WAKE_MAX_PER_WINDOW` (6) sibling wakes inside `SIBLING_WAKE_WINDOW_SEC` (300s) drops the excess (`sibling_dropped` on the returned future) so two specialists cannot reply-loop indefinitely. The general wake rate limiter still applies on top.
- **`home`/`lobby` targets** resolve to the user's canonical Home conversation (`web-<user>-home`), lazily creating it when it has never been opened (#2341).
- **`parent`/`root` targets** give a delegated child a named return channel (#2492): `session_send(target_conv_id="parent", ...)` resolves to the conversation that delegated this task, so a specialist can report back without knowing or being told any conversation id. `parent_conv_id_of` splits at the FIRST `--child-` marker, so for a grandchild "parent" is the top-level session owner. A non-child conversation naming `parent` gets a clear error, never a self-target. `reply_to="parent"` resolves the same way for decision relays. Every child — generic or specialist — learns the channel through a system-prompt addendum, so the alias has an audience.
- **`expects_decision=true`** marks a wake as an attention/decision request (#2341): the target presents the question to the user and relays the human's answer back to `reply_to` (default: the sending conversation) via `session_send`. When no client is subscribed to the target, a high-priority `decision` notification deep-links it (`conv://<id>`). See [Mise en Place](mise.md) for the Home attention desk's state context.
- **`ask_user_text` / `ask_user_multiple_choice` from a child**: children inherit the parent's confirmation channel (the manager's `_build_context` respects a binding `context_setup` installed, instead of re-binding to the child conv id, which has no live subscribers), so a child's widget surfaces in the PARENT conversation and the human's answer resumes the child's turn (#2492).

## Configuration

| Env var | Default | Description |
|---|---|---|
| `CHILD_MAX_TOOL_ITERATIONS` | `10` | Default child iteration cap |
| `CHILD_TIMEOUT_SEC` | `300` | Per-child timeout (seconds) |
| `MAX_PARALLEL_DELEGATES` | `3` | Concurrent batch cap |
| `MAX_TASKS_PER_DELEGATE_CALL` | `10` | Max tasks per `delegate_tasks` call |
| `DELEGATE_PREFIX_STAGGER_SEC` | `60` | Prefix-cache stagger cap for same-model batch siblings (seconds; `<= 0` disables) |
| `MAX_CONCURRENT_TOOLS` | `5` | Global outer tool semaphore |

Limitations: no nested delegation, no live text streaming to parent UI, and `delegate_tasks` shares one parameter set across the batch.

## See also

- [Specialist Profiles](../agents/profiles.md)
- [Tool Reference](../tools/reference.md)
- [Architecture Overview](../architecture/overview.md)
- Tests: [`tests/test_delegate.py`](../../tests/test_delegate.py), [`tests/test_delegate_specialist.py`](../../tests/test_delegate_specialist.py), [`tests/test_delegate_prefix_stagger.py`](../../tests/test_delegate_prefix_stagger.py)

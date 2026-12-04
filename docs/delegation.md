# Sub-Agent Delegation

The `delegate_task` tool lets the agent fork a child agent to handle a focused subtask. For batches of subtasks to execute in parallel, `delegate_task` accepts a list of tasks (or the alias `delegate_tasks` can be called) — see [Parallel dispatch](#parallel-dispatch).

## Usage

The agent calls `delegate_task` with a single task description:

```json
{"task": "Look up the weather in Portland"}
```

Or with a list of tasks to execute in parallel:

```json
{
  "task": [
    "Summarize repo A README",
    "Summarize repo B README",
    "Summarize repo C README"
  ]
}
```

Each call spawns an independent child agent that:
- Gets a fresh, empty conversation history
- Inherits the parent's tools and activated skills (minus `delegate_task` to prevent recursion)
- Uses a focused system prompt ("Complete the following task. Be concise and focused. Return your result directly.")
- Shares the parent's cancel event (so user cancellation stops children too)
- Inherits skill_data (e.g. vault base path)

## Parameters

| Field | Required | Description |
|-------|----------|-------------|
| `task` | Yes | Task description — becomes the child agent's user message |
| `model` | No | Named model config for the subtask. Omit to inherit parent's model. See [Model Selection](model-selection.md). |
| `max_iterations` | No | Tool-iteration budget per child. Omit (or `0`) for `agent.child_max_tool_iterations` (default 10). Raise it for research-heavy children; values above the parent's `agent.max_tool_iterations` are clamped. See [Iteration budget](#iteration-budget). |
| `allow_vault_retrieval` | No | Opt the child INTO proactive memory retrieval at turn start. Default `false`. See [Vault access](#vault-access). |
| `allow_vault_read` | No | Opt the child INTO read-side vault tools (`vault_read`, `vault_search`, etc.). Default `false`. See [Vault access](#vault-access). |
| `return_schema` | No | JSON-schema-shaped object describing the structured return shape. When supplied, the child is instructed to emit prose followed by a fenced JSON block; the parsed object lands on `ToolResult.data`. See [Structured returns](#structured-returns). |
| `background` | No | Run the child asynchronously (fire-and-forget). `true` returns a spawn ack with a `child_conv_id` immediately; the child runs in the background and its result is not returned to this turn. `false` (default) awaits the child and returns its answer. Cannot be combined with `return_schema`. |
| `read_only` | No | Run the child in read-only mode: strip write-capable tools (per-tool `writes` flag) and append read-only instructions to the child system prompt. Use for analysis, review, search, and planning subtasks that must not change anything. Default `false`. |

## Iteration budget

Every child gets its own tool-iteration budget, independent of the parent's turn (#1827). The default is `agent.child_max_tool_iterations` (10): enough for a child that reads a few files and reports, and deliberately low because `delegate_task` fans out to several children concurrently and every iteration is an LLM round-trip.

Pass `max_iterations` when the task is known to be expensive — research children that fetch multiple sources, or multi-step investigations where the default cap would truncate work mid-stream.

- Omitted (or `0`) keeps the default child budget; behavior is unchanged.
- An explicit value is honored up to the parent's `agent.max_tool_iterations` (default 200). Larger values are clamped to that ceiling, so a batch cannot authorize fan-out more expensive than a parent-equivalent turn per child.
- `delegate_tasks` applies the same budget to every child in the batch.

A child that exhausts its budget still gets one grace turn to summarize accumulated work, but sizing the budget up front avoids relying on it.

## Read-only mode

For analysis, review, search, and planning subtasks that must not change anything, the parent passes `read_only=true` to `delegate_task` (or `delegate_tasks`).

- The child's tool set is filtered down to tools whose definition declares `"writes": false`.
- The child's system prompt gets a read-only instruction (`_READ_ONLY_INSTRUCTION`) telling it not to create, change, move, or delete anything and to report recommended changes in its answer.

Write-capable tools — `workspace_write`, `shell`, `shell_background_*`, `http_request`, `send_email`, `send_notification`, admin and vault writes, and similar — are removed. Tools whose definitions are missing or lack a `writes` key count as writes (fail-closed), so dynamically registered contrib / workspace / MCP tools drop out too.

The default (`read_only` unset) keeps today's behavior: inherit the parent's full tool set minus the categorical excludes.

## Vault access

By default, child agents have **no vault access at all** — no proactive retrieval, no read tools, no write tools. The parent opts the child in via flags on `delegate_task`:

| Flag | Effect |
|---|---|
| `allow_vault_retrieval=True` | Child runs the proactive memory retrieval at turn start (`skip_vault_retrieval=False`). |
| `allow_vault_read=True` | Child can call `vault_read`, `vault_search`, `vault_list`, `vault_backlinks`. |

**Vault writes are categorically blocked** for children regardless of flags. The set is hardcoded in `_VAULT_WRITE_TOOLS` and includes `vault_write`, `vault_edit`, `vault_append`, `vault_replace_lines`, `vault_journal_append`, `vault_delete`, and `vault_rename`. If the child's work should land in the vault, the parent does the write itself after the child returns — keeps the audit trail in the parent's conversation.

The default-deny posture means the child gets isolated context: no auto-injected memory, no vault tools. Use the flags when the subtask genuinely needs them (e.g. "research X across the vault" → `allow_vault_read=True`; "summarize my last conversation about Y given my preferences" → both flags).

This is a behavior tightening from earlier versions where children inherited every parent vault tool by default; see #396.

## Results

- Awaited (`background` unset / `false`): returns the child's text response wrapped in a `ToolResult`.
- Fire-and-forget (`background: true`): returns the spawn ack (`[subagent spawned: {child_conv_id}]`) with `ToolResult.data.child_conv_id` set; poll via `subagent_list` and abort via `subagent_cancel`.
- When `return_schema` is supplied and the child emits valid JSON, the parsed object also lands on `ToolResult.data` — auto-rendered as a fenced JSON block in the tool result content for the parent agent.
- Failures returned as error text — one child failing doesn't affect siblings.
- Timeouts return `[subtask timed out after Ns]`.

## Structured returns

For subtasks where the parent needs specific fields (counts, lists, scores) rather than just a prose summary, supply a `return_schema` hint. The child's system prompt gets an addendum instructing it to emit prose first, then a fenced ```json block matching the shape. After the child completes, `delegate_task` parses the JSON out of the response and populates `ToolResult.data`.

```python
# Example call (LLM-emitted tool call):
delegate_task(
    task="Audit the auth module for security issues. List each issue with severity.",
    return_schema={
        "issues": [
            {"file": "string", "line": "int", "severity": "low|medium|high", "summary": "string"}
        ],
        "overall_severity": "low|medium|high"
    }
)
```

The parent receives both halves:

- `ToolResult.text` — the child's prose explanation, with the fenced JSON block stripped so it doesn't duplicate the auto-rendered structured block.
- `ToolResult.data` — the parsed object, ready for the parent to operate on directly without re-parsing.

**The schema is a hint, not enforced.** No JSON-schema library is involved; the child's emitted JSON is parsed verbatim. If you need strict schema validation, do it on `ToolResult.data` from the parent side.

**Parse failures fall through silently.** If the child forgets the JSON block, emits malformed JSON, or just ignores the instruction, the parent receives `ToolResult(text=raw_response)` with no `data` field — a debug log records the fallback. No retry is attempted (the child has already done the work; the prose half is usually still useful).

See #395 for the design rationale.

## Parallel dispatch

Pass a list of task descriptions to `delegate_task(task=[...])` (or use the alias `delegate_tasks(tasks=[...])`) to run them as concurrent child agents under a single tool call. Use it when you have a known list of similar investigations — per page, per file, per topic — that don't need to talk to each other.

```python
# Example call (LLM-emitted tool call):
delegate_task(
    task=[
        "Summarize the README in repo A",
        "Summarize the README in repo B",
        "Summarize the README in repo C",
    ],
    return_schema={"summary": "string", "main_topic": "string"},
)
```

**Result shape:**

```json
{
  "summary": {"total": 3, "ok": 2, "failed": 1},
  "results": [
    {"index": 0, "ok": true, "text": "...", "data": {"summary": "...", "main_topic": "..."}},
    {"index": 1, "ok": true, "text": "...", "data": {"summary": "...", "main_topic": "..."}},
    {"index": 2, "ok": false, "error": "[error: subtask timed out after 300s]"}
  ]
}
```

- `ToolResult.text` — one-line summary (e.g. `"3 subtasks: 2 succeeded, 1 failed"`).
- `ToolResult.data.results` — per-task entries in input order, each with `index`, `ok`, and either `text`/`data` (success) or `error` (failure).
- `ToolResult.data.summary` — total/ok/failed counts.

**Shared params, not per-task.** `model`, `max_iterations`, `allow_vault_retrieval`, `allow_vault_read`, and `return_schema` all apply to every task in the batch. If you genuinely need per-task overrides, fall back to multiple singular `delegate_task` calls.

**Concurrency cap.** At most `agent.max_parallel_delegates` children run at once (default 3). The remaining queue waits inside the gather. The total batch size is also capped at `agent.max_tasks_per_delegate_call` (default 10) to prevent fan-out blowup — over-cap requests fail fast with a clear error.

**Failure isolation.** One child raising or timing out does not abort siblings. Each per-task entry carries its own `ok` flag and (on failure) an `error` string lifted from the child's `ToolResult.text`.

**Per-child events are suppressed from the parent UI.** Each child publishes its tool-status events to a unique override id rather than the parent's subscriber, so you don't get N concurrent tool streams flooding the parent conversation. The parent emits one aggregate `tool_status` event per child completion (`"2/3 subtasks complete"`).

**Cancellation.** The parent's cancel event flows through the gather — cancelling the parent turn cancels in-flight children too.

See #397 for the design rationale.

## Session messaging (#1114)

Delegated children run inside the parent's **session**: child conversation ids follow `{parent}--child-{hex}` (#1112), and a standalone conversation is its own single-conversation session. The `session_send` tool posts an asynchronous message from any conversation in that session to the session root or a child of it — or, with `cross_session=true`, to any conversation owned by the user:

- **Delivery is a WAKE turn.** The message triggers a real handling turn in the target conversation, queued behind any in-flight turn — it never interrupts one (#1114 success condition 3), even when `turn_on_new_message` is `"cancel"` (that interaction is USER-turn-only). It is not rendered as a user message. Wakes are rate-limited per conversation (`wake_max_per_window` within `wake_window_sec`); excess sends are dropped and reported to the sender.
- **Fire-and-forget.** The call returns once the message is enqueued (the target's inbox append is the audit trail). It does not return the target's reply — a reply, if wanted, arrives later as another `session_send`. For a synchronous child result, use `delegate_task`.
- **Session-scoped by default.** Sends to conversations outside the sender's session — anything that isn't the session root or a child of it — are refused unless the caller opts in with `cross_session=true` (#2177).
- **Cross-session dispatch (#2177).** With `cross_session=true`, the target may be any conversation owned by the same user (the population `session_list` / `session_search` surface); targets owned by other users or missing from the index are refused. The delivered turn is attributed to the sending session — `[Message from session '<title>' (`<conv_id>`)]` — and explicitly expects no automatic reply, so two sessions cannot ping-pong wake turns. Wake sends remain rate-limited per conversation. The no-automatic-reply guard keeps one intentional carve-out: a note that explicitly asks for action may be acted on (the per-conversation wake rate limiter still caps any ping-pong loop), so dispatches can carry actionable requests without weakening the guard.
- **Delivery modes.** `mode="wake"` (default) queues the wake turn described above. `mode="note"` appends the message to the target's transcript archive as a passive note: it is present when the conversation next runs, but triggers no turn. Cross-session notes are attributed the same way as wake deliveries.

The primitive lives in `src/decafclaw/session_messaging.py` (`deliver_session_message`, plus the child-id helpers `is_child_conv_id` / `parent_conv_id_of`). Note that delegated children are ephemeral (see [Limitations](#limitations)), so the durable flow today is messaging toward the session root: a child posting progress or results to its parent, delivered as a wake turn once the parent's current turn finishes.

See #1114 for the design rationale.

## Configuration

| Env var | Default | Description |
|---------|---------|-------------|
| `CHILD_MAX_TOOL_ITERATIONS` | 10 | Max tool call rounds per child agent |
| `CHILD_TIMEOUT_SEC` | 300 | Timeout in seconds per child agent |
| `MAX_PARALLEL_DELEGATES` | 3 | Max children running simultaneously inside one `delegate_tasks` call |
| `MAX_TASKS_PER_DELEGATE_CALL` | 10 | Max batch size accepted by `delegate_tasks` per call |
| `MAX_CONCURRENT_TOOLS` | 5 | Max parallel tool calls at the agent loop's outer semaphore (applies to all tools) |

## Limitations

- No nested delegation — children cannot call `delegate_task` or `delegate_tasks`
- No streaming of child LLM text to the UI (tool progress and confirmations are visible for singular `delegate_task`; suppressed for `delegate_tasks` per the parallel-dispatch event policy)
- No persistent child conversations — results are ephemeral
- `delegate_tasks` shares one set of params across the batch; per-task overrides require multiple singular `delegate_task` calls

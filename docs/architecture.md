# Architecture Overview

This is a narrative walkthrough for developers new to the DecafClaw codebase. It shows how the moving parts fit together — for reference material on specific subsystems, see the feature docs and [CLAUDE.md](../CLAUDE.md).

## The big picture

```
┌────────────────────────────────────────────────────────────────┐
│                      runner.py (process root)                  │
│                                                                │
│   ┌─────────────┐  ┌──────────────┐                            │
│   │ Mattermost  │  │   HTTP +     │                            │
│   │ websocket   │  │   Web UI     │                            │
│   └──────┬──────┘  └──────┬───────┘                            │
│          │                │                                    │
│          └───────┬────────┘                                    │
│                  ↓                                             │
│                 run_agent_turn(ctx, message, history)          │
│                                                                │
│   ┌────────────────────────────────────────────────────────┐   │
│   │ 1. ContextComposer.compose()                           │   │
│   │    → system prompt + vault + history + tools           │   │
│   │ 2. call_llm(messages, tools)     ← loops              │    │
│   │ 3. if tool_calls: execute concurrently                 │   │
│   │ 4. append results, goto 2                              │   │
│   │ 5. if final text: reflection → deliver                 │   │
│   └────────────────────────────────────────────────────────┘   │
│                           │                                    │
│                           ↓                                    │
│   ┌────────────────────────────────────────────────────────┐   │
│   │ EventBus (events.py): tool_status, llm_start/end, …    │   │
│   │ Subscribers: Mattermost, web UI streams                │   │
│   └────────────────────────────────────────────────────────┘   │
│                                                                │
│   ┌────────────┐  ┌──────────────┐  ┌───────────────────┐      │
│   │ Heartbeat  │  │  Scheduled   │  │  MCP client       │      │
│   │ timer      │  │  task timer  │  │  (stdio + HTTP)   │      │
│   └────────────┘  └──────────────┘  └───────────────────┘      │
└────────────────────────────────────────────────────────────────┘
```

Everything runs in a single async process. Subsystems are parallel `asyncio` tasks coordinated by a shared `EventBus` and a forkable `Context`.

## Entry points and process topology

`runner.py` is the top-level orchestrator. On startup it:

1. Initializes MCP servers (shared across all subsystems)
2. Creates the `ConversationManager` and starts startup recovery as a background task
3. Starts the HTTP server if `http.enabled` (web UI + Mattermost button callbacks)
4. Starts the Mattermost client if credentials are configured
5. Starts the heartbeat timer if an interval is set
6. Starts the scheduled task timer
7. Waits on a shutdown event

All of these run as independent `asyncio.Task`s. They share a single `app_ctx` with an `EventBus` for cross-component events.

Startup recovery (#1645) walks conversation directories once for interrupted confirmations, queued inbox turns, and running workflows. It runs off the listener's critical path; `ConversationManager.enqueue_turn` and confirmation responses wait on a recovery gate, so a request that arrives first queues instead of racing the scan's archive reads. Archive tail reads are limited to files modified inside the 24h confirmation staleness window, and each startup phase logs its elapsed time (`Startup phase:` and `Startup recovery:` lines).

### Shutdown and process exit

`SIGTERM`/`SIGINT`, or a restart requested through `RestartCoordinator`, sets the shutdown event. `run_all` then stops subsystems in reverse order: the on-idle restart drain, model discovery and the config watcher, the schedule/heartbeat timers, the HTTP server (uvicorn `should_exit`, after terminal PTYs are killed), Mattermost, in-flight turns, skill-owned resources, the workspace index refresh loop, and finally MCP servers. `Shutdown complete` is logged only after all of that.

A completed shutdown must end the process, but asyncio's own teardown is not bounded: `asyncio.run` waits for default-executor worker threads (up to 300s), and interpreter exit joins every non-daemon thread. A sync tool call or embedding stuck in a worker thread can therefore leave a live-but-useless daemon that systemd must SIGKILL (#1799). After `Shutdown complete`, `start_app` arms `arm_shutdown_watchdog`: if teardown outlives `SHUTDOWN_EXIT_GRACE_SECONDS`, it logs the lingering tasks and non-daemon thread stacks and calls `exit_process`, which flushes logs and telemetry and exits with `os._exit`. The normal path calls `exit_process` as soon as `asyncio.run` returns. Any task or thread named in that log is a leak worth fixing.

Transports delegate turn lifecycle to the **ConversationManager** (`conversation_manager.py`), which handles context setup, history loading, confirmation persistence, message queuing, and per-conversation event streams. Transports are thin adapters — parse input, subscribe to the conversation's event stream, render output.

- **Mattermost transport** (`mattermost.py`) — websocket input, renders events back to Mattermost
- **Web UI WebSocket** (`web/websocket.py`) — renders events to the browser
- **Heartbeat / scheduled tasks** — enqueue `TurnKind.HEARTBEAT_SECTION` / `TurnKind.SCHEDULED_TASK` turns on the ConversationManager with `TaskMode.HEARTBEAT` / `TaskMode.SCHEDULED`, skipping memory retrieval and reflection

## The forkable Context

The `Context` (`context.py`) is inspired by Go's context pattern. It carries request-scoped state through the call tree.

**Persistent fields:**
- `config` — resolved configuration
- `event_bus` — shared EventBus
- `context_id` — unique per fork, for correlation in logs

**Per-conversation identity:**
- `user_id`, `channel_id`, `thread_id`, `conv_id`

**Grouped state sub-objects:**
- `tokens` — per-turn token counters
- `tools` — activated tool definitions, deferred pool, pre-approvals, dynamic providers
- `skills` — which skills are activated in this conversation, skill-owned data
- `composer` — `ComposerState` tracking what went into the prompt and actual usage

**Per-turn flags:**
- `history`, `messages`, `cancelled` (Event for interruption)
- `is_child` (delegation), `task_mode` (a `TaskMode` member), `skip_reflection`, `skip_vault_retrieval`

**Forking**

Three fork patterns:

```python
# Fork for a new conversation request (shares event bus, fresh state)
req_ctx = app_ctx.fork(conv_id="...", user_id="...", ...)

# Fork for a concurrent tool call (shares conversation state, gets own call_id)
call_ctx = parent.fork_for_tool_call(tool_call_id)

# Construct for a background task (heartbeat/scheduled — sensible defaults)
task_ctx = Context.for_task(config, event_bus, conv_id=..., task_mode=TaskMode.HEARTBEAT)
```

Forking is explicit and cheap. Each fork gets a new `context_id` but keeps the parent's event bus, so events published by any descendant fan out to the same subscribers.

## The EventBus

The EventBus (`events.py`) is a simple in-process pub/sub. Subscribers are callbacks (sync or async) keyed by a subscription ID. `publish(event)` fans out to all subscribers, catching exceptions so one bad subscriber can't break the event.

**Keep subscribers off the loop.** `publish` awaits each async subscriber inline, so a subscriber that does blocking disk/JSON work stalls every other task — including the `/ping` liveness canary (#2251, #2325). Subscribers that parse or rewrite files (`retrieval_telemetry`, `tool_telemetry`, `reflection_metrics`, `backlinks`) offload the work with `asyncio.to_thread`. The JSONL appenders serialize rotation+append with a `threading.Lock`, and the backlinks subscriber serializes its whole index read-modify-write so concurrent `vault_changed` events cannot lose each other's edges. The remaining subscribers are cheap enough to stay inline: `audit_log` appends through a bounded `RotatingFileHandler`, `loop_breaker_telemetry` appends one small row per trip with no full-file scan, `metrics` is in-memory, and `workspace_index` only invalidates its cache and schedules a background refresh. Apply the same rule to any new subscriber.

**Global bus vs per-conversation streams.** The global EventBus is where tools, the agent loop, and subsystems publish raw events. The ConversationManager bridges these to **per-conversation event streams** — transports subscribe via `manager.subscribe(conv_id, callback)` and only receive events for their conversation.

**Why events?** They decouple tool execution from presentation. The agent loop publishes `tool_start`/`tool_end`/`tool_status`/`llm_start`/`llm_end`. Mattermost, the web UI, and the terminal each subscribe to their conversation's stream — they render progress in their own way without the agent knowing which transport is active.

**Event shapes:**
- `tool_start` / `tool_end` — published by the agent loop with `tool_call_id`, `tool_name`, `args`
- `tool_status` — published by tools during execution (progress updates)
- `llm_start` / `llm_end` — turn boundaries
- `llm_chunk` — streaming tokens (subscribed by the transport that's rendering)
- `tool_confirm_request` / `tool_confirm_response` — confirmation round-trips for shell/skill approvals
- `reflection_result` — self-reflection verdict (rendered per configured visibility)
- `recovery_decision` — bounded recovery policy outcome after a recoverable LLM failure (`retry` / `continue` / `stop` with phase and retry-budget state; #1144)

Every event carries enough correlation info (`tool_call_id`, `context_id`) that subscribers can match it to an in-flight UI element.

## A single agent turn

`run_agent_turn(ctx, user_message, history)` is the loop. Here's what it does:

1. **Setup** — fork the context if needed, resolve the active model, apply task mode
2. **Compose context** — `ContextComposer.compose()` builds the full message array: system prompt, extension `PRE_COMPOSE` contributions (proactive vault retrieval, scratchpad notes), referenced pages, history, and classifies tools into active vs deferred. Pre-emptive tool search runs a keyword match against the user message to auto-promote relevant deferred tools into the active set for this turn. Returns a `ComposedContext`. See [Context Composer](context-composer.md), [Tool Priority](tool-priority.md), [Pre-emptive Tool Search](preemptive-tool-search.md).
3. **Iteration loop** — up to `max_tool_iterations` (default 200) tool-call rounds, plus one **grace turn** (a final no-tools LLM call when the budget is exhausted, so the model can summarize where it is instead of being cut off):
   - Build the per-iteration tool list (fetched tools may change mid-turn as the model calls `tool_search`)
   - Call the LLM via the provider abstraction — streaming tokens are published as events
   - If the response has text and no tool calls, break out of the loop
   - If the response has tool calls: execute them (see next section), append results to history, continue
4. **Reflection** — unless skipped, send the final response to a judge LLM. On failure, inject the critique and loop back. Up to `max_retries` times. See [Self-Reflection](reflection.md).
5. **Return** — deliver the final response text (and any accumulated media) to the transport

The history list is mutated in place throughout, so when the turn ends the archive already has everything appended.

## Tool execution concurrency

When the model emits multiple tool calls in a single response, they run concurrently:

```python
semaphore = asyncio.Semaphore(ctx.config.agent.max_concurrent_tools)  # default 5

tasks = [
    execute_single_tool(parent.fork_for_tool_call(tc.id), tc, semaphore)
    for tc in tool_calls
]
results = await asyncio.gather(*tasks, return_exceptions=True)
```

Each tool call gets a forked context with its own `current_tool_call_id`, sharing the parent's conversation state but bounded by the semaphore. Sync tools are dispatched via `asyncio.to_thread` (detected by `asyncio.iscoroutinefunction`).

This is how `delegate_task` achieves parallelism — the agent emits multiple `delegate_task` calls in one response and they each fork a child turn.

## Per-conversation isolation

Conversations are independent. A thread, a channel, and a web UI conversation each have their own `conv_id` and own history. The ConversationManager tracks busy flags and skill activations per `conv_id` — so one conversation running a long tool chain doesn't block another.

The rule: **one agent turn per conversation at a time, unlimited concurrent conversations.**

## Confirmations

When a tool needs user approval (shell commands, skill activation), the ConversationManager persists the confirmation request as a JSONL archive entry with `role: "confirmation_request"`. The agent loop suspends mechanically until it receives a matching `confirmation_response` entry. Pending confirmations survive page reload and server restart — the background startup recovery pass restores them, and a response that arrives before recovery finishes waits on the recovery gate. See `confirmations.py` for the `ConfirmationAction` enum and handler registry.

Concurrent `request_confirmation` calls on the same conversation (common with delegated background tasks producing parallel approval prompts) are serialized through a per-conversation FIFO queue: the user sees them one at a time, each waits for its own response, and `request.timeout` starts only when a queued request becomes active.

## Transport adapters

Each transport is responsible for:

1. Receiving user input and handing it to the ConversationManager
2. Subscribing to the conversation's event stream for rendering
3. Delivering final responses and confirmation UI back to the user

The manager handles context setup, history loading, archive writes, and the agent loop itself. Transports don't know about each other and a new transport can be added by implementing those three steps.

## Persistence model

Everything is files on disk:
- **Conversation archives** — JSONL, append-only, one file per `conv_id` (includes messages, confirmations, model changes)
- **Vault** — markdown with YAML frontmatter, Obsidian-compatible
- **Embeddings** — SQLite + sqlite-vec
- **Checklists** — markdown checkboxes at `workspace/todos/{conv_id}.md`
- **Config** — JSON
- **Skills** — markdown (SKILL.md) + optional Python (`tools.py`)

This is crash-recoverable: if the process dies mid-turn, the archive still has everything up to that point, and the next message replays history from the archive. See [Data Layout](data-layout.md).

## Skills as tool providers

Skills (`skills.md`) are the extensibility surface. A skill directory contains:
- `SKILL.md` with frontmatter (name, description, `user-invocable`, `always-loaded`, etc.)
- Optional `tools.py` with `TOOLS`, `TOOL_DEFINITIONS`, and an optional `init()` / `get_tools()` hook

Skills load lazily — the catalog (names + descriptions) is in the system prompt, full content loads when the agent calls `activate_skill`. Skills with `always-loaded: true` (e.g., the vault skill) bypass this.

Dynamic skills export `get_tools(ctx)` to vary tools per turn based on state — this is how the `project` skill hides phase-inappropriate tools.

MCP servers (`mcp_client.py`) are similar in spirit: they're external tool providers registered on startup, with tools namespaced as `mcp__<server>__<tool>`.

## Dive deeper

- [Context Composer](context-composer.md) — how the prompt is assembled, vault retrieval, relevance scoring
- [Tool Priority System](tool-priority.md) — critical/normal/low tiers for tool visibility
- [Tool Search](tool-search.md) — how tool definitions are deferred behind search when over budget
- [Pre-emptive Tool Search](preemptive-tool-search.md) — keyword-match promotion at turn start
- [Conversations](conversations.md) — archive format, compaction
- [Skills System](skills.md) — authoring skills, skill lifecycle
- [Sub-Agent Delegation](delegation.md) — how child agents work
- [Data Layout](data-layout.md) — everything on disk
- [Tools Reference](tools.md) — all built-in tools

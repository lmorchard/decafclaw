# Architecture Overview

Narrative walkthrough of how DecafClaw's subsystems fit together. For conventions see [CLAUDE.md](../../CLAUDE.md); for details see each subsystem doc.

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
│   │    → system prompt + extensions + history + tools      │   │
│   │ 2. call_llm(messages, tools)     ← loops              │   │
│   │ 3. if tool_calls: execute concurrently                 │   │
│   │ 4. append results, goto 2                              │   │
│   │ 5. if final text: CANDIDATE_RESPONSE → deliver         │   │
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

Everything runs in one async Python process. Subsystems run as `asyncio` tasks coordinated by a shared `EventBus` and a forkable `Context`.

## Entry points and process topology

`runner.py` is the top-level orchestrator. On startup it:

1. Initializes extensions, MCP servers (background connect), and model discovery
2. Creates `ConversationManager` and starts startup recovery in the background
3. Starts the HTTP server (`http.enabled`: web UI, REST API, Mattermost/ntfy callbacks)
4. Starts the Mattermost WebSocket client (if configured)
5. Starts the heartbeat timer, scheduled-task timer, calendar/watch/escalation timers
6. Waits on the shutdown event

Startup recovery walks conversation directories once for interrupted confirmations, queued inbox turns, running workflows, calendar events, file watches, and restart wakes. `ConversationManager.enqueue_turn` and confirmation responses wait on a recovery gate so early requests cannot race startup scans.

### Shutdown and process exit

`SIGTERM`/`SIGINT` or `RestartCoordinator` sets the shutdown event. `run_all` drains on-idle restarts, stops model discovery, config watcher, timers, HTTP server (after killing terminal PTYs), Mattermost, in-flight turns, skill resources, workspace index refresh, and MCP servers, then logs `Shutdown complete`.

Because `asyncio.run` waits on default-executor worker threads and interpreter exit joins non-daemon threads, `start_app` arms `arm_shutdown_watchdog`: if teardown exceeds `SHUTDOWN_EXIT_GRACE_SECONDS`, it logs lingering tasks/threads and calls `exit_process` (`os._exit`).

### ConversationManager and transports

`ConversationManager` (`conversation_manager.py`) owns context setup, history loading, confirmation persistence, queuing, and per-conversation event streams. Transports are thin adapters:
- **Mattermost** (`mattermost.py`) — WebSocket input, renders replies/placeholders/threads
- **Web UI / TUI / Client / Voice** (`web/websocket.py`) — `/ws/chat` WebSocket gateway
- **Heartbeat / Schedules / Wakes** — enqueue `TurnKind.HEARTBEAT_SECTION`, `TurnKind.SCHEDULED_TASK`, `TurnKind.WAKE`

## The forkable Context

`Context` (`context.py`) carries request-scoped state through the call tree:
- **Persistent:** `config`, `event_bus`, `context_id`
- **Identity:** `user_id`, `channel_id`, `thread_id`, `conv_id`
- **Grouped sub-objects:** `tokens`, `tools`, `skills`, `composer`
- **Turn flags:** `history`, `messages`, `cancelled`, `is_child`, `task_mode` (`TaskMode`), `skip_reflection`, `skip_vault_retrieval`

Three fork patterns:

```python
req_ctx = app_ctx.fork(conv_id="...", user_id="...")
call_ctx = parent.fork_for_tool_call(tool_call_id)
task_ctx = Context.for_task(config, event_bus, conv_id=..., task_mode=TaskMode.HEARTBEAT)
```

## The EventBus

`EventBus` (`events.py`) is an in-process pub/sub. Tools and the agent loop publish events to the global bus; `ConversationManager` bridges them to **per-conversation event streams** (`manager.subscribe(conv_id, callback)`). Key events: `tool_start`, `tool_end`, `tool_status`, `llm_start`, `llm_end`, `llm_chunk`, `tool_confirm_request`, `tool_confirm_response`, `reflection_result`, `recovery_decision`.

## A single agent turn

`run_agent_turn(ctx, user_message, history)` executes:

1. **Setup** — fork context, resolve active model, apply task mode
2. **Compose context** — `ContextComposer.compose()` assembles system prompt, `PRE_COMPOSE` extension contributions, vault references, history, and tool sets (with pre-emptive search hints). See [Context Composer](context-composer.md).
3. **Iteration loop** — up to `max_tool_iterations` (default 200) rounds plus one no-tools grace turn: refresh iteration tools (`build_tool_list()`), call LLM, execute tool calls concurrently, check loop breaker and pre-flight compaction.
4. **Candidate response** — run `CANDIDATE_RESPONSE` hooks (e.g. [Self-Reflection](../behavior/reflection.md)) on no-tool responses; retry on rejection up to budget.
5. **Return** — deliver final text and media to the transport.

## Tool execution concurrency

Multiple tool calls in one assistant message run via `asyncio.gather` under `asyncio.Semaphore(agent.max_concurrent_tools)` (default 5), respecting each tool's `shared` vs `exclusive` batch execution policy. Each call gets a forked context; sync tools run via `asyncio.to_thread`. See [Tools Reference](../tools/reference.md).

## Per-conversation isolation & confirmations

**Invariant:** one agent turn per conversation at a time, unlimited concurrent conversations.

Tools needing approval persist `confirmation_request` / `confirmation_response` rows to `archive.jsonl` (`confirmations.py` `ConfirmationAction` registry). Concurrent confirmation prompts within a conversation serialize through a per-conversation FIFO queue.

## Persistence & Skills

State lives on disk as JSONL archives, Obsidian-compatible Markdown, SQLite + `sqlite-vec` + `fts5` embeddings, Markdown checklists, and JSON configs/sidecars — see [Data Layout](../setup/data-layout.md).

Skills ([Skills Overview](../skills/overview.md)) provide instructions (`SKILL.md`) and optional Python tools (`tools.py`), loaded lazily or marked `always-loaded` at trusted tiers, plus dynamic `get_tools(ctx)` per-turn filtering. MCP servers ([MCP Servers](../tools/mcp-servers.md)) provide external tools as `mcp__<server>__<tool>`.

## Dive deeper

- [Context Composer](context-composer.md)
- [Extensions](extensions.md)
- [Tool Priority](../tools/tool-priority.md), [Tool Search](../tools/tool-search.md), [Pre-emptive Tool Search](../tools/preemptive-tool-search.md)
- [Conversations & Compaction](../memory/conversations.md)
- [Sub-Agent Delegation](../behavior/delegation.md)
- [Tools Reference](../tools/reference.md)

# Architecture Overview

This document is a narrative walkthrough of how the DecafClaw harness fits together. DecafClaw is the runtime around a model — tool loop, context composer, hooks, permissions, vault, MCP, and compaction — while the configured primary agent (and any specialists) supplies the identity and instructions that run inside it. For terminology, see the [Glossary](../glossary.md); for coding conventions, see [CLAUDE.md](../../CLAUDE.md).

## How it works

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
│   ┌──────────────┐  ┌───────────────────┐                      │
│   │  Scheduled   │  │  MCP client       │                      │
│   │  task timer  │  │  (stdio + HTTP)   │                      │
│   └──────────────┘  └───────────────────┘                      │
└────────────────────────────────────────────────────────────────┘
```

Everything runs in one async Python process. Subsystems run as `asyncio` tasks coordinated by a shared `EventBus` and a forkable `Context`.

## Entry points and process topology

`runner.py` is the top-level orchestrator. On startup it:

1. Initializes extensions, MCP servers (which connect in the background), and model discovery.
2. Creates `ConversationManager` and starts startup recovery in the background.
3. Starts the HTTP server when `http.enabled` is true (Web UI, REST API, and Mattermost or ntfy callbacks).
4. Starts the Mattermost WebSocket client when credentials are configured.
5. Starts the scheduled-task timer, and the calendar, watch, and escalation timers.
6. Waits on the shutdown event.

Startup recovery walks conversation directories once for interrupted confirmations, queued inbox turns, running workflows, calendar events, file watches, and restart wakes. `ConversationManager.enqueue_turn` and confirmation responses wait on a recovery gate so early requests cannot race startup scans.

### Shutdown and process exit

`SIGTERM`, `SIGINT`, or `RestartCoordinator` sets the shutdown event. `run_all` drains on-idle restarts, stops model discovery, the configuration watcher, timers, the HTTP server (after killing terminal PTYs), Mattermost, in-flight turns, skill resources, the workspace index refresh, and MCP servers. It then logs `Shutdown complete`.

Because `asyncio.run` waits on default-executor worker threads and interpreter exit joins non-daemon threads, `start_app` arms `arm_shutdown_watchdog`. If teardown exceeds `SHUTDOWN_EXIT_GRACE_SECONDS`, it logs lingering tasks and threads and calls `exit_process` (`os._exit`).

### `ConversationManager` and transports

`ConversationManager` (`conversation_manager.py`) owns context setup, history loading, confirmation persistence, queuing, and per-conversation event streams. Transports are thin adapters:

- Mattermost (`mattermost.py`): WebSocket input that renders replies, placeholders, and threads.
- Web UI, TUI, headless client, and voice (`web/websocket.py`): `/ws/chat` WebSocket gateway.
- Schedules and wakes: enqueue `TurnKind.SCHEDULED_TASK` and `TurnKind.WAKE`; unattended system turns use `TurnKind.UNATTENDED`.

## The forkable `Context`

`Context` (`context.py`) carries request-scoped state through the call tree:

- Persistent fields: `config`, `event_bus`, and `context_id`.
- Identity fields: `user_id`, `channel_id`, `thread_id`, and `conv_id`.
- Grouped sub-objects: `tokens`, `tools`, `skills`, and `composer`.
- Turn flags: `history`, `messages`, `cancelled`, `is_child`, `task_mode` (`TaskMode`), `skip_reflection`, and `skip_vault_retrieval`.

Three fork patterns exist:

```python
req_ctx = app_ctx.fork(conv_id="...", user_id="...")
call_ctx = parent.fork_for_tool_call(tool_call_id)
task_ctx = Context.for_task(config, event_bus, conv_id=..., task_mode=TaskMode.UNATTENDED)
```

## The `EventBus`

`EventBus` (`events.py`) is an in-process pub/sub bus. Tools and the agent loop publish events to the global bus, and `ConversationManager` bridges them to per-conversation event streams (`manager.subscribe(conv_id, callback)`). Key events include `tool_start`, `tool_end`, `tool_status`, `llm_start`, `llm_end`, `llm_chunk`, `tool_confirm_request`, `tool_confirm_response`, `reflection_result`, and `recovery_decision`.

## A single agent turn

`run_agent_turn(ctx, user_message, history)` executes these steps:

1. Fork context, resolve the active model, and apply task mode.
2. Call `ContextComposer.compose()` to assemble the system prompt, `PRE_COMPOSE` extension contributions, vault references, history, and tool sets. See [Context Composer](context-composer.md).
3. Run up to `max_tool_iterations` (default 200) rounds plus one no-tools grace turn. Each round refreshes iteration tools (`build_tool_list()`), calls the LLM, executes tool calls concurrently, and runs the loop breaker and pre-flight compaction. Empty or malformed completions retry once; a second unusable response, an exhausted recovery budget, or a retry-exhausted provider failure ends the turn with an archived error row naming the cause, so the failure survives live delivery, reloads, and session switches.
4. Run `CANDIDATE_RESPONSE` hooks (such as [Self-Reflection](../behavior/reflection.md)) on no-tool responses, and retry on rejection up to budget.
5. Deliver final text and media to the transport.

## Tool execution concurrency

Multiple tool calls in one assistant message run via `asyncio.gather` under `asyncio.Semaphore(agent.max_concurrent_tools)` (default 5), respecting each tool's `shared` or `exclusive` batch execution policy. Each call gets a forked context, and sync tools run via `asyncio.to_thread`. See [Tools Reference](../tools/reference.md).

## Per-conversation isolation and confirmations

The runtime allows one agent turn per conversation at a time, with unlimited concurrent conversations.

Tools that need approval persist `confirmation_request` and `confirmation_response` rows to `archive.jsonl` (`confirmations.py` `ConfirmationAction` registry). Concurrent confirmation prompts within a conversation serialize through a per-conversation FIFO queue.

## Persistence and Skills

State lives on disk as JSONL archives, Obsidian-compatible Markdown, SQLite with `sqlite-vec` and `fts5` embeddings, Markdown checklists, and JSON configurations and sidecars. See [Data Layout](../setup/data-layout.md).

Skills ([Skills Overview](../skills/overview.md)) provide instructions (`SKILL.md`) and optional Python tools (`tools.py`), loaded lazily or marked `always-loaded` at trusted tiers, plus dynamic `get_tools(ctx)` per-turn filtering. MCP servers ([MCP Servers](../tools/mcp-servers.md)) provide external tools as `mcp__<server>__<tool>`.

## Dive deeper

- [Context Composer](context-composer.md)
- [Extensions](extensions.md)
- [Tool Priority](../tools/tool-priority.md), [Tool Search](../tools/tool-search.md), and [Pre-emptive Tool Search](../tools/preemptive-tool-search.md)
- [Conversations and Compaction](../memory/conversations.md)
- [Sub-Agent Delegation](../behavior/delegation.md)
- [Tools Reference](../tools/reference.md)

## Configuration

One central config surface backs every subsystem: see the [Configuration Reference](../setup/config.md).

## See also

- [Context Composer](context-composer.md)
- [Extensions](extensions.md)
- [Conversations](../memory/conversations.md)
- [Tool Reference](../tools/reference.md)
- Tests: [`tests/test_agent_turn.py`](../../tests/test_agent_turn.py), [`tests/test_conversation_manager.py`](../../tests/test_conversation_manager.py)

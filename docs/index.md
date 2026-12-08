# DecafClaw Documentation

These docs are as much for me as they are for agents working on this project. They are not intended to be especially user friendly, though.

## Getting Started

- [Installation & Setup](installation.md) — Prerequisites, configuration, running
- [Configuration Reference](config.md) — Config file, env vars, CLI tool, all settings
- [Deployment](deployment.md) — Systemd service on a Debian VM

## Dependencies & Toolchain

- [Dependency Install Policy](dependency-install-policy.md) — exact-pinned npm direct deps, lifecycle scripts disabled on all Makefile installs, allowlist exceptions

## Interfaces

- [Web UI](web-ui.md) — Browser-based chat, vault editor, conversation management, model picker
- [Web Terminal](web-terminal.md) — Human-only PTY shell rendered as a canvas tab, opened via `/terminal`
- [Web UI on mobile](web-ui-mobile.md) — Conventions for mobile-friendly components: tap targets, hover-only fixes, popover portals, visual viewport
- [Web UI design system](web-ui-design.md) — Shared primitives, Pico-in-context conventions, cascade rules, token vocabulary
- [Files tab](files-tab.md) — Web UI workspace browser: browse, view, and edit agent workspace files
- [Widgets](widgets.md) — Rich tool output in the web UI (Phase 1: `data_table`; extensible via admin tier)
- [Streaming](streaming.md) — Stream LLM tokens as they arrive, configurable throttle
- [HTTP Server & Interactive Buttons](http-server.md) — Mattermost button confirmations, HTTP callback server
- [WebSocket Message Types](websocket-messages.md) — Generated wire-protocol reference for messages exchanged between server and browser
- [Headless client](client.md) — Headless `decafclaw-client` CLI for driving a running instance over `/ws/chat` (agent smoke testing without the web UI)

## Knowledge & Memory

- [Vault](vault.md) — Unified knowledge base: curated pages, journal entries, user notes
- [Semantic Search](semantic-search.md) — Embedding-based search over vault pages, journal, and conversations
- [Dream Consolidation](dream-consolidation.md) — Periodic journal review and vault page gardening
- [Conversations](conversations.md) — Archive, resume, turn-lifecycle events, and compaction of conversation history
- [Notes (Scratchpad)](notes.md) — Per-conversation persistent scratchpad with always-loaded `notes_append` / `notes_read` and auto-inject on turn start
- [Tool Output References](tool-output-references.md) — Stable `tool_output://` handles for saved tool output: paged reads that survive truncation, clearing, compaction, and reload

## Tools & Skills

- [Tools Reference](tools.md) — All built-in tools, grouped by module, with one-line descriptions
- [Skills System](skills.md) — Agent Skills standard, portable skill packages, native Python + shell-based tools
- [Toolsmith — Reusable Helper Scripts](toolsmith.md) — Third-time-automate catalog of standalone CLI helpers: header schema, authoring standards, delegation workflow, audit/migration guide
- [Extensions](extensions.md) — Runtime middleware: lifecycle-hook extensions, generic `extensions` config, type registry, mem0 reference
- [Procedural Toil Audit](toil-audit.md) — Three Strikes scan of conversation archives for repeated defensive shell, read-after-write, and discovery ceremony
- [MCP Server Support](mcp-servers.md) — Connect external MCP servers as tool providers (stdio + HTTP)
- [Tool Priority System](tool-priority.md) — Declarative critical/normal/low tiers for tool visibility
- [Tool Search / Deferred Loading](tool-search.md) — Defer tool definitions behind search when context budget exceeded
- [Pre-emptive Tool Search](preemptive-tool-search.md) — Keyword-match user message at turn start to auto-promote relevant tools
- [User Commands](commands.md) — User-invokable commands (!command / /command) with argument substitution
- [Project Skill](project-skill.md) — Structured workflow: brainstorm → spec → plan → execute for multi-step tasks
- [Marimo Pairing](marimo.md) — Native tools for driving a live marimo notebook, inspecting its kernel, and opening it in a canvas tab
- [Postmortem Skill](postmortem-skill.md) — User-invokable blameless RCA: structured report on what went wrong, archived to the vault
- [Ingest Skill](ingest-skill.md) — User-invokable one-shot ingestion: fetch a URL/file/attachment, synthesize it into vault pages
- [Kindle](kindle.md) — Periodic ingest of Kindle highlights and notes into per-book vault pages
- [File Attachments](file-attachments.md) — Upload files, MCP media, workspace image refs, rich cards

## Agent Behavior

- [Workflow Replay Engine](workflows.md) — Durable, human-in-the-loop workflows with deterministic replay; code owns control flow, LLM is a structured-output worker; primitives include `llm_call`, `user_input`, `tool_call`, `subagent`, `parallel`, `pipeline`
- [Self-Reflection](reflection.md) — Binary judge + critique + retry before delivering responses (Reflexion pattern)
- [Loop Breaker](loop-breaker.md) — Per-turn detector for autonomous tool-call thrash; nudge then hard-stop escalation, plus the related `AGENT.md` diagnostic-discipline guardrails
- [Scoped Reminders](reminders.md) — Admin-authored rules checked against finalized tool arguments before dispatch: reject with guidance, or remind with an ephemeral message
- [Sub-Agent Delegation](delegation.md) — Fork child agents for concurrent subtasks
- [Heartbeat](heartbeat.md) — Periodic agent wake-up for monitoring and recurring tasks
- [Scheduled Tasks](schedules.md) — Cron-style per-task scheduling with model, tool, and skill configuration
- [Mise en Place Snapshot](mise.md) — Deterministic zero-LLM state collector for backlog, inboxes, cadence, resources, and time
- [Calendar Events](calendar.md) — One-shot absolute-time reminders that fire into an existing conversation or a dedicated session
- [Eval Loop](eval-loop.md) — Test prompts and tools with real LLM calls
- [Suggested-Prompt Survey](suggested-prompt-survey.md) — Archive-replay harness for next-message prediction: offered-option ceiling, vault-direction calibration, baseline scoring
- [Notifications](notifications.md) — Inbox for agent-initiated events: heartbeat, schedule, background-job, compaction, reflection
- [Asides](asides.md) — Out-of-band "Reverse BTW" agent observations: ON_TURN_SETTLE observer, rate-gated margin tray with dismiss/answer/fork resolution
- [Newsletter](newsletter.md) — Periodic narrative recap of autonomous agent activity
- [Email](email.md) — Outbound email via SMTP: agent tool (`send_email`) + notification channel, shared SMTP core
- [Background Job Agent Wake](background-wake.md) — Agent wake turns when background processes exit: archive record, tool-result framing, sentinel, rate limiting

## LLM Configuration

- [LLM Providers](providers.md) — Multi-provider LLM support: Vertex/Gemini, OpenAI, LiteLLM-compat, service accounts
- [Model Selection](model-selection.md) — Named model configs, provider model discovery, per-conversation model switching

## Testing

- [Testing](testing.md) — Scripted LLM provider (`decafclaw.testing`), agent-runtime integration harness, unstubbed-LLM-call guard
- [Ephemeral Test Instance](ephemeral-instance.md) — One-command headless end-to-end test: throwaway server from this checkout, scripted conversation, full teardown

## Architecture

- [Architecture Overview](architecture.md) — Narrative walkthrough: entry points, Context, EventBus, agent turn lifecycle, tool concurrency
- [Observability](observability.md) — OpenTelemetry tracing for agent loops, LLM calls, and context composition
- [Metrics](metrics.md) — Prometheus `/metrics` endpoint, counters and latency for LLM calls, tools, and loop-breaker trips
- [Data Layout](data-layout.md) — File structure, admin vs workspace trust boundary
- [Context Composer](context-composer.md) — Context assembly, vault retrieval, relevance scoring, token budget
- [Original Agent Spec](original-agent-spec.md) — The original design sketch

- [Scavenger Mode B Runbook](scavenger-mode-b-runbook.md) — Local orchestrator, remote worker: driving ghflow's `--worker-cmd` seam against the scavenger fleet, credential injection, and known gaps
- [SSH tools](ssh.md)

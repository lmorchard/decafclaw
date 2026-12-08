# DecafClaw Documentation

Reference and architecture documentation for DecafClaw — an AI agent testbed with Mattermost, Web UI, TUI, and voice clients, plus an Obsidian-compatible shared knowledge vault.

## Sections

- **[Setup & Operations](setup/index.md)** — installation, configuration reference, LLM providers, model selection, systemd deployment, data layout, and supply-chain policy
- **[Architecture & Internals](architecture/index.md)** — process topology, `Context`, `EventBus`, Context Composer, extensions, OpenTelemetry tracing, and Prometheus metrics
- **[Interfaces & Clients](interfaces/index.md)** — Web UI, design system, mobile conventions, Files tab, Web Terminal, widgets, streaming, HTTP server, WebSocket wire protocol, and headless client
- **[Knowledge & Memory](memory/index.md)** — shared vault, semantic + hybrid search, dream consolidation, conversation archives/compaction, and scratchpad notes
- **[Tools](tools/index.md)** — built-in tool reference, shell execution & approval, priority/deferred search, `tool_output://` handles, MCP servers, file attachments, SSH, and toil audit
- **[Skills](skills/index.md)** — Agent Skills standard, trust tiers, user commands, and guides for bundled/contrib skills (`project`, `marimo`, `postmortem`, `ingest`, `kindle`, `toolsmith`)
- **[Agent Behavior & Automation](behavior/index.md)** — workflow replay engine, self-reflection, loop breaker, scoped reminders, delegation, heartbeat, schedules, calendar, notifications, asides, newsletter, email, and background wakes
- **[Testing & Evals](testing/index.md)** — scripted provider, `AgentHarness`, ephemeral test instance, YAML & tool-choice evals, and archive-replay surveys
- **[Specs & Historical](specs/index.md)** — design specs and historical architecture/survey documents

## Other Project Docs

- [CLAUDE.md](../CLAUDE.md) — development conventions, invariants, and workflow rules
- [docs/dev-sessions/](dev-sessions/) — per-feature `spec.md`, `plan.md`, and `notes.md` session archives
- [TUI Client README](../tui/README.md) — Ink terminal UI client
- [Android Voice Transceiver README](../contrib/android/README.md) — Expo/React Native voice client
- [Contrib Skills README](../contrib/skills/README.md) — opt-in community/contrib skills

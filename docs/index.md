# DecafClaw Documentation

This directory holds reference and architecture documentation for DecafClaw. DecafClaw is an agent harness testbed with Mattermost, Web UI, terminal UI, and voice clients, plus a shared markdown knowledge vault. The harness runs the configured primary agent inside it, and is gaining support for narrower specialists.

## Sections

- [Setup and Operations](setup/index.md): installation, configuration reference, LLM providers, model selection, systemd deployment, data layout, and dependency policy.
- [Architecture and Internals](architecture/index.md): process layout, `Context`, `EventBus`, Context Composer, extensions, OpenTelemetry tracing, and Prometheus metrics.
- [Interfaces and Clients](interfaces/index.md): Web UI, design system, mobile conventions, Files tab, Web Terminal, widgets, streaming, HTTP server, WebSocket wire protocol, headless client, and the Android voice self-hearing precondition.
- [Knowledge and Memory](memory/index.md): shared vault, semantic and hybrid search, dream consolidation, conversation archives, compaction, and scratchpad notes.
- [Tools](tools/index.md): built-in tool reference, shell execution and approval, priority and deferred search, `tool_output://` handles, MCP servers, file attachments, SSH, and toil audit.
- [Skills](skills/index.md): Agent Skills standard, trust tiers, user commands, and guides for bundled and contributed skills.
- [Agents](agents/index.md): `agents/<name>.md` profiles, the minimal specialist composer mode, and the periodic candidate miner.
- [Agent Behavior and Automation](behavior/index.md): workflow replay engine, self-reflection, loop breaker, scoped reminders, delegation, schedules, calendar, notifications, asides, ambient browser embers, newsletter, email, and background wakes.
- [Testing and Evals](testing/index.md): scripted provider, `AgentHarness`, ephemeral test instance, YAML and tool-choice evals, and archive-replay surveys.
- [Specs and Historical](specs/index.md): design specifications and historical architecture documents.

## Other Project Docs

- [Starter Artifact Catalog](templates/index.md): turn-key Television mini-apps (story-loom) kept as plain template folders with agent contracts.
- [Glossary](glossary.md): canonical terms — model, harness, primary agent, specialist, subagent, skill, schedule, and session.
- [CLAUDE.md](../CLAUDE.md): development conventions, invariants, and workflow rules.
- [docs/dev-sessions/](dev-sessions/): per-feature `spec.md`, `plan.md`, and `notes.md` session archives.
- [TUI Client README](../tui/README.md): Ink terminal UI client.
- [Android Voice Transceiver README](../contrib/android/README.md): Expo and React Native voice client.
- [Contrib Skills README](../contrib/skills/README.md): opt-in community and contributed skills.

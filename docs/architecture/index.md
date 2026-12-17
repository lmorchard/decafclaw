# Architecture and Internals

- [Architecture Overview](overview.md): process layout (`runner.py`), forkable `Context`, `EventBus`, turn lifecycle, tool concurrency, confirmations, and persistence.
- [Channel-Independent Sessions](channel-independent-sessions.md): design spike for transport-bound sessions — binding a conversation to Mattermost threads (and vice versa), inbound address resolution, persistent outbound subscriptions, confirmation arbitration, and the follow-up epic.
- [Context Composer](context-composer.md): `ContextComposer`, system prompt XML sections, `PRE_COMPOSE` slots, working memory, vault retrieval and RRF scoring, image budget, cleanup, decision slice and file-op ledger, prompt caching, and inspection.
- [Extensions](extensions.md): `Extension` protocol, `PRE_COMPOSE`, `CANDIDATE_RESPONSE`, and `PRE_COMPACTION` hooks, type registry, built-in extensions, `mem0`, and `improvement_scout`.
- [Observability and Tracing](observability.md): OpenTelemetry (`OTLP`) span instrumentation.
- [Metrics](metrics.md): Prometheus `/metrics` endpoint, agent-loop metrics, and scavenger-fleet metrics.
- [Architectural Patterns Ledger](agent-patterns.md): short index of established cross-cutting runtime patterns.

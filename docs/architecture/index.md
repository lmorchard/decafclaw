# Architecture & Internals

- [Architecture Overview](overview.md) — process topology (`runner.py`), forkable `Context`, `EventBus`, turn lifecycle, tool concurrency, confirmations, persistence
- [Context Composer](context-composer.md) — `ContextComposer`, system prompt XML sections, `PRE_COMPOSE` slots, working memory, vault retrieval & RRF scoring, image budget, cleanup, decision slice & file-op ledger, prompt caching, inspection
- [Extensions](extensions.md) — `Extension` protocol, `PRE_COMPOSE` / `CANDIDATE_RESPONSE` / `PRE_COMPACTION` hooks, type registry, built-in extensions, `mem0`, `improvement_scout`
- [Observability & Tracing](observability.md) — OpenTelemetry (`OTLP`) span instrumentation
- [Metrics](metrics.md) — Prometheus `/metrics` endpoint, agent-loop & scavenger-fleet metrics
- [Architectural Patterns Ledger](agent-patterns.md) — short index of established cross-cutting runtime patterns

# Architectural Patterns Ledger

This page indexes established cross-cutting runtime patterns:

- Synchronous context mutation: use `Context.add_interceptor(TurnLifecycle.BEFORE_LLM_CALL, hook)` for deterministic context mutation before LLM calls, avoiding async `EventBus` races.
- Friction analysis scanner: combine heuristic filtering on archives with structured LLM extraction (`improvement_scout` and `toil`).
- Mid-turn steering and follow-up queues: `steer_event` interrupts the agent loop after tool execution when a busy `send` carries `steering: true`. An omitted or `false` flag queues follow-up turns.
- Aux-LLM shell pre-approval: `check_shell_approval()` screens low-risk commands with an auxiliary LLM, falling through to user confirmation on uncertainty, error, or high risk.
- Metrics and observability: allocation-only `EventBus` subscribers (`make_metrics_subscriber`) feed in-memory Prometheus counters exposed at `/metrics`.

## How it works

Each ledger entry names one cross-cutting pattern, the integration point it lives at, and the module that implements it. Patterns split by integration style: synchronous `Context.add_interceptor(...)` hooks for deterministic mutation before the LLM call, and allocation-only `EventBus` subscribers for observation that must never block the turn.

## Configuration

No bespoke configuration — the patterns ride the existing config groups. See the [Configuration Reference](../setup/config.md).

## See also

- [Context Composer](context-composer.md)
- [Extensions](extensions.md)
- [Metrics](metrics.md)
- Tests: [`tests/test_context_composer.py`](../../tests/test_context_composer.py), [`tests/test_extensions_registry.py`](../../tests/test_extensions_registry.py)

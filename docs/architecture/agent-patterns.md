# Architectural Patterns Ledger

Index of established cross-cutting runtime patterns:

- **Synchronous Context Mutation:** Use `Context.add_interceptor(TurnLifecycle.BEFORE_LLM_CALL, hook)` for deterministic context mutation before LLM calls, avoiding async EventBus races.
- **Friction Analysis Scanner:** Heuristic filtering on archives + structured LLM extraction (`improvement_scout` / `toil`).
- **Mid-turn Steering & Follow-up Queues:** `steer_event` interrupts the agent loop after tool execution when a busy `send` carries `steering: true`; omitted/`false` queues follow-up turns.
- **Aux-LLM Shell Pre-Approval:** `check_shell_approval()` screens low-risk commands with an auxiliary LLM, failing through to user confirmation on uncertainty, error, or high risk.
- **Metrics and Observability:** Allocation-only EventBus subscribers (`make_metrics_subscriber`) feed in-memory Prometheus counters exposed at `/metrics`.

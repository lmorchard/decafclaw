# Tool Search (Deferred Loading)

Non-critical tools that exceed the active tool budget are deferred behind `tool_search`, while the LLM sees a compact `<deferred_tools>` list of names and one-line summaries.

## Auto-fetch

- Calling a deferred core or MCP tool directly auto-fetches its schema and runs it.
- Calling a deferred skill tool directly returns an error directing the model to `activate_skill(...)`.
- Child agents inherit parent-fetched tools and do not receive `tool_search`.

## Ordering rules and the promotion ledger (#2382)

The `tools` array a provider sees must stay cache-stable: a mid-conversation mutation re-bills the prefix and can break preserved-thinking history checks. Disclosure events therefore never reorder anything already in place:

- **Canonical base.** `build_tool_list()` sorts the base (non-promoted) tools deterministically by name; that order is fixed from turn zero.
- **Tail-append promotions.** Tools that enter the active set through a disclosure — `tool_search` fetch, direct auto-fetch of a deferred tool, `activate_skill`, or `mcp_status(action="unsuppress")` — are appended at the array tail in discovery order (`order_tools_by_promotions()`), after everything already in place including the `tool_search` hatch. They are never re-sorted into the middle.
- **Ledger.** Each disclosure records `{"name", "reason"}` entries in the conversation's promotion ledger (`ctx.skills.data["tool_promotions"]`, sidecar-persisted). First discovery wins; within one event names are sorted for determinism. Reasons: `tool_search`, `auto_fetch`, `activate_skill`, `mcp_unsuppress`.
- **Monotonic membership.** A promotion never evicts an already-active tool: the active-membership floor (`ctx.skills.data["tools_active_floor"]`) keeps floor-named tools active even when a later budget would defer them. Safety exclusions (tripped breakers, hidden-skill tools, suppressed MCP servers) still win over the floor.
- **Observability.** The diagnostics telemetry records the outgoing tools-array hash plus added/removed names and reasons per turn (`tools_churn` in `last_request.json`). See [context composer](../architecture/context-composer.md#tools-array-prefix-stability-2382).

# Tool Priority

Tools declare a `priority` (`"critical"`, `"normal"`, or `"low"`). `classify_tools()` partitions tools into active and deferred sets against `effective_budget = max(config.tool_context_budget_for(model_name), critical_tier_tokens)`:

- **`critical`**: always included in the active tool set.
- **`normal` / `low`**: included while budget remains; remaining tools are deferred behind `tool_search`.

`tool_context_budget_for()` scales with the active model's context window but is capped by `agent.tool_context_budget_max_tokens` (default 20,000; `<= 0` disables) so 1M-window models do not afford nearly every tool eagerly on turn zero (#2381). Tools of a suppressed `on_demand` MCP server additionally never enter the active set on their own — see [MCP on-demand servers](mcp-servers.md#on-demand-servers).

See [Tool Search](tool-search.md) and [Pre-emptive Tool Search](preemptive-tool-search.md).

## How it works

`classify_tools()` partitions tools by declared priority against the effective tool budget: `critical` tools are always active, `normal`/`low` fill the remaining budget, and the rest are deferred behind `tool_search`. The budget scales with the active model's context window but is capped by `agent.tool_context_budget_max_tokens`.

## Configuration

`agent.tool_context_budget_max_tokens` (default 20,000; `<= 0` disables) — see [Configuration — agent](../setup/config.md#agent).

## See also

- [Tool Search](tool-search.md)
- [Pre-emptive Tool Search](preemptive-tool-search.md)
- [MCP Servers](mcp-servers.md)

# Tool Priority

Tools declare a `priority` (`"critical"`, `"normal"`, or `"low"`). `classify_tools()` partitions tools into active and deferred sets against `effective_budget = max(config.tool_context_budget_for(model_name), critical_tier_tokens)`:

- **`critical`**: always included in the active tool set.
- **`normal` / `low`**: included while budget remains; remaining tools are deferred behind `tool_search`.

See [Tool Search](tool-search.md) and [Pre-emptive Tool Search](preemptive-tool-search.md).

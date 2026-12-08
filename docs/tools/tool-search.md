# Tool Search / Deferred Loading

When tool definitions exceed the model's tool context budget, lower-priority tools are deferred behind `tool_search` while the LLM sees a compact list of deferred names and one-line summaries in `<deferred_tools>`.

See also [Tool Priority](tool-priority.md) and [Pre-emptive Tool Search](preemptive-tool-search.md).

## Budget & classification

- Budget: `effective_context_window(selected model) * agent.tool_context_budget_pct` (default `0.10`, env `TOOL_CONTEXT_BUDGET_PCT`), clamped to at least the `critical`-tier token floor.
- `classify_tools()` keeps all `critical` tools, fills `normal` then `low` tools up to the budget, and defers the rest.
- Tools fetched via `tool_search` stay active for the conversation and survive restarts.

## `tool_search`

Parameters: `query` (required keyword or `select:name1,name2`), `max_results` (default 10).

Keyword search matches case-insensitive substrings across:
1. Deferred core + MCP tools (returns schemas and fetches them into the active set)
2. Skill catalog entries (returns skill name; agent must call `activate_skill`)
3. Hidden tools from unactivated skills (surfaces the owning skill rather than bypassing activation)

Matches rank by `(name_tier, description_hit)`: exact name > partial name > description-only. Exact selection (`select:a,b`) accepts both skill and tool names. Fetched tools become callable on the next LLM iteration.

## Deferred catalog & auto-fetch

`<deferred_tools>` lists `- <name> — <summary>` (truncated to 120 chars) grouped by `### Core` and `### MCP: <server>`. Unactivated skill tools are omitted from the list (progressive disclosure happens at the skill level).

Calling a deferred non-skill tool without searching first auto-fetches and executes it; calling a skill tool directly fails and directs the model to `activate_skill(...)`. Child agents inherit parent-fetched tools and do not receive `tool_search`.

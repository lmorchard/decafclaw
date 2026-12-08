# Tool Search (Deferred Loading)

Non-critical tools that exceed the active tool budget are deferred behind `tool_search`, while the LLM sees a compact `<deferred_tools>` list of names and one-line summaries.

## Auto-fetch

- Calling a deferred core or MCP tool directly auto-fetches its schema and runs it.
- Calling a deferred skill tool directly returns an error directing the model to `activate_skill(...)`.
- Child agents inherit parent-fetched tools and do not receive `tool_search`.

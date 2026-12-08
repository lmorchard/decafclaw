# Tool Priority System

Every tool resolves to a priority tier (`Priority` enum in `src/decafclaw/tools/tool_registry.py`) controlling whether its schema is sent in the default active tool set or deferred behind [`tool_search`](tool-search.md).

## Tiers

| Priority | Behavior |
|---|---|
| `critical` | Hard floor — always included in the active set (even if over budget) |
| `normal` | Included while the active set fits within the budget |
| `low` | Included only if budget remains after `normal` tools |

## Precedence (highest first)

1. **`CRITICAL_TOOLS` env override** — comma-separated names forced to `critical`
2. **Always-loaded skill tools** (`vault`, `background`, `mcp`) — forced `critical` so advertised tools are never deferred
3. **Explicit `tool_search` fetches** — promoted to `critical` for the conversation
4. **Activated on-demand skill tools** without an explicit `"priority"` field — promoted to `critical` (tools declaring `normal`/`low` keep their declared tier)
5. **Declared `"priority"` field** on the tool definition
6. **Default `normal`** (e.g. MCP server tools)

## Declaring priority & summaries

Core `TOOL_DEFINITIONS` and always-loaded skills must declare `"priority"` (enforced by `TestCoreToolsDeclarePriority` in `tests/test_tool_registry.py`), and `normal`/`low` core tools must declare a ≤120-char one-line `"summary"` (`TestCoreToolsDeclareSummary`) for the deferred catalog.

- **`critical`:** `workspace_read`, `workspace_write`, `workspace_edit`, `shell`, `activate_skill`, `tool_search`, `delegate_task`, `checklist_*`, `notes_append`, `current_time`, `web_fetch`, and always-loaded `vault` tools.
- **`normal`:** `workspace_{search,list,glob,diff,move,mkdir,copy,outline}`, secondary vault tools, `notes_read`, `conversation_{search,compact}`, attachments, MCP tools.
- **`low`:** `admin_*`, `workspace_{insert,replace_lines}`, `vault_{update_frontmatter,rename,grant_folder}`, `wait`, `http_request`, `refresh_skills`, `debug_context`, `context_stats`, `health_status`, `heartbeat_trigger`, `shell_{patterns,guidance}`.

## Classification & catalog sort

`classify_tools()` fills `critical` first, then `normal` and `low` up to `max(config.tool_context_budget_for(model_name), critical_tokens)` (logging a warning only when the `critical` sum exceeds the model's entire context window). Candidates are sorted deterministically by tool name before classification.

`build_deferred_list_text()` groups rendered deferred tools into `### Core` and `### MCP: <server>` sections, sorted by `(priority desc, source asc, name asc)`. Unactivated skill tools stay hidden from the rendered list and remain searchable via `tool_search`.

## Related

- [Tool Search](tool-search.md)
- [Pre-emptive Tool Search](preemptive-tool-search.md)
- [Skills Overview](../skills/overview.md)

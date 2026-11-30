# Tool Priority System

Every core tool declares a priority that determines whether it appears in the default active tool set when the LLM is called. The system replaces the earlier hardcoded "always-loaded" list and makes visibility a first-class, declarative property of each tool.

## Tiers

| Priority | Meaning | Behavior |
|---|---|---|
| `critical` | Must always be available | Hard floor — included in the active set even when it blows the budget |
| `normal` | Default tier | Included while the active set is under the token budget |
| `low` | Fetch on demand by default | Included only if budget room remains after the `normal` tier |

Tiers are string values on the tool definition, parsed as the `Priority` enum in `src/decafclaw/tools/tool_registry.py`.

## Where priority comes from

Priority is resolved per tool with this precedence (highest first):

1. **`CRITICAL_TOOLS` env override** — names in this set are promoted to `critical` regardless of what the tool declares. Useful for pinning a specific MCP tool or giving a custom skill priority.
2. **Always-loaded skill tools** — their skill bodies already sit in the system prompt, so every tool they declare is forced `critical`. Deferring one would contradict the catalog that advertises it as callable now (#1692).
3. **Explicit fetches** — tools fetched via `tool_search` are promoted to `critical` and remain fetched for the conversation. Keyword matches append discovery hints without changing native schemas (#1257).
4. **On-demand skill activation** — tools from activated on-demand skills without declared priority are promoted to `critical`.
5. **Declared `priority` field** on the tool definition dict (`critical`, `normal`, `low`). Used by core tools and native tools of on-demand skills.
6. **Default `normal`** — any tool without an explicit declaration (e.g. MCP server tools, which the MCP layer exposes without priority metadata).

## Declaring priority on a core or skill tool

Every entry in core `TOOL_DEFINITIONS` and always-loaded skills (`vault`, `background`, `mcp`) carries a `"priority"` field alongside `"function"`:

```python
{
    "type": "function",
    "priority": "normal",  # or "critical" or "low"
    "summary": "List files and directories in the workspace.",
    "function": {
        "name": "workspace_list",
        "description": "...",
        "parameters": {...},
    },
},
```

When adding a new core tool, you **must** declare a priority — an invariant test (`TestCoreToolsDeclarePriority` in `tests/test_tool_registry.py`) fails CI otherwise.

A core tool with `normal` or `low` priority can be deferred, so it must also declare a one-line `summary` of at most 120 characters. `TestCoreToolsDeclareSummary` enforces that. Critical tools never render in the deferred catalogue and may omit it. See [Tool Search](tool-search.md#deferred-catalog-layout) for how the summary becomes a catalogue line.

### Guidelines

- **`critical`**: tools the agent needs in every conversation regardless of context. File I/O (`workspace_read`, `workspace_write`), `workspace_edit` (the default surgical-edit tool), shell, skill activation, delegation (`delegate_task`), the checklist loop (`checklist_create`, `checklist_step_done`, `checklist_abort`, `checklist_status`), core vault tools (`vault_read`, `vault_write`, `vault_edit`, `vault_search`, `vault_list`, `vault_journal_append`), `notes_append`, time (`current_time`), and web ingestion (`web_fetch`).
- **`normal`**: widely useful but situational. Workspace file discovery and structure (`workspace_search`, `workspace_list`, `workspace_glob`, `workspace_diff`, `workspace_move`, `workspace_outline`), secondary vault operations (`vault_delete`, `vault_append`, `vault_recent`, `vault_tags`, `vault_backlinks`), `notes_read`, conversation search/compact, attachments.
- **`low`**: admin tools (`admin_*`), specialized editing variants (`workspace_insert`, `workspace_replace_lines`, `vault_update_frontmatter`, `vault_rename`, `vault_grant_folder`), `vault_replace_lines` (boundary-anchored edits; `vault_edit` covers most surgical changes), background process tools (`shell_background_*`), MCP introspection tools (`mcp_*`), rarely-called utilities (`wait`, `http_request`, `refresh_skills`, `debug_context`, `context_stats`, `health_status`, `heartbeat_trigger`, `shell_patterns`, `shell_guidance`).

Always-loaded skill tools keep their declared tier on the definition but are forced `critical` at classification; see [Skill tools](#skill-tools).

## Skill tools

Skill tools can declare an explicit `"priority"` field:

- **Always-loaded skills** (`vault`, `background`, `mcp`): every tool is forced `critical`. Their bodies and the skill catalog are already in the prompt, so the tools must be directly callable; a deferred `low` tool would contradict that promise (#1692). Their schemas therefore count against the token budget as part of the hard floor.
- **On-demand skills** (e.g. `project`, `tabstack`):
  - **Not activated** → hidden from direct tool callability (advertised via the skill catalog in the system prompt; activation is required).
  - **Activated** → undeclared tools are promoted to `critical` automatically (ensuring backward compatibility), while tools declaring `normal` or `low` honor their declared tier.

## MCP tools

External MCP server tools (`mcp__server__tool`) default to `normal` since the MCP layer doesn't carry DecafClaw priority metadata. With many MCP servers connected, these tools will compete with core `normal` tools for budget and may end up deferred. If a specific MCP tool is used frequently enough to justify pinning, add it to the `CRITICAL_TOOLS` env override.

## Classification algorithm

See `classify_tools()` in `src/decafclaw/tools/tool_registry.py`:

1. Resolve every tool's priority.
2. Active set starts with all `critical` tools (hard floor — still included even when over the percentage). The fill allowance is clamped to `max(budget, critical tokens)`; a warning is logged only when the critical tier cannot fit the model's window at any percentage (#1741).
3. Append `normal` tools one by one while the active set is under the clamped budget — `agent.tool_context_budget_pct` of the effective context window, raised to the critical floor (#1718, #1741).
4. Append `low` tools the same way, only if room remains.
5. Whatever didn't make the cut becomes the deferred set, surfaced via `tool_search` and the deferred catalog.

`classify_tools` preserves input order within each tier. Production assembly sorts candidates by tool name before classification, so skill restoration order cannot change budget selection (#1257).

## Deferred catalog sort

The deferred catalog (rendered by `build_deferred_list_text()`) groups tools into sections — Core and one section per MCP server. Tools from non-activated on-demand skills stay in the deferred pool for `tool_search` but are not rendered, so the model never sees a tool name it cannot call. Within each section, tools sort by `(priority desc, source asc, name asc)`:

- Priority desc → high-priority tools appear first
- Source asc → tools from the same skill or MCP server cluster together
- Name asc → deterministic final tie-break

Skill tool defs can optionally include `_source_skill: "<name>"` so the source sort groups them by skill; the skill loader doesn't add this yet, but the classifier reads it if present.

## Env override

```bash
export CRITICAL_TOOLS="workspace_diff,mcp__github__create_issue"
```

Every name in the comma-separated list is promoted to `critical`, regardless of what the tool declares. This is the escape hatch for users who use a specific tool often enough that it should always be present.

## Related

- [tool-search.md](tool-search.md) — `tool_search` and the deferred catalog
- [preemptive-tool-search.md](preemptive-tool-search.md) — automatic keyword-based promotion of tools from the current user message
- [skills.md](skills.md) — skill activation and the `auto-approve` frontmatter for bundled skills

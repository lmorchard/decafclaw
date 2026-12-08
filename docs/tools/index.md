# Tools

- [Tools Reference](reference.md) — built-in tool catalog by module, execution policies (`shared`/`exclusive`), watchdog timeouts, circuit breaker, `prompt_guidelines`, tool telemetry
- [Shell Execution & Approval](shell.md) — `shell`, inline `code` + `interpreter`, `/bin/sh` constraints, `cwd`, chaining, direction-aware approval, scope-keyed rulebook, auto-backgrounding
- [Tool Priority System](tool-priority.md) — `critical` / `normal` / `low` tiers, classification algorithm, `CRITICAL_TOOLS`
- [Tool Search / Deferred Loading](tool-search.md) — budget-based deferral behind `tool_search`, catalog layout, auto-fetch rules
- [Pre-emptive Tool Search](preemptive-tool-search.md) — turn-start keyword matching (`EPILOGUE` discovery hints)
- [Tool Output References](tool-output-references.md) — stable `tool_output://` handles and paged `tool_output_read`
- [MCP Server Support](mcp-servers.md) — stdio + HTTP MCP servers, protocol revisions, hyphen-to-underscore namespacing, resources, prompts
- [File Attachments & Rich Media](file-attachments.md) — `ToolResult.media`, `file_share`, workspace refs, inline documents, outbound image budget
- [SSH Tools](ssh.md) — `ssh_exec`, `ssh_copy`, `ssh_background_*`, `~/.ssh/config` host resolution, `ssh_rules.jsonl`
- [Procedural Toil Audit](toil-audit.md) — Three Strikes archive scan for repeated defensive shell, read-after-write, and discovery sequences

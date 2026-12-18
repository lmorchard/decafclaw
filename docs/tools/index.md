# Tools and Integrations

- [Tools Reference](reference.md): built-in tool catalog, `ToolResult`, `ctx` conventions, concurrency, and timeouts.
- [Shell Execution and Approval](shell.md): security monitor, heredoc masking, auxiliary-LLM pre-approval, and scope rules.
- [Tool Priority](tool-priority.md): `critical`, `normal`, and `low` tiers and token budget allocation.
- [Tool Search](tool-search.md): `tool_search` deferred loading, `<deferred_tools>` catalog, and auto-fetch.
- [Pre-emptive Tool Search](preemptive-tool-search.md): keyword hints injected in `EPILOGUE` without breaking the prompt prefix.
- [Tool Output References](tool-output-references.md): `tool_output://` handles for large outputs.
- [MCP Servers](mcp-servers.md): stdio and HTTP Model Context Protocol integration (`mcp__<server>__<tool>`).
- [File Attachments](file-attachments.md): image, PDF, and document attachments with per-provider capability negotiation.
- [SSH Tools](ssh.md): remote command execution and file transfer over SSH.
- [Web Research Guardrails](web-research-guardrails.md): SSRF protection, robots.txt/politeness, and TTL caching for the native `web_research` skill.
- [Toil Audit](toil-audit.md): `decafclaw toil audit` scanner for recurring manual patterns.

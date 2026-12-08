# User-Invokable Commands

Skills with `user-invocable: true` can be triggered directly as `!command` in Mattermost or `/command` in the Web UI / TUI (alongside `!mcp__<server>__<prompt>` MCP prompts).

## Quick Start

```yaml
---
name: migrate-todos
description: "Move unchecked to-dos from yesterday to today"
user-invocable: true
allowed-tools: vault_read, vault_write, vault_search
context: fork
---

Migrate unchecked to-do items from yesterday's daily note to today's.
$ARGUMENTS
```

Type `!help` or `/help` to list available commands. The Web UI autocompletes commands on leading `/` or `!` ([Web UI](../interfaces/web-ui.md#chat)).

## Arguments & Frontmatter

- `$ARGUMENTS` expands to the full argument string; `$0`, `$1`, ... expand to whitespace-separated positional tokens. Without placeholders, arguments append as `ARGUMENTS: <value>`.
- Frontmatter fields: `name`, `description`, `user-invocable` (default `true`), `allowed-tools` (pre-approved tools on trusted tiers; `shell` pre-approves shell commands), `context` (`"inline"` default in current conversation, or `"fork"` in an isolated subagent), `argument-hint`, `model` (applies to `context: fork`).

## Discovery & Trust

Commands are discovered from all skill tiers (`workspace > admin > bundled > extra`). Workspace-tier `!commands` never grant tool/shell pre-approvals or activate `requires_skills` dependencies without confirmation ([Skills Overview](overview.md#trust-tiers)).

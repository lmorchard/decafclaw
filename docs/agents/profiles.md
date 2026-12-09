# Agent Profiles

Agent profiles are Markdown files at `agents/<name>.md`. They describe a
specialist turn's base prompt and its optional tool/model/hook policy, and are
the specialist analogue of a skill.

## Discovery

Profiles are scanned in the same trust-tier order as skills, highest
precedence first:

| Tier | Location | Trust |
|---|---|---|
| `workspace` | `data/{agent_id}/workspace/agents/` | Agent-writable |
| `admin` | `data/{agent_id}/agents/` | User placed |
| `bundled` | `src/decafclaw/agents/` | Ships with the project |
| `extra` | `config.extra_agent_paths` | User configured |

The first profile with a given `name` wins. Invalid files are reported as
`AgentRejection` entries rather than silently dropped.

## Frontmatter

Required:

- `name` — profile identifier
- `description` — short routing blurb (only this rides in any parent catalog)

Optional:

- `mode` — `subagent`, `session`, or `all` (default `all`)
- `model` — a model name or an ordered preference list
- `skills` — skill names pinned into the specialist prompt
- `tools` / `allowed-tools` — pre-approved tool names
- `disallowedTools` / `disallowed-tools` — denied tool names
- `mcpServers` / `mcp-servers` — MCP servers available to the profile
- `maxTurns` / `max-iterations` — per-turn iteration cap
- `background` — boolean
- `initialPrompt` / `initial-prompt` — opening prompt
- `standing-models` — vault page paths/globs injected as L1 abstracts
- `context` — facility opt-in map (`false` by default for interactive-only
  hooks/sources like `preempt_hints`, `reflection`, `improvement_scout`,
  `aside_observer`, `context_status`, `vault_retrieval`, `vault_guide`,
  `vault_references`, `mentions`, `recent_journal`, `scratchpad_notes`,
  `mem0`; `standing_models` is active by default and may be opted out)

**Unknown keys are a discovery rejection.** Claude Code silently ignores
unrecognized fields; DecafClaw refuses to load the profile, so a typo like
`tool: shell` can never grant unrestricted tools.

## Trust

Workspace-tier profiles are agent-writable. Through
`skills.grants_capability`, discovery strips their `tools` and `mcp_servers`,
and pinned skill bodies are injected only when the *skill's* placement is
trusted (`admin`, `bundled`, or `extra`). A trusted profile is additionally
filtered per pinned skill, so a workspace-tier skill body is never treated as
instructions in force.

## Specialist composer mode

A turn with `ctx.agent_profile` set switches to `ComposerMode.SPECIALIST`:

- Base system prompt: profile Markdown body plus pinned skill bodies only.
  `AGENT.md`, `USER.md`, `CUSTOM.md`, `<skill_catalog>`, and always-loaded
  bundled skills are omitted.
- Interactive-only extensions and `context_status` stay off unless the
  profile's `context` block opts in (enforced centrally through
  `ctx.facility_enabled()` and `ctx.get_interceptors()`).
- Global `standing_models` are bypassed; the profile's `standing-models` list
  is used instead (same L1 extraction and token budget).
- `diagnostics_and_telemetry`, `compaction`, and `output_guard` remain active
  unconditionally.
- Skill auto-rediscovery is skipped so it cannot overwrite the specialist
  prompt mid-conversation.

Example:

```markdown
---
name: fleet-auditor
description: Audits homelab service inventory against the vault
mode: subagent
model: [smart, fast]
skills: [vault]
standing-models:
  - agent/pages/standing/fleet.md
context:
  reflection: true
---

You are a fleet auditor. Read the standing model, compare it with the
requested inventory, and report only discrepancies.
```

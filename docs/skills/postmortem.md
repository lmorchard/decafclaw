# Postmortem Skill

User-invokable bundled skill (`src/decafclaw/skills/postmortem/SKILL.md`) for blameless root-cause analysis of conversation stumbles. Pre-approved tools: `vault_write`, `current_time`.

## How it works

The skill runs a blameless root-cause analysis after an incident: it walks the timeline from the conversation archive and logs, classifies contributing factors, and writes a structured postmortem page into the vault with follow-up work items.

## Triggers

- Mattermost: `!postmortem [focus]`
- Web UI / TUI: `/postmortem [focus]`

## Output & Persistence

Produces five H2 sections in blameless systems framing (no apologies):
1. **Anomaly** — concrete 1–2 sentence summary of what failed
2. **Root cause hypotheses** — ranked and categorized
3. **Proposed patches** — minimal, testable changes naming exact artifacts
4. **Systemic vs session-specific** — classification per patch
5. **Next steps** — decisions for the user (never auto-applies patches)

Reports archive to `agent/pages/postmortems/{YYYY-MM-DD-HHMM}-{slug}.md` (`tags: [postmortem]`, `importance: 0.6`, `summary`, `## Sources`), so [dream & garden](../memory/dream-consolidation.md) pick them up over time. Analyzes the current conversation only.

## Configuration

No bespoke config; see the [Configuration Reference](../setup/config.md).

## See also

- [Skills Overview](overview.md)
- [Vault](../memory/vault.md)
- [SKILL.md](../../src/decafclaw/skills/postmortem/SKILL.md)

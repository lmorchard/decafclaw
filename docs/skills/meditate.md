# Meditate Skill

User-invokable bundled skill (`src/decafclaw/skills/meditate/SKILL.md`) for a
supervised "skill meditation" pass: it closes the loop from accumulated
friction back into skill definitions. Native tools: `meditation_scan`,
`meditation_read_skill`, `meditation_propose`
(`src/decafclaw/skills/meditate/tools.py`, audit core in
`src/decafclaw/skill_meditation.py`). Inspired by the `meditate` skill in
Lauren Tan's Noodle ecosystem; related to epic #2160.

## How it works

The skill harvests friction from recent sessions — repeated corrections, failed tools, awkward workflows — and turns them into proposals. In supervised mode a proposal barrier gates anything that would change behavior; the output feeds the improvement inbox and work-item adapters.

## Triggers

- Mattermost: `!meditate [focus]`
- Web UI / TUI: `/meditate [focus]`
- Cron / CLI: `python -m decafclaw.skill_meditation [--days N] [--write] [--json]`

## Friction sources harvested

`meditation_scan` digests recent friction (default window: 14 days) from four
read-only sources:

1. **Postmortem pages** — `agent/pages/postmortems/*.md` by mtime.
2. **Journal** — entries tagged `#postmortem` under `agent/journal/`.
3. **Improvement inbox** — actionable items (status `pending`/`exported`) from
   `workspace/improvement_inbox.jsonl`; `dismissed`/`archived` are terminal.
4. **Shell scope ledger** — patterns denied at least twice in
   `shell_scope_ledger.jsonl` (repeated human denials = missing guidance).

The digest lists each record with provenance plus deterministic
name-mention hints against the registered skills; the mapping from friction
to skill is a judgment call the agent makes from the digest, never a guessed
path. Before drafting, `meditation_read_skill` returns a target skill's
current body as source data — bundled skill bodies live outside the
workspace, where `workspace_read` cannot reach them.

## Proposal barrier (supervised mode)

`meditation_propose` validates the skill name against the discovery registry
(unknown names are rejected with the registry listed — no hallucinated
paths), computes a unified diff, and writes two artifacts per amendment
under `workspace/skill_meditations/<stamp>/`:

- `<skill>.diff` — unified diff against the target `SKILL.md`
- `<skill>.proposed.md` — the full proposed body

It NEVER modifies a SKILL.md in place. The agent presents the diffs to the
operator and stops; the operator applies workspace-skill diffs themselves or
files a PR for bundled/contrib skills. This is the supervised meditation
pattern shared with the [specialist run reviewer](../agents/profiles.md)
(`agent_review.py`, #2304).

`python -m decafclaw.skill_meditation --write` persists the harvest digest
(`friction-digest.md` + `friction.json`) for scheduled/unattended runs; the
proposals themselves are drafted interactively.

## Configuration

No bespoke config; see the [Configuration Reference](../setup/config.md).

## See also

- [Skills Overview](overview.md)
- [Work Item Adapters](../behavior/work-items.md)
- [Reflection](../behavior/reflection.md)
- Tests: [`tests/test_skill_meditation.py`](../../tests/test_skill_meditation.py)

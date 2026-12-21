# Dream Consolidation

`dream` is a bundled scheduled skill that runs nightly (default `0 3 * * *`) to distill recent daily journal entries into curated vault pages.

## How it works

1. Reads recent `journal/` entries that have not yet been consolidated.
2. Extracts durable facts, decisions, and recurring themes.
3. Updates or creates curated pages with `vault_write` / `vault_edit` and links them with `[[wikilinks]]`.
4. Consults the active retraction records (`vault_retract` with `list=true`, backed by `agent/retractions.jsonl`) during Orient and Prune, so a withdrawn claim is never re-consolidated from historical journal/conversation hits — see [Vault — Retractions](vault.md#retractions-forget).
5. Runs in an isolated scheduled turn (`TurnKind.SCHEDULED_TASK`).

See [Schedules](../behavior/schedules.md) for how `SCHEDULE.md` works and how to override or disable it.

## Configuration

`dream` runs on the bundled `dream` schedule; manage it like any schedule — see [Schedules](../behavior/schedules.md) and [Configuration — schedules](../setup/config.md#schedules-pre_script-restart-background-file_watch).

## See also

- [Vault](vault.md)
- [Notes](notes.md)
- [Schedules](../behavior/schedules.md)
- Tests: [`tests/test_dream_skill.py`](../../tests/test_dream_skill.py)

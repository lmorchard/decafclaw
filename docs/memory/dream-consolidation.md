# Dream Consolidation

`dream` is a bundled scheduled skill that runs nightly (default `0 3 * * *`) to distill recent daily journal entries into curated vault pages.

## How it works

1. Reads recent `journal/` entries that have not yet been consolidated.
2. Extracts durable facts, decisions, and recurring themes.
3. Updates or creates curated pages with `vault_write` / `vault_edit` and links them with `[[wikilinks]]`.
4. Runs in an isolated scheduled turn (`TurnKind.SCHEDULED_TASK`).

See [Schedules](../behavior/schedules.md) for how `SCHEDULE.md` works and how to override or disable it.

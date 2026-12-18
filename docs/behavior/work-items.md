# Work Item Adapters

A minimal contract that bridges external and local work sources — GitHub
Issues, the improvement inbox, daily-note checklists — into one uniform
NDJSON stream of work items for the [Mise en Place](mise.md) `backlog`
section (#2168). Scheduling and triage skills evaluate work items
generically, without source-specific branching.

## How it works

Each work source registers an adapter made of two executable commands — `sync` (prints normalized NDJSON work items) and `done <id>` (marks one item complete). The core `backlog` mise probe runs every adapter concurrently and unifies the items into one list, so scheduling and triage skills never branch on source.

## The contract

Each source registers an **adapter** made of two executable commands:

- **`sync`** — a command that prints a normalized NDJSON stream of work
  items, one JSON object per line:

  ```json
  {"id": "2168", "title": "Normalized work item adapter", "source": "ghflow",
   "status": "open", "priority": "", "url": "https://github.com/...",
   "tags": ["enhancement", "core"]}
  ```

  `id` and `title` are required; `source` defaults to the adapter name.
  Unknown fields are ignored, so adapters may carry extra context in
  later schema versions without breaking collection.

- **`done <id>`** — a command that marks one item complete in its source
  system. The item id arrives as the command's **last argument**. An
  adapter without a `done` command is read-only: completion attempts fail
  with a clear error instead of silently succeeding.

Commands are argv lists or shell strings in `config.json`:

```json
{
  "work_items": {
    "sync_timeout_sec": 4,
    "adapters": [
      {
        "name": "ghflow",
        "sync": ["decafclaw-work-item-ghflow", "--repo", "OWNER/NAME"],
        "done": ["decafclaw-work-item-ghflow", "--repo", "OWNER/NAME", "done"]
      },
      {"name": "inbox", "sync": ["decafclaw-work-item-inbox"],
       "done": ["decafclaw-work-item-inbox", "done"]},
      {"name": "journal", "sync": ["decafclaw-work-item-journal"],
       "done": ["decafclaw-work-item-journal", "done"]}
    ]
  }
}
```

`sync_timeout_sec` bounds one adapter's sync command; keep it at or below
`mise.probe_timeout_sec` so a slow adapter faults on its own instead of
taking the whole probe down. Invalid adapter entries are skipped with a
warning — one bad row never breaks the board.

## Collection: the `backlog` mise section

The core `backlog` probe ([`decafclaw.mise`](mise.md)) runs every
registered `sync` command concurrently and unifies the items into one
`backlog` list in `mise.json`:

```json
{
  "name": "backlog",
  "status": "ripe",
  "attention_count": 3,
  "summary": "3 open items · 3 adapters",
  "pointers": ["https://github.com/..."],
  "data": {
    "backlog": [ ...normalized items... ],
    "adapters": [{"name": "ghflow", "status": "ok", "count": 2, ...}],
    "item_count": 3
  }
}
```

Statuses: `ripe` when items exist, `idle` when none do (including the
no-adapters-registered case), `fault` when an adapter failed — the
section's `error` names the failing adapters while the healthy ones still
contribute items. Adapters are isolated per source: a missing binary, a
timeout, or a non-zero exit becomes a per-adapter `fault` report.

With no adapters configured the section is `idle` and runs no commands,
so heartbeat/lightweight wakes pay nothing; calendar wakes (which collect
every registered section) see the backlog.

## Completion: the `done` hook

Marking an item done invokes the matching adapter's `done` hook:

```bash
decafclaw work-item done ghflow 2168   # closes the GitHub issue
decafclaw work-item done inbox imp_20261212_010101_abcd   # archives the record
decafclaw work-item done journal jrnl_1a2b3c4d5e          # ticks the checkbox
```

Python callers use `decafclaw.work_items.mark_work_item_done(registry,
name, item_id)`; `WorkItemError` is raised for unknown adapters, missing
`done` hooks, and hook failures. Because adapters are plain executable
commands, agents can also invoke them directly through the shell tool.

## Standard adapters

Three bundled commands cover the house's native sources
(`src/decafclaw/work_item_adapters.py`):

| Command | Source | `sync` | `done` |
| --- | --- | --- | --- |
| `decafclaw-work-item-ghflow` | GitHub Issues | `gh issue list` via ghflow (or bare `gh`), `--repo OWNER/NAME` | closes the issue (`gh issue close`) with a completion comment |
| `decafclaw-work-item-inbox` | `workspace/improvement_inbox.jsonl` | pending records (id, title, severity → priority, subsystem → tag) | archives the record |
| `decafclaw-work-item-journal` | today's vault journal (`- [ ]` lines) | unchecked checkboxes, content-derived ids (`jrnl_<hash>`) | ticks the matching box, preserving every other line |

The GitHub adapter resolves its CLI in order: `GHFLOW_CLI`, `ghflow` on
`PATH` (invoked as `ghflow exec -- gh …` so the agent identity applies),
then bare `gh`. Its inner command timeout (`--timeout`, default 3s) stays
below the collector's per-adapter budget.

Journal item ids are content-derived (`sha1(date|text)`), so checking a
box through the adapter and through Obsidian stay equivalent: the same
text yields the same id, and completion only needs to find the first
unchecked line whose text hashes to the id.

## Adding a new adapter

Any executable that prints the NDJSON schema works — no Python required.
Write or pick the command, register it under `work_items.adapters`, and
the backlog section picks it up on the next collection. Keep each `sync`
fast (sub-second local reads, bounded API pages): the collector runs
adapters concurrently but inside one probe timeout.

## Configuration

Adapters and `sync_timeout_sec` live under the `work_items` group — see [Configuration — mise & work_items](../setup/config.md#mise--work_items).

## See also

- [Mise en Place](mise.md)
- [Background Wake](background-wake.md)
- [Tool Reference](../tools/reference.md)
- Tests: [`tests/test_work_items.py`](../../tests/test_work_items.py), [`tests/test_work_item_adapters.py`](../../tests/test_work_item_adapters.py)

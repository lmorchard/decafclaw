# Obsidian Vault

The vault is an Obsidian-compatible Markdown folder shared by the user and the agent (`vault_path`, default `workspace/vault/`).

## How it works

The vault is a shared Markdown folder (Obsidian-compatible) that the agent curates with `vault_write` and records episodes into with `vault_journal_append`. Frontmatter (`summary`, `keywords`, `tags`, `importance`) feeds embeddings and retrieval; `dream` distills journals into pages.

## Structure

- Curated topic pages live at the vault root or in topic folders.
- Daily journal entries live under `journal/YYYY/YYYY-MM-DD.md` (`vault_journal_append`).
- Pages use standard Markdown with `[[wikilinks]]` and optional YAML frontmatter (`summary`, `keywords`, `tags`, `importance`).

## Tools

- `vault_read`: read a page by name or path
- `vault_write`: create or overwrite a curated page
- `vault_edit`: targeted search-and-replace on a page
- `vault_journal_append`: append a timestamped entry to today's journal
- `vault_retract`: record that a consolidated claim/preference/fact was withdrawn ("forget"), or list the active retractions
- `vault_search`: hybrid semantic + keyword search
- `vault_list`: list pages with pagination and summary mode
- `vault_backlinks`: find pages linking to a given page
- `vault_snapshot_log`: list recent `agent/` snapshots, or show one snapshot's diff
- `vault_snapshot_restore`: roll `agent/` back to a previous snapshot and refresh indexes

## Snapshot history (dream/garden rollback)

Scheduled `dream` and `garden` runs rewrite curated pages under `agent/` directly. Around every such run, the agent folder is snapshotted with a lightweight git history (#2738): a commit is recorded before the run (capturing any manual edits) and after it (capturing the run's changes), each carrying the skill, phase, and the run's `conv_id`.

- **Storage**: the git database lives at `data/{agent_id}/vault_history/`, outside the synced vault folder and passed with `--git-dir`/`--work-tree` — Obsidian Sync / Syncthing never see a `.git` tree inside the vault, and no `.git` entry is created inside it. Inspect it manually with `git --git-dir=data/{agent_id}/vault_history --work-tree=<vault>/agent log`.
- **Inspect**: `vault_snapshot_log` lists recent snapshots (sha, subject, changed pages); with `ref=<sha>` it returns that snapshot's unified diff — the exact pages and edits a run made.
- **Roll back**: `vault_snapshot_restore` reverts `agent/` to a chosen snapshot, records the revert as a new `restore:` commit, and refreshes the embedding and backlink indexes to match.
- **Safety**: restore refuses when `agent/` has uncommitted tracked changes, or when untracked manual files would be overwritten by the target snapshot — hand-written work is never silently lost. Untracked files that do not collide are left in place. Snapshotting itself is fail-open: git problems are logged, never break a run.
- **Scope**: snapshots cover scheduled `dream`/`garden` turns only (matched by required skill or task name), including staged pipelines and crashed runs (partial state is captured for inspection).

## Retractions (forget)

Consolidated facts can be withdrawn durably (#2663). Two complementary mechanisms:

- **Claim-level retraction** — `vault_retract` appends an inspectable, editable record (claim, timestamp, optional `page`, `superseded_by`, `source_ref`, `reason`) to `agent/retractions.jsonl`. `dream` consults the active records during its Orient and Prune phases, so a retracted claim is never re-consolidated from older journal or conversation hits. Pass `list=true` to review the active retractions. The append-only archives (`archive.jsonl`, journal entries) and user-owned notes are never mutated.
- **Page-level suppression** — a page whose frontmatter carries `retracted: true` (set via `vault_update_frontmatter` or by hand in Obsidian) is excluded from proactive `<vault_retrieval>` injection. The exclusion is fail-open: a page that cannot be read is treated as not retracted.

The record file is plain JSONL, so a human can curate what has been forgotten by editing `agent/retractions.jsonl` in any text editor.

## Context integration

- `@[[PageName]]` in a user message injects that page once per conversation.
- `vault_retrieval.mode` controls automatic retrieval: `always` (full bodies), `headlines` (summaries for on-demand reads), `tapered`, or `on_demand` (explicit search only).

## Configuration

Vault paths, retrieval modes, and standing models are configured under the `vault*` groups — see [Configuration — vault & retrieval](../setup/config.md#vault-vault_guide-vault_retrieval-recent_journal-memory-relevance-importance-embedding).

## See also

- [Semantic Search](semantic-search.md)
- [Notes](notes.md)
- [Dream Consolidation](dream-consolidation.md)
- Tests: [`tests/test_vault_tools.py`](../../tests/test_vault_tools.py), [`tests/test_vault_write_safety.py`](../../tests/test_vault_write_safety.py), [`tests/test_vault_history.py`](../../tests/test_vault_history.py)

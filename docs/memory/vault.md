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
- `vault_search`: hybrid semantic + keyword search
- `vault_list`: list pages with pagination and summary mode
- `vault_backlinks`: find pages linking to a given page

## Context integration

- `@[[PageName]]` in a user message injects that page once per conversation.
- `vault_retrieval.mode` controls automatic retrieval: `always` (full bodies), `headlines` (summaries for on-demand reads), `tapered`, or `on_demand` (explicit search only).

## Configuration

Vault paths, retrieval modes, and standing models are configured under the `vault*` groups — see [Configuration — vault & retrieval](../setup/config.md#vault-vault_guide-vault_retrieval-recent_journal-memory-relevance-importance-embedding).

## See also

- [Semantic Search](semantic-search.md)
- [Notes](notes.md)
- [Dream Consolidation](dream-consolidation.md)
- Tests: [`tests/test_vault_tools.py`](../../tests/test_vault_tools.py), [`tests/test_vault_write_safety.py`](../../tests/test_vault_write_safety.py)

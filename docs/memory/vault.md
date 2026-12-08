# Obsidian Vault

The vault is an Obsidian-compatible Markdown folder shared by the user and the agent (`vault_path`, default `workspace/vault/`).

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

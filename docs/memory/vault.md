# Vault — Unified Knowledge Base

DecafClaw uses a unified, Obsidian-compatible markdown vault with `[[wiki-links]]`. The agent manages its own subfolder (`agent/`) while reading across the entire vault.

## Storage & Root Configuration

Default root: `workspace/vault/` (agent content at `workspace/vault/agent/{pages,journal}/`). Point `vault.vault_path` in `data/{agent_id}/config.json` at an existing Obsidian vault if desired (`agent_folder` resolves relative to `vault_path`):

```json
{
  "vault": {
    "vault_path": "/absolute/path/to/obsidian-vault",
    "agent_folder": "agent/"
  }
}
```

Move an existing vault root with `scripts/migrate_vault_root.py` followed by `make reindex`.

## Folders, API & Wiki Links

- **Hierarchical folders:** Supported in the [Web UI Vault tab](../interfaces/web-ui.md#vault-editor) and via `GET /api/vault?folder=`, `PUT /api/vault/{page}` (`rename_to`), `GET /api/vault/tags` (`collect_all_tags` sorted by count desc).
- **Wiki links (`[[Page Name]]`, `[[Target|Display]]`, `[[agent/pages/Page]]`):** Resolve closest match in the same folder subtree first, then across the vault. Clicking links in the Web UI navigates; `Alt/Option+click` edits target/display text.

## Page Frontmatter

YAML frontmatter (`src/decafclaw/frontmatter.py`) is optional and additive (unknown keys are preserved):

| Field | Type | Used for |
|---|---|---|
| `summary` | string | Prepended to body for embeddings (`build_composite_text`); surfaced in UI & tapered/headline retrieval |
| `keywords` | list[str] | Prepended to body for embeddings |
| `tags` | list[str] | Prepended to body for embeddings, unioned with inline `#tags` in the body |
| `importance` | float [0, 1] | Structural PageRank tie-break in retrieval (excluded from `build_composite_text`) |
| `sources` | list | Append-only provenance (`journal:YYYY-MM-DD`, `conv:<id>`, `vault:[[Page]]`, URLs, or `{url, date, added_by}`) |
| `last_validated` | ISO-8601 UTC | Written by garden's `vault_drift_check` |

Run `make reindex` after changing frontmatter/tagging rules to refresh existing embeddings.

### Editing frontmatter in the Web UI

View mode shows a compact strip; edit mode provides typed controls (`summary`, `importance`, `tags`, `keywords`) plus a raw YAML editor:
- **Typed controls** send `frontmatter` patch (`PUT /api/vault/{page}` → `merge_frontmatter(overwrite=True)`; `null` deletes only that key; re-dumps via `yaml.dump`, which drops YAML comments/key order).
- **Raw YAML** sends `frontmatter_raw` (stored verbatim, preserving comments/order).
- **Body-only writes** splice the original frontmatter block byte-for-byte.
- Parsed `frontmatter` JSON responses run through `to_json_safe` so YAML dates/sets serialize cleanly.

## Tools

The `vault` skill is **always loaded**; structural audit/link/garden tools live in `garden` (`src/decafclaw/skills/garden/tools.py`):

| Tool | Description |
|---|---|
| `vault_read(page, start_line?, end_line?, metadata_only?, headings_only?)` | Read page or line slice; `metadata_only` returns parsed frontmatter; `headings_only` returns headings + line numbers; returns content version token for `vault_edit` |
| `vault_write(page, content, frontmatter?, break_links?)` | Create/overwrite page, merge `frontmatter`, auto-reindex. Resolves `[[wiki-links]]` before write (rewrites near-misses, refuses unresolved unless `break_links=true`) |
| `vault_edit(page, old_text, new_text, replace_all?, expected_version?)` | Surgical exact-match edit; returns unified diff, reindexes, publishes `vault_changed`, checks `expected_version` |
| `vault_append(page, content)` | Append text (creates if missing; no prior read required) |
| `vault_replace_lines(page, start_line?, end_line?, content?, before?, after?)` | Replace span between exact `before`/`after` anchor lines (preferred) or numeric lines |
| `vault_delete(page, allow_broken_links?, dry_run?)` | Delete page; refuses when backlinks exist unless `allow_broken_links=true` (`dry_run` defaults `true` in unattended runs) |
| `vault_delete_plan(pages, dry_run?, allow_broken_links?)` | Garden batch delete with per-page backlink checks |
| `vault_rename(from_page, to_page)` | Rename/move page and preserve links |
| `vault_grant_folder(folder, reason)` | Request per-conversation write trust for a user folder |
| `vault_journal_append(tags, content)` | Append timestamped entry to today's journal (`- **tags:**` bullet + inline `#tags`) |
| `vault_search(query?, source_type?, days?, folder?, tags?, any_tag?)` | Hybrid/substring search across vault; tags-only mode when `query` omitted |
| `vault_list(folder?, pattern?, limit?, offset?, summary_only?)` | Paginated page listing (`limit` default 50, max 200) or folder-grouped overview (`summary_only=true`) |
| `vault_tags()` | List all tags with usage counts (`collect_all_tags`) |
| `vault_backlinks(page)` | Pages linking to `page` via `backlinks.json` |
| `vault_graph_report(sections?, top_n?)` | Deterministic link-graph census: totals, components, isolates, orphans, sinks, toeholds, PageRank table |
| `vault_broken_links(limit?)` | Unresolved `[[wiki-links]]` with line numbers and trigram-indexed `difflib` suggestions (`garden`) |
| `vault_frontmatter_audit(limit?)` | Reports malformed YAML, missing metadata fields, oversized pages, missing `> tl;dr:`, stale-summary hints (`garden`) |
| `vault_find_duplicate_candidates(threshold?, limit?)` | High-similarity pairs from stored `embeddings_vec` vectors (`garden`) |
| `vault_link_opportunities(min_occurrences?, limit?)` | Unlinked title mentions in agent pages (`garden`) |
| `vault_apply_link_plan(items, dry_run?)` | Batch-insert approved links (`insert_in_section` / `insert_after_heading` via [section paths](#section-paths)) (`garden`) |
| `vault_update_frontmatter(page, fields, overwrite?)` | Merge frontmatter fields without modifying body; skips reindex when composite text is unchanged |
| `vault_recompute_importance(dry_run?)` | Weekly structural PageRank importance update over `agent/pages/` (`garden`) |

### Section paths

`vault_apply_link_plan` accepts bare heading titles (`Background`), partial paths (`Archive/Background`), or full paths (`Title/Archive/Background`), matching the path suffix case-insensitively. Ambiguous matches fail and list candidates. (General section-editing tools were removed in favor of `vault_edit` and `vault_read` line ranges.)

### Backlinks, PageRank & Backfill CLI

- **`src/decafclaw/backlinks.py`:** Maintains `workspace/backlinks.json` (`page -> [linkers]`) via `vault_changed` subscribers (`update_for_page` on edits, `rebuild_index` on delete/rename) and caches PageRank (`damping=0.85`, over agent pages, journals, and user notes) at `workspace/pagerank.json`.
- **Importance recompute:** `importance = clamp01(w_inbound * pagerank)` (`ImportanceConfig`: `w_inbound=1.0`; `w_retrieval=0.0` and `w_reference=0.0` kept for compatibility).
- **Backfill CLI:** `make backfill-frontmatter` (`decafclaw-backfill-frontmatter`) fills missing `summary`/`keywords`/`tags`/`importance` on `agent/pages/` via `merge_frontmatter(overwrite=False)` (supports `--dry-run`, `--limit N`; follow with `make reindex`).

## Writing to user pages (outside `agent/`)

Writes/deletes/renames under `agent/` proceed directly. Operations outside `agent/` pass a three-tier gate:
1. **Static allowlist:** `vault.user_writable_paths` (prefix match).
2. **Per-conversation grants:** `vault_grant_folder` persisted in `workspace/sessions/{session_id}/{conv_id}/vault_grants.json`.
3. **Per-call confirmation:** Interactive prompt (fails in unattended/child contexts). *Exception:* `vault_update_frontmatter` runs ungated in non-interactive scheduled `dream`/`garden` runs.

## Instruction division & context integration

- **`AGENT.md`:** High-level vault posture and post-turn journaling rule.
- **`skills/vault/SKILL.md`:** Tool contracts and when to consult/update.
- **Vault Guide (`AGENTS.md` at vault root):** User-authored layout and rules (`<vault_guide>`).
- **Standing models (`memory.standing_models`):** Ambient L1 abstracts in `HEAD` (`<standing_models>`).
- **Open UI page & `@[[PageName]]`:** Injected once per conversation.
- **Semantic search & telemetry:** `page` (1.3×), `user` (1.2×), `journal` (1.0×) boosts; Web UI search (`GET /api/vault/search`) runs hybrid dense + FTS5; retrieval telemetry writes to `workspace/telemetry/retrieval.jsonl`. See [Semantic Search](semantic-search.md) and [Context Composer](../architecture/context-composer.md).

## Migration

From legacy `workspace/wiki/` and `workspace/memories/`:

```bash
make migrate-vault
make reindex
```

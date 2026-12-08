# Vault — Unified Knowledge Base

DecafClaw uses a unified vault — a shared Obsidian-compatible folder of markdown files with `[[wiki-links]]`. The vault replaces the previous separate wiki and memory systems.

The vault is shared between the agent and the user. The agent manages its own subfolder (`agent/`) while reading from the entire vault.

## Storage

The vault root is configurable (default: `workspace/vault/`). It can point at an existing Obsidian vault (e.g., synced via Syncthing).

Agent files live under `{vault_root}/agent/`:
- `agent/pages/` — curated wiki pages (living documents revised over time)
- `agent/journal/` — daily journal entries (timestamped observations, append-only)

Config options in `config.json`:
```json
{
  "vault": {
    "vault_path": "workspace/vault/",
    "agent_folder": "agent/"
  }
}
```

`agent_folder` is resolved relative to `vault_path`.

## Configuring the vault root

The default vault root is `workspace/vault/`, with agent content at `workspace/vault/agent/`. To point elsewhere — commonly the user's Obsidian vault — set `vault_path` in `data/<agent-id>/config.json`:

```json
{
  "vault": {
    "vault_path": "/absolute/path/to/obsidian-vault"
  }
}
```

When the vault root is an Obsidian vault, agent content lives at `<obsidian>/agent/` alongside the user's own folders. The agent can read everything in the vault; write tools (`vault_write`, `vault_edit`, `vault_append`, `vault_replace_lines`, `vault_delete`, `vault_rename`, `vault_update_frontmatter`) are gated to `agent/`.

To move the vault root to a new location, use `scripts/migrate_vault_root.py` to move `<old>/agent/` into the new root and patch `config.json`. Run `make reindex` after to rebuild the embedding index.

## Folders

The vault supports hierarchical folders. The API and web UI provide folder-aware browsing:

- **Sidebar navigation** — file-browser style with breadcrumbs. Click folders to navigate in, breadcrumbs to navigate up.
- **Editor breadcrumbs** — clickable folder path above each page.
- **Rename/move** — rename a page to change its folder path (e.g. `agent/pages/Foo` → `agent/pages/projects/Foo`). Parent directories are auto-created; empty directories are cleaned up.
- **New pages** — created in the currently browsed folder.

### API

`GET /api/vault?folder=agent/pages` returns `{folder, folders, pages}` — immediate subfolders and pages in that folder.

`PUT /api/vault/{page}` with `{"rename_to": "new/path"}` renames/moves a page. Returns 409 if target exists.

`GET /api/vault/tags` returns `{tags: [{tag, count, pages}, ...]}` — every tag in use across the vault, sorted by count descending (tie-broken by tag name), mirroring the `vault_tags` tool. `pages` lists the vault-relative paths carrying that tag, for click-through UI (#318).

The web UI reads and writes vault data through the generated API client. Its
contracts cover folder and page creation, nested folder/page paths, page body
and modification time, structured and raw frontmatter updates, rename, delete,
parse errors, and arbitrary JSON-safe frontmatter values. The shared editor
uses these typed requests and responses only for its vault host; config and
schedule hosts keep their own endpoint behavior until their contracts migrate.

## Wiki Links

Standard Obsidian `[[wiki-links]]` connect pages:

```markdown
Works on [[DecafClaw]] and maintains a [[Blog]].
```

Pipe syntax for display text: `[[Tempest (arcade game)|Tempest arcade game]]`

Link resolution: closest match in the same folder subtree first, then any match across the vault. Explicit paths work too: `[[agent/pages/DecafClaw]]`.

In the web UI editor, clicking a link navigates to its target page; Alt/Option+click opens a popover to edit its target and display text without retyping the syntax (the popover also carries a link to navigate to the target).

## Page Frontmatter

Vault pages may begin with a YAML frontmatter block. Frontmatter is optional and additive — the parser in `frontmatter.py` preserves unknown keys, and pages without frontmatter work the same as those with it. The schema is informal today; we may tighten it as patterns become clearer.

Fields the system recognizes today (parsed by `frontmatter.py` via `get_frontmatter_field`):

| Field | Type | Used for |
|-------|------|----------|
| `summary` | string | Prepended to body for semantic-search embeddings (via `build_composite_text`); surfaced in UI |
| `keywords` | list of strings | Prepended to body for embeddings (via `build_composite_text`) |
| `tags` | list of strings | Prepended to body for embeddings (via `build_composite_text`), unioned with inline Obsidian-style `#tags` found in the body (#318); loose categorization |
| `importance` | float in [0, 1] | Structural PageRank tie-break in memory retrieval — it orders equally relevant candidates, not the threshold score (not used by `build_composite_text`) |

Folding inline `#tags` into the composite embedding text is a change to
what gets embedded, not to any file on disk — it only takes effect for
pages re-embedded after the change. Run `make reindex` to pick it up for
existing pages.

Skill-authored conventions (some now interpreted by core code — see below):

| Field | Where | Shape |
|-------|-------|-------|
| `sources` | `linkding-ingest`, `mastodon-ingest` outputs; `dream`/`ingest`/manual `vault_write` provenance | YAML list of loose refs (`journal:YYYY-MM-DD`, `conv:<id>`, `vault:[[Page]]`, plain URLs) or `{url, date, added_by}` objects |
| `last_validated` | garden's `vault_drift_check` | ISO-8601 UTC timestamp of the last drift-check sample |

The `sources:` list records each source that contributed to a page, with the originating URL, date (`YYYY-MM-DD`), and skill name. Each ingest pass appends an entry rather than overwriting earlier ones, so the list accumulates page provenance over time. The body `## Sources` section mirrors it for human readability.

Core code treats `sources` as an append-only provenance log: `merge_frontmatter` unions new refs into the existing list (first-seen order, no duplicates) whether or not the merge overwrites, and `get_frontmatter_field` normalizes a bare string or single mapping into a one-element list while preserving element shape (mapping refs are not stringified). Garden's `vault_drift_check` samples pages stale-first by `last_validated`, resolves `journal:`/`vault:`/`conv:` refs to local documents and reports URLs as remote, stamps `last_validated` on each sampled page, and lists refs that no longer resolve. The garden agent then compares each sampled page against its resolved sources for contradictions or material omissions — not completeness — and reports drift to the inbox via `send_notification` rather than rewriting pages.

New skills producing structured page metadata are welcome to add their own conventions; document them here when they stabilize.

### Editing frontmatter in the web UI

Vault pages in the web UI split frontmatter from body server-side, so neither
the markdown renderer nor the Milkdown editor ever sees the YAML. View mode
shows a compact metadata strip that expands to full detail; edit mode swaps it
for typed controls (`summary`, `importance`, `tags`, `keywords`) plus an
**edit raw YAML** escape hatch covering the whole block, including keys with no
typed control. The disclosure control lives at the start of the toolbar row
(shared with the breadcrumbs) in both modes, and the panel opens below it.

Two write paths, mutually exclusive on the wire:

- Typed controls send a **patch** (`PUT /api/vault/{page}` with `frontmatter`),
  merged via `merge_frontmatter(overwrite=True)`. A `null` value removes a key —
  and only the keys the patch itself nulled, so a pre-existing bare key
  (`aliases:` with no value) is not collateral damage.
- The raw editor sends a **replace** (`frontmatter_raw`), stored verbatim so
  hand-written comments and key order survive. Keys absent from the submission
  are removed.

Body-only writes never reserialize the block — they splice the original bytes
back via `split_frontmatter` / `join_frontmatter`. Key order, comments, and even
malformed YAML survive a body edit untouched. A page whose frontmatter fails to
parse reports `frontmatter_error`, disables the typed controls, and can still be
repaired through the raw editor.

Note the asymmetry between those paths: the body and raw-replace paths preserve
comments and key order byte-for-byte, but a typed-control patch re-dumps the
whole block through `yaml.dump`, which alphabetizes keys and drops comments. If
a page's frontmatter is hand-curated, edit it through the raw editor rather than
the typed controls.

The parsed `frontmatter` object in a GET or PUT response is JSON-coerced through
`to_json_safe` before it goes on the wire. Frontmatter is arbitrary user YAML,
and PyYAML's implicit resolvers produce Python objects JSON has no type for — an
unquoted `date: 2026-06-22` becomes a `datetime.date`, and one such line used to
500 the whole page view. So dates and times arrive as ISO strings, `!!set` values
as arrays, non-string mapping keys as strings, `.nan` / `.inf` as strings, and
anything more exotic as its `str()`. The coercion is wire-only: `frontmatter_raw`
and the file on disk keep the original bytes, and a typed-control patch re-dumps
the native value, so a real date stays unquoted in the page.

## Tools

The vault skill is **always loaded** — its tools are available in every conversation.

| Tool | Description |
|------|-------------|
| `vault_read(page, start_line?, end_line?, metadata_only?, headings_only?)` | Read a page by name or path. Searches subdirectories. Optional 1-based inclusive `start_line`/`end_line` return the numbered slice. `metadata_only=true` returns only the parsed frontmatter (as structured data) and skips the body; `headings_only=true` lists headings with their physical line numbers (frontmatter and fenced code excluded) so a follow-up range read can jump to a section. Line counts agree across the slice header, numbered lines, and `data.body_lines`/`data.total_lines`, which count the whole file. Full and sliced reads omit the parsed `frontmatter` object from `data` — the raw YAML is already in the text — reporting only `has_frontmatter`. Each read returns a content version token for `vault_edit`. |
| `vault_write(page, content, frontmatter?, break_links?)` | Create or overwrite a page. Indexes in semantic search. Optional `frontmatter` fields are merged into the page's block in the same call (a block is created when absent), so a page can be created with metadata in one step. Resolves each `[[wiki-link]]` **before** the write against the page index (#2079): a link whose target does not exist but has a close match is rewritten to the real page (reported as `Resolved links: [[guess]] -> [[real]]` and in `data.resolved_links`); any link that matches no page refuses the write with the list in `data.unresolved_links`. `break_links=true` writes unresolved links deliberately, and its result then reports them (`data.unresolved_links`). The link check is fail-open: if the page index cannot be built, the write proceeds. Content over 60,000 characters (and a `vault_append`/`vault_replace_lines` payload over it) is refused with the limit named, and the payload is never echoed back. |
| `vault_edit(page, old_text, new_text, replace_all?, expected_version?)` | Surgical exact-match edit — the default for typo fixes and multi-line rewrites. Returns a unified diff, reindexes the page, and publishes `vault_changed`. Fails when `old_text` is missing or matches more than once (`replace_all=true` for bulk). A stale `expected_version` (from `vault_read`) rejects the edit without writing. Pages outside `agent/` trigger a user confirmation. |
| `vault_append(page, content)` | Append text to the end of a page, creating it when missing and adding a newline separator when needed. No prior read required. Pages outside `agent/` trigger a user confirmation. |
| `vault_replace_lines(page, start_line?, end_line?, content?, before?, after?)` | Replace a span of a page. **Preferred: anchors.** `before` is the exact line above the span and `after` the exact line below it (omit either at either end of the page); the span runs from the line after `before` to the line before `after`, so the anchors and the newline after `after` are never touched. Each anchor matches its own line and `after` is searched only below `before`, so anchors in the wrong order fail. The numeric `start_line`/`end_line` range still works for same-step callers but shifts if the page changes between the read and the write. Empty `content` deletes the span. The result echoes the replaced lines plus surrounding context, numbered like `vault_read` (#2079). Pages outside `agent/` trigger a user confirmation. |
| `vault_delete(page, allow_broken_links?, dry_run?)` | Delete a page. Refuses when other pages link to it unless `allow_broken_links=true`, which reports the pages left with dangling links. In unattended contexts (no `request_confirmation`), `dry_run` defaults to true. Pages outside `agent/` trigger a user confirmation. |
| `vault_delete_plan(pages, dry_run?, allow_broken_links?)` | Garden batch form: applies the same per-page guard and returns per-item success/failure. `dry_run` defaults from the garden skill config and is forced on in unattended contexts. |
| `vault_rename(from_page, to_page)` | Rename/move a page (preserves links). Pages outside `agent/` trigger a user confirmation. |
| `vault_grant_folder(folder, reason)` | Request per-conversation trust for a folder. After approval, vault_write/delete/rename under the folder skip confirmation. |
| `vault_journal_append(tags, content)` | Append timestamped entry to today's journal file. Tags surface both as the back-compat `- **tags:**` bullet and as inline Obsidian-style `#tags` in the body (#318), so `extract_tags`/tag search see them without a separate scan pass. |
| `vault_search(query?, source_type?, days?, folder?, tags?, any_tag?)` | Semantic + substring search across the vault. Optional `tags` filters to files whose extracted tags satisfy the request (AND by default; `any_tag=true` for OR); an empty or omitted `query` with non-empty `tags` skips search entirely and lists matching pages directly via `pages_with_tags` (#318). Empty/omitted `tags` leaves behavior unchanged — `pages_with_tags` with an empty list would vacuously match everything, so that path only activates when `tags` is non-empty. `query` is optional precisely so the tags-only mode is callable; it was a required positional until #669, which made that documented mode raise `TypeError`. A call that narrows on *nothing* — empty `query` and no `tags`/`folder`/`source_type`/`days` — is refused with an error naming `vault_list` (#673); it used to return the whole vault under a `Found N result(s)` heading, which is a listing wearing a search's framing. The refusal short-circuits ahead of every filter path, so it carries no `data` payload either. A `query`+`tags` search that returns empty reports the combined query+tag predicate: the message states that 0 documents matched the query with the tag filter, names the tags, and suggests a broader query or retrying without `tags`, so the model does not read the empty set as absence of relevant content (#688). |
| `vault_list(folder?, pattern?, limit?, offset?, summary_only?)` | List pages with last-modified dates. Results are paginated: at most `limit` pages per call (default 50, clamped to 1–200), with `offset` for later pages (#2288). `summary_only=true` returns a folder-grouped overview (total matching pages plus per-subfolder counts) instead of page lines — the cheap way to survey a large vault before paging or reading. Small unpaginated results keep the original plain `N page(s):` format. |
| `vault_tags()` | List every tag in use across the vault with usage counts, sorted by count descending (tie-broken by tag name). Thin wrapper over `collect_all_tags` (#318) — enumerates the tag vocabulary itself, distinct from `vault_search`'s content-filtering `tags` parameter. |
| `vault_backlinks(page)` | Find pages linking to this page via `[[wiki-links]]`. |
| `vault_graph_report(sections?, top_n?)` | One-call deterministic census of the agent-page link graph: totals, weakly-connected components, isolates, orphans, sinks, toeholds, and a bounded per-page inbound/outbound/PageRank table. Inbound counts include agent pages, journals, and user notes; components/isolates cover agent pages. Read-only — no LLM, network, or embedding calls. |
| `vault_broken_links(limit?)` | List unresolved `[[wiki-links]]` in agent pages with line numbers and `difflib` nearest-match suggestions. Resolution uses the same alias/anchor-stripping rules as the backlink index. Read-only. |
| `vault_frontmatter_audit(limit?)` | Report malformed YAML, missing `summary`/`keywords`/`tags`/`importance`, oversized pages, missing `> tl;dr:`, and an advisory stale-summary token-overlap hint. Counts plus bounded examples; read-only. |
| `vault_find_duplicate_candidates(threshold?, limit?)` | High-similarity agent-page pairs from the existing embedding index. Queries stored vectors only — never re-embeds or merges; pages missing from the index are skipped. |
| `vault_link_opportunities(min_occurrences?, limit?)` | Find exact unlinked mentions of agent-page titles, excluding frontmatter, fenced code, and text inside `[[...]]`. Returns occurrence counts and a context line; proposes edges only. Deterministic; no LLM, embeddings, or network. |
| `vault_apply_link_plan(items, dry_run?)` | Apply an approved link plan in one batch (`insert_in_section` or `insert_after_heading`). Per-item success/failure, idempotent for identical text, and `dry_run` defaults from the garden skill config. |
| `vault_update_frontmatter(page, fields, overwrite?)` | Merge frontmatter fields (`summary`, `importance`, `tags`, `keywords`, etc.) into a page's existing metadata without touching the body. Fills absent/empty fields by default; `overwrite=true` replaces existing values. Reindexes only when the embedded composite text changes, so frontmatter-only fields such as `importance` skip the embedding round trip (#1687). Shared write primitive for the self-improving vault arc (#197) — [dream](dream-consolidation.md) calls it (`overwrite=false`) after every `vault_write` in its Consolidate phase; the `backfill-frontmatter` CLI and garden importance tuning build on the same primitive. Interactive callers writing outside `agent/` go through the same confirmation gate as `vault_write`; non-interactive callers (scheduled dream/garden) proceed without confirmation by design — the one mutating vault tool that doesn't error in non-interactive contexts. |

### Section paths (#671)

`vault_apply_link_plan`'s `insert_in_section` / `insert_after_heading`
parameters accept three equivalent forms:

| form | example |
|---|---|
| bare heading title | `Background` |
| partial path | `Archive/Background` |
| full path from the page title | `Project Notes/Archive/Background` |

The path is matched against the **end** of each section's full path, so
qualifying a path further never makes it stop working. Matching is
case-insensitive, ignores `[[wiki-link]]` syntax, and tolerates leading `#`
characters (`## Background` is fine).

A path must resolve to exactly one section. If it matches several, the
operation fails rather than guessing — the plan mutates pages, so editing the
wrong `## Notes` silently would be worse than a failed call — and the error
lists every candidate:

```
[error: ambiguous section path 'Background' matches 2 sections:
  Project Notes/Background
  Project Notes/Archive/Background
Use a longer path to disambiguate.]
```

When nothing matches, the error lists the page's known paths (capped at 20)
so the next attempt can be correct.

Before #671, paths were resolved strictly from the page's top level. Since an
H1 page has exactly one top-level section — the H1 — every `##` heading was
addressable *only* as `<H1 Title>/<Section>`, which nothing in the schema
conveyed and a caller had no way to guess.

The general-purpose section tools (`vault_section`, `vault_show_sections`,
`vault_move_lines`) were removed in #1771: `vault_edit` handles heading and
section changes by exact match, and `vault_read` with `start_line`/`end_line`
replaces line-number inspection. Section paths now exist only for the garden
link plan, which inserts into a named section deterministically.

### Frontmatter merge (#197)

`vault_update_frontmatter` is a thin async wrapper around a pure helper,
`merge_frontmatter(existing: dict, fields: dict, overwrite: bool) -> dict` in
`frontmatter.py` (coercion mirrors `get_frontmatter_field`'s rules so the merge
and the parser agree on shape). It lives beside the parser rather than in the
skill because the backfill CLI and the vault REST API both need it without a
running agent context.

### Backfill CLI (#197)

`make backfill-frontmatter` (`decafclaw-backfill-frontmatter`,
`src/decafclaw/backfill_frontmatter.py`) is a one-time CLI for vault pages
written before frontmatter generation existed. It walks the agent's own
pages (`config.vault_agent_pages_dir`) — not the user's own vault pages
elsewhere — and for each one missing `summary`/`keywords`/`tags`/
`importance` makes a single forced-tool structured-output LLM call
(`generate_fields_for_page`) to generate the missing fields, then merges
them in via `merge_frontmatter(overwrite=False)` — a manually-set field is
never clobbered. Pages where all four fields are already present are
skipped for free, so the CLI is resumable and safe to re-run. `--dry-run`
prints planned changes without writing; it still makes a real LLM call per
page and costs the same tokens as a normal run — only the file write is
skipped. `--limit N` caps how many pages get an LLM call in one run (skips
don't count against it), which is the way to bound spend on `--dry-run`
too. It does not reindex itself — follow with `make reindex` so composite
embeddings pick up the new frontmatter.

### Backlink index (#197)

`vault_backlinks` no longer brute-force `rglob`s and regex-scans every page
on each call. `src/decafclaw/backlinks.py` maintains a persistent JSON
index at `{workspace}/backlinks.json` mapping `page -> [pages linking to
it]` (sorted, human-readable, crash-recoverable via tmp-file-then-rename).

- `rebuild_index(config)` — full scan: resolves every `[[link]]` (or
  `[[link|display]]`) in every page to an existing page, case-insensitively
  by full relative path or falling back to bare filename (stem). Dangling
  links (no matching page) and self-links are dropped — the index only
  tracks edges between real pages.
- `load_index(config)` — reads the persisted JSON, rebuilding lazily if
  missing or corrupt.
- `inbound_count(config, page)` — number of distinct pages linking to
  `page`. This is the raw inbound signal behind PageRank.
- `compute_pagerank(index, nodes)` / `load_pagerank(config)` — PageRank over
  the full edge set, cached at `workspace/pagerank.json` and invalidated when
  `backlinks.json` changes.
- `update_for_page(config, page)` — incremental update: re-scans only the
  changed page's current outbound links and adjusts the index's inbound
  entries (add new targets, drop stale ones) without re-reading every
  other page's content.

A `vault_changed`-event subscriber (`make_backlinks_subscriber`, wired in
`runner.py`) keeps the index current without an explicit rebuild step: for
create/update (and other same-identity events) it calls `update_for_page`
for the changed page only; for delete/rename — which change a page's own
identity in the index and can't be corrected incrementally (a rename event
only carries the new path) — it runs a full `rebuild_index` instead.
Delete/rename are rare relative to writes, so the full-scan cost is a
non-issue. Fail-open throughout — I/O or parse errors are logged at debug
level and never propagate into a tool call or event subscriber.

`vault_backlinks(page)` itself now just resolves `page`, looks up its
inbound linkers in the index, and re-reads only those specific linking
pages (not the whole vault) to pull a one-line quote for display context.

`compute_pagerank(index, nodes, damping=0.85)` turns the persisted edge set
into PageRank scores over the full graph, including journal and user-note
sources. `vault_graph_report` uses it for the bounded per-page table and
reports weakly-connected agent-page components, isolates, sinks, and
toeholds in one read-only call — replacing a page-by-page `vault_backlinks`
survey. Everything is deterministic; no embeddings or model calls.

### Deterministic audit tools (#1716)

Garden's `vault_broken_links`, `vault_frontmatter_audit`, and
`vault_find_duplicate_candidates` are read-only census tools. They replace
"read every page and notice problems" with an exact list:

- `vault_broken_links` scans agent pages, resolves each `[[link]]` with the
  same lookup maps as the backlink index (aliases and `#Section` anchors
  are stripped), and returns misses with line numbers and
  `difflib` nearest-match suggestions. The expensive suggestion pass runs
  once per distinct target in the returned `limit` slice, not per link
  instance or over the whole vault. Candidate keys are indexed by character
  trigram and the target's rarest trigrams seed a bounded comparison pool,
  so cost no longer grows linearly with vault size (#1744).
- `vault_frontmatter_audit` uses the lexical `split_frontmatter` +
  `parse_frontmatter_block` pair so malformed YAML is reported instead of
  disappearing into `{}`. It also reports missing fields, oversized pages,
  missing `> tl;dr:`, and an advisory stale-summary token-overlap hint.
- `vault_find_duplicate_candidates` reads the existing `embeddings_vec`
  table and queries each stored page vector, returning de-duplicated
  high-similarity pairs. It never calls an embedding provider and never
  merges; a page missing from the index is skipped.

All three are deterministic and bounded (`limit`), with counts kept separate
from the example lists.
### Link discovery and plans (#1715)

`vault_link_opportunities` scans agent-page bodies for exact other-page title
mentions that are not already `[[linked]]`. It strips frontmatter, blanks
fenced code blocks (preserving line numbers), resolves existing links through
the same lookup maps as the backlink index, and reports occurrence counts plus
a context line. Titles shared by multiple pages are skipped rather than
guessed. No embedding or model call is involved.

`vault_apply_link_plan` consumes the reviewed candidates as a batch. Each item
names a page, insertion text, and either `insert_in_section` (append to that
section) or `insert_after_heading` (prepend directly after it). It skips text
that is already present, returns per-item outcomes, reindexes the changed page,
and publishes `vault_changed` so the backlink index updates. `dry_run` defaults
from the garden skill config, mirroring `vault_reorganize_folders`.

### Importance recompute (#197)

`importance` frontmatter starts as an LLM's subjective guess (backfill,
dream generation). `vault_recompute_importance` — a native tool from the
`garden` skill's `tools.py` (`src/decafclaw/skills/garden/tools.py`) —
replaces that guess weekly with structural PageRank (#1713), so importance
tracks the link graph instead of drifting with every re-guess.

This sweep is scoped to `agent/` pages only (`config.vault_agent_pages_dir`),
with no human in the loop, so it never writes into the user's own
hand-written vault pages elsewhere.

`backlinks.compute_pagerank` runs over the full persisted edge set —
agent pages, journals, and user notes — with damping 0.85. The result is
cached at `workspace/pagerank.json`; `backlinks.load_pagerank` reuses it
until `backlinks.json` changes, so retrieval never recomputes the graph.
Journals are ~44% of the inbound signal, so all source types are counted.
Raw PageRank values are small (they sum to 1 across the graph); what matters
is relative order, not the absolute scale.

`compute_importance_scores(config)` in `skills/garden/tools.py` is pure and
config-driven (no `ctx`, no writes):

```
importance = clamp01(w_inbound * pagerank)
```

`ImportanceConfig` defaults are `w_retrieval=0.0`, `w_inbound=1.0`,
`w_reference=0.0`. Retrieval frequency is deliberately absent — it was
self-referential (retrieved pages scored higher, which got them retrieved
more). `w_retrieval`/`w_reference` remain as config knobs for
compatibility, and `w_reference` is reserved for a future explicit-reference
signal. Pages with zero inbound links sit at the PageRank floor; that is the
intended structural reading, not a cold-start exemption.

`tool_vault_recompute_importance(ctx, dry_run=False)` scores every agent
page and writes changed scores via `vault_update_frontmatter(overwrite=True)`.
Importance-only writes skip the embedding round trip because the score is
not part of `build_composite_text` (#1687), and a timeout or interrupt
reports how many pages were already written. `dry_run=true` reports the
planned deltas without writing. It's the weekly step in the `garden` skill's
sweep (`skills/garden/SKILL.md`) — review the reported deltas, and use
`vault_graph_report` to see whether a move came from a sink, toehold, or
isolate. Connectivity work — not a manual guess — is what raises a floor
score.

### Delete guardrails (#1717)

`vault_delete` checks `backlinks.load_index` before unlinking. If any page
links to the target, the default is to refuse and name the referring pages.
Callers that intentionally accept the breakage pass `allow_broken_links=true`;
the result then lists the pages that now contain dangling links so they can be
repaired in the same pass. When `ctx.request_confirmation is None`
(scheduled/unattended), an unset `dry_run` defaults to true and only reports
the outcome.

`vault_delete_plan` applies the same per-page rules to a batch and returns
per-item outcomes, so a mostly-good conflict cleanup still reports the one page
that was refused. It defaults `dry_run` from the garden skill config and forces
it on in unattended contexts. Legitimate sync-conflict duplicates have no
inbound links, so a conflict batch passes without per-page approvals; a page
with live inbound links is refused.

### Ownership

- Agent writes to `agent/` by default
- Agent reads everything in the vault
- Agent writes outside `agent/` only when explicitly asked
- `vault_write` logs a notice when writing outside the agent folder

### Path Safety

All vault tools validate that paths stay within the vault root. Path traversal attempts are rejected.

## Writing to user pages

Writes/deletes/renames under the agent folder (`agent/`) execute directly. Operations on pages outside `agent/` go through a three-tier gate:

1. **Static allowlist.** Folders listed in `vault.user_writable_paths` are pre-approved. Path matching is prefix-based on vault-relative paths (no globs). Example: `["creative/", "notes/"]`.
2. **Per-conversation grants.** The agent can call `vault_grant_folder(folder, reason)` to request trust for a folder. After user approval, all writes/deletes/renames under that folder skip confirmation for the rest of the conversation. Grants persist as a sidecar at `{workspace}/conversations/{conv_id}/vault_grants.json` and reset between conversations.
3. **Per-call confirmation.** Anything else triggers a confirmation request showing the operation and a content preview. Approve to proceed; deny returns an error and no change is made.

Heartbeat / scheduled / child-agent contexts can't display confirmations, so writes outside the agent folder fail with an error in those contexts — with one exception: `vault_update_frontmatter` skips this gate entirely for non-interactive callers (scheduled `dream`/`garden`), proceeding ungated by design so weekly maintenance can touch frontmatter vault-wide without a human present. Interactive callers of `vault_update_frontmatter` are still gated exactly like `vault_write`.

## Vault Gardening

The agent follows these principles (practiced during [gardening sweeps](dream-consolidation.md#vault-gardening-garden) and defined in the vault's authored `AGENTS.md`):

- **Search before create** — always search for existing pages before making new ones
- **Revise and rewrite** — restructure pages as understanding evolves, don't just append
- **Link liberally** — `[[Page Name]]` connects knowledge
- **Include sources** — `## Sources` section at the bottom of each page, mirrored in the `sources:` frontmatter list (additive provenance refs garden's drift-check pass reads)
- **Entity pages** — dedicated pages for people, projects, recurring topics
- **Merge related content** — consolidate scattered info into one page
- **Split when large** — break big pages into sub-pages with a summary parent
- **Update over duplicate** — edit existing pages rather than creating new ones

## System Prompt & Instruction Division

Vault instructions follow a three-tier architecture to avoid prompt bloat and instruction drift (#1050):

- **`AGENT.md` (Agent Role)**: Minimal high-level overview establishing the vault as persistent memory under `agent/`, general search posture before saying "I don't know", that vault pages are not executable skills, and that journal entries about mistakes happen post-turn.
- **`vault` skill (`skills/vault/SKILL.md`)**: Specific tool contracts and workflows (`vault_read`, `vault_write`, `vault_delete`, `vault_rename`, `vault_update_frontmatter`, `vault_grant_folder`, section editing tools, folder arguments, and when to consult vs update).
- **Vault Guide (`<vault_guide>`)**: Authored `AGENTS.md` at the vault root defining user-specific vault conventions, folder structure, habits, and permissions.

## Journal vs Pages

- **Journal entries** (`vault_journal_append`) are timestamped observations — append-only daily files
- **Pages** (`vault_write`) are curated knowledge — revised and restructured over time
- The [dream](dream-consolidation.md) process periodically reviews journal entries and distills insights into pages
- Journal tags passed to `vault_journal_append` are written twice: the existing `- **tags:** rust, async` bullet (back-compat with #306's `read_recent_journal_entries`, which parses entries on the `## YYYY-MM-DD HH:MM` header and is unaffected by the extra body line) and an inline `#rust #async` line in the body, mirrored into the text used for embedding. A tag containing whitespace is skipped from the inline line (Obsidian-style `#tags` can't contain spaces) but still appears in the bullet. No tags → no inline line, bullet stays `untagged`.

## Chat Context Integration

Users can share vault pages directly into conversation context:

- **Open page in UI**: When a page is open in the web UI side panel, its content is automatically injected as context.
- **@[[PageName]] mentions**: Reference pages in message text using `@[[PageName]]` or `@[[folder/PageName]]` syntax. Works across all channels.
- **Vault guide (`AGENTS.md`)**: A guide file at the vault root (default `AGENTS.md`) is auto-injected into every interactive turn as an always-loaded `system` section — before any tool decisions. Use it for vault-layout and protocol rules the agent must always follow. See [Vault guide](context-composer.md#vault-guide) in the context-composer docs for configuration and skip conditions.
- **Standing models (`memory.standing_models`)**: Vault pages designated as pre-compiled ground truth (fleet topology, conventions, operator preferences) are injected as ambient `system` context on every interactive turn — no retrieval, no latency. Only each page's L1 abstract (`> tl;dr:`) is injected, within a ~400-token total budget; full bodies stay one `vault_read` away. See [Ambient standing models](context-composer.md#ambient-standing-models) in the context-composer docs.

Each page is injected **once per conversation**. If a referenced page doesn't exist, the agent sees an error note.

## Semantic Search

Vault content is indexed in the embeddings database with per-type source types and boost weights:

| Source type | Content | Boost |
|-------------|---------|-------|
| `page` | Agent curated pages | 1.3x |
| `user` | User's Obsidian pages | 1.2x |
| `journal` | Agent journal entries | 1.0x |

Source types are the `VaultSourceType` enum in `skills/vault/tools.py`:
`journal`, `page`, or `user`. `_source_type_for_path` derives a member from
the file's location (under agent/journal/ → `journal`, elsewhere under
agent/ → `page`, outside agent/ → `user`). Wire values are unchanged
(string-valued enum).

- Pages are indexed incrementally when written via `vault_write` or `vault_journal_append`
- `make reindex` rebuilds the full index (`--vault`, `--journal` flags for subsets)
- `--concurrency N` controls parallel embedding API calls (default 4)
- Reindex includes 429 retry with exponential backoff

The Vault tab's search box (#2021) queries `GET /api/vault/search?q=&limit=&source_type=`.
It runs the same dense + FTS reciprocal-rank-fusion retrieval as agent context
(`search_vault_content` in `memory_context.py`), applies the configured
similarity floor to the dense branch, and returns `{results, complete}` with
`{title, path, source_type, snippet, score}` rows. A blank query returns
nothing; `limit` is capped at 50 and `complete` is false when more hits exist.
Unlike the Files tab, vault search is full-content search because vault pages
are indexed.

## Retrieval telemetry (#197)

A fail-open EventBus subscriber records which retrieval candidates were
considered each interactive turn and which survived to injection —
measurement foundation for the self-improving vault arc (importance
formula, dream/garden tuning, and so on down the line). See
[Retrieval telemetry](context-composer.md#retrieval-telemetry-197) in the
context-composer docs for the event shape and `make retrieval-report`.

## Migration

For existing installations with `workspace/wiki/` and `workspace/memories/`:

```bash
make migrate-vault      # move files to vault structure
make reindex            # rebuild embeddings index
```

The migration script moves `workspace/wiki/**` → `agent/pages/` and `workspace/memories/**` → `agent/journal/`.

---
name: garden
description: Vault gardening sweep — merge, link, split, and tidy agent pages
effort: strong
required-skills:
  - vault
user-invocable: true
context: inline
---

# Vault Gardening Sweep

Perform a holistic maintenance pass over your agent pages in the vault. This is about structural quality, not adding new information. Only read and write within `agent/`.

## Step 1: Survey

1. Use `vault_list` with `folder=agent/pages` to get all your pages.
2. Read through pages, noting structural issues.

## Step 2: Merge Overlapping Pages

- Call `vault_find_duplicate_candidates` to get high-similarity page pairs from the existing embedding index; it never re-embeds or merges.
- Review each candidate pair. Similar vectors are a hint, not a verdict — a shared topic is not always a duplicate.
- If two pages are about the same thing, consolidate into one well-organized page.
- Redirect the merged page's content and update any `[[wiki-links]]` that pointed to it.

## Step 2.5: Reorganize Clusters into Folders

- Use `vault_reorganize_folders` to detect clusters of 3+ related agent pages and move them into dedicated subdirectories.
- The tool automatically updates `[[wiki-links]]` pointing to the moved pages.
- Review the proposed or executed moves. (If dry_run is true, the tool will just report proposed moves without executing them.)

## Step 3: Fix Broken Links

- Call `vault_broken_links` to get unresolved `[[wiki-links]]` with line numbers and nearest-match suggestions.
- Review each entry; suggestions can be a moved page or just a similar title.
- For each broken link, decide:
  - Create a stub page if the topic deserves one
  - Remove the link if it's not useful
  - Fix a typo in the link if the target exists under a different name

## Step 4: Add Missing Connections

- Call `vault_graph_report` (sections `["totals", "sinks", "toeholds", "pages"]`) to see where the graph is thin in one pass.
- Sinks (high outbound, negligible inbound) need links *to* them; toeholds (high inbound, negligible outbound) need outward links. Isolates and weak fragments need both.
- Call `vault_link_opportunities` to get exact unlinked title mentions with occurrence counts and context. Frontmatter, code fences, and existing `[[...]]` links are already excluded.
- Review the candidates. A passing mention is not automatically a link worth making; read the context and choose.
- Build a plan and call `vault_apply_link_plan`. Run its default dry-run first, review the proposed text, then execute with `dry_run=false`. It is idempotent and reports per-item failures.
- Use `vault_backlinks` only when you need the specific linkers of one page after a change.

## Step 5: Update tl;dr Summaries

- Use `vault_frontmatter_audit`'s `missing_tldr` category to find pages longer than ~20 lines without a `> tl;dr:` summary.
- Add one if missing, update if the page content has changed significantly.

## Step 6: Split Oversized Pages

- Use `vault_frontmatter_audit`'s `oversized` category to find pages over ~100 lines.
- If a page has grown very long, consider splitting into sub-pages.
- Create a summary parent page that links to the sub-pages.
- Move detailed sections into their own pages.

## Step 7: Review Orphan Pages

- Call `vault_graph_report` with sections `["isolates", "components"]` to get every page with no incoming links, grouped by component size.
- For each orphan, find related pages and add links to it.
- If a page is truly disconnected and has little value, build an explicit deletion plan with `vault_delete_plan` in its default dry-run mode, review the proposed set, then execute with `dry_run=false`.
- `vault_delete_plan` refuses any page that still has inbound links unless you pass `allow_broken_links=true`; when you do, it reports the pages left with dangling links so you can repair them in the same pass.

## Step 8: Recompute Importance Scores

- Call `vault_recompute_importance` to refresh every agent page's `importance` frontmatter from structural PageRank over the backlink graph — not retrieval frequency, not a fresh guess. Scoped to `agent/` pages only, in keeping with this skill's charter — it never touches the user's own vault pages.
- Pages with zero inbound links get the PageRank floor. That is expected; use `vault_graph_report` to see whether the page is an isolate, sink, or toehold, and fix connectivity in Steps 4 and 7 rather than hand-editing importance.
- Review the reported deltas for outliers: a page that jumped or dropped sharply is worth a second look, since it usually means the link graph shifted, not that the page itself changed.
- Call `vault_frontmatter_audit` to catch malformed YAML, missing `summary`/`keywords`/`tags`/`importance`, oversized pages, and pages missing `> tl;dr:`. Its stale-summary overlap hint is advisory only — review the page before rewriting it.
- Flag pages that are both orphaned (zero inbound links in `vault_graph_report`) and rarely retrieved (low importance after recompute) — these are strong split/merge/delete candidates for a future pass, not something to act on unilaterally.
- Also flag weakly-linked pages (one or two thin connections) as candidates for Step 4's "add missing connections" work next time around.

## Step 9: Drift-Check Pages Against Sources

Synthesized pages can drift from the material that produced them — smoothing over contradictions or omitting things that appeared since the page was last consolidated. Pages remember their material: the `sources:` frontmatter lists journal dates (`journal:YYYY-MM-DD`), conversation ids (`conv:<id>`), vault pages (`vault:[[Page]]`), and source URLs.

- Call `vault_drift_check` to sample a few pages that declare sources, preferring ones never validated (`last_validated`) or validated longest ago. The tool resolves each ref and stamps `last_validated`; it does not judge content.
- For each sampled page, `vault_read` the page and each source the tool reports as `resolved` (the tool gives you a path per ref).
- Ask of each page, against its sources: **does the page contradict the sources, or omit material from them that would change the page's claims?** Not "does the page contain everything" — dream's lossy compression is deliberate. A journal entry "tried X today, didn't work" distilled to "X is unreliable for our case" is not drift.
- If a page drifts, do not rewrite it. Call `send_notification` (category `vault-drift`, priority `normal`) naming the page, the contradicting or omitted material, and the source refs involved, so a human can review. One notification per drifted page, kept short.
- Refs the tool reports as `missing` (journal file gone, page deleted, conversation archived away) or `unresolved` are stale provenance: mention them in your finishing summary. `remote` URL refs cannot be checked offline; skip them.
- If no page declares sources, that is expected while coverage grows organically — say so and move on.

## Step 10: Backfill Missing Frontmatter

Writing tools do not generate frontmatter — `vault_write` persists exactly what the caller passes, so any page written by a skill or agent that skipped metadata lands without it. Nothing else repairs that, so it accumulates:

- Use `vault_frontmatter_audit`'s `missing` counts to see the backlog, then work a bounded batch this run (aim for ~10–20 pages, not the whole backlog at once).
- Prefer pages in the `missing.tags` and `missing.summary` lists that are also connected to the graph — a sparse metadata record on a well-linked page costs more than on an orphan.
- For each page: `vault_read` it, then `vault_update_frontmatter` with `summary`, `keywords`, `tags`, and `importance`. Do not rewrite the body to add metadata — the frontmatter tool merges fields without touching content.
- Treat `importance` as structural: it is recomputed from PageRank in Step 8, so a hand-set value is only a placeholder until the next recompute. Do not agonize over it.
- Never guess a summary from the title alone — read enough of the page to characterize what it actually covers.
- Leave pages alone whose body you cannot characterize confidently. A wrong summary is worse than a missing one, since retrieval will surface it as authoritative.

## Finishing Up

End with a short narrative summary of what you tidied: pages merged, links fixed, summaries added, pages drift-checked (and any drift notifications sent), and **pages deleted with explicit counts** (including any deletion refused by the inbound-link guard and why). If the vault was already in good shape and nothing needed attention, begin your summary with `HEARTBEAT_OK` on its own line followed by a brief quiet-cycle note — the leading marker lets the scheduler log a tidy line, and the narrative keeps the archive readable for the newsletter.

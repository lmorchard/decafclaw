---
name: dream
description: Review recent journal entries and conversations, distill insights into vault pages
effort: strong
required-skills:
  - vault
user-invocable: true
context: inline
---

# Memory Consolidation

Review recent journal entries and conversations, then distill insights into curated pages in your vault. Only read and write within `agent/`. Work through these phases:

## Phase 1: Orient

1. Call `dream_recent_runs` to review what memory consolidation runs happened in the last 7 days, including the narrative summaries and vault pages touched. Note what has been consolidated recently. **Do not redo topics or rewrite pages touched in the last 7 days unless fresh journal entries provide new source material.**
2. Use `current_time` to note the current date and time.
3. Call `vault_retract` with `list=true` to review the active retraction records — claims the user has withdrawn ("forget"). **Never re-consolidate a retracted claim**, even when older journal or conversation hits still assert it; when source material explicitly retracts a previously consolidated fact, record it with `vault_retract` (pass `superseded_by` when the fact was replaced rather than withdrawn) instead of rewriting pages to reassert the old claim.
4. Use `vault_list` with `folder=agent/pages` to see what pages exist in your knowledge base.
5. For longer pages, read the tl;dr summaries to understand the current state of knowledge.
6. Note what topics are already well-covered vs sparse.

## Phase 2: Gather

1. Use `vault_search` with `source_type=journal` and `days=1` to get recent journal entries.
2. Use `vault_search` with broader queries related to active page topics — look for entries that should be integrated.
3. Use `conversation_search` with `days=7` (or narrower) to scan recent conversations for content not yet captured in journal entries. Avoid unbounded queries into old history. Look for:
   - Corrections or updates to known facts
   - New preferences, opinions, or decisions
   - Project context and status changes
   - Recurring themes across conversations
   - Insights that were overlooked in the moment
4. For anything worth preserving from conversations, create journal entries via `vault_journal_append` before distilling into pages.
5. Make a mental list of findings worth integrating into pages, skipping topics already covered by recent runs.

## Phase 3: Consolidate

For each finding from the gather phase:

1. Use `vault_search` to find existing pages about the topic.
2. If a relevant page exists:
   - `vault_read` the page
   - Revise the page with new information — rewrite and restructure, don't just append
   - Update the `## Sources` section with where the new information came from
   - `vault_write` the updated page, passing `sources=[...]` with the journal dates (`journal:YYYY-MM-DD`) and conversation ids (`conv:<id>`) the new material came from — the list appends to any refs the page already carries, so re-running dream accumulates provenance instead of replacing it
3. If no relevant page exists:
   - Create a new page in `agent/pages/` with a descriptive, cross-platform safe title (never use `:`, `?`, `*`, `"`, `<`, `>`, `|`; replace colons with ` - ` to prevent Android/Windows sync failures)
   - Use `[[wiki-links]]` to connect to related pages
   - Include a `## Sources` section
   - `vault_write` the new page, passing `sources=[...]` with the journal dates (and conversation ids) it was distilled from, so the provenance is machine-readable and garden can drift-check the page later
4. Convert any relative dates ("yesterday", "last week") to absolute dates.
5. For pages that have grown longer than ~20 lines, add or update a `> tl;dr:` summary blockquote after the title.
6. After `vault_write`, call `vault_update_frontmatter(page, fields, overwrite=False)` on the same page to fill in metadata:
   - `summary` — one sentence describing what the page covers.
   - `keywords` — a short list of terms someone would search for.
   - `tags` — a short list of topical tags.
   - `importance` — a float 0–1. Score higher for pages that consolidate many journal entries or sit central to the wiki-link graph; score lower for a page capturing a single passing note.
   - `overwrite=False` respects fields a human already set by hand — never clobber manually-curated frontmatter, even though the tool already enforces this. The one exception is `sources`, which is append-only by design: new refs union into the existing list, never replace it.

## Phase 4: Prune

1. Check for contradictions between new information and existing page content.
2. Resolve contradictions in favor of newer, more authoritative information — but never in favor of resurrecting a retracted claim: before resolving any contradiction, check the active retraction records (`vault_retract` with `list=true`), and skip older source material that asserts a claim listed there instead of consolidating it into a page.
3. Note corrections in the Sources section (e.g. "Updated 2026-03-23: corrected per conversation").
4. Check for `[[wiki-links]]` that could be added between pages you've touched.

## Standing Models (ambient ground truth)

Some vault pages are designated *standing models* — pre-compiled mental models injected into every interactive conversation without retrieval (configured via `memory.standing_models`; conventionally kept under `agent/pages/standing/`). They carry settled world facts: fleet topology (which service runs on which VM), core conventions (option precedence, commit standards, backup policies), and operator preferences (active projects, notification channels). Treat them as first-class consolidation targets:

1. When a finding updates settled world state that a standing page covers, update that page with `vault_write` — in addition to, or instead of, creating a new topic page. Standing pages are the only vault content injected without retrieval, so a stale fact there silently poisons every session.
2. Keep each page's `> tl;dr:` abstract dense: key-value facts plus explicit `[[wiki-links]]` to deeper L2 pages. The abstract is injected verbatim on every turn within a ~400-token budget total across all standing pages — full conventions or port maps belong in the L2 body, not the abstract.
3. When you verify or update a standing page, set a `last_verified` frontmatter field to today's date (via `vault_update_frontmatter`, like the other metadata in Phase 3). If a standing page's `last_verified` is missing or older than 30 days, re-verify its facts against journal and conversation evidence before leaving it ambient — correct what no longer holds and note the correction in the page's `## Sources` section.
4. Do not mirror `USER.md` / `CUSTOM.md` content into standing pages: those carry identity and hard guardrails (admin-maintained), while standing pages carry mutable world/fleet state. When a fact belongs to both, the standing page should link to it rather than duplicate it, so the two never drift.

## Finishing Up

End with a short narrative summary: what you consolidated this cycle and any new pages created. If the journal was quiet and nothing new came up, begin your summary with `HEARTBEAT_OK` on its own line followed by a brief quiet-cycle note — the leading marker lets the scheduler log a tidy line, and the narrative keeps the archive readable for the newsletter.

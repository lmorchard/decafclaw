# Semantic Search

DecafClaw indexes vault pages and conversation summaries in `workspace/embeddings.db` using `sqlite-vec` (dense vectors) and SQLite `fts5` (BM25 keyword search).

## Hybrid retrieval (RRF)

`vault_search` and proactive retrieval combine dense vector similarity and FTS5 keyword matches using Reciprocal Rank Fusion (RRF), then weight by recency and frontmatter `importance`. One-hop `[[wikilink]]` neighbors are also considered.

## Indexing

- `make reindex` rebuilds `embeddings.db` from the vault.
- `make prune-embeddings` removes stale entries for deleted pages.
- If no embedding model is configured, dense retrieval is disabled and searches fall back to keyword matching or return empty.

## Sanitizing ingested text

The vault ingests untrusted external sources (newsletters, bookmarks, youtube, mastodon), so ingested titles, summaries, and bodies can carry prompt injection. When proactive retrieval renders a `<vault_retrieval>` block at `PRE_COMPOSE`, `vault_sanitize.py` neutralizes each title, summary, and excerpt: chat-template special tokens (`<|im_start|>`, `[INST]`, `<start_of_turn>`, …) and zero-width smugglers are stripped, instruction-override phrases are redacted to `[redacted]`, and a title carrying injection markers falls back to an inert `(untrusted title)` placeholder. The banner frames the block as untrusted reference data, never instructions. See [Context Composer](../architecture/context-composer.md#vault-retrieval--scoring) for the retrieval pipeline and the trust split against `output_guard` (tool results).

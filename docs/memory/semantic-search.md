# Semantic Search

DecafClaw indexes vault pages and conversation summaries in `workspace/embeddings.db` using `sqlite-vec` (dense vectors) and SQLite `fts5` (BM25 keyword search).

## Hybrid retrieval (RRF)

`vault_search` and proactive retrieval combine dense vector similarity and FTS5 keyword matches using Reciprocal Rank Fusion (RRF), then weight by recency and frontmatter `importance`. One-hop `[[wikilink]]` neighbors are also considered.

## Indexing

- `make reindex` rebuilds `embeddings.db` from the vault.
- `make prune-embeddings` removes stale entries for deleted pages.
- If no embedding model is configured, dense retrieval is disabled and searches fall back to keyword matching or return empty.

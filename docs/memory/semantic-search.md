# Semantic Search

Embedding-based and hybrid lexical search across vault pages, journal entries, and conversations.

## How it works & storage

Text is embedded via local ONNX (`embedding.provider = "fastembed"`) or an embedding API (default `text-embedding-004` via named provider or `llm` fallback) and stored in `data/{agent_id}/workspace/embeddings.db`:
- `memory_embeddings` — text metadata (`file_path`, `source_type`, `created_at`)
- `embeddings_vec` (`vec0`) — SIMD cosine-distance vectors
- `fts_pages` (`fts5`) — Porter-stemmed lexical index (`file_path`, `title`, `summary`, `body`)
- `metadata` — tracks model and dimensions (warns and blocks mixed-dimension queries until reindexed)

| Source | Content | Boost | Indexed when |
|---|---|---|---|
| `page` | Agent vault pages | 1.3× | `vault_write`, `make reindex` |
| `user` | User's Obsidian pages | 1.2× | `make reindex` |
| `journal` | Agent journal entries | 1.0× | `vault_journal_append`, `make reindex` |
| `conversation` | Conversation messages | 1.0× | Conversation turns (legacy search) |

## Hybrid retrieval (FTS5 + dense)

Proactive retrieval (`retrieve_memory_context`) runs both branches and fuses rankings with Reciprocal Rank Fusion (`vault_retrieval.hybrid_enabled: true`, `rrf_k: 60`, `vector_weight: 1.0`, `fts_weight: 1.0`, `hybrid_candidates: 20`):
- **Dense:** cosine search in `embeddings_vec` filtered by `vault_retrieval.similarity_threshold` (0.3).
- **Lexical:** FTS5 BM25 over `fts_pages` (tokens joined with `OR` so punctuation never fails syntax).
- Normalized RRF scores (`0.5–1.0`) preserve fused order; `importance` and `recency` break ties.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `EMBEDDING_PROVIDER` | `""` | `fastembed` (local ONNX) or named `providers` entry; empty uses `llm` fallback |
| `EMBEDDING_MODEL` | `text-embedding-004` | API model or fastembed model (e.g. `BAAI/bge-small-en-v1.5`) |
| `EMBEDDING_URL` / `EMBEDDING_API_KEY` | (from `llm`) | Embedding API endpoint and key |
| `EMBEDDING_DIMENSIONS` | `768` | Vector dimensions for API models (derived automatically for fastembed) |
| `MEMORY_SEARCH_STRATEGY` | `substring` | `substring` or `semantic` for `vault_search` |

## Local embeddings (FastEmbed)

```json
{
  "embedding": {
    "provider": "fastembed",
    "model": "BAAI/bge-small-en-v1.5",
    "search_strategy": "semantic"
  }
}
```

- Derives dimensions from model metadata (384 for `BAAI/bge-small-en-v1.5`); first use downloads weights (~67 MB) from Hugging Face.
- Fails explicitly without falling back to cloud endpoints. Reindexes in batches of 32.
- Run `make reindex` when switching embedding models/dimensions.

## Tools & CLI

Agent tools: `vault_search` (semantic or substring) and `conversation_search` (stemmed word overlap + substring over archives).

CLI:
```bash
make reindex                  # Rebuild embeddings (--vault, --journal, --concurrency N via decafclaw-reindex)
make prune-embeddings         # Drop rows for missing vault files and legacy conversation/memory types
decafclaw-search "query"      # CLI search (--type page|journal|user|conversation|all, --top-k N)
```

## Related

- [Vault](vault.md)
- [Context Composer](../architecture/context-composer.md#vault-retrieval--scoring)

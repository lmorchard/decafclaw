---
name: web_research
description: >-
  Search the web with pluggable backends (self-hosted SearXNG, Brave Search,
  or Exa). The web_search tool fans multiple query variants out concurrently,
  merges results with Reciprocal Rank Fusion, and caps results per domain for
  source diversity. Use for fact-finding, current events, documentation
  lookups, and research queries that need ranked web results with URLs and
  snippets. Triggers on: 'search for', 'look up', 'find sources', 'what are
  people saying about', 'recent news on', or any question needing fresh web
  results. Pair with web_fetch or the tabstack tools to read specific URLs.
summary: Pluggable web search (SearXNG, Brave, Exa) with RRF merging
---

# Web Research — Pluggable Search

`web_search` runs queries against whichever search backend is configured,
merges the per-query result lists with Reciprocal Rank Fusion, and caps
results per domain so no single source dominates.

## How it works

- **Fan-out**: every query in `queries` runs concurrently against the
  provider, each with per-query retries on transient errors (5xx, 429,
  timeouts).
- **RRF merging**: a result's score is `Σ 1/(60 + rank)` across the query
  lists it appears in, so results corroborated by multiple query phrasings
  rank highest.
- **Domain diversity**: at most `max_per_domain` results per host survive.
- **Fallback**: providers are tried in configured order; a provider that
  fails every query hands off to the next one.

## Backends

| Backend | Configure with | Notes |
| --- | --- | --- |
| SearXNG | `SEARXNG_URL` | Self-hosted JSON API. Set `SEARXNG_ENGINES` to pin vertical engines (github, hackernews, arxiv, mdn); `categories` is omitted automatically when engines are set. Domain filters apply client-side. |
| Brave Search | `BRAVE_SEARCH_API_KEY` | Web search with `text_decorations=false` and `operators_fallback=true`; `search_type: news` routes to the news endpoint with `freshness`; `search_depth: deep` fetches pre-extracted passages from the LLM context endpoint (tunables: `brave_context_max_tokens`, `brave_context_threshold_mode`). Domain allow/block filters use inline goggles. |
| Exa | `EXA_API_KEY` | Tiered retrieval: `lite` / `auto` / `deep`. `deep` adds inline text content (`exa_text_max_characters`, `exa_text_verbosity`, `exa_text_exclude_sections`). Freshness via `contents.maxAgeHours` (avoided on `lite`, which returns HTTP 400) or published-date ranges. |

All three can be configured at once; `primary_provider` plus
`fallback_providers` (in `config.skills.web_research`) control the order.
Configured providers not listed are auto-appended.

## Tool parameters

- `queries` (required): one or more query variants (max 8).
- `include_domains` / `exclude_domains`: domain allow/block filters.
- `time_range`: `day` / `week` / `month` / `year`, or
  `YYYY-MM-DD..YYYY-MM-DD`.
- `search_depth`: `lite` (fastest), `balanced` (default), `deep` (inline
  passages where supported).
- `search_type`: `web` (default) or `news`.
- `max_results`: cap the final result count.

## Configuration

Set any combination of `SEARXNG_URL`, `BRAVE_SEARCH_API_KEY`, and
`EXA_API_KEY` (env vars or `config.skills.web_research` in
`data/{agent_id}/config.json`). Other knobs: `max_per_domain` (default 3),
`max_results` (default 10), `request_timeout_sec`, `max_retries`,
`retry_backoff_sec`, `primary_provider`, `fallback_providers`.
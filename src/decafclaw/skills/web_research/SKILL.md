---
name: web_research
description: >-
  Web research toolkit. Search the web with pluggable backends (self-hosted
  SearXNG, Brave Search, or Exa): web_search fans multiple query variants out
  concurrently, merges results with Reciprocal Rank Fusion, and caps results
  per domain for source diversity. Read a specific web page or PDF as clean
  Markdown (web_extract_markdown), pull schema-constrained JSON from it
  (web_extract_json), or transform its content into custom JSON with
  instructions (web_generate). No API key is required for the direct fetch
  tier; Exa and a remote-browser endpoint are optional fallbacks. Triggers on:
  'search for', 'look up', 'find sources', 'what are people saying about',
  'recent news on', 'read this page', 'summarize this article', 'read this
  PDF', 'extract data from this URL', 'turn this page into JSON', 'follow the
  links on this page'.
summary: Pluggable web search (SearXNG, Brave, Exa) plus local-first page/PDF reading and JSON extraction
---

# Web Research — pluggable search and local-first page reading

`web_search` runs queries against whichever search backend is configured,
merges the per-query result lists with Reciprocal Rank Fusion, and caps
results per domain so no single source dominates. The extract/generate tools
read a specific web page or PDF, pull structured data out of it, or reshape
its content — without a hosted browsing API. For multi-step browser
automation (clicking, forms, logins) use the tabstack skill's
`tabstack_automate` instead.

## Search

### How it works

- **Fan-out**: every query in `queries` runs concurrently against the
  provider, each with per-query retries on transient errors (5xx, 429,
  timeouts).
- **RRF merging**: a result's score is `Σ 1/(60 + rank)` across the query
  lists it appears in, so results corroborated by multiple query phrasings
  rank highest.
- **Domain diversity**: at most `max_per_domain` results per host survive.
- **Fallback**: providers are tried in configured order; a provider that
  fails every query hands off to the next one.

### Backends

| Backend | Configure with | Notes |
| --- | --- | --- |
| SearXNG | `SEARXNG_URL` | Self-hosted JSON API. Set `SEARXNG_ENGINES` to pin vertical engines (github, hackernews, arxiv, mdn); `categories` is omitted automatically when engines are set. Domain filters apply client-side. |
| Brave Search | `BRAVE_SEARCH_API_KEY` | Web search with `text_decorations=false` and `operators_fallback=true`; `search_type: news` routes to the news endpoint with `freshness`; `search_depth: deep` fetches pre-extracted passages from the LLM context endpoint (tunables: `brave_context_max_tokens`, `brave_context_threshold_mode`). Domain allow/block filters use inline goggles. |
| Exa | `EXA_API_KEY` | Tiered retrieval: `lite` / `auto` / `deep`. `deep` adds inline text content (`exa_text_max_characters`, `exa_text_verbosity`, `exa_text_exclude_sections`). Freshness via `contents.maxAgeHours` (avoided on `lite`, which returns HTTP 400) or published-date ranges. |

All three can be configured at once; `primary_provider` plus
`fallback_providers` (in `config.skills.web_research`) control the order.
Configured providers not listed are auto-appended.

### `web_search` parameters

- `queries` (required): one or more query variants (max 8).
- `include_domains` / `exclude_domains`: domain allow/block filters.
- `time_range`: `day` / `week` / `month` / `year`, or
  `YYYY-MM-DD..YYYY-MM-DD`.
- `search_depth`: `lite` (fastest), `balanced` (default), `deep` (inline
  passages where supported).
- `search_type`: `web` (default) or `news`.
- `max_results`: cap the final result count.

## Page and PDF reading

### 1. `web_extract_markdown(url, use_browser=False)`

Returns the page as clean Markdown. The structured `data` payload carries:

- `title` — the page title
- `links` — normalized outgoing links (`url`, `anchor_text`, `context`),
  ready to follow for multi-hop research without re-fetching or re-parsing
- `source` — which fetch tier produced the content (`direct`, `exa`,
  `browser`)

PDFs are detected by content type or `%PDF` magic and extracted as plain
text. Pass `use_browser=true` to prefer the configured remote-browser
endpoint on JS-heavy sites.

### 2. `web_extract_json(url, json_schema)`

Reads the page, runs DecafClaw's LLM layer over the Markdown with your JSON
Schema in the prompt, validates the output against the schema, and renders
it inline as a collapsible JSON tree (`json_view` widget). Best for prices,
product details, tables, invoices, and lists.

### 3. `web_generate(url, json_schema, instructions)`

Like `web_extract_json`, but applies natural-language `instructions` to
*transform* the content (summarize, categorize, sentiment, reformat) into
the schema's shape instead of pulling existing fields.

### Fetch tiers

1. **Direct** — async HTTP with timeout, redirect handling, and a byte cap.
2. **Exa `/contents`** — used when `EXA_API_KEY` is set and the direct fetch
   comes back empty or as a JS-shell/bot interstitial. Per-URL `statuses[]`
   errors are surfaced, not swallowed. Config: `WEB_RESEARCH_EXA_API_URL`,
   `WEB_RESEARCH_EXA_MAX_AGE_HOURS`, `WEB_RESEARCH_EXA_LIVECRAWL_TIMEOUT_SEC`,
   `WEB_RESEARCH_EXA_INCLUDE_LINKS`, `WEB_RESEARCH_EXA_SUBPAGES`,
   `WEB_RESEARCH_EXA_SUBPAGE_TARGET`.
3. **Remote browser** — a configurable external CDP / WebDriver BiDi /
   extraction endpoint (`WEB_RESEARCH_BROWSER_URL`) that keeps browser
   execution off this host. The endpoint receives `POST {"url": ...}` and
   may answer with raw HTML or JSON carrying the page under `markdown`,
   `text`, `html`, `content`, or `body`.

If every configured tier fails, the tool reports each tier's failure reason
in one `[error: ...]` result.

## Configuration

All fields are optional; the skill works with no configuration. Set any
combination of `SEARXNG_URL`, `BRAVE_SEARCH_API_KEY`, and `EXA_API_KEY` (env
vars or `config.skills.web_research` in `data/{agent_id}/config.json`).
Other knobs: `max_per_domain` (default 3), `max_results` (default 10),
`request_timeout_sec`, `max_retries`, `retry_backoff_sec`,
`primary_provider`, `fallback_providers`.

| Field | Env alias | Default |
| --- | --- | --- |
| `searxng_url` | `SEARXNG_URL` | (none — backend skipped) |
| `searxng_engines` | `SEARXNG_ENGINES` | (none) |
| `searxng_categories` | `SEARXNG_CATEGORIES` | (none) |
| `brave_search_api_key` | `BRAVE_SEARCH_API_KEY` | (none — backend skipped) |
| `exa_api_key` | `EXA_API_KEY` | (none — tier/backend skipped) |
| `exa_api_url` | `WEB_RESEARCH_EXA_API_URL` | `https://api.exa.ai` |
| `exa_max_age_hours` | `WEB_RESEARCH_EXA_MAX_AGE_HOURS` | `24` |
| `exa_livecrawl_timeout_sec` | `WEB_RESEARCH_EXA_LIVECRAWL_TIMEOUT_SEC` | `20` |
| `exa_include_links` | `WEB_RESEARCH_EXA_INCLUDE_LINKS` | `true` |
| `exa_subpages` | `WEB_RESEARCH_EXA_SUBPAGES` | `0` |
| `exa_subpage_target` | `WEB_RESEARCH_EXA_SUBPAGE_TARGET` | (none) |
| `browser_endpoint_url` | `WEB_RESEARCH_BROWSER_URL` | (none — tier skipped) |
| `model_name` | `WEB_RESEARCH_MODEL` | (agent default model) |
| `fetch_timeout_sec` | `WEB_RESEARCH_FETCH_TIMEOUT_SEC` | `30` |
| `max_bytes` | `WEB_RESEARCH_MAX_BYTES` | `5000000` |
| `max_per_domain` | — | `3` |
| `max_results` | — | `10` |
| `request_timeout_sec` | — | `30` |
| `max_retries` | — | `2` |
| `retry_backoff_sec` | — | `0.5` |
| `primary_provider` | — | (auto: first configured) |
| `fallback_providers` | — | (auto: remaining configured) |

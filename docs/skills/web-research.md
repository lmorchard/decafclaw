# Web Research — Pluggable Search

The bundled `web_research` skill exposes a `web_search` tool backed by
pluggable search providers: self-hosted [SearXNG](https://docs.searxng.org/),
[Brave Search](https://brave.com/search/api/), and/or
[Exa](https://docs.exa.ai/). Part of the native web research epic (#2616).

## How it works

- **Fan-out**: every query in `queries` runs concurrently against the
  provider, each with per-query retries on transient errors (5xx, 429,
  network/timeout errors).
- **RRF merging**: per-query result lists are fused with Reciprocal Rank
  Fusion — a result's score is `Σ 1/(60 + rank)` over the lists it appears
  in, so results corroborated by multiple query phrasings rank highest.
- **Domain diversity**: at most `max_per_domain` results per host survive.
- **Fallback**: providers are tried in configured order; a provider that
  fails every query hands off to the next configured one.

## Backends

| Backend | Configure with | Notes |
|---|---|---|
| SearXNG | `SEARXNG_URL` | Self-hosted JSON API (`/search?format=json`). Set `SEARXNG_ENGINES` to pin vertical engines (github, hackernews, arxiv, mdn); `categories` is omitted automatically when engines are set. Domain filters apply client-side. |
| Brave Search | `BRAVE_SEARCH_API_KEY` | Web search sends `text_decorations=false` and `operators_fallback=true`; `search_type: news` routes to `/res/v1/news/search` with `freshness` (`pd`/`pw`/`pm`/`py` or a date range); `search_depth: deep` fetches pre-extracted passages from `/res/v1/llm/context` (tunables: `brave_context_max_tokens`, `brave_context_threshold_mode`). Domain allow/block filters use inline goggles with real newline rule separators. |
| Exa | `EXA_API_KEY` | `POST /search` with retrieval tiers `lite` / `auto` / `deep`. `deep` adds inline text content (`exa_text_max_characters`, `exa_text_verbosity`, `exa_text_exclude_sections`); snippets come from `contents.highlights`. Freshness uses `contents.maxAgeHours` — avoided on the `lite` tier, which returns HTTP 400 for it — or published-date ranges (`YYYY-MM-DD..YYYY-MM-DD`). |

All three can be configured at once. `primary_provider` plus
`fallback_providers` control the order; configured providers missing from
that order are auto-appended.

## Tool parameters

| Parameter | Type | Purpose |
|---|---|---|
| `queries` | list[str] (required) | Query variants (max 8); they run concurrently and fuse via RRF. |
| `include_domains` / `exclude_domains` | list[str] | Domain allow/block filters. |
| `time_range` | str | `day` / `week` / `month` / `year`, or `YYYY-MM-DD..YYYY-MM-DD`. |
| `search_depth` | str | `lite` (fastest), `balanced` (default), `deep` (inline passages where supported). |
| `search_type` | str | `web` (default) or `news`. |
| `max_results` | int | Cap on the final result count. |

## Configuration

Set any combination of `SEARXNG_URL`, `BRAVE_SEARCH_API_KEY`, and
`EXA_API_KEY` — as env vars or under `config.skills.web_research` in
`data/{agent_id}/config.json` ([Configuration](../setup/config.md)).
Other knobs:

| Field | Env | Default | Purpose |
|---|---|---|---|
| `searxng_engines` | `SEARXNG_ENGINES` | `[]` | Pin SearXNG engines (comma-separated or JSON list) |
| `searxng_categories` | `SEARXNG_CATEGORIES` | `[]` | SearXNG categories (ignored when engines are set) |
| `brave_context_max_tokens` | `SKILLS_WEB_RESEARCH_BRAVE_CONTEXT_MAX_TOKENS` | `1000` | Token budget for Brave LLM-context passages |
| `brave_context_threshold_mode` | `SKILLS_WEB_RESEARCH_BRAVE_CONTEXT_THRESHOLD_MODE` | `balanced` | `strict` / `balanced` / `lenient` |
| `exa_highlight_max_characters` | `SKILLS_WEB_RESEARCH_EXA_HIGHLIGHT_MAX_CHARACTERS` | `2000` | Snippet length cap |
| `exa_text_max_characters` | `SKILLS_WEB_RESEARCH_EXA_TEXT_MAX_CHARACTERS` | `4000` | Inline content length cap |
| `exa_text_verbosity` | `SKILLS_WEB_RESEARCH_EXA_TEXT_VERBOSITY` | `""` | Exa text verbosity (sent only when set) |
| `exa_text_exclude_sections` | `SKILLS_WEB_RESEARCH_EXA_TEXT_EXCLUDE_SECTIONS` | `[]` | Exa text section exclusions |
| `primary_provider` | `SKILLS_WEB_RESEARCH_PRIMARY_PROVIDER` | `""` | First provider tried |
| `fallback_providers` | `SKILLS_WEB_RESEARCH_FALLBACK_PROVIDERS` | `[]` | Fallback order after the primary |
| `max_per_domain` | `SKILLS_WEB_RESEARCH_MAX_PER_DOMAIN` | `3` | Per-host result cap |
| `max_results` | `SKILLS_WEB_RESEARCH_MAX_RESULTS` | `10` | Default final result count |
| `request_timeout_sec` | `SKILLS_WEB_RESEARCH_REQUEST_TIMEOUT_SEC` | `30` | Per-request HTTP timeout |
| `max_retries` | `SKILLS_WEB_RESEARCH_MAX_RETRIES` | `2` | Per-query retries on transient errors |
| `retry_backoff_sec` | `SKILLS_WEB_RESEARCH_RETRY_BACKOFF_SEC` | `0.5` | Exponential backoff base |

For web reading and extraction (specific URLs), pair `web_search` with
`web_fetch` or the `tabstack` skill tools.

## See also

- [Skills System Overview](overview.md): trust tiers, `SkillConfig` resolution, and the bundled-skill catalog.
- [Configuration](../setup/config.md): env vars and `config.skills` overrides.
- Tests: [`tests/test_web_research_skill.py`](../../tests/test_web_research_skill.py).
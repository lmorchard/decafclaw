# Web Research — Pluggable Search and Deep Research

The bundled `web_research` skill exposes a `web_search` tool backed by
pluggable search providers: self-hosted [SearXNG](https://docs.searxng.org/),
[Brave Search](https://brave.com/search/api/), and/or
[Exa](https://docs.exa.ai/), plus a `web_research` deep-research pipeline
that turns one question into a cited Markdown report. Part of the native web
research epic (#2616).

## Deep research

`web_research(query, mode="balanced")` runs an iterative multi-phase
pipeline (see [`research.py`](../../src/decafclaw/skills/web_research/research.py)):

- **URL prefetch** — http(s) URLs in the question are fetched and analyzed
  up front, stripped from the search queries, and their extracted links seed
  the first iteration.
- **Planning** — an LLM pass formulates the objective, dependency-ordered
  sub-questions, a `complexity` rating (`simple`/`moderate`/`complex` that
  bounds report length and target citations independently of `mode`), and
  search queries.
- **Search -> fetch -> analyze loop** — providers (#2617) answer the queries;
  the top unseen URLs are fetched through the tiered pipeline (#2618), or
  skipped when a provider's inline passages suffice. A per-page content
  analyst extracts claims, a 2–3 sentence summary, relevance/reliability
  scores, and follow-up links validated against a per-page candidate
  allowlist (invented URLs are dropped). From `balanced` up, links are
  aggregated across pages (frequency x parent-page quality) for a bounded
  second-hop pass. A gap evaluator refines queries between iterations
  (skipped on the final one). Iteration-1 search/fetch failure rates above
  `research_failfast_search_rate`/`research_failfast_analyze_rate` abort with
  an insufficient-data error.
- **Cited writing** — low-quality sources are filtered, summaries are fitted
  to `research_outline_budget_chars`, and an outliner assigns sections. Each
  source carries a short opaque ID (`[a1b2c3]`); only outline-cited sources
  get full text in the Writer prompt, which cites with `[id]` tokens.
  Post-processing rewrites tokens into numbered `[1]`/`[2]` citations plus a
  `## Sources` section; the verified mapping is also in the structured data.
- **Verification judge (`deep` only)** — scores the draft against the sources
  and triggers up to 2 revision passes.

`mode` sets the work budget: `fast` (1 iteration, no link following),
`balanced` (up to 3 iterations, aggregated second hops), `deep` (up to 5
iterations, judge review). Per-role models: `analyst_model_name` (fast/local
per-page extraction) and `synth_model_name` (planning/synthesis/judging),
resolved through `config.model_configs`.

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

## Fetch tiers (page reading)

`web_extract_markdown` / `web_extract_json` / `web_generate` fetch through a
tiered pipeline (see
[`fetch.py`](../../src/decafclaw/skills/web_research/fetch.py)):

1. **Direct** — async HTTP with timeout, redirect handling, and a byte cap.
2. **Exa `/contents`** — when `EXA_API_KEY` is set; per-URL crawl errors are
   surfaced, not swallowed.
3. **Remote browser** — browser execution stays off this host, in two
   flavors:
   - **Native CDP** (`browser_cdp_url` / `WEB_RESEARCH_BROWSER_CDP_URL`,
     #2775): a real Chrome DevTools Protocol endpoint such as
     `http://mandelbrot3:9222` or `ws://host:9222/devtools/browser/<id>`.
     Each fetch renders the URL in a disposable incognito browser context
     (`Target.createBrowserContext` — never the persistent profile's cookies,
     never a human-opened tab), waits for load bounded by
     `fetch_timeout_sec`, reads the rendered document, and always disposes
     the tab/context. The URL passes the [SSRF guard](../tools/web-research-guardrails.md)
     before it is sent to the remote browser. The client speaks CDP over
     `websockets` directly — no Playwright or other heavy runtime dependency.
   - **HTTP wrapper** (`browser_endpoint_url` / `WEB_RESEARCH_BROWSER_URL`):
     an extraction service receiving `POST {"url": ...}`, answering with raw
     HTML or JSON (`markdown`/`text`/`html`/`content`/`body`).

   When both are set, the native CDP endpoint wins. `use_browser=true` on
   `web_extract_markdown` prefers the browser tier for JS-heavy sites.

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
| `analyst_model_name` | `WEB_RESEARCH_ANALYST_MODEL` | `""` | Per-role model for per-page claim extraction (deep research) |
| `synth_model_name` | `WEB_RESEARCH_SYNTH_MODEL` | `""` | Per-role model for planning, synthesis, and judging (deep research) |
| `browser_cdp_url` | `WEB_RESEARCH_BROWSER_CDP_URL` | `""` | Native CDP endpoint for the Tier-3 browser fetch (#2775); wins over `browser_endpoint_url` when both are set |
| `research_prefetch_max_urls` | — | `3` | Cap on question URLs prefetched before planning |
| `research_inline_min_chars` | — | `400` | Inline passage length that skips a fetch |
| `research_failfast_search_rate` | — | `0.5` | Iteration-1 search failure rate that aborts |
| `research_failfast_analyze_rate` | — | `0.5` | Iteration-1 fetch/analysis failure rate that aborts |
| `research_outline_budget_chars` | — | `20000` | Summary budget fitted into the outline prompt |

For web reading and extraction (specific URLs), use the skill's own
`web_extract_markdown` / `web_extract_json` / `web_generate` tools, or pair
`web_search` with `web_fetch` for the raw response body.

## See also

- [Skills System Overview](overview.md): trust tiers, `SkillConfig` resolution, and the bundled-skill catalog.
- [Configuration](../setup/config.md): env vars and `config.skills` overrides.
- Tests: [`tests/test_web_research_skill.py`](../../tests/test_web_research_skill.py),
  [`tests/test_web_research_cdp.py`](../../tests/test_web_research_cdp.py)
  (native CDP Tier-3 fetch),
  [`tests/test_web_research_pipeline.py`](../../tests/test_web_research_pipeline.py)
  (deep-research pipeline), [`tests/test_json_repair.py`](../../tests/test_json_repair.py)
  (LLM JSON parsing used by the pipeline).
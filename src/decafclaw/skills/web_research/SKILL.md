---
name: web_research
description: "Local-first web research toolkit: read any web page or PDF as clean Markdown (web_extract_markdown), pull schema-constrained JSON from a page or PDF (web_extract_json), or transform page content into custom JSON with instructions (web_generate). No API key required; falls back to Exa or a remote-browser endpoint when configured. Triggers on: 'read this page', 'summarize this article', 'read this PDF', 'extract data from this URL', 'turn this page into JSON', 'follow the links on this page'."
---

# Web Research — local-first page reading and structured extraction

Use this skill when you need to read a specific web page or PDF, pull
structured data out of it, or reshape its content — without a hosted browsing
API. For multi-step browser automation (clicking, forms, logins) use the
tabstack skill's `tabstack_automate` instead.

## Tools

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

## Fetch tiers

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

All fields are optional; the skill works with no configuration:

| Field | Env alias | Default |
| --- | --- | --- |
| `exa_api_key` | `EXA_API_KEY` | (none — tier skipped) |
| `browser_endpoint_url` | `WEB_RESEARCH_BROWSER_URL` | (none — tier skipped) |
| `model_name` | `WEB_RESEARCH_MODEL` | (agent default model) |
| `fetch_timeout_sec` | `WEB_RESEARCH_FETCH_TIMEOUT_SEC` | `30` |
| `max_bytes` | `WEB_RESEARCH_MAX_BYTES` | `5000000` |

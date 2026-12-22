# Linkding Save & Warm Vault Ingestion (#2154)

One-click bookmarking that doubles as immediate vault ingestion. Saving a
page to the user's self-hosted [Linkding](https://linkding.link/) service
also seeds the vault with the page's readability text — no context switch,
no batch scraper, no paywall re-fetch.

Part of the browser sidecar epic (#2143); the daemon-side halves are the
`linkding_save` tool and the sidecar HTTP route.

## How it works

Two entry points share the core in `src/decafclaw/linkding.py`:

| Entry point | Trigger |
| --- | --- |
| `linkding_save` tool (built-in, `tools/bookmark_tools.py`) | Chat: "save this bookmark/article/page …" |
| `POST /api/browser/linkding/save` (`web/linkding_routes.py`) | The sidecar's **[Save to Linkding]** header button posts the active tab's metadata plus warm text |

The save sequence:

1. **Bookmark create** — `POST {linkding_url}/api/bookmarks/` with the
   `Authorization: Token <token>` header (Linkding's documented API auth).
   Payload: `url`, `title`, `description`, `tag_names` (list), `unread`.
   The request carries `disable_scraping` so Linkding does not fetch the
   page server-side; the caller already supplies the metadata and any warm
   text, and a second fetch can only reintroduce paywall/auth-wall errors.
2. **Tag auto-suggestion** — when `tags` is omitted, tags are suggested
   from the existing vault tag taxonomy (the same scan `vault_tags`
   reports, `decafclaw.tags.collect_all_tags`). Title, description, and
   URL tokens are matched against known tags; multi-word tags rank by the
   share of their words matched, ties break toward more widely used tags.
   Suggestions are reported in the tool result / route response
   (`suggested_tags`) and applied to the bookmark.
3. **Warm ingestion** — when `content` (readability text already in hand,
   e.g. from the browser tab) is supplied, a source note is written under
   `agent/pages/sources/` and indexed into embeddings immediately, so the
   page is searchable without waiting for a batch pass. Re-saving the same
   URL updates the existing note in place (matched by `source_url`
   frontmatter) and re-indexes it. With no `content`, the bookmark is
   still created and the vault note is skipped. Each write publishes a
   `vault_changed` event so caches and connected clients refresh. The
   result's `indexed` flag reports whether the embedding was actually
   stored; a false value means the note exists but is not yet searchable.

Note failures after a successful bookmark never fail the save; they are
reported in `vault_note_error` (tool data / route response).

The source note shape (Obsidian-compatible frontmatter):

```markdown
---
title: An Article
source_url: https://example.test/article
source: linkding
saved: 2026-12-19
summary: <description, when given>
tags: [python, testing]
---

<warm readability text>
```

The note is embedded as the curated-page tier (`source_type: page`), the
same tier `vault_write` uses for pages under `agent/`.

## Configuration

`linkding` block in `data/{agent_id}/config.json`, with env overrides
(documented in [Configuration](../setup/config.md#linkding)):

| Setting | Env var | Default | Meaning |
| --- | --- | --- | --- |
| `url` | `LINKDING_URL` | `""` | Linkding base URL (trailing slash optional) |
| `token` | `LINKDING_TOKEN` | `""` | API token from Linkding *Settings* (secret) |
| `timeout_sec` | `LINKDING_TIMEOUT_SEC` | `10.0` | Per-request HTTP timeout |

Unconfigured (missing URL or token) yields a `[error: Linkding is not
configured …]` tool result, not a crash.

## Limits

- The tool does not fetch or extract page content itself; it bookmarks
  and ingests text the caller already has. Fetch first with the web tools
  when extraction is needed.
- The save button itself lives in the browser extension's panel
  (`contrib/browser-extension/`, #2782): the button posts a `linkding_save`
  runtime message and the extension's `background.js` performs this POST;
  this repo provides the endpoint.

## See also

- [Configuration](../setup/config.md) — `linkding` config group.
- [Vault](../memory/vault.md) — where source notes land.
- [Tool reference](../tools/reference.md) — `linkding_save` entry.
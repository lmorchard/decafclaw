# Kindle

Contrib skill (`contrib/skills/kindle/`) that syncs Kindle highlights and notes from `read.amazon.com/notebook` into per-book vault pages.

## How it works

The skill syncs Kindle highlights and notes from `read.amazon.com` (via the `kindle` client library), normalizes them into vault pages under a configurable folder layout, and can schedule incremental syncs.

## Installation & Setup

1. Expose `DECAFCLAW_REPO` in `.env` and add `$DECAFCLAW_REPO/contrib/skills/kindle` to `extra_skill_paths` in `config.json` (see [Contrib Skills README](../../contrib/skills/README.md)).
2. Export Netscape `cookies.txt` from a logged-in Amazon session to `data/{agent_id}/secrets/kindle.cookies.txt` (or set `skills.kindle.cookies_path` / `KINDLE_COOKIES_PATH`).
3. To enable the daily 5am UTC schedule (`contrib/skills/kindle/SCHEDULE.md`), opt in via an admin schedule overlay (`data/{agent_id}/schedules/kindle.md`) and set `skills.kindle.enabled = true`.

## Operating Modes & Vault Layout

- **On-demand:** `!kindle` / `/kindle` (all books), or `/kindle "<title>"` / `/kindle <ASIN>` (single book; ignores `skills.kindle.enabled`).
- **Scheduled:** Daily at 5am UTC via `SCHEDULE.md` (requires `skills.kindle.enabled: true` and admin schedule opt-in).
- **Pages:** Written to `agent/pages/kindle/<asin>-<title-slug>.md` with `## Highlights` (tracked by `<!-- annotation-id: ... -->` comments) and `## Archived` (deleted highlights struck through). Pages are overwritten on sync — keep manual notes on separate pages. Each `kindle_sync_all` logs a `[ingested, kindle]` journal entry.

## Configuration

| Key | Default | Description |
|---|---|---|
| `enabled` | `false` | Gates the scheduled run |
| `cookies_path` | `""` (`secrets/kindle.cookies.txt`) | Netscape cookies file path |
| `amazon_domain` | `"amazon.com"` | Amazon TLD (`amazon.co.uk`, `amazon.de`, etc.) |
| `vault_subfolder` | `"agent/pages/kindle"` | Destination vault folder |
| `sync_min_interval_seconds` | `60` | Delay between books |
| `archive_deleted` | `true` | Move deleted highlights to `## Archived` instead of dropping |
| `user_agent` | Chrome 131 UA | HTTP User-Agent override |
| `cookies_warn_after_days` | `300` | Warn when cookies age past this threshold |

## Tools & Notes

Tools: `kindle_list_books`, `kindle_fetch_highlights`, `kindle_sync_book`, `kindle_sync_all`. Uses `curl_cffi` with Chrome TLS impersonation (isolated in `_fetch_books_list_html` / `_fetch_book_highlights_html`).

## See also

- [Skills Overview](overview.md)
- [Vault](../memory/vault.md)
- [SKILL.md](../../contrib/skills/kindle/SKILL.md)

# Newsletter

The newsletter is a periodic narrative recap of autonomous agent activity — work the agent did on its own, via scheduled skills, without direct user involvement in the conversation.

## How it works

A bundled scheduled skill (`newsletter`) runs daily at 7am (cron `0 7 * * *`). It:

1. Lists scheduled-task conversations from the last 24 hours by iterating conversation archives (`iter_conversation_archives`) and keeping those whose `conv_id` starts with `schedule-` — this naturally excludes interactive (`web-*`) and child-agent conversations, which use different `conv_id` prefixes. Newsletter's own runs (`schedule-newsletter-*`) are explicitly excluded to avoid self-reference. Includes both `vault_pages_touched` and `workspace_files_touched`.
2. Lists vault pages added or modified in the same window.
3. Composes a conversational narrative in DecafClaw voice organized into priority tiers:
   - **Tier 1 (On the Bench / Action Required):** Unreviewed blog/weeknotes drafts, failed tasks or expired service sessions (e.g. Kindle auth), with direct action triggers and links.
   - **Tier 2 (Creative & Generative):** Ambient vibes seedlings, blog idea digests, creative sketches.
   - **Tier 3 (Ingestion & Signal):** Synthesized takeaways from Mastodon, Linkding, YouTube, and podcasts.
   - **Tier 4 (Background Loom):** Dream consolidation, memory absorption, vault gardening.
   - **Tier 5 (Ledger & Stats):** Explicit vault page changes list and summary stats.
4. Writes a local archive to `workspace/newsletter/archive/YYYY-MM-DD.md`.
5. Delivers to each enabled channel: email and/or a dated vault page at `{vault_root}/agent/journal/newsletters/YYYY-MM-DD.md`.
6. Advances `workspace/newsletter/last_run.json`.

## Configuration

Under `config.skills.newsletter` (or via `NEWSLETTER_*` env vars):

| Field | Default | Description |
| --- | --- | --- |
| `window_hours` | `24` | How far back to look |
| `email_enabled` | `false` | Dispatch by email |
| `email_recipients` | `[]` | Destination addresses |
| `email_subject_prefix` | `"[decafclaw newsletter]"` | Prepended to the subject line |
| `vault_page_enabled` | `true` | Write a dated page under the vault |
| `vault_folder` | `"agent/journal/newsletters"` | Relative to vault root |
| `web_base_url` | `"http://decafclaw:18880"` | Base URL for DecafClaw web UI deep links in email |

Email delivery sends `multipart/alternative` messages containing both a plain-text fallback and responsive inline-styled HTML. Vault `[[wiki-links]]` are automatically resolved before sending:
- Pages with external URLs in their YAML frontmatter (`url`, `source_url`, `link`, `external_url`) link directly to the external source.
- Internal vault pages link to the agent's web UI at `{web_base_url}/?vault={encoded_path}`.
- Unresolvable or missing pages fall back to styled text tags (`#PageName`).

Email uses `mail.py` directly (bypasses the `send_email` tool's confirmation gate) — the `email_recipients` list is the trust boundary.

## `!newsletter` / `/newsletter`

Invoke interactively in any chat to peek at what a newsletter *would* look like right now, without disturbing the scheduled cadence. The same composition path runs, but the `newsletter_publish` tool short-circuits: no archive, no email, no vault page, no state advance. The markdown is returned as the tool result and shown in the conversation.

**Optional window argument:** pass a compact time-range spec to look back further than the default 24 hours. Accepted forms: `Nh` (hours), `Nd` (days), `Nw` (weeks). Examples:

- `!newsletter` — last 24 hours
- `!newsletter 48h` — last 48 hours
- `!newsletter 7d` — last week
- `!newsletter 2w` — last fortnight

Malformed arguments (e.g., `!newsletter 7days` or `!newsletter yesterday`) return a tool error so the composer can tell the user to retry.

**Force delivery — `!newsletter send`:** include the literal `send` token to smoke-test the full archive + email + vault-page delivery path on demand, instead of the short-circuit. Useful when verifying that scheduled delivery is wired correctly without waiting for the next cron tick. Combine with the window if needed:

- `!newsletter send` — force-deliver, last 24 hours
- `!newsletter send 7d` — force-deliver, last week (token order doesn't matter; `7d send` works too)

Behind the scenes this passes `force_delivery=True` to `newsletter_publish`, which bypasses the interactive short-circuit so archive + delivery run identically to a scheduled invocation. The newsletter's own `last_run.json` advances; the schedule timer's per-task tracking under `workspace/.schedule_last_run/` is independent and unaffected.

## Relationship to other subsystems

- **Notifications** are small, typed, per-event records. Newsletters are narrative multi-paragraph recaps. They share nothing in code — different subsystems, different semantics.
- **Dream consolidation** is itself an input to the newsletter — dream's own scheduled runs get summarized alongside other scheduled activity.
- **Mise en Place** (#2322): the skill contributes a `newsletter` probe through the
  trusted-skill discovery contract (`MISE_PROBES` in its `tools.py`), so a Morning
  Briefing / calendar wake sees the latest edition's Tier-1 alerts without an LLM
  turn. The probe reads settings from `config` directly (no `init()` state), locates
  the newest edition in the vault folder or `workspace/newsletter/archive/`, and
  reports: Tier-1 bullets under `## On the Bench` / `## Needs review` (bounds-capped
  to 10 items, truncated to 160 chars — never full prose), scheduled-run faults
  (errors or silent degradation) that started *after* the edition's timestamp, and
  pointers to the edition plus `conv://<conv_id>` links for fault runs
  (#2448). Status: `fault` when
  post-newsletter faults exist, `ripe` when Tier-1 items need attention, `ok` when
  clean, `idle` when no archive exists yet. Core `mise.py` never imports or names
  the newsletter.

## See also

- [Dream Consolidation](../memory/dream-consolidation.md)
- [Schedules](schedules.md)
- [Vault](../memory/vault.md)
- Tests: [`tests/test_newsletter_skill.py`](../../tests/test_newsletter_skill.py)

# Dream Memory Consolidation

DecafClaw can periodically "dream" — reviewing recent journal entries and conversations to distill insights into [vault pages](vault.md). A separate vault gardening sweep handles structural maintenance.

## Commands

| Command | Schedule | Description |
|---------|----------|-------------|
| `!dream` / `/dream` | Daily 3am (`0 3 * * *`) | Review recent journal/conversations, update vault pages |
| `!garden` / `/garden` | Weekly (Sunday 3am: `0 3 * * 0`) | Structural vault maintenance: merge, link, split, tidy |

Both commands can be configured with a specific model for quality page writing. They can be triggered manually or run automatically via [scheduled tasks](schedules.md).

## How It Works

### Dream Consolidation (`!dream`)

Runs through four phases:

1. **Orient** — call `dream_recent_runs` to review what memory consolidation runs happened in the last 7 days (narrative summaries and vault pages touched) so recent work is not rehashed, and survey existing vault pages and their summaries
2. **Gather** — scan recent journal entries and search recent conversations (via `conversation_search` with `days=7` or narrower) for new insights, corrections, preferences, and overlooked themes
3. **Consolidate** — update existing vault pages or create new ones, add `[[wiki-links]]`, convert relative dates to absolute, then call [`vault_update_frontmatter`](vault.md#page-frontmatter) (`overwrite=False`) to fill `summary`, `keywords`, `tags`, and an initial `importance` score — never clobbering fields a human set manually
4. **Prune** — resolve contradictions, note corrections in Sources sections

Always ends with a short narrative summary — what was consolidated and any new pages created. When the cycle was quiet, the summary is prefixed with `HEARTBEAT_OK` so the scheduler's log-line stays tidy; the narrative still reaches the newsletter via the archive. Scheduled runs are logged only, not posted to any channel.

Dream also maintains **standing model pages** — vault pages designated as ambient ground truth via `memory.standing_models` (conventionally `agent/pages/standing/`), whose L1 abstracts are injected into every interactive conversation without retrieval (#1817). Findings that update settled world state (fleet topology, conventions, operator preferences) go into the standing page; each page's `> tl;dr:` abstract is kept dense (key-value facts plus `[[wiki-links]]` to deeper L2 pages) to fit a ~400-token total budget, verified pages get a `last_verified` frontmatter stamp, and pages unverified for more than 30 days are re-checked against evidence. See [Ambient standing models](context-composer.md#ambient-standing-models).

#### Dream Skill Tools

- **`dream_recent_runs(days=7)`** — returns scheduled dream runs from the last N days (default 7), including `started_at`, `final_message`, and `vault_pages_touched`. Uses shared activity collection over `schedule-dream-*` conversation archives without separate storage to prune.

### Vault Gardening (`!garden`)

Focuses on structural quality:

- Merge overlapping pages
- Fix broken `[[wiki-links]]`
- Add missing connections between related pages
- Update stale summaries
- Split oversized pages into sub-pages
- Review orphan pages (no backlinks)
- Drift-check sampled pages against their `sources:` frontmatter (stale-first by `last_validated`; contradictions or material omissions are reported to the inbox, never auto-rewritten)

## Skill Schedule Frontmatter

These skills use a new feature: **schedule frontmatter**. Skills can declare a cron expression in their SKILL.md:

```yaml
---
name: dream
schedule: "0 * * * *"
user-invocable: true
context: fork
---
```

This makes the skill both a user command and a scheduled task — no separate schedule file needed.

### Trust Boundary

Schedule frontmatter is only honored for:
- **Bundled skills** (`src/decafclaw/skills/`)
- **Admin-level skills** (`data/{agent_id}/skills/`)

Workspace skills (`workspace/skills/`) cannot self-schedule — this prevents the agent from creating arbitrary scheduled tasks.

File-based schedules in `data/{agent_id}/schedules/` take precedence over skill frontmatter if names collide.

## Customization

To change the consolidation schedule, create a file-based schedule that overrides the skill:

```markdown
---
schedule: "0 */3 * * *"
model: gemini-pro
required-skills:
  - vault
---

(Your custom consolidation prompt here, or copy from the bundled skill.)
```

Save as `data/{agent_id}/schedules/dream.md` — it will override the bundled skill's schedule.

## Page Summaries

The dream process maintains `> tl;dr:` summary blockquotes on longer vault pages. Pages shorter than ~20 lines don't need summaries. The dream and garden processes add/update these automatically.

Vault pages also support YAML frontmatter with a `summary` field (see [Context Composer](context-composer.md#vault-page-frontmatter)) — both conventions coexist. Since #197, dream generates that frontmatter (`summary`, `keywords`, `tags`, `importance`) itself after writing a page, via `vault_update_frontmatter` with `overwrite=False` so it never overrides values a human set by hand.

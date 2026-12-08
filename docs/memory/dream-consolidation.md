# Dream Memory Consolidation

Periodic background consolidation (`!dream` / `/dream`) distills recent journal entries and conversations into curated [vault pages](vault.md). Structural maintenance (`!garden` / `/garden`) keeps the link graph, frontmatter, and page quality healthy.

## Commands & Schedules

| Command | Default Schedule | Description |
|---|---|---|
| `!dream` / `/dream` | Daily 3am (`0 3 * * *`) | Distill recent journals/conversations into vault pages |
| `!garden` / `/garden` | Weekly Sun 3am (`0 3 * * 0`) | Structural vault maintenance (merge, link, split, audit, PageRank) |

Both can be triggered manually or run via [Scheduled Tasks](../behavior/schedules.md).

## How It Works

### Dream Consolidation (`!dream`)

1. **Orient:** Call `dream_recent_runs(days=7)` to skip topics already consolidated in the last 7 days, check `current_time`, and survey `agent/pages/`.
2. **Gather:** Search recent journal entries (`vault_search`) and recent conversations (`conversation_search(days=7)`), appending overlooked insights via `vault_journal_append`.
3. **Consolidate:** Update or create pages in `agent/pages/` with `[[wiki-links]]`, absolute dates, `## Sources`, `sources` frontmatter refs, `> tl;dr:` summaries (for pages > ~20 lines), and `vault_update_frontmatter(overwrite=False)` (`summary`, `keywords`, `tags`, `importance`).
4. **Prune:** Resolve contradictions in favor of newer facts and add cross-links.

Also maintains **standing model pages** (`memory.standing_models`, conventionally `agent/pages/standing/`): dense L1 `> tl;dr:` abstracts within ~400 total tokens, stamped with `last_verified` and re-verified every 30 days. See [Context Composer — Standing models](../architecture/context-composer.md#vault-guide-standing-models-and-recent-journal).

Quiet cycles prefix the summary with `HEARTBEAT_OK` so scheduler logs stay compact while preserving the narrative in the archive for [Newsletter](../behavior/newsletter.md).

### Vault Gardening (`!garden`)

Runs structural maintenance over `agent/pages/` using deterministic census/plan tools (`vault_graph_report`, `vault_broken_links`, `vault_frontmatter_audit`, `vault_find_duplicate_candidates`, `vault_link_opportunities`, `vault_apply_link_plan`, `vault_delete_plan`, `vault_recompute_importance`) and drift-checks sampled pages against their `sources:` frontmatter (`vault_drift_check` / `last_validated`).

## Scheduling & Customization

Both `dream` and `garden` ship a `SCHEDULE.md` sidecar (`src/decafclaw/skills/{dream,garden}/SCHEDULE.md`) alongside `SKILL.md` — see [Scheduled Tasks — Skill SCHEDULE.md sidecar](../behavior/schedules.md#skill-schedulemd-sidecar).

To override schedule, model, or prompt without editing bundled files, create an admin overlay at `data/{agent_id}/schedules/dream.md` (or edit via the Web UI Schedules tab):

```markdown
---
schedule: "0 */3 * * *"
model: gemini-pro
required-skills:
  - vault
---

(Custom consolidation prompt...)
```

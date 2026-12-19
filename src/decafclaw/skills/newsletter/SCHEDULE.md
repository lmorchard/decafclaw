---
schedule: "0 7 * * *"
pre_script: mise_review.py
allowed-tools: newsletter_list_scheduled_activity, newsletter_list_vault_changes, newsletter_list_recent_memories, newsletter_mise_digest, newsletter_publish, current_time, vault_read
required-skills:
  - newsletter
---

Time for the daily newsletter. Follow the newsletter skill instructions to completion. No arguments — use the default window and skip the `send` token.
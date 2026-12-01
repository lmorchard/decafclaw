---
schedule: "0 */2 * * *"
enabled: false
model: vertex-gemini-3.8-flash
allowed-tools:
  - email_ingest_sync
  - vault_read
  - vault_list
  - vault_search
  - vault_journal_append
  - current_time
required-skills:
  - email-ingest
  - vault
---

Time for the scheduled email ingestion from IMAP. Follow the email-ingest skill instructions to completion:

1. Call `email_ingest_sync(folder="Agent/Inbox", mark_seen=True)`.
2. If new messages were ingested, log a concise summary to today's daily journal (`vault_journal_append`) with tags `[ingested, email, newsletter]`.
3. If no new messages were found, complete quietly without bloating the journal.

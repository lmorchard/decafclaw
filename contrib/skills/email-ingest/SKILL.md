---
name: email-ingest
description: Fetch and ingest emails and newsletters from Fastmail (or standard IMAP) into markdown pages in the Obsidian vault.
user-invocable: true
context: inline
argument-hint: "[folder]"
allowed-tools: email_ingest_sync, vault_read, vault_list, vault_search, current_time
required-skills: [email-ingest]
---

# Email & Newsletter Ingest

Ingests emails and newsletters from a configured IMAP server (defaults to `Agent/Inbox`) into structured Markdown pages under `agent/pages/newsletters/` in your Obsidian vault.

## When to use

- **Scheduled runs:** Automatically polls unread / unprocessed emails on a schedule (see `SCHEDULE.md`).
- **On-demand:** Call `/email-ingest` to trigger an immediate check of `Agent/Inbox`.
- **Targeted folder:** Pass a specific folder argument (e.g. `/email-ingest "Agent/Archive"`) to ingest from a non-default mailbox.

## Tools

- `email_ingest_sync(folder=?, limit=?, mark_seen=?)`: Connects to IMAP, tracks high-water mark UIDs in `skill-state/email-ingest/state.json`, strips tracking pixels and boilerplate HTML, converts to clean Markdown, and writes per-email notes to `agent/pages/newsletters/YYYY-MM-DD - <Subject>.md`.

## Setup & Configuration

Configure via `config.json` or environment variables:

- `IMAP_HOST` (`skills.email-ingest.imap_host`): IMAP hostname (e.g. `imap.fastmail.com`).
- `IMAP_PORT` (`skills.email-ingest.imap_port`): IMAP port (default `993`).
- `IMAP_USERNAME` (`skills.email-ingest.imap_username`): Email / account username.
- `IMAP_PASSWORD` (`skills.email-ingest.imap_password`): App password or token.
- `IMAP_FOLDER` (`skills.email-ingest.folder`): IMAP mailbox to poll (default `Agent/Inbox`).
- `EMAIL_OUTPUT_FOLDER` (`skills.email-ingest.output_folder`): Vault destination path (default `agent/pages/newsletters`).

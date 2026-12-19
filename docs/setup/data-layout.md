# Data Layout

DecafClaw stores all state as human-readable files on disk with a strict trust boundary between admin-managed and agent-writable directories.

## How it works

All state lives under `data/{agent_id}/` as human-readable files (Markdown, JSONL, SQLite) with a strict trust boundary: admin files at the agent root are read-only to file tools, while agent-writable state lives under `workspace/`. Secret files are protected by the shared `secret_policy`.

## Directory structure

```
data/{agent_id}/                    # Admin-level (read-only to workspace tools)
  AGENT.md                          # Behavioral core prompt override (admin-only)
  USER.md                           # User context (agent-updatable via update_system_prompt)
  CUSTOM.md                         # Custom instructions (agent-updatable via update_system_prompt)
  COMPACTION.md                     # Custom compaction prompt
  REFLECTION.md                     # Custom reflection judge prompt
  MEMORY_SWEEP.md                   # Pre-compaction memory sweep prompt
  SHELL_APPROVAL.md                 # Shell auto-approval judge prompt override
  activity_domains.jsonl            # Shell activity domains (seeded from bundled defaults)
  config.json                       # Configuration overrides
  logs/                             # Rotating file logs (#451): agent.log, errors.log, mattermost.log
  model_catalog.json                # Discovered models + enable flags + default/judge pointers
  vertex_models_cache.json          # Vertex capability cache scraped from official .md.txt docs (#2320)
  mcp_servers.json                  # MCP server definitions
  mcp_oauth/{server}.json           # MCP OAuth tokens per server (#36); mode 0600, refused to admin tools
  skill_permissions.json            # Per-skill activation permissions
  shell_allow_patterns.json         # Approved shell command patterns
  shell_scope_rules.jsonl           # Global scope-keyed shell rules (admin_* writes only)
  shell_scope_ledger.jsonl          # Append-only human shell approval evidence
  ssh_rules.jsonl                   # SSH host allow/ask/deny rules
  reminders.json                    # Scoped tool argument reminder rules
  web_tokens.json                   # Web UI auth tokens (decafclaw-token CLI)
  bookmarks.json                    # Web UI vault/file bookmarks
  pending_escalations.jsonl         # Armed deferred notification escalations
  scheduled_wakes/{conv_id}.json    # Pending timer-based wake turns
  calendar/{conv_id}.json           # Pending one-shot / recurring calendar events
  file_watches/{conv_id}.json       # Pending one-shot file watches
  restart_wakes/{conv_id}.json      # Single-shot post-restart conversation wakes
  skills/                           # Admin-managed skills
  schedules/                        # Admin-managed schedules & overlays
  widgets/                          # Admin-managed custom UI widgets
  web/users/{username}/
    conversation_folders.json       # Per-user web UI folder & pin metadata

  workspace/                        # Agent sandbox (read-write)
    vault/                          # Unified knowledge base (Obsidian-compatible)
      agent/pages/                  # Curated wiki pages
      agent/journal/                # Daily journal entries (append-only)
    sessions/{session_id}/{conv_id}/ # Active session-scoped conversation dirs
      archive.jsonl                 # Message archive (JSONL)
      compacted.jsonl               # Pre-compaction history snapshot
      notes.md                      # Per-conversation scratchpad
      decisions.json                # Compaction decision slice & file-op ledger
      context.json                  # Per-turn context diagnostics sidecar
      last_request.json             # Latest LLM request payload
      canvas.json                   # Canvas panel state
      artifacts.json                # Durable canvas artifact contents
      sticky.json                   # Pinned sticky widget state
      skills.json                   # Activated-skill state
      skill_data.json               # Per-skill persisted data
      mcp_suppression.json          # Per-conversation suppressed MCP servers
      vault_grants.json             # Per-conversation vault folder grants
      reminders.jsonl               # Per-conversation scoped reminder counts
      workflow.json                 # Durable workflow journal
      tool_outputs/                 # Truncated tool output artifacts + .meta.json
      uploads/                      # Uploaded/shared conversation attachments
      embed_cache/                  # Cached downscaled copies of over-cap image attachments (#1011)
    conversations/{conv_id}/        # Legacy pre-#1112 conversation dir (read-only fallback)
    projects/{YYYY-MM-DD-HHMM}-{slug}/ # Project skill directories
    todos/{conv_id}.md              # Per-conversation checklists
    skills/                         # Agent-writable skills
    schedules/                      # Agent-writable schedules
    tools/                          # Toolsmith CLI catalog (CATALOG.md, catalog.json)
    media/                          # Media files saved from tool results
    notifications/                  # Notification inbox.jsonl, read.jsonl, archive/
    embeddings.db                   # Semantic search index (SQLite + sqlite-vec + FTS5)
    backlinks.json                  # Vault backlink graph ({page: [linkers]})
    pagerank.json                   # Cached PageRank scores
    asides.jsonl                    # Out-of-band aside records
    events.ndjson                   # Rolling out-of-band event buffer (#2166)
    improvement_inbox.jsonl         # Improvement scout & toil audit candidates
    skill_meditations/              # Meditation-pass proposal artifacts (diffs + digest, never applied in place)
    audit.jsonl                     # Approval/execution audit log
    tool_usage.jsonl                # Tool-usage telemetry
    reflection/metrics.jsonl        # Reflection telemetry
    telemetry/retrieval.jsonl       # Retrieval telemetry (+ loop_breaker.jsonl, archive/)
    telemetry/run_mode.jsonl        # Run-mode transition records (#2656): timestamp, previous, current, trigger, pid
    .schedule_last_run/             # Per-task last-run timestamps
```

## Per-conversation sidecar directories

New conversations use the session-scoped layout `workspace/sessions/{session_id}/{conv_id}/` (a standalone conversation is its own session; delegated children nest under `{parent}/{child_id}/`). `src/decafclaw/conversation_paths.py` is the single path chokepoint (`conversation_dir`, `sidecar_path`, `iter_conversation_archives`, `delete_conversation_files`, `SIDECAR_FILENAMES`).

Legacy migrations:
- `make migrate-sidecars` (`make migrate-sidecars-dry`) — moves pre-#576 flat `conversations/{conv_id}.SUFFIX` files into per-conversation dirs (no runtime fallback remains for flat files).
- `make migrate-sessions` (`make migrate-sessions-dry`) — moves `conversations/{conv_id}/` into `sessions/{session_id}/{conv_id}/` (legacy `conversations/` remains a read-only fallback for unmigrated dirs).

## Secret files

`src/decafclaw/secret_policy.py` enforces shared protection across all six `admin_*` tools and `update_system_prompt`:

- **Refuse** (before confirmation, reading, or mutation): `web_tokens.json`, `browser_tokens.json`, `mcp_oauth/**`, `*.pem`, `*.key`, `**/keys/*`, `service_account*.json` (checked after symlink/path resolution). `admin_list` shows filenames but refuses descending into refused dirs.
- **Redact** (`admin_read` on `config.json` and `mcp_servers.json`): replaces `secret`-annotated fields (`metadata={"secret": True}` in `config_types.py`) and raw-dict paths (`env.*`, `skills.*.*`, `mcpServers.*.env.*`, `mcpServers.*.headers.*`) with `<redacted>`. Writes containing `<redacted>` are refused, including on recovery paths. Invalid JSON in redactable files fails closed.
- **Extend**: operators add globs to `secret_policy.refuse_paths` or dotted paths to `secret_policy.redact_paths` in `config.json`, and correct tool-output env redaction with `secret_policy.env_secret_keys` / `env_non_secret_keys` (see below). See [Admin Files](../tools/reference.md#admin-files-toolsadmin_toolspy).

Tool-output scrubbing (`src/decafclaw/output_redaction.py`) treats only credential-shaped `env` config keys as secrets (`*_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`, `AUTH*`, ...), so non-secret settings like `WORKDIR=/some/path` are not redacted from tool results or flagged (#2607). Operators correct a miss in either direction: `env_secret_keys` forces a key in, `env_non_secret_keys` exempts one (an exemption wins a conflict). Env values shorter than 8 characters are never scrubbed.

This is best-effort harm reduction, not a watertight security boundary.

## Trust boundary

- **Admin (`data/{agent_id}/`):** operator-configured, read-only to workspace tools. Holds prompt overrides, MCP config, skill permissions, auth tokens, admin schedules, pending wakes/watches/calendar events, and pending escalations. Agent mutations require interactive confirmation via `admin_*` or `update_system_prompt`.
- **Workspace (`data/{agent_id}/workspace/`):** agent read/write sandbox. Holds vault, conversations, checklists, projects, embeddings, and agent-authored skills/schedules (which never inherit admin pre-approvals).

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `DATA_HOME` | `./data` | Root directory for agent data (`data_home`, env-only) |
| `AGENT_ID` | `decafclaw` | Agent identifier (`id`, env-only) |

## See also

- [Configuration Reference](config.md)
- [Conversations](../memory/conversations.md)
- Tests: [`tests/test_conversation_paths.py`](../../tests/test_conversation_paths.py)

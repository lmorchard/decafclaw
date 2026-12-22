# Tools Reference

Built-in tools grouped by module (`src/decafclaw/tools/tool_sources.py` + `skill_tools.py`). Skills and MCP servers provide additional tools on demand.

Tools marked **✓** have `priority: "critical"` (always in the active tool set). Others are `normal` or `low` priority and may be deferred behind `tool_search`. See [Tool Priority](tool-priority.md), [Tool Search](tool-search.md), and [Pre-emptive Tool Search](preemptive-tool-search.md).

Tools may return a `WidgetRequest` on `ToolResult.widget` for rich Web UI rendering; see [Widgets](../interfaces/widgets.md).

## How it works

Every tool receives `ctx: Context` first and is grouped by noun into modules under `src/decafclaw/tools/`. `execute_tool` detects sync vs async, runs calls concurrently under a semaphore with per-call timeouts, and returns `ToolResult` (text, or structured `data` rendered as fenced JSON). Errors come back as `ToolResult(text="[error: ...]")`, never bare strings.

## Core (`tools/core.py`)

| Tool | Always | What it does |
|------|:------:|--------------|
| `web_fetch` | ✓ | Fetch raw HTML/text from a URL (emits `web_fetch_result` widget) |
| `current_time` | ✓ | Get current date and time |
| `wait` | | Pause briefly within current turn (max 300s; exempt from loop-breaker repeat limits; prefer `schedule_turn` for longer waits) |
| `debug_context` | | Dump current context as JSON attachments |
| `context_stats` | | Show token budget breakdown and diagnostics |
| `prefix_rent_probe` | | Diagnostic probe: bare vs configured-harness "Reply with exactly: OK" prefix-rent measurement (`diag_probe.py`) |
| `ask_user_multiple_choice` | | Pause turn for a radio/checkbox selection (`multiple_choice` widget, Web UI). From a delegated child, the question surfaces in the parent conversation that delegated it (#2492) |
| `ask_user_text` | | Pause turn for a single- or multi-field text form (`text_input` widget, Web UI). From a delegated child, the question surfaces in the parent conversation that delegated it (#2492) |

## Ask (`tools/ask_tools.py`)

| Tool | Always | What it does |
|------|:------:|--------------|
| `send_ask` | | Put a question with options in front of a human through the ask primitive (#2405/#2406). Modes: `blocking` parks the turn on the answer (bounded by per-call `timeout_sec` or `agent.ask_timeout_sec`; a timeout ends the ask with a distinct "no answer" outcome, not a denial); `notify` returns immediately and queues a wake turn carrying the answer; `execute` runs a pre-registered named executor when a human answers, keeping an LLM out of the path. Answers arrive via `POST /actions/answer`; state is readable at `GET /api/asks` and `GET /api/asks/{ask_id}`. Notification channels deliver it with a page link and escalating web UI → ntfy timing (#2407, see [Notifications](../behavior/notifications.md#ask-delivery-2407)). |

## Workspace (`tools/workspace_tools.py`)

Sandboxed file operations inside `data/{agent_id}/workspace/` (backed by `tools/_file_common.py`, `text_patching.py`, and per-file locks in `file_locks.py`).

| Tool | Always | What it does |
|------|:------:|--------------|
| `workspace_read` | ✓ | Read a file or line range; returns an LF-normalized sha256 content version token |
| `workspace_outline` | | Structural outline of classes, functions, headings, or targeted section read |
| `workspace_write` | ✓ | Write/overwrite a file, creating parent dirs |
| `workspace_edit` | ✓ | Exact-match surgical edit (preserves CRLF/LF; optional `expected_version` stale-read guard; emits `diff_view`) |
| `workspace_append` | | Append content to a file |
| `workspace_insert` | | Insert text at a 1-based line number |
| `workspace_replace_lines` | | Replace or delete a 1-based line range |
| `workspace_list` | | List files and directories |
| `workspace_search` | | Regex search across workspace files |
| `workspace_glob` | | Find files by glob pattern |
| `workspace_move` | | Move or rename a file |
| `workspace_mkdir` | | Create a directory and parents |
| `workspace_copy` | | Copy a file within the workspace |
| `workspace_delete` | | Delete a file or directory (`recursive=true` for non-empty) |
| `workspace_diff` | | Unified diff between two files (emits `diff_view`) |
| `workspace_preview_markdown` | | Preview markdown in a `markdown_document` widget |

## Attachments (`tools/attachment_tools.py` & `workspace_tools.py`)

| Tool | What it does |
|------|--------------|
| `file_share` | Share a workspace file as a conversation attachment (`max_file_share_bytes`, default 25 MB) |
| `list_attachments` | List files attached to the current conversation |
| `get_attachment` | Read an attachment's content |

See [File Attachments & Rich Media](file-attachments.md).

## Admin Files (`tools/admin_tools.py`)

Operate on `config.agent_path` (`data/{agent_id}/`), excluding `workspace/`. All mutations require interactive confirmation with a diff preview and are blocked on unattended runs and child agents. Protected by shared `secret_policy.py` (refuses secret stores, redacts `config.json`/`mcp_servers.json` on `admin_read`, rejects `<redacted>` on writes). See [Data Layout — Secret files](../setup/data-layout.md#secret-files).

| Tool | What it does |
|------|--------------|
| `admin_read` / `admin_list` | Read or list files under `config.agent_path` |
| `admin_write` / `admin_append` / `admin_edit` / `admin_replace_lines` / `admin_delete` | Confirmation-gated admin file mutations |
| `admin_restart` | Request daemon restart (`on_idle=true` default); with `wake_on_restart=true`, writes `restart_wakes/{conv_id}.json` to resume the conversation via `TurnKind.WAKE` |

## Prompt Sections (`tools/prompt_tools.py`)

| Tool | What it does |
|------|--------------|
| `update_system_prompt` | Confirmation-gated rewrite of `USER.md` or `CUSTOM.md` under `data/{agent_id}/` (picked up on restart or skill refresh) |

## Shell (`tools/shell_tools.py`)

| Tool | Always | What it does |
|------|:------:|--------------|
| `shell` | ✓ | Run a `/bin/sh` command or verbatim `code` + `interpreter` (confirmation/approval pipeline) |
| `shell_patterns` | | Manage `shell_allow_patterns.json` |
| `shell_guidance` | | Inspect, promote, or condense scope-keyed shell rules (`shell_scope_rules.jsonl`) |

See [Shell Execution & Approval](shell.md) for the full approval pipeline, `/bin/sh` constraints, `cwd`, chaining rules, and auto-backgrounding.

## Background Processes (`skills/background/tools.py`, always-loaded)

| Tool | What it does |
|------|--------------|
| `shell_background_start` | Start a managed background job (`cwd`, `max_lifetime_sec`, `follow_files`, `pin_sticky`, `progress_parser`) |
| `shell_background_status` | Poll buffered/followed output (`wait`, `wait_until`, `cursor="auto"`, `from_start`, archive fallback after reap) |
| `shell_background_stop` | Terminate a running background job |
| `shell_background_list` | List active/recent background jobs |

See [Background Job Agent Wake](../behavior/background-wake.md).

## SSH (`tools/ssh_tools.py` & `skills/ssh/`)

| Tool | What it does |
|------|--------------|
| `ssh_exec` / `ssh_copy` | Non-interactive `ssh`/`scp` against `~/.ssh/config` aliases (or approved hosts) |
| `ssh_background_start` / `status` / `stop` / `list` | Long-running remote commands via `BackgroundJobManager` |
| `ssh_rule_list` / `ssh_rule_add` / `ssh_rule_remove` | Manage `data/{agent_id}/ssh_rules.jsonl` (`allow`/`ask`/`deny`) |

See [SSH Tools](ssh.md).

## Bookmarks (`tools/bookmark_tools.py`)

| Tool | What it does |
|------|--------------|
| `linkding_save` | Saves a URL as a bookmark on the user's Linkding service and immediately ingests warm readability text into a vault source note under `agent/pages/sources/` (indexed for search). Tags auto-suggest from the vault taxonomy when omitted. Sidecar button posts to `POST /api/browser/linkding/save`. See [Linkding Save](../behavior/linkding-save.md). |

## Vault (`skills/vault/tools.py`, always-loaded)

`vault_read` ✓, `vault_write` ✓, `vault_edit` ✓, `vault_append`, `vault_replace_lines`, `vault_delete`, `vault_rename`, `vault_grant_folder`, `vault_journal_append` ✓, `vault_retract`, `vault_search` ✓, `vault_list` ✓, `vault_tags`, `vault_backlinks`. See [Vault](../memory/vault.md).

## Notes & Checklist (`tools/notes_tools.py`, `tools/checklist_tools.py`)

| Tool | Always | What it does |
|------|:------:|--------------|
| `notes_append` / `notes_read` | `append` ✓ | Append/read per-conversation `notes.md` scratchpad ([Notes](../memory/notes.md)) |
| `checklist_create` / `checklist_step_done` / `checklist_abort` / `checklist_status` | ✓ | In-turn markdown checklist (`workspace/todos/{conv_id}.md`); auto-mirrors `progress_tracker` to sticky slot |

## Conversation, Tool Output, Canvas, Sticky

| Module | Tools | What they do |
|---|---|---|
| `conversation_tools.py` | `conversation_search`, `conversation_compact` | Search past archives or compact history ([Conversations](../memory/conversations.md)) |
| `tool_output_tools.py` | `tool_output_read` | Paged UTF-8 reads of `tool_output://` artifacts ([Tool Output References](tool-output-references.md)) |
| `canvas_tools.py` | `canvas_new_tab`, `canvas_update`, `canvas_close_tab`, `canvas_clear`, `canvas_read` | Always-loaded canvas panel tabs & artifacts ([Widgets](../interfaces/widgets.md)) |
| `sticky_tools.py` | `widget_pin_sticky`, `widget_unpin_sticky` | Pin/clear the sticky slot above chat controls ([Widgets](../interfaces/widgets.md)) |

## Delegation, Sessions & Subagents (`tools/delegate.py`, `session_tools.py`, `subagent_tools.py`)

| Tool | Always | What it does |
|------|:------:|--------------|
| `delegate_task` | ✓ | Fork one or more child agents (`model`, `max_iterations`, `agent`, `read_only`, `background`, `return_schema`, `allow_vault_*`) ([Delegation](../behavior/delegation.md)) |
| `subagent_list` / `subagent_cancel` | | List or cancel background delegated child conversations |
| `session_send` | | Send a message that wakes the target into a reacting turn (`mode="wake"`, the default) within the session or with `cross_session=true`; `mode="note"` is an explicit opt-in for FYI-only traffic (passive, no turn). `home`/`lobby` targets resolve to the user's Home conversation; `parent`/`root` targets give a delegated child a named route to the conversation that delegated it (#2492). `expects_decision=true` requests a human decision relayed back to `reply_to` |
| `session_list` / `session_search` / `session_switch` / `session_home` / `session_create` | | List, search, create, or switch Web UI sessions |

## Wakes, Calendar, File Watches, Notifications, Email

| Module | Tools | Reference |
|---|---|---|
| `schedule_tools.py` | `schedule_turn`, `schedule_cancel`, `schedule_list` | [Background Wake](../behavior/background-wake.md#scheduled-turn-wakes-schedule_turn) |
| `calendar_tools.py` | `calendar_create`, `calendar_list`, `calendar_update`, `calendar_cancel`, `calendar_snooze` | [Calendar Events](../behavior/calendar.md) |
| `watch_tools.py` | `watch_file`, `watch_cancel`, `watch_list` | [Background Wake](../behavior/background-wake.md#file-watch-wakes-watch_file) |
| `notification_tools.py` | `send_notification` | [Notifications](../behavior/notifications.md) |
| `email_tools.py` | `send_email` | [Email](../behavior/email.md) |

## LLM Models & Query (`tools/llm_tools.py`)

- **`llm_models(provider?, query?)`** — lists configured `model_configs` entries (read-only, no network) with `is_default` / `is_active` flags.
- **`llm_query(prompt?, messages?, model?, system?, temperature?, top_p?, max_tokens?, stop?, return_schema?, strict?)`** — single or batched (up to 25, concurrency 5, 60s per-item timeout) tool-less LLM completions for extraction/classification/summarization. Unknown `model` fails loudly; `openai-responses` maps `max_tokens` → `max_output_tokens` and rejects `stop`.

## Browser Page Sensing (`tools/browser_tools.py`)

| Tool | Always | What it does |
|------|:------:|--------------|
| `browser_get_active_tab` | | Reads the page the user is viewing in their own browser through the companion extension's local sensory bridge: URL, title, description, byline, published date, and a readable-text excerpt. Strictly on-demand — no passive keystroke or form tracking. Returns `[error: ...]` when no extension is connected. |
| `browser_read_selection` | | Reads the text the user has highlighted in their browser: the selected snippet plus surrounding anchor context and the tab's URL/title. Reports "no selection" (not an error) when nothing is highlighted. |

Wire protocol, auth, timeout config, and the demo client: [Browser Sensory Bridge](../interfaces/browser-bridge.md).

## Skills, MCP, Search, Health

| Module | Tools | Reference |
|---|---|---|
| `tools/skill_tools.py` | `activate_skill` ✓, `refresh_skills`, `skill_validate`, `skill_explain` | [Skills Overview](../skills/overview.md) |
| `tools/search_tools.py` | `tool_search` ✓ | [Tool Search](tool-search.md) |
| `skills/mcp/tools.py` | `mcp_status`, `mcp_list_resources`, `mcp_read_resource`, `mcp_list_prompts`, `mcp_get_prompt` | [MCP Servers](mcp-servers.md) |
| `tools/health.py` | `health_status`, `host_resources`, `watchdog_status` | [State Channel](../specs/state-jsonl.md), [Deployment](../setup/deployment.md) |
| `tools/heartbeat_tools.py` | `heartbeat_status` ✓ | [Schedules](../behavior/schedules.md) |

`host_resources` reads `/proc` and `statvfs` in-process (no shell); `watchdog_status` reads `state.jsonl` and redacted `freeze-*.txt` captures from `scripts/watchdog.py`.

`heartbeat_status` is the structured replacement for the `HEARTBEAT_OK` text sentinel (#553): a quiet/scheduled turn calls it with `status="quiet"` or `status="action_needed"` instead of encoding the verdict in response text. The verdict rides on the turn's `ToolResult.data` (not parsed prose), so quiet cycles suppress alert notifications and `action_needed` raises a high-priority alert whose body is the tool's `summary` rather than sentinel text. The legacy `HEARTBEAT_OK` prefix still works as a fallback.

## Bundled skills with on-demand tools

- **Project** (`project_*`) — [Project Skill](../skills/project.md)
- **Tabstack** (`tabstack_extract_markdown`, `tabstack_extract_json`, `tabstack_generate`, `tabstack_automate`, `tabstack_research`) — [Skills Overview](../skills/overview.md#tabstack)
- **Marimo** (`marimo_*`) — [Marimo Pairing](../skills/marimo.md)
- **Claude Code** (`claude_code_*`) — [Skills Overview](../skills/overview.md#claude_code)
- **Dream / Garden / Newsletter / Toolsmith** — [Dream & Garden](../memory/dream-consolidation.md), [Newsletter](../behavior/newsletter.md), [Toolsmith](../skills/toolsmith.md)

## Execution mechanics

### Tool error messages & watchdog timeouts

`execute_tool` converts exceptions to `ToolResult(text="[error: ...]")`:
- `Expected parameters: ...` — `signature.bind()` failed (bad arguments).
- `This TypeError was raised inside the tool's own code` — implementation bug (names owning skill if applicable).

Non-MCP tools default to `agent.tool_timeout_sec` (180s; definitions may override with `timeout` or `None` to opt out). Watchdog timeouts set `timed_out=True` and `timeout_sec` on `tool_end` and the archived tool message. Tools without custom `tool_status` updates emit a `tool_status` heartbeat every `TOOL_HEARTBEAT_INTERVAL_SEC` (15s).

### Per-tool circuit breaker

`circuit_breaker.py` opens a tool's circuit for the conversation after `agent.tool_error_budget` (default 3, `TOOL_ERROR_BUDGET`) consecutive failures, fast-failing subsequent calls until a success or restart; the fast-fail names the budget and the retry time (`retrying is allowed in {s}s`). A security denial (`ToolStatus.DENIED`, #2395) or a deterministic pre-flight refusal (`ToolStatus.REFUSED`, #2472) moves neither counter. Distinct from the per-turn [Loop Breaker](../behavior/loop-breaker.md).

### Batch execution policy (`shared` vs `exclusive`)

Multiple tool calls in one assistant message run concurrently under `max_concurrent_tools`, ordered by each tool's execution policy:
- **`shared`:** may overlap with sibling shared calls (`writes: false`, or explicit `execution: "shared"` such as workspace file tools which coordinate via `file_locks.py`).
- **`exclusive`:** waits for all preceding calls in the batch and blocks subsequent calls (`writes: true` default unless overridden).
- **Unresolvable tool name:** the entire batch runs serially.

### Tool-owned prompt guidance (`prompt_guidelines`)

Active core tools and **trusted** skills (`skills.grants_capability(info)`) can declare `prompt_guidelines: list[str]`, rendered into `<tool_guidance>` when active (workspace skills and MCP tools never contribute; provenance is attributed by owner, not tool name). Mid-turn `tool_search` or `get_tools(ctx)` refreshes update `<deferred_tools>` and `<tool_guidance>` in place via `ContextComposer.update_iteration_tools()`.

### Tool usage telemetry

`tool_telemetry.py` (`telemetry.tool_usage_enabled: true`) appends metadata-only records (`timestamp`, `conv_id`, `tool`, `source`, `source_detail`, `outcome`, `duration_ms`, `input_bytes`, `output_bytes` — never args or bodies) to `workspace/tool_usage.jsonl` using `ToolResult.status` (`ToolStatus`). Inspect with `make tool-usage-report`.

## Configuration

Tool timeouts default to `TOOL_TIMEOUT_SEC` (180s) with per-definition overrides; budgets and priorities live under the `agent` group — see the [Configuration Reference](../setup/config.md).

## See also

- [Shell](shell.md)
- [Tool Priority](tool-priority.md)
- [Tool Search](tool-search.md)
- [MCP Servers](mcp-servers.md)
- Tests: [`tests/test_tools.py`](../../tests/test_tools.py), [`tests/test_tool_execution.py`](../../tests/test_tool_execution.py)

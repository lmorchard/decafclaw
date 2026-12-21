# Configuration Reference

DecafClaw resolves configuration in priority order (first non-empty wins):

1. **Environment variables** (or `.env`; set `DECACLAW_LOAD_DOTENV=0` to skip `.env` import)
2. **Config file** (`data/{agent_id}/config.json`)
3. **Dataclass defaults** (`src/decafclaw/config.py`, `src/decafclaw/config_types.py`)

List fields accept comma-separated strings (`a,b`) or JSON arrays (`["a","b"]`) from env vars; dict fields accept JSON objects (`{"k": v}`).

## How it works

Resolution is per-field and happens at startup and hot-reload: dataclass defaults in `config.py`/`config_types.py`, overridden by `data/{agent_id}/config.json`, overridden by environment variables (highest). The config watcher reloads on change, and the `decafclaw config` CLI reads and writes the resolved view.

## CLI tool

```bash
decafclaw config show              # all resolved values (secrets masked); shortcut: make config
decafclaw config show <group>      # filter by group or top-level scalar
decafclaw config show --reveal     # unmask secret values
decafclaw config get <dotted.key>  # single value
decafclaw config set <dotted.key> <value>
decafclaw config import [.env]     # migrate .env entries into config.json

decafclaw mode                     # print the effective global run mode
decafclaw mode set <mode>          # validate, persist run_mode, print the stored value
decafclaw mode --json              # {"run_mode": "..."} for machine read-back
```

`decafclaw mode set` validates the value through the run-mode contract
(`auto`, `supervised`, `manual`) and exits 1 without touching `config.json`
on anything else; `decafclaw config set run_mode <value>` applies the same
validation. A running daemon picks up a `config.json` edit through the config
watcher without a restart, appends a `config-reload` transition record to
`workspace/telemetry/run_mode.jsonl` (see [data layout](data-layout.md)), and
the `ready` lifecycle announcement carries the effective `run_mode`.

## Top-level fields

| Field | Type | Default | Env Var | Description |
|-------|------|---------|---------|-------------|
| `default_model` | str | `""` | `DECAFCLAW_DEFAULT_MODEL` / `DEFAULT_MODEL` | Default `model_configs` key |
| `auxiliary_model` | str | `""` | `DECAFCLAW_AUXILIARY_MODEL` / `AUXILIARY_MODEL` | Background model for compaction, titling, judge fallback |
| `extra_skill_paths` | list[str] | `[]` | `EXTRA_SKILL_PATHS` | Additional skill directories or direct skill paths |
| `extra_agent_paths` | list[str] | `[]` | `EXTRA_AGENT_PATHS` | Additional agent-profile directories (`agents/<name>.md`); resolved like `extra_skill_paths`. See [Agent Profiles](../agents/profiles.md) |
| `skills_always_loaded` | list[str] | `[]` | `SKILLS_ALWAYS_LOADED` | Trusted-tier skills to always load at startup |
| `trusted_workspace_skills` | list[str] | `[]` | `TRUSTED_WORKSPACE_SKILLS` | Workspace skill names promoted for scheduled turns |
| `max_tool_output_bytes` | int \| null | `51200` | `MAX_TOOL_OUTPUT_BYTES` | Tool output preview byte cap (`null` disables) |
| `max_tool_output_lines` | int | `2000` | `MAX_TOOL_OUTPUT_LINES` | Tool output preview line cap |
| `max_tool_output_disk_bytes` | int | `10485760` | `MAX_TOOL_OUTPUT_DISK_BYTES` | Disk cap (10 MB) for spilled `tool_outputs/` artifacts |
| `max_file_share_bytes` | int | `26214400` | `MAX_FILE_SHARE_BYTES` | Max file size (25 MB) for `file_share` |
| `run_mode` | str | `"auto"` | `DECAFCLAW_RUN_MODE` / `RUN_MODE` | Unattended-work trust dial: `"auto"` (default — schedules dispatch themselves, pipelines may land gated work), `"supervised"` (autonomous planning/coding/testing, operator barrier before landing), or `"manual"` (nothing runs unattended). Per-pipeline (`run-mode:` in a schedule file's frontmatter) and per-skill (`run-mode:` in a `SKILL.md`) overrides resolve over this default — pipeline first, then the most restrictive skill override — see [Schedules — Run-mode overrides](../behavior/schedules.md#run-mode-overrides--2654). See [run_mode.py](../../src/decafclaw/run_mode.py) |

## Config groups

### `llm` (legacy)

Prefer `providers` + `model_configs`. Auto-migrates in memory to a `"default"` `openai-compat` provider when `providers` is empty.

| Field | Type | Default | Env Var | Secret |
|-------|------|---------|---------|--------|
| `url` | str | `""` | `LLM_URL` | |
| `model` | str | `""` | `LLM_MODEL` | |
| `api_key` | str | `""` | `LLM_API_KEY` | yes |
| `streaming` | bool | `true` | `LLM_STREAMING` | |
| `timeout` | int | `300` | `LLM_TIMEOUT` | |
| `context_window_size` | int | `0` | `LLM_CONTEXT_WINDOW_SIZE` | |

### `providers` & `model_configs`

Named provider connections and model policies. See [LLM Providers](providers.md) and [Model Selection](model-selection.md).

### `agent`

`data_home` and `id` resolve from env only (bootstrap).

| Field | Type | Default | Env Var |
|-------|------|---------|---------|
| `data_home` | str | `./data` | `DATA_HOME` |
| `id` | str | `decafclaw` | `AGENT_ID` |
| `user_id` | str | `user` | `AGENT_USER_ID` |
| `max_tool_iterations` | int | `200` | `MAX_TOOL_ITERATIONS` |
| `max_concurrent_tools` | int | `5` | `MAX_CONCURRENT_TOOLS` |
| `max_message_length` | int | `50000` | `MAX_MESSAGE_LENGTH` |
| `tool_context_budget_pct` | float | `0.10` | `TOOL_CONTEXT_BUDGET_PCT` |
| `tool_context_budget_max_tokens` | int | `20000` | `TOOL_CONTEXT_BUDGET_MAX_TOKENS` |
| `critical_tools` | list[str] | `[]` | `CRITICAL_TOOLS` |
| `child_max_tool_iterations` | int | `10` | `CHILD_MAX_TOOL_ITERATIONS` |
| `child_timeout_sec` | int | `300` | `CHILD_TIMEOUT_SEC` |
| `max_parallel_delegates` | int | `3` | `MAX_PARALLEL_DELEGATES` |
| `max_tasks_per_delegate_call` | int | `10` | `MAX_TASKS_PER_DELEGATE_CALL` |
| `delegate_prefix_stagger_sec` | float | `60.0` | `DELEGATE_PREFIX_STAGGER_SEC` |
| `tool_timeout_sec` | int | `180` | `TOOL_TIMEOUT_SEC` |
| `tool_error_budget` | int | `3` | `TOOL_ERROR_BUDGET` |
| `tool_breaker_cooldown_sec` | int | `60` | `TOOL_BREAKER_COOLDOWN_SEC` |
| `confirmation_timeout_sec` | int \| null | `null` | `CONFIRMATION_TIMEOUT_SEC` |
| `turn_on_new_message` | str | `queue` | `AGENT_TURN_ON_NEW_MESSAGE` |
| `show_context_status` | bool | `true` | `SHOW_CONTEXT_STATUS` |
| `auto_refresh_skills` | bool | `true` | `AUTO_REFRESH_SKILLS` |
| `preemptive_search.enabled` | bool | `true` | *(no env var)* |
| `preemptive_search.max_matches` | int | `10` | *(no env var)* |

### `mattermost`

Set `MATTERMOST_ENABLED=false` to run the web gateway without connecting to Mattermost.

| Field | Type | Default | Env Var | Secret |
|-------|------|---------|---------|--------|
| `enabled` | bool | `true` | `MATTERMOST_ENABLED` | |
| `url` | str | `""` | `MATTERMOST_URL` | |
| `token` | str | `""` | `MATTERMOST_TOKEN` | yes |
| `bot_username` | str | `""` | `MATTERMOST_BOT_USERNAME` | |
| `ignore_bots` | bool | `true` | `MATTERMOST_IGNORE_BOTS` | |
| `ignore_webhooks` | bool | `false` | `MATTERMOST_IGNORE_WEBHOOKS` | |
| `debounce_ms` | int | `1000` | `MATTERMOST_DEBOUNCE_MS` | |
| `cooldown_ms` | int | `1000` | `MATTERMOST_COOLDOWN_MS` | |
| `require_mention` | bool | `true` | `MATTERMOST_REQUIRE_MENTION` | |
| `user_rate_limit_ms` | int | `500` | `MATTERMOST_USER_RATE_LIMIT_MS` | |
| `channel_blocklist` | list[str] | `[]` | `MATTERMOST_CHANNEL_BLOCKLIST` | |
| `circuit_breaker_max` | int | `10` | `MATTERMOST_CIRCUIT_BREAKER_MAX` | |
| `circuit_breaker_window_sec` | int | `30` | `MATTERMOST_CIRCUIT_BREAKER_WINDOW_SEC` | |
| `circuit_breaker_pause_sec` | int | `60` | `MATTERMOST_CIRCUIT_BREAKER_PAUSE_SEC` | |
| `enable_emoji_confirms` | bool | `true` | `MATTERMOST_ENABLE_EMOJI_CONFIRMS` | |
| `stream_throttle_ms` | int | `200` | `MATTERMOST_STREAM_THROTTLE_MS` / `LLM_STREAM_THROTTLE_MS` | |

### `linkding`

Connection to the user's self-hosted [Linkding](https://linkding.link/)
bookmark service, used by the `linkding_save` tool and the sidecar's
`POST /api/browser/linkding/save` route. See
[Linkding Save](../behavior/linkding-save.md).

| Field | Type | Default | Env Var | Secret |
|-------|------|---------|---------|--------|
| `url` | str | `""` | `LINKDING_URL` | |
| `token` | str | `""` | `LINKDING_TOKEN` | yes |
| `timeout_sec` | float | `10.0` | `LINKDING_TIMEOUT_SEC` | |

### `http` & `terminal`

| Group.Field | Type | Default | Env Var | Secret |
|-------------|------|---------|---------|--------|
| `http.enabled` | bool | `false` | `HTTP_ENABLED` | |
| `http.host` | str | `0.0.0.0` | `HTTP_HOST` | |
| `http.port` | int | `18880` | `HTTP_PORT` | |
| `http.secret` | str | `""` | `HTTP_SECRET` | yes |
| `http.base_url` | str | `""` | `HTTP_BASE_URL` | |
| `http.allowed_origins` | list[str] | `[]` | `HTTP_ALLOWED_ORIGINS` | |
| `http.max_upload_bytes` | int | `104857600` | `HTTP_MAX_UPLOAD_BYTES` | |
| `http.max_image_embed_bytes` | int | `5242880` | `HTTP_MAX_IMAGE_EMBED_BYTES` | |
| `http.image_embed_max_dimension` | int | `2048` | `HTTP_IMAGE_EMBED_MAX_DIMENSION` | |
| `http.browser_bridge_timeout_sec` | float | `10.0` | `HTTP_BROWSER_BRIDGE_TIMEOUT_SEC` | |
| `http.stream_frame_interval_ms` | int | `50` | `HTTP_STREAM_FRAME_INTERVAL_MS` | |
| `terminal.enabled` | bool | `true` | `TERMINAL_ENABLED` | |
| `terminal.buffer_bytes` | int | `10485760` | `TERMINAL_BUFFER_BYTES` | |
| `terminal.default_cwd` | str \| null | `null` | `TERMINAL_DEFAULT_CWD` | |
| `terminal.allowed_cwd_roots` | list[str] | `[]` | `TERMINAL_ALLOWED_CWD_ROOTS` | |
| `terminal.shell_override` | str \| null | `null` | `TERMINAL_SHELL_OVERRIDE` | |
| `terminal.max_sessions_per_conv` | int | `8` | `TERMINAL_MAX_SESSIONS_PER_CONV` | |

See [Web UI](../interfaces/web-ui.md), [HTTP Server](../interfaces/http-server.md), and [Web Terminal](../interfaces/web-terminal.md).

### `compaction`, `cleanup`, `image_budget`, `notes`

See [Context Composer](../architecture/context-composer.md), [Conversations](../memory/conversations.md), and [Notes](../memory/notes.md).

| Group.Field | Type | Default | Env Var | Secret |
|-------------|------|---------|---------|--------|
| `compaction.url` / `model` | str | `""` | `COMPACTION_LLM_URL` / `COMPACTION_LLM_MODEL` | |
| `compaction.api_key` | str | `""` | `COMPACTION_LLM_API_KEY` | yes |
| `compaction.max_tokens` | int | `100000` | `COMPACTION_MAX_TOKENS` | |
| `compaction.llm_max_tokens` | int | `0` | `COMPACTION_LLM_MAX_TOKENS` | |
| `compaction.threshold_ratio` | float \| null | `null` | `COMPACTION_THRESHOLD_RATIO` | |
| `compaction.eager_threshold_ratio` | float \| null | `null` | `COMPACTION_EAGER_THRESHOLD_RATIO` | Eager background compaction watermark (#2662): when a turn settles above `ratio × threshold` (but below the hard threshold), a summary is staged out-of-band and adopted by the next over-threshold `maybe_compact` if the history prefix still matches. Valid range `(0, 1]`; `null` disables |
| `compaction.preserve_turns` | int | `2` | `COMPACTION_PRESERVE_TURNS` | |
| `compaction.memory_sweep_enabled` | bool | `true` | `COMPACTION_MEMORY_SWEEP_ENABLED` | |
| `compaction.memory_sweep_timeout_sec` | float | `60.0` | `COMPACTION_MEMORY_SWEEP_TIMEOUT_SEC` | Bound on the awaited pre-compaction sweep (#2446); `<= 0` disables the bound, a timeout is logged and compaction proceeds |
| `compaction.decisions_enabled` | bool | `true` | `COMPACTION_DECISIONS_ENABLED` | |
| `compaction.decisions_max_per_category` | int | `30` | `COMPACTION_DECISIONS_MAX_PER_CATEGORY` | |
| `compaction.idle_timeout_sec` | float | `0.0` | `COMPACTION_IDLE_TIMEOUT_SEC` | Opt-in idle auto-compaction (#2736): when `> 0`, a background sweep compacts conversations whose last settled turn is older than this and whose size exceeds the floors. `0` disables |
| `compaction.idle_min_tokens` | int | `0` | `COMPACTION_IDLE_MIN_TOKENS` | Minimum estimated history tokens for idle compaction (`0` = no floor); tiny chats are never compacted just for sitting idle |
| `compaction.idle_min_messages` | int | `0` | `COMPACTION_IDLE_MIN_MESSAGES` | Minimum message count for idle compaction (`0` = no floor) |
| `compaction.idle_sweep_interval_sec` | float | `60.0` | `COMPACTION_IDLE_SWEEP_INTERVAL_SEC` | How often the idle sweep scans tracked conversations (clamped to `>= 1`) |
| `cleanup.enabled` | bool | `true` | `CLEANUP_ENABLED` | |
| `cleanup.preserve_prompt_cache` | bool | `true` | `CLEANUP_PRESERVE_PROMPT_CACHE` | |
| `cleanup.min_turn_age` | int | `2` | `CLEANUP_MIN_TURN_AGE` | |
| `cleanup.min_size_bytes` | int | `1024` | `CLEANUP_MIN_SIZE_BYTES` | |
| `cleanup.excerpt_chars` | int | `600` | `CLEANUP_EXCERPT_CHARS` | Head+tail characters retained on cleared tool results (#2440); `0` disables |
| `cleanup.preserve_tools` | list[str] | `["activate_skill", "checklist_*"]` | `CLEANUP_PRESERVE_TOOLS` | |
| `cleanup.prune_resolved_errors` | bool | `true` | `CLEANUP_PRUNE_RESOLVED_ERRORS` | |
| `cleanup.prune_resolved_same_args_only` | bool | `false` | `CLEANUP_PRUNE_RESOLVED_SAME_ARGS_ONLY` | |
| `cleanup.prune_superseded_reads` | bool | `true` | `CLEANUP_PRUNE_SUPERSEDED_READS` | |
| `image_budget.providers` | dict | `{}` | `IMAGE_BUDGET_PROVIDERS` | |
| `image_budget.tool_result_max_images` | int \| null | `2` | `IMAGE_BUDGET_TOOL_RESULT_MAX_IMAGES` | Rolling retention for tool-result screenshots (#2694); `null` disables, `0` omits all |
| `notes.enabled` | bool | `true` | `NOTES_ENABLED` | |
| `notes.max_entry_chars` | int | `1024` | `NOTES_MAX_ENTRY_CHARS` | |
| `notes.context_max_entries` | int | `20` | `NOTES_CONTEXT_MAX_ENTRIES` | |
| `notes.context_max_chars` | int | `4096` | `NOTES_CONTEXT_MAX_CHARS` | |
| `notes.max_total_entries` | int | `1000` | `NOTES_MAX_TOTAL_ENTRIES` | |

### `vault`, `vault_guide`, `vault_retrieval`, `recent_journal`, `memory`, `relevance`, `importance`, `embedding`

See [Vault](../memory/vault.md), [Semantic Search](../memory/semantic-search.md), and [Context Composer](../architecture/context-composer.md).

| Group.Field | Type | Default | Env Var | Secret |
|-------------|------|---------|---------|--------|
| `vault.vault_path` | str | `workspace/vault/` | `VAULT_VAULT_PATH` | |
| `vault.agent_folder` | str | `agent/` | `VAULT_AGENT_FOLDER` | |
| `vault.recent_changes_limit` | int | `50` | `VAULT_RECENT_CHANGES_LIMIT` | |
| `vault.user_writable_paths` | list[str] | `[]` | `VAULT_USER_WRITABLE_PATHS` | |
| `vault_guide.enabled` | bool | `true` | `VAULT_GUIDE_ENABLED` | |
| `vault_guide.path` | str | `AGENTS.md` | `VAULT_GUIDE_PATH` | |
| `vault_guide.max_tokens` | int | `2000` | `VAULT_GUIDE_MAX_TOKENS` | |
| `vault_retrieval.enabled` | bool | `true` | `VAULT_RETRIEVAL_ENABLED` / `MEMORY_CONTEXT_ENABLED` | |
| `vault_retrieval.similarity_threshold` | float | `0.3` | `VAULT_RETRIEVAL_SIMILARITY_THRESHOLD` | |
| `vault_retrieval.max_results` | int | `5` | `VAULT_RETRIEVAL_MAX_RESULTS` | |
| `vault_retrieval.max_tokens` | int | `4000` | `VAULT_RETRIEVAL_MAX_TOKENS` | |
| `vault_retrieval.show_in_ui` | bool | `true` | `VAULT_RETRIEVAL_SHOW_IN_UI` | |
| `vault_retrieval.mode` | RetrievalMode | `always` | `VAULT_RETRIEVAL_MODE` | |
| `vault_retrieval.headline_summary_max_chars` | int | `120` | `VAULT_RETRIEVAL_HEADLINE_SUMMARY_MAX_CHARS` | |
| `vault_retrieval.tapered_top_n_detailed` | int | `1` | `VAULT_RETRIEVAL_TAPERED_TOP_N_DETAILED` | |
| `vault_retrieval.tapered_summary_max_chars` | int | `140` | `VAULT_RETRIEVAL_TAPERED_SUMMARY_MAX_CHARS` | |
| `vault_retrieval.hybrid_enabled` | bool | `true` | `VAULT_RETRIEVAL_HYBRID_ENABLED` | |
| `vault_retrieval.rrf_k` | int | `60` | `VAULT_RETRIEVAL_RRF_K` | |
| `vault_retrieval.fts_weight` | float | `1.0` | `VAULT_RETRIEVAL_FTS_WEIGHT` | |
| `vault_retrieval.vector_weight` | float | `1.0` | `VAULT_RETRIEVAL_VECTOR_WEIGHT` | |
| `vault_retrieval.hybrid_candidates` | int | `20` | `VAULT_RETRIEVAL_HYBRID_CANDIDATES` | |
| `recent_journal.enabled` | bool | `true` | `RECENT_JOURNAL_ENABLED` | |
| `recent_journal.max_hours` | int | `24` | `RECENT_JOURNAL_MAX_HOURS` | |
| `recent_journal.max_entries` | int | `5` | `RECENT_JOURNAL_MAX_ENTRIES` | |
| `recent_journal.max_tokens` | int | `1024` | `RECENT_JOURNAL_MAX_TOKENS` | |
| `memory.standing_models` | list[str] | `[]` | `MEMORY_STANDING_MODELS` | |
| `memory.standing_models_max_tokens` | int | `400` | `MEMORY_STANDING_MODELS_MAX_TOKENS` | |
| `relevance.w_similarity` / `w_recency` / `w_importance` | float | `0.625` / `0.375` / `0.0` | `RELEVANCE_W_*` | |
| `relevance.recency_decay_rate` | float | `0.99` | `RELEVANCE_RECENCY_DECAY_RATE` | |
| `relevance.min_composite_score` | float | `0.65` | `RELEVANCE_MIN_COMPOSITE_SCORE` | |
| `relevance.graph_expansion_enabled` | bool | `true` | `RELEVANCE_GRAPH_EXPANSION_ENABLED` | |
| `relevance.graph_expansion_similarity_discount` | float | `0.7` | `RELEVANCE_GRAPH_EXPANSION_SIMILARITY_DISCOUNT` | |
| `importance.w_retrieval` / `w_inbound` / `w_reference` | float | `0.0` / `1.0` / `0.0` | `IMPORTANCE_W_*` | |
| `embedding.model` | str | `text-embedding-004` | `EMBEDDING_MODEL` | |
| `embedding.provider` | str | `""` | `EMBEDDING_PROVIDER` | |
| `embedding.url` | str | (from `llm`) | `EMBEDDING_URL` | |
| `embedding.api_key` | str | (from `llm`) | `EMBEDDING_API_KEY` | yes |
| `embedding.search_strategy` | str | `substring` | `EMBEDDING_SEARCH_STRATEGY` / `MEMORY_SEARCH_STRATEGY` | |
| `embedding.dimensions` | int | `768` | `EMBEDDING_DIMENSIONS` | |
| `embedding.fastembed_worker_idle_timeout_sec` | float | `300` | `EMBEDDING_FASTEMBED_WORKER_IDLE_TIMEOUT_SEC` | |
| `embedding.fastembed_worker_max_rss_mb` | int | `0` (disabled) | `EMBEDDING_FASTEMBED_WORKER_MAX_RSS_MB` | |

### `shell`

See [Shell Execution & Approval](../tools/shell.md) and [Deployment](deployment.md#shell-command-limits).

| Field | Type | Default | Env Var |
|-------|------|---------|---------|
| `aux_approval_enabled` | bool | `false` | `SHELL_AUX_APPROVAL_ENABLED` |
| `aux_approval_model` | str | `""` | `SHELL_AUX_APPROVAL_MODEL` |
| `scope_rules_enabled` | bool | `true` | `SHELL_SCOPE_RULES_ENABLED` |
| `scope_rule_min_approvals` | int | `2` | `SHELL_SCOPE_RULE_MIN_APPROVALS` |
| `scope_rule_max_denials` | int | `0` | `SHELL_SCOPE_RULE_MAX_DENIALS` |
| `read_only_enabled` | bool | `true` | `SHELL_READ_ONLY_ENABLED` |
| `activity_window` | int | `50` | `SHELL_ACTIVITY_WINDOW` |
| `opaque_arg_commands` | list[str] | `[]` | `SHELL_OPAQUE_ARG_COMMANDS` |
| `read_only_allowed_roots` | list[str] | `[]` | `SHELL_READ_ONLY_ALLOWED_ROOTS` |
| `foreground_wait_budget_sec` | float \| null | `null` | `SHELL_FOREGROUND_WAIT_BUDGET_SEC` |
| `max_runtime_sec` | float | `30.0` | `SHELL_MAX_RUNTIME_SEC` |
| `resource_limits_enabled` | bool | `true` | `SHELL_RESOURCE_LIMITS_ENABLED` |
| `memory_max` | str | `40%` | `SHELL_MEMORY_MAX` |
| `memory_high` | str | `""` | `SHELL_MEMORY_HIGH` |
| `memory_swap_max` | str | `0` | `SHELL_MEMORY_SWAP_MAX` |
| `cpu_weight` | int \| null | `50` | `SHELL_CPU_WEIGHT` |
| `tasks_max` | int \| null | `512` | `SHELL_TASKS_MAX` |

`read_only_allowed_roots` is an operator-only allowlist of directories outside
the workspace that provably read-only shell commands may inspect (#2290). `~`
and environment variables are expanded and symlinks resolved at check time.
Native `workspace_*` file tools stay confined to `workspace_path`. Built-in
secret names (`.env`, `*.token`, `*.key`, `*.pem`, `.git/config`, `secrets/`,
`keys/`, `identity.json`, ...) and `secret_policy.refuse_paths` still block
reads inside an allowed root; mutating commands are not exempt from approval.

### `reflection`, `loop_breaker`, `reminders`, `lifecycle`, `workflow`, `resume`

See [Self-Reflection](../behavior/reflection.md), [Loop Breaker](../behavior/loop-breaker.md), [Scoped Reminders](../behavior/reminders.md), [Extensions](../architecture/extensions.md), [Workflow Replay Engine](../behavior/workflows.md), and [Background Wake — interrupted-turn resume](../behavior/background-wake.md#interrupted-turn-resume-2664).

Self-reflection is opt-in (#2580): `reflection.enabled` defaults to `false`, and the `reflection` extension is not seeded by default — add an `extensions.reflection` entry to mount the judge hook.

| Group.Field | Type | Default | Env Var | Secret |
|-------------|------|---------|---------|--------|
| `reflection.enabled` | bool | `false` | `REFLECTION_ENABLED` | |
| `reflection.url` / `model` | str | `""` | `REFLECTION_URL` / `REFLECTION_MODEL` | |
| `reflection.verifier_model` | str | `""` | `REFLECTION_VERIFIER_MODEL` | |
| `reflection.api_key` | str | `""` | `REFLECTION_API_KEY` | yes |
| `reflection.max_retries` | int | `2` | `REFLECTION_MAX_RETRIES` | |
| `reflection.visibility` | str | `hidden` | `REFLECTION_VISIBILITY` | |
| `reflection.max_tool_result_len` | int | `2000` | `REFLECTION_MAX_TOOL_RESULT_LEN` | |
| `reflection.grounding_check` | bool | `false` | `REFLECTION_GROUNDING_CHECK` | |
| `reflection.pre_write_safety_judge` | bool | `false` | `REFLECTION_PRE_WRITE_SAFETY_JUDGE` | |
| `loop_breaker.enabled` | bool | `true` | `LOOP_BREAKER_ENABLED` | |
| `loop_breaker.repeat_threshold` | int | `3` | `LOOP_BREAKER_REPEAT_THRESHOLD` | |
| `loop_breaker.error_threshold` | int | `4` | `LOOP_BREAKER_ERROR_THRESHOLD` | |
| `loop_breaker.error_window` | int | `6` | `LOOP_BREAKER_ERROR_WINDOW` | |
| `loop_breaker.exempt_tools` | tuple[str, ...] | `("wait", "shell_background_status", "ssh_background_status")` | `LOOP_BREAKER_EXEMPT_TOOLS` | |
| `reminders.enabled` | bool | `false` | `REMINDERS_ENABLED` | |
| `reminders.max_matches_per_rule` | int | `3` | `REMINDERS_MAX_MATCHES_PER_RULE` | |
| `reminders.max_per_turn` | int | `2` | `REMINDERS_MAX_PER_TURN` | |
| `lifecycle.pre_compose_timeout` | float | `0.3` | `LIFECYCLE_PRE_COMPOSE_TIMEOUT` | |
| `lifecycle.pre_compose_token_ceiling` | int | `300` | `LIFECYCLE_PRE_COMPOSE_TOKEN_CEILING` | |
| `lifecycle.pre_compaction_timeout` | float | `2.0` | `LIFECYCLE_PRE_COMPACTION_TIMEOUT` | |
| `workflow.max_resume_attempts` | int | `3` | `WORKFLOW_MAX_RESUME_ATTEMPTS` | |
| `resume.enabled` | bool | `false` | `RESUME_ENABLED` | |
| `resume.max_resume_attempts` | int | `3` | `RESUME_MAX_RESUME_ATTEMPTS` | |
| `resume.max_age_hours` | int | `24` | `RESUME_MAX_AGE_HOURS` | |

### `schedules`, `pre_script`, `restart`, `background`, `file_watch`

See [Scheduled Tasks](../behavior/schedules.md), [Deployment](deployment.md), and [Background Wake](../behavior/background-wake.md).

| Group.Field | Type | Default | Env Var |
|-------------|------|---------|---------|
| `schedules.enabled` | bool | `true` | `SCHEDULES_ENABLED` |
| `schedules.max_concurrent_tasks` | int | `2` | `SCHEDULES_MAX_CONCURRENT_TASKS` |
| `schedules.stage_concurrency` | int | `2` | `SCHEDULES_STAGE_CONCURRENCY` |
| `pre_script.enabled` | bool | `true` | `PRE_SCRIPT_ENABLED` |
| `pre_script.timeout_sec` | float | `60.0` | `PRE_SCRIPT_TIMEOUT_SEC` |
| `restart.on_idle_max_wait_sec` | float | `120.0` | `RESTART_ON_IDLE_MAX_WAIT_SEC` |
| `background.default_max_lifetime_sec` | float | `3600` | `BACKGROUND_DEFAULT_MAX_LIFETIME_SEC` |
| `background.default_completion_tail_lines` | int | `50` | `BACKGROUND_DEFAULT_COMPLETION_TAIL_LINES` |
| `background.wake_max_per_window` | int | `20` | `BACKGROUND_WAKE_MAX_PER_WINDOW` |
| `background.wake_window_sec` | int | `60` | `BACKGROUND_WAKE_WINDOW_SEC` |
| `file_watch.enabled` | bool | `true` | `FILE_WATCH_ENABLED` |
| `file_watch.poll_interval_sec` | float | `1.0` | `FILE_WATCH_POLL_INTERVAL_SEC` |
| `file_watch.max_timeout_sec` | int | `86400` | `FILE_WATCH_MAX_TIMEOUT_SEC` |
| `file_watch.max_watches_per_conversation` | int | `16` | `FILE_WATCH_MAX_WATCHES_PER_CONVERSATION` |
| `file_watch.notify_on_timeout` | bool | `false` | `FILE_WATCH_NOTIFY_ON_TIMEOUT` |

### `triggers`

See [External Triggers](../behavior/triggers.md).

| Group.Field | Type | Default | Env Var |
|-------------|------|---------|---------|
| `triggers.enabled` | bool | `true` | `TRIGGERS_ENABLED` |
| `triggers.poll_interval_sec` | float | `1.0` | `TRIGGERS_POLL_INTERVAL_SEC` |
| `triggers.max_payload_bytes` | int | `65536` | `TRIGGERS_MAX_PAYLOAD_BYTES` |
| `triggers.max_attempts` | int | `3` | `TRIGGERS_MAX_ATTEMPTS` |
| `triggers.max_concurrent_deliveries` | int | `4` | `TRIGGERS_MAX_CONCURRENT_DELIVERIES` |

### `mise` & `work_items`

See [Mise en Place](../behavior/mise.md) and [Work Items](../behavior/work-items.md).

| Group.Field | Type | Default | Env Var |
|-------------|------|---------|---------|
| `mise.enabled` | bool | `true` | `MISE_ENABLED` |
| `mise.probe_timeout_sec` | float | `5.0` | `MISE_PROBE_TIMEOUT_SEC` |
| `mise.max_concurrency` | int | `8` | `MISE_MAX_CONCURRENCY` |
| `mise.cache_ttl_sec` | float | `60.0` | `MISE_CACHE_TTL_SEC` |
| `work_items.adapters` | list[dict] | `[]` | *(no env var — config.json only)* |
| `work_items.sync_timeout_sec` | float | `4.0` | `WORK_ITEMS_SYNC_TIMEOUT_SEC` |

### `notifications` & `email`

See [Notifications](../behavior/notifications.md) and [Email](../behavior/email.md).

| Group.Field | Type | Default | Env Var | Secret |
|-------------|------|---------|---------|--------|
| `notifications.retention_days` | int | `30` | `NOTIFICATIONS_RETENTION_DAYS` | |
| `notifications.channels.mattermost_dm.enabled` | bool | `false` | `NOTIFICATIONS_CHANNELS_MATTERMOST_DM_ENABLED` | |
| `notifications.channels.mattermost_dm.recipient_username` | str | `""` | `NOTIFICATIONS_CHANNELS_MATTERMOST_DM_RECIPIENT_USERNAME` | |
| `notifications.channels.mattermost_dm.min_priority` | str | `high` | `NOTIFICATIONS_CHANNELS_MATTERMOST_DM_MIN_PRIORITY` | |
| `notifications.channels.mattermost_dm.delivery` | str | `deferred` | `NOTIFICATIONS_CHANNELS_MATTERMOST_DM_DELIVERY` | |
| `notifications.channels.mattermost_dm.escalate_after_sec` | float | `60.0` | `NOTIFICATIONS_CHANNELS_MATTERMOST_DM_ESCALATE_AFTER_SEC` | |
| `notifications.channels.email.enabled` | bool | `false` | `NOTIFICATIONS_CHANNELS_EMAIL_ENABLED` | |
| `notifications.channels.email.recipient_addresses` | list[str] | `[]` | `NOTIFICATIONS_CHANNELS_EMAIL_RECIPIENT_ADDRESSES` | |
| `notifications.channels.email.min_priority` | str | `high` | `NOTIFICATIONS_CHANNELS_EMAIL_MIN_PRIORITY` | |
| `notifications.channels.email.delivery` | str | `deferred` | `NOTIFICATIONS_CHANNELS_EMAIL_DELIVERY` | |
| `notifications.channels.email.escalate_after_sec` | float | `60.0` | `NOTIFICATIONS_CHANNELS_EMAIL_ESCALATE_AFTER_SEC` | |
| `notifications.channels.ntfy.enabled` | bool | `false` | `NOTIFICATIONS_CHANNELS_NTFY_ENABLED` | |
| `notifications.channels.ntfy.server_url` | str | `https://ntfy.sh` | `NOTIFICATIONS_CHANNELS_NTFY_SERVER_URL` | |
| `notifications.channels.ntfy.topic` | str | `""` | `NOTIFICATIONS_CHANNELS_NTFY_TOPIC` | |
| `notifications.channels.ntfy.access_token` | str | `""` | `NOTIFICATIONS_CHANNELS_NTFY_ACCESS_TOKEN` | yes |
| `notifications.channels.ntfy.min_priority` | str | `low` | `NOTIFICATIONS_CHANNELS_NTFY_MIN_PRIORITY` | |
| `notifications.channels.ntfy.notify_on_confirmation` | bool | `true` | `NOTIFICATIONS_CHANNELS_NTFY_NOTIFY_ON_CONFIRMATION` | |
| `notifications.channels.ntfy.default_priority` | int | `1` | `NOTIFICATIONS_CHANNELS_NTFY_DEFAULT_PRIORITY` | |
| `notifications.channels.ntfy.confirmation_priority` | int | `3` | `NOTIFICATIONS_CHANNELS_NTFY_CONFIRMATION_PRIORITY` | |
| `notifications.channels.ntfy.delivery` | str | `deferred` | `NOTIFICATIONS_CHANNELS_NTFY_DELIVERY` | |
| `notifications.channels.ntfy.escalate_after_sec` | float | `60.0` | `NOTIFICATIONS_CHANNELS_NTFY_ESCALATE_AFTER_SEC` | |
| `notifications.channels.ntfy.confirmation_escalate_after_sec` | float | `60.0` | `NOTIFICATIONS_CHANNELS_NTFY_CONFIRMATION_ESCALATE_AFTER_SEC` | |
| `notifications.channels.vault_page.enabled` | bool | `true` | `NOTIFICATIONS_CHANNELS_VAULT_PAGE_ENABLED` | |
| `notifications.channels.vault_page.min_priority` | str | `low` | `NOTIFICATIONS_CHANNELS_VAULT_PAGE_MIN_PRIORITY` | |
| `notifications.channels.vault_page.folder` | str | `agent/pages/notifications` | `NOTIFICATIONS_CHANNELS_VAULT_PAGE_FOLDER` | |
| `email.enabled` | bool | `false` | `EMAIL_ENABLED` | |
| `email.smtp_host` / `smtp_port` | str / int | `""` / `587` | `EMAIL_SMTP_HOST` / `EMAIL_SMTP_PORT` | |
| `email.smtp_username` / `smtp_password` | str | `""` | `EMAIL_SMTP_USERNAME` / `EMAIL_SMTP_PASSWORD` | yes |
| `email.use_tls` | bool | `true` | `EMAIL_USE_TLS` | |
| `email.sender_address` | str | `""` | `EMAIL_SENDER_ADDRESS` | |
| `email.allowed_recipients` | list[str] | `[]` | `EMAIL_ALLOWED_RECIPIENTS` | |
| `email.max_attachment_bytes` | int | `10485760` | `EMAIL_MAX_ATTACHMENT_BYTES` | |

Note: when ntfy confirmation pushes are enabled and `agent.confirmation_timeout_sec` is set, config load rejects `confirmation_escalate_after_sec >= confirmation_timeout_sec`.

### `telemetry`, `audit_log`, `widgets`, `secret_policy`

See [Observability](../architecture/observability.md), [Metrics](../architecture/metrics.md), [Widgets](../interfaces/widgets.md), and [Data Layout](data-layout.md#secret-files).

| Group.Field | Type | Default | Env Var |
|-------------|------|---------|---------|
| `telemetry.retention_days` | int | `30` | `TELEMETRY_RETENTION_DAYS` |
| `telemetry.tool_usage_enabled` / `path` | bool / str | `true` / `tool_usage.jsonl` | `TELEMETRY_TOOL_USAGE_*` |
| `telemetry.reflection_metrics_enabled` / `path` | bool / str | `true` / `reflection/metrics.jsonl` | `TELEMETRY_REFLECTION_METRICS_*` |
| `telemetry.retrieval_enabled` / `path` | bool / str | `true` / `telemetry/retrieval.jsonl` | `TELEMETRY_RETRIEVAL_*` |
| `telemetry.loop_breaker_enabled` / `path` | bool / str | `true` / `telemetry/loop_breaker.jsonl` | `TELEMETRY_LOOP_BREAKER_*` |
| `telemetry.metrics_enabled` | bool | `true` | `TELEMETRY_METRICS_ENABLED` |
| `telemetry.otlp_endpoint` | str \| null | `null` | `TELEMETRY_OTLP_ENDPOINT` |
| `telemetry.otlp_service_name` | str | `decafclaw` | `TELEMETRY_OTLP_SERVICE_NAME` |
| `audit_log.enabled` | bool | `true` | `AUDIT_LOG_ENABLED` |
| `audit_log.path` | str | `audit.jsonl` | `AUDIT_LOG_PATH` |
| `audit_log.max_size_bytes` | int | `10485760` | `AUDIT_LOG_MAX_SIZE_BYTES` |
| `audit_log.max_backups` | int | `5` | `AUDIT_LOG_MAX_BACKUPS` |
| `widgets.map.tile_url` | str | OSM public tiles | `WIDGETS_MAP_TILE_URL` |
| `widgets.map.tile_attribution` | str | OSM attribution | `WIDGETS_MAP_TILE_ATTRIBUTION` |
| `widgets.map.max_zoom` | int | `19` | `WIDGETS_MAP_MAX_ZOOM` |
| `widgets.web_frame.allowed_origins` | list[str] | `[]` | `WIDGETS_WEB_FRAME_ALLOWED_ORIGINS` |
| `widgets.web_frame.allow_lan_and_tailnet` | bool | `true` | `WIDGETS_WEB_FRAME_ALLOW_LAN_AND_TAILNET` |
| `secret_policy.refuse_paths` | list[str] | `[]` | `SECRET_POLICY_REFUSE_PATHS` |
| `secret_policy.redact_paths` | list[str] | `[]` | `SECRET_POLICY_REDACT_PATHS` |
| `secret_policy.env_secret_keys` | list[str] | `[]` | `SECRET_POLICY_ENV_SECRET_KEYS` |
| `secret_policy.env_non_secret_keys` | list[str] | `[]` | `SECRET_POLICY_ENV_NON_SECRET_KEYS` |

The two `env_*_keys` lists correct which `env` config values are treated as secrets for tool-output scrubbing (#2607): by default only credential-shaped keys (`*_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`, `AUTH*`, ...) are secrets. `env_secret_keys` forces additional keys in; `env_non_secret_keys` exempts keys whose names look credential-shaped but hold ordinary config (an exemption wins a conflict).

The reflection-metrics subscriber is opt-in (#2581): it is wired only when `reflection.enabled` is true, so `reflection_metrics_enabled` alone mounts nothing and a default run writes zero rows. See [Self-Reflection — Metrics](../behavior/reflection.md#metrics).

### `logging`

Rotating file logs written next to the console stream (#451). The console
handler keeps the `LOG_LEVEL` behavior; the file handlers add triage files
under the agent data directory, all passed through a redacting formatter
that scrubs Bearer tokens, Slack tokens, JWT shapes, and long values assigned
near `token`/`key`/`secret` keywords before they reach disk.

| Group.Field | Type | Default | Env Var |
|-------------|------|---------|---------|
| `logging.dir` | str | `logs` | `LOGGING_DIR` |
| `logging.rotate_bytes` | int | `10485760` | `LOGGING_ROTATE_BYTES` |
| `logging.backup_count` | int | `5` | `LOGGING_BACKUP_COUNT` |
| `logging.redact_extra_patterns` | list[str] | `[]` | `LOGGING_REDACT_EXTRA_PATTERNS` |

- `logging.dir` resolves relative to the agent data directory
  (`data/{agent_id}/`); absolute paths are used as-is.
- Files: `agent.log` (INFO+, every logger), `errors.log` (WARNING+,
  triage-only), `mattermost.log` (only `decafclaw.mattermost*` loggers).
- `logging.redact_extra_patterns` adds regular expressions on top of the
  built-in shapes; each match is replaced with `[REDACTED]`.

### `skills`, `extensions`, `env`

- **`skills`**: freeform dict keyed by skill name; fields resolve through each skill's `SkillConfig` (`SKILLS_{NAME}_{FIELD}`, field `env_alias`, `config.skills`, default). See [Skills Overview](../skills/overview.md#skill-owned-config-skillconfig).
- **`extensions`**: `{enabled, type, options}` entries; default-on extensions are seeded automatically. See [Extensions](../architecture/extensions.md).
- **`env`**: string map applied to `os.environ` at startup and hot-reload (only for variables not already set by real env / `.env`).

## Config hot-reload

`src/decafclaw/config_watcher.py` watches `data/{agent_id}/config.json` and `mcp_servers.json` (shared filter with `make dev` via `_dev_filter.py`):

- **Requires restart** (`requires_restart: true` event + graceful exit): `http`, `mattermost`, `telemetry`, `schedules`, and `mcp_servers.json`.
- **Applied in place**: all other sections (`env` updates config-owned vars, `providers` rebuilds the provider registry and clears negative model-info caches, `extra_skill_paths` / `skills_always_loaded` / `trusted_workspace_skills` re-runs `rediscover_skills`). Malformed JSON writes are ignored until valid.

## Secrets & secret references

Store literal secrets in the external `.env` and reference them as `${VAR_NAME}` in `config.json` (`decafclaw.secrets`). Run `make migrate-secrets-dry` / `make migrate-secrets` to extract existing literals from `config.json` into `.env`.

## Separate config files

- `data/{agent_id}/mcp_servers.json` — MCP server definitions
- `data/{agent_id}/skill_permissions.json` — per-skill activation permissions
- `data/{agent_id}/shell_allow_patterns.json` — approved shell command patterns
- `data/{agent_id}/shell_scope_rules.jsonl` — global scope-keyed shell rules
- `data/{agent_id}/ssh_rules.jsonl` — SSH host rules
- `data/{agent_id}/reminders.json` — scoped tool reminders

## Configuration

Set values in any of the three layers: `decafclaw config set <dotted.key> <value>` (writes `config.json`), environment variables or `.env` (highest priority), or the dataclass defaults. The tables above list every field with its type, default, and env var.

## See also

- [Data Layout](data-layout.md)
- [Providers](providers.md)
- [Architecture Overview](../architecture/overview.md)
- Tests: [`tests/test_config.py`](../../tests/test_config.py), [`tests/test_config_cli.py`](../../tests/test_config_cli.py), [`tests/test_config_watcher.py`](../../tests/test_config_watcher.py)

# Context Composer

`ContextComposer` (`src/decafclaw/context_composer.py`) assembles the messages, tool definitions, token estimates, and diagnostics sent to the LLM each turn.

## What the agent sees

### System prompt

Assembled from markdown files at startup (admin files under `data/{agent_id}/` override bundled `src/decafclaw/prompts/`):

| Order | File | Source | Purpose |
|---|---|---|---|
| 1 | `AGENT.md` | Bundled or admin override | Behavioral core: identity, capabilities, tool/memory guidance |
| 2 | `USER.md` | Agent dir only | User-specific context (agent-updatable via `update_system_prompt`) |
| 3 | `CUSTOM.md` | Agent dir only | Custom standing instructions (agent-updatable via `update_system_prompt`) |

The bundled `AGENT.md` stays lean (#2383): it carries identity and behavioral
constraints with their reasons, but not tool mechanics — those live where they
are enforced (tool schemas, `<tool_guidance>` from `prompt_guidelines`, skill
bodies, the deferred-tool catalog) and are not restated in prose.
`checklist_create` is optional progress tracking for the sticky tracker, not a
mandated first move for multi-step tasks. One authoring precedence rule is
explicit because direct file writes otherwise win: creating or editing a
skill or `agents/<name>.md` profile must go through `skill-creator` /
`agent-creator`, not a write tool (#2562).

Each section is wrapped in XML delimiters during assembly (`load_system_prompt` in `prompts/__init__.py`, `build_deferred_list_text` in `tools/tool_registry.py`); empty sections emit no wrapper:

| Tag | Source | Gating |
|---|---|---|
| `<agent_role>` | `AGENT.md` | Always present |
| `<user_context>` | `USER.md` | Non-empty file in agent dir |
| `<custom_context>` | `CUSTOM.md` | Non-empty file in agent dir |
| `<skill_catalog>` | `build_catalog_text` (single-line `- **name**: summary`) | At least one discovered skill. Draft-staged skills (`status: draft`, #1280) are excluded from discovery, so they never reach the catalog; see [skills overview](../skills/overview.md#draft-staging-lifecycle-1280) |
| `<agent_catalog>` | `render_agent_catalog` (single-line `- name: description`) | At least one delegation-eligible (`subagent`/`all`) agent profile |
| `<loaded_skills>` | Always-loaded trusted skill bodies (`<skill name="…">`) | At least one always-loaded skill |
| `<deferred_tools>` | `build_deferred_list_text` (marks tripped tools `[degraded: repeated errors]`) | At least one deferred tool |
| `<tool_guidance>` | Active tools' `prompt_guidelines` | At least one active tool declares guidelines |
| `<tool_degradation>` | Tripped tool circuit breakers (`ctx.tools.tripped_tools`) | At least one tripped tool |
| `<mcp_catalog>` | `build_mcp_catalog_text` (one line per suppressed on-demand MCP server: name, description, tool count) | At least one suppressed `on_demand` MCP server has tools (#2381). A specialist turn's catalog follows its MCP grant: no declared servers means no block; declared servers limit the entries to themselves (#2605) |

Auxiliary prompt surfaces (`REFLECTION.md`, memory sweep, compaction full/incremental inputs) use the same `wrap_xml(tag, body)` convention (`<retrieved_context>`, `<prior_turn_tools>`, `<user_request>`, `<tool_results>`, `<assistant_response>`, `<messages_to_compact>`, `<decision_slice>`, `<previous_summary>`, `<new_messages>`).

### Context window layout

```
┌─────────────────────────────────────────┐
│ SYSTEM PROMPT                           │
│ - AGENT.md, USER.md, CUSTOM.md          │
│ - Skill catalog + always-loaded bodies  │
│ - Deferred tools, tool guidance         │
│ - HEAD slots: vault guide, standing,    │
│   voice style (replayed, not archived)  │
├─────────────────────────────────────────┤
│ TOOL DEFINITIONS (`tools` param)        │
├─────────────────────────────────────────┤
│ [CONVERSATION SUMMARY + decision slice] │  ← post-compaction
├─────────────────────────────────────────┤
│ CONVERSATION HISTORY                    │
│ - DELTA / TAIL slots                    │
│ - user / assistant / tool messages      │
│ - <activated_skills> (ephemeral)        │
│ - EPILOGUE hints (archived)             │
├─────────────────────────────────────────┤
│ WORKING MEMORY (this turn only)         │
│ - vault retrieval, recent journal,      │
│   scratchpad notes, recalled facts,     │
│   mise en place, [Context: ...]         │
└─────────────────────────────────────────┘
```

#### `PRE_COMPOSE` slots

`TurnLifecycle.PRE_COMPOSE` hooks return `ContextContribution` objects (`decafclaw.extensions`) mounted in fixed order:

| Slot | Position | Archived? |
|---|---|---|
| `HEAD` | After system prompt, before history | No (replayed statically for prompt cache stability) |
| `DELTA` | After archived history, before tail envelopes | Yes |
| `TAIL` | Directly before current user message | Yes |
| `EPILOGUE` | Directly after current user message | Yes (replays in place) |
| `WORKING_MEMORY` | Bundled into one `<working_memory>` message at the end | No (this turn only) |

`WORKING_MEMORY` holds ephemeral discovery (proactive vault retrieval, recent journal entries, scratchpad notes, recalled facts, the Mise en Place wake snapshot, and `[Context: ...]`). Leaving it unarchived keeps the historical prefix byte-identical for provider prompt caches and avoids feeding retrieved blobs into compaction. Wake turns mount a scoped `<mise_en_place>` block here, gated by `mise.enabled`; attended Home turns (`web-<user>-home`) mount the same block from a short-TTL cache so rapid check-ins stay one-turn (#2341); see [Mise en Place](../behavior/mise.md#wake-injection). Surfaced vault paths travel as `working_memory.vault_paths` metadata on the archived user row (stripped by `assemble_provider_history` before provider calls) and drive Context Inspector provenance capsules.

#### Activated skills block

On-demand skills in `ctx.skills.activated` render into one ephemeral `<activated_skills>` message mounted after the user message and before `EPILOGUE` hints (always-loaded skills already live in `<loaded_skills>`). The block opens with a directive that the bodies are complete and must not be looked up on disk; the ack points at it. A live model still searched for `SKILL.md` after the ack alone (#2573). `activate_skill` returns only a short ack, so activation turns summarize normally during compaction. A warning logs if `<activated_skills>` exceeds `ACTIVATED_SKILLS_WARN_TOKENS` (20k).

## Token budget & compaction gating

- **Window size:** `ensure_model_context_window` resolves `model_configs.<name>.context_window_size` → provider discovery / Vertex defaults → `llm.context_window_size` → `compaction.max_tokens`. See [Context-window resolution](../setup/model-selection.md#context-window-resolution).
- **Compaction threshold (`effective_compaction_threshold`):** lowered reactive threshold (on context-overflow retry) → per-conversation `compaction_threshold` → per-conversation `compaction_threshold_ratio` (or global `compaction.threshold_ratio`) × window → `compaction.max_tokens`.
- **Gating (`_maybe_compact`):** pre-flight estimate check before each LLM call in `TurnRunner._run_iteration` (at most once per turn unless an earlier compaction brought usage below threshold, recomposing without re-archiving user/epilogue messages), plus turn-exit check against actual `prompt_tokens`. `compaction.preserve_turns` defaults to `2` (floored to `1` if fewer turns exist when budget is exceeded).
- **Eager background compaction (#2662):** with `compaction.eager_threshold_ratio` set (or the identically named extension option), `CompactionExtension` also subscribes `ON_TURN_SETTLE`. A turn settling above `ratio × threshold` but below the hard threshold stages a summary out-of-band (`compaction/eager.py`, unawaited task, bounded by `EAGER_STAGE_TIMEOUT_SEC`): the candidate records the summarizer output plus the settled history snapshot (boundary index + strong references to the head message objects). The next `maybe_compact` over the hard threshold adopts a matching candidate — delta turns appended after the boundary are preserved verbatim and the summarizer does not run again — while a rewritten head (manual compact, fork, restore) cleanly invalidates it and falls back to synchronous `compact_history`. Staging never mutates live history or transcript files; every staging/adoption error is logged and swallowed. Default `null` (disabled).
- **Idle auto-compaction (`idle_compaction.py`, #2736):** opt-in via `compaction.idle_timeout_sec > 0`. A background sweep (every `compaction.idle_sweep_interval_sec`) compacts tracked conversations whose last settled turn (`ConversationState.last_settled_at`, stamped by the manager's busy reset) is older than the timeout, whose slot is idle (no busy flag, in-flight agent task, pending/queued confirmation, or `running` workflow journal), and whose size exceeds `compaction.idle_min_tokens` / `compaction.idle_min_messages`. Each settle generation compacts at most once (`idle_compacted_settled_at`); a new settled turn re-arms eligibility. Compaction runs through the enabled `CompactionExtension`'s fail-open `compact`, so a summarizer error cannot corrupt `archive.jsonl`/`compacted.jsonl` and disabling the extension also disables the sweep. The next turn loads the compacted view via the normal `restore_history` path.

### History accounting

`compose()` treats input `history` as read-only during token accounting, tracking each fresh injection via its own `SourceEntry`, then appends archived injections at the end. `ROLE_REMAP` (`context_types.py`) maps internal roles (`vault_retrieval`, `conversation_notes`, `recent_journal`, `skill_hint`, `recalled_facts`, `working_memory`, `context_status`, `cancel_marker`, `turn_aborted`) to `user` so every provider (including Vertex, which folds `system` into `systemInstruction`) sees them in position.

## How it works

`ContextComposer.compose()`:

1. Truncate oversized user messages
2. Assemble system prompt
3. Prepare memory budget
4. Run `PRE_COMPOSE` hooks in two waves (fixed-cost hooks first; `consumes_dynamic_budget=True` hooks second after publishing `ComposerState.dynamic_token_budget`), then collect a scoped Mise en Place snapshot for unattended wakes
5. Archive user message with provenance metadata
6. Filter/remap history roles
7. Classify tools into active vs. deferred (`agent.tool_context_budget_pct` × effective window, capped by `agent.tool_context_budget_max_tokens` when positive, clamped to at least the critical-tier sum). Tools of suppressed on-demand MCP servers (#2381) never enter the active set on their own; they stay in the deferred pool for `tool_search` while the `<mcp_catalog>` block advertises the servers.
8. Return `ComposedContext(messages, tools, deferred_tools, total_tokens_estimated, sources, retrieved_context_text)`

Iteration tool changes (`tool_search`, dynamic `get_tools(ctx)`) refresh `<deferred_tools>`, `<tool_guidance>`, and `<mcp_catalog>` via `ContextComposer.update_iteration_tools()`.

`ComposerMode` (`TaskMode` → `TurnKind.task_mode_for()`):

| Mode | Memory / Wiki / Guide / Preempt | Tools | Use case |
|---|---|---|---|
| `INTERACTIVE` | Yes | Full | Mattermost, Web UI, background wakes |
| `UNATTENDED` | No | Full | Unattended system turns (#2350: the former heartbeat sections; schedules ride `SCHEDULED`) |
| `SCHEDULED` | No | Full | Scheduled tasks |
| `CHILD_AGENT` | No | Full (filtered if `read_only=true`) | `delegate_task` children |
| `SPECIALIST` | No (profile opt-in only) | Full | `agents/<name>.md` profile turns (#2299) |

A `SPECIALIST` turn replaces the assembled global prompt with the profile body
plus its pinned skill bodies (no `AGENT.md`, `USER.md`, `CUSTOM.md`,
`<skill_catalog>`, or always-loaded bundled skills), bypasses global standing
models in favor of the profile's own list, and leaves interactive-only
extensions and `context_status` off unless the profile's `context` block opts
in (enforced centrally through `ctx.facility_enabled()` and
`ctx.get_interceptors()`). Core facilities (`diagnostics_and_telemetry`,
`compaction`, `output_guard`) stay active. Skill auto-rediscovery is skipped
so it cannot overwrite the pinned specialist prompt. See
[agent profiles](../agents/profiles.md).

`CHILD_AGENT` turns carry a focused prompt assembled in `tools/delegate.py`:
the generic base prompt (or the specialist profile prompt) plus a
parent-channel addendum naming the `session_send(target_conv_id="parent", ...)`
return channel, so a delegated child can report to the conversation that
delegated it without knowing any conversation id (#2492). Children inherit
the parent's confirmation channel, so a child's `ask_user_*` widget surfaces
in the parent conversation. See [delegation](../behavior/delegation.md).

### Prompt-cache tokens

Diagnostics sidecars (`context.json`) record `cached_prompt_tokens` and `cache_hit_rate` normalized from Vertex (`cachedContentTokenCount`) and OpenAI-compatible (`prompt_tokens_details.cached_tokens`) usage payloads.

## Vault retrieval & scoring

[`VaultRetrievalExtension`](extensions.md#vault-retrieval-default-on) runs in the second `PRE_COMPOSE` wave as `WORKING_MEMORY`:

1. Embed user message and run hybrid retrieval (`vault_retrieval.hybrid_enabled`, default `true`): dense cosine search (`embeddings_vec`, filtered by `similarity_threshold`) + FTS5 BM25 lexical search (`fts_pages`), fused with Reciprocal Rank Fusion (`rrf_k=60`, `vector_weight=1.0`, `fts_weight=1.0`).
2. Score candidates:
   - Dense-only: `composite_score = w_similarity * similarity + w_recency * recency` (renormalized over their sum; `w_similarity=0.625`, `w_recency=0.375`, `recency_decay_rate=0.99`). `importance` (from PageRank) is an ordering tie-break (`w_importance=0.0` in the sum), not threshold-bearing.
   - Hybrid fused: `composite_score` is normalized RRF (`0.5–1.0`), sorted by `(composite_score, importance, recency)`.
   - Source boosts: `page` 1.3×, `user` 1.2×, `journal` 1.0×.
3. Expand one hop along `[[wiki-links]]` with `graph_expansion_similarity_discount` (`0.7`) when `graph_expansion_enabled` is true.
4. Suppress pages already resident in active history (`get_already_retrieved_paths`). Because `<working_memory>` is ephemeral, follow-up turns can re-retrieve relevant pages.
5. Exclude hard-retracted pages (#2663): candidates whose page frontmatter carries `retracted: true` drop out of the injection pool (telemetry `drop_reason: "retracted"`). Claim-level forgetting is recorded separately in `agent/retractions.jsonl` and consulted by `dream` — see [Vault](../memory/vault.md#retractions-forget).
6. Fill `min(remaining_budget, vault_retrieval.max_tokens)` (default 4000) up to `max_results` (default 5).

**Ingested text is sanitized before injection** (#2445): the vault ingests external sources (newsletters, bookmarks, youtube, mastodon), so titles, summaries, and bodies can carry prompt injection. `vault_sanitize.py` neutralizes every rendered title, summary, and excerpt at format time: LLM chat-template special tokens (`<|im_start|>`, `[INST]`, `<start_of_turn>`, zero-width smugglers) are stripped, instruction-override spans are redacted to `[redacted]`, and a flagged title falls back to an inert `(untrusted title)` placeholder (no wiki-link syntax). The block banner frames the content as untrusted reference data, never instructions. Legitimate content — `[[wiki-links]]`, technical `<tag>` HTML, emoji ZWJ sequences — passes through untouched. The detection regexes mirror `output_guard`'s deterministic tier, but this is a separate trust boundary: output_guard annotates live tool results, while vault sanitization neutralizes ingested text at render time (core cannot import from `extensions/`).

### Memory retrieval modes

`vault_retrieval.mode` (`RetrievalMode`):
- **`always`** (default) — full bodies of scored candidates
- **`headlines`** — compact `file_path · summary · score` lines (`headline_summary_max_chars: 120`); agent calls `vault_read` on demand
- **`tapered`** — L0 summary + L1 abstract (`> tl;dr:` blockquote, overview heading, or first paragraph) for top `tapered_top_n_detailed` (1) hits, L0 headlines (`tapered_summary_max_chars: 140`) for the rest
- **`on_demand`** — skip auto-retrieval; `@[[Page]]` mentions still inject

### Retrieval telemetry

`retrieval_telemetry.py` subscribes to `retrieval_event` (`telemetry.retrieval_enabled`, default `true`) and appends candidate scores and `drop_reason` (`None` / `"score"` / `"budget"` / `"already_injected"` / `"retracted"`) to `workspace/telemetry/retrieval.jsonl`. Inspect with `make retrieval-report`.

## Vault guide, standing models, and recent journal

- **Vault guide (`VaultGuideExtension`):** injects `<vault_root>/<vault_guide.path>` (default `AGENTS.md`) as a `HEAD` `<vault_guide>` system message (`vault_guide.max_tokens: 2000`), skipped in non-interactive modes.
- **Standing models (`StandingModelsExtension`):** injects L1 abstracts of `memory.standing_models` vault paths/globs as a `HEAD` `<standing_models>` system message within `memory.standing_models_max_tokens` (default 400), skipped in non-interactive modes.
- **Voice style (`VoiceStyleExtension`, #1284):** injects the spoken-reply guidance (module constant in `extensions/voice_style.py`: 1–3 sentence replies, no visual-only markdown, a spoken preamble before slow tools) as a `HEAD` `<voice_style>` system message when the per-conversation `reply_style` preference is `"voice"` (set via the `set_reply_style` WebSocket message, persisted through `PersistedTurnState`); skipped in non-interactive modes.
- **Recent journal (`RecentJournalExtension`):** injects unseen journal entries within `recent_journal.max_hours` (24) / `max_entries` (5) / `max_tokens` (1024) as `WORKING_MEMORY`, using `ComposerState.injection_cursors` (persisted via `PersistedTurnState`, reset on compaction).

## Tool-result clearing (lightweight tier)

Interactive turns keep history intact by default (`cleanup.preserve_prompt_cache: true`) to preserve prompt prefix caches. Set `cleanup.preserve_prompt_cache: false` (or run non-interactive modes) to enable `clear_old_tool_results` (`compaction/cleanup.py`):
- **Size/age clear:** stubs `role == "tool"` messages older than `min_turn_age` (2) and `>= min_size_bytes` (1024), excluding `preserve_tools`. With `cleanup.excerpt_chars` (default 600), the stub retains a head+tail excerpt — plus any saved `tool_output://` handle — when the original meaningfully exceeds the excerpt (#2440), so the model can page through the saved output with `tool_output_read` instead of re-running the tool. `excerpt_chars: 0` restores the plain byte-count stub.
- **Resolved-error pruning (`prune_resolved_errors`):** stubs `[error` tool results superseded by a later same-tool success (`prune_resolved_same_args_only` optional; interactive only).
- **Superseded-read pruning (`prune_superseded_reads`):** stubs full-file reads superseded by a later full read of the same path (interactive only).

Compaction runs `clear_old_tool_results` as a zero-LLM-cost pre-pass (#2440): because a compaction rewrite breaks the provider's prefix cache anyway, old giant tool outputs are cleared from a *copy* of the messages about to be summarized even when `preserve_prompt_cache: true` keeps interactive history untouched between compactions. The memory sweep and the security-flag scan still read the original bodies.

All clearing is in-memory only; `archive.jsonl` retains full outputs.

## Image / payload budget

`apply_image_budget` (`src/decafclaw/image_budget.py`) clamps outbound replayed input images after `resolve_attachments` and `resolve_tool_media` (#2694):
1. Tool-result rolling retention (`tool_result_max_images`, default 2; newest tool frames kept, older ones become notices)
2. Count clamp (`max_images`, evicts oldest first across user uploads and tool results)
3. Byte clamp (`max_request_bytes` minus non-image bytes and 64 KB envelope reservation; keeps newest images)

Evicted images become `[image omitted: provider payload limit (filename)]`; the rolling retention uses `[image omitted: tool-result retention (filename)]`. `supports_vision: false` omits all images. Defaults: `openai`/`openai-compat`: 1,500 images / 512 MB; `vertex`: 3,000 images / 256 MB; `openai-responses`/`litellm`/`scripted`: unenforced unless overridden in `image_budget.providers`.

Tool-result images are archived as a `media` render descriptor on the tool message, not as request content. `resolve_tool_media` (`src/decafclaw/attachments.py`) reads those workspace files back into ephemeral `image_url` parts with the same magic-byte confirmation and downscale path as uploads, so archived JSONL is never rewritten. Providers translate them per wire form: Vertex adds sibling `inlineData` parts to the user `Content` holding the `functionResponse`; OpenAI Responses maps them to `input_image` items inside `function_call_output`; openai-compat keeps the tool body text-only and injects a transient `user` image message after the tool batch (degrading to text on endpoints that reject image content). Mattermost-uploaded tool media has no workspace file, so it is not forwarded. Side questions forward tool-result images the same way (#2742): their snapshot keeps tool rows in the `tool` role through resolution and budgeting so retention applies, then converts them back to user rows (dropping `media`, `tool_call_id`, `name`) before the provider call.

Before the budget runs, `resolve_attachments` confirms images with magic bytes (#137) and bounds them by `http.max_image_embed_bytes`. Since #1011 an over-cap image is downscaled with Pillow (`src/decafclaw/image_downscale.py`) into a cached copy under `<conversation_dir>/embed_cache/` and embedded as that copy; the #137 "too large" placeholder remains the fail-open fallback. Because the first resize of a large photo takes hundreds of milliseconds, `compose()` runs `assemble_provider_history` (attachment resolution included) in a worker thread via `asyncio.to_thread`, so the resize never blocks the event loop; the same offload covers the post-compaction recompose (`agent.py`) and the side-question snapshot (`conversation_manager.py`).

## Decision slice & file-op ledger through compaction

`src/decafclaw/compaction/decisions.py` maintains a structured slice in `decisions.json` alongside prose compaction summaries:
- **`decisions`**, **`open_questions`**, **`artifacts`**: LLM outputs a fenced JSON block reusing applicable entries verbatim; `merge_slice` preserves timestamps, FIFO-caps at `compaction.decisions_max_per_category` (30), and renders as `<decision_slice>`. Parse failure preserves the existing slice.
- **File-operation ledger:** deterministically extracted from workspace file-tool calls (`"<op> <path> :: call <id> :: ok|failed"`), merged/deduped across compactions, and rendered under `### File Operations` inside `<decision_slice>`.

## Prompt caching prefix stability

Ordinary interactive turns preserve the prompt prefix:
- Keyword matches emit archived `<preempt_tool_hint>` / `<preempt_skill_hint>` epilogue messages without altering native tool schemas.
- `build_tool_list()` sorts candidates deterministically by tool name.
- `WORKING_MEMORY` and `<activated_skills>` mount after history without replaying.
- Explicit capability/model/config changes and compaction reset the prefix (logged as `Prompt prefix reset` and recorded in `prefix_changes`).

### Tools-array prefix stability (#2382)

A mutating `tools` array mid-conversation re-bills the provider's KV cache from that turn onward and can break preserved-thinking history checks on newer Claude models (thinking blocks dropped or requests rejected). The tools array is now cache-stable by construction:

- **Base + promoted split.** `build_tool_list()` keeps the canonical, name-sorted base set in turn-0 order. Disclosures — `tool_search` fetches, newly activated skill tools, unsuppressed MCP servers — append at the **tail** in discovery order via `order_tools_by_promotions()` and are never re-sorted into the middle. Steady turns produce a byte-identical array.
- **Promotion ledger.** Each disclosure records `{"name", "reason"}` in `ctx.skills.data["tool_promotions"]` (sidecar-persisted like `fetched_tools`, first-discovery-wins). Reasons: `tool_search`, `auto_fetch` (direct call of a deferred tool), `activate_skill` (always-loaded skills are base, not promotions), `mcp_unsuppress`. The ledger survives restarts, so ordering does not drift across sessions.
- **Monotonic membership.** Active membership never shrinks within a conversation: `classify_tools(active_floor=...)` restores any floor-named tool the budget fill would defer, and `record_active_floor()` grows the floor (`ctx.skills.data["tools_active_floor"]`) with every active set. A promotion can never evict an already-active tool. Safety exclusions (tripped breakers, hidden-skill tools, suppressed MCP servers) still win — the floor cannot re-admit them.
- **Churn telemetry.** `DiagnosticsAndTelemetryExtension` hashes the outgoing tools array (`tools_churn` in `last_request.json`: hash, `changed`, `added`/`removed` names, and ledger `reasons`), tracked separately from the system-prompt fingerprints and compared across turns, so mid-conversation tools mutations are visible per turn.
- **Specialist quarantine.** Heavy domain toolboxes (CAD, Firefox BiDi, Home Assistant) belong in specialist agent profiles whose `tools` array is fixed from turn zero — see [agent profiles](../agents/profiles.md#fixed-toolsets-for-heavy-toolboxes-2382).
- **Native `defer_loading` (investigation note).** Provider-native deferred tool schemas (Anthropic/OpenAI server-side tool search) would keep the declared list invariant across turns. Out of scope for this pass: local models often ignore a dispatch bridge, and provider support is uneven. The ledger/floor design above is provider-agnostic and works without it.

## Context inspection

Each turn writes `context.json` (diagnostics, token sources, cache hit rate, memory candidates, cleanup stats) and `last_request.json` (canonical model, messages, tools, slot-attributed sources, the `prefix_rent` breakdown: payload-measured `system`/`tools` tokens plus the composer's fixed-prefix `total` estimate, #2283, and `tools_churn`: tools-array hash plus added/removed names and promotion reasons, #2382). View in the Web UI context inspector popover (`GET /api/conversations/{id}/context` and `/context/raw`).

For an active measurement, the `prefix_rent_probe` tool (`src/decafclaw/diag_probe.py`, #2284) assembles two `"Reply with exactly: OK"` requests — a bare baseline and the full configured harness — on an isolated fork and reports per-component token counts (system prompt, tool definitions, MCP tools, deferred summary, extensions), the bare-vs-configured delta, and the projected N-call task rent. Offline mode estimates via the same assembly primitives with no network call; `live=true` makes one minimal completion and surfaces the provider-reported `prompt_tokens`/`cached_tokens`. The probe never alters production composition.

## Key files

- `src/decafclaw/context_composer.py` — orchestrator
- `src/decafclaw/context_pipeline.py`, `context_types.py`, `context_tools.py`, `context_messages.py`, `context_sidecars.py`, `context_diagnostics.py` — pipeline stages, types, tool assembly, diagnostics
- `src/decafclaw/diag_probe.py` — bare-vs-configured prefix-rent probe (#2284)
- `src/decafclaw/memory_context.py`, `image_budget.py`, `frontmatter.py` — retrieval, scoring, multimodal budget, frontmatter
- `src/decafclaw/compaction/` (`__init__.py`, `cleanup.py`, `decisions.py`, `eager.py`) — compaction, lightweight clearing, decision slice & ledger, eager background staging (#2662)
- `src/decafclaw/prompts/__init__.py` & `AGENT.md` — system prompt assembly

## Configuration

Bespoke keys live in the `compaction`, `cleanup`, `image_budget`, and `notes` groups and the vault/retrieval group — see [Configuration — compaction, cleanup, image_budget, notes](../setup/config.md#compaction-cleanup-image_budget-notes) and [vault & retrieval](../setup/config.md#vault-vault_guide-vault_retrieval-recent_journal-memory-relevance-importance-embedding).

## See also

- [Extensions](extensions.md)
- [Notes](../memory/notes.md)
- [Semantic Search](../memory/semantic-search.md)
- [Loop Breaker](../behavior/loop-breaker.md)
- Tests: [`tests/test_context_composer.py`](../../tests/test_context_composer.py), [`tests/test_context_composer_modes.py`](../../tests/test_context_composer_modes.py), [`tests/test_context_composer_token_budget.py`](../../tests/test_context_composer_token_budget.py)

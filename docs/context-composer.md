# Context Composer

The `ContextComposer` (`src/decafclaw/context_composer.py`) is the unified pipeline for assembling everything that gets sent to the LLM each turn: system prompt, conversation history, vault context, and tool definitions.

## What the agent sees

### System prompt

Assembled from markdown files at startup. Admin-level files override bundled.

| Order | File | Source | Purpose |
|-------|------|--------|---------|
| 1 | `AGENT.md` | `src/decafclaw/prompts/` or admin override | Behavioral core: identity, personality, capabilities, tool guidance, memory instructions |
| 2 | `USER.md` | Agent dir only | User-specific context (optional) |
| 3 | `CUSTOM.md` | Agent dir only | Custom standing instructions the agent maintains via `update_system_prompt` (#24, optional) |

Override path: `data/{agent_id}/{AGENT,USER,CUSTOM}.md`. All three are
admin-level (read-only to the agent via file tools), but `USER.md` and
`CUSTOM.md` are additionally updatable by the agent through the
confirmation-gated `update_system_prompt` tool
([Tools → Prompt Sections](tools.md#prompt-sectionstoolsprompt_toolspy)).
`AGENT.md` is the behavioral core; it holds identity and behavior together.
Its response-style rules include a markdown formatting rule: use `**bold**`
or `*italic*` for emphasis and reserve `~~text~~` for actual deletions,
because the web renderer styles a strikethrough as a red `del` (#1811).
(SOUL.md was retired in #1892; the user-context CUSTOM.md slot has stayed
unused, so four files became three rather than a new file being added.)

#### Section delimiters

Each assembled section is wrapped in an XML tag at assembly time so the
model can reliably distinguish standing behavior from per-deployment
facts from skill metadata from skill bodies. Source files
stay plain markdown; wrapping happens in `load_system_prompt` (and the
deferred-tool catalog is wrapped in `build_deferred_list_text`).

| Tag | Source | Gating |
|-----|--------|--------|
| `<agent_role>` | `AGENT.md` | Always present (bundled default or admin override) |
| `<user_context>` | `USER.md` | Only when the file exists in the agent dir and has non-empty content |
| `<custom_context>` | `CUSTOM.md` | Only when the file exists in the agent dir and has non-empty content (agent-maintained via `update_system_prompt`, #24) |
| `<skill_catalog>` | `build_catalog_text` output (compact single-line `- **name**: summary` listing of Active + Available skills, #1051) | Only when at least one skill was discovered |
| `<loaded_skills>` | Bodies of always-loaded bundled skills, one nested `<skill name="…">` block per body | Only when at least one bundled always-loaded skill exists |
| `<deferred_tools>` | `build_deferred_list_text` output (compact single-line `- name — summary` listing in separate system message, #1051; degraded tools gain a `[degraded: repeated errors]` suffix, #326) | Only when at least one deferred tool entry is emitted |
| `<tool_guidance>` | `build_tool_guidance_text` output (separate system message) | Only when at least one active tool defines `prompt_guidelines` |
| `<tool_degradation>` | `build_degradation_guidance_text` output (separate system message naming tripped tools and instructing fallback use or user notification, #326) | Only when at least one tool's circuit breaker has tripped (`ctx.tools.tripped_tools`, #325) |

Empty sections emit nothing — no dangling `<tag></tag>` wrappers.

Rationale follows Anthropic's [Effective Context Engineering for AI
Agents](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents).
See #304 for the change history and #357 for the follow-up that
applies the same convention to the reflection / memory-sweep /
compaction prompts.

#### Auxiliary prompt surfaces

The reflection judge, pre-compaction memory sweep, and compaction
summarizer follow the same delimiter convention for their dynamic
inputs (#357). The shared helper is `wrap_xml(tag, body)` exported
from `src/decafclaw/prompts/__init__.py` — same empty-body gating as
the main system prompt assembly. Static instruction bodies are not
wrapped: the imperative-voice prose + message role (system for
sweep/compaction, user for reflection) carry the framing already.

| Surface | Tags | Where |
|---------|------|-------|
| Reflection judge (user message) | `<retrieved_context>`, `<prior_turn_tools>`, `<user_request>`, `<tool_results>`, `<assistant_response>` | `src/decafclaw/prompts/REFLECTION.md` (placeholders wrapped in the template) |
| Memory sweep (user message) | `<messages_to_compact>` | `_build_sweep_user_input` in `compaction/__init__.py` |
| Compaction full mode (user message) | `<decision_slice>` (optional), `<messages_to_compact>` | `_build_compaction_user_input` in `compaction/__init__.py` |
| Compaction incremental mode (user message) | `<decision_slice>` (optional), `<previous_summary>`, `<new_messages>` | `_build_compaction_user_input` in `compaction/__init__.py` |

The `<decision_slice>` block is pre-wrapped by `format_slice` in
`compaction/decisions.py` (#302). `DECISIONS_PROMPT_ADDENDUM`
references this tag name directly so the LLM's instructions and the
input it sees stay aligned. The chunked-compaction fallback for
oversized inputs does not wrap chunks in `<messages_to_compact>` —
the slice guidance still lives in the system prompt via the addendum.

### Context window layout

```
┌─────────────────────────────────────────┐
│ SYSTEM PROMPT                           │
│ - AGENT.md (identity, behavior;         │
│   tools and memory guidance)            │
│ - USER.md (user context, if present)    │
│ - CUSTOM.md (custom instructions, if    │
│   present — agent-writable, #24)        │
│ - Skill catalog (name + description)    │
│ - Deferred tools list (if over budget)  │
│ - Vault guide (AGENTS.md, if present)   │
├─────────────────────────────────────────┤
│ TOOL DEFINITIONS (sent as `tools` param)│
│ - Always-loaded: shell, workspace_*,    │
│   web_fetch, current_time, etc.         │
│ - Vault tools (always-loaded skill)     │
│ - Activated skill tools                 │
│ - Fetched tools (via tool_search)       │
│ - Over budget → deferred behind search  │
├─────────────────────────────────────────┤
│ [CONVERSATION SUMMARY]                  │
│ - Only present after compaction        │
│ - Single user message with prefix      │
├─────────────────────────────────────────┤
│ CONVERSATION HISTORY                    │
│ - user messages                         │
│ - assistant messages (with tool_calls)  │
│ - tool result messages                  │
│ - Grows until compaction triggers       │
├─────────────────────────────────────────┤
│ EPILOGUE HINTS                          │
│ - pre-emptive tool/skill discovery      │
├─────────────────────────────────────────┤
│ WORKING MEMORY (this turn only)         │
│ - proactive vault retrieval             │
│ - recent journal entries                │
│ - scratchpad notes                      │
│ - recalled facts                        │
│ - [Context: ...] status line            │
├─────────────────────────────────────────┤
│ ~~~ FREE SPACE ~~~                      │
│ - Room for LLM response                │
│ - Room for tool call/result cycles      │
└─────────────────────────────────────────┘
```

#### PRE_COMPOSE contributions (#1486)

`TurnLifecycle.PRE_COMPOSE` collector hooks may return a `ContextContribution`
(`decafclaw.extensions`) with one of five slots, or the legacy `str` /
`list[str]` fact text. Mount order is fixed:

| Slot | Position | Archived? |
|------|----------|-----------|
| `HEAD` | After the system-message block, before history | No — the same prefix replays each turn, preserving the provider prompt cache (#1117) |
| `DELTA` | After archived history, before tail envelopes | Yes |
| `TAIL` | Directly before the current user message | Yes |
| `EPILOGUE` | Directly after the current user message, at the generation boundary | Yes — replays in place from history (#1507) |
| `WORKING_MEMORY` | Bundled into one `<working_memory>` message after the `EPILOGUE` hints | No — this turn's prompt only (#1574) |

Legacy text coerces to one `recalled_facts` sub-block inside the working-memory
bundle, so the configured timeout and token ceiling are unchanged. Structured
contributions carry their own messages and skip that legacy ceiling. Any
contribution `source_entry` lands in the turn's `sources`. A contribution may
also set `provenance` (source key → item dicts); the composer merges those into
`ComposedContext.provenance`, and legacy fact lines that survive the block's
token ceiling land there as the `facts` capsule. The web UI renders the merged
payload as the turn's capsule row (#1563); a list trimmed by the ceiling
contains only what the model received.

#### Working memory and the cache boundary (#1574)

`WORKING_MEMORY` carries everything the composer discovered for this turn and
does not need to replay: proactive vault retrieval, recent journal entries,
scratchpad notes, recalled facts, and the `[Context: ...]` status line. The
composer wraps each source in a tag named after its message role and emits one
message:

```
<working_memory>
<vault_retrieval>…</vault_retrieval>
<recent_journal>…</recent_journal>
<context_status>…</context_status>
</working_memory>
```

The block mounts after the user message and the `EPILOGUE` hints and is never
archived, appended to live history, or summarized by compaction. That leaves
the conversational prefix through the previous assistant turn byte-identical
across turns, which is what provider prefix caches match. The tradeoff is
deliberate: the block itself is new tokens on every request and is never
served from cache, but it also never consumes context-window budget on later
turns. Archiving it would extend the cached prefix slightly while replaying
3–5K retrieved tokens forever and feeding them to compaction.

Under ephemeral working memory, deduplication follows prompt residency: pages
and entries are deduplicated against active conversation history rather than
suppressing future turns after eviction. That way, follow-up turns remain free
to re-retrieve context if the user continues asking about the topic. The
surfaced vault paths are recorded as `working_memory.vault_paths` metadata on
the archived user row for turn auditing and Context Inspector inspection, and
`assemble_provider_history` strips the metadata before the provider request.

Not every injection is ephemeral. Explicit `@` references and pre-emptive
discovery hints stay in `TAIL`/`EPILOGUE` because they are tied to the user's
request and remain useful when the turn is replayed.

#### Activated skills block (#1823)

Every on-demand skill in `ctx.skills.activated` contributes its body to one
`<activated_skills>` message mounted after the current user message and before
the `EPILOGUE` hints. Always-loaded skills are skipped: their bodies already
live in the system prompt's `<loaded_skills>` section. The block looks like:

```
<activated_skills>
<skill name="tabstack">…</skill>
<skill name="vault">…</skill>
</activated_skills>
```

Like `WORKING_MEMORY`, the block is never archived, appended to live history,
or summarized by compaction. It re-renders from the activation set each turn,
and `restore_skills` rebuilds that set from the sidecar after a reconnect. The
conversation prefix through the previous assistant turn therefore stays
cacheable across activations.

Before #1823 the body was the `activate_skill` tool result. Compaction then had
to protect any turn that called `activate_skill` to keep the instructions
alive, which preserved every unrelated tool output in the same turn (hundreds
of messages, ~250k tokens). That protection is gone: skill-activation turns are
ordinary summarizable history now. `activate_skill` returns a short ack (name,
new tools, warnings) instead.

If the rendered bodies exceed `ACTIVATED_SKILLS_WARN_TOKENS` (20k), the
composer logs a warning naming each skill and its token cost. It does not
truncate or count-cap: dropping a body while its tools stay callable leaves the
model with tools but not the instructions governing them.

### Token budget

- `context_window_size` on the model config is the hard upper bound; when unset, `llm.ensure_model_context_window` fills it from provider discovery (or Vertex family defaults) before composition, else the `compaction.max_tokens` proxy applies. See [context-window resolution](model-selection.md#context-window-resolution)
- `compaction.max_tokens` triggers compaction based on `prompt_tokens` from the API (system prompt + tools + all messages)
- `compaction.threshold_ratio` (optional, default `None`) sets the compaction trigger as a fraction of the model context window; when set and the model window is known (`context_window_size > 0`) the effective threshold is `int(context_window_size * ratio)`, otherwise the fixed `compaction.max_tokens` cap applies. Per-conversation overrides (`compaction_threshold` / `compaction_threshold_ratio`) ride the same resolution through conversation state (#1099).
- **Compaction threshold resolution precedence** (`effective_compaction_threshold`):
  1. `lowered` — turn-local reactive lowering applied after a context overflow error (beats user and config thresholds to recover a stuck turn).
  2. Per-conversation absolute override (`compaction_threshold`).
  3. Per-conversation ratio override (`compaction_threshold_ratio`) applied to the model window, else global `compaction.threshold_ratio`.
  4. Fixed `compaction.max_tokens` fallback.
- **Compaction gating (`_maybe_compact`)**:
  - **Pre-flight check**: Before each LLM call in the iteration loop (`TurnRunner._run_iteration`), the runner estimates upcoming request tokens (messages + active tool declarations). If the estimated request size exceeds the effective threshold, compaction triggers immediately. Re-composition (`_recompose_after_compaction`) refreshes provider history and active tools without re-archiving the user message or epilogue contributions (#2206), so runaway tool-loop iterations cannot blow past the context window (#2200).
  - **Per-turn repetition guard**: Within a single turn, compaction is permitted to run at most once unless an earlier compaction brought the estimated token usage below threshold (#2206).
  - **Turn-exit check**: At turn exit (`_Final`), compaction checks whether the completed turn's actual `prompt_tokens` exceeded the threshold.
  - **Safety net flooring and preserve_turns**: When compaction triggers with fewer turns than `compaction.preserve_turns`, the preserved turn count is floored to 1 rather than vetoing compaction, ensuring older turns are compacted when budget is exceeded (#2200). `compaction.preserve_turns` defaults to 2 (reduced from 5 per #2206), ensuring that post-compaction history leaves sufficient margin (~70-80% of budget) rather than leaving "just compacted" right next to "over budget" on conversations with large tool outputs.
- Tool definitions are fixed overhead on every turn — [tool deferral](tool-search.md) keeps this in check
- Vault context competes for remaining budget after fixed costs (see [Vault Retrieval](#vault-retrieval) below)

#### History accounting

`compose()` treats the input `history` list as read-only during all token-budget and diagnostics calculation. Fresh-this-turn injections (`vault_references`, the `WORKING_MEMORY` bundle from `recent_journal`, `vault_retrieval`, `ScratchpadNotesExtension`, recalled facts, and the `[Context: ...]` line — and `PRE_COMPOSE` DELTA/TAIL/EPILOGUE contributions — plus the current user message) are each tracked via their own `SourceEntry` (`wiki_entry`, `memory_entry`, contribution `source_entry`, `user_msg_entry`). `PRE_COMPOSE` HEAD contributions, the `WORKING_MEMORY` bundle, and the `<activated_skills>` block are not archived and therefore are not part of `history` accounting. The `history` source entry counts everything archived from prior turns, including messages whose role is in `ROLE_REMAP` (auto-injected role messages archived from earlier turns) — they're sent to the LLM after remap, so they count.

`ROLE_REMAP` also covers two turn-closure markers (both remapped to `user`): `cancel_marker`, written when a user cancels a turn, and `turn_aborted`, written when a turn aborts via an unexpected exception. See [Cancelled turns](conversations.md#cancelled-turns) and [Aborted turns](conversations.md#aborted-turns-unexpected-exceptions) for producer-side details. The remap is what guarantees each marker reaches the LLM at the right position regardless of provider (Vertex collapses `system`-role messages into `systemInstruction`).

After all token accounting and message-list assembly, `compose()` appends this turn's injections to `history` so the caller (agent loop) sees the post-turn state on subsequent turns. The single mutation point at the end of `compose()` replaces a previous shape that mixed input and scratchpad uses of `history`.

This contract closes a class of underreporting bugs (#393) where a role-based filter excluded archived auto-injected messages even though the LLM still sees them after remap.

## How it works

### Lifecycle

`ContextComposer` is stateful per-conversation. `ComposerState` lives on the `Context` object (`ctx.composer`) and is shared across forks (same conversation). The composer tracks what was included each turn and actual token usage from LLM responses.

### compose()

`compose()` is the single entry point. It:

1. Truncates oversized user messages
2. Assembles the system prompt (from `config.system_prompt`)
3. Retrieves and injects explicit vault references (page references, open pages)
4. Prepares the memory budget
5. Runs `PRE_COMPOSE` hooks and mounts their HEAD/DELTA/TAIL/EPILOGUE contributions; working-memory discovery is bundled after the user message
6. Builds and archives the user message, with provenance metadata on the archive row
7. Filters/remaps history roles for the LLM
8. `PreemptHintsExtension` keyword-matches the raw user message against tool names/descriptions and the skill catalog and mounts the discovery hints as an `EPILOGUE` contribution. See [Pre-emptive Tool Search](preemptive-tool-search.md).
9. Classifies tools into active vs deferred sets using the priority system. The active-set token budget is `agent.tool_context_budget_pct` of the active model's effective context window (#1718), raised to the critical-tier floor when that percentage cannot cover the always-included critical tools (#1741). See [Tool Priority](tool-priority.md).
10. Returns a `ComposedContext` with everything ready to send

### ComposedContext

```python
@dataclass
class ComposedContext:
    messages: list[dict]          # Ready-to-send message array
    tools: list[dict]             # Active tool definitions
    deferred_tools: list[dict]    # Deferred tool definitions
    total_tokens_estimated: int   # Sum across all sources
    sources: list[SourceEntry]    # Per-source diagnostics
    retrieved_context_text: str   # Formatted memory context (for reflection)
```

### Read-only delegation and tool `writes`

Tool definitions now carry a top-level `writes` boolean — `true` when a call can change state outside the turn (file writes, shell, outbound messages, external service calls, admin/vault mutations, …), `false` for read-only tools. The flag backs delegated read-only filtering: `delegate_task(read_only=true)` strips write-capable tools from the child and appends read-only instructions to the child system prompt. See [Sub-Agent Delegation](delegation.md#read-only-mode).

### Modes

The composer is mode-aware via `ComposerMode`:

| Mode | Memory | Wiki | Vault guide | Tools | Use case |
|------|--------|------|-------------|-------|----------|
| `INTERACTIVE` | Yes | Yes | Yes | Full | Mattermost, web UI |
| `HEARTBEAT` | No | No | No | Full | Periodic heartbeat (set via `TaskMode.HEARTBEAT`) |
| `SCHEDULED` | No | No | No | Full | Scheduled tasks (set via `TaskMode.SCHEDULED`) |
| `CHILD_AGENT` | No | No | No | Full | `delegate_task` sub-agents (set via `ctx.is_child`) |

`TaskMode` (`context_types.py`, re-exported by `context.py`) is the internal
enum for `ctx.task_mode`; the inbox JSONL is the only boundary that stores its
wire string, parsed back by `conversation_manager.parse_task_mode()`.
`TurnKind.task_mode_for()` is the single turn-origin → `TaskMode` mapping.

The skip/unattended/watched classification lives in `context_types.TASK_MODE_TRAITS`
(#1355), one row per `TaskMode`. `ComposerMode.is_skip` / `SKIP_MODES` is the
composer-level form: every non-`INTERACTIVE` mode skips memory, wiki, notes,
journal, mentions, preempt hints, and resolved-error pruning. The
authorization partitions are deliberately not the complement of the skip set:
`CHILD_AGENT` skips context but inherits the parent's `request_confirmation`,
so it stays attended; `BACKGROUND_WAKE` keeps interactive context but has no
human watching. `context_types.UNWATCHED_TASK_MODES` is a third partition — turns
that run on a synthetic conversation id with no live subscriber.

`skip_vault_retrieval` on the context is an independent flag — it skips vault retrieval without affecting vault references or the composer mode.

### Source diagnostics

Each context source produces a `SourceEntry` with token estimates, item counts, and source-specific details. These are stored on `ComposerState.last_sources` and can be inspected for debugging (not published as events every turn).

### Prompt-cache tokens (#480)

The per-conversation diagnostics sidecar (`workspace/sessions/{session_id}/{conv_id}/context.json`, served by `GET /api/conversations/{id}/context`) also carries the prompt-cache figures providers report:

| Field | Meaning |
|-------|---------|
| `cached_prompt_tokens` | Prompt tokens served from the provider's cache on the last turn |
| `cache_hit_rate` | `cached_prompt_tokens / total_tokens_actual` (0.0 when no prompt tokens) |

Providers normalize their native counter into a common `cached_tokens` usage key — Vertex from `usageMetadata.cachedContentTokenCount`, OpenAI-compatible from `prompt_tokens_details.cached_tokens`. The agent's usage merge point (`agent.py`) accumulates it onto `TokenUsage.total_cached_prompt` / `last_cached_prompt` and feeds `record_actuals`. The context-inspector popover renders a **Cached** row (count + hit-rate %). This is measurement only — no `cache_control` hints are emitted and no behavior changes (issue #480 Phase 1). A `LOG_LEVEL=DEBUG` "Turn token usage: prompt=… cached=… completion=…" line prints per turn.

## Vault retrieval

Before each interactive turn, the default-on [`VaultRetrievalExtension`](extensions.md#vault-retrieval-default-on) surfaces relevant vault content as a `PRE_COMPOSE` `WORKING_MEMORY` contribution — without the agent needing to explicitly search. The composer owns fixed-cost accounting; the extension trims to `ComposerState.dynamic_token_budget`.

### How it works

1. Embeds the user's current message
2. Runs two retrieval branches and fuses them with reciprocal rank fusion (#1816): dense cosine search across all indexed content (vault pages, journal), and an FTS5 bm25 lexical search over the same rows. Exact ports, hostnames, issue numbers, and error strings match lexically even when their vector is unremarkable.
3. Scores candidates by relevance and orders ties by structural importance (see [Scoring](#scoring) below). Fused candidates keep their RRF order; recency and importance break ties.
4. Follows `[[wiki-links]]` one hop from top hits to expand the candidate pool
5. Fills remaining token budget with top-scoring candidates
6. Injects matching entries inside that turn's `<working_memory>` block, after the user message

The retrieval text is ephemeral: it reaches the provider for that turn only and is never written to the archive or replayed (#1574). See [working memory](#working-memory-and-the-cache-boundary-1574).

### Deduplication and prompt residency (#1157, #1574)

Automatic proactive retrieval is deduplicated against pages resident in active conversation history:

1. When a page is resident in history (such as legacy `vault_retrieval` rows or explicit `@[[Page]]` references), `get_already_retrieved_paths` detects it and filters retrieval candidates against it to prevent duplicate content in the prompt.
2. Within a single turn's composition, `ComposerState.injected_paths` suppresses duplicate candidates across multi-part queries.
3. Because `<working_memory>` is ephemeral and evicted after each turn, prior-turn ephemeral blocks do not suppress subsequent turns. If the user asks a follow-up question on the same topic, the extension is free to re-retrieve the page into the new turn's working memory.

Explicit `vault_search` tool results are not deduplicated — the agent asked for those, so they are delivered in full.

### Configuration

Legacy settings live under the `vault_retrieval` section in `config.json`; `extensions.vault_retrieval.options` overrides them (see [extensions](extensions.md#vault-retrieval-default-on)):

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `enabled` | bool | `true` | Enable/disable the feature |
| `similarity_threshold` | float | `0.3` | Minimum similarity score to include a result |
| `max_results` | int | `5` | Maximum number of entries to inject |
| `max_tokens` | int | `4000` | Token budget ceiling for injected context |
| `show_in_ui` | bool | `true` | Show retrieval indicator in chat UI |
| `hybrid_enabled` | bool | `true` | Fuse the dense and FTS5 lexical branches with RRF (#1816) |
| `rrf_k` | int | `60` | RRF smoothing constant |
| `fts_weight` | float | `1.0` | Weight of the lexical branch in RRF |
| `vector_weight` | float | `1.0` | Weight of the dense branch in RRF |
| `hybrid_candidates` | int | `20` | Per-branch candidate depth before fusion |

Environment variable prefix: `MEMORY_CONTEXT_` (e.g., `MEMORY_CONTEXT_ENABLED=false`). The config section was renamed from `memory_context` to `vault_retrieval`, but the env-var prefix was left unchanged for backward compatibility. The `VAULT_RETRIEVAL_*` aliases cover every field.

### Requirements

- An embedding model must be configured (`embedding.model`). If not set, the feature silently does nothing.
- The embedding index should be populated (run `make reindex` if starting fresh).

### Skip conditions

Vault retrieval is skipped for non-interactive turns: heartbeat, scheduled tasks, delegated subtasks, and any turn with `skip_vault_retrieval` set on the context. Only interactive conversations trigger retrieval.

### UI indicator

When `show_in_ui` is true:

- **Web UI**: An expandable block shows the full retrieved context with source types and relevance scores.
- **Mattermost**: A concise summary post shows the count of retrieved items by source type.

Note: `show_in_ui` gates the live progress event. The retrieval message is always archived for auditability.

## Scoring

Retrieved candidates are scored in two stages:

```
relevance_score = w_similarity * similarity + w_recency * recency
composite_score = relevance_score          # retained field name
sort key        = (composite_score, importance)
```

Both factors are normalized to [0, 1]. The two weights are renormalized over
their own sum, so the `min_composite_score` threshold keeps comparable meaning
after importance was removed from the threshold-bearing sum (#1713).

When hybrid retrieval fuses a candidate (#1816), its `composite_score` is the
normalized RRF value (0.5–1.0) instead. Re-scoring by cosine similarity would
undo the lexical boost, so the fused order is authoritative and the sort key
becomes `(composite_score, importance, recency)`. Candidates that appear in
only one branch score 0.75 at rank 1; a document ranked highly by both
approaches 1.0.

### Factors

| Factor | Source | Description |
|--------|--------|-------------|
| **Similarity** | Embedding cosine similarity | How semantically close the entry is to the user's message |
| **Recency** | File modification time | Exponential decay: `decay_rate ^ hours_since_modification` |
| **Importance** | Frontmatter field (PageRank) | Structural tie-break only; default 0.5 when absent. It orders equally relevant candidates but cannot lift a below-threshold candidate into context |

### Default weights

| Weight | Default | Rationale |
|--------|---------|-----------|
| `w_similarity` | 0.625 | Similarity dominates — relevance to the query matters most |
| `w_recency` | 0.375 | Recent content is more likely to be useful |
| `w_importance` | 0.0 | Retained for config compatibility; importance is an ordering tie-break, not part of `composite_score` (#1713) |

### Source boosts

| Source type | Boost | Content |
|-------------|-------|---------|
| `page` | 1.3x | Agent curated pages |
| `user` | 1.2x | User's Obsidian pages |
| `journal` | 1.0x | Agent journal entries |
| `conversation` | 1.0x | Past conversation messages |

### Wiki-link graph expansion

After retrieval (dense, lexical, or their fusion) returns top-k results, the system follows `[[wiki-links]]` one hop from each hit:

1. Parse `[[PageName]]` links from top hit content
2. Resolve each link against the vault
3. Add linked pages to the candidate pool with discounted similarity (`parent_similarity * 0.7`)
4. All candidates (original + expanded) compete on composite score

This captures conceptual relationships that pure embedding similarity might miss.

### Dynamic budget allocation

Fixed costs (system prompt, history, tools, user message, explicit `@[[Page]]` references, `@file`/`@mcp` mentions, the vault guide, pre-empt hints, notes, and journal entries) are reserved first. Remaining tokens go to scored candidates, filled in composite_score order until budget is exhausted or candidate caps are reached.

The composer charges fixed costs in two phases: it dispatches the fixed-slot `PRE_COMPOSE` hooks first, sums their source entries plus the system prompt, tools, user message, and archived history, and only then publishes `ComposerState.dynamic_token_budget`. Extensions that trim themselves to that budget (vault retrieval) declare `consumes_dynamic_budget` and are dispatched in a second wave, so mention and reference content is charged before the dynamic pool is sized (#1365). Message mount order is unchanged.

The budget is derived from `context_window_size` minus fixed costs minus a response reserve (4096 tokens), with an explicit ceiling enforced via `vault_retrieval.max_tokens` (default 4000 tokens) and candidate count capped by `vault_retrieval.max_results` (default 5). This proactive retrieval ceiling prevents large-context models (e.g. Gemini with 300k+ tokens) from pulling in unbounded pages and flooding the prompt (#1048). If available context space is tighter than `max_tokens`, the smaller remaining space is used; if the context window is exhausted (`remaining_budget <= 0`), retrieval is skipped.

### Scoring configuration

```json
{
  "relevance": {
    "w_similarity": 0.625,
    "w_recency": 0.375,
    "w_importance": 0.0,
    "recency_decay_rate": 0.99,
    "graph_expansion_enabled": true,
    "graph_expansion_similarity_discount": 0.7
  }
}
```

Environment variables: `RELEVANCE_W_SIMILARITY`, `RELEVANCE_W_RECENCY`, etc.

### Vault page frontmatter

Pages support optional YAML frontmatter that enriches scoring and search:

```markdown
---
summary: "One-line description"
keywords: [term1, term2, term3]
tags: [category1, category2]
importance: 0.5
---
```

The embedding index stores a composite document (summary + keywords + tags + body) for richer semantic search. Pages without frontmatter embed as body-only. Frontmatter fields are parsed and used for scoring today; the dream/garden processes don't yet auto-generate them (they use `> tl;dr:` blockquote summaries instead).

## Retrieval telemetry (#197)

Phase 0 of the self-improving vault arc: a fail-open EventBus subscriber
records which retrieval candidates were considered and which survived to
injection — the measurement foundation later phases (notably an
importance-formula rework) build on.

Once per interactive turn, after `score_candidates` produces the full
scored candidate list and before the `min_composite_score` threshold and
token-budget trim are applied, `VaultRetrievalExtension` publishes a
`retrieval_event` on the event bus. The full scored list includes
already-injected candidates, which are tagged with
`drop_reason: "already_injected"` instead of being silently absent (#1157).

```python
{
    "type": "retrieval_event",
    "conv_id": str,
    "candidates": [
        {
            "file_path": str,
            "source_type": str,          # "page" | "user" | "journal" | "graph_expansion"
            "similarity": float,
            "recency": float,
            "importance": float,
            "composite_score": float,
            "included": bool,            # survived score threshold AND budget trim
            "drop_reason": str | None,   # None | "score" | "budget" | "already_injected"
        },
        ...
    ],
}
```

`retrieval_telemetry.py` mirrors `tool_telemetry.py`'s shape: a fail-open
subscriber (`make_retrieval_telemetry_subscriber`, guarded by
`config.telemetry.retrieval_enabled`, default on) appends one JSONL record
per event to `{workspace}/telemetry/retrieval.jsonl`. The emit itself is
wrapped in try/except so a telemetry failure never breaks retrieval.

**Report:** `make retrieval-report` (`python -m decafclaw.retrieval_telemetry`)
aggregates per-page retrieval/include/drop-by-reason counts, plus a
point-in-time vault-health snapshot: `missing_importance` (pages with no
`importance` frontmatter field) and `graph_orphans` (pages with zero
inbound `[[wiki-links]]`, per the backlink index) — two distinct metrics,
not to be conflated (#197 P0-M2).

## Relationship to agent loop

The agent loop (`run_agent_turn`) creates a `ContextComposer` at the start of each turn and calls `compose()` once. Across iterations within a turn, `TurnRunner` delegates mid-turn tool message updates to `ContextComposer.update_iteration_tools()`, which synchronizes both `<deferred_tools>` and `<tool_guidance>` system messages in-place as tools are fetched via `tool_search` or refreshed dynamically. After each LLM response, `record_actuals()` stores the real token counts for future calibration.

## Memory retrieval modes (#301)

By default, every interactive turn auto-injects scored full-body candidates from the vault into a `vault_retrieval` message. That's costly for short turns where the user message doesn't need memory. The `vault_retrieval.mode` config (a `RetrievalMode` enum in `config_types.py`) controls the trade-off:

| Mode | What's injected | When to use |
|---|---|---|
| `always` (default) | Full bodies of scored candidates | Back-compat; deployments with small vaults or where the cost of a stray `vault_read` round-trip outweighs the inject cost. |
| `headlines` | One compact line per candidate (`file_path · summary · score`); no full bodies | Larger vaults where most retrieved candidates aren't actually consulted. The agent sees a directory of available pages and pulls full bodies via `vault_read` only when warranted. |
| `tapered` | L0 frontmatter `summary` + L1 body abstract (a `> tl;dr:` blockquote or named overview section) for the top candidates; L0 headlines for the rest | Middle ground: enough technical grounding to answer from the abstract, while keeping a page's full body one `vault_read` away. |
| `on_demand` | Nothing | Aggressive just-in-time strategy: skip auto-retrieval entirely, let the agent drive via `vault_search` / `vault_read`. |

`@[[Page]]` mentions inject regardless of mode (those are user-driven explicit references, not auto-retrieval).

**Empty result sets** (no candidates, all suppressed because already-injected, or all below `relevance.min_composite_score`) emit a `SourceEntry` with `mode` and `injection_skipped: true` so the context inspector can show retrieval ran but didn't inject. When the cause is already-injected suppression, the entry also records `drop_reason: "already_injected"`, the suppressed count, `candidates_considered`, and the token budget that was evaluated.

**Headlines format** uses each result's `summary` frontmatter field when present, falls back to a truncated body excerpt. Configurable cap via `vault_retrieval.headline_summary_max_chars` (default 120).

**Tapered format** (#1815) renders the top `vault_retrieval.tapered_top_n_detailed` (default 1) candidates as a header with score and wikilink, the L0 frontmatter `summary`, and an L1 abstract extracted from the body — a `> tl;dr:` blockquote first, then a `## Standing Model` / `## Operating Consensus` / `## Overview` / `## Summary` section, then the first paragraph. Remaining candidates render as headlines. `vault_retrieval.tapered_summary_max_chars` (default 140) caps headline summaries; the extension also accepts `top_n_detailed` and `headline_summary_max_chars` as options. The injected banner tells the agent to call `vault_read` for the full L2 body.

**Unknown mode values** in config log a warning and fall back to `RetrievalMode.ALWAYS` (`_resolve_retrieval_mode` coerces the configured value to the enum, so JSON-loaded strings and members behave identically).

## Vault guide

When a guide file exists at the vault root (default `AGENTS.md`, configurable via `vault_guide.path`), `VaultGuideExtension` reads it fresh each interactive turn and injects it as a `HEAD` `<vault_guide>` system message immediately after the main system prompt — before the deferred-tools list and any preempt-skill content.

### Purpose

The vault guide carries always-applies rules: vault folder layout, which paths are the user's vs the agent's, and any protocols the agent must always follow. These rules must be present before the model makes any tool decision. Similarity-gated memory retrieval can miss a procedural rule when the user's message embeds far from it — the vault guide is not gated at all.

### Role and trust

The guide is injected as a **system** message, unlike retrieved vault content (remapped to `user`). This signals binding instructions, not advisory context. The trust assumption is that `AGENTS.md` is the user's own authored file — treat it the same way as `AGENT.md`.

### Independence from vault retrieval

The vault guide is a plain file read — no embeddings, no semantic scoring. It works even when `vault_retrieval` is disabled or no embedding model is configured.

### Skip conditions

Skipped for HEARTBEAT, SCHEDULED, and CHILD_AGENT modes. Only interactive turns inject the guide.

### Failure modes

Fail-open: a missing file, unreadable path, or empty file produces no section. No error is surfaced to the model.

### Token cap

Oversized guides are truncated (head kept) at `vault_guide.max_tokens` (default 2000) with a logged warning. The cap protects against accidentally pointing the config at a large document.

### Configuration

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `vault_guide.enabled` | bool | `true` | Enable/disable the feature |
| `vault_guide.path` | string | `"AGENTS.md"` | Path relative to the vault root |
| `vault_guide.max_tokens` | int | `2000` | Token cap; oversized guides are truncated at the head |

Config dataclass: `VaultGuideConfig` in `config_types.py`. Settable in `data/{agent_id}/config.json` under the `vault_guide` key, or via the `VAULT_GUIDE_` env prefix (`VAULT_GUIDE_ENABLED`, `VAULT_GUIDE_PATH`, `VAULT_GUIDE_MAX_TOKENS`), following the standard resolution order (defaults → config.json → env).

## Ambient standing models (#1817)

Settled domain facts — fleet topology (which service runs on which VM), core conventions, operator preferences — should be ambient on turn 1 of any interactive conversation, not something the agent has to retrieve. `StandingModelsExtension` injects the compact L1 abstracts of designated vault pages as a `HEAD` `<standing_models>` system message, immediately after the main system prompt and before history.

### Purpose

Prospective vector retrieval is the wrong tool for standing mental models: similarity gating can miss a fact the user's message happens not to echo, and reactive `vault_search` burns latency and tool calls every turn. Standing models are pre-compiled ground truth: the pages named by `memory.standing_models` (a list of vault-relative page paths or glob patterns, e.g. `agent/pages/standing/*.md`) are read directly at compose time — no embeddings, no search latency, works even when `vault_retrieval` is disabled.

### What gets injected

Each matched page contributes its L1 abstract, extracted with the same routine tapered retrieval uses (#1815): a `> tl;dr:` blockquote first, then a named overview section (`## Standing Model` / `## Operating Consensus` / `## Overview` / `## Summary`), then the first non-heading paragraph. The abstract is an L1 routing card, not a manual: dense key-value facts plus explicit `[[wiki-links]]` to deeper L2 pages. The full body stays one `vault_read` away, and the injected banner says so. Pages without an extractable abstract are skipped.

### Role, trust, and cache posture

Like the vault guide, the block is a **system** message (the user's own curated ground truth; the goal is reliable enforcement), and like the vault guide it is `HEAD` — not archived, replayed at the same offset every turn so the provider prefix cache sees an unchanged prefix (#1117). Pages are read fresh each turn, so a `dream` update or user edit reaches the next turn; the cost is one provider cache miss on the turn after the change (the same trade-off the vault guide makes). Entries that are absolute or escape the vault root (`..`) are refused with a warning, and resolved matches must stay inside the vault root.

### Token ceiling

The combined block is capped at `memory.standing_models_max_tokens` (default 400, roughly 300 words across all standing pages combined). Over-budget blocks are truncated at the head with a logged warning and a `[standing models truncated …]` marker; the cap is a guardrail against pointing the config at oversized pages, not a routine operating point — author standing pages so their abstracts fit. A budget of `0` or less disables injection.

### Skip conditions

Skipped for HEARTBEAT, SCHEDULED, and CHILD_AGENT modes — the same rule as the vault guide. Only interactive turns inject standing models. An empty `memory.standing_models` list (the default) injects nothing: the feature is opt-in per deployment.

### Boundary with `USER.md` / `CUSTOM.md`

`USER.md` / `CUSTOM.md` carry identity and hard guardrails (admin-maintained). `agent/pages/standing/` carries mutable world/fleet state that `dream` consolidates. Keep a fact in one place: standing pages should link to guardrail facts rather than duplicate them, so the two never drift. The `dream` skill maintains standing pages during consolidation, including a `last_verified` frontmatter stamp and a 30-day re-verification rule — see [skills.md](skills.md).

### Configuration

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `memory.standing_models` | list[str] | `[]` | Vault-relative page paths or glob patterns whose L1 abstracts are injected |
| `memory.standing_models_max_tokens` | int | `400` | Total token ceiling for the injected block |

Config dataclass: `StandingModelsConfig` in `config_types.py`, resolved from the `memory` block of `data/{agent_id}/config.json` (the same block the deprecated mem0 settings used; the two parsers ignore each other's keys), or via the `MEMORY_` env prefix (`MEMORY_STANDING_MODELS`, `MEMORY_STANDING_MODELS_MAX_TOKENS`), following the standard resolution order (defaults → config.json → env).

## Recent journal surfacing

`RecentJournalExtension` auto-injects a bounded summary of recently written journal entries at the start of every **interactive** turn, on a small fixed budget kept separate from the dynamic semantic-retrieval pool so it doesn't compete with it. Journal entries otherwise surface only through embedding similarity, so temporally relevant context — "what was I just thinking about an hour ago?" — appears only when its vocabulary happens to overlap the current message. Recency is a strong signal used as a retrieval *mode*, where it's weak folded into a composite similarity score. Anthropic's [Effective Context Engineering for AI Agents](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) notes timestamps and recency are legitimate progressive-disclosure signals. See #306.

### How it works

- The reader (`read_recent_journal_entries` in `skills/vault/_journal.py`) reads only the daily files (`<journal_dir>/YYYY/YYYY-MM-DD.md`) whose dates fall in the window, so a 24h window touches at most two files and crossing midnight is handled. Entry timestamps come from the `## YYYY-MM-DD HH:MM` headers, parsed as naive local datetimes to match how entries are written (`datetime.now()`).
- The window is the last `max_hours`, capped at the most recent `max_entries`, whichever is tighter.
- A **high-water mark** on `ComposerState.injection_cursors` (the newest entry surfaced this conversation, plus the texts of surfaced entries sharing that timestamp) filters out already-seen entries, so each entry is injected at most once and a long conversation doesn't keep re-surfacing the same block. The boundary texts are a tie-breaker: journal headers have minute resolution (notes, second resolution), so a later entry written in the same minute still surfaces. Scratchpad notes use the same cursor shape. The marks persist across interactive turns via `PersistedTurnState` (#1111), roll back if composition fails or is cancelled before the injection is delivered, and reset on compaction so the next session starts with a full baseline.
- The formatted block (`format_recent_journal_for_context`) is emitted as a `recent_journal` role message, added to `ROLE_REMAP` → `user`. If the block overflows `max_tokens`, the oldest entries are dropped first (the newest is always kept).

### Skip conditions

Skipped for heartbeat / scheduled / child-agent modes (the same skip rule as `ScratchpadNotesExtension`), and when `recent_journal.enabled` is `false`.

### Relationship to `dream`

Overlaps intentionally with the [`dream`](skills.md) skill, which distills journal entries into curated vault pages over time. Dream is long-term consolidation (lossy, scheduled, distilled); recent-journal surfacing is short-term working memory (raw, per-turn, temporal). Different lifecycles — both justified.

### Configuration

See [config.md#recent_journal](config.md#recent_journal). Config dataclass: `RecentJournalConfig` in `config_types.py` (`enabled`, `max_hours` default 24, `max_entries` default 5, `max_tokens` default 1024), `RECENT_JOURNAL_` env prefix.

## Tool-result clearing (lightweight tier)

Interactive turns skip this tier by default to preserve prompt caches. Set `cleanup.preserve_prompt_cache: false` to enable it between compactions. Other turn modes retain their existing cleanup policy.

Before the compaction threshold check fires, every iteration runs a cheap pass — `clear_old_tool_results` in `src/decafclaw/compaction/cleanup.py` — that makes three in-memory edits. The **size/age clear** replaces large old tool-message bodies with a short stub (`[tool output cleared: 4213 bytes]`). This is the simplest tier of context management Anthropic's [Effective Context Engineering for AI Agents](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) recommends: remove raw tool output the agent has already synthesized and won't re-examine. See #298. The **resolved-error pruning** pass (#540) stubs a tool *error* that a later success of the same tool has already resolved (`[tool error superseded by later success]`) — a recovered failure no longer earns attention budget either. The **superseded-read pruning** pass (#1146) stubs a successful full-file read whose path a later successful full read re-read (`[tool output superseded by a later successful read]`) — an older copy of a file the agent has since re-read can conflict with current content.

**Resolved-error pruning** (#540). A tool error (a tool-role message whose `content` starts with `[error`, the `ToolResult(text="[error: ...]")` convention) is stubbed when a *later* result for the same tool name is not itself an error. It's more aggressive than the size/age clear: it applies regardless of size or age. Matching is by tool name by default; `cleanup.prune_resolved_same_args_only` makes it conservative (the later success must carry the same arguments as the failed call). It's skipped in heartbeat / scheduled / child-agent turns, like memory retrieval — the size/age clear is unaffected by mode. Same in-memory-only invariant: the archive keeps the original.

**Superseded-read pruning** (#1146). A successful full-file read (no range / section / truncation envelope) whose path a *later* successful full read of the same file re-read is stubbed with a pointer to the newer observation — `[tool output superseded by a later successful read]`. Only full reads supersede; range / section / truncated results never replace older coverage, and failed reads are never pruned. It's skipped in heartbeat / scheduled / child-agent turns, like the resolved-error pass. Same in-memory-only invariant: the archive keeps the original.

**Eligibility** (all must hold for a tool message to be size/age-cleared):

- `role == "tool"`
- Message is older than `cleanup.min_turn_age` user-turn boundaries (default 2 — the current and immediately prior user turn stay intact).
- UTF-8 byte length of `content` >= `cleanup.min_size_bytes` (default 1024).
- The originating tool name is not in `cleanup.preserve_tools` (default: `activate_skill` and the `checklist_*` family).
- `content` is not already a stub (idempotent re-runs).
- The stub itself would be strictly smaller than the original (skips the pathological case where `min_size_bytes` is configured below the stub length).

**What's preserved:** `tool_call_id`, `role`, `display_short_text`, `widget` are all untouched — the model still sees the tool call happened, the UI still has the original short-text and widget for display. Only `content` changes.

**Durability:** the original body remains durably written to the per-conversation JSONL archive at the moment it landed. In-memory clearing doesn't touch that, so debugging from the archive is always available.

**Compaction interaction:** when full compaction eventually fires, it sees the stubs as ordinary (small) messages and produces a fine summary. Cleanup stats are reset on compaction since the summarized history supersedes the previous in-memory view.

The clear pass writes per-conversation cumulative stats (`cleanup.cleared_count`, `cleanup.cleared_bytes`) into the context sidecar — see below.

Configuration tunables: `cleanup.enabled`, `min_turn_age`, `min_size_bytes`, `preserve_tools` (size/age clear); `cleanup.prune_resolved_errors` (default `true`), `prune_resolved_same_args_only` (default `false`) (resolved-error pruning); `cleanup.prune_superseded_reads` (default `true`) (superseded-read pruning). See [config.md#cleanup](config.md#cleanup).

## Image / payload budget (#1143)

Many individually-acceptable images can collectively exceed a provider's image-count or request-body limit; a token estimate or per-image cap does not cover that. `apply_image_budget` in `src/decafclaw/image_budget.py` clamps the assembled multimodal request before submission, provider-aware and deterministic. It runs on the **outbound request view** — right after `resolve_attachments` has inlined images as base64 data-URL parts — in both the composer (`compose()`) and the side-question path. It never mutates archive entries or the pre-resolve originals; it returns a new message list (only messages whose images were evicted are copied) plus an `ImageBudgetReport` for diagnostics.

**Dual clamp, in order:** (1) image count, then (2) total serialized request bytes.

- **Count** — counts `image_url` parts in **user-role messages only** (the only role carrying images today; assistant/tool content is string-typed, and a synthetic assistant image part is a model output no serializer replays, so it is never counted or evicted). When the count exceeds `max_images`, evicts oldest-first down to the cap.
- **Bytes** — accounts each image as its full data-URL length (base64 is ASCII, so characters == bytes) plus the non-image content (`other_bytes`: text + tool schemas, JSON-serialized with images removed) plus a fixed 64 KB **envelope reservation** for post-clamp request fields (the provider's own system prompt, model/limits/stream fields). `image_room = max_request_bytes − other_bytes − envelope`. When the inline bytes exceed the room, keeps images newest-first while they fit and evicts the rest oldest-first — protecting the most recent message's images.

**Vision-unsupported:** a model config with `supports_vision: false` turns every inbound image into an omission notice (no budget math — pixels sent to a non-vision model are pure waste). `supports_vision: null` (unknown) budgets normally.

**Omission notices:** each evicted image part is replaced, in place, by a text part `[image omitted: provider image limit (filename)]` — the filename attributed from the pre-resolve `attachments`, with a uniform fallback when none can be. The model (and a user) can target a reread of exactly what was dropped; the original file and archive entry are untouched.

**Verified limits** (from each provider's own docs; sources recorded on `_VERIFIED_IMAGE_LIMITS` and pinned by `test_verified_defaults_match_provider_docs`), keyed by provider type:

| Provider type | `max_images` / request | `max_request_bytes` |
|---|---|---|
| `openai-compat`, `openai` | 1,500 | 512 MB ([OpenAI](https://developers.openai.com/api/docs/guides/images-vision): 1,500 images, 512 MB payload) |
| `vertex` | 3,000 | 256 MB ([Vertex](https://cloud.google.com/vertex-ai/docs/generative-ai/docs/multimodal/image-understanding): 3,000 images and PDFs combined, 256 MB inline part) |
| `openai-responses`, `litellm`, `scripted` | unconfigured (`None`) — no enforcement, deliberate coverage growth |

Two caveats on the Vertex row: non-migrated Gemini 2.5 endpoints cap the inline part at 30 MiB, and the provider's 500 MiB figure applies to the compressed payload while this budget measures the uncompressed body. The byte cap is the per-inline-part ceiling, so both stay satisfied for mainstream endpoints. Provider *types* also cannot express a gateway's upstream limits — a Claude model reached through `openrouter` (type `openai-compat`) is capped here at OpenAI's numbers, not Anthropic's own per-request image limit.

**Configuration:** `image_budget.providers` is a plain per-provider-type override map (the generic loader does not auto-build a dict-of-dataclass). Each entry may set `max_images` and/or `max_request_bytes`; an explicit `null` disables that dimension, unset keys fall back to the verified defaults above. See [config.md#image_budget](config.md#image_budget).

**Diagnostics:** the report (images included/omitted, inline + other bytes, provider type, vision flag) lands in the history `SourceEntry.details.image_budget`, surfaced by the context popover.

**Failure modes are fail-open.** An unresolvable model (empty/unknown name, missing provider) applies no enforcement rather than breaking the turn. The byte accounting is a provider-agnostic estimate of the OpenAI-format body; the 64 KB envelope reservation absorbs each provider's structural differences, and tests verify the budgeted request fits under the real `openai-compat` / `vertex` serializers.

## Decision slice through compaction

Compaction's prose summary is lossy for high-signal facts — architectural decisions, unresolved questions, artifacts produced — and that loss compounds across iterated compactions. Alongside the prose, compaction emits a **structured slice** that's threaded forward into every subsequent compaction so once an entry lands it's not re-derived from prose each cycle. See `src/decafclaw/compaction/decisions.py` and #302.

**Three lists**, each holding short string entries with creation timestamps:

- `decisions` — choices made and still in effect (architecture, product, conventions, preferences locked in).
- `open_questions` — unresolved questions the agent should remember to follow up on.
- `artifacts` — concrete things produced (files written, vault pages created, PRs opened).

**Flow on each compaction:**

1. Load the existing slice from `{workspace}/sessions/{session_id}/{conv_id}/decisions.json` (empty when missing).
2. If non-empty, prepend `Current state slice:\n<formatted>` to the prompt input so the LLM sees what's already captured.
3. The LLM emits its prose summary plus a fenced ```json block with the new state of the three lists. The prompt instructs it to **reuse existing entries verbatim** when they still apply (so timestamps survive), add new entries, and drop entries that have been obsoleted.
4. `parse_slice_from_response` extracts the JSON; `merge_slice` reconciles old + new (preserve verbatim entries' `created_at`, add new entries with `now`, drop missing entries, FIFO cap per category).
5. The merged slice persists to the sidecar and renders as a `<decision_slice>` block prepended to the prose summary in the rebuilt history's first message. The XML envelope mirrors the system-prompt section convention from #304 — outer XML, markdown sub-headings inside — so the model can distinguish the structured slice from the prose summary that follows it within the same message.

**Failure modes are silent.** If the LLM forgets the JSON block or emits invalid JSON, parse returns `None` and the prose-only path runs unchanged — the existing slice persists untouched.

**Disable** via `compaction.decisions_enabled = false` (config). The prompt addendum is skipped, no parse, no slice persist. Useful for A/B testing or debugging.

**Cap** via `compaction.decisions_max_per_category` (default 30; `0` = no cap). FIFO drop by `created_at` when a category exceeds the cap.

The rebuilt history's summary message looks like:

```
[Conversation summary]: <decision_slice>
### Decisions
- use vertex by default
- skip openai for now

### Open Questions
- when to add openai support?

### Artifacts
- vault://decisions/llm
</decision_slice>

Earlier turns covered ... (prose summary)
```

## Prompt caching prefix stability

A prompt cache reuses a previously processed sequence of tokens from the start of a request. Changes invalidate reuse from the first differing token. Model templates can place native tool schemas before system messages, so changing tools can invalidate the entire prompt.

Ordinary turns preserve the prefix (#1257):

- Native tools use declared priorities, configured budgets, activated skills, and explicit fetches. Keyword matches produce archived discovery hints instead of promoting native tools.
- Turn-start accounting and iteration requests use `build_tool_list()`. Candidates use tool-name order so skill restoration cannot change budget selection. That function also builds the deferred catalog and trusted guidance.
- Notes, journal entries, references, and retrieved pages enter history at their original position. Later turns append new context rather than rebuilding earlier injections.
- Skill hints, tool hints, and context status notes follow the user message. They remain in live history and the archive. Internal `skill_hint` and `context_status` roles map to `user` for the LLM. The UI hides them, and compaction skips them.
- Interactive history stays unchanged until compaction by default. Set `cleanup.preserve_prompt_cache: false` to restore opportunistic tool-result clearing. That policy trades prefix reuse for a smaller context.

Explicit changes can rebuild the prefix. These include `tool_search`, skill activation, session-mode or model changes, configuration updates, and dynamic tool availability. Removing a capability always takes effect. Adding a tool schema changes the prefix even when the array only grows. Sorting cannot eliminate that change.

Before each iteration request, the composer compares digests of the model selection, tool schemas, and system messages. A change produces an INFO log such as `Prompt prefix reset for conv …: tools, system changed`. The log contains component names, never prompt contents. Tool diagnostics also record `prefix_changes`. These indicate client-side changes, not a measured provider cache hit or miss.

Compaction deliberately rebuilds history. It resets injection cursors and prefix diagnostics, then the next turn establishes a fresh baseline. Configuration changes also use current system context immediately. A system-update notification does not preserve the old prefix.

## Context inspection

After each turn, the agent writes a diagnostics sidecar file (`workspace/sessions/{session_id}/{conv_id}/context.json`) with per-source token estimates, scoring details, memory candidate breakdowns, and cumulative cleanup stats from the lightweight clear tier (see above).

The `DiagnosticsAndTelemetryExtension` (`src/decafclaw/extensions/diagnostics_and_telemetry.py`, enabled by default) observes the turn loop and writes the request payload to a sidecar file (`workspace/sessions/{session_id}/{conv_id}/last_request.json`). Its `BEFORE_LLM_CALL` hook snapshots the model name, the finalized canonical messages list, the tools definition payload prepared for the provider, and the composer's per-source diagnostics; later iterations cannot mutate the captured snapshot. Its `ON_TURN_SETTLE` hook writes the last snapshot to disk in a background task, so the last LLM call in a multi-step turn wins. Each provider subsequently translates these canonical structures into its specific API wire format (e.g. Gemini `contents`/`systemInstruction` or OpenAI `input`). Any capture or write failure logs a warning at debug level without failing the turn. Because this sidecar records the full prompt and injected context, it holds injected vault content and the full system prompt on disk. Set `extensions.diagnostics_and_telemetry.enabled: false` to suppress the writes; the REST reader still serves any existing file.

**REST endpoints:**
- `GET /api/conversations/{id}/context` returns the diagnostics sidecar data (`context.json`).
  The generated client describes the diagnostics fields consumed by the inspector.
  The inspector retains those types through its state and rendering helpers.
  Optional fields can remain absent. A missing sidecar returns 404 and displays “No context data yet.”
  The route returns the stored data unchanged, including additional fields that the inspector does not use.
- `GET /api/conversations/{id}/context/raw` returns the raw last request payload (`last_request.json`) with `model`, `messages`, and `tools`, plus `sources` when the composer produced per-source diagnostics.
  Each `SourceEntry` records the lifecycle `slot` it mounted into (`head`, `delta`, `tail`, `epilogue`, or `working_memory`) and the originating `extension`, so the inspector can attribute hook-driven contributions (#1509).
  It requires authentication and applies the same conversation ownership/access checks as `/context`. If no request has been recorded yet, it returns 404.

**Web UI:** Click the context usage bar in the sidebar to open a popover with:
- **Diagnostics tab:**
  - Waffle chart (grid map) showing token allocation by source
  - Summary stats (estimated vs actual tokens, window size, compaction threshold)
  - Source breakdown table with token counts, item details, slot badges, and extension attribution
  - Memory candidates with composite scores, score breakdowns, and graph expansion provenance
- **Raw tab:**
  - "View source" inspection of the last request sent to the model
  - Model name and counts of messages and tools
  - A slot-grouped contribution list (HEAD, DELTA, TAIL, EPILOGUE, WORKING MEMORY) with extension badges, a dashed **KV cache boundary** marker after HEAD, and the provider cacheable-prefix explanation
  - Full formatted JSON of messages and tool definitions
  - Copy button to copy the raw request JSON to the clipboard

## Canvas tools

Five canvas tools are always-loaded (non-deferrable) so the agent can drive
the canvas panel from any context without activating a skill. Phase 4 uses
explicit tab IDs; the Phase 3 implicit-active-tab tools (`canvas_set`,
no-id `canvas_update`) are removed.

- `canvas_new_tab(widget_type, data, label?, artifact_id?, background?)` —
  append a new tab to the canvas and return `tab_id` in
  `ToolResult.data["tab_id"]`. Validates widget type + data schema.
  Foreground (default) selects the tab and reveals the panel. With
  `background=true` the current tab stays selected and a dismissed panel
  stays dismissed; an empty canvas adopts the new tab as its valid initial
  selection but remains hidden until the user opens it.
- `canvas_update(tab_id, data)` — replace the data payload of the
  identified tab in place; errors `[error: tab '{id}' not found]` on
  unknown id. Preserves panel-hidden state.
- `canvas_close_tab(tab_id)` — remove the identified tab; activates left
  neighbor (else right; else clears active). Last tab closed → panel hides.
- `canvas_clear()` — empty all tabs and clear `active_tab`; hide the panel.
- `canvas_read()` — return full canvas state `{active_tab, tabs: [{id,
  label, widget_type, data}, ...]}` via `ToolResult.data`.

Each successful call emits a `canvas_update` WebSocket event (with a `kind`
field: `new_tab`, `update`, `close_tab`, `set_active`, or `clear`) to
connected clients. `new_tab` events also carry `background` so clients can
preserve the reader's selection and panel dismissal state. The canvas state persists in
`workspace/sessions/{session_id}/{conv_id}/canvas.json`.

## Key files

- `src/decafclaw/context_composer.py` — unified context assembly pipeline
- `src/decafclaw/memory_context.py` — vault retrieval, graph expansion, scoring
- `src/decafclaw/prompts/AGENT.md` — bundled behavioral core prompt (identity + behavior)
- `src/decafclaw/prompts/__init__.py` — prompt assembly logic
- `src/decafclaw/agent.py` — agent loop, iteration-level tool list building
- `src/decafclaw/tools/tool_registry.py` — tool classification and deferral
- `src/decafclaw/compaction/__init__.py` — conversation summary generation
- `src/decafclaw/compaction/cleanup.py` — lightweight tool-result clearing tier (#298)
- `src/decafclaw/compaction/decisions.py` — structured decision slice threaded through compaction (#302)
- `src/decafclaw/frontmatter.py` — YAML frontmatter parsing

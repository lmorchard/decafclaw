# Extensions

Runtime middleware extensions subscribe lifecycle hooks on the `EventBus` without modifying core turn code. Configure under `config.extensions` (`ExtensionConfig`: `enabled`, `type`, `options` in [`config_types.py`](../../src/decafclaw/config_types.py)). See [Configuration — `extensions`](../setup/config.md#skills-extensions-env).

## How it works

Extensions subscribe to `TurnLifecycle` hooks on the `EventBus`; the manager invokes them in phase order around the LLM call, and hook results are folded into the context or ignored. Registration lives in the type registry (`extensions/`), default-on extensions are seeded per agent, and every failure path is fail-open so a broken extension can never stall a turn.

## Protocol

```python
class Extension(Protocol):
    def enable(self, bus: EventBus) -> list[str]: ...
    def disable(self, bus: EventBus) -> None: ...
```

`BaseExtension` (`src/decafclaw/extensions/__init__.py`) stores subscription IDs and implements `disable`. `ExtensionManager` manages registration, activation, and bus bookkeeping.

## Lifecycle hooks

### `TurnLifecycle.PRE_COMPOSE`

Async collector dispatched in two waves before turn assembly:
- Fixed-cost hooks run first; extensions setting `consumes_dynamic_budget = True` run in wave 2 after `ComposerState.dynamic_token_budget` is computed.
- Hooks return `None`, legacy `str`/`list[str]` (coerced to `recalled_facts` inside `WORKING_MEMORY`, subject to `lifecycle.pre_compose_token_ceiling`), or `ContextContribution(slot, messages, source_entry, provenance)` (`HEAD`, `DELTA`, `TAIL`, `EPILOGUE`, `WORKING_MEMORY`). See [Context Composer](context-composer.md#pre_compose-slots).
- Per-hook timeout: `lifecycle.pre_compose_timeout` (default 300 ms) or `BaseExtension.pre_compose_timeout` override. Failures and timeouts are logged and skipped; caller cancellation propagates. State cursors must advance synchronously right before returning.

### `TurnLifecycle.CANDIDATE_RESPONSE`

Runs sequentially when a no-tool assistant response is ready. Hooks receive `(ctx, candidate: CandidateResponse)` and return `None` or `CandidateVerdict(reject, text, archive_messages, retry_messages)`. First verdict wins; per-turn state lives in `candidate.state[<key>]`.

### `TurnLifecycle.PRE_COMPACTION`

Runs before `compact_history` summarizes history (`(ctx, history)`), bounded by `lifecycle.pre_compaction_timeout` (default 2 s) or `BaseExtension.pre_compaction_timeout`.

### `TurnLifecycle.TOOL_RESULT`

Runs inside `execute_single_tool` after the tool returns but before the result is published, truncated into a `tool_outputs` capture, added to context, or archived (`(ctx, ToolResult)`). Hooks may mutate the result (redaction/annotation) or return a replacement. Failures are logged and skipped; caller cancellation propagates. `POST_TOOL_RESULT` is an alias.

## Type registry & loading

Register factories via `register_extension_type(name, factory, *, default_enabled=False)` (`Callable[[dict[str, Any], Config], Extension]`). `ensure_builtin_extension_types()` imports all built-in modules lazily.

`init_extensions(config, bus)` enables each configured entry in insertion order (fail-open on errors). `default_enabled=True` types are automatically seeded by `load_config` unless overridden by an explicit config entry.

**Options precedence:** core extensions extracted from legacy top-level config blocks read `extensions.<name>.options.<param>` → `config.<section>.<param>` → default.

**Secret options:** `extensions.*.options.api_key` is automatically redacted from admin config reads and `config show`; other secret option keys must be added to `secret_policy.redact_paths`.

## Built-in default-enabled extensions

| Extension | Hook / Mechanism | Role | Reference |
|---|---|---|---|
| `compaction` | Direct manager service | Proactive + overflow compaction gating (`max_tokens`, `threshold_ratio` options); also the delegation target for the idle auto-compaction sweep (`idle_compaction.py`, #2736) | [Context Composer](context-composer.md#token-budget--compaction-gating) |
| `diagnostics_and_telemetry` | `BEFORE_LLM_CALL`, `ON_TURN_SETTLE` | Writes `last_request.json` and Prometheus `llm_tokens_total` | [Context Composer](context-composer.md#context-inspection) |
| `mentions` | `PRE_COMPOSE` (`TAIL`) | `@path` workspace files and `@mcp:server/resource` mentions | [Context Composer](context-composer.md#what-the-agent-sees) |
| `output_guard` | `TOOL_RESULT` | Scans/redacts tool results for injection and credentials before context and archive | [Output Guard](#output-guard) |
| `preempt_hints` | `PRE_COMPOSE` (`EPILOGUE`) | Keyword-matched deferred tool & skill hints | [Pre-emptive Tool Search](../tools/preemptive-tool-search.md) |
| `recent_journal` | `PRE_COMPOSE` (`WORKING_MEMORY`) | Unseen recent journal entries | [Context Composer](context-composer.md#vault-guide-standing-models-and-recent-journal) |
| `scratchpad_notes` | `PRE_COMPOSE` (`WORKING_MEMORY`) | Unseen per-conversation `notes.md` entries | [Notes](../memory/notes.md) |
| `standing_models` | `PRE_COMPOSE` (`HEAD`) | L1 abstracts of `memory.standing_models` pages | [Context Composer](context-composer.md#vault-guide-standing-models-and-recent-journal) |
| `vault_guide` | `PRE_COMPOSE` (`HEAD`) | Vault root `AGENTS.md` instructions | [Context Composer](context-composer.md#vault-guide-standing-models-and-recent-journal) |
| `vault_references` | `PRE_COMPOSE` (`TAIL`) | Explicit `@[[Page]]` mentions and open UI wiki page | [Vault](../memory/vault.md) |
| `vault_retrieval` | `PRE_COMPOSE` (`WORKING_MEMORY`, wave 2) | Hybrid dense + FTS5 proactive vault retrieval | [Context Composer](context-composer.md#vault-retrieval--scoring) |
| `voice_style` | `PRE_COMPOSE` (`HEAD`) | Spoken-reply guidance (concise answers, verbal tool cover) when the conversation's `reply_style` preference is `"voice"` (#1284) | [Context Composer](context-composer.md#vault-guide-standing-models-and-recent-journal) |

### Output Guard

`output_guard` (`src/decafclaw/extensions/output_guard.py`) filters tool
*results*. The deterministic regex tier detects instruction-override phrases,
system-role injection, cloud-metadata URLs, suspicious encoded blobs, and
credentials (API keys, JWTs, private-key blocks, credential-named URL query
parameters). Credentials are redacted to placeholders before the result enters
context, a spill capture, or the archive. Flagged results get a
`[security-warning: ...]` marker but are never suppressed, and a clean success
keeps `is_error` false. On top of the guard's own regex tier, the shared #2444
scrubber (`src/decafclaw/output_redaction.py`) redacts high-confidence secrets
— URL userinfo credentials, HTTP Authorization headers, and
runtime-configured secret values (credential-shaped `env` keys plus operator
corrections via `secret_policy.env_secret_keys` / `env_non_secret_keys`,
#2607) — to `<redacted>`; the same scrubber also
protects saved `tool_outputs` capture artifacts and shell stdout/stderr spill
artifacts.

Options:

| Option | Default | Meaning |
|---|---|---|
| `llm_tier` | `false` | Enable the optional LLM judge. Risk merges as `max(regex, llm)`, so the judge can raise but never lower a regex finding. |
| `llm_enabled` | — | Alias for `llm_tier`. |

Warnings survive `PRE_COMPACTION` summarization: `compact_history` scans the
messages being summarized for the marker and prepends the unique flags to the
rebuilt summary. Disable the extension with
`extensions.output_guard.enabled: false`.

## Opt-in extensions

### `mem0` (`src/decafclaw/extensions/mem0.py`)

Local-first Qdrant + FastEmbed + OpenAI-compat semantic memory (`PRE_COMPOSE` search, `ON_TURN_SETTLE` extraction; `pre_compose_timeout = 5.0`). Offloads sync client calls via `asyncio.to_thread` with locks inside the worker thread. Options: `qdrant_path` (`data/mem0_qdrant`), `qdrant_url`, `embedder_model` (`BAAI/bge-small-en-v1.5`), `llm_base_url`, `llm_model`, `api_key`, `top_k` (5), `pre_compose_timeout` (5.0).

Requires optional extra: `uv sync --extra memory` (and `uv run --extra memory decafclaw` in systemd). Legacy `memory.provider: "mem0"` config auto-migrates in memory with a deprecation warning.

### `improvement_scout` (`src/decafclaw/extensions/improvement_scout.py`)

Out-of-band `ON_TURN_SETTLE` observer for harness friction (tool `[error:` / non-zero exit, or user corrections). Clean turns short-circuit before any LLM call; candidate turns are evaluated and appended to `workspace/improvement_inbox.jsonl` (deduped for `dedup_ttl_seconds`). Fails open.

Options: `model` (default: `effective_default_model`), `dedup_ttl_seconds` (3600), `max_transcript_chars` (12000). **Privacy:** sends raw unredacted transcript tails to the configured model; use a local or trusted model.

Triage uses `contrib/skills/improvement-inbox`; the companion batched scan for invisible repeated toil is [Procedural Toil Audit](../tools/toil-audit.md).

### `reflection` (`src/decafclaw/extensions/reflection.py`)

Response judge + retry loop on `CANDIDATE_RESPONSE` (#1508). Opt-in (#2580): not default-enabled, so `load_config` seeds no entry and a default agent makes no judge calls. An explicit `extensions.reflection` entry mounts the hook, and `reflection.enabled: true` (also default `false`) lets the judge run — keep both for narrow, evidence-bearing judges such as source grounding (#529) or pre-write safety (#530). See [Self-Reflection](../behavior/reflection.md).

## Configuration

Configured per extension under `config.extensions` (`ExtensionConfig`: `enabled`, `type`, `options`). See [Configuration — skills, extensions, env](../setup/config.md#skills-extensions-env).

## See also

- [Context Composer](context-composer.md)
- [Reflection](../behavior/reflection.md)
- [Asides](../behavior/asides.md)
- [Pre-emptive Tool Search](../tools/preemptive-tool-search.md)
- Tests: [`tests/test_extensions_registry.py`](../../tests/test_extensions_registry.py), [`tests/test_reflection_extension.py`](../../tests/test_reflection_extension.py)

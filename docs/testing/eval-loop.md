# Eval Loop

DecafClaw includes an eval harness for testing prompts and tools with real LLM calls.

## Running evals

```bash
make eval                                            # Run all YAML suites (default model)
make eval-repeat                                     # Repeat the suite under one config (noise floor, #650)
make eval-matrix MATRIX_MODELS=model-a,model-b       # Run the suite across models; combined report (#350)
make eval-history                                    # Print pass-rate trend
make eval-inventory                                  # Print suite inventory table
make eval-inventory-json                             # Print suite inventory as JSON
uv run python -m decafclaw.eval evals/memory.yaml    # Run one file
uv run python -m decafclaw.eval evals/ --model gemini-3.8-flash --verbose --concurrency 1
uv run python -m decafclaw.eval evals/ --models gemini-3.8-flash,gemini-3-pro
```

Results are published through `evals/history.jsonl`; see [Publishing results](#publishing-results-committed-history-and-the-weekly-scheduled-run) for the committed design and the weekly scheduled run.

## Matrix runs (multi-model)

`--models a,b,c` (or `make eval-matrix MATRIX_MODELS=...`) runs the full suite once per model, sequentially, so models that fail differently are visible at a glance (#350). `--models` is mutually exclusive with `--model` and cannot be combined with `--repeat`.

Each model's run writes its own bundle under `evals/results/{timestamp}-matrix/{model}/` (`results.json`, plus `reflections/` when reflection is configured). All model bundles share one timestamp, taken from the first run. Failure reflections are skipped in matrix mode — N models would multiply judge calls, the same reason repeat mode skips them. Each model's run still appends one line to `evals/history.jsonl`.

The combined report lands at the top of the matrix bundle:

- `matrix.md` — per-model pass/fail breakdown (table) plus the cross-model diff: every test whose outcome disagrees between models ("passed on flash but failed on pro" and vice versa).
- `matrix.json` — the same data machine-readably: `models`, `per_model` summaries (`passed`/`failed`/`total`/`pass_rate`/tokens), and `flips` (`{test, statuses: {model: status}}`).

The run exits 1 if any model had a failure or the waste-rate threshold was exceeded.

## System prompt

Eval turns assemble the real system prompt via `load_system_prompt(config)` after applying the per-case sandbox. The sandbox redirects `agent.data_home` to a temporary directory and clears `extra_skill_paths` to `[]` so local `USER.md` overrides and personal skills do not leak into eval runs.

## Test case format

Eval suites are YAML files containing a list of test cases:

```yaml
- name: "saves to journal when asked"
  input: "Remember that my favorite color is blue"
  expect:
    response_contains: "blue"
    max_tool_calls: 5
    max_tool_errors: 0
```

| Field | Description |
|---|---|
| `name` | Test name |
| `input` | User message for a single-turn test |
| `turns` | List of `{input, expect}` for multi-turn tests |
| `setup` | Fixture setup (see [Setup fields](#setup-fields)) |
| `expect` | Turn assertions (see [Expect assertions](#expect-assertions)) |
| `allowed_tools` | Tool allowlist for the test |
| `tests` | Failure-mode axis tag or list (`retrieval`, `routing`, `answer_quality`, `workflow_discipline`, `compaction`) |

### Setup fields

| Field | Description |
|---|---|
| `setup.skills` | List of skill names to pre-activate before the test case |
| `setup.memories` | List of `{content, tags}` seeded as journal entries (and indexed if `semantic`) |
| `setup.workspace_files` | Map of `{relative_path: content}` seeded into the test workspace |
| `setup.admin_files` | Map of `{relative_path: content}` seeded into `config.agent_path` |
| `setup.conversation_history` | List of message dicts (`{role, content, ...}`) written to `{workspace}/conversations/eval/archive.jsonl` and pre-loaded into history |
| `setup.embeddings_fixture` | Path to a pre-built `embeddings.db` to copy into the workspace |
| `setup.auto_confirm` | Default `true`. Auto-approve or deny tool confirmation requests |
| `setup.config_overrides` | Map of dotted config paths to values applied for this test only |

Unknown `setup.*` keys fail validation. `tests/test_eval_setup_overrides.py` checks `_KNOWN_SETUP_KEYS` in `eval/runner.py` against the table above.

### Config overrides

`setup.config_overrides` applies dotted paths via recursive `dataclasses.replace`. Typos and empty `config_overrides:` blocks raise errors. `agent.data_home` and `agent.id` are applied afterward so tests stay sandboxed.

Common overrides:
- `reflection.enabled`: reflection is opt-in (#2580) — the default config makes no judge calls, so `expect_no_tool` cases need no override. The eval runner mounts the judge hook only for cases that set this flag (#2581). Set `reflection.enabled: true` only for cases that exercise the judge, and bound them with `max_tool_calls`/`max_tool_errors` because judge retries can invoke tools.
- `agent.max_tool_iterations`: test budget exhaustion and grace turns.
- `vault_retrieval.mode`: test `always`, `headlines`, `tapered`, or `on_demand`.

### Expect assertions

| Field | Type | Semantics |
|---|---|---|
| `response_contains` | str / list / `re:pattern` | OR match (case-insensitive unless `re:`) |
| `response_contains_all` | str / list / `re:pattern` | AND match |
| `response_not_contains` | str / list | AND exclusion (case-insensitive) |
| `max_tool_calls` | int | Max tool calls allowed in the turn |
| `max_tool_errors` | int | Max `[error` tool results allowed in the turn |
| `expect_tool` | str / list | OR match on parent-agent tool calls |
| `expect_no_tool` | str / list | AND exclusion on parent-agent tool calls |
| `expect_tool_count_by_name` | dict[str, int] | Exact call counts per named tool |
| `expect_tool_args` | dict / list[{tool, args}] | Subset match on at least one call per spec |
| `compaction_occurred` | bool | Asserts on the real `compaction_end` event: `true` requires a *successful* compaction pass during the case; `false` requires none |
| `history_tokens_after` | `"<op> <expr>"` | Compare the post-compaction history-token estimate against `before` (=`history_tokens_before`) or a literal, e.g. `"< 0.6 * before"` |
| `message_count_after` | `"<op> <expr>"` | Same comparative shape on message counts (`before` = `before_messages`) |
| `archived_roles_not_contains` | str / list | Roles that must not survive into the post-compaction (compacted) history sidecar |

Unknown `expect` keys raise, on presence, per the same convention as `setup.*` keys. `tests/test_eval_compaction_assertions.py` checks `_KNOWN_EXPECT_KEYS` in `eval/runner.py` against the table above.

### Compaction assertions

Compaction assertions (#1832) make compaction outcomes falsifiable. They read the real `compaction_end` event `compact_history` publishes on the case's event bus — never a proxy like "a summary message appears" — plus the persisted compacted-history sidecar:

| Assertion | Meaning |
|---|---|
| `compaction_occurred: true\|false` | Did a compaction pass run during this case? `true` requires at least one event with `success: true`; a pass that ran and failed does not count. |
| `history_tokens_after: "<expr>"` | Compare the post-compaction token estimate against `history_tokens_before` (via `before`) or a literal. |
| `message_count_after: "<expr>"` | Same shape, on message count (`before` = `before_messages`). |
| `archived_roles_not_contains: tool` | Nothing with this role survived into the compacted history. |

Comparison expressions have the form `"<op> <expr>"` with op in `< <= > >= == !=` and expr over numeric literals, `before`, and `+ - * /` (plus unary minus). The comparative forms are the load-bearing ones — an absolute threshold is brittle across models and fixture sizes:

```yaml
- name: "compaction shrinks history"
  input: "..."
  setup:
    conversation_history: [...]       # enough seeded turns to exceed the threshold
    config_overrides:
      compaction.max_tokens: 2000     # lower the threshold so compaction fires
      compaction.memory_sweep_enabled: false   # optional: skip the sweep's LLM cost
  expect:
    compaction_occurred: true
    history_tokens_after: "< 0.6 * before"
    message_count_after: "< before"
    archived_roles_not_contains: tool
```

A case that triggers compaction but does **not** shrink history fails loudly: `history_tokens_after: "< before"` compares the event's own post-compaction measurement against its pre-compaction one, so a compaction that rewrites without shrinking (the #1823 shape) fails with the actual values in the reason.

**Runtime cost per case:** a case that triggers compaction pays for a real summarization LLM call (the auxiliary model) on top of its own turn — on the order of a minute per triggering case plus real token spend — and the outcome is nondeterministic because the summary is model-written. Budget two or three such cases, not a suite. `archived_roles_not_contains` passes vacuously when compaction never ran (no sidecar exists), so pair it with `compaction_occurred: true` in cases that must compact.

**Eval-mode mounting (#1833):** the runner mounts the compaction extension for every eval case. `find_compaction_extension` only sees extensions registered on the case's manager, so without a compaction entry there it returns None, proactive compaction is skipped, and every compaction assertion fails with "no compaction_end event observed" regardless of case config. The mount is baseline-neutral: with default thresholds no eval case compacts. A base config entry with `extensions.compaction.enabled: false` is respected. See `evals/compaction.yaml` for the suite that exercises these assertions.

### Post-turn workspace assertions (`expect_workspace`)

Run once after all turns complete:
- `workspace_files`: `{rel_path: substring_or_regex}` (checks existence and content)
- `workspace_file_exists`: list of workspace-relative paths
- `workspace_file_absent`: list of workspace-relative paths

### Semantic search and commands

- For semantic search tests, supply `setup.embeddings_fixture` (for example `evals/fixtures/cat-facts-embeddings.db`, rebuilt via `make build-eval-fixtures`) so proactive retrieval does not answer before `vault_search` runs.
- User-invokable `/foo` and `!foo` commands dispatch before the agent turn.

## Result bundles, diagnostics, and scorecard

Each run writes `evals/results/{timestamp}-{model}/results.json` and failure reflections under `reflections/` (`--judge-model <model>`).

`decafclaw.eval.diagnostics.build_turn_diagnostics` attaches per-turn diagnostics from `context.json` (`tokens_by_section`, `total_tokens_estimated`, `total_tokens_actual`, `context_window_size`, `compaction_threshold`, `active_tools`, `deferred_tools`, `retrieved_candidates`) plus derived `files_read`, `files_cited`, and `tool_calls`.

`decafclaw.eval.diagnostics.audit_wasted_turns` flags redundant/no-op/repeated tool turns in each case's agent-produced transcript (#2285): duplicate identical calls (same tool + arguments, key-order-insensitive), repeated discovery/setup calls (`DISCOVERY_SETUP_TOOLS`, default `activate_skill`), and retries after tool errors. Each case result carries a `wasted_turn_audit` block (`wasted_turns`, `total_turns`, `waste_rate`, `offending_tools`, `findings`); `aggregate_wasted_turns` folds them into `summary.wasted_turn_audit`, printed at the end of every run. The audit is report-only by default — `--max-waste-rate <0-1>` exits 1 when the aggregate rate exceeds the threshold. `evals/history.jsonl` records carry `wasted_turns`/`total_tool_turns`/`waste_rate` for trend visibility.

`decafclaw.eval.diagnostics.detect_json_dump` (#2211) separates two failure classes that `expect_tool` collapses: a model that declined to act, and a model that tried to act through the wrong channel — a JSON blob like `{"tool": "bash", "command": "ls"}` written as prose instead of a function call. When a case **fails** and its final response text contains a JSON object whose top-level keys intersect `TOOL_CALL_JSON_KEYS` (`tool`, `command`/`cmd`, `args`/`arguments`, `path`/`file_path`, `url`, `query`, `pattern`), that case result carries `json_dump: true`; `summary.json_dumps` counts flagged cases (printed at the end of the run, the way Turnstone's `json_dumps` counter is) and `evals/history.jsonl` records carry `json_dumps` for trend visibility. Report-only — pass/fail is unaffected. Passing runs are never flagged, even when their text mentions JSON.

Cases tagged with `tests:` feed the axis scorecard (`retrieval`, `routing`, `answer_quality`, `workflow_discipline`, `compaction`, plus `untagged`). `make eval-history` prints pass-rate trends from `evals/history.jsonl`. `make eval-inventory` derives a read-only suite table across `evals/**/*.yaml`.

## Repeat runs: the noise floor (#650)

LLM nondeterminism means a case can flip pass/fail run-to-run under an *identical* config. Before any config sweep can claim a knob "broke 3 cases", that baseline flip rate has to be known — otherwise configuration decisions get made on coin flips with a number attached.

`--repeat N` runs the suite N times against one fixed config and reports per-case flip rates:

```bash
make eval-repeat                                        # REPEAT=3 by default
uv run python -m decafclaw.eval --repeat 5 evals/memory.yaml
```

Each iteration writes its own bundle (`evals/results/{timestamp}-{model}-iter{i}/`) and appends one line to `evals/history.jsonl` — the spread across those lines is the noise floor made visible in trends. The report classifies every case:

- **stable-pass / stable-fail** — deterministic under the fixed config. A deterministic *failure* fails every iteration: a real failure, not noise.
- **flaky** — outcomes disagree between iterations. Its pairwise **flip rate** is the fraction of iteration pairs that discord; the aggregate discordance rate (pooled across cases) is the floor any future config comparison must exceed to count as signal.

The analysis is also written as JSON (`evals/results/noise-floor-{timestamp}-{model}-x{N}.json`) for tooling — that artifact is what a future `--sweep` mode reads to suppress or flag differences that fall within the floor. The pure analysis functions live in `decafclaw.eval.repeat` (`analyze_repeats`, `render_noise_report`); `tests/test_eval_repeat.py` covers the math and the CLI wiring without any LLM calls.

Failure reflections are skipped in repeat mode: N iterations would multiply judge calls by N, and the deliverable is the flip report. The exit code mirrors single-run mode (1 when any iteration had case failures). Part 3 (sweep mode) is deliberately gated on this measurement existing first — see #650.

## Publishing results: committed history and the weekly scheduled run

`evals/history.jsonl` is the published record: one append-only summary line per run, **committed to git** so pass-rate trends survive fresh clones and can be reviewed in a PR. The per-run detail bundles stay in the gitignored `evals/results/` directory — only the summary line is published. The `Last run` / `Pass rate` columns of `make eval-inventory` read this file; its `—` means **"no record on this clone"**, not "never run" — before a run publishes a line, a fresh clone shows `—` everywhere.

A scheduled agent turn runs the full suite on a **weekly** cadence on the credentialed host and delivers the new history line as a **PR**, never a direct commit to main — the line stays reviewable. The schedule template is [`evals/schedules/weekly-eval-run.md`](../../evals/schedules/weekly-eval-run.md); install it by copying it into the agent's admin schedules directory (`data/{agent_id}/schedules/weekly-eval-run.md`, see [schedules](../behavior/schedules.md)). Its `allowed-tools` `shell(...)` patterns are the pre-approval grant for the unattended turn; tighten or widen them when installing.

Publication procedure per run:

1. Branch from `origin/main` and run `make eval` — a nonzero exit on case failures is expected; the history line is appended either way.
2. Confirm `evals/history.jsonl` gained exactly one line; if not, report the failure instead of opening an empty PR.
3. Commit only that file, push, and open a PR with the run summary (model, passed/total, failures, trend via `make eval-history`). Merging stays a human decision.

`tests/test_eval_history_publication.py` pins both halves of the layout: the summary JSONL must stay committable and `evals/results/` must stay ignored, and the schedule template must keep parsing as a valid weekly cron.

## Tool-choice disambiguation eval

`make eval-tools` (`python -m decafclaw.eval.tool_choice evals/tool_choice/`) sends one completion per case with all core and skill tool schemas loaded (plus `<tool_guidance>`) and records the first `tool_calls` pick against `expected` and `near_miss`.

```yaml
- name: vault-vs-conv-decisions
  scenario: "What did we decide about the auth middleware rewrite last month?"
  expected: vault_search
  near_miss: [conversation_search]
```

Flags: `--model`, `--models`, `--matrix`, `--include-mcp`. Run `make eval-tools` whenever you edit tool descriptions.

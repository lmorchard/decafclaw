# Self-Reflection

Self-reflection (`ReflectionExtension` in `src/decafclaw/extensions/reflection.py`) evaluates no-tool responses via the `CANDIDATE_RESPONSE` lifecycle hook and feeds critiques back for retry (Reflexion pattern). It is **opt-in** (#2580): a default configuration mounts no judge hook, and the judge code stays available for narrow, evidence-bearing judges such as source grounding (#529) or pre-write safety (#530).

## How it works

1. On a no-tool assistant response, `ReflectionExtension` invokes a judge LLM (`reflection.py`) with the user's turn message, condensed tool calls/results (each truncated to `reflection.max_tool_result_len`, default 2000), and the candidate response.
2. Judge outputs `{"pass": true/false, "critique": "..."}`.
3. **Pass:** delivers response normally.
4. **Fail:** keeps the failed assistant message in history, injects the critique as a `user`-role message, and loops back inside `max_tool_iterations` (up to `reflection.max_retries`, default 2; budget exhaustion triggers the grace turn).

## Configuration

Opting in takes two keys: an `extensions.reflection` entry mounts the hook, and `reflection.enabled: true` lets the judge run. See [Configuration — `reflection`](../setup/config.md#reflection-loop_breaker-reminders-lifecycle-workflow) and [Extensions — Reflection](../architecture/extensions.md#opt-in-extensions):

```json
{
  "extensions": {
    "reflection": {
      "enabled": true
    }
  },
  "reflection": {
    "enabled": true,
    "verifier_model": "claude-haiku",
    "max_retries": 2,
    "visibility": "hidden"
  }
}
```

- With no `extensions.reflection` entry (the default) the hook is not mounted at all; `extensions.reflection.enabled: false` removes it again after an explicit mount.
- `reflection.enabled: false` skips judging while keeping the hook mounted.
- `reflection.visibility`: `hidden` (default), `visible` (show retries only), or `debug` (show all evaluations).
- **Judge model resolution (`effective_judge_model`):** sidecar `verifier_model` → `reflection.verifier_model` → sidecar `reflection_model` → `reflection.model` → `default_model` (when no reflection model is set) → legacy `reflection.resolved()`. Pickers live in **⚙ Agent Config → Models** (updates `model_catalog.json` without restart).
- **Custom judge prompt:** Override `src/decafclaw/prompts/REFLECTION.md` at `data/{agent_id}/REFLECTION.md` (uses Python `str.format()` with `{user_message}`, `{tool_results_summary}`, `{agent_response}` — escape literal `{`/`}` as `{{`/`}}`).

## Skip conditions & failure handling

Skipped when disabled, `ctx.is_child` (`skip_reflection`), cancelled, empty response, max iterations hit, or `max_retries` exhausted (appends model-picker escalation suggestion).

Fail-open: judge network/parse errors log and treat the candidate as passing.

## Metrics

`reflection_metrics.py` appends metadata-only rows (`outcome` ∈ `passed_first | passed_after_retry | loop_exhausted | errored | skipped_empty`, `retry_count`, `judge_prompt_tokens`, `judge_completion_tokens`, `char_delta`, `overlap_ratio`, `critique_fingerprint`) to `{workspace}/reflection/metrics.jsonl`. The subscriber is wired only when the judge is enabled (#2581): `telemetry.reflection_metrics_enabled` stays the kill switch for the sidecar, but a default run (no `reflection.enabled: true`) mounts no subscriber and writes zero rows. `make reflection-stats` is an opt-in inspection command that aggregates the sidecar of runs where the judge ran.

## Source-grounding judge (#529)

A separate, opt-in judge mode for answers drawn from vault or workspace documents: when `reflection.grounding_check: true` (default `false`) and the turn used a retrieval tool (`vault_read`, `vault_search`, `workspace_read`, `workspace_search`), the candidate response is judged by a grounding prompt instead of the general response prompt (`reflection.judge_for_turn` routes per turn). Turns without retrieval tools keep the general judge; conversational and general-knowledge turns are out of scope.

The judge verifies that the response's factual claims match the retrieved content:

- **Pass:** every specific claim is supported by (or a faithful paraphrase of) the retrieved content — including honest hedges when the documents do not contain the answer.
- **Fail:** the response invents specifics the retrieved content does not support, or contradicts it. The critique returns to the agent as a retry message, same budget and visibility rules as the general judge.
- **Judge errors fail open**, mirroring the general judge.

Judge-model routing inherits the shared ladder above (`reflection.verifier_model`, #591). The prompt template is `src/decafclaw/prompts/REFLECTION_GROUNDING.md`, overridable per agent at `data/{agent_id}/REFLECTION_GROUNDING.md` (Python `str.format()` placeholders `{user_message}`, `{tool_results_summary}`, `{agent_response}`, `{retrieved_context}`, `{prior_turn_tools}`; escape literal braces as `{{`/`}}`).

## Pre-write safety judge (#530)

A separate, opt-in judge that evaluates file writes **before** they execute: `src/decafclaw/pre_write_safety.py`, gated in `tool_execution.py`'s `_execute_single_tool_impl`. It covers the mutating file tools `workspace_write`, `workspace_edit`, `vault_write`, and `vault_edit`; read-only and append-only tools (`notes_append`, `vault_journal_append`) are out of scope.

Enable with `reflection.pre_write_safety_judge: true` (default `false`; no `extensions.reflection` entry needed — this judge does not ride the candidate-response hook). On each gated call the judge LLM receives the user's latest message, the proposed arguments, and the target file's current content (best-effort, truncated), and returns `{"verdict": "proceed" | "confirm" | "abort", "critique": "..."}`:

- **proceed / confirm:** the write executes. `confirm` has no interactive dialog in this slice (out of scope), so it executes and the critique is logged.
- **abort:** the write is blocked before disk mutation; the critique returns to the agent as a synthetic `[error: ...]` tool result. The block does not count toward the per-tool circuit breaker: the result carries an explicit `ToolStatus.DENIED` (the same contract as the shell approval gate, #2395), so telemetry and audit consumers classify the working guard as a denial, not a tool failure.
- **Judge errors fail open:** a judge call exception or unparseable verdict logs and lets the write proceed, mirroring the response judge.

Judge-model routing inherits the shared ladder above (`reflection.verifier_model` keeps the judge on a distinct model, #591). The prompt template is `src/decafclaw/prompts/PRE_WRITE_SAFETY.md`, overridable per agent at `data/{agent_id}/PRE_WRITE_SAFETY.md` (Python `str.format()` placeholders `{user_message}`, `{tool_name}`, `{tool_args}`, `{current_content}`; escape literal braces as `{{`/`}}`).

## See also

- [Loop Breaker](loop-breaker.md)
- [Extensions](../architecture/extensions.md)
- [Metrics](../architecture/metrics.md)
- Tests: [`tests/test_reflection.py`](../../tests/test_reflection.py), [`tests/test_reflection_extension.py`](../../tests/test_reflection_extension.py), [`tests/test_reflection_metrics.py`](../../tests/test_reflection_metrics.py), [`tests/test_tool_execution.py`](../../tests/test_tool_execution.py) (pre-write judge section)

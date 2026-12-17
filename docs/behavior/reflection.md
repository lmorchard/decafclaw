# Self-Reflection

Self-reflection (`ReflectionExtension` in `src/decafclaw/extensions/reflection.py`) evaluates no-tool responses via the `CANDIDATE_RESPONSE` lifecycle hook and feeds critiques back for retry (Reflexion pattern).

## How it works

1. On a no-tool assistant response, `ReflectionExtension` invokes a judge LLM (`reflection.py`) with the user's turn message, condensed tool calls/results (each truncated to `reflection.max_tool_result_len`, default 2000), and the candidate response.
2. Judge outputs `{"pass": true/false, "critique": "..."}`.
3. **Pass:** delivers response normally.
4. **Fail:** keeps the failed assistant message in history, injects the critique as a `user`-role message, and loops back inside `max_tool_iterations` (up to `reflection.max_retries`, default 2; budget exhaustion triggers the grace turn).

## Configuration

See [Configuration — `reflection`](../setup/config.md#reflection-loop_breaker-reminders-lifecycle-workflow) and [Extensions — Reflection](../architecture/extensions.md#built-in-default-enabled-extensions):

```json
{
  "reflection": {
    "enabled": true,
    "verifier_model": "claude-haiku",
    "max_retries": 2,
    "visibility": "hidden"
  }
}
```

- `reflection.enabled: false` skips judging while keeping the hook mounted; `extensions.reflection.enabled: false` removes the hook completely.
- `reflection.visibility`: `hidden` (default), `visible` (show retries only), or `debug` (show all evaluations).
- **Judge model resolution (`effective_judge_model`):** sidecar `verifier_model` → `reflection.verifier_model` → sidecar `reflection_model` → `reflection.model` → `default_model` (when no reflection model is set) → legacy `reflection.resolved()`. Pickers live in **⚙ Agent Config → Models** (updates `model_catalog.json` without restart).
- **Custom judge prompt:** Override `src/decafclaw/prompts/REFLECTION.md` at `data/{agent_id}/REFLECTION.md` (uses Python `str.format()` with `{user_message}`, `{tool_results_summary}`, `{agent_response}` — escape literal `{`/`}` as `{{`/`}}`).

## Skip conditions & failure handling

Skipped when disabled, `ctx.is_child` (`skip_reflection`), cancelled, empty response, max iterations hit, or `max_retries` exhausted (appends model-picker escalation suggestion).

Fail-open: judge network/parse errors log and treat the candidate as passing.

## Metrics

`reflection_metrics.py` (`telemetry.reflection_metrics_enabled: true`) appends metadata-only rows (`outcome` ∈ `passed_first | passed_after_retry | loop_exhausted | errored | skipped_empty`, `retry_count`, `judge_prompt_tokens`, `judge_completion_tokens`, `char_delta`, `overlap_ratio`, `critique_fingerprint`) to `{workspace}/reflection/metrics.jsonl`. Inspect with `make reflection-stats`.

## See also

- [Loop Breaker](loop-breaker.md)
- [Extensions](../architecture/extensions.md)
- [Metrics](../architecture/metrics.md)
- Tests: [`tests/test_reflection.py`](../../tests/test_reflection.py), [`tests/test_reflection_extension.py`](../../tests/test_reflection_extension.py), [`tests/test_reflection_metrics.py`](../../tests/test_reflection_metrics.py)

# Repetition Guard

Pure detection of degenerate token-repetition loops in LLM responses (`src/decafclaw/llm/repetition_guard.py`, #2436). Local MoE models (notably qwen4-35b-a3b on llama.cpp gateways) can repeat one unit verbatim until they hit max tokens or a stop sequence when running without a repetition penalty; looped text persisted into conversation history can re-seed the loop on the next turn.

This is distinct from the [loop breaker](loop-breaker.md), which watches repeated *tool calls* across turns. The repetition guard watches verbatim text repetition *inside a single response*.

## How it works

The guard watches for verbatim repetition **inside a single LLM response**. During streaming, `StreamRepetitionGuard` accumulates text and aborts on a trip (a non-retryable stream error); after the call, repetition-dominated responses are replaced with `REPETITION_NOTICE` and their tool calls dropped, so looped text never enters history.

## Detection

`is_repetition_dominated(text)` (completed responses) and `is_runaway_repetition(text)` (streaming fragments) share one conservative core:

- A repeated window must be at least **60 characters** long (`REPEAT_WINDOW`), appear at least **5 times** (`MIN_REPEATS`), and cover at least **50%** of the scanned region (`MIN_COVERAGE`).
- Only the trailing **2400 characters** are scanned (`TAIL_CHARS`): loops run to max tokens or a stop, so the repetition lives at the end.
- Texts shorter than **240 characters** are never flagged (`MIN_TEXT_LENGTH`).
- **Distinct-line escape:** when at least 50% of a region's lines are distinct, the text is legitimate structured output (tables, batch lists) and is never flagged (`DISTINCT_LINE_ESCAPE`).
- Candidate window lengths form a ladder (60/120/240/480) so unit lengths up to half of `TAIL_CHARS / MIN_REPEATS` are caught.

Short-unit loops (under the 60-char window) are deliberately out of scope; configure `presence_penalty` / `frequency_penalty` on the `ModelConfig` (see [providers](../setup/providers.md)) for mild repetition.

## Stream abort

`StreamRepetitionGuard` is a per-call text accumulator wired into `_call_llm_with_events` (`agent.py`): every `text` chunk of a streaming call is fed to it. On trip it raises `StreamRepetitionAbort`, which `StreamState.emit` propagates (unlike other callback errors, which are swallowed) so the provider's retry loop treats it as a non-retryable stream error and stops consuming the response instead of looping to max tokens.

After the call, the agent replaces a tripped (or repetition-dominated) response with `REPETITION_NOTICE`, an explicit error notice, and drops any tool calls. The looped text is never archived into history, so it cannot re-seed the loop on retry; the turn ends with the notice as the assistant message.

## Tests

`tests/test_repetition_guard.py`: detection thresholds (positive on periodic/line loops, negative on legitimate tables/code), guard abort semantics, `emit` propagation, provider early-stop, and the agent-level notice replacement.

## Configuration

No dedicated config keys; tune mild repetition with `presence_penalty` / `frequency_penalty` on the model — see [Providers](../setup/providers.md) and the [Configuration Reference](../setup/config.md).

## See also

- [Loop Breaker](loop-breaker.md)
- [Providers](../setup/providers.md)
- Tests: [`tests/test_repetition_guard.py`](../../tests/test_repetition_guard.py)

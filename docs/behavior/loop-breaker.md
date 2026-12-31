# Loop Breaker

Per-turn mechanical backstop (`src/decafclaw/loop_breaker.py`) against autonomous tool-call thrash inside `TurnRunner`, paired with prompt guardrails in `AGENT.md`.

## How it works

`TurnRunner` creates one `LoopBreaker` per turn (state never persists across turns). After each tool batch, calls are recorded as `CallSignature(tool_name, fingerprint, is_error, args_text, error_text)` using canonical JSON (`_render_args()`, `summarize_args` capped at 400 chars preserving whitespace, `summarize_error` flattened at 300 chars).

### Mutation reset (`loop_mutates` / `loop_reads`)

A fingerprint is tool name plus arguments, so for a tool whose arguments name a **location or command** — `scavenger_env_sync`, `scavenger_env_exec`, `ssh_copy`, `ssh_exec`, `shell` — an identical-args repeat is often the correct next step: the payload that changed lives in a file edited between calls, not in the arguments (#2860).

Tools therefore opt into state metadata on their own `TOOL_DEFINITIONS` entry, resolved by `resolve_loop_policies` from the active definitions (same sources and precedence as the batch execution policy):

- **`loop_mutates`** — the state bucket a successful call changes (`local` or `remote`).
- **`loop_reads`** — the bucket whose change makes this tool's repeat meaningful. A sync reads `local` and mutates `remote`; a remote exec reads and mutates `remote`.

After recording a batch, a successful call that mutates bucket B clears every counted entry whose tool reads B — except its own fingerprint, and except when it is itself repeating (`count >= repeat_threshold`). Three consequences keep the guardrails:

- **Reads and erroring calls never reset.** `workspace_read` declares no buckets, and a failed mutation changes nothing.
- **Same-args repeats of one tool still trip.** A tool never clears its own counter, so `scavenger_env_exec` called 3× with no intervening mutation escalates exactly as before.
- **An alternating loop still trips.** Once a mutating call is itself repeating it stops clearing others, so ping-ponging two unchanged calls cannot hold both at count 1 forever.

Declaring the metadata on contributing skill tools keeps core from naming a skill (no `scavenger` in `LoopBreakerConfig`).

### Watermarked trip conditions

Two signals fire only on a **fresh** offense past the last trip's watermark:
- **Repeat:** `(tool_name, fingerprint)` count grew past `last_tripped_count` and reaches `repeat_threshold` (default 3). Watermarks all fresh offenders in a concurrent batch and advances the error watermark.
- **Error surge:** `_total_errors - _errors_at_last_trip >= error_threshold` (default 4) **and** at least `error_threshold` of the last `error_window` (default 6) results were errors.

### Three-rung escalation (`LoopVerdict`)

1. **First fresh offense → `NUDGE`:** Appends an ephemeral `user`-role diagnostic message disclaiming user authorship and quoting `offense()` (never written to `history` or `archive.jsonl`).
2. **Second fresh offense → `REDIRECT`:** Names the offending call/error, forbids repeating it in prose, and requires a falsifiable hypothesis, confirming observation, and one read-only fetch.
3. **Third fresh offense → `STOP`:** Ends the turn immediately via `_finalize_with_note` with a handoff summary.

Every rung's wording names the signal that fired, not a fixed noun (#2481): a repeat trip whose calls all succeeded reads `Stopped: repeated identical calls` and says outright that the calls did not fail (repeating an identical call cannot change the outcome); an error-surge trip reads `Stopped after repeated errors`. A hardcoded "repeated failures" headline on a successful repeat sent the reader hunting a fault that did not exist. `Offense.repeated_calls_succeeded` is the shared predicate for the no-error repeat case.

Genuine end-turn signals (`WidgetInputPause`, `EndTurnConfirm`, `end_turn=True`) take precedence over the breaker.

### Hard-stop delivery (`_finalize_with_note`)

Always archives only the closing note. Delivers:
- **Watched turns** (interactive + `BACKGROUND_WAKE`, where live transports already streamed preambles): note only.
- **Unwatched turns** (`is_child`, `UNATTENDED`, `SCHEDULED`): accumulated mid-turn preambles + note so callers without an EventBus subscriber still see work done.

## Prompt guardrails (`AGENT.md`)

Soft failure modes remain prompt-only in `src/decafclaw/prompts/AGENT.md`:
- *Two strikes → diagnose, don't re-edit.*
- *Acknowledgement is not progress* (anti-apology spiral).
- *Emit the call, don't narrate it* (anti-phantom-call).

Covered by `evals/diagnostic_discipline.yaml` (see [Eval Loop](../testing/eval-loop.md)).

## Configuration

Top-level `loop_breaker` group in `config.json` ([Configuration](../setup/config.md#reflection-loop_breaker-reminders-lifecycle-workflow)):
`enabled` (`true`), `repeat_threshold` (`3`), `error_threshold` (`4`), `error_window` (`6`), `exempt_tools` (`("wait", "shell_background_status", "ssh_background_status")`).

Telemetry: `telemetry.loop_breaker_enabled` (`true`) → `workspace/telemetry/loop_breaker.jsonl`.

## See also

- [Repetition Guard](repetition-guard.md)
- [Reflection](reflection.md)
- [Tool Reference](../tools/reference.md)
- Tests: [`tests/test_loop_breaker.py`](../../tests/test_loop_breaker.py), [`tests/test_agent_loop_breaker.py`](../../tests/test_agent_loop_breaker.py)

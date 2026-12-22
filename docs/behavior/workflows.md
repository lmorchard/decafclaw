# Workflow Replay Engine

DecafClaw supports durable, human-in-the-loop **workflows** (`TurnKind.WORKFLOW`) where Python code owns control flow and invokes the LLM as a structured-output worker on focused sub-problems.

| Concept | What it is | Orchestrator |
|---|---|---|
| **Agent turn** | LLM drives loop, picks tools | LLM |
| **Skill** | Capability package shaping what the LLM does | LLM |
| **Workflow** | Registered async Python function (`@workflow`) | Code |

## How it works

Workflow turns run journaled Python: every step's inputs and outputs are recorded in a journal, and the replay engine (`workflow/engine.py`) re-executes steps deterministically from that journal on resume — including after restart. Tool intents are journaled too, so replayed turns issue the same tool calls instead of re-asking the model.

## The load-bearing rule

The engine re-runs the orchestrator **from the top** on every resume:
- **Pure / deterministic Python** (`if`, `while`, `for`, string formatting, list building) re-runs freely on replay.
- **External / nondeterministic crossings** (LLM calls, user input, tool calls, subagents, fan-out) **must** go through the `wf.*` journaled wrappers, which record results on first execution and replay cached values on resume.

Orchestrators **must not** swallow `WorkflowSuspended` (e.g. with a bare `except Exception`), or the journal cursor advances past an unrecorded step and breaks replay.

## Journal & deterministic replay

Persisted per conversation at `workspace/sessions/{session_id}/{conv_id}/workflow.json`, keyed positionally by execution sequence (`seq`, `kind`, `args_fingerprint`, `result`).

1. **Run:** primitives execute live and flush results to disk.
2. **Suspend:** `wf.user_input` raises `WorkflowSuspended`, posting a `ConfirmationRequest` (`ConfirmationAction.WORKFLOW_USER_INPUT`) and ending the turn.
3. **Resume:** user answer journals at the suspended slot and enqueues `TurnKind.WORKFLOW` (`resume=True`); prior primitives replay from cache until past the answered input. Survives server restarts.
4. **Determinism guard:** replay compares `args_fingerprint` (16-char SHA-256); mismatches raise `WorkflowNonDeterministic` (status `"error"`).

## Tool intent persistence & replay safety (#920)

`wf.tool_call` persists **execution intent before the side effect begins**: a
`pending` record (tool name, args fingerprint, stable `op_id`, policy, start
time) is flushed to disk, then the tool runs, then the completed result is
appended (which clears the pending record). A crash between the side effect
and the result write therefore leaves recoverable evidence instead of causing
a blind re-execution on restart.

On replay, a pending record is decided by policy — never blindly retried:

- **Resume** only when BOTH the policy stored with the intent AND the current
  implementation declare the tool replay-safe. A tool opts in with
  `decafclaw.workflow.replay.declare_replay_safe` (decorator or marker on the
  tool callable). The resumed execution records exactly one completed result.
- **Otherwise raise `WorkflowToolInterrupted`**: the workflow errors out with
  a clear partial-execution message (tool name + op id) instead of inventing
  success. The pending record stays in the journal for inspection.

The default is conservative: missing metadata means **unsafe**. Skill and MCP
tool semantics are unknown to the policy, so they are never replayed unless
explicitly declared. Changing a tool from safe to unsafe (dropping the
declaration) prevents replay of pending work, because recovery re-checks the
current implementation, not just the stored policy.

**Exactly-once caveat:** the journal cannot manufacture exactly-once delivery.
It avoids blind retries; true exactly-once semantics for an external effect
require an idempotency key or reconciliation at the external service (the
persisted `op_id` is the stable handle for wiring one up).

## Journaled primitives (`WorkflowHandle`)

| Primitive | Signature & Behavior | Fingerprint |
|---|---|---|
| `wf.llm_call` | `(*, prompt, schema, system="", tool_name="submit", model=None)` — forced-tool structured output; retries once on narrate-stall | `(prompt, schema, system)` |
| `wf.user_input` | `(prompt, *, choices=None)` — suspends turn until user replies | `(prompt, choices)` |
| `wf.tool_call` | `(name, **args) -> {"text", "data"}` — strips `media`; enforces `ctx.tools.allowed` (`WorkflowToolNotAllowed`) | `(name, args)` |
| `wf.subagent` | `(prompt, *, schema=None, allowed_tools=None, allow_vault_retrieval=False, allow_vault_read=False, model=None)` — calls `delegate.run_child_turn` | `(prompt, schema, sorted(allowed_tools), allow_vault_*)` |
| `wf.parallel` | `(thunks: list[Callable[[WorkflowHandle], Awaitable]]) -> list` — concurrent sub-handles `(outer_seq, idx, ...)`; mid-fan-out crashes resume from uncached steps; first non-cancel error cancels siblings | `(len(thunks),)` |
| `wf.pipeline` | `(items, *stages) -> list` — per-item `stage1 → … → stageN` with no cross-item barrier (`(prev, item, idx, sub)`) | `(items, len(stages))` |

Example orchestrators: `src/decafclaw/workflow/workflows/interview.py` (`/interview`) and `research.py` (`/research`, exercises all six primitives).

## Authoring, skill activation & invocation

```python
from decafclaw.workflow.registry import workflow

@workflow("research", model="vertex-gemini-flash", requires_skills=("web_research",))
async def research(wf):
    ...
```

Place orchestrators in `src/decafclaw/workflow/workflows/` and import them in `workflows/__init__.py`.

- **Skill activation:** `run_workflow_turn` activates always-loaded skills (fail-soft) and `requires_skills` (fail-loud with `WorkflowSkillActivationFailed` before running); `wf.subagent` inherits activated tools.
- **Turn context (#575):** WORKFLOW turns are task kinds — they run on `Context.for_task` semantics (`skip_reflection=True`, `skip_vault_retrieval=True` by default, no per-conv USER state carried in) instead of the USER interactive path. The engine only needs `ctx.config` + `ctx.conv_id`, and its LLM calls bypass the composer entirely. The turn still runs on the user's conversation, so phases stay visible in the timeline and the suspend/resume confirmation reaches a human (`TaskMode.INTERACTIVE`).
- **Invocation:** Typing `/<workflow>` in Web UI / TUI intercepts in `web/websocket.py`, archives the user message, enqueues `TurnKind.WORKFLOW`, streams `tool_status` progress, and archives the rendered markdown artifact (`# Title\n\nbody`) on `done`.
- **Auto-resume on startup:** `ConversationManager.startup_scan_workflows()` resumes `status="running"` journals up to `workflow.max_resume_attempts` (default `3`, `WORKFLOW_MAX_RESUME_ATTEMPTS`), flipping to `"error"` if exhausted; `status="suspended"` journals recover via `startup_scan()`'s confirmation scan.

## Module structure & testing

`src/decafclaw/workflow/`: `__init__.py`, `registry.py`, `engine.py`, `journal.py`, `handle.py`, `llm.py`, `errors.py`, `replay.py` (replay-safety policy), `paths.py` (delegates to `conversation_paths.py`), `resume.py`, `workflows/{interview,research}.py`.

Unit tests: `tests/test_workflow_{journal,handle,engine,resume,turn_integration,interview,paths,registry,llm,tool_intent}.py`.

## Configuration

Workflow behavior is configured under the `workflow` group — see [Configuration — reflection, loop_breaker, reminders, lifecycle, workflow](../setup/config.md#reflection-loop_breaker-reminders-lifecycle-workflow).

## See also

- [Project Skill](../skills/project.md)
- [Background Wake](background-wake.md)
- [Architecture Overview](../architecture/overview.md)
- Tests: [`tests/test_workflow_engine.py`](../../tests/test_workflow_engine.py), [`tests/test_workflow_journal.py`](../../tests/test_workflow_journal.py), [`tests/test_workflow_resume.py`](../../tests/test_workflow_resume.py)

---
name: opencode
description: "Delegate any programming or code-related tasks to OpenCode as a specialized subagent. This skill provides a dedicated context for all things code, making it ideal for generating new code, debugging, refactoring, writing tests, or analyzing programming problems. Prefer activating this skill for programming tasks to leverage its specialized context and structured approach, even if the task seems straightforward."
requires:
  env:
    - ANTHROPIC_API_KEY
user-invocable: true
argument-hint: "[prompt]"
---

# OpenCode (Subagent)

Delegate *any* programming or code-related tasks to OpenCode as a specialized subagent. This skill provides a dedicated context for all things code, making it ideal for:

- **Generating new code or scripts**
- **Debugging and troubleshooting programming issues**
- **Fixing bugs, adding features, or refactoring existing code**
- **Writing tests or performing code reviews**
- **Analyzing programming problems or design patterns**
- **Any work that involves interacting with a codebase, generating code, or requires a focused programming environment.**

Prefer activating this skill for programming tasks to leverage its specialized context and structured approach, even if the task seems straightforward.

## Triggers

This skill can be activated when requests include phrases like: 'fix this bug', 'add a feature', 'refactor', 'write a test', 'review this code', 'update the config', 'clean up', 'write code', 'implement', 'debug', 'solve this programming problem', 'generate a script', 'develop', 'create a function', or any request involving code or programming in a repository.

## Delegation Philosophy

**Prefer high-level, goal-oriented delegation over atomic step-by-step control.** OpenCode is a full coding agent — it can read code, write code, run tests, start servers, diagnose failures, and iterate on fixes. Your role is project manager, not micro-manager.

**Default approach:** Give OpenCode the end-state goal and success criteria in a single `opencode_send`. Let it handle the implementation, testing, debugging, and iteration autonomously. Only fall back to step-by-step orchestration when you have a specific reason (e.g., you need to inject external context between steps, or the task requires coordination across multiple repos).

**Anti-pattern — avoid this:**
1. `opencode_send` → "Create file X with this content"
2. `opencode_exec` → run tests yourself
3. `opencode_send` → "Fix this test failure: ..."
4. `opencode_exec` → run tests again
5. Repeat...

**Preferred pattern — do this instead:**
1. `opencode_send` → "Implement feature X. Write the code, run the tests with `make test`, and fix any failures. The feature is done when all tests pass."

OpenCode will run the full develop/test/debug cycle internally, iterating until it succeeds or exhausts its budget. This is faster, cheaper (fewer round-trips), and produces better results because OpenCode has direct access to error output, stack traces, and the full codebase context.

**When composing prompts for `opencode_send`:**
- State the goal, not the steps. Describe what "done" looks like.
- Include success criteria: "Tests pass", "Server responds 200 on /endpoint", "Linter reports no errors".
- Include the verification method: "Run `make test`", "Start the server and hit the health endpoint", "Run `mypy .`".
- If there's a debug/fix loop involved, say so explicitly: "If tests fail, diagnose and fix. Repeat until green."
- Trust OpenCode to figure out the implementation details — it has the full codebase.

## Where to run it: local or scavenger

`opencode_start` runs OpenCode as a **local subprocess** on the DecafClaw host. That host is small (4 vCPU, ~3.8 GB RAM) and already shares memory with MCP servers, so a big coding session can crowd it into swap or an OOM kill. The `scavenger` skill reaches a persistent container on the LAN fleet instead, using the `opencode-dev` recipe. You do not need to have read the runbook to choose: follow this rule.

- **Quick work — a single-file edit, a short review, a fast test run:** stay **local**. `opencode_start` / `opencode_send` give you session continuity and per-send cost with no setup.
- **Heavy or long sessions — full test gates, large refactors, multi-minute builds, anything likely to churn memory:** use a **scavenger** environment. Leave the small host only the coordination work.

### Run OpenCode in a scavenger environment

Run `scavenger_probe()` first to see which hosts are online. Then:

1. **Reserve a warm environment.** Credentials belong in `env_vars`; they are kept on the controller and injected into each exec.

   ```python
   scavenger_env_create(
       env_id="oc-my-task",
       recipe="opencode-dev",
       mem="16g",
       cpus=8,
       ttl="4h",
       sync_dir="<local repo path>",   # optional: seed the volume from here
       env_vars={
           "OPENAI_API_KEY": ...,
           "OPENAI_BASE_URL": ...,
           "GH_TOKEN": ...,
       },
   )
   ```

   If you prefer not to seed the volume with `sync_dir`, clone inside the environment with `scavenger_env_exec` before the run.

2. **Run the task in the background.** `scavenger_env_exec` runs inside the warm container at `/workspace`. Pass the same OpenCode CLI shape a local run uses:

   ```python
   scavenger_env_exec(
       "oc-my-task",
       "cd /workspace/<repo> && opencode run --dir /workspace/<repo> "
       "--format json --auto 'Implement the change, run make check, and fix failures until it is green.'",
       bg=True,
       wake_on="exit",
   )
   ```

   `bg=True` alone leaves nothing to notice the run finishing; pair it with `wake_on="exit"` (or `wake_on="pattern:<regex>"` / `wake_on="file:<path>"`). The bundled runner at `contrib/skills/scavenger/runners/opencode_scavenger_runner.py` speaks this same shape, so the command is interchangeable with a local `opencode run` and with external orchestrators such as ghflow (`--worker-cmd` / `GHFLOW_WORKER_CMD`); `scavenger_runner_path()` returns its absolute path. The `opencode-dev` recipe ships the model `otari/deepseek-v4.1-flash-1017`, so pass that to `--model` if you need to be explicit.

3. **Bring results back** with `scavenger_env_sync(env_id, direction="down", local_path="...")` for logs, diffs, or artifacts.

4. **Destroy the environment when done — on failure paths too.** A lease left behind holds a container and a volume until its TTL expires:

   ```python
   scavenger_env_destroy("oc-my-task")
   ```

### What this path does not do

Do not assume parity with the local tools:

- **No `opencode_send` equivalent.** The local path keeps one session alive across sends and reports per-send cost, duration, and diffs. The scavenger path gives you *environment* continuity — the container, filesystem, and toolchains stay warm — but every `scavenger_env_exec` starts a fresh OpenCode invocation inside it. Follow-ups need their own context; read the streamed JSON events (`text`, `tool`, `step_finish`) and the exec log to see what happened. There is no `opencode_exec` or `opencode_pull_file` across environments either; use `scavenger_env_exec` and `scavenger_env_sync`.
- **Cost is per invocation, not accumulated per session.** Read the `step_finish` events rather than expecting the session `cost_usd` field.

**Credentials.** Put keys and tokens in `env_vars` on the controller. Never write them to a file in the `/workspace` volume: the volume outlives the run and leaves the secret on the target disk. See the `scavenger` skill for fleet setup and the full environment tool surface.

## Available Tools

### 1. `opencode_start` — Start a new coding session

Creates a new OpenCode session for a specific working directory. Probes the environment and optionally runs a setup command.

**Parameters:**
- `cwd` (required) — path to the project/repository
- `description` (optional) — what this session is for
- `model` (optional) — override the OpenCode model
- `budget_usd` (optional) — per-session cost limit
- `setup_command` (optional) — shell command to run for environment setup (e.g., `uv sync`, `npm install`). Requires user confirmation.
- `instructions` (optional) — persistent instructions prepended to every `opencode_send` in this session. Use for project conventions, coding style, constraints. Set once at start.

Only one session per working directory. Use `opencode_sessions` to check active sessions.

**Returns structured data:**
- `session_id`, `cwd`, `model`, `budget_usd` — session info
- `environment.tools_available` — tools found on PATH (python3, node, go, uv, pip, npm, make, git, cargo, etc.)
- `environment.project_files` — config files found in cwd (Makefile, pyproject.toml, package.json, etc.)
- `environment.git` — branch name and clean/dirty status (null if not a git repo)
- `setup` — setup command result (command, exit_code, stdout, stderr, status) or null

Use the environment info to decide what setup command to run and how to structure tasks.

### 2. `opencode_send` — Send a task to a session

Sends a prompt to an active OpenCode session. The session maintains context across multiple sends.

**Parameters:**
- `session_id` (required) — which session to use
- `prompt` (required) — the coding task or follow-up
- `context` (optional) — per-task context prepended to this send only. Use for relevant specs, vault pages, conversation excerpts.
- `include_diff` (optional, default true) — capture git diff of changes made during this send. Requires the cwd to be a git repo.

Context injection: if the session has `instructions` (from start) and/or this send has `context`, they are prepended to the prompt using XML-style `<instructions>` and `<context>` tags. The LLM sees them as structured preamble before the task.

**Returns structured data alongside a text summary:**
- `exit_status` — `success`, `error`, `budget_exhausted`, `timeout`, or `cancelled`
- `files_changed` — list of file paths modified
- `tools_used` — dict of tool name → call count
- `errors` — list of `{message}` dicts
- `cost_usd` — running session cost total
- `duration_ms` — wall time for this send
- `send_count` — total sends in this session
- `num_turns` — LLM turns in this send
- `result_text` — final text from OpenCode (truncated to 500 chars)
- `sdk_session_id` — for debugging
- `log_path` — path to JSONL log file
- `diff` — git diff of changes made during this send (`null` if not a git repo or diff capture failed; `""` if no changes were made)

The `diff` field captures three categories: committed changes (if OpenCode made commits), unstaged edits to tracked files, and a list of new untracked files. Use it to review what changed without separately reading files.

Use `exit_status` to branch programmatically: if `success`, move on; if `error`, send a fix prompt or run `opencode_exec` to diagnose.

### 3. `opencode_exec` — Run a shell command (no LLM turn)

Runs a shell command directly in a session's working directory. No LLM involved — direct subprocess execution. Use for quick verification between `opencode_send` calls.

**Parameters:**
- `session_id` (required) — which session to use
- `command` (required) — shell command to run
- `timeout` (optional) — seconds before killing the process (default 30, max 120)

**Returns structured data:**
- `exit_code` — process exit code (null if timed out)
- `stdout` — captured standard output
- `stderr` — captured standard error
- `status` — `success`, `error`, or `timeout`
- `duration_ms` — wall time
- `command` — the command that was run

**Confirmation model:** Inherits from session approval. If the user has already approved a `opencode_send` for this session, exec calls are auto-approved. Otherwise, requests its own confirmation.

### 4. `opencode_push_file` — Push a file to the session

Copies a file from the parent's workspace into the session's working directory. Use to provide specs, configs, or reference files to the coding session.

**Parameters:**
- `session_id` (required) — which session to use
- `source_path` (required) — path to the file in the workspace (relative to workspace root)
- `dest_name` (optional) — filename or relative path within the session's cwd. Defaults to the basename of source_path.

**Returns structured data:**
- `status` — `success` or `error`
- `source` — resolved source path
- `dest` — resolved dest path
- `size_bytes` — file size after copy

Auto-approved — no user confirmation needed. Supports any file type (text, binary). Single files only.

### 5. `opencode_pull_file` — Pull a file from the session

Copies a file from the session's working directory to the parent's workspace. Use to retrieve build artifacts, generated code, or test results.

**Parameters:**
- `session_id` (required) — which session to use
- `source_name` (required) — filename or relative path within the session's cwd
- `dest_path` (optional) — path in the workspace to copy to (relative to workspace root). Defaults to the basename of source_name.

**Returns structured data:**
- `status` — `success` or `error`
- `source` — resolved source path
- `dest` — resolved dest path
- `size_bytes` — file size after copy

Auto-approved. Supports any file type. Single files only.

### 6. `opencode_stop` — End a session

Closes a session and reports final cost.

### 7. `opencode_sessions` — List active sessions

Shows all active sessions with ID, working directory, age, and cost so far.

## Configuration

Each field resolves from env var, then `config.skills.opencode` in config.json, then the default:

| Field | Default | Env var | Meaning |
|---|---|---|---|
| `model` | *(empty — CLI default)* | `OPENCODE_MODEL` | Model passed to `opencode run` |
| `budget_default` | `2.0` | `OPENCODE_BUDGET_DEFAULT` | Default per-session budget (USD) |
| `budget_max` | `10.0` | `OPENCODE_BUDGET_MAX` | Max per-session budget (USD) |
| `session_timeout` | `30m` | `OPENCODE_SESSION_TIMEOUT` | Idle session expiry |
| `memory_cap_enabled` | `true` | `OPENCODE_MEMORY_CAP_ENABLED` | Master switch for the memory cap. `false` runs the CLI uncapped with no warning. |
| `memory_max` | `50%` | `OPENCODE_MEMORY_MAX` | Hard memory cap for the opencode CLI child (systemd scope). Empty disables the cap. |
| `memory_high` | `40%` | `OPENCODE_MEMORY_HIGH` | Soft memory threshold for the opencode CLI child. Empty disables. |

The memory cap only applies on hosts where the user systemd instance delegates the memory controller (see `docs/setup/deployment.md`, "Subagent Memory Limits"); otherwise the CLI runs uncapped with a one-time warning. Set `memory_cap_enabled` to `false` (or both limits to empty) to disable the cap without a warning. A killed run (SIGKILL) returns an error result naming the kill and the memory cap as a probable cause.

## Workflow

### Autonomous (preferred)

The default workflow. Delegate the full objective — implementation, verification, and debugging — in a single send.

1. **Start** → `opencode_start` with `instructions` for project conventions
2. **Delegate** → `opencode_send` with a goal-oriented prompt that includes success criteria and verification steps. Let OpenCode handle the build/test/debug loop internally.
3. **Review** → inspect `diff` and `result_text` in the structured result
4. **Adjust** → if the result needs refinement, send targeted feedback (not step-by-step instructions)
5. **Stop** → `opencode_stop` when satisfied

**Example prompt:**
> "Build a REST API endpoint `POST /tasks` that creates a task and stores it in SQLite. Write tests. Run `make test` and fix any failures until all tests pass. Then start the server with `make run`, verify `curl -X POST localhost:8000/tasks -d '{"title":"test"}'` returns 201, and stop the server."

### Supervised (when you need control between steps)

Use when you need to inject external context, coordinate across repos, or make decisions between steps that OpenCode can't make on its own.

1. **Start** → `opencode_start` with optional `setup_command`
2. **Send** → `opencode_send` with a focused task and `include_diff=true`
3. **Review** → inspect the `diff` field
4. **Verify** → `opencode_exec` to run tests (cheap, no LLM cost)
5. **Fix** → if changes need adjustment, `opencode_send` with feedback + test output
6. **Repeat** steps 3-5 as needed
7. **Stop** → `opencode_stop` when satisfied

Only use this pattern when you have a concrete reason the autonomous pattern won't work. Examples: you need to pull a file from another session between steps, you need to ask the user a question mid-task, or the task spans multiple repositories.

Sessions expire after 30 minutes of inactivity. If a session expires, start a new one and restate the context.

## Git Best Practice

**Always use git-initialized working directories for OpenCode sessions.** This enables:
- Reliable diff capture after each send (`include_diff=true`)
- Change tracking and rollback if needed
- The parent agent can review exactly what changed

If the cwd isn't already a git repo, consider running `opencode_exec` with `git init && git add -A && git commit -m "initial"` before sending coding tasks.

## Development Setup & Shell Auto-Approval

When working on code development and testing tasks in the workspace, enable the `developer` and `github` shell auto-approval presets to avoid confirmation friction on routine git operations, test runs (`uv run pytest`), and formatting/linting checks:

```python
shell_guidance(action="enable_preset", preset="developer")
shell_guidance(action="enable_preset", preset="github")
```

## Cost Awareness

Each OpenCode interaction costs money (Anthropic API usage). The structured result after each `opencode_send` includes the cost. Be mindful of:
- **One high-level goal per send is usually cheaper than many small sends** — each send has prompt overhead; a single autonomous send avoids re-transmitting context repeatedly
- Use `opencode_exec` for quick checks when you *do* need to orchestrate between steps
- Use `opencode_stop` when done to free the session
- Set an appropriate `budget_usd` on start — higher budgets for complex autonomous tasks that may need many internal iterations
- Default budget limit applies per session

## Permission Model

OpenCode tools require confirmation before executing. The first `opencode_send` or `opencode_exec` in a session requires user approval (via Mattermost reactions or web UI). Once approved, subsequent calls in the same session are auto-approved. Setup commands also require confirmation.

**Exceptions:** `opencode_push_file` and `opencode_pull_file` are auto-approved without user confirmation — they only copy files within sandboxed paths (workspace ↔ session cwd).

## Progress Reporting

During `opencode_send`, the skill publishes `tool_status` events with richer detail:

- **Tool call count**: Each tool use is numbered — `"Tool call 5: Using Edit..."`. Counter resets per send.
- **Error snippets**: Tool failures include the tool name and first 100 chars of error text — `"Edit failed — SyntaxError: unexpected indent"`. Published as they happen, before the send completes.
- **Running cost**: Session cost updated on each SDK result — `"Session cost: $0.45 of $2.00 budget"`. Note: this is cumulative session cost, not per-send.
- **Budget warnings**: Published when session cost crosses 50%, 75%, and 90% of the session budget. Each threshold fires at most once per send.

## User Task

The user has explicitly asked you to delegate the following task to OpenCode:
$ARGUMENTS

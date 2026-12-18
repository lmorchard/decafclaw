# Runbook: Remote Scavenger Orchestration with ghflow and OpenCode

Tracking Epic: [lmorchard/decafclaw#1902](https://github.com/lmorchard/decafclaw/issues/1902)

## Overview

In this setup (local orchestrator, remote worker):

- DecafClaw (controller host, such as VM 302) acts strictly as the observer and coordinator:
  - Manages GitHub project board transitions (`queue select`, `board set-status`).
  - Prepares handoffs and formats directives.
  - Monitors the streaming JSON event log in real time.
  - Posts live narrative updates to GitHub Discussions.
  - Takes zero CPU or memory hit for compiling, heavy test runners, or large subagent contexts.
- Scavenger compute node (such as `mandelbrot3` or `portia`) acts as the heavy worker:
  - Hosts the persistent, isolated `opencode-dev` container.
  - Runs compiler toolchains, Node 22, Python and `uv`, `make`, `git`, and OpenCode.
  - Executes issue implementations, test gates (`make check`), and independent code reviews.

The two sides meet at `run_queue.py --worker-cmd`, which executes any program that speaks the OpenCode CLI shape (`run --auto --format json "<prompt>"`). Scavenger supplies its runner adapter at that seam.

## How it works

```
+-----------------------------------------------------------+
| DecafClaw Host (controller)                               |
|                                                           |
|  [ run_queue.py / ghflow coordinator ]                    |
|      |                                                    |
|      v  --worker-cmd / GHFLOW_WORKER_CMD                  |
|  [ scavenger runner adapter ]                             |
|    contrib/skills/scavenger/runners/                       |
|      opencode_scavenger_runner.py                         |
+-----------------------------------------------------------+
                          |
            SSH / Podman / Docker exec stream
                          |
+-----------------------------------------------------------+
| Scavenger Node (remote compute host)                      |
|                                                           |
|  Container: scavenger-env-<env-id>                        |
|  Image: scavenger-recipe-opencode-dev:<digest>            |
|                                                           |
|  [ opencode run ... ]                                     |
|      |-> tools: bash, make, uv, git, gh                   |
|      |-> test gates: make check                           |
|      |-> emits streaming JSON events                      |
+-----------------------------------------------------------+
```

## Operational workflow

### 1. Provision the warm scavenger environment

Before a delivery or burndown session:

```python
scavenger_env_create(
    env_id="ghflow-worker",
    recipe="opencode-dev",
    mem="16g",
    cpus=8,
    ttl="4h",
)
```

Pass credentials in `env_vars`, never in the volume, because the volume outlives the run. `env_vars` lives in the controller's `0600` store and is injected per `exec`.

### 2. Point `run_queue.py` at the runner adapter

Resolve the adapter path from the scavenger tools rather than hardcoding it:

```bash
WORKER=$(python3 -c 'from contrib.skills.scavenger.tools import scavenger_runner_path; print(scavenger_runner_path(None))')

python3 projects/ghflow/scripts/run_queue.py \
    --owner lmorchard \
    --project decafclaw \
    --worker-cmd "$WORKER" \
    --model openai/gpt-5.4-mini \
    --once
```

Or export it once with `export GHFLOW_WORKER_CMD="$WORKER"`.

The adapter reads `SCAVENGER_ENV_ID` (default `ghflow-worker`) to pick the container, and forwards `GH_TOKEN`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and matching `*_BASE_URL` values from the controller environment into the container process without writing them to disk. `--opencode-cmd` is a deprecated alias for `--worker-cmd`.

### 3. Status reporting and observation signals

DecafClaw observes the streaming events forwarded by the adapter:

- `step_start`: turn number and timestamp.
- `tool` / `tool_use`: tool executions (`bash`, `edit`, `read`, `make check`).
- `step_finish`: token usage, reasoning tokens, and running session cost.
- `text`: model responses and final verdicts.

If a turn stalls or exceeds budget, the local runner terminates the remote container process over SSH.

## Worker lifecycle: the controller-death guard (#2411)

Container engines do not signal an exec'd process when the exec stream closes. Before this guard existed, a worker whose controller died was orphaned inside the container and kept writing to GitHub for roughly 40 minutes. The adapter now closes both ends of that gap:

- **Controller side** (`run_remote_opencode`): unless the caller supplies an explicit `stdin`, the adapter creates an `os.pipe()` and holds the write end open for the lifetime of the ssh session. Any death of the controller process (crash, SIGKILL, lost connection) closes the write end, so the remote exec stream's stdin hits EOF inside the container. A `BrokenPipeError` while pumping events is treated as controller death: the adapter closes the write end and waits a bounded time for the remote process to exit.
- **Container side** (`build_exec_command` wraps the worker in `sh -c` via `build_worker_guard_script`): the guard runs the worker as a child and dup's the stream's stdin to fd 3 in the foreground — POSIX gives background commands `/dev/null` as stdin when job control is inactive, which would otherwise look like instant EOF. A background watcher reads fd 3 until EOF, then sends the worker SIGTERM (escalating to SIGKILL after 5 seconds), records the reason on stderr and in `$TMPDIR/scavenger-worker-termination.log`, and the guard exits with the worker's own exit code.

The headless worker never reads stdin, so the guard consuming it is safe. When `GHFLOW_SESSION_DIR` is set, the guard creates that directory inside the container and uses it as `TMPDIR`, so the termination log lands in the session's artifact tree next to the event stream.

## Verified behavior

- Environment: `opencode-dev` recipe in a rootless container, built and cached on the target host.
- Toolchains: Node 22 LTS, Python 3, `uv`, `make`, `ripgrep`, `jq`, `git`, and the `gh` CLI.
- Event stream: the adapter relays `step_start`, `text`, and `step_finish` events back to DecafClaw with no local memory footprint.
- Version handling: `run_queue.py` probes the worker's OpenCode major version and passes `--standalone` only for 2.x.

## Known gaps

- The worker seam still carries OpenCode-specific logic (`worker_major()`, `worker_run_flags()`, and `session delete` cleanup).
- The adapter falls back to `gh auth token` when `GH_TOKEN` is unset. Set `GH_TOKEN` explicitly instead.

## Configuration

No bespoke runtime config; orchestration rides the existing groups — see the [Configuration Reference](config.md).

## See also

- [Schedules](../behavior/schedules.md)
- [Work Item Adapters](../behavior/work-items.md)
- [Deploy Watch](../behavior/deploy-watch.md)
